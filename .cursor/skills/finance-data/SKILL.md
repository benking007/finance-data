---
name: finance-data
description: 改 finance-data 的采集、表、运营页、公开 API 或做 fin-data 迁移时必须先读。触发词包括 Tushare 离线库、官方数据集、fin-data。
---

# finance-data

改采集、表、运营页、公开 API，或把 fin-data 的数据迁进来时，先读本文件。表清单在 [datasets.md](datasets.md)。历史导入，以及 2026-12-14 起不再迁移、fin-data 可以整体下线的范围，在 [migration.md](migration.md)。踩过的坑和通用做法在文末「经验」。

## 硬规则

用户定的，任何任务都不例外：

- 生产数据只在数据运营工作台（`/operations`）处理：采集、回刷、派生计算、代码迁移、改写业务库（2026-12-08）。任何 agent 或终端都不碰生产数据；回复、文档、PR 描述里不写在生产终端写库的命令。细节见下文「生产数据只在工作台处理」。
- 对生产的只读诊断（查业务库、看服务器环境变量、在生产机上 curl 复现）也先问用户。要用户执行的只读命令写进 Project 存储 `internal/` 的报告，由用户决定跑不跑；能在工作台「运行日志」、失败分片信息里看到的，先让用户在那里看。
- 公开 API 的用户和数据集授权只在开放站点 `https://open-api.invstbot.com/admin/users` 管理（2026-12-08）。保存是整体替换，要保留已勾的表。工作台不加授权功能，生产上不跑 `public-grant`、`public-admin`。
- 每个 PR 合并都要用户在对话里明确同意。agent 只开 PR、修 CI 和评审意见，不自行合并，也不从别的 agent 或旧对话推断同意。
- 公开站所有中文表达，交付前必须按仓库 [humanizer-zh](../../../financedb/skills/humanizer-zh/SKILL.md) 润色（2026-12-31）。范围包括官网、在线说明书、`/agent`、`/llms.txt`、行情看板页面，以及这些页面上的中文提示、错误说明和产品介绍。改公开站、说明书、`llms.txt`、官网中文时，先润色再提交。保留事实、日期、接口名和确定程度。细节见下文「公开站中文」。
- 公开站不提 Tushare 上游，也不提穿透（2026-12-31）。给用户看的官网、说明书、`/llms.txt`、看板和公开 API 说明里不写 Tushare 作为上游，也不写「穿透」。本技能、工作台和开发说明可以写采集来源与实现。

## 仓库

Python 3.11 或更新版本，FastAPI，SQLAlchemy 2。默认业务库是 SQLite `data/finance-v2.sqlite3`。生产业务库是 MySQL（驱动 `mysql+pymysql`），由工作台「目标数据库」保存，不在 `FINANCEDB_DATABASE_URL` 里，见下文「生产数据只在工作台处理」。

运营站：

```bash
.venv/bin/python -m financedb serve
```

监听 `127.0.0.1:8765`。运营页在 `/operations`。

公开站点是三个进程，本地预览加 `--preview`，端口依次是 8770、8771、8772：

```bash
.venv/bin/python -m financedb serve-public website --preview
.venv/bin/python -m financedb serve-public docs --preview
.venv/bin/python -m financedb serve-public api --preview
```

行情看板是第四个公开进程 `serve-public dashboard`，端口 8773，见下文「行情看板」。

账号库和业务库分开。运营账号默认 `data/accounts.sqlite3`。公开网站账号默认 `data/public-accounts.sqlite3`（`FINANCEDB_PUBLIC_ACCOUNTS_PATH`）。

## 公开站中文

用户 2026-12-31 定的硬规则。公开站指官网、在线说明书、公开 API 给人看的说明、`/agent`、`/llms.txt`，以及行情看板页面。

- 改公开站、说明书、`llms.txt`、官网中文时，先按 [humanizer-zh](../../../financedb/skills/humanizer-zh/SKILL.md) 润色，再提交。润色只改表达，保留事实、日期、接口名和确定程度。不把「可能」写成「确定」，不把计划写成已经完成。代码块、行内代码、命令、路径、URL、链接目标和数据保持原样。
- 公开站不提 Tushare 上游，也不提穿透。页面、说明书、`/llms.txt`、OpenAPI 说明和公开错误文案都不写这两类说法。采集来源、实时读取路径和授权开关写在本技能、工作台和开发说明里。

## 生产数据只在工作台处理

用户 2026-12-08 定的硬规则：生产上的采集、历史回刷、派生指标计算都只在数据运营工作台（`/operations`）做，工作台里看得到、停得了、能从检查点续跑。任何 agent 或终端都不处理生产数据。回复和文档里不写在生产终端跑 `ingest`、`init`、`import-*`、`migrate`、`build-release`、`public-grant`、`public-admin` 的步骤，也不在终端直接调用 `run_ingestion`。命令行只用于本地开发库。

- 生产部署：`FINANCEDB_DATABASE_URL` 指向本机私有库 `sqlite:////var/lib/finance-data/private-v2.sqlite3`，里面只有运营账号、加密凭据和已保存的目标库设置。业务库是工作台保存的 MySQL（`targets.DatabaseTargets`），密码用私有库旁的 `<库文件>.credentials.key` 解密，只有 finance-data 用户读得到。命令行默认就连这个私有库，从来不会代入工作台保存的 MySQL。
- 工作台入口：全库离线 `POST /ops/jobs {mode: "history"}`；单表历史回刷 `POST /ops/jobs/history-backfill {dataset_id, start, end}`，可选 `codes` 只回刷部分代码（见下文「单表回刷指定代码清单」）；派生指标整组回刷 `POST /ops/jobs/history-backfill {group: "computed", start, end}`（页面上选「派生指标」→「整组回刷」）；分类和按表增量 `POST /ops/category-jobs`、`POST /ops/table-jobs`、`POST /ops/table-jobs/batch`（「全部立即更新」，见下文「按状态筛选和批量立即更新」）、`PUT /ops/table-schedules`；新鲜度刷新 `POST /ops/jobs/table-refresh`；停止 `POST /ops/jobs/stop?job_id=…`；代码迁移 `POST /ops/code-migrations/{id}/preview|start|stop`（见下文「代码迁移」）；按日期清除一张表的数据并重置分片 `POST /ops/date-resets/preview`、`POST /ops/date-resets`（见下文「按日期清除数据」）。停止或中断后用同一日期范围再提交就是续跑，已完成的分片会跳过。
- 防护（不要拆）：`targets.workbench_owner(url)` 判断一个库归不归工作台管。判断依据有三条：SQLite 文件旁有 `.credentials.key`；`operation_state` 里存了 `database_target`；或者有 `tushare_token`、`job_history`、`schedule` 记录。`__main__.WRITE_COMMANDS`（`init`、`demo`、`ingest`、`import-tick`、`import-fin-data-history`、`migrate`、`build-release`）碰到这种库，或 `--target-url` 指向这种库，都报 `WorkbenchOnly` 并退出 1。`status` 对这种库只读，不建表。`run_ingestion` 入口也会检查：只有 `JobManager` 的任务线程和实时线程设置了 `targets.WORKBENCH_JOB`，其他调用者写这种库都会被拒。测试要往工作台库里预置数据时，先写数据再保存 Token，或者在 `WORKBENCH_JOB` 上下文里写。
- 本地开发：用 `--database-url` 指向一个单独的开发库，例如 `sqlite:///data/dev.sqlite3`。和本地 `serve` 共用的库一旦有工作台记录，命令行也会拒绝写入。
- 库结构升级（`init`）、跨库复制（`migrate`）、发布库（`build-release`）、fin-data 历史导入（`import-fin-data-history`）在工作台里还没有入口，生产上要做时先问用户，不要在终端绕过。

## 任务并发和连接池

起因是 2026-12-09 22:04 生产机重启：`ccass_hold` 回补跑了 3 小时，增量任务一轮轮叠上去，每轮 16 个分类线程，匿名内存挤掉页缓存，系统开始颠簸；同时 15 条 MySQL 连接被占满，收尾写 `job_history` 时连接池超时，线程崩溃。#42（2026-12-10）加了任务上限、同表互斥并把并发统一调到 3 和 2，之后用户反馈增量太慢；2026-12-11 起增量和回刷分开取值，增量放宽，回刷保持 #42 的值，宽表另有约束。下面这些在工作台「参数配置」里查看和修改（见下一节），也能用环境变量覆盖；优先级是界面设置 > 环境变量 > 默认值。不在生产终端跑任何采集或写库命令。

| 环境变量 | 默认 | 范围 | 管什么 |
| --- | --- | --- | --- |
| `FINANCEDB_MAX_CONCURRENT_JOBS` | 2 | 1–16 | 工作台同时运行的采集任务数，超出的排队 |
| `FINANCEDB_INGEST_CATEGORY_WORKERS` | 6 | 1–16 | 分类增量和按表增量任务里同时采集的表数（#42 是 3，事故前 16） |
| `FINANCEDB_INGEST_WORKERS` | 4 | 1–16 | 增量任务里一张 Tushare 表同时发出的请求数（#42 是 2） |
| `FINANCEDB_HISTORY_CATEGORY_WORKERS` | 3 | 1–16 | 全库离线、单表回刷、派生指标整组回刷里同时采集的表数，不超过增量的值 |
| `FINANCEDB_HISTORY_WORKERS` | 2 | 1–16 | 上述历史任务里一张表同时发出的请求数，不超过增量的值；官方源和派生表在任何任务里也按它封顶 |
| `FINANCEDB_WIDE_TABLE_VALUES` | 500000 | 10 万–1000 万 | 宽表门槛：`len(fields) × row_limit` 不小于它就算宽表 |
| `FINANCEDB_WIDE_TABLE_SLOTS` | 1 | 1–4 | 增量、历史任务各自合计同时采的宽表数 |
| `FINANCEDB_TUSHARE_ENDPOINT_REQUESTS_PER_MINUTE` | 500 | 1–100000 | 每个 Tushare 接口每分钟请求上限（按 90% 发），旧名 `FINANCEDB_TUSHARE_REQUESTS_PER_MINUTE` 仍可用；需重启 |
| `FINANCEDB_MYSQL_POOL_SIZE` | 8 | 1–100 | MySQL 采集连接池常驻连接数（#42 是 5）；需重启 |
| `FINANCEDB_MYSQL_MAX_OVERFLOW` | 8 | 0–100 | 采集连接池可额外借出的连接数（#42 是 5）；需重启 |
| `FINANCEDB_MYSQL_CONTROL_POOL_SIZE` | 2 | 1–20 | 工作台状态小池的连接数，不额外借出；需重启 |

- 分模式（`ingest.category_worker_count(mode, limits)`、`fetch_worker_count(mode, limits)`，`limits` 是 `ops_settings.resolve()` 的结果，工作台传任务快照 `run.settings`）：任务 `mode` 是 `incremental` 用增量值，其余用历史值。历史值取 `min(HISTORY_*, INGEST_*)`，所以调低 `FINANCEDB_INGEST_*` 会同时压低回刷。新鲜度刷新的分类并发仍固定 1。全是官方源或派生表的任务不传 `workers`，沿用 `RoutingClient.workers`（1）。命令行 `ingest` 也按 `--mode` 取值。
- 每张表实际的取数并发是 `ingest.table_fetch_workers(profile, workers)`：宽表固定 1；`provider` 是 `official` 或 `computed` 的表不超过历史取数值；其余 Tushare 表用任务的值。
- 宽表（`ingest.wide_table`：`len(fields) × row_limit ≥ wide_table_values`，默认 50 万）目前只有 `stk_factor_pro`（261 万）、`cb_factor_pro`、`fund_factor_pro`、`idx_factor_pro`（71–89 万），其余表最多 37.5 万（`fund_basic`）。`JobManager._hold_dataset` 另给宽表按模式分名额（`wide_table_slots`，默认 1）：所有增量任务合计同时只采一张宽表，所有历史任务合计也只采一张，等名额时和同表互斥一样在闸门里等（占着一个分类槽），停止任务时立即退出。新加列很多或单页很大的表会自动算进宽表；测试 `test_only_the_factor_pro_tables_are_wide` 会提醒更新本段。
- 连接池要和并发匹配：最坏情况是两个增量任务各 6 张表，12 个表线程各占一条连接，再加实时快照、`/ops/state` 和取数线程里的名录读取，所以采集池默认 8+8=16 条，加小池 2 条，每个进程最多 18 条。`JobManager._check_pool_capacity` 在采集池小于「任务上限 × 增量分类并发 + `ops_settings.POOL_HEADROOM`（4）」时，启动时记 WARN `config.pool_undersized`（`detail` 有 `capacity`、`demand`）。调大分类并发或任务上限时同步调大连接池，并先看远程 MySQL 的 `max_connections`。

- 准入（`JobManager._admit`）：全库离线、单表回刷、分类和按表增量、新鲜度刷新都算任务；数据走查、补齐和实时刷新不算。任务在 `_launch` 时按提交顺序进队，超出上限时状态是 `queued`（页面显示「排队中」），可以停止，停止后记为 cancelled，不会开始采集。`queued` 在 `ACTIVE` 里，所以同表、同分类的冲突判定照常算排队中的任务。`/ops/state` 的 `job_slots` 给出上限、运行数和排队数。
- 同表互斥（`JobManager._hold_dataset`，经 `run_ingestion(dataset_gate=...)` 包住每张表）：同一张表同一时间只在一个任务里采，后到的任务等它采完。占着这张表的是历史任务（全库离线、单表回刷，且这张表不是它的依赖表）时不等：非依赖表记为 `blocked`，依赖表记为 complete 并写明「沿用库里已有数据」。`blocked` 在 `TABLE_RETRY_STATUSES` 里，按表计划 30 分钟后重试一次。依赖表 10 分钟内（`DEPENDENCY_REUSE_SECONDS`，同一自然日）已由别的增量任务采完，就直接沿用，不重复请求。自定义 `runner` 的测试不经过这道闸。
- 连接池（工作台用 `CollectionSettings.pool_options()`，命令行用 `storage.mysql_pool_options()`）：`operations` 表（`job_history`、`schedule`、分类和按表计划、全库离线和回刷视图）的 `read_operation`、`write_operation` 走单独的小池（`Store._control_engine`），其余读写走采集池。SQLite 只有一个引擎。`Store.engines` 列出全部引擎，`targets.open_mysql_store` 给每个引擎都挂 TLS 校验钩子，新加引擎时也要挂。每个进程最多占用「采集池常驻＋可借出＋小池」条 MySQL 连接，默认 18 条（#42 是 12 条，事故前 15 条，但事故前的线程数远超连接数）；调大前先看远程 MySQL 的 `max_connections`。
- 状态写入（`JobManager._write_op`）：任务收尾、调度线程（`_watch_schedule`）和采集进度回调里的写入，在 `_deferred_writes()` 里只进队，先更新内存（`last_target`、计划状态、任务历史），释放 `JobManager._lock` 之后由 `_flush_operations` 写库，失败重试 3 次（间隔 1 秒、2 秒）。仍然失败就留在队列里，下一轮调度检查（10 秒）或下一个任务启动时再补写，同时记一条 ERROR `job.persist_failed`（`detail.operation` 是写失败的状态名），补写成功后记 INFO `job.persist_recovered`。`/ops/state` 的 `pending_writes` 列出还没写进库的状态名。因为内存已更新，写库失败不会让同一张表马上再跑一轮。管理员在页面上的操作（保存计划、手动启动任务）仍然同步写库，失败照常报错，内存不变；后台正在重试补写时最多等 10 秒（`SYNC_WRITE_WAIT_SECONDS`），等不到就报「目标数据库正在补写工作台状态，请稍后重试」，不会一直占着 `JobManager._lock`。同名状态只保留最新值，写库顺序由 `_flush_lock` 串行保证。
- 测试见 `tests/test_job_limits.py`，`tests/test_concurrent_jobs.py` 里同一张表的两个任务改为依次采集。

### 参数配置（工作台）

- 定义在 `financedb/ops_settings.py` 的 `SETTINGS`（键、环境变量、默认、范围、分组、说明、是否需重启）。新增并发类参数时加在这里，`/ops/settings` 和页面自动带上；默认值以这里为准，别处不要再写常量。
- 存储：私有本地 SQLite（`DatabaseTargets.local`，和 Token、目标库配置同一处）的 `operations` 表，键 `collection_settings`，内容 `{"version": 1, "values": {...}}`，只存界面改过的项。不进 MySQL 业务库。读到越界或类型不对的值会忽略，`/ops/settings` 的 `discarded` 列出键名。
- 取值：`CollectionSettings` 在 `DatabaseTargets` 创建时读一次环境变量快照，之后不再读 `os.environ`。`saved()` 是界面 > 环境变量 > 默认；`active()` 对需重启的项（Tushare 限速、三个连接池参数）仍用启动时的值；`startup` 是启动快照。环境变量值非法时 `JobManager` 启动就报错。「恢复默认」是删掉界面值（PUT 传 `null`），于是回到环境变量，没设才是默认值。
- 生效：`_run_job` 在任务拿到名额后把 `active()` 存到 `run.settings`，分类并发、取数并发、宽表门槛和名额都按这份快照，运行中的任务不受后来的修改影响。任务上限 `_job_limit` 每次准入时现读，保存后 `_slots.notify_all()`，调大立即放行排队任务，调小不打断已在跑的任务。连接池和限速在进程启动时建好，改了只记 `pending`，页面显示「已保存 X，重启后生效」。
- 校验和风险：`validate` 要求严格整数且在范围内，页面和 `SettingsInput`（`StrictInt`）也拦。`ops_settings.risks` 按本机 CPU、内存（`machine_resources()`）和库里表大小给出 `pool_undersized`、`pool_restart_needed`、`cpu_tables`、`cpu_fetch`、`memory`、`wide_threshold`、`wide_slots`（warning）和 `history_*`、`max_connections`（info）。有 warning 时 `update_settings` 不保存，返回 `saved: false`，页面弹确认后带 `confirm: true` 重发。
- 日志：每次保存写 INFO `config.changed`（`kind=config`），`detail.user` 是操作人，`detail.changes` 每项有 `key`、`label`、`env`、`old`、`old_source`、`new`、`new_source`、`restart`，`detail.warnings` 是确认过的风险代码。只改来源不改值（例如把默认值固定为界面值）也记一条。
- 接口：`GET /ops/settings`（管理员）返回 `settings`、`risks`、`resources`、`restart_pending`、`discarded`；`PUT /ops/settings`（管理员、同源、非演示库）body 是 `{"values": {键: 整数或 null}, "confirm": false}`。
- 只有 `serve` 的工作台读界面值。命令行 `ingest` 和公开站进程只读环境变量。
- 测试见 `tests/test_ops_settings.py`。

### 按状态筛选和批量立即更新（工作台）

用户 2026-12-12 提的需求：「数据表定时增量」卡片按每张表最近一次运行的状态筛选，找出失败或停止的表后批量重新更新。

- 状态：`/ops/state` 的每行 `table_schedules` 带 `run_state`，由 `ops.table_run_state` 按 `TABLE_RUN_STATES` 归类：`success`（complete、done、empty、skipped）、`partial`、`failed`（failed、blocked、unsupported，以及没登记的状态）、`stopped`（cancelled、interrupted）、`running`（running、stopping）、`queued`（queued、starting，也包括到期待启动的行）、`never`（没有运行记录）。正在跑的任务里看这张表自己的进度。行上显示「等待 Token」时，`run_state` 仍按上一次的结果算。新加任务状态时同步改 `TABLE_RUN_STATES`。
- 页面：状态是一排可多选的按钮，每个按钮旁边是表数；数字按分类、更新方式、查找三个条件过滤后的结果来算，和点下去看到的行数一致。筛选逻辑在 `financedb/static/table-schedule-filter.js`（`tableScheduleFilter`，比 `app.js` 先加载，也能在 node 里 `require`）。四个条件都写进 `/operations` 的查询串（`tables_category`、`tables_kind`、`tables_q`、`tables_status`，用 `history.replaceState`），刷新后保留，也可以把链接发给别人。`tables_category` 为空表示全部分类，没有这个参数时用默认分类。
- 「全部立即更新（N）」：N 是筛选结果里没有 `active_job_id`、也没有 `start_blocked` 的表。点了先弹 `<dialog>` 确认，写明表数、筛选条件、前 8 张表和当前任务名额，确认后才发 `POST /ops/table-jobs/batch {"dataset_ids": [...]}`（管理员、同源、非演示库，最多 2000 张）。
- 并发保护不绕开：`JobManager.start_table_jobs` 按快、慢通道各调一次 `_launch_table_jobs(..., manual=True)`，和定时批次走同一条路：每个批次算一个任务，经过 `_admit` 排队，任务上限照常有效；每张表经过 `_hold_dataset`，同表互斥、宽表名额、遇到历史任务记为 `blocked` 都照旧。已在运行或排队的表、所在通道正忙的表（快任务同一时间只跑一个）不提交，列在返回的 `batch.skipped` 里；一张都没提交时报 409。手动批次不计入定时重试的 `attempts`。
- 批次里有多张表时不带 `refresh_dataset`，当前名录和名单表照定时批次的规则判断要不要重新拉快照；要强制重拉某一张，用这一行的「立即更新」。批次只有一张表时和单行按钮一样。
- 测试见 `tests/test_table_schedule_filter.py`（状态归类、名额排队、同表跳过、表锁、HTTP 权限，以及用 node 跑的筛选脚本测试，没装 node 时跳过）。

## 行情看板缺数核对

- 先比业务日期、标的代码和页面同步时间。宏观页和金银页统一按未舍入的相邻有效 DXY 收盘点位复算，差异超过 0.01 个百分点时标明比较日期。整张表有新日期，不能证明某个代码也已更新。检测会核对 `index_daily` 中的 `H11001.CSI` 和 `index_basic` 名录、纽约联储 EFFR 的同日发布情况、六币种收盘与 DXY 的点位及涨跌幅。缺全债时先核实交易日，不能直接套用 A 股日历。
- 「修复已检测缺口」不含历史预填。申万近 3 年、IMF 近 5 年含基月和全债指定日期只能在工作台核实后另行启动。复检时看每个行业的有效样本和各经济体的实际月份。
- 北京时间 21:30 后上金所和中债增量才包含当天。核实工作台实际计划，尤其是跨日采集的外汇、美元指数和美国利率。建议时间见 `schedule_policy.DASHBOARD_POLL_TIMES`，不会改写已保存的自定义计划。

