"""天气门面：城市解析、缓存、渠道选择、和风每日配额与故障降级。

上层（LLM 工具）只调用 get_now / get_forecast / get_hourly，不需要知道数据来自哪个渠道。
"""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta
from datetime import time as dt_time
from typing import Any, Awaitable, Callable

import aiohttp
from astrbot.api import logger

from .models import (
    DailyForecast,
    GeoLocation,
    HourlyForecast,
    HourlyPoint,
    WeatherAlert,
    WeatherForecast,
    WeatherNow,
    alert_color_name,
    alert_expired,
    alert_sort_key,
    beaufort_from_kmh,
    compute_feels_like,
    degree_to_compass,
    thermal_level,
)
from .providers.openmeteo import OpenMeteoError, OpenMeteoProvider, wmo_text
from .providers.qweather import QWeatherError, QWeatherProvider


_CITY_SUFFIXES = ("市", "区", "县", "旗", "盟")
_WEEKDAYS = "一二三四五六日"


def _has_han(name: str) -> bool:
    """名字里是否含汉字。

    中文城市名走 Open-Meteo 的 geocoding 经常直接超时（实测 6 秒无响应），
    和风城市搜索同一个名字 0.2 秒就能定位。有汉字就先问和风。
    """
    return any("\u4e00" <= ch <= "\u9fff" for ch in name)
_CACHE_LIMIT = 256
# 会话摘要末尾给模型的引导句。注入时保留，状态页展示时剥掉。
_AMBIENT_HINT = "仅在话题涉及出行、穿衣或身体感受时自然结合，不要每句话都提天气"


class WeatherError(Exception):
    """可以直接展示给模型和用户的天气错误。"""


AMBIENT_SOURCES = ("mix", "qweather", "openmeteo")
"""会话摘要的数据源：混合 / 只用和风 / 只用 Open-Meteo。"""


@dataclass(frozen=True)
class WeatherConfig:
    """插件配置的只读视图，带取值范围兜底。"""

    default_city: str = "北京"
    cache_ttl: int = 600
    max_forecast_days: int = 7
    qweather_enabled: bool = True
    qweather_api_host: str = ""
    qweather_api_key: str = ""
    qweather_daily_limit: int = 1000
    ambient_enabled: bool = True
    ambient_refresh_minutes: int = 60
    ambient_source: str = "mix"
    alerts_enabled: bool = True
    sunrise_enabled: bool = True

    @classmethod
    def from_dict(cls, raw: dict[str, Any] | None) -> "WeatherConfig":
        data = dict(raw or {})

        def bounded_int(key: str, default: int, low: int, high: int) -> int:
            try:
                value = int(data.get(key, default))
            except (TypeError, ValueError):
                value = default
            return max(low, min(high, value))

        return cls(
            default_city=str(data.get("default_city") or "").strip() or "北京",
            cache_ttl=bounded_int("cache_ttl", 600, 60, 3600),
            max_forecast_days=bounded_int("max_forecast_days", 7, 1, 16),
            qweather_enabled=bool(data.get("qweather_enabled", True)),
            qweather_api_host=str(data.get("qweather_api_host") or "").strip(),
            qweather_api_key=str(data.get("qweather_api_key") or "").strip(),
            qweather_daily_limit=bounded_int("qweather_daily_limit", 1000, 0, 100_000),
            ambient_enabled=bool(data.get("ambient_enabled", True)),
            ambient_refresh_minutes=bounded_int("ambient_refresh_minutes", 60, 15, 360),
            ambient_source=(
                str(data.get("ambient_source") or "mix")
                if str(data.get("ambient_source") or "mix") in AMBIENT_SOURCES
                else "mix"
            ),
            alerts_enabled=bool(data.get("alerts_enabled", True)),
            sunrise_enabled=bool(data.get("sunrise_enabled", True)),
        )


async def _empty_load() -> dict[str, Any] | None:
    return None


async def _noop_save(_data: dict[str, Any]) -> None:
    return None


class _TTLCache:
    """极简 TTL 缓存，key 里带坐标，避免同名城市重复发请求。"""

    __slots__ = ("_ttl", "_data")

    def __init__(self, ttl: int) -> None:
        self._ttl = max(0, ttl)
        self._data: dict[tuple[Any, ...], tuple[float, Any]] = {}

    def get(self, key: tuple[Any, ...]) -> Any | None:
        entry = self._data.get(key)
        if entry is None:
            return None
        expires_at, value = entry
        if time.monotonic() >= expires_at:
            self._data.pop(key, None)
            return None
        return value

    def put(self, key: tuple[Any, ...], value: Any) -> None:
        if len(self._data) >= _CACHE_LIMIT:
            self._data.clear()
        self._data[key] = (time.monotonic() + self._ttl, value)


class DailyQuota:
    """和风每日调用计数，落在插件 KV 里，重启不丢。

    limit <= 0 视为不限制（默认为正数）。
    """

    __slots__ = ("_limit", "_load", "_save", "_lock", "_used", "_day", "_loaded")

    def __init__(
        self,
        limit: int,
        load: Callable[[], Awaitable[dict[str, Any] | None]],
        save: Callable[[dict[str, Any]], Awaitable[None]],
    ) -> None:
        self._limit = limit
        self._load = load
        self._save = save
        self._lock = asyncio.Lock()
        self._used = 0
        self._day = date.today().isoformat()
        self._loaded = False

    async def _ensure(self) -> None:
        today = date.today().isoformat()
        if self._loaded and self._day == today:
            return
        # 进程连续跑过零点时也要归零，否则昨天用满的额度会让今天一直拿不到。
        stored = None if self._loaded else await self._load()
        used = 0
        if isinstance(stored, dict) and stored.get("date") == today:
            try:
                used = int(stored.get("count", 0))
            except (TypeError, ValueError):
                used = 0
        self._day = today
        self._used = max(0, used)
        self._loaded = True

    def set_limit(self, limit: int) -> None:
        """页面里改了每日上限时即时生效，不用重建计数。"""
        self._limit = limit

    async def take(self) -> bool:
        """占用一次额度；返回 False 表示今天已经用满。"""
        async with self._lock:
            await self._ensure()
            if self._limit > 0 and self._used >= self._limit:
                return False
            self._used += 1
            try:
                await self._save({"date": self._day, "count": self._used})
            except Exception:
                logger.exception("写入和风调用计数失败，本次仍按已占用处理")
            return True

    async def used_today(self) -> int:
        async with self._lock:
            await self._ensure()
            return self._used


