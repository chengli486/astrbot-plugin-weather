<div align="center">
  <img src="logo.png" width="144" alt="天气插件图标">
  <h1>天气 · AstrBot</h1>
  <p>让 AI 查现在的天气、未来的预报，以及这一场雨大概几点来。</p>
  <p><code>AstrBot ≥ 4.24.2</code> · 和风天气 / Open-Meteo</p>
  <p><strong><a href="https://github.com/chengli486/astrbot-plugin-weather/releases/latest/download/astrbot_plugin_weather.zip">下载 ZIP 安装包</a></strong> · <a href="https://github.com/chengli486/astrbot-plugin-weather/releases">版本记录</a> · <a href="#配置">配置说明</a></p>
</div>

## 安装

1. 下载 [ZIP 安装包](https://github.com/chengli486/astrbot-plugin-weather/releases/latest/download/astrbot_plugin_weather.zip)，保留 ZIP 格式。
2. 在 AstrBot 管理面板的插件管理中，使用本地安装入口上传 ZIP。
3. 打开插件的「天气状态」页，设定默认城市。没有和风凭据时可以直接使用 Open-Meteo。

安装后，可以问 AI「北京现在多少度？」「上海接下来三天会降温吗？」「杭州今晚几点开始下雨？」模型需要天气数据时会调用对应工具。省略城市时，查询使用默认城市。

## 能查什么

| 场景 | AI 工具 | 返回内容 |
| --- | --- | --- |
| 当前天气 | `get_current_weather(city)` | 天气、气温、体感、湿度、风向风力等。启用和风预警时附带生效预警。 |
| 未来几天 | `get_weather_forecast(city, days)` | 默认最多 7 天的天气、最高与最低温、降水概率和风况。可附带日出日落时间。 |
| 几点会下雨 | `get_hourly_weather(city, hours)` | 未来 1–24 小时的降水结论和每 3 小时分段概览。 |

逐小时预报会找出最长的连续降水时段。降水概率 ≥30% 或雨量 ≥0.1 mm 时计入该时段。和风逐小时数据按雨量判断，概率缺失时省略概率。实况和逐小时视图使用中文体感分级，方便区分气温和实际冷热感。

## 天气状态页

状态页显示默认城市的实况、逐小时天气、体感摘要和生效预警。天气背景随实况切换，动效可关闭或调整帧率。页面也能查看数据源状态、和风用量和缓存，并修改默认城市或数据源。

城市支持省 / 市 / 区县三级选择，也支持手填地名。保存前会验证地名。和风 API Key 可以在页面上更新，留空保存时保留旧值。

## 配置

**和风天气**需要控制台中的专属 API Host（例如 `https://abcxyz.qweatherapi.com`）和项目 API Key。Host 或 Key 缺失时使用 Open-Meteo。和风遇到额度限制、认证错误或请求超时时，天气查询会自动尝试 Open-Meteo。官方天气预警由和风提供。

**会话天气摘要**默认开启，每 60 分钟更新一次。摘要作为临时用户内容附到对话中，供模型在聊出行、穿衣等话题时使用。它不会写入会话历史。只想按需查询时，可在状态页关闭会话摘要，三个工具仍可用。

<details>
<summary>完整配置项</summary>

| 键 | 默认 | 用途 |
| --- | --- | --- |
| `default_city` | 北京 | 查询未指定城市时使用 |
| `cache_ttl` | `600` | 查询缓存时长，单位为秒 |
| `max_forecast_days` | `7` | 逐日预报天数上限 |
| `qweather_enabled` | `true` | 和风天气开关 |
| `qweather_api_host` | 空 | 和风专属 API Host |
| `qweather_api_key` | 空 | 和风项目 API Key |
| `qweather_daily_limit` | `1000` | 本地每日和风调用上限，`0` 表示不限制 |
| `ambient_enabled` | `true` | 启用会话天气摘要 |
| `ambient_refresh_minutes` | `60` | 摘要刷新间隔，单位为分钟 |
| `ambient_source` | `mix` | `mix` 优先使用和风、由 Open-Meteo 补昨日对比并兜底。也可指定 `qweather` 或 `openmeteo`。 |
| `alerts_enabled` | `true` | 附带生效的官方天气预警 |
| `sunrise_enabled` | `true` | 日预报附带日出日落时间 |

</details>

<details>
<summary>和风天气排查</summary>

| 现象 | 处理 |
| --- | --- |
| `401` 或 `403 INVALID HOST` | 检查 API Key 与专属 Host。旧公共域名 `devapi.qweather.com` 不适用于这套配置。 |
| 本地额度已用完 | 到次日恢复，可在状态页查看用量。 |
| 查询有天气但没有预警 | 检查预警开关、和风可用性及当地是否有生效预警。 |

</details>