## 运营日志

工作台的统一日志在 `financedb/ops_log.py`，用户 2026-12-09 定的规则：存私有侧本地 SQLite，所有级别统一保留 7 天、总量上限 2 GB，告警只在工作台提示，日志里完全不存 tushare.pro 地址。排查同步和抓取问题时看工作台「运行日志」面板或 `GET /ops/logs`，不登录服务器翻终端日志。

- 文件：私有库旁的 `<库名>.ops-log.sqlite3`（生产即 `/var/lib/finance-data/private-v2.ops-log.sqlite3`），权限 0600，表 `ops_events`。不进业务库：`create_schema` 拒绝外来表。打不开时退回内存，只留最近 2000 条，面板显示「仅内存」。
- 写入：`OpsLog.emit` 只入队，从不抛错；后台线程每秒或每 500 条批量写。队列满时丢弃并补一条 `log.dropped`，WARN/ERROR 走单独的队列。每小时按 7 天和 2 GB 清理一次。
- 上下文：`ops_log.bind(run_id=…, dataset_id=…)` 给代码块里的事件补字段；往线程池提交时用 `ops_log.carry(fn)`，否则上下文丢失。`ops_log.request_stats` 和 `note_retry`、`note_request_id` 汇总单个分片的重试次数、等待时长和 Tushare `request_id`。
- 脱敏：`Redactor` 替换已登记的 Token 和环境变量密钥，把 `*.tushare.pro` 改成 `[tushare]`，去掉 URL 查询串，并屏蔽 `token=`、`password=` 这类键值。`upstream_host` 遇到 tushare 主机直接置空。新加的上游请求事件要用 `ops_log.upstream(url)` 取主机和路径，不要直接存完整 URL。
- 错误：用 `log.exception(...)` 或 `ops_log.error_fields(exc)`，`classify` 给出 `error_code`（gateway、network、quota、token_invalid、storage_transient 等）。Tushare 40101「请指定正确的接口名」归 `api_unavailable`（面板「接口已下线」），不是积分或权限问题：Tushare 先认接口名再查权限，积分不够、没开权限报的是 40203。遇到它先核对 `api_name` 和文档，接口确实下线就在 profile 加 `offline_enabled: false`（先例 `stk_account_old`、`ggt_monthly`），不要反复重跑。traceback 只保留 financedb 内的帧和异常行，不带局部变量；导出也带这份裁剪后的 traceback。
- `financedb` logger 的 WARNING 以上会同时进日志（`system.logger`），并照常输出到 stderr。已经发了专门事件的地方给 `LOGGER.warning` 加 `extra={"ops_log": False}`（`ops.QUIET`），避免记两条。
- 级别约定：逐分片成功是 DEBUG，跳过的分片不记；部分失败和分片失败是 WARN；写库失败、任务崩溃、表失败是 ERROR。
- 接口（仅管理员）：`GET /ops/logs`（`before_seq` 翻页、`after_seq` 跟踪、可重复的 `level`、`target=current|all|<id>`）、`/ops/logs/summary`、`/ops/logs/export?format=csv|jsonl`、`/ops/logs/{event_id}`。`target_id` 是目标库标识的 sha256 前 16 位，切库后默认只看当前库。
- 测试见 `tests/test_ops_log.py`，全部用 MockTransport 和临时目录。
- 告警（`financedb/ops_alerts.py`）只在工作台提示，不推送钉钉、企业微信或邮件。告警存在同一个日志文件的 `ops_alerts` 表，规则挂在 `OpsLog.subscribe` 上，在写线程里跑。规则如下：
  - 同一张表连续 3 个分片失败，或连续 2 次任务失败；
  - `error_code` 为 `token_invalid` 或 `quota`；
  - `target.unreachable`；
  - 实时连续 3 轮失败，或同一实时来源连续 5 次失败；
  - `log.dropped` 或 `log.write_failed`。
- 另有两条规则由调度线程每分钟检查一次（`JobManager._check_alerts`）：
  - 定时计划到点 30 分钟后仍没启动，覆盖逐表计划和分类计划；
  - 表连续过期 2 小时以上，从定时新鲜度检测第一次发现过期时开始算。
- 同一目标库、同一规则、同一对象：未关闭时只累加次数；确认或恢复后 1 小时内不再提示。恢复事件会自动关闭告警，例如 `target.connected`、`token.changed`、表跑完 complete、`freshness.recovered`。已关闭的告警保留 7 天。
- 告警接口：`GET /ops/alerts`、`POST /ops/alerts/{id}/acknowledge`、`POST /ops/alerts/acknowledge`（全部确认）。`/ops/state` 的 `alerts` 字段供页面顶部横幅使用。

## 只读巡检入口

运营站给巡检 agent 单独做了只读摘要。远程巡检只能走公开 HTTPS，通过公开 API 读取脱敏后的最近运行日志。完整运行日志、导出和单条详情仍只给工作台管理员会话。巡检说明见仓库 [docs/inspection-agent.md](../../../docs/inspection-agent.md)。

- 进程：`GET /healthz` 只表示运营站进程应答，返回 `{"status":"ok"}`，不查库、不查采集、不查日志。公开 API 和看板本来就有同类 `/healthz`。
- 摘要：`GET /ops/inspect/health`、`GET /ops/inspect/summary`。只挂在 `financedb serve`，公开 API、官网、说明书、看板不挂。只接受 GET，其他方法 405。不启动任务，不写业务库，不跑新鲜度检测，不确认告警。公开 API 不提供 `/inspect/summary`。
- 远程运行日志：`GET /inspect/logs` 只挂在公开 API 进程。只接受 GET。返回最近最多 50 条：`ts`、`level`、`dataset_id`、`run_id`、一句脱敏 `message`。不返回导出、详情、traceback、主机、端口、库名、路径。
- 快照：工作台把脱敏后的最近日志写到私有库旁的 `<库名>.ops-inspect-logs.json`，权限 0600。可用 `FINANCEDB_INSPECT_LOG_SNAPSHOT` 改路径。公开 API 只读这份快照，不持有管理员会话，也不打开完整日志库。公开 API 进程必须配置同一路径。
- 凭据：环境变量 `FINANCEDB_INSPECT_KEY`，由部署的人设置和轮换，至少 16 位可见 ASCII，不进仓库，接口不回显。请求头 `X-Inspect-Key`。工作台巡检摘要和公开 API `/inspect/logs` 共用这枚凭据，但公开 API 进程要单独配置。未配置、没带、带错一律 401，不区分原因。公开 API Key（`X-API-Key`）和管理员会话都不能代替。巡检凭据不能调任何写接口，不能读工作台 `/ops/logs*`、`/ops/state`、`/ops/freshness`、`/ops/alerts`。
- 摘要只含：进程（启动时间、`code_version`、目标库状态和固定说明、Token 是否已保存、日志是否仅内存/写失败/积压）、覆盖（已初始化分类数、表级统计、落后表和空表的 `dataset_id` 与日期、代码核对表的 `updated`/`complete_date`/`coverage_ratio` 或 `coverage_pending`）、新鲜度（读工作台已缓存的检测结果；缓存超过 30 分钟或还没有结果时 `freshness_stale_cache: true`，并给出 `freshness_checked_at`）、失败任务（运行中/排队任务的 id、通道、状态、表数，最近失败或部分完成的表及截断消息，`job_slots`，`pending_writes` 名字）、告警摘要（未关闭条数和规则、对象、级别、次数、时间、标题）。不含密钥、主机、SQLite 路径、完整日志、业务明细、缺码清单。
- 新鲜度：工作台自己的定时检测和管理员 `GET /ops/freshness` 仍会算一遍并在状态变化时写运行日志。巡检入口只读这份缓存，不触发检测。表级 `max_date` 不等于每个代码都已更新。
- 相关表：业务覆盖在 `dataset_counts`；运行日志 `ops_events`、告警 `ops_alerts` 在私有库旁的 `<库名>.ops-log.sqlite3`。远程巡检不读这些表的全文。
- 授权仍只在 `https://open-api.invstbot.com/admin/users`。巡检凭据不授予任何数据集读取权。
- 测试见 `tests/test_ops_inspect.py`、`tests/test_public_inspect_logs.py`。

## 公开 API 数据集授权

公开 API 按用户名白名单开放离线业务表，默认拒绝，管理员账户也不例外。授权在公开账号库的 `account_dataset_grants`（`user_id`、`dataset_id`），由 `Accounts.__init__` 用 `CREATE TABLE IF NOT EXISTS` 补建，`_assert_isolated_schema` 的允许表名同步加了它。账号库只有 SQLite，业务库用 SQLite 或 MySQL 都不影响授权。不往业务库加授权表。

- `public_api.authenticated` 每次请求读 `Accounts.granted_datasets(user_id)`，生成 `scopes={id: None}`。`PublicQuery._columns`：未登记的表 404 `dataset_not_found`，已登记但未授权 403 `dataset_forbidden`，错误信封仍走 `_problem`，不带行数和日期。目录只列已授权的表。CSV 和游标翻页同样受限，撤销后旧游标也是 403。
- `/v1/realtime` 对原有 11 张 Tushare 实时表只看 `FINANCEDB_REALTIME_PUBLISHED_DATASETS`，不接这份白名单。公开读取默认走互联网行情和本库平台快照，不穿透 Tushare 实时接口。允许穿透的用户在开放站点 `/admin/users` 单独打开「Tushare 实时穿透」，默认关闭。数据集授权仍只在该页管理，不放回运营工作台。`realtime.RESTRICTED_REALTIME` 里的 `rt_precious`、`gold_cross_spread`、`rt_global_idx`、`rt_us_k`、`rt_global_quote`、`rt_sector_flow`、`rt_market_flow`、`rt_sw_participation` 反过来只看白名单：未授权 403 `dataset_forbidden`，不受环境变量影响，见下文「贵金属实时」「港美股指数和美股实时（腾讯）」「原油、比特币实时（新浪）」和「盘中板块资金流（东财）」。
- 命令行 `public-grant --all-datasets` 不含这 8 张受限实时表（`grantable_datasets` 里带 `restricted: true`），必须用 `--dataset` 点名；`--all-datasets --revoke` 会一起撤掉。
- 授权在开放站点（官网 website 进程，生产 `https://open-api.invstbot.com/admin/users`）的「用户管理」里按用户管理，只有开放站点管理员（`public-admin` 提升的账户）能看能改。每行有「数据集授权」列（已授权个数和「管理」），点开后按分类勾选、全选、筛选，「保存授权」整体替换。接口在 `public_accounts.mount_public_accounts`：`GET /auth/admin/datasets`（可授权目录）、`GET|PUT /auth/admin/users/{user_id}/datasets`（PUT 整体替换，走 `Accounts.set_user_dataset_grants`，校验同源 `Origin`；请求体上限 64 KiB），`GET /auth/admin/users` 多带 `dataset_count`。可授权的表是 `web.grantable_datasets(profiles)`：有业务表的数据集，加上 `RESTRICTED_REALTIME` 里的 8 张受限实时表（分类「实时行情（按用户授权）」）。
- 运营工作台（`financedb serve`、`/operations`）不管公开站点的用户，也没有授权界面和 `/ops/public-grants` 接口，不要加回去。`account.html`、`account.js` 两边共用，授权部分只在 `/auth/session` 带 `dataset_grants: true`（仅开放站点）时显示。
- 已有账户升级后没有任何授权。生产上一律由开放站点管理员在 `/admin/users` 勾选，不在生产终端跑 `public-grant`。命令行 `public-grant`（`--all-users`、`--dataset`、`--category`、`--all-datasets`、`--revoke`、`--list`）和 `public-admin` 只用于本地开发账号库。
- 新加的测试账户要先 `set_dataset_grants`，否则读表会 403。

## 公开 API 调用契约

2026-12-31 按评估报告补的公开契约。不改表名、业务键和已入库列。不灌外部数据，不改成能力型 URL，不默认开放，不默认穿透 Tushare。生产授权仍只在 `https://open-api.invstbot.com/admin/users`。

- 429 不再共用 `quota_exceeded`：分钟频率 `rate_limited`，日额度 `daily_quota_exceeded`，并发上限 `concurrency_limited`，账号限流表打满 `limiter_saturated`。四种都保留 `Retry-After`。日额度等到北京时间次日 00:00，调用方应停止自动重试。旧调用方若写死 `quota_exceeded`，说明书要求把这四个码都视为 429。403 仍是 `dataset_forbidden`，未登记仍是 404 `dataset_not_found`。实现见 `financedb/public_api.py`。
- 外部 Agent / 脚本取数说明在说明书 `/agent` 和 `/llms.txt`（`financedb/public_agent_guide.py`）。顺序是先 `GET /v1/datasets`，再看定义（字段、业务键、覆盖、`point_in_time`），再按 `code`/`start`/`end`/`fields` 取行，用 `next_cursor` 翻页。实时先看 `/v1/realtime`，按代码最多 20 个，必须读 `stale`。空值不补零。大结果落盘，对话只报摘要。
- 大表查询纪律写进公开说明书、OpenAPI 和取数说明：必须带代码或日期窗口，禁止用行接口无筛选扫全表。继续用游标和 CSV，不做全市场 Parquet。服务端暂不因缺窗口返回 422：看板多数请求已带代码或日期，但行业估值按日不带代码；行情助手 `QueryRows` 的代码和日期都可选；现有测试和公开契约仍接受无筛选翻页。若对大表收紧 422，会误伤这些调用方，也会碰到名录、日历等小表，所以本批只改说明。
- 说明书、OpenAPI、产品说明书与真实目录字段对齐：`complete_date`、`coverage_ratio`、`point_in_time`、`updated`、`as_of`、403/404。目录里的 `updated` 不是单只股票已更新。
- 改说明书、`/agent`、`/llms.txt`、OpenAPI 说明或官网中文时，先按上文「公开站中文」润色再提交。公开说明不提 Tushare 上游，也不提穿透。
- 本地核对说明书：`.venv/bin/python -m financedb serve-public docs --preview`，打开 `http://127.0.0.1:8771/`。测试：`.venv/bin/python -m unittest tests.test_public_api tests.test_public_site tests.test_review_optimizations`。

## 接入

新的官方数据只加进现有链路，不另起框架：

- 数据集写在 `catalog/official_profiles.json`，`provider` 为 `official`，`category` 为「官方公开数据」。`load_profiles()` 会把它和 Tushare 的 `catalog/profiles.json` 合在一起。业务表名等于数据集 `id`。
- HTTP 读取走 `OfficialClient`。历史和增量走 `plan_partitions` 和已有检查点。生产上在工作台用「单表历史回刷」补历史，在「按表定时增量」启用增量。本地开发库可以用 `python -m financedb --database-url sqlite:///data/dev.sqlite3 ingest history|incremental --dataset <id>` 试跑。
- 公开 API 是 `GET /v1/datasets/{id}` 和 `GET /v1/datasets/{id}/rows`，新表要管理员授权后用户才能读。在线说明书是 `/datasets/{id}`，示例放在 `financedb/api_reference.py` 的合成行里，不拿真实上游响应当示例。
- 给 C 端的响应不带 `tushare.pro` 直链。公开站中文也不提 Tushare 上游，也不提穿透，见上文「公开站中文」。`GET /v1/realtime` 仍返回 `doc_url`，值为 `null`，不按 `doc_id` 拼链接。说明书 `/realtime` 的页面和示例 JSON 同样不放该直链。`GET /v1/source-catalog` 保留 `document_url` 和顶层 `source`，其中的直链改为 `null`。本地运营站对非管理员（普通注册用户和不带 `admin` 的 API 密钥）同样不给直链：`/v1/datasets` 和 `/v1/datasets/{id}` 保留 `source_url`，值是 tushare.pro 直链时改为 `null`；`/v1/api-reference*` 只对管理员带 `source_url`。管理员看到的不变。运营页和说明书页的「来源文档」链接只看 `source_doc_url`：服务端只在管理员且链接是 tushare.pro 时填值，其他情况为 `null`；前端有值就显示，不在 `financedb/static/` 的任何文件里写 tushare.pro 字样或主机名判断，静态资源不鉴权，普通用户也能下载。采集目录里的 `doc_url` 仍用来按 `doc_id` 对齐数据集。不改数据集 `id`、`doc_id` 和业务键。行情字段 `source` 的值 `tushare` 是来源名，不是链接。
- 不改已经入库的 Tushare 表，也不改已经入库的官方表的列和业务键。
- 测试用夹具，不请求真实上游。
- SEC 必须设置 `FINANCEDB_SEC_CONTACT`（或 `SEC_CONTACT`），内容是真实姓名和邮箱（「Name name@example.com」，原样作 User-Agent）。403 的分类和全进程共用的限速见「采集行为」。
- `sec_company_facts` 不把整份 companyfacts 历史解析进内存。只保留 us-gaap 里落在该分片申报日窗口的概念、单位和事实。SEC 每日索引缓存最多 32 天，超出后淘汰最久未用的日期。
- `sec_company_facts`、`sec_form4_trade`、`sec_13f_holding`（`STREAMED_SEC_DATASETS`）经 `OfficialClient.iter_sec_batches` 逐批读：companyfacts 一家公司一批（批号是 CIK），Form 4 和 13F 一份申报一批（批号是 accession）。采集时每批经 `apply_business_rows` 按业务键覆盖写入后就释放，检查点只在当天结束时写一次，行数用已写入的累计数，不按空列表记 0 行；当天没有行记成 `empty`。走查同样逐批比对，只留有差异的批的摘要，计划项带 `batch`；修复只重下该公司或该申报。没有 `batch` 的旧计划项要求重新走查。直接调用 `query()` 仍返回整天的行，只给夹具和临时查询用，采集、走查和修复都不走它。
- `FRED_API_KEY` 可以空着。空着时读 `fredgraph.csv`；设了之后先试 FRED API，失败再改读 CSV。

## 派生指标

本库第一次存计算值，用户 2026-12-08 同意，只用于 invstbot 例行任务（方案在 Project 存储 `plans/routine-task-data.plan.md`）。

- 数据集写在 `catalog/computed_profiles.json`，`provider` 为 `computed`，`category` 为「派生指标」，`mode` 用 `history`（`derived` 被 ingest 和运营页当作不采集）。`load_profiles()` 把它和另外两份 profile 合在一起。
- 计算在 `financedb/computed.py`。`run_ingestion` 用 `with_computed` 把 computed profile 交给 `ComputedClient`，它只经 `Store.scan_rows` 读本库业务表，不连 fin-data，不请求外部上游，也不需要 Tushare Token（`catalog.needs_tushare`）。分片、检查点、调度、运营页、走查、公开 API 都走原链路。
- 生产上的历史回刷在工作台「单表历史回刷」里选「派生指标」→「整组回刷（N 张表）」，一次提交 `provider: computed` 的全部表，N 随目录自动变（`JobManager.start_history_backfill(group="computed")`，走单表回刷通道，同一时间只跑一个回刷）；也可以单选一张表。增量在「按表定时增量」里按表启用。本地开发库才用 `ingest`。新加派生表只要写进 `computed_profiles.json`、在 `computed.py` 的 `HANDLERS` 和 `COMPUTED_DATASET_IDS` 登记，就自动进整组回刷。
- 历史分片 id 由 `api_name`、`fields`、`params`（含 `market`、`start_date`、`end_date`）、`request.version` 和 scope `history` 算出。窗口从开始日期起每 `window_days` 天切一段，所以只要开始日期不变（`equity_tech_indicator` 填 2026-01-01），重跑就会跳过已完成的分片，只多出结束日期之后的新窗口。改开始日期会让窗口全部错位、整段重算（按业务键覆盖，不会写坏）。增量的 scope 是 `incremental:<日期>`，不复用历史分片。
- 输入缺一天就不写那天，增量回看 10 天，迟到的输入在下次增量补上。不拿前值顶。
- 例行任务的四张表：`equity_tech_indicator`、`metal_indicator_daily`、`gold_factor_daily`、`bullion_holding_change`，口径见 [datasets.md](datasets.md)。指标照 ai-agent-platform `58e9272c` 的 `tech_snapshot.py` 和 `gold_factors/factor_core.py` 逐行移植成纯 Python，不加 pandas、numpy。改口径要先和 invstbot 对齐。
- 自选和产品详情（Project 存储 `docs/watchlist-detail-reply.md`，用户 2026-12-09 拍板）加的派生表，口径同样见 [datasets.md](datasets.md)：
  - `usd_index_daily`：ICE 六币种美元指数，输入 `fx_daily` 六个 `.FXCM` 的 `bid_close`，缺币种当天不写。`fx_daily` 按日期不带代码整天采，没有代码白名单，`USDSEK.FXCM` 跟着 Tushare 当天的返回一起进表，不用改采集；fin-data 的 DXY 也一直从 Tushare `fx_daily` 读这个代码。生产上有没有回补到 2010 年，看 `GET /v1/datasets/fx_daily` 的范围或工作台的已入库日期；缺了就在工作台对 `fx_daily` 做单表历史回刷，再回刷 `usd_index_daily`。
  - `eps_consensus`：由 `report_rc` 按预测年度汇总的卖方一致预期，180 天窗口、每家机构取最近一份、等权，对齐 fin-data `core/open_market_consensus.py`。只有有新研报的日子才有行，读「截至某天」的一致预期取 `calc_date` 不晚于那天的最近一行；那一行的窗口是从它的 `calc_date` 起算的，研报稀少的股票可能比今天早几个月，用 `calc_date` 判断新旧。`report_rc` 没回补到的区间，这张表也是空的，先在工作台回刷 `report_rc`。不做评级分布、预期修正动量（fin-data 产品 283、285），也不按最新年报定 FY1–FY3，由调用方按 `year` 选。
  - `industry_peer_valuation`：申万一级、二级行业每日整体 PE-TTM、整体 PB、个股倍数分布、年报 ROE 分布和总市值。第 2 版新增 5 列，工作台初始化旧库时补列，随后更新公开 API 和看板。通过工作台对「申万行业估值分布」做单表历史回刷，旧分片不会阻止新版本重算。成分按 `index_member_all` 的纳入、剔除日期取当天在册的，所以要先在工作台更新 `index_member_all`，再回刷这张表；`daily_basic`、`fina_indicator` 没回补到的日期，这张表也没有或 ROE 为空。不存个股在行业里的分位和「最便宜、最贵前 5」名单，调用方用 `daily_basic` 和本表的分位自己比；只存 PE 最低、最高的成分股代码。不做申万三级。