class _ChannelState:
    """和风渠道的熔断状态，冷却结束后自动恢复。"""

    __slots__ = ("disabled_until", "failures", "reason")

    def __init__(self) -> None:
        self.disabled_until: datetime | None = None
        self.failures = 0
        self.reason = ""

    def available(self) -> bool:
        if self.disabled_until is None:
            return True
        if datetime.now() >= self.disabled_until:
            self.disabled_until = None
            self.reason = ""
            return True
        return False


class WeatherService:
    """对上层只暴露 get_now / get_forecast。

    和风优先，任何失败或额度用尽都自动降级到 Open-Meteo，并把失败原因写日志。
    """

    def __init__(
        self,
        config: WeatherConfig,
        kv_load: Callable[[], Awaitable[dict[str, Any] | None]] | None = None,
        kv_save: Callable[[dict[str, Any]], Awaitable[None]] | None = None,
        geo_load: Callable[[], Awaitable[dict[str, Any] | None]] | None = None,
        geo_save: Callable[[dict[str, Any]], Awaitable[None]] | None = None,
    ) -> None:
        self._config = config
        self._cache = _TTLCache(config.cache_ttl)
        self._geo_cache: dict[str, GeoLocation] = {}
        self._default_geo: GeoLocation | None = None
        self._geo_state_loaded = False
        self._geo_load = geo_load
        self._geo_save = geo_save
        self._kv_load = kv_load or _empty_load
        self._kv_save = kv_save or _noop_save
        self._session: aiohttp.ClientSession | None = None
        self._session_lock = asyncio.Lock()
        self._ambient_lock = asyncio.Lock()
        self._ambient_revision = 0
        self._ambient_attempt: tuple[int, str | None] | None = None
        # 中文城市名已经先走和风了，这里只兜英文名和和风不可用的情况。
        # 默认 6 秒的超时在改城市时会被用户完整感知到，压到 3 秒。
        self._openmeteo = OpenMeteoProvider(geocode_timeout=3.0)
        self._qweather: QWeatherProvider | None = None
        if config.qweather_enabled and config.qweather_api_host and config.qweather_api_key:
            self._qweather = QWeatherProvider(config.qweather_api_host, config.qweather_api_key)
        self._state = _ChannelState()
        self._quota = (
            DailyQuota(config.qweather_daily_limit, self._kv_load, self._kv_save)
            if self._qweather is not None
            else None
        )
        self._ambient: str | None = None
        self._ambient_alerts: tuple[WeatherAlert, ...] = ()
        self._ambient_at: datetime | None = None
        # 日出日落一天才变一次，按天缓存，避免页面轮询反复消耗额度。
        self._sun_of_day: tuple[date, str, str, str] | None = None
        self._sun_retry_at: datetime | None = None

    @property
    def qweather_enabled(self) -> bool:
        return self._qweather is not None

    @property
    def default_city(self) -> str:
        return self._config.default_city

    @property
    def show_sunrise(self) -> bool:
        return self._config.sunrise_enabled

    def reconfigure(self, config: WeatherConfig) -> None:
        """应用新配置，不重启插件（例如页面里改了默认城市）。"""
        old = self._config
        if config == old:
            return
        if config.default_city != old.default_city:
            # 换了城市，之前缓存的默认城市坐标不能再用。
            self._default_geo = None
        if (
            config.qweather_api_host != old.qweather_api_host
            or config.qweather_api_key != old.qweather_api_key
            or config.qweather_enabled != old.qweather_enabled
        ):
            # 凭据或开关变了：重建 provider，旧的降级状态不再适用。
            self._state = _ChannelState()
            self._qweather = None
            if config.qweather_enabled and config.qweather_api_host and config.qweather_api_key:
                self._qweather = QWeatherProvider(
                    config.qweather_api_host, config.qweather_api_key
                )
            if self._qweather is not None and self._quota is None:
                self._quota = DailyQuota(
                    config.qweather_daily_limit, self._kv_load, self._kv_save
                )
        if self._quota is not None:
            self._quota.set_limit(config.qweather_daily_limit)
        self._config = config
        # 缓存里存了预警，关掉预警开关时也要让旧结果立刻失效。
        if config.cache_ttl != old.cache_ttl or config.alerts_enabled != old.alerts_enabled:
            self._cache = _TTLCache(config.cache_ttl)
        self._ambient_revision += 1
        self._ambient = None
        self._ambient_alerts = ()
        self._ambient_at = None

    async def close(self) -> None:
        session = self._session
        self._session = None
        if session is not None and not session.closed:
            await session.close()

    async def _http(self) -> aiohttp.ClientSession:
        session = self._session
        if session is not None and not session.closed:
            return session
        async with self._session_lock:
            session = self._session
            if session is None or session.closed:
                session = aiohttp.ClientSession()
                self._session = session
        return session

    async def remember_geo(self, location: GeoLocation) -> None:
        """页面里换城市时把已经解析好的坐标记下来，省掉重启后的一次网络解析。"""
        self._default_geo = location
        self._geo_cache[location.name] = location
        self._geo_cache[self._config.default_city] = location
        await self._persist_geo(location)

    async def _ensure_geo_state(self) -> None:
        """重启后优先复用上次解析成功的默认城市坐标，少走一次网络解析。"""
        if self._geo_state_loaded:
            return
        self._geo_state_loaded = True
        if self._geo_load is None:
            return
        try:
            data = await self._geo_load()
        except Exception:
            logger.exception("读取默认城市坐标失败")
            return
        if not isinstance(data, dict):
            return
        if data.get("city") != self._config.default_city:
            return
        lat, lon = data.get("lat"), data.get("lon")
        if not isinstance(lat, (int, float)) or not isinstance(lon, (int, float)):
            return
        self._default_geo = GeoLocation(
            name=str(data.get("city") or ""),
            latitude=float(lat),
            longitude=float(lon),
            admin1=str(data.get("admin1") or ""),
            country_code=str(data.get("country_code") or ""),
        )

    async def _persist_geo(self, location: GeoLocation) -> None:
        if self._geo_save is None:
            return
        try:
            await self._geo_save(
                {
                    # 存配置里的名字而不是 location.name：和风 geo 返回的是「南京」，
                    # Open-Meteo 返回「南京市」，而 _ensure_geo_state 拿它跟 default_city
                    # 比对。存解析结果会让两个数据源互相打架，重启后缓存直接失效。
                    "city": self._config.default_city,
                    "lat": location.latitude,
                    "lon": location.longitude,
                    "admin1": location.admin1,
                    "country_code": location.country_code,
                }
            )
        except Exception:
            logger.exception("保存默认城市坐标失败")

    async def resolve(self, raw_city: str | None) -> GeoLocation:
        """把城市名解析成坐标，带内存缓存和行政后缀重试。"""
        # 模型偶尔会把 city 传成数字或列表：直接报错让它重试，比拿去 geocode 出
        # 一个风马牛不相及的城市（"123" 会被解析成维也纳）安全得多。
        if raw_city is not None and not isinstance(raw_city, str):
            raise WeatherError(f"城市参数不是文本：{raw_city!r}，请改用城市名称")
        name = (raw_city or "").strip() or self._config.default_city
        if name.isdigit():
            raise WeatherError(f"「{name}」不是城市名，请改用城市名称")
        cached = self._geo_cache.get(name)
        if cached is not None:
            return cached
        if name == self._config.default_city:
            await self._ensure_geo_state()
            if name == self._config.default_city and self._default_geo is not None:
                self._geo_cache[name] = self._default_geo
                return self._default_geo

        candidates = [name]
        for suffix in _CITY_SUFFIXES:
            if name.endswith(suffix) and len(name) > len(suffix):
                candidates.append(name[: -len(suffix)])
                break

        # 中文城市名先问和风：一次调用就能定下来，也不用先陪 Open-Meteo 等满超时。
        # 和风不可用（没配、额度用完、冷却中）时这个分支直接跳过，不影响原有链路。
        if _has_han(name) and self._qweather is not None:
            fast = await self._geocode_via_qweather(name)
            if fast is not None:
                return fast

        session = await self._http()
        last_error: str | None = None
        aborted = False
        for candidate in candidates:
            for attempt in range(2):
                try:
                    location = await self._openmeteo.geocode(session, candidate)
                except OpenMeteoError as exc:
                    last_error = str(exc)
                    if exc.kind == "timeout":
                        # 超时是链路问题：换候选名或重试只是把等待时间乘以 4
                        # （两个候选 × 两次尝试 × 超时）。跳出循环，交给和风兜底。
                        aborted = True
                        break
                    if attempt == 0:
                        await asyncio.sleep(0.3)
                        continue
                    break
                if location is not None:
                    self._geo_cache[name] = location
                    if name == self._config.default_city:
                        self._default_geo = location
                        await self._persist_geo(location)
                    return location
                break
            if aborted:
                break

        # Open-Meteo 的 geocoding 一直不稳（间歇超时），完全没有兜底时换个城市就
        # 彻底不可用。这里用和风的城市搜索补一次，代价是 1 次和风额度。
        if self._qweather is not None:
            fallback = await self._geocode_via_qweather(name)
            if fallback is not None:
                return fallback

        if last_error is not None:
            raise WeatherError(f"城市解析失败：{last_error}")
        raise WeatherError(f"找不到城市「{name}」，换个说法试试")

    async def _geocode_via_qweather(self, name: str) -> GeoLocation | None:
        """用和风城市搜索定位，失败返回 None（错误交给调用方决定）。"""
        qweather = self._qweather
        if qweather is None or not await self._use_qweather():
            return None
        try:
            location = await qweather.geocode(await self._http(), name)
        except QWeatherError as exc:
            self._handle_qweather_error(exc)
            logger.warning("城市解析：和风兜底也失败：%s", exc)
            return None
        if location is None:
            return None
        self._geo_cache[name] = location
        if name == self._config.default_city:
            self._default_geo = location
            await self._persist_geo(location)
        logger.info("城市解析：已用和风兜底「%s」-> %s", name, location.name)
        return location

    async def get_now(self, raw_city: str | None = None) -> WeatherNow:
        location = await self.resolve(raw_city)
        key = ("now", *location.cache_key)
        cache = self._cache
        cached = cache.get(key)
        if cached is not None:
            active = _active_alerts(cached.alerts)
            return replace(cached, alerts=active) if active != cached.alerts else cached

        if await self._use_qweather():
            qweather = self._qweather
            assert qweather is not None
            try:
                result = await qweather.fetch_now(await self._http(), location)
            except QWeatherError as exc:
                self._handle_qweather_error(exc)
            else:
                self._state.failures = 0
                alerts = await self._soft_alerts(location)
                if alerts and self._config.alerts_enabled:
                    result = replace(result, alerts=_active_alerts(alerts))
                cache.put(key, result)
                return result

        try:
            result = await self._openmeteo.fetch_now(await self._http(), location)
        except OpenMeteoError as exc:
            raise WeatherError(f"天气查询失败：{exc}") from exc
        cache.put(key, result)
        return result

    async def get_forecast(
        self,
        raw_city: str | None = None,
        days: int = 3,
    ) -> WeatherForecast:
        location = await self.resolve(raw_city)
        try:
            wanted = int(days)
        except (TypeError, ValueError):
            wanted = 3
        wanted = max(1, min(wanted, self._config.max_forecast_days))
        key = ("daily", *location.cache_key, wanted)
        cached = self._cache.get(key)
        if cached is not None:
            return cached

        if await self._use_qweather():
            qweather = self._qweather
            assert qweather is not None
            try:
                result = await qweather.fetch_daily(await self._http(), location, wanted)
            except QWeatherError as exc:
                self._handle_qweather_error(exc)
            else:
                self._state.failures = 0
                self._cache.put(key, result)
                return result

        try:
            result = await self._openmeteo.fetch_daily(await self._http(), location, wanted)
        except OpenMeteoError as exc:
            raise WeatherError(f"预报查询失败：{exc}") from exc
        self._cache.put(key, result)
        return result

    async def get_hourly(
        self,
        raw_city: str | None = None,
        hours: int = 12,
    ) -> HourlyForecast:
        """逐小时预报。回答“今天下午会不会下雨”靠这个，日预报粒度不够。"""
        location = await self.resolve(raw_city)
        try:
            wanted = int(hours)
        except (TypeError, ValueError):
            wanted = 12
        wanted = max(1, min(wanted, 24))
        key = ("hourly", *location.cache_key, wanted)
        cached = self._cache.get(key)
        if cached is not None:
            return cached

        if await self._use_qweather():
            qweather = self._qweather
            assert qweather is not None
            try:
                result = await qweather.fetch_hourly(
                    await self._http(), location, wanted
                )
            except QWeatherError as exc:
                self._handle_qweather_error(exc)
            else:
                self._state.failures = 0
                self._cache.put(key, result)
                return result

        try:
            result = await self._openmeteo.fetch_hourly(
                await self._http(), location, wanted
            )
        except OpenMeteoError as exc:
            raise WeatherError(f"逐小时预报查询失败：{exc}") from exc
        self._cache.put(key, result)
        return result

    async def _soft_alerts(self, location: GeoLocation) -> tuple[WeatherAlert, ...]:
        """查当前生效预警。失败只记日志，不影响天气结果本身。

        预警只有和风有（Open-Meteo 没有中国官方预警数据），所以和风不可用时返回空。
        """
        if not self._config.alerts_enabled:
            return ()
        qweather = self._qweather
        if qweather is None:
            return ()
        if not await self._use_qweather():
            return ()
        try:
            alerts = await qweather.fetch_alerts(await self._http(), location)
        except QWeatherError as exc:
            logger.warning("预警查询失败，本次不展示预警：%s", exc.message)
            return ()
        self._state.failures = 0
        return alerts

    async def refresh_ambient(self) -> str | None:
        """合并同一配置版本的并发刷新，成功返回 None，失败返回原因。"""
        previous = self._ambient_attempt
        async with self._ambient_lock:
            revision = self._ambient_revision
            attempt = self._ambient_attempt
            if attempt is not None and attempt is not previous and attempt[0] == revision:
                return attempt[1]
            error = await self._refresh_ambient_impl(revision)
            if revision != self._ambient_revision:
                error = "刷新期间配置已变更，请重试"
            self._ambient_attempt = (revision, error)
            return error

    async def _refresh_ambient_impl(self, revision: int) -> str | None:
        """按配置的数据源取下数据并生成摘要。

        混合模式（默认）：先取 Open-Meteo 的昨日数据用来做温差对比，再用和风的
        实况和预报生成摘要；两边都拿不到时才保留上一次结果。
        """
        if not self._config.ambient_enabled:
            return "会话天气摘要已关闭"
        try:
            location = await self.resolve(None)
        except WeatherError as exc:
            logger.warning("环境天气：%s", exc)
            return "无法定位默认城市，详情见后台日志"

        if revision != self._ambient_revision:
            return
        mode = self._config.ambient_source
        payload = None
        if mode in ("mix", "openmeteo"):
            try:
                payload = await self._openmeteo.fetch_ambient(await self._http(), location)
            except OpenMeteoError as exc:
                logger.warning("环境天气（Open-Meteo）不可用：%s", exc)

        if revision != self._ambient_revision:
            return
        # 预警只有和风有。摘要明确选 Open-Meteo 时不碰和风，才对得上页面写的“不消耗和风额度”。
        alerts = (
            await self._soft_alerts(location) if mode in ("mix", "qweather") else ()
        )

        if revision != self._ambient_revision:
            return
        text = None
        if mode in ("mix", "qweather"):
            text = await self._ambient_from_qweather(location, payload, revision)
        if revision != self._ambient_revision:
            return
        if text is None and payload is not None:
            text = _format_ambient(location, payload)
        if text is None:
            logger.warning("环境天气刷新失败，保留上一次结果：没有可用的数据源")
            if self._ambient is not None:
                return "天气数据源暂不可用，已保留上次成功的摘要"
            return "天气数据源暂不可用，未能生成摘要"
        self._ambient = text
        self._ambient_alerts = alerts
        self._ambient_at = datetime.now()

    async def _ambient_from_qweather(
        self,
        location: GeoLocation,
        payload: dict[str, Any] | None,
        revision: int,
    ) -> str | None:
        """用和风的实况和预报拼摘要；昨日最高温借用 Open-Meteo 的数据。"""
        qweather = self._qweather
        if qweather is None:
            return None
        session = await self._http()
        # 实况和预报各占一次额度。
        if revision != self._ambient_revision or not await self._use_qweather():
            return None
        if revision != self._ambient_revision:
            return None
        try:
            now = await qweather.fetch_now(session, location)
        except QWeatherError as exc:
            if qweather is self._qweather:
                self._handle_qweather_error(exc)
            logger.warning("环境天气（和风）不可用：%s", exc)
            return None
        if revision != self._ambient_revision or not await self._use_qweather():
            return None
        if revision != self._ambient_revision:
            return None
        try:
            forecast = await qweather.fetch_daily(session, location, 2)
        except QWeatherError as exc:
            if qweather is self._qweather:
                self._handle_qweather_error(exc)
            logger.warning("环境天气（和风预报）不可用：%s", exc)
            return None
        return _format_ambient_qweather(location, now, forecast, _yesterday_high(payload))

    async def _today_sun(self) -> tuple[str, str]:
        """今天的日出日落时间（当地时间的 HH:MM），拿不到就返回空串。"""
        today = date.today()
        city = self._config.default_city
        cached = self._sun_of_day
        if cached is not None and cached[0] == today and cached[1] == city:
            return cached[2], cached[3]
        now = datetime.now()
        if self._sun_retry_at is not None and now < self._sun_retry_at:
            return "", ""
        try:
            forecast = await self.get_forecast(None, 1)
        except WeatherError:
            # 失败了别让页面每次轮询都重试，压十分钟再看。
            self._sun_retry_at = now + timedelta(minutes=10)
            return "", ""
        day = forecast.days[0] if forecast.days else None
        self._sun_of_day = (
            today,
            city,
            day.sunrise if day is not None else "",
            day.sunset if day is not None else "",
        )
        self._sun_retry_at = None
        return self._sun_of_day[2], self._sun_of_day[3]

    async def status_snapshot(self) -> dict[str, Any]:
        """给插件页面用的运行状态快照。"""
        quota_used = await self._quota.used_today() if self._quota is not None else 0
        cfg = self._config
        state = self._state
        available = self.qweather_enabled and state.available()
        blocked_until = state.disabled_until
        reason = state.reason
        if available and 0 < cfg.qweather_daily_limit <= quota_used:
            available = False
            blocked_until = datetime.combine(date.today() + timedelta(days=1), dt_time.min)
            reason = f"今天的和风调用已达本地上限 {cfg.qweather_daily_limit} 次"
        disabled_until = (
            blocked_until.strftime("%Y-%m-%d %H:%M:%S") if blocked_until else None
        )
        alerts = sorted(_active_alerts(self._ambient_alerts), key=alert_sort_key)
        sunrise, sunset = await self._today_sun()
        return {
            "default_city": cfg.default_city,
            "qweather_configured": self._qweather is not None,
            "qweather_api_host": cfg.qweather_api_host,
            "qweather_api_key_set": bool(cfg.qweather_api_key),
            "qweather_available": available,
            "qweather_reason": reason,
            "qweather_disabled_until": disabled_until,
            "quota_used": quota_used,
            "quota_limit": cfg.qweather_daily_limit,
            "max_forecast_days": cfg.max_forecast_days,
            "cache_ttl": cfg.cache_ttl,
            "cache_entries": len(self._cache._data),
            "geo_entries": len(self._geo_cache),
            "ambient_enabled": cfg.ambient_enabled,
            "ambient_refresh_minutes": cfg.ambient_refresh_minutes,
            "ambient_source": cfg.ambient_source,
            "alerts_enabled": cfg.alerts_enabled,
            "sunrise_enabled": cfg.sunrise_enabled,
            "sunrise": sunrise,
            "sunset": sunset,
            "ambient_text": strip_ambient_hint(self.ambient_text()),
            "ambient_at": (
                self._ambient_at.strftime("%Y-%m-%d %H:%M:%S")
                if self._ambient_at is not None
                else None
            ),
            "alerts": [
                {
                    "event": alert.event,
                    "level": alert.level,
                    "color": alert.color,
                    "color_name": alert_color_name(alert.color),
                    "headline": alert.headline,
                    "sender": alert.sender,
                    "expire_at": (
                        alert.expire_at.strftime("%m-%d %H:%M")
                        if alert.expire_at is not None
                        else None
                    ),
                }
                for alert in alerts
            ],
        }

    def ambient_text(self) -> str | None:
        """返回当前会话应注入的天气摘要，没有就返回 None。"""
        if not self._config.ambient_enabled or self._ambient is None:
            return None
        alerts = _active_alerts(self._ambient_alerts)
        parts = [self._ambient]
        if alerts:
            parts.append(_format_alert_brief(alerts))
        parts.append(_AMBIENT_HINT)
        return "。".join(parts) + "。"

    async def _use_qweather(self) -> bool:
        provider, quota, state = self._qweather, self._quota, self._state
        if provider is None or quota is None or not state.available():
            return False
        if not await quota.take():
            return False
        # 配额写入会让出事件循环，期间配置可能更换渠道或触发冷却。
        return provider is self._qweather and state.available()

    def _handle_qweather_error(self, exc: QWeatherError) -> None:
        now = datetime.now()
        if exc.kind == "quota":
            next_day = datetime.combine(date.today() + timedelta(days=1), dt_time.min)
            self._state.disabled_until = next_day
            self._state.reason = exc.message
            logger.warning("和风额度不足，已切换到备用数据源，次日零点恢复：%s", exc.message)
        elif exc.kind == "auth":
            self._state.disabled_until = now + timedelta(hours=6)
            self._state.reason = exc.message
            logger.error("和风认证失败，请检查 API Host 与 API Key 配置：%s", exc.message)
        elif exc.kind == "rate_limit":
            self._state.disabled_until = now + timedelta(seconds=60)
            self._state.reason = exc.message
            logger.warning("和风触发限流，冷却 60 秒后重试：%s", exc.message)
        else:
            self._state.failures += 1
            logger.warning("和风请求失败（%s）：%s", exc.kind, exc.message)
            if self._state.failures >= 3:
                self._state.disabled_until = now + timedelta(minutes=5)
                self._state.failures = 0
                logger.warning("和风连续失败 3 次，冷却 5 分钟")


