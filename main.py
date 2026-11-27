"""AstrBot 天气插件：把实时天气和多日预报注册成 LLM 可主动调用的工具。"""

from __future__ import annotations

import asyncio
import json
from dataclasses import field
from pathlib import Path
from typing import Any

from pydantic.dataclasses import dataclass

from astrbot.api import AstrBotConfig, logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.provider import ProviderRequest
from astrbot.api.star import Context, Star
from astrbot.core.agent.message import TextPart
from astrbot.core.agent.run_context import ContextWrapper
from astrbot.core.agent.tool import FunctionTool, ToolExecResult
from astrbot.core.astr_agent_context import AstrAgentContext

from .models import HourlyForecast
from .weather import (
    AMBIENT_SOURCES,
    WeatherConfig,
    WeatherError,
    WeatherService,
    format_forecast,
    format_hourly,
    format_now,
)

_PLUGIN_NAME = "astrbot_plugin_weather"
_PLUGIN_DIR = Path(__file__).resolve().parent

# 页面开关：只允许切换这些布尔配置项，避免页面能改任意配置。
_TOGGLE_KEYS = {
    "alerts_enabled": "天气预警",
    "ambient_enabled": "会话天气摘要",
    "sunrise_enabled": "日出日落",
}


async def _page_json_object() -> dict[str, Any] | None:
    from quart import request

    payload = await request.get_json(silent=True)
    return payload if isinstance(payload, dict) else None


def _serialize_hourly(forecast: HourlyForecast) -> dict[str, Any]:
    """把 HourlyForecast 摊平成页面能用的小写字段，缺值一律 null，不补 0。

    概率不可用（和风逐小时该字段实测恒为 0，解析层已置 None）时用
    notes.precip_prob_unavailable 告诉前端改按雨量表达。
    """
    hours = [
        {
            "time": point.at.isoformat() if point.at is not None else None,
            "temp": point.temperature_c,
            "apparent_temp": point.feels_like_c,
            "weather_text": point.text,
            "precip_prob": point.precip_prob_pct,
            "precip_mm": point.precip_mm,
            "humidity": point.humidity_pct,
            "wind_dir": point.wind_dir,
            "wind_scale": point.wind_scale,
            "wind_speed_kmh": point.wind_speed_kmh,
        }
        for point in forecast.hours
    ]
    return {
        "city": forecast.location.name,
        "source": forecast.source,
        "hours_count": len(hours),
        "notes": {"precip_prob_unavailable": forecast.source == "qweather"},
        "hours": hours,
    }


@dataclass
class WeatherNowTool(FunctionTool[AstrAgentContext]):
    """查询当前实时天气。"""

    __pydantic_config__ = {"arbitrary_types_allowed": True}

    service: Any = None

    name: str = "get_current_weather"
    description: str = (
        "查询某个城市此刻的实时天气。当用户问现在天气怎么样、外面冷不冷、要不要带伞、"
        "下没下雨时调用。返回天气现象、气温、体感温度、湿度、风向风力、气压和能见度；"
        "当地有生效的天气预警（蓝色/黄色/橙色/红色）时也会一并返回，"
        "用户问有没有预警、要不要注意什么时优先用这个工具。"
        "日出日落时间不在这里，需要时改用 get_weather_forecast。"
        "用户没有说明城市时可以省略 city，会使用插件配置的默认城市。"
    )
    parameters: dict[str, Any] = field(
        default_factory=lambda: {
            "type": "object",
            "properties": {
                "city": {
                    "type": "string",
                    "description": "城市名称，中文或英文均可，例如「北京」「上海」「杭州」。省略则使用默认城市。",
                }
            },
            "required": [],
        }
    )

    async def call(
        self,
        context: ContextWrapper[AstrAgentContext],
        city: str | None = None,
    ) -> ToolExecResult:
        try:
            now = await self.service.get_now(city)
        except WeatherError as exc:
            return f"查询失败：{exc}"
        except Exception:
            logger.exception("查询实况天气时出现未预期的异常")
            return "查询失败：天气服务内部错误，稍后再试。"
        return format_now(now)