- 行情看板阶段 C（用户 2026-12-12 定）加的派生表，口径见 [datasets.md](datasets.md)：
  - `index_ew_pe`：上证指数、沪深300、创业板指的等权 PE(TTM)（正 PE 调和平均）。沪深300、创业板指的成分读 `index_weight` 当天或之前最近一期快照，超过 62 天的快照不用；`index_weight` 是 28 天一窗乘全部指数代码的表，回刷成本高，只要这两个指数的成分时在「单表历史回刷」的代码清单里填 `000300.SH, 399006.SZ`，只跑这两个代码（见「单表回刷指定代码清单」）；看板的 PE 分位用这两个指数在表里的全部历史（见「行情看板」），所以快照能补多早就补多早，表本身的历史起点是 2015-01-01。上证指数不在 `index_weight` 里，按 `daily_basic` 当天的沪市 A 股近似；看板的上证估值卡不读这一行，改用沪深300等权 PE 作代理（与参考站一致）。
  - `a_turnover_concentration`：全 A 成交额前 5% 个股的成交额占比，输入 `daily` 的 `amount`。
  - 两张表都按代码分批读 `daily_basic`、`daily`（`computed.EW_CODE_BATCH`，每批 400 个代码），每分片 31 天，起点 2015-01-01，每天 18:30 增量回看 10 天。回刷在工作台「单表历史回刷」→「派生指标」里单选或整组回刷；增量在「按表定时增量」里启用。
- 本地开发库试跑（只用于开发库，生产在工作台）：`python -m financedb --database-url sqlite:///data/dev.sqlite3 ingest history --dataset usd_index_daily --start 2024-01-01 --end 2024-12-31`。`ingest incremental --dataset <id>` 同理。
- `equity_tech_indicator` 每天只用截至当天的 120 根日线，按当天复权因子前复权（即那天收盘后跑 `tech_snapshot.py` 得到的值）。以后除权不改已存的行，不用整段重算。
- `equity_tech_indicator` 按代码分批读输入（`computed.TECH_CODE_BATCH`，每批 200 个代码）：先用 `Store.instrument_values` 取日线表的全部代码（走 `ix_<表>_source_code` 的 group-by 索引扫描），再每批各读一次日线和复权因子，`scan_rows(..., codes=批)` 读完再发下一条，同一时间只占一条连接。2026-12-10 之前是整个市场一条查询读「分片 31 天＋回看 550 天」：WHERE 和 ORDER BY 都是归一化日期的 CASE 表达式，MySQL 不用日期索引，全表扫描后把整个窗口排完序才返回第一行，生产上超过 `FINANCEDB_MYSQL_READ_TIMEOUT`（120 秒）报 2013「查询时连接中断」。分批后每条查询按 `(ts_code, trade_date)` 索引取范围，只排这一批的行。不要改回整市场一条查询；新加的派生表要读长回看窗口时也按代码分批。这个问题不需要调大 `FINANCEDB_MYSQL_READ_TIMEOUT`，也不需要加索引。测试见 `tests/test_computed.py` 的 `test_equity_inputs_are_read_in_code_batches`。
- invstbot 在公开站点的账号是 `lingwu`。部署后由开放站点管理员在 `https://open-api.invstbot.com/admin/users` 找到 `lingwu`，在「数据集授权」里勾选这 14 张表后保存。保存是整体替换，要保留已勾的表：`daily`、`adj_factor`、`fund_daily`、`fund_adj`、`hk_daily`、`hk_adjfactor`、`us_daily`、`us_adjfactor`、`daily_basic`、`issuer_bullion_holding`、`equity_tech_indicator`、`metal_indicator_daily`、`gold_factor_daily`、`bullion_holding_change`。
- 自选和产品详情新加的表（`usd_index_daily`、`ggt_top10`、`eps_consensus`、`industry_peer_valuation`）上线后要另外勾给 `lingwu`，同样保留已勾的表。
- 行情看板的派生表（`index_ew_pe`、`a_turnover_concentration`）勾给看板专用账号，见「行情看板」。

### 公募基金：场内日折溢价

- `fund_premium_daily` 复用 ifund 272 的同日公式（`product_calculations.premium_rows`），不调用 ifund。保留完整 `ts_code`，用 `fund_basic.market=E` 和沪深后缀识别场内角色，不按今天是否在市排除过去的日线；不保证全是 ETF。`fund_type` 只认 ifund `product_nav_types.NAV_UNIT_TYPES` 里的明确类型，不按名称猜，不把货币万份收益当成单位净值。主档是当前快照，不能证明历史分类。
- 同一净值日多版沿用 `gold_factor_daily` 的最新公告规则，有公告胜过无公告；选中版本无效不回退。`fund_nav` 可保留多条公告日为空且数值不同的行，最新候选同日（含均无公告）净值冲突不计算，不能根据返回顺序选值。只对同日有效交集写行，不是 ifund 的整窗完整性承诺，也不是时点回测数据。每 31 天一窗、每批最多 200 个代码，一次主档筛选加每批至多两次本库读取，无外部请求。单表支持指定代码，整组不支持。
- 部署后在工作台先核对 `fund_basic`、`fund_daily`、`fund_nav`；缺主档先更新，缺日期先回刷两张日表。派生表不自动拉取输入。再在「单表历史回刷」→「派生指标」选该表，先验证少量完整代码与短窗口，核对公告日、分母和正负方向后再扩大范围。「数据表定时增量」默认时间 22:00（北京时间），回看 10 天。已完成（含空）分片会跳过，增量窗口外的补数可用指定代码的独立分片；上游撤回或变无效不会自动删除旧派生行，需在工作台核查。开放站点按需单独授权，保留原勾选。测试见 `tests/test_computed.py`、`tests/test_workbench_only.py`。

### 公募基金补差：同源、派生和东财适配

2026-12-14 按 ifund `ba9c384` 的口径接入，不调用 ifund，不导入其业务库，不恢复 `ifund_base_sync`。东财、天天基金是第三方网站；`provider=official` 只表示走 `OfficialClient`，目录分类是「公募基金（第三方）」，不能写成监管或发行人官方披露。字段、分页和请求量见 [fund-market.md](fund-market.md)、[fund-people.md](fund-people.md)、[fund-disclosure.md](fund-disclosure.md)、[fund-reports.md](fund-reports.md)，表清单见 [datasets.md](datasets.md)。

- 默认可采集，也默认可授权，跟库里其他表一样出现在单表历史回刷、数据表定时增量和工作台分类里。代码范围是当天 `fund_basic` 和回刷时手填的代码清单，不再用试采代码收窄。不进全库离线（`load_profiles` 给 `fund_review` 写 `full_offline_enabled: false`）：这些表按代码串行，报告七表不能跟全库离线一起对全市场开历史。逐表定时默认关闭，要在「数据表定时增量」里单独打开。两张东财全量快照仍是整批。
- 凡是东财六位主体，发请求前都用**当天** `fund_basic` 的 E/O × D/I/L 六片完整回执核验六位唯一、市场和后缀。缺片、冲突、市场不符或货币类型不在「货币型」「货币市场型」都不发请求、不记完成。`fund_money_income` 的自动规划同样只取这两类，显式代码也要再验。`O` 对应 `.OF`，`E` 对应 `.SH` 或 `.SZ`。同级份额、被投基金和持仓证券保持原码，不拼成主体。
- 申赎和分类按整张表的一个北京时间 `observed_at`（ISO 微秒，带 `+08:00`）替换；整批验证后只发布主档唯一匹配的代码，显示覆盖数并把待核代码记录在 `fund.identity_unmatched`。若已入库代码的身份变得不明确、旧代码缺失超过一半、整批为空或时间混杂，保留旧批。其他代码退出需两次独立观测确认同一缺失集合。经理任期、费率阶梯和同类收益按 `ts_code + observed_date + snapshot_id` 保留同日整组，摘要相同则幂等，同日两版都留，不取并集。行业配置按基金整组替换，名录没有行业个数，空结果不写成零持仓。
- `fund_share_otc` 仍用 Tushare `fund_share`，不改原 `fund_share`。按自然日、不传 `market` 走完分页后再只留 `.OF`，单位万份。近 5 个自然日没有记录不记空完成。历史下界 1990-01-01 只是探测，不是已验证覆盖。
- 报告七表按公告日 `code_window`。工作台「公募基金补差」和单表回刷按下面三条操作，真实版式和历史上限都还没验证：
  - 预算：七表各跑同一代码、同一公告日窗口时，索引有 P 页、季报 Q 份、年报或中报 L 份，合计约 `7P+4Q+2L` 次请求（不含重试）。这是各表分开运行的估计。同一任务中索引按完整代码和公告日窗口共享，PDF 文本按公告编号复用，全部命中时约为 `P+Q+L` 次。每份明细仍核对身份与标题。
  - 分批：先填少量完整代码和短公告日窗口核索引，再取明细。单表回刷代码清单最多 200 个。第三方基金请求串行，不要七表同时对全市场开历史。
  - 去重边界：检查点只跳过同一张表、同一代码、同一窗口里已完成的分片，各表独立记录完成情况。索引里的公告编号必须唯一，重复就整窗失败，不静默合并。业务键含 `ann_id`：同一编号内容变化会覆盖，`pdf_sha256` 只供对照；不同编号的修订都留，不能按编号大小或下载顺序选最新。下游先读索引再对明细，最新一份缺失、歧义或不完整时不回退旧版。
  - `fund_report_holder` 只接受单一份额的年报、中报。`fund_report_stock` 只有 `is_complete=1` 才表示明细市值与报告里的股票总额勾稽；为 0 时只供逐行看，前十和多份额共享组合不是全组合。缺市场时用当日完整 `stock_basic` 的六位唯一结果，冲突就停。
- 2026-12-22 调整了第三方基金增量。自动采集遇到身份不明的代码，不请求、不记完成。缺目标报告期或明确缺页时，已核验的历史记录可先保存，缺口仍待核。快照不发布缺项整组。只剩身份、披露或解析问题且所有分片均已检查时，逐表定时等下一计划再查。网络异常仍按原定时规则重试。跨午夜只固定历史窗口和检查点的计划日，主档回执和快照仍看实际日期。日志 `fund.quality` 按原因给出数量和样例。
- 报告七表、股债持仓、财务指标和费率变更的请求版本已升至 2。部署后再次回刷指定历史窗口时，旧版检查点不再跳过这些分片。先少量验证，不需要清表。
- 本地派生在 `financedb/fund_metrics.py`、`financedb/fund_exposure.py`，仍由 `ComputedClient` 只读本库。区间收益、风险、基准分量、持仓股表现和分类暴露都是当前观察，不是时点历史。风险基准默认不绑定；只有完整代码和基准原文都对上 `benchmark_bindings` 才读 `index_daily`。CLS 没有来源，不做。`fund_migration.preview_export` 只预览带有来源证据的份额、持仓和拆分样本，不写库、不生成采集回执。
- 公开侧默认出现在可授权目录。哪个用户能读只在开放站点 `https://open-api.invstbot.com/admin/users` 按用户和数据集授予；未授权是 403，不是匿名可读。工作台不加授权。采集和授权是两件事。
- 验收只在工作台：先刷新当天 `fund_basic`，在「公募基金补差」看采集范围；历史表走单表回刷，当前快照走按表更新。公开读取在开放站点按表勾选，并保留原勾选。真实历史覆盖、限流和再分发授权都还没验证。

## 贵金属实时

用户 2026-12-08 同意照 fin-data 接这几个来源，条件是两张表不进说明书、只按用户授权给 invstbot（公开站点账号 `lingwu`）。代码在 `financedb/realtime_precious.py`，表结构登记在 `financedb/realtime.py` 的 `RESTRICTED_REALTIME`（不在 `REALTIME_DATASETS`，所以不进 `realtime_catalog()` 和说明书 `/realtime`）。

- `rt_precious`：代码 `XAUUSD`、`XAGUSD`、`GC` 来自黄金价格网 `jin.js` 的 `hf_XAU`、`hf_XAG`、`hf_GC`；`AUTD`（上金所 Au(T+D)，元/克，用户 2026-12-09 同意）来自同一文件的 `gds_AUTD`，不是 AU9999，不拿 AU9999 顶；`AU9999` 先读东方财富 push2 `ulist.np`（`secid=118.AU9999`，`ut` 可用 `FINANCEDB_EASTMONEY_UT` 覆盖），失败再读 `jin.js` 的 `SGE_AU9999`。列 `current_price`、`last_close`、`change`、`change_percent`（两位小数，采集时用现价和昨收算；fin-data 的 AUTD 涨跌幅是相对开盘价，切过来数值会变）、`open`、`high`、`low`、`date`、`update_time`、`source`。
- `jin.js` 的 `hf_` 和 `gds_` 条目字段位置相同（2026-12-09 对线上 11 个条目核对）：0 现价，1 不用（空、0 或昨收的拷贝），2 买价，3 卖价，4 最高，5 最低，6 时间（北京时间），7 昨收，8 开盘，12 日期。2026-12-09 之前的版本把 1、2、3 当成开盘、最高、最低，那之前写进去的 `open`、`high`、`low` 不对；快照每轮覆盖，下一轮就更正。开盘为 0 时写空。最高、最低会按现价放宽。`gold_cross_spread` 的 `source_time` 只看 `AU9999`、`XAUUSD`、`GC` 三条腿。
- `gold_cross_spread`：代码固定 `AU9999-XAU`，由同一轮 `rt_precious` 算：`spread_usd_per_oz = round(Au99.99×31.1034768/汇率, 2) − XAU`，`spread_pct` 三位小数；`fut_spread_usd_per_oz` 用本库 `fut_mapping`（`AU.SHF`）最新主力的 `fut_daily` 收盘对 `GC`。汇率先用腾讯 `whUSDCNY`，取不到用本库 `fx_daily` `USDCNH.FXCM` 最新 `bid_close`（`fx_source` 写明）。缺腿时 `available=false`、价差为空，不拿旧值顶。
- 运营站实时循环在北京时间周一 06:00 至周六 06:00 每 120 秒刷新一次，手动刷新也会带上；必须设 `FINANCEDB_PRECIOUS_REALTIME=1` 才会请求这三个上游，默认不请求。不需要 Tushare Token，但运营站的实时循环仍要求已设 Token 才启动。
- `/v1/realtime/{id}` 读这两张只走平台快照，不做逐请求的上游直连；`stale` 和 `age_seconds` 照原有规则算（超过 240 秒为 stale）。
- 授权：部署后由开放站点管理员在 `/admin/users` 给 `lingwu` 勾选「实时行情（按用户授权）」下的 `rt_precious`、`gold_cross_spread`。`AUTD` 是 `rt_precious` 的新代码，不用另勾。
- 本地验证：`.venv/bin/python -m unittest tests.test_realtime_precious`，全用夹具、临时 SQLite。要连真实上游试跑，只在本地开发库上起运营站（`FINANCEDB_PRECIOUS_REALTIME=1 .venv/bin/python -m financedb --database-url sqlite:///data/dev.sqlite3 serve`，设好 Token 后在 `/operations` 点手动刷新）。

## 港美股指数和美股实时（腾讯）

用户 2026-12-09 同意用腾讯 `qt.gtimg.cn`（fin-data `/api/v1/realtime/quotes` 的同一来源）建两张受限实时表，条件和 `rt_precious` 一样：不进说明书，只按用户授权（给 `lingwu`）。代码在 `financedb/realtime_tencent.py`，两张都登记在 `RESTRICTED_REALTIME`，不在 `REALTIME_DATASETS`，所以不进 `realtime_catalog()`、说明书 `/realtime` 和 `FINANCEDB_REALTIME_PUBLISHED_DATASETS`。开关是 `FINANCEDB_TENCENT_REALTIME=1`，默认不请求腾讯；运营站和公开 API 进程各自要设。

- `rt_global_idx`：固定名单 `GLOBAL_INDEXES`，代码 `HSI`、`HSTECH`、`HSCEI`、`NDX`、`SPX`、`DJI`、`IXIC`，对应腾讯 `hkHSI`、`hkHSTECH`、`hkHSCEI`、`usNDX`、`usINX`、`usDJI`、`usIXIC`。标普 500 在腾讯是 `usINX`，`usSPX` 不返回数据。列 `name`、`close`、`pre_close`、`open`、`high`、`low`、`source`、`source_time`、`collected_at`。运营站实时循环在北京时间周一 06:00 至周六 08:00 每 120 秒请求一次（7 个代码一个请求），手动刷新也带上；失败的一轮不覆盖上一轮的快照。`/v1/realtime/rt_global_idx` 只读平台快照。改名单要先问用户和 invstbot。
- 别名（`GLOBAL_INDEX_ALIASES`，2026-12-09 按 invstbot 的指数分类核对）：`DJIA`、`INDU` → `DJI`；`COMP` → `IXIC`；`GSPC`、`INX` → `SPX`。别名不采集、不入库，`/v1/realtime/rt_global_idx?codes=DJIA` 读 `DJI` 那一行，返回时 `ts_code` 写请求的代码。别名决不能拼成腾讯代码去请求：腾讯的 `usDJIA` 是 Global X 道指 ETF，`usINDU` 是 Concrete Pumping 个股，`usCOMP` 是 Compass 个股，`usGSPC` 无数据。
- 腾讯取不到、没有进名单的（2026-12-09 核对 `us{代码}`、`us.{代码}` 和腾讯搜索）：`RUT`（罗素 2000）、`SOX`（费城半导体）、`NYA`（纽交所综合）、`OEX`（标普 100）都没有数据；`MID`（标普 400 中盘）在腾讯是一只同名 ETF，不是指数；`VIX` 有指数条目 `.VIX`，但停在 2026-11-30 09:30，开盘、最高、最低都是 0，不是实时，也不加。请求这些代码会出现在 `missing_codes` 里。
- `rt_us_k`：代码同 `us_daily`（`AAPL`、`BRK.B`），腾讯 `us{代码}`。不轮询、不落库，没有表：公开 API 收到请求时直连腾讯，每个代码缓存 30 秒（`US_CACHE_SECONDS`，最多 4096 个代码，腾讯不认识的代码也缓存成空），同时最多 4 个上游请求。列 `close`、`pre_close`、`open`、`high`、`low`、`vol`（股）、`amount`（美元）、`source_time`、`collected_at`（字段表在 `DIRECT_RESTRICTED_FIELDS`）。美股休市时照样返回上一交易日最后一笔，`stale=true`；没有平台快照兜底，开关没开或腾讯不通时返回 503 `realtime_unavailable`。
- 时间和时区（2026-12-09 对线上核对）：腾讯第 30 位是行情所在市场的本地时间。港股是 `2026/12/09 13:50:58` 这样的香港时间，美股是 `2026-12-08 16:00:01` 这样的纽约时间（随夏令时变，`America/New_York`）。fin-data 一律当北京时间，美股会早 12 或 13 小时，不要照抄。入库的 `source_time` 都是 UTC。腾讯的港股指数比实际行情晚约 15 分钟，用户 2026-12-09 定为仍算有效行情。
- `stale` 规则（`realtime_query`）：`rt_global_idx` 的 `HSI`、`HSTECH`、`HSCEI`（`DELAYED_INDEXES`）按 `source_time` 超过 20 分钟（`DELAYED_INDEX_STALE_SECONDS`）才算 stale，所以港股交易时段的正常延迟不会被标 stale。美股指数和它们的别名，以及其他实时表，仍按 240 秒规则。`age_seconds` 照实写，港股指数盘中一般在 900 秒左右。`source_time` 只说明行情是几点的；平台是否还在刷新，看 `collected_at`（每轮约 120 秒更新一次）。美股指数收盘后到美东 17:15 左右还会更新一次。
- 校验：腾讯回显的代码（`AAPL.OQ`、`BRK.B.N`、`.NDX`）要和请求的对得上，现价必须为正，行情时间晚于采集时间 30 秒以上的整行丢弃。
- 本地验证：`.venv/bin/python -m unittest tests.test_realtime_tencent`，全用夹具和临时 SQLite。
- 授权：部署后由开放站点管理员在 `/admin/users` 给 `lingwu` 勾选「实时行情（按用户授权）」下的 `rt_global_idx`、`rt_us_k`，保留已勾的表。`public-grant --all-datasets` 同样不含这两张。
- 生产启用：两个进程的环境变量加 `FINANCEDB_TENCENT_REALTIME=1` 后重启。`rt_global_idx` 表由运营站实时循环自己建（`initialize_realtime`），不用跑 `init`。

## 原油、比特币实时（新浪）

行情看板阶段 C（用户 2026-12-12 定「免费源优先」，受限实时表可在看板公开展示）加的受限实时表 `rt_global_quote`，代码在 `financedb/realtime_sina.py`，登记在 `RESTRICTED_REALTIME`，条件同 `rt_precious`：不进说明书，只按用户授权。开关 `FINANCEDB_GLOBAL_QUOTE_REALTIME=1`，只有运营站进程要设，默认不请求新浪。

- 代码 `OIL`（ICE 布伦特，美元/桶）、`BTCUSD`（新浪比特币美元指数，美元）。一轮一个请求 `hq.sinajs.cn/list=hf_OIL,btc_btcbtcusd`，要带 `Referer: https://finance.sina.com.cn/`，否则 403。新浪取不到布伦特时读 `jin.js` 的 `hf_OIL`（`source` 写「黄金价格网 jin.js（新浪回退）」），比特币没有回退。
- 列同 `rt_precious`：`current_price`、`last_close`、`change`、`change_percent`、`open`、`high`、`low`、`date`、`update_time`、`source`。`hf_OIL` 和 `jin.js` 的 `hf_` 布局相同；`btc_` 是 0 时间，3 昨收，5 开盘，6 最高，7 最低，8 现价，9 名称，11 日期（2026-12-12 对线上核对），时间都是北京时间。`hf_OIL` 的昨收是上一交易日结算价，可能和新浪日线的收盘差几毛。
- 比特币全天交易，所以开关打开后实时循环每 120 秒都会跑这一张，周末工作台的实时状态不会显示「休市」。布伦特周末停在周六早上最后一笔，`stale=true`。
- 本地验证：`.venv/bin/python -m unittest tests.test_realtime_sina`，全用夹具和临时 SQLite。
- 授权：在 `/admin/users` 给行情看板专用账号勾选「实时行情（按用户授权）」下的 `rt_global_quote`。表由运营站实时循环自己建，不用跑 `init`。