def strip_ambient_hint(text: str | None) -> str | None:
    """去掉摘要末尾给模型看的引导句，状态页展示用。

    注入给模型的文本必须保留这句；页面展示时去掉，免得看起来像给用户的话。
    """
    if not text:
        return text
    marker = "。" + _AMBIENT_HINT
    if marker in text:
        return text.replace(marker, "")
    return text.replace(_AMBIENT_HINT, "")


def _clock(value: datetime | None) -> str:
    """观测时间缺失时给占位符，避免格式化层抛 AttributeError。"""
    return value.strftime("%H:%M") if value is not None else "--:--"


def _source_label(source: str) -> str:
    return {"qweather": "和风天气", "open-meteo": "Open-Meteo"}.get(source, source)


def _active_alerts(alerts: tuple[WeatherAlert, ...]) -> tuple[WeatherAlert, ...]:
    return tuple(alert for alert in alerts if not alert_expired(alert))


def _format_alert_line(alert: WeatherAlert) -> str:
    """单条预警压成一行，给工具返回值用。"""
    name = (alert.event or "天气") + (f"{alert.level}预警" if alert.level else "预警")
    extra: list[str] = []
    if alert.sender:
        extra.append(alert.sender)
    if alert.expire_at is not None:
        extra.append(f"有效至 {alert.expire_at.strftime('%m-%d %H:%M')}")
    line = name + ("（" + "，".join(extra) + "）" if extra else "")
    if alert.headline:
        line += f"：{alert.headline}"
    return line


