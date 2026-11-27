"""和风天气 v1 接口适配器。

不 import astrbot：配额、缓存、降级都在上层门面处理，
这里只负责发请求、认错误、把响应翻成 models 里的结构。
"""

from __future__ import annotations

import json
from datetime import datetime
from typing import Any

import aiohttp

from ..models import (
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
)

_API_ROOT = "/weather/v1"
_ALERT_ROOT = "/weatheralert/v1"

# 和风 error.type 末尾的锚点 → 上层处理策略。
_ERROR_KIND = {
    "unauthorized": "auth",
    "invalid-host": "auth",
    "forbidden": "auth",
    "account-suspension": "auth",
    "deprecated": "auth",
    "no-credit": "quota",
    "overdue": "quota",
    "over-monthly-limit": "quota",
    "too-many-requests": "rate_limit",
    "no-such-location": "location",
    "data-not-available": "location",
    "invalid-parameter": "bad_request",
    "missing-parameter": "bad_request",
    "security-restriction": "bad_request",
    "unknown-error": "transient",
}


class QWeatherError(Exception):
    """和风请求失败。

    kind 给门面分流用：auth / quota / rate_limit / transient / location / bad_request。
    """

    def __init__(
        self,
        kind: str,
        message: str,
        *,
        status: int | None = None,
        code: str = "",
    ) -> None:
        super().__init__(message)
        self.kind = kind
        self.message = message
        self.status = status
        self.code = code


def _normalize_host(host: str) -> str:
    host = host.strip().rstrip("/")
    if not host:
        raise ValueError("qweather api host 为空")
    if not host.startswith(("http://", "https://")):
        host = f"https://{host}"
    return host


def _parse_dt(value: str | None) -> datetime | None:
    """和风在 localTime=true 下给带偏移的 ISO 时间，直接 fromisoformat 即可。"""
    if not value:
        return None
    try:
        return datetime.fromisoformat(value)
    except ValueError:
        return None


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


def _hhmm(value: str | None) -> str:
    moment = _parse_dt(value)
    return "" if moment is None else moment.strftime("%H:%M")


def _kind_from_status(status: int) -> str:
    if status in (401, 403):
        return "auth"
    if status == 429:
        return "rate_limit"
    if status >= 500:
        return "transient"
    return "bad_request"