## 盘中板块资金流（东财）

大盘与行业分开采集，沿用运营站 `FINANCEDB_SECTOR_FLOW_REALTIME=1`。受限实时表 `rt_market_flow` 只存 `SHSZ`，东财两市分时请求必须同时传 `secid=1.000001` 和 `secid2=0.399001`，取最后一分钟累计值，单位元。主力净额等于大单加超大单，不能逐分钟相加，也不能从行业榜推算。独立检查 `/api/flow?part=market` 与 `/api/flow?part=live`，不同源时间分别标示。看板不会用旧日盘后数据核对新日盘中数据。

- 看板账号追加 `rt_market_flow` 与 `moneyflow_mkt_dc`。仅用有效的当天 15:00 分时快照核对同日盘后主力净额。日表 `moneyflow_ind_dc` 和 `moneyflow_mkt_dc` 在北京时间 21:30 起的增量范围包含当天，晚发时保留重试资格。工作台「实时数据同步」和「数据表定时增量」分别核验。
- 采集失败保留上次有效快照。工作台记录每表最近一次尝试的脱敏状态，受限 API 仅返回失败类别对应的固定文案及时间。看板只传失败时间。管理员在运行日志选「行情看板」（`kind=dashboard`），按表查看 `realtime.flow_attempt` 和 `realtime.flow_deferred`，核对 HTTP 状态、下一次允许采集的时间和实际源时间。502 本身无法证明限流。缺失名单按盘后行业有效代码和本轮有效代码作差。采集完整但名称、代码或有效行不一致时，先核对两批名单和采集时间。

行情看板阶段 C 加的受限实时表 `rt_sector_flow`，代码在 `financedb/realtime_sector_flow.py`，条件同 `rt_precious`：不进说明书，只按用户授权。默认不请求。

- 来源：东方财富 push2 `clist`（`fs=m:90+t:2` 行业板块，`fid=f12` 请求按板块代码排序，每页 100 条翻页到 `total`，带 `data.eastmoney.com` 的 Referer，`ut` 同 `rt_precious` 可用 `FINANCEDB_EASTMONEY_UT` 覆盖）。和盘后的 `moneyflow_ind_dc`（`content_type=行业`）是同一套板块，代码按 Tushare 写成 `BK1032.DC`。
- 列：`name`、`net_amount`（主力净流入，元，`f62`）、`net_amount_rate`（净占比 %，`f184`）、`pct_change`（`f3`）、`close`（板块指数，`f2`）、`flow_rank`（本轮按净流入从大到小的名次）、`source`、`source_time`（`f124`）、`collected_at`。
- 运营站在工作日北京时间 09:25–11:35、13:00–15:05 自动采集，已确认休市日跳过。两张资金流表独立计时，正常间隔 180 秒，翻页间隔 0.4 秒。网络或 HTTP 错误连续发生时等 5、10、20、30 分钟再试。429 会让两表一起等待，遵守更长的 Retry-After。未限流且没有指定等待时间时可提前核对午休和收盘，仍至少间隔 180 秒。手动刷新沿用计时，进程重启清零。只要有一页失败或总数对不上，这一轮整张不写，保留上一轮，避免名次按残缺名单排。
- 2026-12-14 本地合成 415 个板块复现：按 `f62` 排序翻页时，第二页有一个板块跳到第一页，重复一个、漏一个，只取到 414/415，整轮不写。改为按代码请求，收齐后仍按 `f62` 排名。`total` 缺失、非正、超过 1000、翻页间变化、板块重复或有效数量不符均失败，不以涨跌幅、成交额补缺，不覆盖上次快照。开发机 2026-12-12 访问 push2 曾返回 502；本次只用夹具验证，不能据此断定生产的上游可用性或缺数原因。
- 验收：工作台「实时数据同步」看开关和本次连接的上次完整更新时间。未开启时在运营站部署配置启用并重启；开关开启仍要连接目标库、配置 Tushare Token，才能启动实时循环。点「刷新数据」，核对 `rt_sector_flow` 状态「已更新」（complete）及快照数。失败看「运行日志」的 `realtime.dataset_failed`、`realtime.source_failed`（页码、已收数量、已知总数、HTTP 状态）。若采集已完成，看板仍无数据，核对公开 API 实时读库 `FINANCEDB_REALTIME_DATABASE_URL`（未设走业务库）与目标库一致、盘后行业名单代码与快照一致。未授权是独立的 403 提示。
- 看板第四页「资金与行业轮动」只读同一批东财行业快照，上游失败保留最近有效批次。缺源时间、跨日、过期的快照只能作历史参考。午休按 11:30 核对，收盘快照须到 15:00。盘中每分钟轮询，离开页面暂停。中央展示净流入板块个数占比。东财分层可能重叠，流入、流出各前 100 名的合计仅作样本统计，禁止写成去重的全市场金额。
- `rt_sw_participation` 是独立受限表。运营站与看板可选开关 `FINANCEDB_SW_PARTICIPATION_REALTIME=1`，需通过开放站点单独授权。复用本轮完整 `rt_k` 和当日有效的 `index_member_all`，不另采个股。申万一级行业数须为 31，样本比例门槛 90%，行情时间跨度不超过 120 秒。成交占比和上涨家数不作资金净流入。
- 日线轮动、拥挤度和 ETF 申赎从 `dashboard_flow.FLOW_SPECS` 读取，授权与部署步骤见 README「资金与行业轮动」。确认 `/api/status` 的 `flowDatasets`、`series` 和实际页面。新来源或权限缺失时旧榜仍要可用。覆盖跨日旧值、历史回补、同日分批、撤权和东财采集失败。
- 本地验证：`.venv/bin/python -m unittest tests.test_realtime_market_flow tests.test_flow_incremental tests.test_realtime_sector_flow tests.test_realtime_participation tests.test_dashboard_flow tests.test_dashboard_flow_ui tests.test_dashboard_etf tests.test_realtime_schedule tests.test_dashboard`。
- 授权：在 `/admin/users` 给行情看板专用账号勾选「实时行情（按用户授权）」下的 `rt_sector_flow` 和 `rt_market_flow`。

`rt_k`、`rt_etf_k`、`rt_hk_k` 仍留在 `FINANCEDB_REALTIME_PUBLISHED_DATASETS`，不走按用户授权。

## Tushare 实时快照的超时和重试

起因是 2026-12-10 交易时段 `rt_k`、`rt_hk_k`、`rt_etf_k`、`rt_idx_k` 持续 ReadTimeout（Project 存储 `internal/ops-log-20261210-triage.md` C 节）：运营站实时循环的客户端原来超时 5 秒、只试一次，而且一个前缀超时会让整张表这一轮剩下的前缀都不请求（例如 `6*.SH` 超时，深市、北交所也跟着不刷新）。下面这些都能用环境变量覆盖，写在部署配置里，改完重启 `serve`；取值超出范围时 `serve` 启动就报错。

| 环境变量 | 默认 | 范围 | 管什么 |
| --- | --- | --- | --- |
| `FINANCEDB_REALTIME_TIMEOUT_SECONDS` | 15 | 1–60 | 单次实时请求的超时（原来是 5） |
| `FINANCEDB_REALTIME_ATTEMPTS` | 3 | 1–5 | 每个请求最多尝试的次数，含第一次（原来是 1） |
| `FINANCEDB_REALTIME_RETRY_BACKOFF_SECONDS` | 1 | 0–10 | 退避基数，第 n 次重试前等「基数 ×（2^(n−1) + 0–0.5 随机）」秒，默认约 1、2 秒 |
| `FINANCEDB_REALTIME_CYCLE_BUDGET_SECONDS` | 90 | 10–100 | 一轮里所有 Tushare 实时请求和重试的总时间上限，从本轮开始算 |

- 时间预算（`TushareClient(deadline=…)`，`JobManager` 每轮按「本轮开始 + 预算」建客户端）：离截止不到 2 秒（`DEADLINE_MIN_ATTEMPT_SECONDS`）不再发请求；每次请求的超时裁到剩余时间；退避后赶不上截止就不重试；限速器要等到截止之后才放行时直接报 `DeadlineExceeded`，不占名额。剩下的前缀记进本表的 message（「本轮时间已用完，剩余请求顺延到下一轮」），状态是 partial 或 failed，下一轮照常从头请求。预算上限 100 秒，给贵金属（3 个来源各 5 秒）、腾讯指数（5 秒）和写库留出 `REALTIME_INTERVAL`（120 秒）的余量，所以一轮不会超过刷新周期。交易日历补同步（`realtime_schedule` 缺日历时）用的是同一个客户端，也受这个预算管。
- 限速：每次重试都重新经过 `ingest.RateLimiter`，实时表的上限照常按 90% 放行（`rt_k`、`rt_hk_k` 等 50 次/分钟的接口每分钟最多 45 次，`rt_min`、`rt_fut_min` 500→450）。重试只会让一轮更快用完名额，不会多发。
- 失败的分段写明是哪一段（`realtime._segment`）：通配段写前缀（`3*.HK · Tushare 业务状态 50101，…`），逗号分隔的代码批写「N 个代码 首代码…末代码」。表的报告多带 `failed_segments`（最多 20 段，每段有 `segment`、`error`，代码批另有 `count`、`first`、`last` 和前 20 个代码 `codes`），工作台把它写进 `realtime.dataset_partial`／`failed` 事件的 `detail`，在「运行日志」里看事件详情就知道是哪一段被拒。message 截到 360 字，段名在最前面。
- `rt_hk_k` 的 50101「参数不正确，无法拼凑出合格的查询条件」（2026-12-10 起交易时段几乎每轮一次，状态 partial，Project 存储 `docs/ops-log-triage-20261213.md` 第 8 条）：推测是某个一位或两位通配前缀下没有任何代码，上游拼不出查询条件。只有同时满足三条才按空段处理（不算 partial，表的 message 写「5*.HK 上游和 hk_basic 都没有代码，按空段处理」）：段是 `[0-9]{1,2}*.HK` 通配段；当前 `rt_hk_k` 快照里没有这个前缀的代码；`hk_basic` 已同步且没有这个前缀的代码。快照里有过这个前缀的行、`hk_basic` 为空或读不到、或者是 50101 的其他写法，一律照常记 partial 并带段名。被丢的前缀一旦有了代码（快照或 `hk_basic`），下一次被拒就会重新报出来。测试见 `tests/test_realtime_hk.py`。
- 只有 ReadTimeout（`RequestError.timed_out`）不再中断同表其余前缀；连不上（`network_unavailable`）、`blocked`、Token 无效、截止和其他 `stop_dataset` 错误仍然停在这张表。
- 旧数据：失败或没请求到的代码保留上一轮的快照，不清空。公开 API `/v1/realtime` 按 `source_time`（没有就用 `collected_at`）超过 240 秒标 `stale=true`，所以超时期间返回的是带 stale 的旧值，不会当成新值。工作台实时面板每张表多一列「上次完整更新」（`/ops/state` 的 `realtime.datasets[].last_complete_at`，只存在内存里，重启或切库后为空），部分完成或失败、且上次完整更新超过 240 秒或从没完整更新过时显示「快照可能已过期」。
- 公开 API 进程自己的直连 Tushare 客户端（`public_api`，超时 2 秒、只试一次，逐请求 3 秒截止）不受这几个变量影响。默认公开读取不走这个客户端；只有开放站点为该用户打开「Tushare 实时穿透」后，才对支持穿透且平台快照缺失或已过期的代码请求 Tushare。可转债 `rt_cb_k` 不穿透。未取得新值时保留平台旧快照，调用方须检查 `stale`。
- 测试见 `tests/test_realtime_retry.py`，用假时钟和 MockTransport，不请求真实上游。

## 陆续披露表的覆盖

`fund_nav` 的 `max_date` 只说明至少一只基金到了该净值日。核对代码时取当期及此前 15 天出现过的基金。财务四表和 `fund_portfolio` 向前看 120 天。分批披露的表按实际数量判断是否全部覆盖，差异列入「待核实」，不参与自动修复。`daily`、`daily_basic`、`adj_factor` 核对当日在市 A 股并排除已知全天停牌的股票，`fund_daily` 核对当日在市的场内基金。名录或交易日依据不足时只提示缺码。

公开目录的 `updated` 只表示最新一期覆盖达标，日线阈值为 98%，分批披露表须全部覆盖。`complete_date` 是最近一次达标日期，`coverage_ratio` 是最新一期的覆盖比例。日线即使达标，检测仍会列出缺失代码。覆盖核对按窗口读库，整个目录最多等待覆盖计算 250 毫秒。超时返回 `coverage_pending`，失败返回 `coverage_unavailable`，下次查询再取结果。实现见 `financedb/coverage.py` 和 `financedb/public_query.py`。

公开目录标注 `point_in_time`。带公告日的表可用只读参数 `as_of` 过滤。默认仍是最新入库值。`as_of` 不返回公告日为空的行。业务表只留最新修订时，若当前行公告日晚于 `as_of`，从 `dataset_revisions` 取当时可见版本；取不到就不返回更新后的行。JSON 和 CSV 按筛选、还原后的可见记录分页。翻页时保持相同的 `as_of`。核对修订需要公告日字段和完整业务键的读取权限。

看板对陆续披露表只用 `complete_date` 推进刷新。没有覆盖完整日期时，不用表级 `max_date`。

`index_member_all`、`us_basic`、`report_rc` 仍无业务键：已入库 Tushare 表不改业务键；`report_rc` 触顶核验按整行重现；`us_basic` 要保留代码复用。公开读取返回全部并存行，不按代码收成一行。不加生产 UNIQUE。

工作台「重核这些日期」（`POST /ops/date-rechecks`）重置所选范围内各状态的分片记录并保留业务行。确认后按同一范围启动单表回刷。`etf_tracker_curve` 仅在显式重核后重新请求已完整的多日曲线。输入表重核或清除日期时，受影响的派生分片也会重置。原表补齐后，需在工作台另行回刷派生表，覆盖受影响的后续滚动窗口。不要在生产终端做这些操作。

## 运营工作台的数据完整性检测

2026-12-15 起，原「新鲜度检测」位置改为「数据完整性检测」。保留按表刷新、名录和名单同步，以及定时检查和告警。表级最新日期与日内字段、历史漏日分开显示。详细口径见 README 的「数据完整性检测」段落。

- 日常检测由管理员手动触发 `POST /ops/jobs/dashboard-check`，无需 Token，只读业务数据，按北京时间昨天往前共 30 个自然日检查。宏观月表检查最近 6 个已结束月份。看板关键序列在 `dashboard_recent.py`，其他已初始化日频表的整日缺口在 `dashboard_check.py`。新增判定规则要说明日历和实际数据期。无法确认的只提示。
- 管理员点击修复才发 `POST /ops/jobs/dashboard-fix`，只接受当前目标库最新的 `check_id`。服务器重新核验，按上次确认范围和当前缺口的交集取数，再计算受影响的派生表，完成后自动复检。停止后重新检测。两类结果在 `/ops/state.dashboard_check`。旧 `/ops/freshness` 仍用于刷新单表后的最新日期与名录状态。
- `POST /ops/jobs/dashboard-repair` 是独立的一次性历史任务。首次点击固定范围，先同步输入，后重算指数等权 PE、申万行业估值等，再核对。工作台按目标库保存 `dashboard_repair_v1`，完成后锁定。中断可续跑，校验不通过的输入及依赖重试时换分片版本。股票估值不把亏损股记为缺数。组合缺一整项时暂停展示，不能重新分配权重。
- 这三种任务共用 JobManager 的名额、停止和日志，互斥运行。修复沿用原采集器、同表互斥和业务键。旧历史分片不能阻挡修复，也不删同表其他代码。写入 `dashboard_repair_notice` 后，公开 API 只向有相应授权的账号返回数据集版本与日期范围。看板连续收到版本时读本次区间，错过版本时读累计区间。刷新失败保留原缓存，查看 `/api/status` 的 `repair_error`。不要清空缓存。

## 行情看板

专题入口、数据表及验收见 README「行情看板专题」。美联储观察台、央行黄金储备和 A 股拥挤度分开显示带日期的附件快照和公开 API 读数。红利榜与会议概率默认显示参考快照。若已获授权，可用 `FINANCEDB_DASHBOARD_STUDY_DIR` 提供只读文件（见 `docs/dashboard-study-updates.md`）。核验整榜同日与单次会议的目标区间分布，更新失败时保留可用批次与真实日期。不能把不同会议的利率概率连成同一序列、拿最新中国储备改写历史全球榜，也不能把沪深北全 A 和附件剔除后的成交集中度拼接。若专题缺授权或同步迟到，旧板块仍须可用。FRED 同表不同序列分批修订，按日期和序列号更新，空响应不能抹掉旧观测。

黄金实物量统一按吨展示，来源换算只做一次。分清各主体最新报告月和可比净变动月，缺报不能填零。经济发布日程的最远日期不代表同步时间。改期、同日补发、后补历史和撤权要分别测试。间隔调度按北京时间精确到分钟，日常任务仍以日期去重。官方日程、第三方公布值和参考快照各自注明日期。来源无法确认时不推断实际公布、市场共识或官员立场。

第六页「汪汪队跟踪器」的口径和验收见 README 同名小节。固定 20 只重点、4 只扩展，汇金数据仅为参考页标注的 2025 年报历史值。内外盘、成交放量、份额变化都无法确认交易人。独立核对报价时间、份额日期、成交额小图截止日。参考快照是 2026-12-16，份额图只到 12 月 15 日，小图只到 11 月 6 日。禁止把快照当实时行情或把缺份额当赎回。加仓指数对照图用双轴：左轴加仓指数、右轴沪深300，两条线仍按区间首个份额完整日各自归一到 100，不改算法、不补缺失日。每日份额变化柱图仍用单轴。

浏览器盘中每 20 秒读一次腾讯固定名单，按完整重点批次更新。看板 `/api/tracker` 只返回参考数据和公开 API 的本地缓存。上线核对 `trackerDatasets`、`trackerIntraday` 和各代码最新日期。日内采样 `FINANCEDB_TRACKER_INTRADAY=1` 默认关闭，开启前核对 `rt_etf_k` 发布状态与额度。基准缺少 20 个有效交易日时不推断放量，缺内外盘时不判断方向。

`etf_tracker_curve` 复用工作台「实时数据同步」。工作台进程设置 `FINANCEDB_TRACKER_INTRADAY=1` 后，盘中每 5 分钟一个时点，从腾讯分时重读当日开盘以来的累计成交额。看板进程的同名开关只控制本地实采。排查时先分清两个进程，再看工作台同步结果和 `trackerDatasets.etf_tracker_curve.intraday`。北京时间 15:05 起核对 48 点，分母固定取 15:00，盘后成交不计入。盘中记录不能参加历史比较。仍有缺口按 README「漏采当天的处理」单表回刷。区间回刷使用工作台 Token 的 ETF 历史分钟权限，单日先查腾讯，日期未覆盖时再用 Tushare。`etf_mins` 每只按最长 31 个自然日取数，按分钟累加成交额并取 48 个时点，09:30 单列计入第一点。以代码和交易日续跑，跳过已收齐的整日曲线，缺分钟不插值。完整本地实采优先，按整日选来源。名单变更须同步核对 `fixed_codes`，不开启全市场分钟线。

更换主指标、排名依据或历史分位算法时，先读下文「主指标切换与历史回刷」。把代码部署和用户看到新口径的时间分开安排。

用户 2026-12-11 定的第一阶段：照 hangqing.r9aihub.com 的版式做一个公开行情看板，不用 R9 品牌、不做名人观点；只用本库已有数据，缺数据的模块显示占位；受限实时表可以公开展示；部署成金融数据库体系下单独的子站点。评估报告在 Project 存储 `docs/hangqing-dashboard-assessment.md`。阶段 C（用户 2026-12-12 定）按类分 PR 补派生表和新采集，派生计算和采集都做成工作台任务；已接入的是等权 PE（`index_ew_pe`）、成交额集中度（`a_turnover_concentration`）、AAA 中票曲线（`cn_credit_curve` 的 `mtn_aaa`）、回购定盘利率（`cn_repo_fixing`，看板用 FDR007 代替 DR007，原因见 [datasets.md](datasets.md)「行情看板加的官方表」）、原油和比特币（日线 `global_asset_daily`，实时 `rt_global_quote`）、盘中板块资金流（`rt_sector_flow`）、资讯（`sina_flash_news`），阶段 C 已全部接入。