def _format_alert_brief(alerts: tuple[WeatherAlert, ...]) -> str:
    """会话摘要里只放事件和颜色，不放全文，避免挤占提示词。"""
    items: list[str] = []
    for alert in alerts[:3]:
        name = (alert.event or "天气") + (f"{alert.level}预警" if alert.level else "预警")
        if alert.expire_at is not None:
            name += f"（有效至 {alert.expire_at.strftime('%m-%d %H:%M')}）"
        items.append(name)
    text = "⚠ " + "、".join(items)
    if len(alerts) > 3:
        text += f"，另 {len(alerts) - 3} 条"
    return text


def _wind_text(
    direction: str | None,
    scale: int | None,
    speed_kmh: float | None,
) -> str:
    parts: list[str] = []
    if direction:
        parts.append(f"{direction}风" + (f" {scale} 级" if scale is not None else ""))
    if speed_kmh is not None:
        parts.append(f"{speed_kmh:.1f} km/h")
    return "，".join(parts)


def format_now(now: WeatherNow) -> str:
    """把实况整理成模型友好的纯文本，不用 JSON。"""
    lines = [f"{_short_city(now.location.name)} 当前天气（{_clock(now.observed_at)}）"]
    temp_text = f"{now.temperature_c:.1f}°C" if now.temperature_c is not None else "暂无气温"
    lines.append(f"{now.text or '未知'}，{temp_text}")

    details: list[str] = []
    if now.feels_like_c is not None:
        # 档位基于取整值，和 README 的整数档位表一致：4.6 归「寒冷」，不是「严寒」。
        level = thermal_level(round(now.feels_like_c))
        details.append(
            f"体感 {now.feels_like_c:.1f}°C" + (f"（{level}）" if level else "")
        )
    if now.humidity_pct is not None:
        details.append(f"湿度 {now.humidity_pct:.0f}%")
    if details:
        lines.append("，".join(details))

    wind = _wind_text(now.wind_dir, now.wind_scale, now.wind_speed_kmh)
    if wind:
        lines.append(wind)

    metrics: list[str] = []
    if now.pressure_hpa is not None:
        metrics.append(f"气压 {now.pressure_hpa:.0f} hPa")
    if now.visibility_km is not None:
        metrics.append(f"能见度 {now.visibility_km:.1f} km")
    if metrics:
        lines.append("，".join(metrics))

    if now.precip_mm:
        lines.append(f"当前降水 {now.precip_mm:.1f} mm")
    if now.uv_index is not None:
        lines.append(f"紫外线指数 {now.uv_index:.0f}")

    alerts = _active_alerts(now.alerts)
    if alerts:
        lines.append("生效预警：")
        lines.extend(f"• {_format_alert_line(alert)}" for alert in alerts)

    lines.append(f"数据来源：{_source_label(now.source)}")
    return "\n".join(lines)


