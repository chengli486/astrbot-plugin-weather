"""Open-Meteo 免费渠道。

不需要 key 也不需要注册，城市解析也走它的 geocoding 接口，
这样和风的额度只花在天气请求上。
"""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta, timezone
from typing import Any

import aiohttp

from ..models import (
    DailyForecast,
    GeoLocation,
    HourlyForecast,
    HourlyPoint,
    WeatherForecast,
    WeatherNow,
    beaufort_from_kmh,
    compute_feels_like,
    degree_to_compass,
)

_GEOCODE_URL = "https://geocoding-api.open-meteo.com/v1/search"
_FORECAST_URL = "https://api.open-meteo.com/v1/forecast"

_CURRENT_FIELDS = (
    "temperature_2m,relative_humidity_2m,apparent_temperature,precipitation,"
    "weather_code,wind_speed_10m,wind_direction_10m,wind_gusts_10m,"
    "surface_pressure,visibility,uv_index"
)
_DAILY_FIELDS = (
    "weather_code,temperature_2m_max,temperature_2m_min,"
    "precipitation_probability_max,precipitation_sum,"
    "wind_speed_10m_max,wind_direction_10m_dominant,uv_index_max,sunrise,sunset"
)
# 会话摘要只要温度、体感、湿度、风和天气码。带上 past_days 时，
# surface_pressure / visibility 这类字段会让 Open-Meteo 计算超时（实测 20s+），所以单独一份精简列表。
_AMBIENT_CURRENT_FIELDS = (
    "temperature_2m,apparent_temperature,relative_humidity_2m,"
    "weather_code,wind_speed_10m,wind_direction_10m"
)

# WMO 天气代码 → 中文。Open-Meteo 只给代码，和风直接给文本。
_WMO_TEXT = {
    0: "晴",
    1: "晴间多云",
    2: "多云",
    3: "阴",
    45: "雾",
    48: "冻雾",
    51: "小毛毛雨",
    53: "毛毛雨",
    55: "大毛毛雨",
    56: "冻毛毛雨",
    57: "强冻毛毛雨",
    61: "小雨",
    63: "中雨",
    65: "大雨",
    66: "冻雨",
    67: "强冻雨",
    71: "小雪",
    73: "中雪",
    75: "大雪",
    77: "米雪",
    80: "小阵雨",
    81: "阵雨",
    82: "强阵雨",
    85: "小阵雪",
    86: "强阵雪",
    95: "雷阵雨",
    96: "雷阵雨伴冰雹",
    99: "强雷阵雨伴冰雹",
}


class OpenMeteoError(Exception):
    """Open-Meteo 请求失败或返回不可用数据。

    kind="timeout" 时说明是链路层面的超时：重试或换个城市名都不会更好，
    调用方应当直接放弃，而不是每个候选名都再等一个超时周期。
    """

    def __init__(self, message: str, kind: str = "") -> None:
        super().__init__(message)
        self.message = message
        self.kind = kind


def wmo_text(code: Any) -> str:
    try:
        return _WMO_TEXT.get(int(code), "未知天气")
    except (TypeError, ValueError):
        return "未知天气"


def _num(value: Any) -> float | None:
    if value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _int(value: Any) -> int | None:
    number = _num(value)
    return None if number is None else int(round(number))


def _local_dt(value: Any, tz: timezone) -> datetime | None:
    """timezone=auto 返回不带偏移的本地时间，这里补上时区。"""
    if not value:
        return None
    try:
        return datetime.fromisoformat(str(value)).replace(tzinfo=tz)
    except ValueError:
        return None


def _hhmm(value: Any) -> str:
    if not value:
        return ""
    text = str(value)
    return text[11:16] if len(text) >= 16 else ""