- 进程：`.venv/bin/python -m financedb serve-public dashboard`，监听 `127.0.0.1:8773`，由同机 Nginx 以独立子域名对外。代码在 `financedb/dashboard.py`（FastAPI 应用、汇总各标签页）、`financedb/dashboard_data.py`（公开 API 客户端、SQLite 缓存、指标算法）、`financedb/dashboard_static/`（原生 JS 和手写 SVG，无构建步骤）。部署示例在 `deploy/dashboard/`：`nginx.conf.example`、`financedb-dashboard.service.example`、`dashboard.env.example`。
- 数据边界（2026-12-14）：全球市场页的实时报价由浏览器直连公开行情源，不请求 `/api/live` 或 OpenAPI，也不走服务端代理。看板服务只用公开 API 读取历史与指标、资讯、板块资金流以及兼容端点的数据，`X-API-Key` 仅在服务端，不连业务库，不读公开账号库。离线序列缓存在本地 SQLite（`FINANCEDB_DASHBOARD_CACHE_PATH`，默认 `data/dashboard-cache.sqlite3`），只存从 API 读到的行，删掉会从 API 重新拉。
- 浏览器报价（`dashboard_static/quotes.js`）：腾讯 `https://qt.gtimg.cn/q=` 一次读 `sh000001`、`sh000300`、`sz399006`、`usIXIC`、`usINX`（上证、沪深300、创业板指、纳斯达克综合、标普500；不是纳指100或 `usSPX`）。允许跨域 GET；不带凭据、不执行响应，按 GB18030 解码后校验回显代码，取 3 现价、4 昨收、30 行情时间。美股按纽约时区含夏令时，A 股按北京时间。现有资产列表没有个股。
- `https://res.huangjinjiage.com.cn/jin.js` 没有 `Access-Control-Allow-Origin`，不能用 `fetch` 读正文。仅在一次性的 `jin-frame.html` 沙箱里加载经典脚本（`allow-scripts`，不加 `allow-same-origin`；独立 CSP，仅子页放行该脚本；无 Referer）。父页校验消息来自本轮沙箱和不透明源，只认 `hf_XAU`（伦敦现货金，美元/盎司）、`hf_OIL`（ICE 布伦特，美元/桶，原新浪回退源），取 0 现价、7 昨收或昨结算、6 时间和 12 日期（北京时间）。不用期金或 WTI 替代。2026-12-14 在本地隔离 Chrome 验证两源均可跨域读取，源缓存和实际更新频率不保证每秒一笔。
- 全球市场页可见时即刻读，此后每秒尝试一次，手动刷新复用未完成请求。各源独立、同源不重叠，5 秒超时，切页或隐藏时停止并取消在途请求。未来超 30 秒、倒序、非正价格和缺行都不替换有效报价。倒序的回包只忽略，不撤实时标记：腾讯从多个副本应答，盘中约每 20–50 秒会回一次比上一笔早一跳（约 3 秒）的快照（2026-12-14 实测），以前每次都让「实时」闪退一秒；只有显示中的那笔本身超过 240 秒才撤。同源时间相同、价格不同算新的一笔：jin.js 的时间只到分钟，伦敦金一分钟内会变好几次价（2026-12-14 实测），以前把这种情况当冲突丢弃，黄金每分钟只刷新一次、随后就退成「最近报价」。超过 240 秒的报价不算实时，只要不早于日线就照样显示并标「最近报价」（午休、收盘后打开页面时显示当天最近一笔，不退回上一交易日日线）。读取失败时保留上笔并标「最近报价」，没有任何报价才显示日线，不能把本机轮询时间当成源时间。涨跌幅按行情源昨收或昨结算算；闪底只比同一资产上笔有效价，上红下绿，首笔、平价和重绘不闪。
- 列表、详情、各资产标题和图尾同步。曲线从不可变的日线抽样重新叠加至多一个尾点，同一源交易日替换、更新日期追加、早于最新日线不用；报价时间显示北京时间，曲线日期用源市场日期。历史提示价格不随实时价缩放，历史分位、估值、波动、趋势、领涨、组合仍以日线为准。用户确认比特币只显示新浪 BTC/USD 指数日线并标注「日线」：新浪实时报价要求特定 Referer，`jin.js` 无同口径代码，不能拿单个交易所的现货替换。中证全债与组合也只有日线。
- 刷新：每 `FINANCEDB_DASHBOARD_REFRESH_SECONDS`（默认 600 秒）读一次 `/v1/datasets`，某个数据集的 `max_date` 比缓存新才按代码读新日期（回看 10 天）；通用序列没有更新时只读目录。行业估值另外每 10 分钟核对一次最新交易日的整批一级行业，按行业代码重新拉取首次升级后的历史。最新日已有新指标后，每 6 小时检查一次仍需重算的旧字段，按缺列日期范围补读。缓存长度按卡片需要逐条序列定（`SeriesSpec.keep_months`，2026-12-14 起，替代 #67 的统一 5 年）：收盘价（`index_daily`、`index_global`、`global_asset_daily`、`fx_daily` 的 `XAUUSD.FXCM`）、等权 PE 和整体法 PE（`index_ew_pe`、`index_dailybasic` 的沪深300、创业板指）、成交额集中度、行业 PE 保留表里的全部历史，起点是 `/v1/datasets` 的 `min_date`（没有时 1990-01-01）；国债曲线、信用利差 24 个月；FDR007 3 个月；美元指数、离岸人民币、CPI、PPI、PMI、M2 60 个月。月数从这条序列自己的最新数据日往前数（缓存里还没有行时用 `max_date`；`DashboardService._floor`），早于起点的缓存行每轮删掉。资讯（约 1 周）、资金流（约 55 天）仍是从今天往前的短滚动缓存（`SeriesSpec.years`）。每张卡在全量缓存上自己切窗口，见下文「口径」。`FINANCEDB_DASHBOARD_HISTORY_START` 只是可选的应急开关：设了就用这个固定起点做所有非滚动序列的缓存起点，各卡窗口照常计算，数据不够时写实际起始年；默认不设。`SeriesSpec.version` 加 1 时，旧缓存里这条序列在下一轮整条删掉重读（状态在 `series_state.version`，旧缓存为空按 1），给 `fields` 加列时用（资金流加 `pct_change`、`close` 时是 2）。工作台回刷补进起点之后的历史时不用删缓存：某条序列缓存的第一天比起点晚一个月以上时，`/v1/datasets` 的 `min_date` 一变、起点一改（滚动起点每天都会变），或者每 24 小时一次，就读「起点 ～ 缓存第一天前一天」那段补进来（`DashboardService._fill_head`，状态在缓存 `series_state` 的 `head_*` 列，旧缓存文件启动时自动加列）。表的 `min_date` 不晚于缓存第一天时（例如上游本来就从更晚开始）不探测。缓存中间的空洞（相邻两天相隔超过 31 天，`DashboardService.gaps`）由 `_fill_gaps` 补：缓存是在回刷进行到一半时拉的，回刷补进中间一段后 `max_date`、`min_date` 都不变，头尾同步都读不到它（2026-12-12 生产黄金缓存缺 2021-01-13 至 2025-11-30 就是这样）。有空洞的序列每 24 小时最多探测一次，`/v1/datasets` 的 `row_count` 变了且距上次探测满 1 小时也会探测；每次最多读最长的 5 个空洞，失败也记时间，不会每轮重试。状态在 `series_state` 的 `gap_checked_at`、`gap_row_count` 列；资讯、资金流这类滚动窗口序列不探测。上游本来就缺的区间每天多 1 次请求。首次拉取、向前补齐和补空洞都先按整段读一次；公开 API 回 503（`query_timeout`、`query_busy`：每一页都要把整段日期排完序才返回，`yc_cb` 每天几百个期限）时，改按 366 天一窗、从新到旧逐窗读，某一窗仍 503 就对半切，最短 7 天（`MIN_FETCH_WINDOW_DAYS`），每窗读完就写进缓存（`DashboardService._fetch_range`、`_fetch_windows`），所以中途失败也保住已读的部分，下次从新的第一天接着读。`yc_cb`（`yield:cn`）不先试整段，直接按 31 天一窗读（`SeriesSpec.window_days`、`dashboard_data.CURVE_WINDOW_DAYS`）：2026-12-14 生产只读探测（Project 存储 `internal/prod-dashboard-start-dates.md`）显示 `yield:cn` 仍停在 2025-11-27，`head_error` 是「数据库查询超时」，连 366 天一窗都超时。公开 API 只能按 `ts_code` 过滤，没有期限参数，所以只能缩短日期范围；国债组只要近 2 年，缓存也只留 24 个月。向前补齐失败同样记 `head_checked_at`，24 小时后再试，原因留在 `head_error`（补空洞的在 `gap_error`）；以前失败时不记时间，`head_floor` 一直为空，每轮刷新（10 分钟）都重发一次整段查询，`error` 又被随后的增量同步清掉，`/api/status` 看不出来（2026-12-12 生产 `yield:cn` 停在 2025-11-27 就是这样）。请求之间至少隔 `FINANCEDB_DASHBOARD_REQUEST_INTERVAL`（默认 1 秒），429 按 `Retry-After` 等待。
- 旧 `/api/live` 全站共用一份，55 秒内不重复请求 API；新页面只每 10 分钟重读一次 `/api/assets`，「资金与行业轮动」标签可见时每 60 秒重读 `/api/flow?part=live`。
- 环境变量：`FINANCEDB_DASHBOARD_API_KEY`（必填）、`FINANCEDB_PUBLIC_DASHBOARD_URL`、`FINANCEDB_PUBLIC_API_URL`（都是 HTTPS 源地址，和 Nginx 的域名一致；本地 `--preview` 可省略），可选 `FINANCEDB_DASHBOARD_CACHE_PATH`、`FINANCEDB_DASHBOARD_REFRESH_SECONDS`（60–86400）、`FINANCEDB_DASHBOARD_REQUEST_INTERVAL`（0.1–60）、`FINANCEDB_DASHBOARD_HISTORY_START`（YYYY-MM-DD，1990-01-01 到今天；默认不设，各序列按自己的缓存长度，设了才用固定起点）。
- 专用账号：在开放站点注册一个看板专用账号（建议用户名 `hangqing`），在「我的账户」生成 API Key 写进看板的环境文件。授权和每日额度都由开放站点管理员在 `https://open-api.invstbot.com/admin/users` 里改，不在生产终端跑 `public-grant`。
- 原有页面的基础表（`dashboard_data.OFFLINE_DATASETS` 加一张受限实时表）：`index_daily`、`index_global`、`global_asset_daily`、`fx_daily`、`usd_index_daily`、`yc_cb`、`cn_credit_curve`、`cn_repo_fixing`、`cn_cpi`、`cn_ppi`、`cn_pmi`、`cn_m`、`moneyflow_ind_dc`、`index_ew_pe`、`index_dailybasic`、`a_turnover_concentration`、`industry_peer_valuation`、`sina_flash_news`，以及「实时行情（按用户授权）」下的 `rt_sector_flow` 和 `rt_market_flow`。缺哪张，对应卡片显示占位，不妨碍直连报价。
- 兼容端点 `/api/live`（`dashboard_data.REALTIME_SOURCES`）和 `/api/status` 原有实时表清单保留，不撤原授权。旧调用方仍需 `rt_idx_k`（公开 API 进程的 `FINANCEDB_REALTIME_PUBLISHED_DATASETS`），以及另三张受限表 `rt_global_idx`（运营站和公开 API 进程都要 `FINANCEDB_TENCENT_REALTIME=1`）、`rt_precious`（运营站 `FINANCEDB_PRECIOUS_REALTIME=1`）、`rt_global_quote`（运营站 `FINANCEDB_GLOBAL_QUOTE_REALTIME=1`）。新页面不依赖这些实时表。「资金与行业轮动」标签的盘中部分仍读 `rt_sector_flow`（运营站 `FINANCEDB_SECTOR_FLOW_REALTIME=1`），代码取最近一个盘后交易日 `moneyflow_ind_dc` 的行业板块，按公开 API 每次 20 个的上限分批读（496 个板块需 25 次），全站共用一份：交易时段 55 秒内不重读，其他时间 10 分钟重读一次。
- 额度：浏览器直连报价不消耗公开 API 额度；兼容端点如仍被访问，每轮另有 4 次请求。「资金与行业轮动」主力资金页按每 20 个代码一次计，496 个板块每轮 25 次，申万盘中参与度每轮另需 2 次，备用名单另计；离线检查每天约 150 次，缓存第一天比起点晚一个月以上的序列每天各多 1 次探测（全历史序列的起点是表级 `min_date`，所以历史比整张表短的代码，例如创业板指、布伦特、晚设立的申万一级行业，每天都会多这 1 次）。首次拉历史的请求数主要看 `yc_cb`：公开 API 只能按 `ts_code` 过滤，`1001.CB` 每天所有期限的行都要读下来再挑 2、3、10 年，24 个月按 31 天一窗约 25 个窗口、可能要几百页；收盘价全历史（上证从 1990 年起约 9 页）其次，部署首日留出额度。兼容端点仍有访问或首次拉历史时，默认每日 3000 次可能不够，保留原每日 10000 次和 `FINANCEDB_UNLIMITED_MINUTE_USERS` 设置。
- 口径（2026-12-14 起对齐 hangqing.r9aihub.com，计划在 Project 存储 `plans/dashboard-calibration.plan.md`）：每张卡的窗口从该序列最新数据日往前算，接口的 `window` 写实际窗口（`dashboard_data.window_label`）：数据够长时写「近10年」「近2年」「近3月」（年度窗口放宽 31 天、短于一年的放宽 10 天），不够长或用全部历史时写起始年（「2016年以来」），短于一年的窗口写起始日；各卡另带 `start`（窗口第一天）。`/api/status` 的 `windows` 列出各卡月数（`None` 是全部历史），`series.*.keep` 写每条序列的缓存长度。位置分位是近 10 年收盘价里不高于当前值的比例（`POSITION_MONTHS`），低于 50 时卡片写「比窗口内 (100−分位)% 的交易日都低」；距 52 周高点和持有体验仍按近 1 年；波动率是最近 20 个日收益率（简单收益）的样本标准差 ×√244，所有资产包括比特币都按 √244（参考站同口径），分位取全部历史的滚动 20 日波动；趋势用 365 天和 91 天前的收盘，动量分位是近 12 月涨幅在全部历史滚动 12 月涨幅里的分位；黄金、原油、比特币的估值卡是近 1 年持有体验（任一交易日买入持有至今的盈利概率）；美股估值用价格偏离 3 年均线（732 个观测）代替 PE，偏离度分位用均线预热之后的全部历史；A 股 PE 用 `index_ew_pe` 的 `pe_ttm_ew`（成分股自算的等权，卡片注明不是乐咕原值），某个指数还没有等权行时退回 `index_dailybasic` 的 `pe_ttm`（指数整体法，卡片标题写「整体法市盈率」、底部写来源表），分位用全部历史；上证估值卡显示沪深300那一行（标题带「沪深300代理」，接口 `proxy`），看板不再缓存 `ewpe:sse`、`pe:sse`；沪深 300 第四张卡是成交额集中度：最近一个完整月份月末的 `a_turnover_concentration.top_share`、它在全部完整月份里的分位和均值（最新数据所在的月份算未完结，出现下个月的数据才显示），日频当前值和近 20 日均值放在次要一行（`daily`）；行业页自 2026-12-15 版起按 `industry_peer_valuation` 申万一级 `pe_ttm_aggregate` 的历史分位排序，默认近 10 年，可选近 5 年和全部历史。`pe_median` 与 `pb_aggregate` 各自计算分位。以表级最新交易日为准，缺当日值、窗口内旧数据未重算或不足 244 个有效交易日时不计算对应分位。各卡显示实际起止日期和样本数；10Y 国债、期限利差、信用利差和债券温度（100 − 10 年国债收益率分位）用近 2 年（`BOND_MONTHS`）；资金面 FDR007 用近 3 月（`REPO_MONTHS`）；美元指数、离岸人民币、CPI、PPI、PMI、M2 用近 5 年（`MACRO_MONTHS`）；走势图从近 5 年（`CHART_MONTHS`）取 240 个点，组合也只算这 5 年；组合是中证全债 50% + 其余 6 个资产等权，起点 100。组合日期取成员交易日的并集，不要只保留共同日，也不改成员自己的原始行情日期。某成员在组合的某一日没有行情时，用该成员上一个有行情的交易日价格；当日收益按这个沿用价格计算，休市日该成员收益为 0。成员在样本起点之前没有任何行情时，不编造价格。最新一日若部分市场尚未更新，组合仍可出点，缺行情的成员沿用上一日价格；尚未入库的当日行情不当成已有。
- 缓存里还没有任何行的序列（例如表里还没回刷到的代码）在 `max_date` 不变时每小时最多再问 1 次。
- 信用利差用 `cn_credit_curve` 的 `mtn_aaa` 3 年减国债 3 年；AAA 还没回刷到时退回 `mtn_aaplus`，卡片名写实际用的评级。资金面卡读 `cn_repo_fixing` 的 `FDR007`，显示当天和前值。
- 原油、比特币：日线读 `global_asset_daily` 的 `OIL`、`BTCUSD`（新浪财经，见 [datasets.md](datasets.md)「行情看板加的官方表」）。不用 `fx_daily` 的 FXCM 代码：`fx_obasic` 有 COMMODITY、CRYPTO 两类，但 `UKOIL.FXCM`、`BTCUSD.FXCM` 是否入库、从哪年开始没法不连生产核对；以后要换，先在工作台「已入库」里看这两个代码的起止日期。比特币周末和节假日也有收盘，页面的「日线截至」和领涨标记只按其他资产的最新交易日算。
- 相关资讯：每个资产标题下列近 7 天 `sina_flash_news` 里标题含关键词的最新 3 条（`dashboard_data.NEWS_KEYWORDS`；先去掉 `NEWS_NOISE` 里的「上证报」「黄金周」等再匹配），只显示时间、标题和 https 原文链接，不显示正文。没授权或没数据时那一行写原因。全球和金银页的 `/api/assets/news`、`/api/metals/news` 共用 30 秒新浪焦点缓存和请求锁。可见时轮询，撤权两页同时清除。11:45 的日增量负责归档。区分最新焦点、本栏最新和成功检查时间。改关键词时同步改 `tests/test_dashboard.py` 的资讯断言。
- 检查：`GET /healthz` 只看进程；`GET /api/status` 列出起点、每张表是否已授权和 `min_date`、`max_date`，每条序列缓存的第一天、最后一天、上次向前补齐的时间、向前补齐失败的原因（`head_error`）、上次探测空洞的时间（`gap_checked_at`）和失败原因（`gap_error`）、还剩的空洞（`gaps`，最多 5 段）和最近的错误，部署后先看这个。页面只接受 GET/HEAD，`Host` 必须是配置的源地址。
- 本地预览（只用本地开发库）：先按「公开站点」起 `serve-public api --preview`，在本地账号库注册账号、授权、生成 Key，然后 `FINANCEDB_DASHBOARD_API_KEY=<本地 Key> .venv/bin/python -m financedb serve-public dashboard --preview`，打开 `http://127.0.0.1:8773/`。
- 测试：`.venv/bin/python -m unittest tests.test_dashboard tests.test_dashboard_quotes`。前者用 `tests/dashboard_fixture.py` 往临时 SQLite 写合成行，后者用 Node 测解析和时序、`TestClient` 测 CSP；装有 Python Playwright 和 Google Chrome 时还会在 Chrome 中拦截全部请求，用合成行情测闪色、断流恢复、手动刷新、图尾和悬浮提示。测试不请求外网。

## 已在 main 的官方表

第一批随 PR #1 进入 main，合并提交 `9f533d7`，12 张。第二批随 PR #2 进入 main，合并提交 `06628736`，13 张。第三批 18 张都进公开 API。名称和范围见 [datasets.md](datasets.md)。

`fred_us_macro` 只有五条：`CPIAUCSL`、`CPILFESL`、`A191RL1Q225SBEA`、`A191RO1Q156NBEA`、`WALCL`。不要往这张表加序列。第二批的财政、活动和 ICE 利差在 `fred_us_series`。

`cn_cfets_valuation` 和 `fred_us_series` 里的 ICE BofA 利差已经进公开 API 和在线说明书。描述写来源机构，不写已获单独授权。

## 历史导入

从本机 SQLite 导出一次性灌入，不连接 fin-data 进程，也不写采集检查点。目标表必须是空的。导入后的增量仍从官方源抓。源表、跳过项和命令见 [migration.md](migration.md)。

## fin-data 可以整体下线

用户 2026-12-14 决定：还没迁进本库的部分不再迁移，fin-data 可以整体下线。原先「还不能下线」的 8 个独立上游（华证 ESG、BIS 有效汇率、SIA/WSTS、德国 10 年实际利率、库欣 `RWTC`、问财宏观、OECD CLI、货币网汇率中间价原文），以及题材、情绪、ASPD、策略、快照、简报等留在 fin-data 的部分，都改为不迁。已迁入并在本库采集的表保持原样。

下线动作在 fin-data / ai-agent-platform 侧由人执行。本仓库的 agent 不关生产任务，不连生产库。清单见 [migration.md](migration.md)。

## 采集行为

Tushare 限速在 `ingest.RateLimiter`，按接口（`api_name`）各算一个滚动 60 秒窗口，同一进程里所有任务共用一个（`ops.py` 建一次）。接口上限取 `quota.per_minute`、默认档 500（`FINANCEDB_TUSHARE_ENDPOINT_REQUESTS_PER_MINUTE` 可调）和 40203 报出的上限中最小的，实际放行再留一成余量（`minute_budget`：500→450，200→180，50→45，30→27，10 以下不留）。2026-12-09 之前按 500 卡满，`ccass_hold` 按代码补采时 Tushare 按到达时间算会超，报 40203。40203 的分钟限额错误会让这个接口所有调用者停满 60 秒（`ENDPOINT_QUOTA_COOLDOWN`），重试也排在这之后，日志里写的就是「60.0 秒后第 2 次尝试」；每次重试都重新经过限速器，不会多发请求。`per_day` 不留余量。同一个 Token 如果还有别的进程（例如 fin-data）在调同一个接口，本进程的限速管不到，40203 仍会出现。

`moneyflow_dc`、`ccass_hold`、`report_rc` 的触顶规则写成 `request.cap_preset: "verified_code_split"`，由 `load_profiles()` 按 `financedb/catalog.py` 的 `CAP_PRESETS` 展开成原来的各个字段（`cap_split`、`verify_capped_pagination`、`cap_verify_observed_rows`、`retain_capped_rows` 等），展开后不留 `cap_preset`。预设字段不能再在 profile 里重复写。名录来源 `cap_code_source` 和 `moneyflow_dc` 的 `cap_code_supplement` 仍各自写在 profile 里。改预设会同时改三张表，只改一张就不要用预设。

`moneyflow_dc` 触顶后续页仍用原来的 `offset`/`limit`。未分页响应已经多于 `row_limit`，且带结尾校验的续页只复现这批记录时，整天直接完成，不再按代码拆分。只复现恰好等于上限的样本时，仍不能据此结案，改为按 `stock_basic` 和交易所补充名录逐代码补采。样本里不在这两份名录中的代码（例如 `600849.SH`、`900933.SH`）会一起补采，但不计入必须覆盖。

`ccass_hold` 和 `ccass_hold_detail` 按 `hk_tradecal` 生成日分片（`request.calendar_dataset`，不设 `exchange`），不用上交所 `trade_cal`。港股开市、A 股休市的日子（国庆、五一、春节等长假中港股照常交易的日期，例如 20251002、20251003）照常采。同批采集时先跑 `hk_tradecal`。港股开市但上游当天返回空，记空分区并完成，以后不再重采；这两张表不设 `require_nonempty`。`hk_tradecal` 还没覆盖的日期按开市处理。

`ccass_hold` 触顶后续页同样用原来的 `offset`/`limit`。未分页响应已经多于 `row_limit`，且带结尾校验的续页只复现这批记录时，整天直接完成，不再按代码拆分。只复现恰好等于上限的样本时，仍不能据此结案，改为按 `hk_basic` 逐代码补采。样本里不在港股名录中的代码会一起补采，但不计入必须覆盖。不为此改列、业务键或 `row_limit`。