def format_forecast(forecast: WeatherForecast, show_sunrise: bool = True) -> str:
    lines = [f"{_short_city(forecast.location.name)} 未来 {len(forecast.days)} 天预报"]
    lines.extend(_format_day(day, show_sunrise) for day in forecast.days)
    lines.append(f"数据来源：{_source_label(forecast.source)}")
    return "\n".join(lines)


def _format_day(day: DailyForecast, show_sunrise: bool = True) -> str:
    weekday = _WEEKDAYS[day.day.weekday()]
    parts = [f"{day.day.strftime('%m-%d')} 周{weekday}"]

    if day.text_day and day.text_night and day.text_night != day.text_day:
        parts.append(f"{day.text_day}转{day.text_night}")
    else:
        parts.append(day.text_day or day.text_night or "未知")

    if day.temp_min_c is not None and day.temp_max_c is not None:
        parts.append(f"{day.temp_min_c:.0f}~{day.temp_max_c:.0f}°C")
    elif day.temp_max_c is not None:
        parts.append(f"最高 {day.temp_max_c:.0f}°C")

    if day.precip_prob_pct is not None:
        parts.append(f"降水概率 {day.precip_prob_pct:.0f}%")

    wind = _wind_text(day.wind_dir, day.wind_scale, None)
    if wind:
        parts.append(wind)

    if show_sunrise and (day.sunrise or day.sunset):
        parts.append(f"日出 {day.sunrise or '--'} 日落 {day.sunset or '--'}")

    return "  ".join(parts)


