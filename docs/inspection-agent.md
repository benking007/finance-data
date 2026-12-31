# 金融数据库巡检说明

给只读巡检 agent 用。你只观察、只报告。采集、回补、改库、改授权由人在工作台或开放站点处理。

运营站默认 `http://127.0.0.1:8765`。公开 API、看板地址以当前部署为准。时间一律写北京时间。

## 只 GET 这些入口

运营站（须带巡检凭据）：

- `GET /healthz`：进程是否应答。成功是 `{"status":"ok"}`。这个入口不需要巡检凭据，也不查库。
- `GET /ops/inspect/health`：进程、目标库状态、Token 是否已保存、运行日志是否健康。
- `GET /ops/inspect/summary`：一次返回进程、覆盖、新鲜度、失败任务、告警摘要。

请求头：

```http
X-Inspect-Key: <由部署配置提供，不要写进报告或对话>
```

公开侧（不走巡检凭据）：

- 公开 API `GET /healthz`
- 看板 `GET /healthz`
- 若另有巡检专用公开账号的 API Key：只读已授权的 `GET /v1/datasets`、`GET /v1/datasets/{id}`，以及已开放实时表的 `GET /v1/realtime`、`GET /v1/realtime/{id}`。实时默认不穿透 Tushare。

不要请求：`/ops/logs`、`/ops/logs/summary`、`/ops/logs/export`、`/ops/logs/{id}`、`/ops/state`、`/ops/freshness`、`/ops/alerts`，以及任何 `POST`、`PUT`、`PATCH`、`DELETE`。

## 看哪些字段

`/ops/inspect/health` 和 `/summary` 的进程块：

- `status`、`started_at`、`code_version`
- `target.status`：`ready` / `unavailable` / `needs_password` 等；`target.note` 是固定说明
- `token_saved`：只表示 Token 是否已保存
- `ops_log.memory_only`、`write_failures`、`queued`、`error`

`/summary` 另外看：

- 覆盖 `coverage`：`initialized_categories`、`tables_with_stats`、`lagging_tables`、`empty_tables`、`code_coverage`、`coverage_pending`。表级最新日期不等于每个代码都已更新。
- 新鲜度 `freshness`：`freshness_checked_at`、`freshness_stale_cache`、`fresh` / `stale` / `unknown`、`stale_tables`、`unknown_tables`、`overdue_tables`。过期表看 `dataset_id`、`expected_date`、`max_date`、`reason`。
- 任务 `jobs`：`active`（`id`、`lane`、`status`、`dataset_count`）、`failed_tables`（`dataset_id`、`run_state`、`last_finished_at`、截断后的 `message`）、`job_slots`、`pending_writes`
- 告警 `alerts`：`open`、`error`、`warn`、`items`（`rule`、`subject`、`level`、`count`、`first_ts`、`last_ts`、`title`）

公开目录若你有授权，看 `min_date`、`max_date`、`row_count`；代码核对表再看 `updated`、`complete_date`、`coverage_ratio`。出现 `coverage_pending` 只表示本次没算完。实时看 `stale`、`age_seconds`。

## 异常怎么报

报告写清：北京时间、哪一块异常、涉及的表或进程、建议人到工作台哪一块查看。需要失败原因时写「请到工作台运行日志查看」，不要自己去读完整日志。

立即报告：

- 运营站、公开 API 或看板 `/healthz` 失败
- 目标库不是 `ready`
- 有未关闭 ERROR 告警
- 关键表出现在 `overdue_tables`
- 运行日志 `memory_only`、`write_failures` 或 `error` 为真

记入当次报告、连续两轮仍在再升级：仅 WARN、单表 `partial`、`coverage_pending`、`freshness_stale_cache`。

巡检入口 401、超时或 5xx：不要改用管理员会话或公开 API Key 去读 `/ops/logs` 或 `/ops/state`。最多再试 2 次。报告写「巡检入口不可用」，请人检查工作台进程和巡检凭据。连续失败 3 次再升级。

## 巡检凭据未配置时

`GET /ops/inspect/health` 或 `/summary` 返回 401，或部署说明写明未设置 `FINANCEDB_INSPECT_KEY`：

- 报告写「巡检凭据未配置或无效，无法读取运营摘要」
- 仍可报告各进程 `/healthz` 是否应答
- 不要猜测、不要编造凭据、不要改用其他密钥
- 请部署的人在运营站进程环境中设置 `FINANCEDB_INSPECT_KEY` 后重启。凭据不进仓库，报告里也不回显

## 禁止

- 不采集、不回补、不改库、不改检查点、不确认告警
- 不调用 `/ops/jobs*`、`/ops/table-jobs*`、`/ops/category-jobs`、`/ops/realtime/refresh`、`/ops/jobs/table-refresh`、`/ops/jobs/dashboard-check`、`/ops/jobs/dashboard-fix`、日期清除、代码迁移
- 不在终端跑 `ingest`、`init`、`import-*`、`migrate`、`build-release`
- 不在开放站点改授权。授权只在 `https://open-api.invstbot.com/admin/users`，由人操作
- 不读完整运行日志，不导出日志
- 实时只读金融数据库 API，默认不穿透 Tushare
- 发现缺数、失败、过期：只报告，并写「请在数据运营工作台处理」
- 生产只读诊断若超出上述入口，先问用户