`ccass_hold` 的名称里 `\'` 一律收成 `'`（`INT'L` 与 `INT\'L`，`00120.HK` COSMOPOL INT'L、`00345.HK` VITASOY INT'L）。同一 `trade_date` 和 `ts_code` 上，持股量、参与者数目、占比和其他列都相同、只有 `name` 不同时（用户 2026-12-09 定：大小写、空白、全半角，或者改名），合并成一行（`ingest._merge_name_variants`）。名称先做 NFKC 并把连续空白收成一个空格，再取字符顺序较小的那个（大写排在小写前），和行的先后无关，所以触顶样本和按代码补采的子分片取到同一个名称。每次合并记一条 INFO `data.name_merged`（`kind=data`，不影响连续失败告警），信息和 `detail` 里有表名、业务键（`key`）、代码、日期、合并的列（`field`）、两个原始名称（`names`）和保留的名称（`kept`），在工作台「运行日志」里查。

哪些列按名称处理写在 profile 顶层 `merge_name_variants`（2026-12-13 起，不再在代码里认表名）：`ccass_hold` 是 `["name"]`，`ccass_hold_detail` 是 `["name", "col_participant_name"]`。这些列先做 `\'` → `'` 还原；同一业务键两行除这些列外完全相同时合并，每个不同的列各记一条 `data.name_merged`，两列都不同就记两条。别的表没有这个字段，行为不变；新表要开先问用户。只有合并时才改写名称，没有冲突的行原样入库。持股量、参与者数目或占比任何一个不同的，见下一段，该代码当天的几行都不入库。例外：触顶样本里只出现了其中一种写法，而它不是字符顺序较小的那个时，子分片的名称和样本对不上，那一天记为 partial，需要人工看。

2026-12-09 上线 #36 后，20260807 的冲突是 `00511.HK`，只差 `name`，按上面的规则合并。

`ccass_hold` 同一 `trade_date`、`ts_code` 上数量列不同（2026-12-12 起，profile 顶层 `drop_conflicting_keys: true`）：该代码当天的几行都不入库，同日其余代码照常入库，分片记 complete（或 empty）。原因是 Tushare 文档（`doc_id=295`，页面已「文档不存在」，按 Web Archive 2022-06-26 和 2026-04-21 的存档）的输出只有 `trade_date`、`ts_code`、`name`、`shareholding`、`hold_nums`、`hold_ratio` 六列：这是逐只证券的汇总，`hold_nums` 是参与者个数，没有参与者列，也不输出 `hk_code`，所以同一天同一代码本来只该有一行，也没有任何列能把两行区分开，补业务键无从补起。两行数量不同说明上游把两只证券放到了同一个 `ts_code` 下，我们分不出哪一行才是这个代码，留哪一行都是猜，所以两行都不留。已知的日期：`ETF67.HK`（不在 `hk_basic`）20260507、20260508、20260511 至 20260515 这 7 天是两只证券（安碩恆生科技约 15 亿股，工銀南方中國约 790–810 万股）；`300302.SZ` 20260630 四列都不同（2026-12-10 分诊确认）。以前这 8 天整片失败，当天 5000 多个代码一行也没进库。

- 记录：每组冲突记一条 WARN `data.key_conflict_dropped`（`kind=data`，不进连续失败告警），信息里有业务键的值和不同的列名，`detail.rows` 带两行原始值（名称、持股量、参与者数、占比），在工作台「运行日志」里按事件名查，用来认出上游混进来的是哪只证券。分片检查点的 `message` 只写「已丢弃业务键冲突的记录（trade_date=…, ts_code=…；不同字段：…）」，不写列值。触顶后续页核验通过的日子检查点 `message` 必须保持「分页完整性已核验」（`_completed_partition` 靠它认完成），这时冲突只在运行日志和本次任务的 message 里。
- 触顶时：样本里只出现其中一行、另一行在上限之后的，按代码补采的子分片看到两行后同样丢掉，样本里那一行不再算作必须重现的记录（`expected_keys`、`expected_rows` 去掉冲突键），这一天不会因此 partial。同一组冲突在样本和子分片各看到一次时会记两条 WARN。
- 不重采：分片记完成后增量和回刷都跳过，上游以后修正也不会自动补。以前已经入库过该代码那天的一行、后来上游才变成两行时，旧行不删。
- 成段错配（profile 顶层 `max_conflicting_keys: 5`）：同一次响应里冲突的代码超过 5 个时不再逐个丢弃，整片失败、一行不写，报「业务键冲突 N 组，超过 5 组，疑似上游成段错配代码，整片不入库（…）」，另记一条 WARN `data.key_conflicts_rejected`，`detail.conflicts` 带每组的业务键和两行原始值。起因是 20260630：81 个 A 股代码（`300300`–`300436.SZ`、`603000`–`603227.SH`，另有 `300132.SZ` 混进 `中航成飛`）下各多出一只 ETF 的行，ETF 按交易所代码顺序成段落在这些 A 股代码上。按代码补采的子分片请求 `ts_code=300308.SZ` 也返回两行，所以错配在 Tushare 存的数据里，我们没有做代码映射。同一段里只返回了 ETF 行、没有冲突的代码看起来是正常行，逐个丢弃挡不住，还会把这天记成完成、以后不再重采。整片失败的日子在下次全量离线或单表回刷时重试，等上游修正后才入库。触顶样本里超限时在拆分前就失败，不发按代码的请求。这个上限按单次响应算，冲突分散在多个按代码补采的子分片里（每个子分片最多一组）时不累计。ETF67.HK 那 7 天每天只有 1 组，不受影响。20260630 在这条规则上线前已记 complete，不会自动重采，见 Project 存储 `internal/ccass-hold-20260630-etf.md`。
- 2026-12-16 用户同意 `us_etf_daily` 也启用有限例外。每个分片最多跳过一组有冲突的 `ts_code` 和 `trade_date`，差异必须全部落在 `drop_conflict_fields` 中的 `pre_close`、`change`、`pct_change`、`total_mv`、`turnover_ratio`。跳过整组、保留原有值，在运行日志查 `data.key_conflict_dropped`。开高低收、均价、成交量、成交额或其他字段冲突，以及多组冲突仍整片失败。分片成功也可能有个别标的缺数，待上游更正后在工作台「单表历史回刷」补该日。例见 STXV 2026-12-15。
- 仅上述两张表开启，其他表需要启用时先问用户。
- `ccass_hold_detail`：被丢掉的代码不在当天汇总里，明细触顶样本里出现它时仍按「触顶样本含名录外 ts_code …」整天失败（明细里这个代码同样混了两只证券，不能当成完整的一天）；样本里没出现就照常按汇总代码补采完成，这个代码当天没有明细。

同一分片内业务键相同但内容不同时（不含上述有限例外，在 `ingest._validated_rows`），报错写成「同一分片内有内容不同且业务键相同的记录（trade_date=…, ts_code=…；不同字段：…）」，只写业务键的值和不同的列名，不写列的值。`ccass_hold` 只差 `name`、`ccass_hold_detail` 只差 `name` 或 `col_participant_name` 是名称写法问题，会合并（`merge_name_variants`）；`shareholding`、`hold_nums`、`hold_ratio` 也不同就是同一代码下有两只证券，按上一段丢掉。在工作台「运行日志」或表的失败分片里直接看这条信息，不登录服务器。

`report_rc` 用同一预设：触顶后先用 `offset`/`limit` 核验续页。未分页响应已经多于 `row_limit`，且续页只复现这批记录时，整天直接完成。只复现恰好等于上限的样本时，仍按 `stock_basic` 逐代码补采。`report_rc` 没有业务键，子分片按整行核对样本记录都重现（`cap_verify_observed_rows`），缺一条就保留触顶样本、整日记为 partial。样本里不在名录中的代码（例如 `900932.BJ`）会一起补采，但不计入必须覆盖，不能让这一天一直失败。不为此改 `stock_basic` 的列或业务键，也不给 `report_rc` 加业务键。

`dc_concept_cons` 每次最多 3000 行（`row_limit`），一天的成分常常超过这个数。先按 `trade_date` 整日请求一次，没触顶就整天完成；触顶时按当天 `dc_concept` 的 `theme_code` 逐题材各请求一次（`cap_split: ["theme_code"]`、`date_cap_code_source: "dc_concept"`，`code_param` 和 `partition_code_field` 都是 `theme_code`），每个子分片都核对回来的行都属于请求的题材，触顶样本里的记录必须在对应子分片里重现。不用 `offset`/`limit` 续页：这个接口的续页没有核验过。安全规则不放宽：当天 `dc_concept` 没有完整采集、为空，或触顶样本里有不在当天题材表里的 `theme_code`，整天失败（「触顶样本含名录外 theme_code …」）；单个题材也触顶时那个子分片失败（「达到单次行数上限 3000（trade_date=…, theme_code=…）」），整天不算完成，不保留触顶样本。工作台的按表任务和单表回刷会自动先跑 `dc_concept`。每天请求数约为 1 + 当天题材数（加 `dc_concept` 自己 1 次）。2026-12-09 之前没有拆分配置，触顶的日子都记了失败，分片 id 不变，回刷同一日期范围就会重试这些日子，已完成的日子跳过。

`dc_concept` 空日（2026-12-13 起）：交易日的题材表不会是空的，所以 `dc_concept` 带 `require_nonempty: true`，上游某天返回空时这个分片记失败（「来源返回空名录…」），不再记 empty 了事。以前记成 empty 的日子：带 `require_nonempty` 的日度表恢复检查点时按当天（`partition.start`）查库里有没有行，没有就记失败并重新请求（快照表仍看整张表），所以在工作台对 `dc_concept`（或直接对 `dc_concept_cons`，它会先跑 `dc_concept`）做单表回刷就会重拉这些空日，有行的日子照常跳过。拆分时当天名录为空（旧的 empty 检查点）报「dc_concept 的 … 标的目录为空，无法核验拆分覆盖范围」，不再把触顶样本里的题材全算成名录外。起因是 2026-12-10、12-11 两次全库离线里 20260203 ～ 20260416 共 46 天整天失败，信息是「触顶样本含名录外 theme_code 共 94–96 个（000008.DC, 000012.DC…）」：判断用的就是同一 `trade_date` 的 `dc_concept`，日期没用错；`dc_concept` 这 242 天在两次离线里全部按已完成跳过（`skipped: 242`、0 次请求），而按 0417 之后每天约 630 个题材、每个约 36 行算，3000 行触顶样本正好约 90 个题材，也就是样本里的题材全部不在名录里。本地复现（`dc_concept` 当天记 empty）得到同样的报错。测试见 `tests/test_dc_concept_cons_cap.py`。

未同步的周末（2026-12-14 起，`ingest.presumed_closed`）：`trade_cal` 的增量和历史都只采到昨天，实时循环只在工作日盘中、当天缺日历时补「昨天 ～ 今天+4」，所以周六、周日当天总是不在日历里。以前「未知日期按开市处理」：带 `incremental_include_today` 的按交易日表（`dc_concept`、`daily`、`daily_basic` 等约 30 张，用 `trade_cal`）在周六、周日也按「每个交易日」到点启动，增量窗口里还会排出当天，`dc_concept` 请求 `trade_date=<周日>` 拿到空，按 `require_nonempty` 记失败，工作台显示「部分完成 · 来源返回空名录，无法核验标的范围，请重试」（2026-12-13 周日 21:09 那次）；其他表只是白请求一次、记 empty。现在用 `trade_cal` 的表（沪深）遇到日历里还没有的周六、周日按休市：增量分片不排这一天（`_dates`，只在 `mode == "incremental"`；历史回刷仍只排除日历确认的休市日），定时计划对应的市场日是这种周末时也不启动（`table_schedule_target`：当天采的表周六、周日不跑；次日采的表如 `bak_daily` 周日、周一不跑，和日历已同步时一样）。日历里明确有的日期仍以日历为准；工作日的当天不在日历里照常采。`hk_tradecal`、`us_tradecal`、`fut_trade_cal` 不变。周日那次失败留下的 `20261213` 失败检查点不再被排进任何增量，不用清。测试见 `tests/test_weekend_calendar.py`。

`dc_hot`（DC热榜，Tushare `doc_id=321`）每次最多 2000 行，按 `trade_date` × `market`（A股市场、ETF基金、港股市场、美股市场）× `hot_type`（人气榜、飙升榜）× `is_new`（N、Y）分片，一天 16 个分片，没有业务键。文档的输入参数只有这五个，没有 `rank_time` 之类的时点参数，也没有写 `offset`/`limit` 和排序。`is_new=N` 是一天多个时点（文档：盘中 4 次、收盘后 4 次、最晚 22 点一次，每 2 小时更新）的榜单叠在一起，偶尔超过 2000 行。2026-12-09 22:45 和 23:16（北京时间）两次增量里，20261205 的同样 3 个分片都没过续页核验，两次结果一样（不是采集中途数据在变）：两个是「分页首批没有复现已核验的起始记录」，即 `limit=2` 的探针和 `limit=2000` 的首批开头两行不同，按推断是上游的行序跟 `limit` 有关（同名次、即多个时点的第 1 名并列时先后不定），没有直连上游核实；一个是「分页未返回触顶样本以外的记录」，即偏移走到 2000 行就结束，分不清是当天正好 2000 行还是上游只开放前 2000 行。现在的做法：
- `capped_pagination_full_page_probe`：用和续页相同的页长探测偏移语义（`offset=0` 和 `offset=1` 各取一整页），命中的那页直接当首批，不再用 2 行探针。续页之间的重叠和末尾校验不变，行序在不同偏移之间也不稳定时照样报错。
- 续页仍核验不过时，按触顶样本里出现过的 `ts_code` 逐代码补采（`cap_observed_dimensions: ["ts_code"]`，和 `ths_hot` 一样）。单个代码一天只有几十行，不会触顶；子分片核对回来的行都是请求的代码和日期。样本里没出现的代码证明不了，所以这一天仍是 partial，信息里写「触顶样本只能确认已出现的 ts_code 范围」，工作台照常记 WARN `partition.partial`。不按 `stock_basic`、`hk_basic`、`us_basic` 全名录逐代码拆：每个触顶分片要几千到上万次请求，热榜里港股、美股的代码格式也没核对过；要改先问用户。
- 分片 id 不变，修复上线后在工作台对 `dc_hot` 做「单表历史回刷」覆盖触顶的日期就会重试这些分片，已完成的跳过。

`ccass_hold_detail` 每次最多 6000 行（`row_limit`），一天的明细远超这个数，2026-12-10 之前每天都失败，一天也没有入库。做法照 `dc_concept_cons`：先按 `trade_date` 整日请求一次，没触顶就整天完成；触顶时按当天 `ccass_hold` 的 `ts_code` 逐代码各请求一次（`cap_split: ["ts_code"]`、`date_cap_code_source: "ccass_hold"`），每个子分片核对回来的行都是请求的代码，触顶样本里的记录必须在对应子分片里重现。拆分维度以接口为准：Tushare 文档（`doc_id=274`，现在页面「文档不存在」，按 Web Archive 2023-12-01 的存档；2026-08-15 的存档已经是「文档不存在」）的输入参数只有 `ts_code`、`hk_code`、`trade_date`、`start_date`、`end_date`，没有参与者参数，所以不能按 `col_participant_id` 拆；`hk_code` 和 `ts_code` 是同一证券的两种写法。名录不用 `hk_basic`：明细里有北向 A 股（文档示例 `605009.SH`、`hk_code` 95009），`hk_basic` 不含这些代码，也不含 `ETF67.HK` 这类代码。当天的持股汇总列出了当天中央结算系统里的每只证券，是唯一能证明覆盖全部代码的名录。不用 `offset`/`limit` 续页（文档写了「可以分页提取」，但没有核验过），也不保留触顶样本。安全规则不放宽：当天 `ccass_hold` 没有完整采集（complete 或 empty 之外，包括 partial）、为空，或触顶样本里有不在当天汇总里的代码，整天失败（「ccass_hold 的 … 标的目录尚未完整采集」「触顶样本含名录外 ts_code …」）；单个代码也触顶时那个子分片失败（「达到单次行数上限 6000（trade_date=…, ts_code=…）」），整天不算完成。`ETF67.HK` 的 7 天和 20260630（`300302.SZ`）的汇总以前整片失败，`ccass_hold_detail` 那几天也跟着失败；2026-12-12 起汇总那几天丢掉冲突代码后能完成，明细要这几天时再按需回刷，触顶样本里出现被丢掉的代码时仍失败（见上文 `drop_conflicting_keys`）。工作台的按表任务和单表回刷会自动先跑 `ccass_hold`（它再依赖 `hk_tradecal`、`hk_basic`），汇总已完成的日子跳过。文档写明每分钟 300 次，profile 带 `quota.per_minute: 300`，限速器实际放行 270 次/分钟。每个触顶日请求数约为 1 + 当天汇总的代码数（约 5000–6000，以库里 `ccass_hold` 当天行数为准），约 20 分钟一天。分片 id 不变，回刷同一日期范围就会重试以前失败的日子。2026-12-13 起这张表不进全库离线、不补历史，见下文「`ccass_hold_detail` 不进全库离线」。

`ccass_hold_detail` 的参与者编号（2026-12-12 起，#55，profile 顶层 `key_fallbacks`，在 `ingest._fill_key_fallbacks`）：以前遇到 `col_participant_id` 为空的行就报「来源记录缺少业务键 col_participant_id」（`_validated_rows`，一行缺键整个分片失败，同分片一行也不写），整片失败。这些行是港交所 CCASS 的「同意披露的投资者户口持有人」（Consenting Investor Participants）：个人或公司以投资者户口直接持股、同意公开，港交所只列名称、地址和持股，不列参与者编号（HKEX《Operating Guide for Investor Participants》4.4；webbsite.hk 的 CCASS 名录里这类参与者也没有编号）。不同意披露的投资者户口只在汇总里合并显示，不进明细，所以明细里没有可以当重复丢掉的汇总行。Tushare 文档（`doc_id=274`，Web Archive 2023-01-01、2023-12-01 的存档；2026-08-15 的存档已是「文档不存在」）没有说明这种行，示例里都是 `B0xxxx` 券商席位。这些行是真实持股，不是脏数据，所以不丢，改用合成键：

- `col_participant_id` 为空（`null`、空串或只有空白）时写成 `IP:` 加 `col_participant_name` 的统一写法：先做 NFKC，连续空白收成一个空格，再转大写（`AU SHUK MAN`、`Au  Shuk Man`、全角写法都得到 `IP:AU SHUK MAN`）。同一个投资者在不同日期、整日请求和按代码补采里得到同一个键。`col_participant_name` 保留上游原文。
- 真实编号是一个字母加五位数字（`A00003`、`B01777`、`C00019`），不会以 `IP:` 开头，所以和已入库的行不会撞键。以前有空编号的那些分片整片失败，没有写进任何行，不需要迁移。
- 记录（2026-12-14 起）：分片校验通过后，每个分片有合成键时记一条 INFO `data.key_fallback_filled`（`kind=data`），`detail` 有 `params`（分片参数，按代码补采的子分片带 `ts_code`）、`field`、`source_field`、`prefix`、`count`（入库的合成行数，按名称写法合并掉的不算）、`ts_codes` 和前 20 个 `samples`（代码、上游原名、合成键）。只记 INFO，不写进分片检查点 message。以前合成键不记任何日志，运行日志里查不到。
- 编号和名称都为空的行无法识别，不入库，同分片其余行照常入库；每行记一条 WARN `data.unidentified_row_dropped`（`kind=data`），`detail` 带分片 `params` 和整行原始值；分片照常 complete，检查点 message 和任务 message 写「已丢弃 N 行 col_participant_id、col_participant_name 都为空、无法识别的记录（见运行日志 data.unidentified_row_dropped）」，不是静默丢弃。
- 这两类事件都只在分片校验通过时记：分片最后失败（例如合成后同键冲突）时不记，因为那一片一行也没写；触顶样本（`_cap_groups`，`fallback_events=False`）和续页核验的复查（`announce=False`）不记，子分片会重新取到同样的行再记，所以一个代码一天只记一次。
- 同一分片里两行合成后键相同、内容不同（例如两个同名投资者），仍按通用规则整片失败，报「同一分片内有内容不同且业务键相同的记录（…col_participant_id=IP:…）」，需要人工看。
- 用这张表算机构持股时，`col_participant_id` 以 `IP:` 开头的是投资者户口持有人，不是券商或托管行席位，按需要筛掉。

`ccass_hold_detail` 的名称写法（2026-12-13 起，`merge_name_variants: ["name", "col_participant_name"]`）：2026-12-12 的全量离线 `3943427f` 里，按 `ts_code` 拆出的子分片报「同一分片内有内容不同且业务键相同的记录（…col_participant_id=B01927；不同字段：col_participant_name）」16769 次（83 个参与者、666 只代码、20251127 起 72 个交易日，B01661、B01923、B01714 最多），只差 `name` 的 78 次是 `00120.HK`（B01345）、`00345.HK`（C00019、A00004）的 `INT'L` / `INT\'L`。同一天同一代码同一参与者，上游给了两行，持股量和占比都一样、只有名称写法不同（日志只有列名，没有原值）。现在和 `ccass_hold` 一样处理：

- 两个名称列都先做 `\'` → `'` 还原，而且在合成 `IP:` 键之前做，所以 `CHAN TAI MAN\'S` 和 `Chan Tai Man's` 得到同一个 `IP:CHAN TAI MAN'S`，再按只差名称合并。
- 除 `name`、`col_participant_name` 外其余列（`col_shareholding`、`col_shareholding_percent`）完全相同才合并；两列可以同时不同。保留的写法按上文规则（NFKC、空白收成一个、字符顺序较小的）取，和行序无关。
- 持股量或占比任何一个不同仍是真冲突：这张表没开 `drop_conflicting_keys`，照通用规则整个子分片失败，报错只写业务键和列名。
- 触顶核验只比业务键（`expected_keys`），所以样本里只出现一种写法、子分片看到两种时也能完成，不会像 `ccass_hold` 那样 partial。
- 以前已完成的子分片里，带 `\'` 的名称和由它合成的 `IP:` 键保持原样，不迁移；回刷只重跑失败的子分片，那些子分片以前一行也没写，所以不会出现新旧两种键并存。
- 以前计划的 2025-11-27 至今整段回刷已取消，见下一段。测试见 `tests/test_ccass_hold_detail_names.py`。