class OpenMeteoProvider:
    """Open-Meteo。免费无 key，作为和风不可用时的兜底。"""

    source = "open-meteo"

    def __init__(self, *, timeout: float = 10.0, geocode_timeout: float = 6.0) -> None:
        self._timeout = timeout
        self._geocode_timeout = geocode_timeout

    async def geocode(
        self, session: aiohttp.ClientSession, query: str
    ) -> GeoLocation | None:
        payload = await self._get(
            session,
            _GEOCODE_URL,
            {"name": query, "count": 1, "language": "zh", "format": "json"},
            timeout=self._geocode_timeout,
        )
        results = payload.get("results") or []
        if not results:
            return None
        item = results[0]
        lat = _num(item.get("latitude"))
        lon = _num(item.get("longitude"))
        if lat is None or lon is None:
            return None
        return GeoLocation(
            name=str(item.get("name") or query),
            latitude=lat,
            longitude=lon,
            admin1=str(item.get("admin1") or ""),
            country_code=str(item.get("country_code") or ""),
        )

    async def fetch_now(
        self, session: aiohttp.ClientSession, location: GeoLocation
    ) -> WeatherNow:
        payload = await self._forecast(
            session,
            location,
            {"current": _CURRENT_FIELDS},
        )
        current = payload.get("current") or {}
        temp = _num(current.get("temperature_2m"))
        if temp is None:
            raise OpenMeteoError("Open-Meteo 实况缺少温度")

        tz = _tz_from(payload)
        speed_kmh = _num(current.get("wind_speed_10m"))
        visibility_m = _num(current.get("visibility"))
        humidity = _int(current.get("relative_humidity_2m"))

        # Open-Meteo 一般会给 apparent_temperature；缺了就用气温 + 湿度 + 风速自己算。
        feels = _num(current.get("apparent_temperature"))
        if feels is None:
            feels = compute_feels_like(temp, humidity, speed_kmh)

        return WeatherNow(
            location=location,
            text=wmo_text(current.get("weather_code")),
            temperature_c=round(temp, 1),
            observed_at=_local_dt(current.get("time"), tz),
            feels_like_c=feels,
            humidity_pct=humidity,
            wind_dir=degree_to_compass(_num(current.get("wind_direction_10m"))),
            wind_scale=beaufort_from_kmh(speed_kmh),
            wind_speed_kmh=None if speed_kmh is None else round(speed_kmh, 1),
            precip_mm=_num(current.get("precipitation")),
            pressure_hpa=_num(current.get("surface_pressure")),
            visibility_km=None if visibility_m is None else round(visibility_m / 1000, 1),
            uv_index=_int(current.get("uv_index")),
            source=self.source,
        )

    async def fetch_daily(
        self,
        session: aiohttp.ClientSession,
        location: GeoLocation,
        days: int,
    ) -> WeatherForecast:
        payload = await self._forecast(
            session,
            location,
            {"daily": _DAILY_FIELDS, "forecast_days": str(max(1, min(days, 16)))},
        )
        daily = payload.get("daily") or {}
        times = daily.get("time") or []
        if not times:
            raise OpenMeteoError("Open-Meteo 预报没有任何日期")

        codes = daily.get("weather_code") or []
        highs = daily.get("temperature_2m_max") or []
        lows = daily.get("temperature_2m_min") or []
        probs = daily.get("precipitation_probability_max") or []
        sums = daily.get("precipitation_sum") or []
        winds = daily.get("wind_speed_10m_max") or []
        wind_dirs = daily.get("wind_direction_10m_dominant") or []
        uvs = daily.get("uv_index_max") or []
        sunrises = daily.get("sunrise") or []
        sunsets = daily.get("sunset") or []

        result: list[DailyForecast] = []
        for index, raw_day in enumerate(times):
            high = _num(highs[index] if index < len(highs) else None)
            low = _num(lows[index] if index < len(lows) else None)
            if high is None or low is None:
                continue
            try:
                day = datetime.fromisoformat(str(raw_day)).date()
            except ValueError:
                continue
            speed_kmh = _num(winds[index] if index < len(winds) else None)
            result.append(
                DailyForecast(
                    day=day,
                    text_day=wmo_text(codes[index] if index < len(codes) else None),
                    temp_max_c=round(high, 1),
                    temp_min_c=round(low, 1),
                    precip_prob_pct=_int(probs[index] if index < len(probs) else None),
                    precip_mm=_num(sums[index] if index < len(sums) else None),
                    wind_dir=degree_to_compass(
                        _num(wind_dirs[index] if index < len(wind_dirs) else None)
                    ),
                    wind_scale=beaufort_from_kmh(speed_kmh),
                    uv_index_max=_int(uvs[index] if index < len(uvs) else None),
                    sunrise=_hhmm(sunrises[index] if index < len(sunrises) else None),
                    sunset=_hhmm(sunsets[index] if index < len(sunsets) else None),
                )
            )

        if not result:
            raise OpenMeteoError("Open-Meteo 预报解析后没有可用日期")
        return WeatherForecast(
            location=location, days=tuple(result), source=self.source
        )

    async def fetch_hourly(
        self,
        session: aiohttp.ClientSession,
        location: GeoLocation,
        hours: int,
    ) -> HourlyForecast:
        wanted = max(1, min(hours, 24))
        payload = await self._forecast(
            session,
            location,
            {
                "hourly": (
                    "precipitation_probability,precipitation,weather_code,"
                    "temperature_2m,apparent_temperature,relative_humidity_2m,"
                    "wind_speed_10m,wind_direction_10m"
                ),
                "forecast_hours": str(wanted),
            },
        )
        hourly = payload.get("hourly") or {}
        times = hourly.get("time") or []
        if not times:
            raise OpenMeteoError("Open-Meteo 逐小时预报没有任何时间点")

        tz = _tz_from(payload)
        probs = hourly.get("precipitation_probability") or []
        amounts = hourly.get("precipitation") or []
        codes = hourly.get("weather_code") or []
        temps = hourly.get("temperature_2m") or []
        feels = hourly.get("apparent_temperature") or []
        hums = hourly.get("relative_humidity_2m") or []
        winds = hourly.get("wind_speed_10m") or []
        dirs = hourly.get("wind_direction_10m") or []

        result: list[HourlyPoint] = []
        for index, raw_time in enumerate(times[:wanted]):
            speed_kmh = _num(winds[index] if index < len(winds) else None)
            result.append(
                HourlyPoint(
                    at=_local_dt(raw_time, tz),
                    text=wmo_text(codes[index] if index < len(codes) else None),
                    temperature_c=_num(temps[index] if index < len(temps) else None),
                    precip_prob_pct=_int(probs[index] if index < len(probs) else None),
                    precip_mm=_num(amounts[index] if index < len(amounts) else None),
                    feels_like_c=_num(feels[index] if index < len(feels) else None),
                    humidity_pct=_int(hums[index] if index < len(hums) else None),
                    wind_dir=degree_to_compass(
                        _num(dirs[index] if index < len(dirs) else None)
                    ),
                    wind_scale=beaufort_from_kmh(speed_kmh),
                    wind_speed_kmh=speed_kmh,
                )
            )

        if not result:
            raise OpenMeteoError("Open-Meteo 逐小时预报解析后没有可用数据")
        return HourlyForecast(location=location, hours=tuple(result), source=self.source)

    async def fetch_ambient(
        self,
        session: aiohttp.ClientSession,
        location: GeoLocation,
    ) -> dict[str, Any]:
        """一次请求拿实况和昨天/今天/明天的最高最低温，供会话环境摘要使用。

        Open-Meteo 偶尔会在建连阶段慢到超时，后台刷新重试一次即可救回来。
        """
        params = {
            "current": _AMBIENT_CURRENT_FIELDS,
            "daily": "temperature_2m_max,temperature_2m_min,weather_code",
            "past_days": "1",
            "forecast_days": "2",
        }
        last: OpenMeteoError | None = None
        for attempt in range(2):
            try:
                return await self._forecast(session, location, params)
            except OpenMeteoError as exc:
                last = exc
                if attempt == 0:
                    await asyncio.sleep(0.5)
        assert last is not None
        raise last

    async def _forecast(
        self,
        session: aiohttp.ClientSession,
        location: GeoLocation,
        extra: dict[str, str],
    ) -> dict[str, Any]:
        params = {
            "latitude": f"{location.latitude:.2f}",
            "longitude": f"{location.longitude:.2f}",
            "timezone": "auto",
            "wind_speed_unit": "kmh",
            **extra,
        }
        return await self._get(session, _FORECAST_URL, params)

    async def _get(
        self,
        session: aiohttp.ClientSession,
        url: str,
        params: dict[str, str],
        timeout: float | None = None,
    ) -> dict[str, Any]:
        try:
            async with session.get(
                url,
                params=params,
                timeout=aiohttp.ClientTimeout(
                    total=self._timeout if timeout is None else timeout
                ),
            ) as resp:
                body = await resp.text()
                status = resp.status
        except TimeoutError as exc:
            raise OpenMeteoError(f"Open-Meteo 请求超时：{exc}", "timeout") from exc
        except aiohttp.ClientError as exc:
            raise OpenMeteoError(f"Open-Meteo 请求失败：{exc}", "network") from exc

        if status != 200:
            raise OpenMeteoError(f"Open-Meteo {status}：{body[:200]}", "http")
        try:
            data = json.loads(body)
        except json.JSONDecodeError as exc:
            raise OpenMeteoError(f"Open-Meteo 返回非 JSON：{body[:200]}", "parse") from exc
        if not isinstance(data, dict):
            raise OpenMeteoError(f"Open-Meteo 返回结构异常：{body[:200]}", "parse")
        return data


def _tz_from(payload: dict[str, Any]) -> timezone:
    offset = _num(payload.get("utc_offset_seconds"))
    if offset is None:
        return timezone.utc
    return timezone(timedelta(seconds=int(offset)))
