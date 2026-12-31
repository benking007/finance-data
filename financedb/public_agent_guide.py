"""Machine-readable fetch guide for external agents and scripts."""

AGENT_GUIDE_PATH = "/llms.txt"


def agent_guide_text(*, api_url, docs_url):
    api = api_url.rstrip("/")
    docs = docs_url.rstrip("/")
    return f"""# 金融数据库公开 API 取数说明

面向外部 Agent 和脚本。按本库表契约取数，不另做能力型 URL，也不默认穿透 Tushare。
人类可读说明书：{docs}/
OpenAPI：{docs}/openapi.json
本文件：{docs}{AGENT_GUIDE_PATH}

## 鉴权与授权

- 请求头：`X-API-Key`。不要把密钥写进 URL。
- 数据集授权只在 https://open-api.invstbot.com/admin/users 按用户勾选，保存是整体替换。
- 未授权：HTTP 403，`error_code` 为 `dataset_forbidden`。
- 未登记：HTTP 404，`error_code` 为 `dataset_not_found`。
- `GET /v1/datasets` 只列出当前账号已授权的表。

## 推荐取数顺序

1. `GET {api}/v1/datasets`  
   看已授权目录。记下 `id`、`min_date`、`max_date`、`complete_date`、`coverage_ratio`、`updated`、`point_in_time`。
2. `GET {api}/v1/datasets/{{id}}`  
   看字段、业务键、覆盖和 `point_in_time` / `point_in_time_note`。带公告日的表可用 `as_of`。
3. `GET {api}/v1/datasets/{{id}}/rows`  
   用 `code`、`start`、`end`、`fields` 取行。需要时加 `as_of`。默认 JSON，`format=csv` 只下载当前页。
4. 若响应有 `next_cursor`，原样传给下一次请求，并保持筛选条件、字段顺序和 `limit` 不变。

目录里的 `updated` 只表示最新一期覆盖达标，不是单只股票已经更新。陆续披露表看 `complete_date`，不要把表级 `max_date` 当成全部代码都已到齐。`coverage_pending` 或 `coverage_unavailable` 表示本次覆盖尚未算出。

空值保持空，不要补零。精确小数可能以字符串返回。

## 大表查询纪律

- 有日期或代码字段的大表，必须带 `code` 或 `start`/`end` 日期窗口，再用游标翻页或下载当前页 CSV。
- 禁止用行接口无筛选扫全表，例如对 `daily` 不带代码和日期、只靠游标翻完全表。
- 名录、日历等小表可以不带窗口，但仍应分页。
- 完整历史按窗口分段取。不要假设存在全市场打包下载。
- 当前服务端仍接受缺窗口的大表请求；这是调用纪律，不是 422。后续若收紧，会先避开名录和日历。

## 实时行情

1. 先看 `GET {api}/v1/realtime`。
2. 再请求 `GET {api}/v1/realtime/{{id}}?codes=`，逗号分隔，最多 20 个代码。
3. 每行必须读 `stale`。`stale=true` 表示过期或时间异常，不能当成新行情。同时看 `source_time` 和 `collected_at`。
4. 默认读取互联网行情和本库平台快照，不穿透 Tushare。只有账号在开放站点单独打开「Tushare 实时穿透」后，才可能补查。

## 错误与重试

错误正文含 `error_code`、`message`、`request_id`。429 响应头带 `Retry-After`。

| HTTP | error_code | 处理 |
| --- | --- | --- |
| 401 | `invalid_api_key` | 检查密钥，不要重试同一枚无效 Key。 |
| 403 | `dataset_forbidden` | 未授权。不要改走其他入口。 |
| 404 | `dataset_not_found` 或 `not_found` | 表未登记或实时表未开放。 |
| 409 | `cursor_expired` | 从第一页重新查。 |
| 422 | `invalid_query` 或 `invalid_cursor` | 修正参数。 |
| 429 | `rate_limited` | 分钟频率超限。按 `Retry-After` 做有界退避。 |
| 429 | `concurrency_limited` | 并发已满。按 `Retry-After` 稍后重试。 |
| 429 | `limiter_saturated` | 限流表打满。按 `Retry-After` 等待。 |
| 429 | `daily_quota_exceeded` | 今日额度用尽。停止自动重试，等到北京时间次日 00:00。 |
| 503 | `query_timeout` / `query_busy` 等 | 缩短日期窗口后有界重试。 |

兼容说明：旧版把上述四种 429 都写成 `quota_exceeded`。若调用方写死了 `quota_exceeded`，应把 HTTP 429 以及 `rate_limited`、`daily_quota_exceeded`、`concurrency_limited`、`limiter_saturated` 都视为限流或额度用尽，并继续读取 `Retry-After`。不要把 403 / 404 和 429 混在一起处理。

## 结果规模

全市场、多年、多标的或翻页全集先落盘。对话或日志只报路径、行数、日期范围和摘要，不要把整页历史塞进上下文。
"""


def agent_guide_html(*, api_url, docs_url):
    text = agent_guide_text(api_url=api_url, docs_url=docs_url)
    escaped = (text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;"))
    return (
        '<div class="frame"><article class="documentation" style="padding-block:2.5rem 4rem">'
        '<p class="breadcrumb"><a href="/">API 说明书</a> / 取数说明</p>'
        "<h1>外部 Agent 与脚本取数说明</h1>"
        '<p class="lead">按本库表契约取数。机器可读文本见 '
        f'<a href="{AGENT_GUIDE_PATH}">{AGENT_GUIDE_PATH}</a>。</p>'
        f"<pre><code>{escaped}</code></pre>"
        "</article></div>"
    )