`ccass_hold_detail` 不进全库离线（2026-12-13 起，用户定：不需要历史数据）。profile 顶层 `full_offline_enabled: false`，由 `ops.full_offline_member` 判断：

- 只影响全库离线：工作台 `POST /ops/jobs {mode: "history"}` 不带 `datasets` 时（`JobManager.start_job`）跳过它，`_full_history_categories`（分类是否已初始化）也不算它；命令行 `ingest history` 不带 `--dataset` 时同样跳过。
- 不影响别的：每日增量（「按表定时增量」、分类增量、「立即更新」）照常；「单表历史回刷」入口保留，用户要某几天的明细时按需提交，它会先跑 `ccass_hold`。其他表把它当依赖时仍会带上。
- 和 `offline_enabled: false` 不同：那个开关让 `runnable()` 为假，增量、单表回刷、全库离线、新鲜度检测全停（`ggt_monthly`、`hb_labor_ss`）。只想停全库离线时用 `full_offline_enabled: false`，新表要开先问用户。
- 已在运行的全库离线按启动时的表清单跑，部署前启动的那一轮仍会采它，要停就在工作台停掉那一轮再重新提交。
- 测试见 `tests/test_full_offline_exclusion.py`。

`ths_member`（同花顺板块成分，`retention: current_membership`）按板块整份替换名单。2026-12-13 起（用户同意放宽，分诊见 Project 存储 `docs/ops-log-triage-20261213.md` 第 3 项）不再要求实收数等于 `ths_index.count`：12-09 至 12-12 每轮 2517 个板块里约 1315 个对不上（差值 −1454 ～ +500），12-11 刷新 `ths_index` 后照旧，说明目录的 `count` 和成分接口本来就不同步，旧规则让一半板块一直停在第一次成功的名单上，新鲜度永远是「暂无覆盖全部配置分片的完整同步记录」。规则在 `_DatasetPull._fetch`，开关仍是 profile 的 `request.recheck_membership_count`：

- 实收和标注一致：直接替换，只请求一次。
- 不一致：立即再取一次这个板块（不再复查 `ths_index` 目录），两次都没触顶、没有重复代码、成分代码集合完全相同就接受，按实收替换，记 WARN `data.membership_count_mismatch`（`kind=data`，不进连续失败告警），`detail` 有 `ts_code`、`expected_count`（目录标注）、`actual_count`（实收），检查点 `message` 也写「板块名录标注 N 只成分，两次采集一致为 M 只，已按实收更新」。两次不同就失败「…两次采集不一致，保留上一批名单」，下一轮再试。每个不一致的板块每轮多 1 次请求（约 1300 次，`ths_member` 限 200 次/分钟）。
- 空响应：仍然失败「来源返回空的板块成分（板块名录标注 N 只成分），保留上一批名单」，不重取。唯一例外是目录标注 `count == 0`：再取一次也为空才接受，清空这个板块的名单并记水位（检查点 `empty`），记 WARN `data.membership_empty_confirmed`。只看「连续两次为空」不够：上游整体出错时所有板块都会连着返回空，按这个规则会把 2517 个板块全部清空；目录标注 0 是唯一独立的旁证。目录没有这个板块、或同一板块有多个不同 `count` 时按未知处理，空响应照样失败。50101「指定数据不存在」（`MissingSourceData`）也照样失败。
- 12-09 至 12-12 每轮同一批 150 个空板块（`700320.TI` 起的 49 个 `7003xx`–`7005xx`、`861xxx` 41 个、`864001`–`864039`、`871xxx` 15 个等，清单见 Project 存储 `internal/ths-member-dc-concept-partial-20261213.md`）。工作台这一行的 message 只是本轮最后一个失败分片的（`_mark_issue` 覆盖 `meter.message`），「板块名录标注 101 只成分」不代表只有一个板块；要看全部，在「运行日志」按 `ths_member`、事件 `partition.failed` 筛这一轮，`partition_params.ts_code` 是板块代码。
- 连续返回空的板块自动停用（2026-12-14 起，用户定；`request.retire_empty_membership_days`，`ths_member` 是 7）：
  - 计数：目录标注非 0 或未知的板块返回空时，照旧失败「来源返回空的板块成分…」，同时在业务库 `operation_state` 记一条 `board_empty:<摘要>`（`Store.membership_empty_streaks`、`save_membership_empty_streak`），按运行日（`run_ingestion` 的 `today`）计**不同的天数**，同一天的 30 分钟重试不多算。中间只要有一次非空响应（不管后面校验过没过）就清零（`_reset_empty_membership`）。
  - 停用：第 N 天仍为空时不再记失败，分片检查点记 `retired`（不算完成，所以每轮照常请求这个板块），不改业务行，只推进板块的观察水位（`Store._retire_membership`），所以新鲜度不再因它 stale；本轮按 complete 计（`metrics.retired_partitions`），整轮没有别的失败时状态是 complete，message 写「N 个板块连续 7 天返回空成分，按停用处理，保留上一批名单」。第一次停用时记 WARN `data.board_retired`（`kind=data`，不进连续失败告警），`detail` 有 `ts_code`、`expected_count`、`first_empty_day`、`empty_days`、`retire_after_days`；之后每轮只有 DEBUG `partition.retired`。
  - 恢复：停用的板块哪天返回非空，就清掉计数、记 INFO `data.board_restored`（`detail.retired_on`），并照常走替换和数量校验；再变空就从 1 天重新数。
  - 不变：目录标注 `count == 0` 的板块仍是两次为空就清空（`data.membership_empty_confirmed`）；50101「指定数据不存在」、触顶、两次不一致仍失败；样本、按代码、历史等不带成分快照的运行不计数。
  - 风险：上游整体返回空连续 7 天也会把所有板块记成停用，但名单不删，恢复后自动恢复；看运行日志里 `data.board_retired` 的数量，远多于 150 就是上游问题。
  - 部署后计数从 0 开始，那 150 个板块要再过 7 个运行日才停用，这之前每天仍是「部分完成」。改天数在 `catalog/profiles.json` 的 `ths_member.request.retire_empty_membership_days`，删掉这个键就关闭。
  - 测试见 `tests/test_ths_member_board_retire.py`。
- 测试：`tests/test_ths_membership_ingestion.py`、`tests/test_membership_storage.py`（`Store._replace_membership` 只在 `status == "empty"` 且没有行时清空板块，`complete` 必须有行）。
- 部署后：在工作台对 `ths_member` 跑一次增量（「数据表定时增量」这一行的「立即更新」，它会先刷新 `ths_index`），之后运行日志里的 `partition.failed` 应只剩空板块和两次不一致的，新鲜度变成「已核验全部配置分片」要等所有板块都有水位，有空板块失败时仍是 stale，直到这些板块按上一条停用。

`cn_annual_release` 的四个索引在 `ANNUAL_INDEXES`。外汇局 `https://www.safe.gov.cn/safe/whfx/index.html` 运行时返回 404，以前会让整表停止。某个索引不存在时跳过该来源：其余来源里带官方稿 URL 的行照常入库；这一窗没有这样的行，就记成空分区并完成。不把没有官方稿 URL 的行写入。表保持公开。

`official_remaining` 里索引列出的单篇稿返回 404 时（`_articles` 管的 `cn_sf_flow`、`cn_budget_rev`、`cn_gov_fund`、`cn_house_sales`，以及 `cn_annual_release` 的年度稿、`cn_cb_assets` 的货币当局资产负债表），只跳过那一篇，其余稿照常入库，分区记成 complete（没有行就是 empty）。采集函数返回 `SourceRows`，`warnings` 里写「…不存在，已跳过：URL」，`_apply` 把它写进分区检查点的 `message` 和本次结果的 `message`，不计入 failed。已完成的分区不会因为这条警告重跑。索引页本身 404 的处理不变：`_index_pages` 首页 404 仍停表，`cn_annual_release` 缺索引仍跳过该来源。外汇局现栏目是 `https://www.safe.gov.cn/safe/whcb/index.html`，稿名是「官方储备资产」，年末数字在表格附件里，这次不从附件造行。

`bls_release_calendar` 按窗口内的自然年请求 `https://www.bls.gov/schedule/{year}/`。非 200 仍由 `OfficialClient._send` / `_query` 报 `BLS 发布日程 HTTP {状态码}`。

`issuer_bullion_holding` 的 IAU、SLV 来自 iShares 产品页。页面把标签、数值和「as of」日期放在不同的标签里，中间夹着 React 注释，`parse_ishares_snapshot` 先去掉注释、脚本和标签再匹配「Tonnes in Trust / Ounces in Trust / Net Assets of Fund … as of …」。2026-12-08 之前的版本匹配不上，所以表里没有 IAU、SLV 行。iShares 没有历史档案，这两只只从修复后第一次采集起累积，不从 fin-data 导入。列和业务键不变。

`us_etf_constituent` 两个来源（2026-12-09 对线上核对）：SPY 读 SSGA `holdings-daily-us-en-spy.xlsx`，持仓日写在第 3 行，形如「As of 07-Dec-2026」，`parse_etf_holdings` 去掉「As of」再解析；2026-12-09 之前的版本不认这个前缀，整表一直报「SPY 持仓文件没有代码、权重或持仓日」，表里没有行。QQQ 原来的 `invesco.com/...holdings/0?action=download` 现在返回网站 HTML 外壳，改读 Invesco 产品页自己用的 JSON 接口 `dng-api.invesco.com/cache/v1/accounts/en_US/shareclasses/QQQ/holdings/fund?idType=ticker&productType=ETF`（`parse_invesco_holdings`，`effectiveDate` 是持仓日，`percentageOfTotalNetAssets` 是权重，`units` 是持股数）；`securityTypeCode` 为 `CURR`、`CURRCOL`、`SYN`、`IFUT`、`FUT` 的现金、抵押品和期货不入库，SPY 的「US DOLLAR」和「CONTRA <公司>」残留行也不入库。两只基金在同一分片里，任何一只解析失败整片记失败、不写行；上游给了网页时报错写「持仓文件不是 xlsx（上游返回了网页）」或「持仓接口不是 JSON」。上游只有当天快照，每个历史窗口都会重下同一份文件，只有包含持仓日的窗口落行。列和业务键不变。

FRED 同比（`fred_us_macro` 的 CPI、核心 CPI，`fred_us_series` 的 `AHETPI`、`INDPRO`）都在 `official_sources.apply_fred_transform` 里算（2026-12-10 起）：按日期找去年同月（季度找去年同季）的水平，缺了那一期就不写这期，不往前数 12 个观测；结果量化到 18 位小数（`YOY_QUANTUM`），`DECIMAL(45,18)` 放得下。之前 `fred_us_macro` 不量化，CPI 同比有 25 位小数，`project_fields` 报「超出存储范围」，整表每次失败。FRED 没有 2025 年 10 月的 CPI（政府停摆），2025-10 本来就不写，2026-10 因为没有基期也不写；数 12 个观测的旧算法会把 2025-11 至 2026-10 都对错月份（例如 2025-12 记成 3.00%，实为 2.653%）。`AHETPI`、`INDPRO` 有 2025-10，没有错位。修复上线后在工作台对 `fred_us_macro` 做一次「单表历史回刷」覆盖这些月份。`raw_value`、业务键和其他列不变。

### 2026-12-10 逐源排查（官方源）

都在开发机上对线上核对过。代码改动有夹具测试：`tests/test_official_sources.py`、`tests/test_official_next.py`、`tests/test_official_remaining.py`。

- 403 报错（`official_sources.forbidden_message`）按上游写清原因，不再一律说「SEC 与 BLS 需要真实联系人 User-Agent」：SEC 的「Undeclared Automated Tool」页写「未声明的自动化工具」，提示核对运营站进程的 `FINANCEDB_SEC_CONTACT`；SEC 的「Request Rate Threshold Exceeded」页写超过每秒 10 次；响应头有 `cf-mitigated: challenge` 写「Cloudflare 人机验证」；其他写主机名。
- SEC：开发机上任何「姓名 邮箱」形式的 User-Agent 都返回 200，只有不带联系方式的才 403「Undeclared Automated Tool」。所以生产上一直 403，要么是运营站进程里 `FINANCEDB_SEC_CONTACT` 没设、设成了不像联系人的值，要么出口 IP 被 SEC 标记。前者在部署配置里改成「姓名 邮箱」后重启运营站；值没问题仍被拒，就换出口 IP 或写信给 opendata@sec.gov。SEC 的限速按出口 IP 算、所有进程合计，每秒不超过 10 次：每个任务各建一个 `OfficialClient`，所以 SEC 请求另有一把模块级的节流（`SEC_MIN_INTERVAL` 0.125 秒，`_pace_sec`），同一进程里几个 SEC 任务一起跑也只有约 8 次/秒。`min_interval=0` 的测试客户端不经过这道节流。
- LME（`lme_closing_stock`）：Stocks Summary 页面和站内 API 都在 Cloudflare JS 验证后面，程序过不去，这是以前 403 的原因。月度工作簿在 `/-/media/` 下不验证，按名字直接取 `Stocks-{月份英文}-{年}.xlsx`（`LME_WORKBOOK`）。没发布的月份返回 302 跳到 404 页，按「不存在」处理：从今天往前找 3 个月内最新的一份，找不到才报错；最新营业日超过 90 天仍报错。历史窗口里缺的月份跳过并写警告「LME … 库存工作簿不存在，已跳过」，2025 年 12 月就缺（2026-12-10 核对）。工作簿的关系文件用以 `/` 开头的绝对路径，日期是 Excel 序列号，`read_xlsx` 和 `_excel_day` 都已兼容。
- 中国货币网（`cn_cfets_valuation`）421：开发机经两个境内 IPv4 节点（180.168.81.211、27.115.79.93）直连都是 200，复现不了。现在这个客户端不复用连接（`max_keepalive_connections=0`），421 按可重试错误在新连接上重试（最多 3 次）。2026-12-12 复查见下一条。
- 货币网 421 复查（2026-12-12，报告在 Project 存储 `internal/cfets-valuation-421.md`）：从美国 AWS 出口直连源站也是 200；把 Host 换成 `chinamoney.org.cn`、`www.chinamoney.com.cn` 或 IP，SNI 换成别的名字，同一连接连发 3 次，源站都回 200，不回 421。httpx 没装 `h2`、也没开 `http2=True`，只走 HTTP/1.1，所以不是 HTTP/2 连接合并。2026-12-10 加的「新连接重试 3 次」在生产上仍失败，说明 421 稳定出自生产机到源站之间的一层：环境变量代理，或 IPv6 前端 `240e:e5:8f06::7`（本机没有 IPv6，没验证）。所以第一次 421 之后，第 2、3 次改用 `OfficialClient._cfets_client(direct_ipv4=True)`：绑定 IPv4（`local_address="0.0.0.0"`），并因为显式传了 transport 而不读 `HTTPS_PROXY`/`HTTP_PROXY`。正常路径不变。421 的报错（重试日志和最终的「货币网 HTTP 421（…）」）写出对端 IP、`Server`、`Via` 和是否经环境变量代理（`official_sources.misdirected_detail`，不写代理地址），工作台「运行日志」里看这几项就知道是哪一层返回的。生产机强制要走代理才能出网时，回退会变成「官方数据源连接失败」，那时先问用户。
- 货币网域名：源站 `www.chinamoney.org.cn` 直连上海两个 IPv4，要旧式 TLS 重协商（`OP_LEGACY_SERVER_CONNECT`），证书只覆盖 `.org.cn`。站点现在的主域名 `www.chinamoney.com.cn` 走天翼云 CDN（`ctgcdn.com`），海外节点对估值接口回 403 WAF 页，境内节点没验证；没核实前不要把采集切到 `.com.cn`。
- 货币网覆盖：`ClsBndValCount` 一天约 4.6 万只（`pageTotal` 47，每页 1000），采集只取 `pageNum=1`，所以表里是每天前 1000 只（按券种排序，国债在前），约占 2%。接口能查到近 3 个月左右（2026-09-11 有，2026-06-11 起为 0）。要不要翻页取全量是采集量 47 倍的改动，先问用户。估值页注明下载导出需外汇交易中心授权，公开 API 的描述保持只写来源机构。
- `dol_ui_claims`：`ar539.csv` 现在是 ETA 539 的编码列，一个州一周一行（`st`、`rptdate`、`c1`…`c23`），不再有「Week Ending,Initial Claims」表头。`parse_claims_csv` 按 `rptdate` 把 `c3`（州 IC）加 `c7`（WSEIC）作初次申请，按 `c2`（所反映的周）把 `c8`（CW）加 `c12`（WSECW）作持续领取，和 FRED `ICNSA`、`CCNSA` 对得上。报告单位不足 53 个（`CLAIMS_REPORTING_UNITS`，50 州 + DC + PR + VI）的周不写，等下次补齐；同一州同一周出现两行直接报错。列和业务键不变。
- `cn_rmb_credit`：2026 年起表里中英双语（「一、各项存款 Total Deposits」），同名子项（活期存款、定期存款、消费贷款等）在不同上级下重复，旧版按整行文字作代码，就报业务键冲突。现在 `item_name` 只留中文名，`item_code` 是从顶层起的路径（`各项存款/境内存款/住户存款/活期存款`）；顶层和「资金来源总计」「资金运用总计」的代码不变。2026-12-10 之前从 fin-data 导入的历史行用 fin-data 的行名作代码（「住户活期存款」），在工作台「代码迁移」里改成路径代码，见下文「代码迁移」；之后再导入（`fin_data_import._map_credit`）直接写路径代码。
- `cn_goods_trade`：统计局月度稿从 2026 年起只在标题写月份（「10月份国民经济运行…」），表里的行是「六、进出口总额（亿元）」。`parse_trade` 先按原来的正文匹配，匹配不上就按标题取月份（也认「一季度」「上半年」「前三季度」「全年」），年份取发布年，月份不早于发布月时算上一年。行名去掉中文序号再对 `TRADE_ROWS`。表里没有进出口行的稿（新动能等专题）返回空，不报错。
- `eia_weekly_stocks` 天然气：`ir.eia.gov/ngs/ngshistory.xls` 现在是 BIFF 格式的 `.xls`，还要经签名的 CloudFront 302，读不了。改读 dnav 页 `nw2_epg0_swo_r48_bcfw.htm`（`EIA_GAS_URL`，`parse_gas_storage_page`），和原油、馏分油用同一种表格解析。
- `hb_labor_ss` 2026-12-10 起停用（用户决定），见下文「停用的表」：配置指向的稿是转载的全国人社部统计公报，没有表格；`tjxx/` 索引是跳到 `./2026_tjxx/` 的 JS 重定向；月度「主要统计数据」是人社部规划财务司的全国数字 PDF（含全国城镇调查失业率，按规则要整份拒绝）。湖北自己的数字只在年度「湖北省人力资源和社会保障事业统计公报」里，是正文不是表格。解析器（`official_remaining`）留着，没有删。

## 停用的表

上游没了、又不换来源的表，在 profile 里写 `offline_enabled: false` 和 `retired: {since, reason}`，业务表和已入库的行都不动。目前只有 `hb_labor_ss`（2026-12-10）。

- 下线范围：`runnable()` 为假，所以不进 `JobManager._category_datasets`（分类任务）、`_table_schedule_rows`（按表定时增量）、`_check_table_schedules` 和逾期告警、`history_backfill_tree`（单表回刷）、新鲜度检测（`_table_refresh_eligible`），也不再产生失败。库里旧的按表计划即使还是 enabled，也会被跳过。`run_ingestion` 碰到它记 `unsupported`「该数据集已停止离线采集」，命令行 `ingest` 也排除它。
- 仍然可查：`/v1/datasets/{id}` 和 `/rows` 照常返回已入库的行，详情多带 `retired`；公开 API 的授权不变。
- 工作台：`/ops/state` 的 `retired_datasets` 列出这类表，「数据表定时增量」下面的「已停用的数据表」显示停用日期、原因、已入库行数和日期范围；数据集详情显示「已停用」。
- `retired` 只给真正停用的表。`ggt_monthly`、`stk_account_old` 等只写了 `offline_enabled: false` 的表不显示在这个列表里；要显示先问用户。恢复采集时删掉这两个字段，再在工作台补回刷。
- 只停全库离线、保留增量和单表回刷的表写 `full_offline_enabled: false`，不算停用，见上文「`ccass_hold_detail` 不进全库离线」。

## 代码迁移

解析器改了代码规则之后，库里旧代码的行在工作台「代码迁移」卡片里改成新代码。用户 2026-12-10 定的规则：要能在工作台发起、查看、停止，先预览，幂等，处理新旧代码同日并存，映射表进代码库并有测试，映射不了的列出来，不猜。

- 映射表：`catalog/code_migrations.json`，由 `code_migrations.load_migrations()` 读，要求一对一（旧代码、新代码都不重复，旧代码不能和别的行的新代码重名）。目前一项 `cn_rmb_credit_fin_data_codes`：fin-data 产品 199 的 40 个行名（ai-agent-platform `open_products/reference.json` 里 `api-199` 的 `indCodes` 说明，按 PDF 行序排）对到 #46 的 40 个路径代码。28 个改名，12 个顶层和总计不变。唯一名字不同的是「其他资金来源」→「其他」（PDF 行名是「五、其他 Other Items」）。2026-12-10 用央行 2026 年 1–9 月 PDF 核对：新解析器给出的 40 个代码和 fin-data 行序一一对应，2026-09-30 资金运用总计两边都是 4205820.57。测试 `tests/test_code_migrations.py` 用 40 行合成版式校验映射目标就是解析器的输出、顺序一致。
- 预览（`code_migrations.preview`，只读）：表内行数、映射条数、表里出现的旧代码数和行数、已是新代码的行数、新旧代码同日并存的行数（其中值不同的行数和最多 20 条样本），以及「未映射的代码」（既不是映射里的旧代码，也不是映射目标；比如 #46 之前本库旧解析器按整行文字记的代码，或 fin-data 以后新加的行名）。预览带 `fingerprint`。
- 迁移（`code_migrations.apply` 经 `Store.relabel_code`）：每个旧代码一个事务，原地把代码和行名改成新的（行名取路径最后一段，和新解析器一致）。新代码同一 `period_end` 已有行时，保留新代码的行、删除旧行（新代码的行是 #46 之后按官方 PDF 采的），值不同的记进结果样本。删行后按表重算 `dataset_counts`。不写采集检查点，不写 `revisions`。未映射的代码原样保留。
- 工作台流程（`JobManager.preview_code_migration`、`start_code_migration`、`stop_code_migration`）：先「预览」，「开始迁移」必须带最新一次预览的 `fingerprint`；任务线程里再算一次，表里数据变了（例如这期间新采了行）就不动数据、记 failed，提示重新预览。迁移时占住这张表（`_dataset_owners`），同表的采集任务按「该表正在『代码迁移 · …』中采集」跳过，30 分钟后重试；这张表正在采集时不能启动迁移。补齐、切换目标库和迁移互斥。「停止迁移」在两个代码之间生效，已迁完的代码保留；重新预览再启动就从剩下的代码继续。迁完再跑一遍，预览里待迁移为 0，「开始迁移」不可点。服务重启时正在运行的迁移记为 interrupted。状态存在 `operations` 表的 `latest_code_migrations`，`/ops/state` 的 `code_migrations` 给出映射表、最新预览和上次运行；运行日志事件是 `migration.previewed`、`migration.started`、`migration.stop_requested`、`migration.finished`、`migration.crashed`。
- 没有命令行入口。`apply` 遇到工作台管理的库且不在工作台任务线程里（`WORKBENCH_JOB`）时报 `WorkbenchOnly`。
- 新加一项迁移：在 `code_migrations.json` 加一项（`dataset_id`、`code_field`、`name_field`、`mapping`），业务表的 `date_field` 要存在；页面的下拉框会自动列出。