def _hour_label(point: HourlyPoint) -> str:
    return point.at.strftime("%H") if point.at is not None else "--"


def _is_wet(point: HourlyPoint) -> bool:
    """概率或雨量任一项达到门槛就算“有降水”，避免只有概率没雨量的数据被判成晴。"""
    if point.precip_prob_pct is not None and point.precip_prob_pct >= 30:
        return True
    return point.precip_mm is not None and point.precip_mm >= 0.1


def _hour_chunks(points: list[HourlyPoint], size: int = 3) -> list[list[HourlyPoint]]:
    return [points[i : i + size] for i in range(0, len(points), size)]


def _hour_span(first: HourlyPoint, last: HourlyPoint) -> str:
    """单点只写小时；跨天补「次日」，否则「22–00 时」会被读成同一天。"""
    if first is last:
        return f"{_hour_label(first)} 时"
    cross = (
        first.at is not None
        and last.at is not None
        and first.at.date() != last.at.date()
    )
    return f"{_hour_label(first)}–{'次日' if cross else ''}{_hour_label(last)} 时"


def _hour_chunk_line(chunk: list[HourlyPoint]) -> str:
    first, last = chunk[0], chunk[-1]
    label = _hour_span(first, last)

    temps = [p.temperature_c for p in chunk if p.temperature_c is not None]
    if temps:
        low, high = min(temps), max(temps)
        if _fmt_temp(low) == _fmt_temp(high):
            label += f"  {_fmt_temp(high)}°C"
        else:
            label += f"  {_fmt_temp(low)}~{_fmt_temp(high)}°C"

    # 一格里有雨天就写雨天，否则用第一个有效天气。
    wet_texts = [p.text for p in chunk if p.text and _is_wet(p)]
    texts = wet_texts or [p.text for p in chunk if p.text]
    if texts:
        label += f"  {texts[0]}"

    probs = [p.precip_prob_pct for p in chunk if p.precip_prob_pct is not None]
    if probs:
        label += f"  降水 {max(probs)}%"
    amount = sum(p.precip_mm or 0.0 for p in chunk)
    if amount >= 0.1:
        label += f" {amount:.1f} mm"
    return label