class QWeatherProvider:
    """和风天气。所有方法失败时抛 QWeatherError，不吞异常。"""

    source = "qweather"

    def __init__(
        self,
        host: str,
        api_key: str,
        *,
        timeout: float = 10.0,
    ) -> None:
        self._host = _normalize_host(host)
        self._api_key = api_key.strip()
        self._timeout = timeout

    async def fetch_now(
        self,
        session: aiohttp.ClientSession,
        location: GeoLocation,
    ) -> WeatherNow:
        payload = await self._get(
            session,
            f"{_API_ROOT}/current/{round(location.latitude, 2)}/{round(location.longitude, 2)}",
            {"localTime": "true", "lang": "zh"},
        )
        return self._parse_now(payload, location)

    async def fetch_daily(
        self,
        session: aiohttp.ClientSession,
        location: GeoLocation,
        days: int,
    ) -> WeatherForecast:
        payload = await self._get(
            session,
            f"{_API_ROOT}/daily/{round(location.latitude, 2)}/{round(location.longitude, 2)}",
            {"days": str(max(1, min(days, 10))), "localTime": "true", "lang": "zh"},
        )
        return self._parse_daily(payload, location)

    async def fetch_hourly(
        self,
        session: aiohttp.ClientSession,
        location: GeoLocation,
        hours: int,
    ) -> HourlyForecast:
        wanted = max(1, min(hours, 24))
        payload = await self._get(
            session,
            f"{_API_ROOT}/hourly/{round(location.latitude, 2)}/{round(location.longitude, 2)}",
            {"hours": str(wanted), "localTime": "true", "lang": "zh"},
        )
        return self._parse_hourly(payload, location, wanted)

    async def fetch_alerts(
        self,
        session: aiohttp.ClientSession,
        location: GeoLocation,
    ) -> tuple[WeatherAlert, ...]:
        payload = await self._get(
            session,
            f"{_ALERT_ROOT}/current/{round(location.latitude, 2)}/{round(location.longitude, 2)}",
            {"localTime": "true", "lang": "zh"},
        )
        return self._parse_alerts(payload)

    async def geocode(
        self, session: aiohttp.ClientSession, query: str
    ) -> GeoLocation | None:
        """城市搜索，作为 Open-Meteo geocoding 的兜底。

        返回结构还是旧格式（`code` + `location[]`），和天气接口的 v1 不同，
        所以这里单独判断 `code`，不走 `_error_from_body`。
        """
        payload = await self._get(
            session,
            "/geo/v2/city/lookup",
            {"location": query, "range": "cn", "number": "1", "lang": "zh"},
        )
        code = str(payload.get("code") or "200")
        if code != "200":
            kind = _kind_from_status(int(code)) if code.isdigit() else "transient"
            raise QWeatherError(kind, f"和风城市搜索失败（{code}）")
        items = payload.get("location") or []
        if not items or not isinstance(items[0], dict):
            return None
        item = items[0]
        lat = _num(item.get("lat"))
        lon = _num(item.get("lon"))
        if lat is None or lon is None:
            return None
        country = str(item.get("country") or "")
        return GeoLocation(
            name=str(item.get("name") or query),
            latitude=lat,
            longitude=lon,
            admin1=str(item.get("adm1") or ""),
            country_code="CN" if country == "中国" else country,
        )

    async def _get(
        self,
        session: aiohttp.ClientSession,
        path: str,
        params: dict[str, str],
    ) -> dict[str, Any]:
        url = f"{self._host}{path}"
        headers = {"X-QW-Api-Key": self._api_key}
        try:
            async with session.get(
                url,
                params=params,
                headers=headers,
                timeout=aiohttp.ClientTimeout(total=self._timeout),
            ) as resp:
                body = await resp.text()
                status = resp.status
        except TimeoutError as exc:
            raise QWeatherError("transient", f"和风请求超时：{exc}") from exc
        except aiohttp.ClientError as exc:
            raise QWeatherError("transient", f"和风请求失败：{exc}") from exc

        if status == 200:
            try:
                data = json.loads(body)
            except json.JSONDecodeError as exc:
                raise QWeatherError(
                    "transient", f"和风返回非 JSON：{body[:200]}"
                ) from exc
            if not isinstance(data, dict):
                raise QWeatherError("transient", f"和风返回结构异常：{body[:200]}")
            return data

        raise self._error_from_body(status, body)

    @staticmethod
    def _error_from_body(status: int, body: str) -> QWeatherError:
        code = ""
        detail = body[:200]
        try:
            parsed = json.loads(body)
            error = parsed.get("error") or {}
            raw_type = str(error.get("type") or "")
            if "#" in raw_type:
                code = raw_type.rsplit("#", 1)[-1]
            detail = str(error.get("detail") or error.get("title") or detail)
        except (json.JSONDecodeError, AttributeError, TypeError):
            pass

        kind = _ERROR_KIND.get(code) or _kind_from_status(status)
        message = f"和风 {status} {code}: {detail}".strip()
        return QWeatherError(kind, message, status=status, code=code)

    def _parse_now(self, payload: dict[str, Any], location: GeoLocation) -> WeatherNow:
        condition = payload.get("condition") or {}
        temperature = payload.get("temperature") or {}
        feels_like = payload.get("feelsLike") or {}
        wind = payload.get("wind") or {}
        direction = wind.get("direction") or {}
        speed = wind.get("speed") or {}
        precipitation = payload.get("precipitation") or {}
        amount = precipitation.get("amount") or {}

        temp_c = _num(temperature.get("value"))
        if temp_c is None:
            raise QWeatherError("transient", "和风实况缺少温度字段")

        humidity = _num(payload.get("humidity"))
        humidity_pct = None if humidity is None else int(round(humidity * 100))
        speed_ms = _num(speed.get("value"))
        speed_kmh = None if speed_ms is None else speed_ms * 3.6
        speed_kmh = None if speed_kmh is None else round(speed_kmh, 1)
        visibility_m = _num((payload.get("visibility") or {}).get("value"))

        # 和风通常自带 feelsLike；缺了就用气温 + 湿度 + 风速自己算。
        feels = _num(feels_like.get("value"))
        if feels is None:
            feels = compute_feels_like(temp_c, humidity_pct, speed_kmh)

        return WeatherNow(
            location=location,
            text=str(condition.get("text") or ""),
            temperature_c=round(temp_c, 1),
            observed_at=_parse_dt(payload.get("validTime")),
            feels_like_c=feels,
            humidity_pct=humidity_pct,
            wind_dir=degree_to_compass(_num(direction.get("degree"))),
            wind_scale=_int(wind.get("scale")) or beaufort_from_kmh(speed_kmh),
            wind_speed_kmh=speed_kmh,
            precip_mm=_num(amount.get("value")),
            pressure_hpa=_num((payload.get("pressure") or {}).get("value")),
            visibility_km=None if visibility_m is None else round(visibility_m / 1000, 1),
            uv_index=_int(payload.get("uvIndex")),
            source=self.source,
        )

    def _parse_daily(
        self, payload: dict[str, Any], location: GeoLocation
    ) -> WeatherForecast:
        raw_days = payload.get("days") or []
        days: list[DailyForecast] = []

        for item in raw_days:
            if not isinstance(item, dict):
                continue
            start = _parse_dt(item.get("forecastStartTime"))
            day_max = _num((item.get("temperatureMax") or {}).get("value"))
            day_min = _num((item.get("temperatureMin") or {}).get("value"))
            if start is None or day_max is None or day_min is None:
                continue

            daytime = item.get("daytime") or {}
            nighttime = item.get("nighttime") or {}
            astro = item.get("astro") or {}
            day_condition = daytime.get("condition") or {}
            night_condition = nighttime.get("condition") or {}
            day_precip = daytime.get("precipitation") or {}
            night_precip = nighttime.get("precipitation") or {}
            wind = daytime.get("wind") or {}
            direction = wind.get("direction") or {}
            speed = wind.get("speed") or {}

            probability = _num(day_precip.get("probability"))
            day_amount = _num((day_precip.get("amount") or {}).get("value")) or 0.0
            night_amount = _num((night_precip.get("amount") or {}).get("value")) or 0.0
            speed_ms = _num(speed.get("value"))
            speed_kmh = None if speed_ms is None else speed_ms * 3.6

            days.append(
                DailyForecast(
                    day=start.date(),
                    text_day=str(day_condition.get("text") or ""),
                    temp_max_c=round(day_max, 1),
                    temp_min_c=round(day_min, 1),
                    text_night=str(night_condition.get("text") or ""),
                    precip_prob_pct=(
                        None if probability is None else int(round(probability * 100))
                    ),
                    precip_mm=round(day_amount + night_amount, 1),
                    wind_dir=degree_to_compass(_num(direction.get("degree"))),
                    wind_scale=(
                        _int(wind.get("scale")) or beaufort_from_kmh(speed_kmh)
                    ),
                    uv_index_max=_int(item.get("uvIndexMax")),
                    sunrise=_hhmm(astro.get("sunrise")),
                    sunset=_hhmm(astro.get("sunset")),
                )
            )

        if not days:
            raise QWeatherError("transient", "和风预报没有任何可用日期")
        return WeatherForecast(
            location=location, days=tuple(days), source=self.source
        )

    def _parse_hourly(
        self,
        payload: dict[str, Any],
        location: GeoLocation,
        wanted: int,
    ) -> HourlyForecast:
        raw = payload.get("hours") or []
        points: list[HourlyPoint] = []
        for item in raw[:wanted]:
            if not isinstance(item, dict):
                continue
            condition = item.get("condition") or {}
            temperature = item.get("temperature") or {}
            precipitation = item.get("precipitation") or {}
            amount = precipitation.get("amount") or {}
            feels = (item.get("feelsLike") or {}).get("value")
            # humidity 实测是 0–1 小数（如 0.48），统一乘 100 转成整数百分比。
            humidity = _num(item.get("humidity"))
            wind = item.get("wind") or {}
            wind_degree = _num((wind.get("direction") or {}).get("degree"))
            wind_scale = wind.get("scale")
            speed_ms = _num((wind.get("speed") or {}).get("value"))
            points.append(
                HourlyPoint(
                    at=_parse_dt(item.get("forecastTime")),
                    text=str(condition.get("text") or ""),
                    temperature_c=_num(temperature.get("value")),
                    # 该端点实测 precipitation.probability 恒为 0（含已确认真实降雨
                    # 0.33mm 的时段），0 区分不了“概率 0%”和“不提供该字段”，
                    # 一律置 None，由展示层显示“—”，不把未知伪造成 0%。
                    precip_prob_pct=None,
                    precip_mm=_num(amount.get("value")),
                    feels_like_c=_num(feels),
                    humidity_pct=(
                        None if humidity is None else int(round(humidity * 100))
                    ),
                    wind_dir=degree_to_compass(wind_degree),
                    wind_scale=None if wind_scale is None else int(wind_scale),
                    wind_speed_kmh=(
                        None if speed_ms is None else round(speed_ms * 3.6, 1)
                    ),
                )
            )

        if not points:
            raise QWeatherError("transient", "和风逐小时预报没有任何时间点")
        return HourlyForecast(location=location, hours=tuple(points), source=self.source)

    def _parse_alerts(self, payload: dict[str, Any]) -> tuple[WeatherAlert, ...]:
        raw = payload.get("alerts") or []
        alerts: list[WeatherAlert] = []
        for item in raw:
            if not isinstance(item, dict):
                continue
            message_type = item.get("messageType") or {}
            # cancel 表示这条预警已被取消，不再展示
            if str(message_type.get("code") or "").lower() == "cancel":
                continue
            event = item.get("eventType") or {}
            color = str((item.get("color") or {}).get("code") or "")
            headline = str(item.get("headline") or "").strip()
            if not headline:
                continue
            alert = WeatherAlert(
                event=str(event.get("name") or "").strip(),
                level=alert_color_name(color),
                color=color,
                headline=headline,
                description=str(item.get("description") or "").strip(),
                sender=str(item.get("senderName") or "").strip(),
                severity=str(item.get("severity") or "").strip(),
                issued_at=_parse_dt(item.get("issuedTime")),
                expire_at=_parse_dt(item.get("expireTime")),
            )
            # 接口有时还会带上刚过期的条目，别当成“生效预警”展示。
            if alert_expired(alert):
                continue
            alerts.append(alert)
        # 同一事件 + 同一级别常常被省/市/区多级气象台重复发布，只留失效最晚的那条。
        deduped: dict[tuple[str, str], WeatherAlert] = {}
        for alert in alerts:
            key = (alert.event, alert.color)
            existing = deduped.get(key)
            if existing is None:
                deduped[key] = alert
                continue
            current_expire = alert.expire_at.timestamp() if alert.expire_at else 0.0
            kept_expire = (
                existing.expire_at.timestamp() if existing.expire_at else 0.0
            )
            if current_expire > kept_expire:
                deduped[key] = alert
        alerts = list(deduped.values())
        alerts.sort(key=alert_sort_key)
        return tuple(alerts)