## 按日期清除数据（工作台）

用户 2026-12-13 定的（起因是 ccass_hold 20260630 上游成段错配，见 Project 存储 `internal/ccass-hold-20260630-etf.md`）：某张表某几天的数据已经记了完成、但不可信时，在工作台删掉这几天的行并重置分片记录，再用单表历史回刷重新采集。不在生产终端删行或改检查点。

- 位置：`/operations`「单表历史回刷」卡片，选好数据表和起止日期后点「清除这些日期的数据…」。先调 `POST /ops/date-resets/preview`（只读）统计要删的行数和分片记录数（按状态分），弹窗显示；要在输入框里照抄确认词才能点「删除并重置分片」，确认词是「表 id 空格 日期」，例如 `ccass_hold 20260630`，跨多天是 `ccass_hold 20260629-20260702`。确认后调 `POST /ops/date-resets`，body `{dataset_id, start, end, fingerprint, confirm}`。
- 权限同其他会改数据的操作（`editable_operations`）：管理员、同源 `Origin`、非演示库。
- 范围：只开放给能「单表历史回刷」的表（`historical_table`），所以快照、当前名录、停用和不采集的表都不行；实时表（`REALTIME_DATASETS`、`RESTRICTED_REALTIME`）直接拒绝。一次最多 31 天（`date_reset.MAX_RESET_DAYS`）。
- 总是整表清除，不按代码清：卡片里填了代码清单时按钮禁用并提示先清空；两个接口收到非空 `codes` 报 422（`JobManager._reject_reset_codes`）。
- 删哪些行：业务表里 `date_field` 按入库规则归一化后（`event_date_column`）落在起止日期内的所有行，按天各一个事务删，`dataset_counts` 同步扣减，删到最早或最新日期时重算范围。`dataset_revisions` 修订记录不删。
- 重置哪些分片：这张表的检查点里，参数中的日期（`date_param`、`start_param`、`end_param`，按 `date_format` 解析）和起止日期有重叠的都删，不管状态，也不管是增量还是回刷写的，包括按代码拆分的子分片（参数里带同一个日期）。按窗口分片的表，跨过这几天的整个窗口记录都会删，以后回刷到这个窗口会整窗重下，按业务键覆盖写入，不会重复。参数里没有日期的检查点不动。
- 顺序：先删分片记录，再删行。中途失败时分片记录已经没了，下次回刷会重下整段并覆盖写入，不会出现「行没了、分片还记着完成」。
- 防护：预览带 `fingerprint`，执行时重新统计，行数或分片记录变了就不删，报「请重新预览」（409）。执行期间占住这张表（`_dataset_owners`，名称「清除日期数据 · …」），采集任务遇到会跳过或等待。这张表正被采集，或者在某个运行或排队的任务里还没轮到（状态是 `queued`、`running`）时不能清除；全库离线里已经采完的表可以清。补齐进行中不能清除。
- 日志：成功记 WARN `data.dates_cleared`（`lane=date_reset`），`detail` 有 `user`、`dataset_id`、`start`、`end`、`rows_deleted`、`partitions_reset`、预览时的行数和分片状态；失败记 ERROR `data.dates_clear_failed`。在「运行日志」里按事件名查。
- 测试见 `tests/test_date_reset.py`。

### ccass_hold 20260630 的操作步骤

先确认生产已部署含 [#70](https://github.com/benking007/finance-data/pull/70) 的版本（同一次响应冲突超过 5 组整天不入库）。否则上游没修时回刷会照旧丢掉 81 个代码、把只有 ETF 行的代码写进去，又记成完成。

1. 打开 `/operations`，找到「单表历史回刷」卡片，依次选「股票数据」→「特色数据」→「中央结算系统持股汇总 (ccass_hold)」，开始日期、结束日期都填 2026-06-30。
2. 点「清除这些日期的数据…」，看弹窗里的行数和分片记录数（行数应是这一天入库的几千行；分片记录包括整日分片和按代码拆分的几千个子分片）。在输入框里输入 `ccass_hold 20260630`，点「删除并重置分片」。卡片下方提示「已删除 N 行，重置 M 个分片记录」。
3. 同一卡片、同一表和日期，点「启动回刷」。上游已经修正时这一天会 complete；上游仍然错配时这一天 failed，报「业务键冲突 N 组，超过 5 组，疑似上游成段错配代码，整片不入库」（上次整日样本里有 78 组），库里这一天保持为空。以后要重试，就再用同一日期启动回刷。
4. 明细：把第 1 步的表换成「中央结算系统持股明细 (ccass_hold_detail)」、同一日期，点「清除这些日期的数据…」看预览。行数为 0 就不用清（明细这一天还没采到，或者已经按「名录外」失败）。行数不为 0 就照第 2 步输入 `ccass_hold_detail 20260630` 清除。明细正被采集时会提示等任务结束，等它跑完再清。明细不需要历史（2026-12-13 起），清除后不用再回刷；用户要这一天时，等汇总回刷 complete 再对明细同一日期回刷，汇总还是 failed 时明细会报「ccass_hold 的 … 标的目录尚未完整采集」，这是预期行为。
5. 在「运行日志」里按事件名 `data.dates_cleared` 核对两次清除的 `rows_deleted` 和操作人，回刷后再查 `data.key_conflicts_rejected` 看上游是否仍然错配。

## 单表回刷指定代码清单（工作台）

用户 2026-12-14 提的：`index_weight` 是 `code_window`，`code_source` 是 `index_basic`，整表回刷要把几千个指数逐个按 28 天切窗跑，看板只要 `000300.SH`、`399006.SZ`。

- 位置：「单表历史回刷」卡片的「指定代码清单（可选）」，逗号、换行、中文逗号或顿号分隔。不填时行为和以前完全一样。接口是 `POST /ops/jobs/history-backfill` 的可选 `codes`（字符串列表，每项也可以是分隔好的一串）。
- 哪些表能填（`ops.backfill_code_param`）：能单表回刷，profile 有 `request.code_param` 或 `code_field`，而且请求真的按代码发：`code_window`（不写 `code_param` 时按 `ts_code`），或 `date`、`window` 写了 `request.code_param`（如 `daily` 按 `trade_date`×`ts_code`）。只有 `code_field`、没有 `code_param` 的 `date`、`window` 表（如 `repurchase`）接口按日期整批返回，填了也缩不了范围，所以不支持。`/ops/history-datasets` 每张表带 `code_list`：`{param}` 或 `{reason}`，页面据此启用输入框或写明原因并禁用。整组回刷不能填。
- 校验（`ops.parse_backfill_codes`，页面同样校验）：去空白、转大写、去重；最多 200 个（`BACKFILL_CODE_LIMIT`）；每个只能是字母、数字和 `. _ -`，32 字以内；profile 有 `fixed_codes` 或 `code_pattern` 的还要落在里面。不核对是否在 `code_source` 名录里（依赖表在同一任务里才同步），名录外的代码在 `empty_verified_code_window` 判定里不算已核验。不支持的表、整组回刷、格式不对都报 422，页面不发请求。
- 采集：任务记 `job.codes`，`_run_job` 传 `run_ingestion(dataset_codes={表: 代码})`。只有被选的表按这些代码规划分片，依赖表（`index_basic`）照常整表跑。`dataset_codes` 只能用于指定日期的历史采集（增量、`recent_history`、和全局 `codes` 同时用都报错），有它时不做成分名单刷新（`membership_refresh`）。
- 检查点：分片 id 本来就含代码参数，所以只写这些代码的分片，不会有「整表完成」的标记；之后的整表回刷或增量照样规划全部代码，只跳过这几个代码已完成的窗口。按日期表（`daily`）按代码跑出来的 `{trade_date, ts_code}` 分片和整日分片 `{trade_date}` 是两个 id，整表回刷仍会重下整日。
- 进度和日志：计划分片数是「代码数 × 窗口数」；卡片多一行「代码清单」；任务名写「单表历史回刷 · 表（仅 A、B）」，超过 3 个写「等 N 个代码」；`job.started` 的 `detail.codes` 是完整清单。停止或中断后 message 多一句「续跑时填同一代码清单」，用同一日期和同一清单再提交就跳过已完成分片。
- 测试见 `tests/test_backfill_code_list.py`。

## 经验

这里记录项目中出现过的问题，以及下次遇到同类问题时的处理顺序。

### 排查

- 先看工作台「运行日志」（`GET /ops/logs`）和失败分片的 message，再读代码。报错只写业务键的值和列名，足够定位到分片，不用登录服务器。
- 开发机复现不了的上游错误，不按猜测改：先让报错带上能区分层次的诊断，再加一条能绕开可疑层的回退路径，部署后从运行日志读诊断。先例是货币网 421（#56，见「采集行为」2026-12-12 复查）：开发机各种 Host、SNI、连接复用都是 200，所以 421 来自生产机和源站之间（环境变量代理或 IPv6 前端）；报错写出对端 IP、`Server`、`Via` 和是否经代理，第 2、3 次改走不读代理的 IPv4 直连。
- Tushare 文档页「文档不存在」时，按 Web Archive 存档核对输入参数和输出列，在本文件写明存档日期（`ccass_hold` 295、`ccass_hold_detail` 274、`ggt_top10` 49）。拆分维度和业务键只能用接口真有的参数和列。
- 工作台显示的失败可能早于修复上线：先看那次运行的时间和运行日志事件的 `code_version`（部署的 main 提交前 12 位），再和修复 PR 的合并时间比。按交易日触发的表周末和假日不跑，「上次启动」会一直停在上个交易日的结果。先例：`ccass_hold_detail`「来源记录缺少业务键 col_participant_id」最后一次是 2026-12-12（周六）11:54（UTC+8），版本 `a5f0d14e9656`，早于 #55 合并（16:45）；19:21 起部署的 `132c04b470eb` 里这条报错一次也没有。这张表按 `hk_tradecal` 在次日 09:30 触发，所以下一次定时运行是 12-15（周二），等不及就点这一行的「立即更新」。
- 先判断是上游脏数据还是真实数据，再定处理方式：`ccass_hold` 同键数量不同是上游把两只证券放到了一个代码下；`ccass_hold_detail` 空参与者编号是港交所规则里的投资者户口持有人，是真实持股。查不清就写进 `internal/` 报告问用户，不要猜一个处理办法上线。

### 业务键冲突和缺键

都在 `ingest._validated_rows`，按下表从上往下判断。两个开关都是逐表在 profile 顶层打开，新表要开先问用户。

| 现象 | 处理 | 先例 |
| --- | --- | --- |
| 同键只差名称写法 | 规范化（NFKC、空白、取字符序较小者）后确定性合并，记 INFO | `ccass_hold`（`_merge_ccass_names`） |
| 同键数量列不同，接口没有能区分两行的列 | `drop_conflicting_keys: true`：该键当天几行都不入库，同分片其余照常，记 WARN `data.key_conflict_dropped`（`detail.rows` 带原始值）。不挑一行留下，留哪行都是猜 | `ccass_hold`（`ETF67.HK` 7 天、`300302.SZ` 20260630） |
| 键字段为空，但行是真实数据 | `key_fallbacks`：用另一列合成键，前缀不可能和真实值撞（`IP:`），合成前统一写法；原列保留原文；每分片记 INFO `data.key_fallback_filled` | `ccass_hold_detail` 投资者户口持有人 |
| 键和兜底列都空 | 丢这一行，记 WARN `data.unidentified_row_dropped`，分片 message 写丢了几行 | 同上 |
| 其他 | 整片失败，报错只写键值和不同的列名 | 所有表默认 |

- 丢弃或合成都不改已入库的行，分片记完成后也不再重采；上游以后修正不会自动补。
- 触顶核验时，被丢掉的键要从「必须在子分片重现」的样本里去掉（`expected_keys`、`expected_rows`），否则那一天永远 partial。
- 检查点 message 有语义：触顶核验通过的日子必须保持「分页完整性已核验」（`_completed_partition` 靠它认完成），别的说明写进运行日志和任务 message。
- 上游依赖表丢掉的键，下游按名录补采时仍可能失败（`ccass_hold_detail` 触顶样本里出现被丢的代码按「名录外」失败），这是预期，写进上线说明。

### 触顶分页

一天的数据超过 `row_limit` 时按这个顺序选（详见「采集行为」各表）：

1. 整日请求一次，没触顶就完成。
2. 触顶后只有核验过的接口才用 `offset`/`limit` 续页（`cap_preset: "verified_code_split"`）。上游行序随 `limit` 变时，用和续页同页长的整页探测（`capped_pagination_full_page_probe`，`dc_hot`），不用 2 行探针。
3. 续页不可用或核验不过，按「能证明覆盖全部代码」的当日名录逐代码拆：`dc_concept` → `dc_concept_cons`、`ccass_hold` → `ccass_hold_detail`（`date_cap_code_source`）。名录当天没 complete、为空，或触顶样本里有名录外代码，整天失败；子分片自己也触顶，那个子分片失败。工作台的按表任务和单表回刷会自动先跑名录表。
4. 没有能证明覆盖的名录，只按样本里出现过的代码补（`cap_observed_dimensions`），当天保持 partial 并写明原因，不当作完成。
5. 按全名录（`stock_basic`、`hk_basic` 等）逐代码拆每天要几千到上万次请求，先问用户。

改之前先估请求量和耗时写进本文件（例如 `ccass_hold_detail` 触顶日约 5000–6000 次、约 20 分钟一天）。分片 id 不变时，修复上线后在工作台用同一日期范围回刷就会重试失败的日子，已完成的跳过。

### 外部源的历史上限

接新源前先测上游能回查多远、单次能取多少，写进 profile（`history_start`、`history_lookback_days`）和 [datasets.md](datasets.md)。查不到历史的数据不要拿来算长窗口分位。

| 数据 | 上限 | 怎么处理的 |
| --- | --- | --- |
| DR007 加权平均（货币网质押式回购日报） | 只能查最近两周 | 没采；看板用 `cn_repo_fixing` 的 `FDR007`（FDR 2017-05-31 起） |
| 新浪 7×24 快讯 | 只能从最新往前翻，最多 100 页 | `sina_flash_news` 历史只回补最近 45 天 |
| 新浪布伦特 `OIL` | 2016-12-13 起（比特币 2013 年起） | `global_asset_daily` 的 `history_start` 仍是 2015-01-01，布伦特更早的窗口为空 |
| 货币网个券估值 | 约 3 个月；每天只取第 1 页 1000 只（全量约 4.6 万） | `cn_cfets_valuation` 不逐年回补；翻页取全量先问用户 |
| 东财概念 `dc_concept`、`dc_concept_cons` | 2026-02-03 起 | 探测起点就是这天 |
| iShares IAU、SLV，SPY、QQQ 成分 | 只有当天快照 | 从修复后首次采集起累积 |
| LME 月度库存工作簿 | 2025-12 缺 | 跳过并写警告 |

### 主指标切换与历史回刷

2026-12-15，申万一级行业榜从个股 PE-TTM 中位数切换到整体法 PE-TTM。估值日为 2026-12-14，旧中位数仍有值，但看板读不到新指标的有效样本数，31 个行业全部显示「当日指标待重算」，入榜数降到 0/31。当时 `/api/status` 没有同步报错。表的最新日期和同步状态都无法证明新指标已经可用。

以后按以下顺序切换。这是后续开发和验收要求，当前版本尚未实现整榜回退。

1. **先保留旧榜。** 上线前记录旧榜的估值日、统计窗口、入榜数和代表性读数。让新旧算法可以并行计算、独立切换。回刷期间整榜沿用旧口径，标明实际算法和数据日期，可提示「新指标重算中」。不能把中位数标成整体法，也不能按行业拼用两种口径。
2. **先补数据，再切展示。** 在运营工作台核实上游覆盖，再回刷派生表。以申万行业为例，先核对 `index_member_all` 和 `daily_basic`，再重算 `industry_peer_valuation`。核实看板账号能读取新增字段。即使最新日期和总行数没变，也要验证看板已重读修订区间。
3. **按窗口验收。** 对照 `/api/industry` 和实际页面，核对同一估值日的行业名单、有效家数、历史起止日、有效天数、分位及未入榜原因。分别检查近 5 年、近 10 年和全部历史。申万行业分位至少需要 244 个有效交易日。区分样本数为空（待重算）与为 0（当日无有效样本）。确认没有迁移造成的缺口后，才将同一榜单整体切换。允许有明确原因的个别行业不入榜。
4. **验证失败时的展示。** 回归测试覆盖旧库升级后尚未回刷、只回刷部分日期或行业、新字段未授权、缓存仍旧、回刷完成及切换后异常。若入榜数意外归零或明显下降，暂停切换或恢复上一个可用版本。旧榜也不可用时，明确说明原因和数据日期，不能让用户误以为所有行业都不符合排名条件。

### 行情看板缓存

- 回刷补进的数据要靠三条路径进缓存：尾部（`max_date` 前进时回看 10 天）、头部（`_fill_head`，缓存第一天比起点晚一个月以上）、中间空洞（`_fill_gaps`，相邻两天隔 31 天以上）。看板首次拉取时回刷还没跑完，就会留下空洞（2026-12-12 黄金缺 2021–2025）。新加同步逻辑时三条都要考虑。
- 缓存长度按卡片需要逐条序列定（2026-12-14 起，替代 #67 的统一 5 年）：要全历史分位的序列保留整张表，窗口短的序列只留窗口。缓存比窗口短时，回刷进来的历史也进不了分位，所以加新卡片先定窗口，再看缓存够不够。卡片写实际窗口（`window_label`），不能写死年份；`FINANCEDB_DASHBOARD_HISTORY_START` 只是应急开关。
- 生产公开 API 对长区间查询会 503（5 秒查询等待），先整段读一次，失败再按 366 天分窗，仍失败就对半切到 7 天（`_fetch_range`）。每天行数很多、又只能按代码过滤的表（`yc_cb`）给 `window_days`，直接按小窗读；366 天一窗在生产上对 `yc_cb` 仍然超时（2026-12-14）。
- 任何后台补齐都要：失败也记探测时间并退避（24 小时），失败原因存在不会被成功路径清掉的列（`head_error`、`gap_error`），在 `/api/status` 能看到。#65 之前补齐失败不记时间，每 10 分钟重发一次整段查询，错误又被增量同步清掉。
- 缓存问题先修代码让它自愈，不让用户手工删缓存；删整个缓存文件会重拉全部序列，`yc_cb` 很费额度。

### 上线清单

每个 PR 描述都写「部署后」一节。一天合并多个 PR 时，在 Project 存储 `docs/` 汇总成一份上线步骤（先例 `docs/2026-12-12-release-steps.md`），按这个顺序：

1. 部署 main，在部署配置里加新的环境开关（实时表开关默认关，例如 `FINANCEDB_GLOBAL_QUOTE_REALTIME`、`FINANCEDB_SECTOR_FLOW_REALTIME`），一次重启所有受影响的进程。
2. 工作台实时面板手动刷新一次，确认新实时表 complete。
3. 修复类回刷：在「单表历史回刷」里先回上游、再回依赖（例如 `dc_concept` → `dc_concept_cons`），回刷后在「运行日志」按新事件名核对。用户说不要历史的表（`ccass_hold_detail`）不列回刷，只写「可选：按需单表回刷」。
4. 新表回刷：上游表 → 派生表；`index_weight`、`index_daily` 这类贵的表先在工作台核对已入库范围，缺了再回刷，只需要几个代码时填代码清单。
5. 「按表定时增量」里启用新表。
6. 开放站点 `/admin/users` 给对应账号勾选新表（`lingwu`、看板账号），整体替换，保留已勾的表。
7. 看板部署后看 `/api/status`：授权、`min_date`、`max_date`、`first_day`、`gaps`、`head_error`。
8. 涉及主指标变更时，按「主指标切换与历史回刷」核验回刷前后的真实页面和接口结果。在发布说明中写清何时切换、异常时如何恢复旧口径。

每一步都写成工作台或开放站点里的操作，不写终端命令。

### 并行 PR

- 多个 agent 同时改 `ingest.py`、`dashboard.py`、本文件时，从最新 main 开分支，避开同一行（#53、#55 把各自新加的变量挪开）；[datasets.md](datasets.md) 表格行容易冲突，补充说明写在表后。
- 叠放的 PR（#64 → #65 → #67）在描述开头写「叠在 #N 上」，按顺序合并；后合的 PR 合并前先 merge main 并重跑全量测试。
- 文档和代码在同一个 PR 里改。一项改动让旧说法过时（例如看板固定起点 2015、分析期 2021 年起），在同一个 PR 或紧接着的 PR 里删掉，不留两套说法。

## 习惯

每完成一批接入，更新 [datasets.md](datasets.md) 的表清单（含历史起点和增量时间）和 [migration.md](migration.md) 的不迁范围，PR 描述写好「部署后」的工作台和开放站点步骤，等用户明确同意后再合并进 main。改公开站、说明书、`llms.txt`、官网中文时，先按「公开站中文」润色再提交。2026-12-14 起，还没迁进本库的 fin-data 部分不再开新的迁移，见 migration.md。