def format_hourly(forecast: HourlyForecast) -> str:
    """逐小时预报：先给一句关于降水的结论，再按 3 小时分段概览。

    模型最常问的是“今天下午会不会下雨”，所以结论行必须能直接回答，
    不宜让模型自己去扫 24 行数字。
    """
    points = [p for p in forecast.hours if p.at is not None]
    if not points:
        points = list(forecast.hours)
    if not points:
        return "逐小时预报：没有可用数据"

    city = _short_city(forecast.location.name)
    start = points[0].at
    span = (
        f"{start.strftime('%m-%d %H:%M')} 起 {len(points)} 小时"
        if start is not None
        else f"未来 {len(points)} 小时"
    )
    lines = [f"{city} 逐小时降水（{span}）"]

    wet = [p for p in points if _is_wet(p)]
    probs = [p.precip_prob_pct for p in points if p.precip_prob_pct is not None]
    amounts = [p.precip_mm for p in points if p.precip_mm is not None]

    if wet:
        first, last = wet[0], wet[-1]
        window = _hour_span(first, last)
        peak = max(wet, key=lambda p: (p.precip_prob_pct or 0, p.precip_mm or 0.0))
        conclusion = f"结论：未来 {len(points)} 小时有降水，集中在 {window}"
        if peak.precip_prob_pct is not None:
            conclusion += f"，最高概率 {peak.precip_prob_pct}%"
        total = sum(p.precip_mm or 0.0 for p in points)
        if total >= 0.1:
            conclusion += f"，预计累计 {total:.1f} mm"
        lines.append(conclusion + "。")
    elif probs:
        conclusion = f"结论：未来 {len(points)} 小时无明显降水"
        conclusion += f"，降水概率最高 {max(probs)}%"
        lines.append(conclusion + "。")
    elif amounts:
        # 数据源不提供降水概率（和风逐小时该字段实测恒为 0，已在解析层置 None），
        # 只能按雨量下结论，不写任何概率数字。
        lines.append(f"结论：未来 {len(points)} 小时无明显降水。")
    else:
        lines.append(
            f"结论：未来 {len(points)} 小时降水数据不可用，暂无法判断是否下雨。"
        )

    lines.append("分段概览：")
    lines.extend(_hour_chunk_line(chunk) for chunk in _hour_chunks(points))
    lines.append(f"数据来源：{_source_label(forecast.source)}")
    return "\n".join(lines)


def _to_float(value: Any) -> float | None:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _fmt_temp(value: float) -> str:
    """温度取整显示，并把 -0 归成 0。"""
    number = round(value)
    return "0" if number == 0 else f"{number:d}"


def _short_city(name: str) -> str:
    """把 geocoding 返回的“北京市”收成“北京”。"""
    for suffix in ("市辖区", "市", "区", "县", "旗", "盟"):
        if name.endswith(suffix) and len(name) > len(suffix) + 1:
            return name[: -len(suffix)]
    return name


def _today_index(payload: dict[str, Any] | None) -> int | None:
    """返回 daily.time 里"今天"的下标。

    正常情况下响应带 past_days=1，今天固定在下标 1；但上游一旦不认 past_days
    或返回的日期整体平移，按下标硬取就会把明天的温度当成今天显示——这种错不
    报错，只是数字悄悄偏了一天。所以优先按日期找，找不到才由调用方退回下标 1。
    """
    times = (payload or {}).get("daily", {}).get("time") or []
    today = date.today().isoformat()
    return times.index(today) if today in times else None


def _yesterday_high(payload: dict[str, Any] | None) -> float | None:
    """从 Open-Meteo 的环境响应里取昨日最高温。"""
    if not payload:
        return None
    daily = payload.get("daily") or {}
    highs = daily.get("temperature_2m_max") or []
    index = _today_index(payload)
    if index is None or index < 1 or index - 1 >= len(highs):
        return None
    return _to_float(highs[index - 1])