@dataclass
class WeatherForecastTool(FunctionTool[AstrAgentContext]):
    """查询未来多日天气预报。"""

    __pydantic_config__ = {"arbitrary_types_allowed": True}

    service: Any = None

    name: str = "get_weather_forecast"
    description: str = (
        "查询某个城市未来几天的天气预报。当用户问明天、后天、这周末或未来一周的天气，"
        "以及出行、晾衣服、活动安排要不要看天气时调用。"
        "每天返回天气现象、最低最高温、降水概率、风向风力和日出日落时间。"
        "用户问几点天亮、几点天黑、日出日落早晚时也用这个工具。"
        "用户没有说明城市时可以省略 city，会使用插件配置的默认城市。"
    )
    parameters: dict[str, Any] = field(
        default_factory=lambda: {
            "type": "object",
            "properties": {
                "city": {
                    "type": "string",
                    "description": "城市名称，中文或英文均可，例如「北京」「上海」「杭州」。省略则使用默认城市。",
                },
                "days": {
                    "type": "integer",
                    "description": "预报天数，1 到 10。只问明天用 2，问这几天用 3~5，问未来一周用 7。省略默认 3；超过插件配置的上限会自动截断。",
                    "default": 3,
                },
            },
            "required": [],
        }
    )

    async def call(
        self,
        context: ContextWrapper[AstrAgentContext],
        city: str | None = None,
        days: int = 3,
    ) -> ToolExecResult:
        try:
            forecast = await self.service.get_forecast(city, days)
        except WeatherError as exc:
            return f"查询失败：{exc}"
        except Exception:
            logger.exception("查询天气预报时出现未预期的异常")
            return "查询失败：天气服务内部错误，稍后再试。"
        return format_forecast(forecast, self.service.show_sunrise)


@dataclass
class WeatherHourlyTool(FunctionTool[AstrAgentContext]):
    """查询逐小时降水。"""

    __pydantic_config__ = {"arbitrary_types_allowed": True}

    service: Any = None

    name: str = "get_hourly_weather"
    description: str = (
        "查询某个城市未来若干小时的逐小时天气，重点是降水概率和降水量。"
        "当用户问今天下午会不会下雨、几点开始下雨、未来几小时雨大不大、"
        "什么时候雨停、现在出门会不会淋雨时调用这个工具——日预报的粒度回答不了这类问题。"
        "返回一句关于降水的结论（有没有雨、集中在几点、最高概率、累计雨量），"
        "再按每 3 小时分段给出天气、温度和降水概率。"
        "用户没有说明城市时可以省略 city，会使用插件配置的默认城市。"
    )
    parameters: dict[str, Any] = field(
        default_factory=lambda: {
            "type": "object",
            "properties": {
                "city": {
                    "type": "string",
                    "description": "城市名称，中文或英文均可，例如「北京」「上海」「杭州」。省略则使用默认城市。",
                },
                "hours": {
                    "type": "integer",
                    "description": "要看未来多少小时，1 到 24。问今天下午/傍晚用 12，问今天一整天用 24。省略默认 12。",
                    "default": 12,
                },
            },
            "required": [],
        }
    )

    async def call(
        self,
        context: ContextWrapper[AstrAgentContext],
        city: str | None = None,
        hours: int = 12,
    ) -> ToolExecResult:
        try:
            forecast = await self.service.get_hourly(city, hours)
        except WeatherError as exc:
            return f"查询失败：{exc}"
        except Exception:
            logger.exception("查询逐小时天气时出现未预期的异常")
            return "查询失败：天气服务内部错误，稍后再试。"
        return format_hourly(forecast)


