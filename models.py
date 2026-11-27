"""渠道无关的天气数据模型。

所有 provider 都输出这里的结构，格式化层只认这些字段，
所以新增渠道不需要再写一份文本拼装。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime

# 8 方位中文名，按 45 度一格划分。
_COMPASS = ("北", "东北", "东", "东南", "南", "西南", "西", "西北")

# 蒲福风级上界，单位 km/h。
_BEAUFORT_MAX_KMH = (1, 6, 12, 20, 29, 39, 50, 62, 75, 89, 103, 118)

# 和风预警的 color.code → 中文。中国的蓝/黄/橙/红四级都在这里。
_ALERT_COLORS = {
    "white": "白色",
    "gray": "灰色",
    "green": "绿色",
    "blue": "蓝色",
    "yellow": "黄色",
    "amber": "琥珀色",
    "orange": "橙色",
    "red": "红色",
    "purple": "紫色",
    "black": "黑色",
}

# 颜色严重度排序，数字小的优先展示。
_ALERT_RANK = {
    "red": 0,
    "purple": 0,
    "black": 0,
    "orange": 1,
    "amber": 1,
    "yellow": 2,
    "blue": 3,
    "green": 4,
    "gray": 5,
    "white": 5,
}


@dataclass(frozen=True)
class GeoLocation:
    """一次解析后的地理位置。"""

    name: str
    latitude: float
    longitude: float
    admin1: str = ""
    country_code: str = ""

    @property
    def cache_key(self) -> tuple[float, float]:
        """缓存键：两位小数足够定位一个城区，也符合和风的精度要求。"""
        return (round(self.latitude, 2), round(self.longitude, 2))


@dataclass(frozen=True)
class WeatherAlert:
    """一条正在生效的天气预警。只保留展示需要的字段。"""

    event: str
    level: str = ""
    color: str = ""
    headline: str = ""
    description: str = ""
    sender: str = ""
    severity: str = ""
    issued_at: datetime | None = None
    expire_at: datetime | None = None


@dataclass(frozen=True)
class WeatherNow:
    """实时天气。缺失字段为 None，由格式化层决定跳过。"""

    location: GeoLocation
    text: str
    temperature_c: float
    observed_at: datetime | None = None
    feels_like_c: float | None = None
    humidity_pct: int | None = None
    wind_dir: str | None = None
    wind_scale: int | None = None
    wind_speed_kmh: float | None = None
    precip_mm: float | None = None
    pressure_hpa: float | None = None
    visibility_km: float | None = None
    uv_index: int | None = None
    source: str = ""
    alerts: tuple[WeatherAlert, ...] = ()


@dataclass(frozen=True)
class DailyForecast:
    """一天的预报。text_night 只有和风给，Open-Meteo 留空。"""

    day: date
    text_day: str
    temp_max_c: float
    temp_min_c: float
    text_night: str = ""
    precip_prob_pct: int | None = None
    precip_mm: float | None = None
    wind_dir: str | None = None
    wind_scale: int | None = None
    uv_index_max: int | None = None
    sunrise: str = ""
    sunset: str = ""


@dataclass(frozen=True)
class WeatherForecast:
    """一段时间的逐日预报。"""

    location: GeoLocation
    days: tuple[DailyForecast, ...]
    source: str = ""


@dataclass(frozen=True)
class HourlyPoint:
    """一个小时点。降水是主角，温度给参照。"""

    at: datetime | None
    text: str = ""
    temperature_c: float | None = None
    precip_prob_pct: int | None = None
    precip_mm: float | None = None
    # 以下字段缺值一律 None：不估算、不用 0 顶替，由展示层决定显示“—”
    feels_like_c: float | None = None
    humidity_pct: int | None = None
    wind_dir: str | None = None
    wind_scale: int | None = None
    wind_speed_kmh: float | None = None


@dataclass(frozen=True)
class HourlyForecast:
    """逐小时预报，按时间从近到远。"""

    location: GeoLocation
    hours: tuple[HourlyPoint, ...]
    source: str = ""


def degree_to_compass(degree: float | None) -> str | None:
    """风向角度转 8 方位中文名。两个渠道都只有角度，所以共用。"""
    if degree is None:
        return None
    return _COMPASS[int((float(degree) + 22.5) % 360 // 45)]


def beaufort_from_kmh(speed_kmh: float | None) -> int | None:
    """由风速估算蒲福风级，供没有 scale 字段的渠道使用。"""
    if speed_kmh is None:
        return None
    for level, upper in enumerate(_BEAUFORT_MAX_KMH):
        if speed_kmh < upper:
            return level
    return 12


def alert_color_name(code: str | None) -> str:
    """把和风的 color.code 翻成中文颜色名，未知值原样返回。"""
    if not code:
        return ""
    return _ALERT_COLORS.get(code, str(code))


def alert_sort_key(alert: WeatherAlert) -> tuple[int, float]:
    """越严重的排前面；同级别按失效时间晚的排前面。"""
    expire = alert.expire_at.timestamp() if alert.expire_at is not None else 0.0
    return (_ALERT_RANK.get(alert.color, 9), -expire)


def alert_expired(alert: WeatherAlert, now: datetime | None = None) -> bool:
    """预警已经过了失效时间。没有失效时间的当作还有效。"""
    expire = alert.expire_at
    if expire is None:
        return False
    if now is None:
        now = datetime.now(expire.tzinfo) if expire.tzinfo else datetime.now()
    return expire <= now


# 体感分级的档位下界，配 _THERMAL_LABELS 使用（SMG 标准）。
_THERMAL_STEPS = (5, 8, 13, 18, 23, 28, 33, 36)
_THERMAL_LABELS = (
    "严寒",
    "寒冷",
    "冷",
    "偏凉",
    "舒适",
    "偏热",
    "炎热",
    "酷热",
    "极端酷热",
)


def thermal_level(feels_like_c: float | None) -> str:
    """把体感温度翻成中文冷热档位。

    模型看到“6°C”判断不出这算不算冷，给它一个档位就有了参照系。
    """
    if feels_like_c is None:
        return ""
    for step, label in zip(_THERMAL_STEPS, _THERMAL_LABELS):
        if feels_like_c < step:
            return label
    return _THERMAL_LABELS[-1]


def wind_chill_c(temp_c: float | None, wind_kmh: float | None) -> float | None:
    """风寒指数（北美通用公式，°C + km/h）。

    只在低温有风时才有意义：气温高于 10°C 或风小于 5 km/h 时返回 None。
    """
    if temp_c is None or wind_kmh is None:
        return None
    if temp_c > 10.0 or wind_kmh < 5.0:
        return None
    v = wind_kmh**0.16
    return 13.12 + 0.6215 * temp_c - 11.37 * v + 0.3965 * temp_c * v


def heat_index_c(temp_c: float | None, humidity_pct: float | None) -> float | None:
    """热指数（Rothfusz 回归，内部换算成 °F 计算再换回 °C）。

    只在高温高湿时才有意义：气温低于 27°C 或湿度低于 40% 时返回 None。
    """
    if temp_c is None or humidity_pct is None:
        return None
    if temp_c < 27.0 or humidity_pct < 40.0:
        return None
    fahrenheit = temp_c * 9 / 5 + 32
    r = humidity_pct
    index = (
        -42.379
        + 2.04901523 * fahrenheit
        + 10.14333127 * r
        - 0.22475541 * fahrenheit * r
        - 6.83783e-3 * fahrenheit * fahrenheit
        - 5.481717e-2 * r * r
        + 1.22874e-3 * fahrenheit * fahrenheit * r
        + 8.5282e-4 * fahrenheit * r * r
        - 1.99e-6 * fahrenheit * fahrenheit * r * r
    )
    return (index - 32) * 5 / 9


def compute_feels_like(
    temp_c: float | None,
    humidity_pct: float | None = None,
    wind_kmh: float | None = None,
) -> float | None:
    """渠道没给体感温度时的兜底。

    低温有风用风寒指数，高温高湿用热指数，两头都不适用就直接用气温——
    中间温度区间体感本来就贴近气温，硬套公式反而失真。
    """
    if temp_c is None:
        return None
    chill = wind_chill_c(temp_c, wind_kmh)
    if chill is not None:
        return round(chill, 1)
    heat = heat_index_c(temp_c, humidity_pct)
    if heat is not None:
        return round(heat, 1)
    return temp_c