def _format_ambient_qweather(
    location: GeoLocation,
    now: WeatherNow,
    forecast: WeatherForecast,
    yesterday_high: float | None = None,
) -> str | None:
    """用和风的实况和预报生成会话摘要，结构跟 Open-Meteo 版保持一致。"""
    temp = now.temperature_c
    if temp is None:
        return None
    parts = [f"{_short_city(location.name)} {datetime.now().strftime('%m-%d %H:%M')}"]

    line = f"{now.text or '未知'} {_fmt_temp(temp)}°C"
    details: list[str] = []
    if now.feels_like_c is not None:
        # 档位按取整后的值判：4.5 显示成「体感 5°C，严寒」就是矛盾的。
        level = thermal_level(round(now.feels_like_c))
        if abs(now.feels_like_c - temp) >= 2:
            details.append(f"体感 {_fmt_temp(now.feels_like_c)}°C" + (f"，{level}" if level else ""))
        elif level:
            details.append(level)
    if now.humidity_pct is not None:
        details.append(f"湿度 {round(now.humidity_pct):d}%")
    if now.wind_dir and now.wind_speed_kmh is not None and now.wind_speed_kmh >= 20:
        scale = now.wind_scale
        if scale is None:
            scale = beaufort_from_kmh(now.wind_speed_kmh)
        if scale is not None:
            details.append(f"{now.wind_dir}风 {scale} 级")
    if details:
        line += "（" + "，".join(details) + "）"
    parts.append(line)

    days = forecast.days
    today = days[0] if len(days) > 0 else None
    tomorrow = days[1] if len(days) > 1 else None
    if today is not None and today.temp_max_c is not None and today.temp_min_c is not None:
        parts.append(f"今日 {_fmt_temp(today.temp_min_c)}~{_fmt_temp(today.temp_max_c)}°C")
    if tomorrow is not None and tomorrow.temp_max_c is not None and tomorrow.temp_min_c is not None:
        text = (tomorrow.text_day or "").strip()
        parts.append(
            f"明日 {_fmt_temp(tomorrow.temp_min_c)}~{_fmt_temp(tomorrow.temp_max_c)}°C {text}".rstrip()
        )
    if yesterday_high is not None and today is not None and today.temp_max_c is not None:
        delta = today.temp_max_c - yesterday_high
        if abs(delta) >= 3:
            parts.append(
                f"今日最高温较昨日{'高' if delta > 0 else '低'} {round(abs(delta)):d}°C"
            )

    return "[环境天气] " + "。".join(parts)


def _format_ambient(
    location: GeoLocation,
    payload: dict[str, Any],
) -> str | None:
    """把一次 Open-Meteo 响应整理成一行会话上下文。

    请求时带 past_days=1、forecast_days=2，所以 daily 的 0/1/2 分别是昨天、今天、明天。
    """
    current = payload.get("current") or {}
    temp = _to_float(current.get("temperature_2m"))
    if temp is None:
        return None

    daily = payload.get("daily") or {}
    times = daily.get("time") or []
    highs = daily.get("temperature_2m_max") or []
    lows = daily.get("temperature_2m_min") or []
    codes = daily.get("weather_code") or []

    # 今天是几号按日期查，查不到才退回"下标 1"的老假设（海外城市日期可能与服务器不同）。
    today_at = _today_index(payload)
    base = 1 if today_at is None else today_at

    def pick(offset: int) -> tuple[float | None, float | None, Any] | None:
        index = base + offset
        if index < 0 or index >= len(times):
            return None
        high = _to_float(highs[index]) if index < len(highs) else None
        low = _to_float(lows[index]) if index < len(lows) else None
        code = codes[index] if index < len(codes) else None
        return high, low, code

    parts = [f"{_short_city(location.name)} {datetime.now().strftime('%m-%d %H:%M')}"]

    line = f"{wmo_text(current.get('weather_code'))} {_fmt_temp(temp)}°C"
    details: list[str] = []
    humidity = _to_float(current.get("relative_humidity_2m"))
    speed = _to_float(current.get("wind_speed_10m"))
    feels = _to_float(current.get("apparent_temperature"))
    if feels is None:
        feels = compute_feels_like(temp, humidity, speed)
    if feels is not None:
        # 同 _format_ambient_qweather：档位按取整后的值判，和显示出来的温度保持一致。
        level = thermal_level(round(feels))
        if abs(feels - temp) >= 2:
            details.append(f"体感 {_fmt_temp(feels)}°C" + (f"，{level}" if level else ""))
        elif level:
            details.append(level)
    if humidity is not None:
        details.append(f"湿度 {round(humidity):d}%")
    direction = degree_to_compass(_to_float(current.get("wind_direction_10m")))
    if direction and speed is not None and speed >= 20:
        details.append(f"{direction}风 {beaufort_from_kmh(speed)} 级")
    if details:
        line += "（" + "，".join(details) + "）"
    parts.append(line)

    today = pick(0)
    tomorrow = pick(1)
    yesterday = pick(-1)
    if today and today[0] is not None and today[1] is not None:
        parts.append(f"今日 {_fmt_temp(today[1])}~{_fmt_temp(today[0])}°C")
    if tomorrow and tomorrow[0] is not None and tomorrow[1] is not None:
        parts.append(
            f"明日 {_fmt_temp(tomorrow[1])}~{_fmt_temp(tomorrow[0])}°C {wmo_text(tomorrow[2])}"
        )
    if yesterday and yesterday[0] is not None and today and today[0] is not None:
        delta = today[0] - yesterday[0]
        if abs(delta) >= 3:
            parts.append(
                f"今日最高温较昨日{'高' if delta > 0 else '低'} {round(abs(delta)):d}°C"
            )

    return "[环境天气] " + "。".join(parts)