class WeatherPlugin(Star):
    def __init__(self, context: Context, config: AstrBotConfig) -> None:
        super().__init__(context)
        self._raw_config = config
        self._config = WeatherConfig.from_dict(dict(config))
        self._service = WeatherService(
            self._config,
            kv_load=lambda: self.get_kv_data("qweather_quota", None),
            kv_save=lambda data: self.put_kv_data("qweather_quota", data),
            geo_load=lambda: self.get_kv_data("default_geo", None),
            geo_save=lambda data: self.put_kv_data("default_geo", data),
        )
        self.context.add_llm_tools(
            WeatherNowTool(service=self._service),
            WeatherForecastTool(service=self._service),
            WeatherHourlyTool(service=self._service),
        )
        self._register_page_api()
        self._cities: list[dict[str, Any]] | None = None
        self._ambient_task: asyncio.Task[None] | None = None
        self._settle_task: asyncio.Task[None] | None = None
        if self._config.ambient_enabled:
            try:
                self._ambient_task = asyncio.get_running_loop().create_task(
                    self._ambient_loop()
                )
            except RuntimeError:
                logger.warning("没有运行中的事件循环，会话天气注入已跳过")
        logger.info(
            "天气插件已加载：默认城市=%s，和风=%s，预报上限=%d 天，会话天气=%s",
            self._config.default_city,
            "已启用" if self._service.qweather_enabled else "未启用（仅 Open-Meteo）",
            self._config.max_forecast_days,
            f"每 {self._config.ambient_refresh_minutes} 分钟刷新"
            if self._config.ambient_enabled
            else "关闭",
        )

    def _register_page_api(self) -> None:
        """注册插件页面的后端接口，路径前缀必须和插件名一致。"""
        register = getattr(self.context, "register_web_api", None)
        if register is None:
            logger.warning("当前 AstrBot 版本不支持 register_web_api，插件页面不可用")
            return
        prefix = f"/{_PLUGIN_NAME}/page"
        try:
            register(f"{prefix}/status", self.page_status, ["GET"], "天气插件运行状态")
            register(f"{prefix}/refresh", self.page_refresh, ["POST"], "立即刷新会话天气摘要")
            register(f"{prefix}/config", self.page_set_city, ["POST"], "修改默认城市")
            register(f"{prefix}/toggle", self.page_toggle, ["POST"], "切换预警 / 会话天气 / 日出日落开关")
            register(
                f"{prefix}/ambient-source",
                self.page_ambient_source,
                ["POST"],
                "切换会话天气摘要的数据源",
            )
            register(f"{prefix}/qweather", self.page_qweather, ["POST"], "修改和风天气凭据")
            register(f"{prefix}/hourly", self.page_hourly, ["GET"], "默认城市逐小时预报")
            register(f"{prefix}/cities", self.page_cities, ["GET"], "省市区候选列表")
        except Exception:
            logger.exception("注册插件页面接口失败")

    def _schedule_ambient_refresh(self) -> None:
        """把会话摘要刷新丢到后台跑。

        改城市 / 改开关本身只要把配置写进 KV，剩下三次和风请求（预警、实况、
        预报）加上 Open-Meteo 的请求跟这次点击没关系。同步等它们跑完，用户看到
        的是十几秒的"设置中"，而摘要在页面上晚一两秒出现完全无所谓。
        """
        running = self._settle_task
        if running is not None and not running.done():
            # 已经有一个在跑，它读的是最新 revision，不用再排一个。
            return
        try:
            self._settle_task = asyncio.get_running_loop().create_task(
                self._settle_ambient()
            )
        except RuntimeError:
            self._settle_task = None

    async def _settle_ambient(self) -> None:
        try:
            error = await self._service.refresh_ambient()
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("后台刷新会话天气失败")
            return
        if error is not None:
            logger.info("后台刷新会话天气：%s", error)

    async def page_status(self) -> dict[str, Any]:
        return {"status": "ok", "data": await self._service.status_snapshot()}

    async def page_hourly(self) -> dict[str, Any]:
        """逐小时预报，供插件页面的时间轴使用。与 LLM 工具的格式化输出互不影响。"""
        from quart import request

        city = (request.args.get("city") or "").strip() or None
        try:
            hours = int(request.args.get("hours") or 12)
        except (TypeError, ValueError):
            hours = 12
        hours = max(1, min(hours, 24))
        try:
            forecast = await self._service.get_hourly(city, hours)
        except WeatherError:
            logger.exception("页面逐小时预报查询失败")
            return {"status": "error", "message": "天气服务暂时不可用，请稍后重试"}
        except Exception:
            logger.exception("页面逐小时预报出现未预期错误")
            return {"status": "error", "message": "天气服务暂时不可用，请稍后重试"}
        return {"status": "ok", "data": _serialize_hourly(forecast)}

    async def page_refresh(self) -> dict[str, Any]:
        try:
            error = await self._service.refresh_ambient()
        except Exception:
            logger.exception("刷新会话天气失败")
            return {"status": "error", "message": "详情见后台日志"}
        if error is not None:
            return {"status": "error", "message": error}
        return {"status": "ok", "data": await self._service.status_snapshot()}

    async def page_cities(self) -> dict[str, Any]:
        """省市区候选列表，页面做级联选择用。文件只读一次。"""
        if self._cities is None:
            path = _PLUGIN_DIR / "cities.json"
            try:
                with open(path, encoding="utf-8") as fh:
                    self._cities = json.load(fh)
            except Exception:
                logger.exception("读取省市区数据失败：%s", path)
                self._cities = []
        return {"status": "ok", "data": self._cities}

    async def page_set_city(self) -> dict[str, Any]:
        """页面里改默认城市：候选名逐个解析，第一个能定位到的写回配置。"""
        payload = await _page_json_object()
        if payload is None:
            return {"status": "error", "message": "请求体必须是 JSON 对象"}
        raw = payload.get("candidates")
        if isinstance(raw, list) and raw:
            candidates = [str(item).strip() for item in raw]
        else:
            candidates = [str(payload.get("default_city") or "").strip()]
        candidates = [item for item in candidates if item and len(item) <= 32][:5]
        if not candidates:
            return {"status": "error", "message": "城市不能为空"}
        chosen = None
        location = None
        last_error = ""
        for name in candidates:
            try:
                location = await self._service.resolve(name)
                chosen = name
                break
            except WeatherError as exc:
                last_error = str(exc)
                continue
        if chosen is None:
            return {
                "status": "error",
                "message": f"这几个名字都没查到：「{'、'.join(candidates)}」。{last_error}".strip(),
            }
        try:
            # 存地理编码返回的规范名，才能和 remember_geo 落盘的 city 对上，
            # 否则重启后坐标缓存因「北京」≠「北京市」被判失效，又要重新解析一次。
            self._raw_config["default_city"] = location.name
            saved = await self._raw_config.save_config_async()
        except Exception as exc:
            logger.exception("保存默认城市失败")
            return {"status": "error", "message": f"保存配置失败：{exc}"}
        if saved is False:
            return {"status": "error", "message": "配置没有写进去（被更新的保存操作顶掉了），再点一次"}
        self._config = WeatherConfig.from_dict(dict(self._raw_config))
        self._service.reconfigure(self._config)
        await self._service.remember_geo(location)
        self._schedule_ambient_refresh()
        logger.info("天气插件：默认城市已改为 %s（%s）", chosen, location.name)
        return {"status": "ok", "data": await self._service.status_snapshot()}

    async def page_toggle(self) -> dict[str, Any]:
        """页面里的功能开关：只接受白名单里的布尔配置项。"""
        payload = await _page_json_object()
        if payload is None:
            return {"status": "error", "message": "请求体必须是 JSON 对象"}
        key = str(payload.get("key") or "").strip()
        if key not in _TOGGLE_KEYS:
            return {
                "status": "error",
                "message": f"不支持切换这个开关：{key or '空'}",
            }
        value = payload.get("value")
        if not isinstance(value, bool):
            return {"status": "error", "message": "value 必须是 true 或 false"}
        try:
            self._raw_config[key] = value
            saved = await self._raw_config.save_config_async()
        except Exception as exc:
            logger.exception("保存开关 %s 失败", key)
            return {"status": "error", "message": f"保存配置失败：{exc}"}
        if saved is False:
            return {"status": "error", "message": "配置没有写进去（被更新的保存操作顶掉了），再点一次"}
        self._config = WeatherConfig.from_dict(dict(self._raw_config))
        self._service.reconfigure(self._config)
        if self._config.ambient_enabled:
            self._schedule_ambient_refresh()
        logger.info("天气插件：%s 已%s", _TOGGLE_KEYS[key], "开启" if value else "关闭")
        return {"status": "ok", "data": await self._service.status_snapshot()}

    async def page_ambient_source(self) -> dict[str, Any]:
        """页面里切换会话摘要的数据源：混合 / 和风 / Open-Meteo。"""
        payload = await _page_json_object()
        if payload is None:
            return {"status": "error", "message": "请求体必须是 JSON 对象"}
        value = str(payload.get("value") or "").strip().lower()
        if value not in AMBIENT_SOURCES:
            return {
                "status": "error",
                "message": f"不支持的数据源：{value or '空'}，只能选 {' / '.join(AMBIENT_SOURCES)}",
            }
        try:
            self._raw_config["ambient_source"] = value
            saved = await self._raw_config.save_config_async()
        except Exception as exc:
            logger.exception("保存摘要数据源失败")
            return {"status": "error", "message": f"保存配置失败：{exc}"}
        if saved is False:
            return {"status": "error", "message": "配置没有写进去（被更新的保存操作顶掉了），再点一次"}
        self._config = WeatherConfig.from_dict(dict(self._raw_config))
        self._service.reconfigure(self._config)
        if self._config.ambient_enabled:
            self._schedule_ambient_refresh()
        logger.info("天气插件：会话摘要数据源已改为 %s", value)
        return {"status": "ok", "data": await self._service.status_snapshot()}

    async def page_qweather(self) -> dict[str, Any]:
        """页面里改和风凭据：API Host、API Key、每日调用上限。"""
        payload = await _page_json_object()
        if payload is None:
            return {"status": "error", "message": "请求体必须是 JSON 对象"}
        host = str(payload.get("host") or "").strip()
        if "://" in host:
            host = host.split("://", 1)[1]
        host = host.rstrip("/")
        if not host:
            return {"status": "error", "message": "API Host 不能为空"}
        if "/" in host or " " in host:
            return {"status": "error", "message": f"API Host 格式不对：{host}"}
        raw_limit = payload.get("daily_limit", self._config.qweather_daily_limit)
        try:
            limit = int(raw_limit)
        except (TypeError, ValueError):
            return {"status": "error", "message": f"每日调用上限必须是整数：{raw_limit}"}
        limit = max(0, min(limit, 100_000))
        api_key = payload.get("api_key")
        api_key = str(api_key).strip() if api_key is not None else ""
        try:
            self._raw_config["qweather_api_host"] = host
            self._raw_config["qweather_daily_limit"] = limit
            if api_key:
                self._raw_config["qweather_api_key"] = api_key
            saved = await self._raw_config.save_config_async()
        except Exception as exc:
            logger.exception("保存和风配置失败")
            return {"status": "error", "message": f"保存配置失败：{exc}"}
        if saved is False:
            return {"status": "error", "message": "配置没有写进去（被更新的保存操作顶掉了），再点一次"}
        self._config = WeatherConfig.from_dict(dict(self._raw_config))
        self._service.reconfigure(self._config)
        if self._config.ambient_enabled:
            self._schedule_ambient_refresh()
        logger.info(
            "天气插件：和风配置已更新（Host=%s，每日上限=%s，Key=%s）",
            host,
            limit if limit > 0 else "不限",
            "已设置" if self._config.qweather_api_key else "未设置",
        )
        return {"status": "ok", "data": await self._service.status_snapshot()}

    async def _ambient_loop(self) -> None:
        """立即刷新一次，之后按配置间隔刷新会话天气摘要。"""
        while True:
            try:
                await self._service.refresh_ambient()
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("刷新会话天气时出现异常")
            delay = self._config.ambient_refresh_minutes * 60
            if self._service.ambient_text() is None:
                # 还没拿到任何数据时别等满一个周期，5 分钟后再试。
                delay = min(delay, 300)
            await asyncio.sleep(delay)

    @filter.on_llm_request()
    async def inject_ambient_weather(
        self,
        event: AstrMessageEvent,
        req: ProviderRequest,
    ) -> None:
        text = self._service.ambient_text()
        if not text:
            return
        if any(
            isinstance(part, TextPart) and part.text.startswith("[环境天气]")
            for part in req.extra_user_content_parts
        ):
            return
        req.extra_user_content_parts.append(TextPart(text=text).mark_as_temp())

    async def terminate(self) -> None:
        for task in (self._ambient_task, self._settle_task):
            if task is None or task.done():
                continue
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
        await self._service.close()
        logger.info("天气插件已卸载")
