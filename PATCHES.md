# 本地定制补丁说明（Fork 自 `hasscc/tianqi`）

基于上游 `38dd598` 定制，修复中国天气网 CDN `403 (Forbid_code: 120000)` 拦截与静默卡死问题，并保持 `domain: "tianqi"` 与原实体 ID 完全兼容。

## 改动清单（2026-12-24）

1. **`const.py`**：
   - `HTTP_REFERER` 改为 `https://www.weather.com.cn/`
   - `USER_AGENT` 改为 `Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:133.0) Gecko/20100101 Firefox/133.0`（避开华为云 CCDN 对 `Chrome/` UA、假 `Mac OS X 10_1` UA 及空/`curl` UA 的 `403/120000` 规则；已实测 7 个接口全 `200 OK`）
   - 补充 `Accept`、`Accept-Language` 请求头
   - 降低轮询频率（避免高频撞风控）：`summary` 60s → 900s，`alarms` 5m → 15m，`observe`/`hourlies` 30m → 60m，`minutely` 5m → 10m
   - 新增失败/过期阈值常量：`MAX_CONSECUTIVE_FAILURES = 2`、`FEED_STALE_SECONDS`（`summary` 45m、`alarms` 60m、`minutely` 35m）

2. **`api.py`**：
   - 使用 `async with session.get(...)` 释放连接
   - HTTP `>= 400` 主动抛出 `aiohttp.ClientResponseError`
   - 重试上限由 `10` 降为 `2`，且仅重试连接异常/超时和 `5xx`，不再重试 `4xx`（`403`/`429`）
   - 仅 `mpf` 节点沿用 `verify_ssl=False`（因其 `*.weather.com.cn` 证书已于 2026-09-28 过期），其余节点（`d1`/`d7`/`www`/`toy1`）启用 TLS 校验

3. **`client.py`**：
   - 启动改为并发刷新且容错单接口失败（参考上游 PR `#16`），防止单接口故障导致整个集成卡在 `setup_retry`
   - 非 200、缺 `dataSK`/`alarmDZ`（WAF 拦截页）或 JSON 异常均显式告警并抛出 `UpdateFailed`
   - 按 `feed`（`summary`/`alarms`/`minutely`）追踪最近成功时间与连续失败次数，失败达到阈值或超时过期时实体自动置 `unavailable`
   - 缓存 `_latest_payload`，供启动后挂载的实体立即回放首轮实况与预警

4. **`entity.py` / `sensor.py`**：
   - `XEntity.available` 联动 `client.is_feed_available(self.feed)`
   - `async_added_to_hass` 跳过 `unavailable`/`unknown` 历史状态并立即回放 `_latest_payload`
   - `SensorEntity.async_restore_last_state` 跳过 `unavailable`/`unknown`，修复恢复重启时数值传感器报 `ValueError` 的问题

5. **`weather.py`**：
   - 应用上游 PR `#17`：修复彩云逐小时预报数组重复累积并添加 `_unrecorded_attributes`
   - `available` 联动 `summary` feed 状态；懒加载 `dailies`/`hourlies` 捕获 `UpdateFailed` 防止崩溃

## 与上游同步
- `upstream` 远程指向 `https://github.com/hasscc/tianqi.git`
- 如需升级：先 `git fetch upstream`，手工审阅差异后再合入，避免覆盖上述防拦截与可用性补丁。
