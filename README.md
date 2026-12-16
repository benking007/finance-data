# 金融数据库

使用 SQLite 本地验证 Tushare 数据回补、增量同步和离线查询。相同的采集程序和查询服务支持 MySQL。实施范围及验收依据见随项目保存的方案评审稿。

跨服务数据依赖见 [fin-data 非 Tushare 数据盘点](fin-data%20非%20Tushare%20数据盘点.md)，内含可按上游和更新方式筛选的数据清单。

## 生产数据只在运营工作台处理

生产上的采集、历史回刷、派生指标计算和增量都在「数据运营」工作台（`/operations`）里做。工作台里能看到进度，可以停止，停止或中断后用同一日期范围再次提交即可从检查点续跑。不要在生产终端运行写业务库的命令，也不要直接调用 `run_ingestion`。

生产部署的 `FINANCEDB_DATABASE_URL` 指向本机私有库，里面只有运营账号、加密凭据和工作台保存的目标库设置。业务库是工作台「目标数据库」里保存的 MySQL，命令行不会代入。命令行的 `init`、`demo`、`ingest`、`import-tick`、`import-fin-data-history`、`migrate`、`build-release` 遇到归工作台管理的库会直接拒绝，提示改去工作台。工作台管理的库指：SQLite 旁有凭据密钥，或者 `operation_state` 里有目标库设置、Token、任务或计划记录。`status` 对这种库只读。命令行只用于本地开发库。

## 运营后台

本地服务启动后，使用同一个站点打开[数据运营](http://127.0.0.1:8765/operations)、[数据目录](http://127.0.0.1:8765/)和 [API 文档](http://127.0.0.1:8765/docs)。首页和 API 文档的导航也提供「数据运营」入口。

在项目根目录运行。依赖 Python 3.11 或更新版本。

```bash
python3.11 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
.venv/bin/python -m financedb serve
```

新站首次启动后打开 [注册](http://127.0.0.1:8765/register)，先创建管理员账号。第一个注册账号自动成为管理员，后续注册为普通账号。管理员登录后可以进入「数据运营」和「用户管理」。

### 任务提交与状态刷新

启动采集、检测或修复后，工作台先显示已受理的任务编号，再刷新进度。页面提示「读取运营状态超时」时，先看上次刷新时间和运行记录。页面只自动重试读取，不会自动重新提交任务。若提交时连接中断，工作台会提示核对运行记录，请先确认该任务是否已启动。

页面可见时，空闲期间约每 10 秒读取一次完整状态，有任务运行时约每 2 秒读取一次进度。任务切换或点击「刷新状态」会重新读取完整状态。一次读取最多等 15 秒，失败后依次等待 2、4、8、16、30 秒再重试，最长等待 30 秒。恢复后自动清除读取错误，任务提交结果单独保留。

「上次刷新」指页面成功读到状态的时间。「统计时间」指数据库行数和日期范围汇总的更新时间。工作台在后台读取汇总，通常缓存 30 秒，任务结束后重新读取。刷新期间保留上次结果，尚无结果时显示「等待统计」。交易日历按目标库、市场和北京时间日期缓存，最多保留 5 分钟。日历尚未读到时，相关表的下次运行时间显示「等待读取日历」。

遇到持续延迟时，可在「运行日志」的系统类事件中查看耗时，单位为毫秒。

| 事件 | 记录条件 | 核对内容 |
| --- | --- | --- |
| `ops.read_slow` | 后台汇总或交易日历读取达到 1 秒 | `source` 区分统计、日历和调度。获取连接的时间 `connect_ms` 包含等待连接、连接检查与建连，`query_ms` 包含执行查询和取数 |
| `ops.state_slow` | 任务管理器读取状态达到 1 秒 | `lock_wait_ms` 是等待任务锁的时间，`build_ms` 是持锁组装状态的时间 |
| `ops.slow_poll` | 成功的状态请求在服务端达到 2 秒，每个接口每分钟最多记录一次 | 分别查看请求分派、鉴权、状态读取和响应编码与调度。总耗时截至生成响应头，不包含下载和页面渲染 |

### 离线采集与完整性检测

在「数据运营」的「Tushare 连接」中输入 Tushare Token。「全库离线」默认回补最近 1 个日历年，截止北京时间昨天。例如在 2026-11-27 开始，任务范围为 2025-11-27 至 2026-11-26。交易日历和当前基础名录作为参考数据同步，目标库中的历史记录继续保留。任务停止、中断或部分完成后，可在同一个目标库按原日期范围续跑。采集器跳过仍符合完整性规则的已完成分片，并补采失败、部分完成和未处理的分片。单独设置滚动窗口的数据表仍适用当前窗口。本地 SQLite 默认使用 `data/finance-v2.sqlite3`。

一个分类的全部数据集完成全库离线后，目标库会记为「已初始化」。后续「全库离线」直接跳过该分类，剩余分类需要的标的名录沿用已核验的本地快照。分类增量和单表历史回刷继续独立运行。升级时，应用会读取当前目标库中已有的全库任务结果，识别期权数据、港股数据、量化因子库、债券专题、宏观经济、外汇数据和现货数据这七类的完成记录。管理员也可在当前目标库点击「标记本批已初始化」直接记录这批确认已完成的分类。

「单表历史回刷」按官方分类列出支持日期查询的历史表。选表后会显示当前目标库中最早和最新的已入库日期。填写开始和结束日期后可运行单表任务。「派生指标」分类可选「整组回刷」，一次回刷全部派生表，早于某张表历史起点的日期按该表起点算。全库离线期间也可启动，两个任务分别显示进度并可各自停止。同时最多运行一个单表回刷任务。确有需要时，采集器会同步标的名录等依赖。以相同日期再次启动可以复用已提交分片。实际可取日期受各数据源的历史范围约束。

「数据完整性检测」位于「实时数据同步」下方。管理员点击「检测近期缺失」后，工作台读取当前目标库和本地交易日历。检测不请求行情源，不改业务数据。任务进度、结果和日志会保存在工作台。

- 日频检查截至北京时间昨天，含昨天共 30 个自然日。看板按具体标的、曲线期限、行业和派生指标的输入核对。其他已初始化且有日频规则的表按各自市场的开市日检查整日缺失。某天只缺一只股票时，整日检查无法识别。
- CPI、PPI、制造业 PMI 和 M2 核对最近 6 个已结束月份。按统计月份判断，连续两期同值也要分别有记录。最新月份没有记录且尚未确认发布时，工作台只提示核对发布时间。已有记录但指标无效时，工作台会列出缺口。黄金 GMT 日期与股票交易日不一致时只作提示，保留原始日期和价格。
- 同一张表、同一日期和同一标的的多项问题合计为一处。按日或按月整批返回的表将缺失字段列在原因中。进度 100% 表示这一轮检查结束，是否缺数以明细为准。
- 点击「修复已检测缺口」后，工作台重新核实本次结果，只处理仍有缺口的项目，并重算受影响的派生值。部分数据源按整日返回。任务结束后自动复检，仍未补齐或新发现的缺口会列在新结果中。停止后重新检测。日常修复不会自动启动历史回刷。
- 「最新入库日期与名录同步」保留单表刷新与名单同步。这里只核对最新日期和快照是否覆盖配置分片，不把这些表数计入上方的缺口数。

#### 行情看板一次性历史修复

在同一面板的「行情看板数据修复 · 一次性」点击「开始修复」。首次执行固定截止到北京时间昨天，按表执行 21 步，最后一步核验数据，共 22 步。任务按目标数据库保存进度，停止或中断后可继续，部分完成时可重试。成功后锁定本次历史任务，近期检测和修复仍然可用。

任务核对近 5 年的组合日线与美元指数、近 45 天的国债及信用曲线、61 个月度观测期、近期行业资金流等数据。指数权重只取沪深 300 和创业板指。从 2015 年起核对交易日及每日指标，再按派生表配置重算指数等权 PE 和申万行业估值。遇到交易日不确定、来源缺报或样本不足时保留提示，不用其他资产替换缺失标的。

如果只缺一期 M2 同比，进度会停在 20/22，剩下两步是货币供应量和最终校验。黄金 GMT 日期未对齐单独列在「仅提示，不影响完成」中。

点击「重试未完成步骤」后，工作台先核对原日期范围内的月度数据，只补采缺少记录或指标无效的月份。定时增量已补齐的月份直接进入校验。补采 M2 同比时，先向 Tushare 查询单月，未取到有效值再依次核对同月区间和历史快照，只写入目标月份。运行日志记录各次复核结果。

如果只缺已确认发布的最近一期 M2 同比，且三种查询都没有该月记录，工作台显示「待上游更新」。等数据源更新后点「复核并补采 M2」即可。请求失败、指标无效或另有缺口时，请查看「未通过校验」和本次运行日志。

上线时需同时更新运营工作台、公开 API 和行情看板。工作台沿用已配置的业务库。公开 API 需能读取该库的修复通知，按现有表和日期字段授权返回修复范围。看板在下一轮同步重读相应区间，默认目录缓存 5 分钟，轮询间隔 10 分钟。工作台完成表示库内任务结束，缓存刷新另看 `/api/status` 中各序列的 `repair_checked_at` 和 `repair_error`。

股票、基金、合约等 19 张当前名录按业务对象同步，包含退市、到期等有用的名录记录。检测以最近一次完整同步时间为依据，上市等业务日期只作参考。预期同步日期按启用的分类计划计算，默认在北京时间 21:30 切换到当天。首次同步可直接点击「同步名录」。

同花顺板块成分（`ths_member`）按板块保留最近一次核验成功的完整名单。同步成功时同时写入新名单和移除已退出的成分。成分数与本地目录（`ths_index.count`）不一致时，立即再取一次该板块名单，两次成分代码完全一致就按实收更新，并在运行日志记 WARN `data.membership_count_mismatch`（带标注数和实收数）。空响应只在目录标注 0 只成分、且连续两次都为空时才清空该板块（WARN `data.membership_empty_confirmed`）。其他空响应、触顶、板块不匹配或两次名单不一致时保留上一批，等待下一次同步。通过「同步最新名单」、分类增量或首次全库离线同步名单。样本试跑仅供核验。[同花顺板块目录](https://tushare.pro/document/2?doc_id=259) · [同花顺成分](https://tushare.pro/document/2?doc_id=261)

日期行情、财报、竞价、ETF 申赎篮子等保留业务历史。通过完整接口取得的基金经理任职、行业成分变更、可转债转股价等记录，也按其业务日期或版本保留。盘中实时接口在数据目录中供查阅。

量化因子库的因子数据（`factor_value`）只回补最近 30 个自然日，截止北京时间昨天。单表回刷按与该窗口的交集执行，目标库原有的更早因子数据继续保留。定时增量沿用两个自然日的窗口，北京时间 19:45 后可以采集当天数据。采集按 `factor_list` 中的股票因子与交易日请求横截面，跳过已确认的休市日。每个开市日每个因子发一次基础请求，触顶后核验续页。[因子数据](https://tushare.pro/document/2?doc_id=490) · [因子列表](https://tushare.pro/document/2?doc_id=486)

启用新版因子增量前，可用现有的 `TUSHARE_TOKEN` 环境变量试取一个股票因子与已收盘的交易日。试取只发一次请求并报告证券数、行数及是否触顶。

```sh
python -m financedb probe-factor-cross-section --factor-name MACD --trade-date 20261201
```

「大模型语料」分类的 10 个数据集已停用采集。全库离线、增量、样本和单表回刷均跳过该分类，已入库记录仍可查询。指数公司公告（`idx_anns`）可回刷滚动近一年数据，指数专题的晚间计划回看当天和前一天公告。[指数公司公告](https://tushare.pro/document/2?doc_id=460)

「目标数据库」默认使用本地 SQLite。选 MySQL 时填写主机、端口、新的空库名称、用户名和密码，并按服务器要求选择 TLS。点击「初始化并使用」后，面板会建好业务表，再将采集和站内查询切换到该库。如果目标库尚未创建，MySQL 账号需要拥有创建该命名数据库的权限。采集进度和定时计划随各自数据库保存。切换目标时请等待正在运行的采集结束。

MySQL 密码默认在服务端加密保存，重启后自动恢复连接。同一套连接参数留空密码即可复用已保存的密码。取消勾选「加密保存密码」并应用配置可清除已保存密码。部署环境中的 `FINANCEDB_MYSQL_PASSWORD` 在启动时优先。MySQL 采集连接池默认常驻 8 条、最多再借 8 条（`FINANCEDB_MYSQL_POOL_SIZE`、`FINANCEDB_MYSQL_MAX_OVERFLOW`）；任务历史、计划和运行状态另用一个 2 条连接的小池（`FINANCEDB_MYSQL_CONTROL_POOL_SIZE`），不和采集抢连接。每个进程按这两个池之和占用 MySQL 连接，默认最多 18 条。采集池小于「任务上限 × 增量分类并发 + 4」时，运营站启动时在运行日志记一条 WARN `config.pool_undersized`。加密密钥位于本地 SQLite 文件旁的 `<数据库文件>.credentials.key`，权限为 `0600`。容器部署时需将本地 SQLite 文件及该密钥放在持久化卷中。

「按表定时增量」可以按分类或表名查找数据表，逐表启停、设定北京时间或恢复默认时间。每张表显示下次运行、分片进度和最近进展时间，也可以立即更新。分类面板用于手动启动和查看批次进度。同一表的增量任务依次执行，独立慢任务可以并行。同批到期的表可共享一次依赖同步，停止批次会停止该批剩余工作。旧计划迁移保留启用范围和自定义时刻，原分类默认时刻由各表的推荐时刻接管。新加入的表预填默认时间，由管理员启用。

美股日线默认北京时间 09:30，查询已发布的上一美股交易日，同时同步所需名录和日历。美股财报每日默认 07:00，按原有股票池回看最近 120 天报告期。已启用的旧版周六回查继续回看 430 天，覆盖同一表周六的日常窗口，表级关闭同时关闭该表的周度回查。[美股日线](https://tushare.pro/document/2?doc_id=254) · [美股资产负债表](https://tushare.pro/document/2?doc_id=395)

有已核对的发布时间时，默认时刻包含发布缓冲，并用于限制过早的自定义时间。例如 A 股日线 16:15、港股日线及复权数据 19:15、量化因子数据 19:45、同花顺和东方财富热榜 22:40。融资融券会等到次日 09:15 后采集，周五数据覆盖周一上午的延后发布。上游发布时间不明确的接口使用北京时间 21:30 默认轮询。[A 股日线](https://tushare.pro/document/2?doc_id=27) · [港股日线](https://tushare.pro/document/2?doc_id=192) · [因子库](https://tushare.pro/document/2?doc_id=490) · [热榜](https://tushare.pro/document/2?doc_id=321) · [融资融券交易汇总](https://tushare.pro/document/2?doc_id=58)

日维度数据按对应市场和数据日期核对本地交易日历，已确认休市的交易日跳过。A 股和指数周线、月线分别在周五、自然月末北京时间 21:30 后采集已结束的周期。同周期复用已完成分片。财报、公告等历史数据按各表的滚动窗口回看。当前名录和名单使用完整快照，计划时刻之前取得的快照会在到期后重新同步。自动计划遇到失败或部分完成后，间隔 30 分钟重试一次。[A 股周线](https://tushare.pro/document/2?doc_id=144) · [A 股月线](https://tushare.pro/document/2?doc_id=145) · [指数数据更新频率](https://tushare.pro/document/1?doc_id=108)

量化因子和美股日线使用快速增量通道，其余增量计划使用慢速通道。勾选「记住 Token」可在服务重启后继续执行计划，也可通过部署环境注入 `TUSHARE_TOKEN`。采集由单个应用进程负责，上游请求通过官方 HTTPS 接口发出。

「数据走查」和「代码迁移」已从工作台移除。历史日志按原有期限保留。日常排查缺数请使用「数据完整性检测」。

工作台同一时间最多运行 2 个采集任务（全库离线、单表回刷、分类和按表增量、单表刷新、完整性检测和修复都算），超出的任务显示「排队中」，按提交顺序启动，排队时也可以停止。`FINANCEDB_MAX_CONCURRENT_JOBS` 可设为 1 至 16。实时刷新不占名额。

管理员可点击数据运营页右上角「参数配置」查看和修改任务上限、增量和回刷的分类并发与取数并发、宽表门槛和名额、Tushare 每接口限速以及连接池。每项显示当前生效值、来源（界面设置、环境变量或默认值）、默认值、范围和说明。生效顺序是界面设置 > 环境变量 > 默认值，界面值保存在本地私有 SQLite 中，「恢复默认」会清除界面值，回到环境变量或默认值。保存后新启动的任务立即使用新值，运行中的任务沿用启动时的值；调大任务上限会立即放行排队中的任务。连接池和限速标记为「需重启生效」，重启 `serve` 后才会生效。保存时会校验范围，并按本机 CPU、内存和连接池给出风险提示，例如连接池小于「任务上限 × 增量分类并发 + 4」，确认后才会保存。每次修改在运行日志记一条 `config.changed`（类别「参数配置」），写明操作人、旧值和新值。命令行 `ingest` 只读环境变量。

同一张表同一时间只在一个任务里采集，后到的任务等前一个采完再采。表正在全库离线或单表回刷中采集时，增量和其他历史任务直接跳过这张表并标为受阻，消息里写明是哪个任务在采；按表计划会在 30 分钟后重试一次。依赖表（交易日历、名录等）10 分钟内已由其他增量任务采完的，直接沿用，不再重复请求。

每个增量批次默认最多同时执行 6 张表（`FINANCEDB_INGEST_CATEGORY_WORKERS`，1 至 16）。调度器优先分配给当前执行表数较少的分类，同分类中已就绪的表可以并行。全库离线和单表回刷默认最多同时执行 3 张表（`FINANCEDB_HISTORY_CATEGORY_WORKERS`），全库离线每个分类一次执行一张表。同一任务内共用的标的名录等依赖统一调度。

增量任务里每张 Tushare 表默认最多并行发出 4 个请求（`FINANCEDB_INGEST_WORKERS`，1 至 16）；全库离线和单表回刷默认 2 个（`FINANCEDB_HISTORY_WORKERS`）。回刷的两个值不会超过增量的对应值，所以调低 `FINANCEDB_INGEST_*` 会同时压低回刷。官方源和派生指标表在任何任务里最多 2 个请求。宽表（列数 × 单页行数 ≥ 50 万，目前是 `stk_factor_pro`、`cb_factor_pro`、`fund_factor_pro`、`idx_factor_pro`）一次只取一页，而且所有增量任务合计同时只采一张宽表、所有历史任务合计也只采一张，其余宽表排队等。全库离线、单表回刷、手动和定时增量、单表刷新和缺口修复统一按 Tushare 接口计数。同一接口的限额和上游冷却对上述任务同时生效。分片按计划顺序入库，SQLite 写事务按顺序执行，MySQL 可并行写入不同业务表。限制最大分片数的命令行试跑按深度优先顺序逐个请求，以便精确记录尝试范围。

可转债十大持有人 `top10_cb_holders` 的接口预算为每分钟 30 次。上游明确返回分钟频率超限时，该接口等待后自动重试，其他接口可继续采集。[可转债十大持有人接口](https://tushare.pro/document/2?doc_id=459)

采集按接口配置处理单次返回上限。已确认的日期窗口、标的名录或枚举分类用于继续拆分，分页通过相邻页重叠记录核验。遇到上游忽略偏移、重复返回整页或子分片缺少已观察到的记录时，任务会保留待补齐的检查点。基金列表 `fund_basic` 已按场内外和存续状态拆分。如果触及 15,000 行且分页无法核验，保留可验证的基金记录并标记缺口。美股列表 `us_basic` 按官方从第 1 行开始分页，用整行识别上游记录以保留代码复用和多市场挂牌。 [基金列表](https://tushare.pro/document/2?doc_id=19) · [美股列表](https://tushare.pro/document/2?doc_id=252)

ETF 复权因子 `fund_adj` 默认按交易日请求。单日触及 2,000 行时，优先核验分页。分页无法核验时，使用完整基金名录，按每批最多 100 个代码补采。每批两端加入触顶样本中已有数据的基金，检查接口确实处理了多代码请求。已完成的整日检查点和仍可核验的旧单代码分片可继续使用。批量筛选无法验证时，保留触顶样本和待补齐检查点。[基金复权因子接口](https://tushare.pro/document/2?doc_id=199)

DC 热榜 `dc_hot` 按日期、市场、榜单类型和 `is_new` 分片。历史榜单达到 2,000 行时，在原分片范围内尝试核验续页，按 `rank_time` 保留不同时点的榜单记录。接口文档把 `rank_time` 列为输出字段，不能按时点请求。上游的行序随 `limit` 变化，所以续页先用整页探测偏移；续页无法核验时保存触顶样本，并按样本里出现过的代码逐个补采，该日仍记为部分完成。[DC 热榜接口](https://tushare.pro/document/2?doc_id=321)

美股未复权日线 `us_daily` 单日达到接口文档所列的 6,000 行时，使用正式权限支持的分页尝试获取整日行情。如果上游实际返回的首批超过该值，按已观察到的响应大小核验续页。相邻页边界、末页和触顶样本均通过核验后，才标记该日完成。分页无法核验时，保留已知行情和待补齐的检查点，面板显示待核验交易日及原因。[美股未复权行情接口](https://tushare.pro/document/2?doc_id=254) · [Tushare 权限表](https://tushare.pro/document/1?doc_id=290)

同一批 `us_daily` 响应中，股票代码和交易日相同、业务字段有差异的行情会保存在 `dataset_revisions`。业务表和查询 API 每个代码、交易日展示一条行情，优先采用有值字段更多的记录，数量相同时按内容指纹稳定选取。若分页出现完全相同的来源记录，应用会改变页边界重新核验，结果一致后才去重入库并确认完成。普通行情只写业务表。重新运行原历史范围时，继续使用已完成的分片检查点。[美股未复权行情接口](https://tushare.pro/document/2?doc_id=254)

美股复权行情 `us_daily_adj` 按股票代码、交易日和交易所存储。同一批响应中同键异值的业务字段归档到 `dataset_revisions`，业务表优先采用有值字段更多的记录，字段数量相同时按内容指纹稳定选取。单次达到 8,000 行时，用官方 `offset` 和 `limit` 核验续页。若分页核验失败，保留已取到的行情与待补齐检查点。[美股复权行情接口](https://tushare.pro/document/2?doc_id=338)

美股复权因子 `us_adjfactor` 单日达到 15,000 行时，先尝试核验相邻页。续页无法核验时，保留触顶样本，并使用已核验的美股和 ETF 名录补采样本里没出现的代码。已采到的代码和交易所组合照常入库，整日标记为待补齐，因为名录和触顶样本无法证明所有证券及挂牌记录均已覆盖。续跑会重试待补齐的日期并复用已完成的检查点。[美股复权因子](https://tushare.pro/document/2?doc_id=402) · [ETF 名录](https://tushare.pro/document/2?doc_id=504)

上市公司公告 `anns_d` 触及 2,000 行时优先尝试分页，使用相邻页重叠记录和新增记录核验偏移是否生效。不能核验分页时，使用 Tushare A 股名录及沪深交易所补充名录逐个代码补采：补充范围包括上交所在市和退市 B 股、深交所在市 B 股，以及深交所暂停、终止上市证券的原始代码。不能用只覆盖 A 股的 `stock_basic` 证明 B 股公告已经采全。[Tushare 股票名录](https://tushare.pro/document/2?doc_id=25) · [公告接口](https://tushare.pro/document/2?doc_id=176)

补充名录从交易所官方 HTTPS 接口读取，逐页核对页码、总数和唯一代码，全部通过后才保存为当日缓存。服务需要能够访问 `query.sse.com.cn` 和 `www.szse.cn`。缓存保存在当前目标库的 `operation_state`，同一北京时间日期的续跑可复用。遇到暂时性故障时会有限重试。若仍未成功，保存已验证的公告样本，等待冷却后由本次任务后续需要名录的分片再次尝试。错误包含交易所、页码和失败原因。交易所缓存不使用或传递 Tushare Token。[上交所列表](https://www.sse.com.cn/assortment/stock/list/share/) · [深交所列表](https://www.szse.cn/market/product/stock/list/index.html) · [深交所暂停、终止上市](https://www.szse.cn/market/stock/suspend/index.html)

升级后会重新核验旧版仅按 A 股拆分的整日检查点，已完成的股票子分片可继续复用。分页通过，或包含交易所补充名录的所有子分片均完成，才标记整日完整。仍不在完整名录中的代码、单个代码仍触顶、来源忽略股票筛选或子分片缺少已观察记录时，保留数据和 `partial` 检查点。已有历史及最近 1 年采集范围保持不变。

柜台债券报价 `bc_otcqt` 单日达到 2,000 行时，尝试核验续页。无法核验时保存已取得的报价，再按触顶样本里已知的银行和证券代码补采。整日仍保留 `partial` 检查点，等待分页通过核验。[柜台债券报价接口](https://tushare.pro/document/2?doc_id=322)

「数据目录」按官方顺序显示 15 个顶级分类和 274 个子项，支持按名称或接口搜索。237 项启用自动离线采集，其中包含 4 项仍可回补历史的停更接口。公募基金 9 项均已接入。其余条目包括停用离线的历史分钟、大模型语料和股票开户数据（旧），以及实时、Tick 文件交付、SDK 派生及账户操作。上游注明历史起点时按文档回补，未注明时按配置的早期探测下界请求并核对实际覆盖。真实权限和响应仍需用 Tushare 账号验证。

A 股、指数、ETF、期货、期权、港股及申万指数的历史分时和分钟 K 线已停用离线采集。全量和增量采集会跳过这些数据集。接口文档和已入库记录仍可查询，期货 Tick 可单独导入 CSV。

历史起点优先采用上游公布的覆盖日期。交易或产品有明确的推出时间时，采用有出处的探测下界。期权及部分期货接口分别核对各交易所的推出时间。行情分片使用对应市场的交易日历，仅跳过已确认休市的日期，日历缺失和公告类日期仍保留。

大宗交易、中信行业指数、外汇、港股复权因子等支持日期范围的接口，会先核验区间查询能同时返回两个交易日的数据，并用有数据的区间验证实际探测跨度。历史早段按区间探测。空区间写入可续跑的检查点，出现记录或无法确认范围有效时，恢复原来的逐日或小窗口采集。已有完整检查点可复用，普通增量和限制分片数的命令行试跑沿用原分片方式。只有单月或单日筛选的接口仍按上游支持的粒度采集。

基金持仓的异常报告期分片会核验单基金分页或逐日报告期筛选。广期所交易参数触顶时先核验续页，必要时尝试用同日起止日期续页，再结合期货和期权名录按合约补采。如果触顶样本中的合约都能在已核验的广期所名录中找到，只是被上市日期筛选排除，则该日补采会扩大对应名录范围。仍有名录外合约时保留已核验记录，并标为待补采。 [基金持仓](https://tushare.pro/document/2?doc_id=121) · [广州期货交易参数](https://tushare.pro/document/2?doc_id=501)

主营业务构成 `fina_mainbz` 的报告期查询触顶时，会验证分页边界和末尾。按 `period` 续页无法核验时，会用相同日期的 `start_date` 和 `end_date` 再核验。随后可按股票名录、北交所新旧代码对照表和样本里已出现的代码分别补采。若报告期覆盖仍无法确认，分片会保留可验证的记录，并显示报告期、分类和续页失败原因。按原日期范围续跑可复用已完成的子分片。[主营业务构成](https://tushare.pro/document/2?doc_id=81) · [北交所新旧代码对照](https://tushare.pro/document/2?doc_id=375)

开盘啦题材成分 `kpl_concept_cons` 达到 3,000 行时优先核验分页。需要逐证券补采时，合并当日股票历史名录、库内历日曾出现的代码、`stock_basic` 各上市状态和北交所旧代码，并使用来源原代码查询。触顶样本先入库，仍有覆盖缺口的交易日保留待补采状态。旧规则下按单日名录拆分完成的父分片会重新核验，仍有效的子分片和未触顶的日分片可继续复用。[开盘啦题材成分](https://tushare.pro/document/2?doc_id=351) · [北交所新旧代码对照](https://tushare.pro/document/2?doc_id=375)

## 采集速度与诊断

应用默认按 Tushare 最高积分档配置，每个接口在滚动 60 秒内可发出 500 次请求。计数使用实际调用的 `api_name`。多个数据集若调用同一个接口，共用该接口计数。[Tushare 积分频次表](https://tushare.pro/document/2?doc_id=290)

```bash
export FINANCEDB_TUSHARE_ENDPOINT_REQUESTS_PER_MINUTE=500
.venv/bin/python -m financedb serve
```

只设置旧变量 `FINANCEDB_TUSHARE_REQUESTS_PER_MINUTE` 时，沿用其值作为单接口默认上限。旧变量 `FINANCEDB_TUSHARE_HISTORY_REQUESTS_PER_MINUTE` 已停用。修改配置后需要重新启动采集进程。

股票、指数和基金专业版技术因子的接口上限按最高档设为 500 次/分钟。接口自身的较低限额继续生效，例如股票基础信息 50 次/分钟、同花顺板块成分 200 次/分钟，以及指数公司公告 50 次/分钟、滚动 24 小时最多 1,000 次。[股票专业因子](https://tushare.pro/document/2?doc_id=328) · [股票基础信息](https://tushare.pro/document/2?doc_id=25) · [同花顺板块成分](https://tushare.pro/document/2?doc_id=261) · [指数公司公告](https://tushare.pro/document/2?doc_id=460)

管理员登录后可查看同站点 `/ops/state`，每个 `job.datasets` 项的 `metrics` 包括：

| 指标 | 含义 |
| --- | --- |
| `requests`、`response_rows` | 实际上游调用数和响应行数，包含续页、失败请求及重试；响应行数可能包含重复 |
| `scope_requests` | 用于公告代码范围核验的交易所名录请求数，单独于 Tushare 调用数统计 |
| `http_seconds` | 各并发请求的 HTTP 读取和解析耗时之和 |
| `rate_wait_seconds`、`retry_wait_seconds` | 各并发请求的限流检查、等待和重试退避耗时之和 |
| `storage_seconds` | 分片检查、序列化、写库和事务提交的累计时间 |
| `empty_partitions`、`split_partitions` | 本次完成的空分片数、触顶拆分次数 |
| `elapsed_seconds` | 该数据集本次运行的总时间 |

完整全量任务结束后，这些指标随最近全量任务保存。命令行采集的 JSON 结果也包含相同指标。`rate_wait_seconds` 高时核对频次配置；`http_seconds` 高时核对服务器到 Tushare 的延迟及响应体积；`storage_seconds` 高时检查应用到 MySQL 的延迟、磁盘和慢查询。大量空分片需要核对历史探测起点。触及单次上限后的按标的拆分会显著增加请求数，续跑时已有完整分片可跳过。

## 账号与每日额度

用户可在 `/register` 注册、在 `/login` 登录，在「我的账户」查看今日已用额度和剩余额度。每个账号可生成一个有效 API Key。重置后旧密钥立即失效，新密钥在生成时完整显示。API 客户端通过 `X-API-Key` 请求头传递密钥，浏览器登录后可直接使用数据目录和 API 文档。

每个账号默认每日 3,000 次调用，登录会话和 API Key 共用同一个计数。北京时间每天 00:00 开始计算新一天，超额时返回 HTTP 429 和 `Retry-After`。管理员可在「用户管理」调整每个账号的每日额度。账户和额度保存在独立的 `data/accounts.sqlite3`，可用 `FINANCEDB_ACCOUNTS_PATH` 指定持久化路径。

部署在自有域名时，让服务继续监听 `127.0.0.1:8765`，在服务环境中设置 `FINANCEDB_SITE_ORIGIN=https://finance.example.com`，并用可信 HTTPS 反向代理把同域请求转发到该端口。代理须保留原始 `Host`。初次配置应先通过站点注册管理员，再开放给其他用户。

## 本地开发库与命令行

命令行只用于本地开发库。用 `--database-url` 指向一个单独的开发库，不要指向生产私有库、生产 MySQL，或本地 `serve` 已经在用的库。这些库里有工作台记录，写入命令会被拒绝。

演示库是独立的 SQLite 文件，包含生成的行情和统计样本。

```bash
.venv/bin/python -m financedb --database-url sqlite:///data/demo.sqlite3 demo
.venv/bin/python -m financedb --database-url sqlite:///data/demo.sqlite3 serve --port 8766
```

在开发库上试采集时，在安全环境变量中注入 `TUSHARE_TOKEN`。目录、状态和 Tick 导入无需该 Token。

```bash
export FINANCEDB_DATABASE_URL=sqlite:///data/dev.sqlite3
.venv/bin/python -m financedb catalog
.venv/bin/python -m financedb status
.venv/bin/python -m financedb ingest sample --dataset stock_basic --dataset daily
.venv/bin/python -m financedb ingest history
.venv/bin/python -m financedb ingest history --dataset daily --start 2025-01-01 --end 2025-12-31
.venv/bin/python -m financedb ingest incremental --dataset daily
.venv/bin/python -m financedb import-tick /path/to/authorized-tick.csv
```

## 业务表结构

SQLite 和 MySQL 为 256 个可落库的数据集建立独立实体表，表名与数据集 ID 相同，例如 `daily`、`fund_nav` 和 `income`。普通接口与 VIP 接口接入同一数据集时共用实体表，例如 `income_vip` 写入 `income`。网站数据目录的详情可查看对应的业务表名。

业务字段是可在 SQL 中直接检索的列，按数据集配置索引。采集、查询和发布使用这些列，财报等保留已观测到的修订。上市公司公告以 URL、股票代码和公告日期作为业务键。同一键的标题、名称或发布时间等差异完整保存在 `dataset_revisions`，业务表按 `rec_time` 选择发布时间较晚的记录，同时间的差异按内容指纹稳定选取。缺少发布时间时使用公告日期，无法解析的发布时间保留失败检查点。MySQL 的普通小数字段使用 `DECIMAL`，SQLite 使用精确十进制文本，API 返回规范化的十进制字符串。若非空字段无法按其 SQL 类型准确落库，系统记录失败分片以便核对和重试。

`factor_value.factor_value` 在 SQLite 和 MySQL 中均以精确十进制文本保存，支持科学计数法。上游显式缺失或非有限的因子值保存为 SQL `NULL`。ETF 集合竞价仍请求 `float_share` 和 `turnover_rate`。上游省略这两列时，新记录中的对应值为空，已有记录中的对应字段保留原值。上游明确返回的 `null` 照常保存。

沪深 ETF 申赎清单明细保留同一 ETF 和交易日下内容不同的披露记录，全部业务字段相同的行合并。触顶拆分会核验上游样本中的每条可识别记录，失败分片可按原检查点续跑。[沪市申赎清单明细](https://tushare.pro/document/2?doc_id=535) · [深市申赎清单明细](https://tushare.pro/document/2?doc_id=536)

业务表按数据目录的字段清单建表。采集按已配置的业务键写入。有些接口没有稳定的业务键，这些接口按业务字段值去重。Tick 的文件摘要和行范围记录在导入检查点中，Tick 表保留内容相同的原始记录。API 的日期筛选、标的筛选和分页均基于业务字段。

从结构版本 2 升级时，先停止采集和服务并备份数据库，再对开发库运行 `.venv/bin/python -m financedb init`，也可运行 `.venv/bin/alembic upgrade head`。务必为命令显式指定开发库连接。工作台管理的生产库会拒绝命令行升级，工作台还没有结构升级入口，需要升级时先和负责人确认做法。升级逐表核对业务字段并删除旧系统列，其中期货 Tick 表还会删除文件摘要和原始行号。这会保留业务记录、已有修订和采集检查点。同一数据库完成升级后再启动服务。部署独立发布库时，可升级该库或重新生成发布快照。升级前生成的 API 分页游标需要从第一页重新获取。

```sql
SELECT ts_code, trade_date, close
FROM daily
WHERE ts_code = '000001.SZ'
ORDER BY trade_date DESC
LIMIT 20;
```

其余 5 张管理表记录结构版本、行数与覆盖、修订、分片检查点和任务状态。从旧共表版本切换时，请选择新空库初始化并重新采集。旧版结构不支持直接升级。

## MySQL

生产 MySQL 在工作台「目标数据库」中连接和初始化。命令行只可管理本地开发用的 MySQL：将 `FINANCEDB_DATABASE_URL` 置为 `mysql+pymysql://USER:PASSWORD@HOST:3306/DATABASE?charset=utf8mb4`，运行 `.venv/bin/python -m financedb init` 或 `.venv/bin/alembic upgrade head`。命令行使用自己的连接参数，网页中保存的目标库设置不会代入；连到有工作台记录的库时会拒绝写入。旧库升级需要 `ALTER` 和相关建表权限，MySQL 会逐表执行 DDL，若中断可使用同一连接续跑。业务表需允许无显式主键，服务器的强制主键或自动隐形主键配置会阻止升级。SQLite 和 MySQL 使用相同逻辑表、字段映射和 API。

开发用 MySQL 的 `factor_value.factor_value` 为 `DECIMAL` 时，停止采集和服务后，用该连接执行一次 `financedb init`。此操作将该列改为 `LONGTEXT`，保留业务行和采集检查点。启动新版服务后，在原库上继续采集。SQLite 已使用文本列，可直接续跑。

开发库升级后处理当日集合竞价前，用该库连接运行 `financedb init`。该命令将 `stk_auction.price` 从整数扩展为精确小数，保留已有数据和检查点。服务重启后，按原日期范围续跑可补齐失败分片。[Tushare 集合竞价样例](https://tushare.pro/document/2?doc_id=369)

在开发环境中，支持分表的同版本数据库之间复制时，将 `FINANCEDB_TARGET_DATABASE_URL` 指向空库，保持 `FINANCEDB_DATABASE_URL` 指向源库，运行 `.venv/bin/python -m financedb migrate`。复制读取一致性快照，核对行数和表摘要。切换时暂停采集并执行最后一次复制，核对后修改查询和采集的连接配置。复制失败可指向新的空库重跑。

## 对外 API、官网与在线说明书

公开服务使用三个独立入口。用户在官网注册并登录，在「我的账户」生成、重置或撤销 API Key，并查看今日已用和剩余额度。API 通过 `X-API-Key` 请求头鉴权，直接查询现有业务库。在线说明书提供字段字典、合成示例和 OpenAPI 文件。详细设计见 [产品实现说明书](金融数据库对外%20API%20产品实现说明书.md)。

### 配置业务库和账号库

将 API 的 `FINANCEDB_DATABASE_URL` 指向现有采集库。也可在 `serve-public` 前通过全局选项 `--database-url` 传入连接。生产建议使用独立 MySQL 账号，只授予业务表及 `dataset_counts`、`schema_versions` 的 SELECT 权限。官网与 API 运行在同一主机，使用相同的 `FINANCEDB_PUBLIC_ACCOUNTS_PATH` 绝对路径，默认 `data/public-accounts.sqlite3`。将该文件所在目录放在持久化卷中。说明书只需要站点地址。

```sh
export FINANCEDB_DATABASE_URL='mysql+pymysql://USER:PASSWORD@HOST:3306/DATABASE?charset=utf8mb4'
export FINANCEDB_PUBLIC_ACCOUNTS_PATH='/var/lib/financedb/public-accounts.sqlite3'
```

公开注册创建普通账户。开放站点管理员进入官网「管理用户」后，查看各用户的今日用量，调整每日额度和可访问的数据集。普通账户默认每天 3,000 次，额度在北京时间 00:00 重置。API 默认每账户每分钟最多 120 次，可用 `FINANCEDB_ACCOUNT_REQUESTS_PER_MINUTE` 调整。

### 数据集授权

公开 API 按用户名白名单开放离线业务表，默认拒绝。没有授权的账户在 `GET /v1/datasets` 看到空目录；读取 `GET /v1/datasets/{id}`、`/rows` 或 `?format=csv` 时返回 HTTP 403，`error_code` 为 `dataset_forbidden`。未登记的数据集仍返回 404。授权保存在公开网站账号库（`FINANCEDB_PUBLIC_ACCOUNTS_PATH`）的 `account_dataset_grants` 表，和业务库是 SQLite 还是 MySQL 无关，修改后下一次请求即生效，不需要重启。`GET /v1/realtime` 的 Tushare 实时表不看这份白名单，仍只按 `FINANCEDB_REALTIME_PUBLISHED_DATASETS` 开放；`rt_precious`、`gold_cross_spread`、`rt_global_idx`、`rt_us_k` 只对已授权账户开放。

升级后，账号库在服务首次打开时自动补建 `account_dataset_grants`，已有账户没有任何授权，原来能读的 API Key 会收到 403，直到管理员授权。官网管理员也一样需要授权。旧版程序无法打开已补表的账号库，回退前请先备份。

授权在官网的「管理用户」（`/admin/users`，生产为 `https://open-api.invstbot.com/admin/users`）里按用户管理。官网管理员在用户行的「数据集授权」列点「管理」，按分类勾选或全选数据集（包括按用户授权的实时表 `rt_precious`、`gold_cross_spread`、`rt_global_idx`、`rt_us_k`），点「保存授权」。只有官网管理员能查看或修改授权。本地运营站（`financedb serve`）不管理官网用户，也不提供授权界面。

生产授权只在官网「管理用户」里做，不在服务器终端运行 `public-grant`。本地开发账号库可以用 `public-grant` 批量授权：`--dataset` 和 `--category` 可重复，`--all-datasets` 选择全部可读表，`--all-users` 作用于所有已注册账户，`--revoke` 撤销，`--list` 只查看。`public-admin USERNAME` 把开发账号库里的账户提升为官网管理员：

```sh
export FINANCEDB_PUBLIC_ACCOUNTS_PATH=data/dev-public-accounts.sqlite3
.venv/bin/python -m financedb public-admin alice
.venv/bin/python -m financedb public-grant --all-users --category 官方公开数据
.venv/bin/python -m financedb public-grant alice bob --dataset daily --dataset fund_nav
.venv/bin/python -m financedb public-grant alice --all-datasets
.venv/bin/python -m financedb public-grant bob --dataset fund_nav --revoke
.venv/bin/python -m financedb public-grant alice --list
```

新注册的账户默认无授权，由官网管理员按用户勾选。

在公开 API 服务的环境配置中设置 `FINANCEDB_UNLIMITED_MINUTE_USERS`，可为指定账号取消分钟上限。多个用户名用逗号分隔，匹配时忽略大小写和首尾空格。留空时所有账号均使用默认分钟上限。名单内账号仍按原有每日额度计数，每个账号同时最多处理 8 个请求。修改后重启公开 API 服务即可生效。

### 本地启动与生产接入

将以下三条启动命令分别放在独立终端。`--preview` 允许本机环回 HTTP。官网、文档和 API 的默认端口分别为 8770、8771、8772。本地预览可将 API 的连接指向用 `financedb demo` 生成的 SQLite 演示库。

```sh
.venv/bin/python -m financedb serve-public website --preview
.venv/bin/python -m financedb serve-public docs --preview
.venv/bin/python -m financedb serve-public api --preview
```

生产使用 `FINANCEDB_PUBLIC_WEBSITE_URL`、`FINANCEDB_PUBLIC_DOCS_URL` 和 `FINANCEDB_PUBLIC_API_URL` 指定三套 HTTPS 源地址，启动时省略 `--preview`。服务绑定环回接口，由同机反向代理对外监听。代理启用 TLS，关闭业务响应缓存，设置请求速率、连接及请求体大小限制。转发时保留 `Host`，覆盖 `X-Forwarded-Proto` 为 `https`，并妥善设置 `X-Forwarded-For`。代理和应用日志应屏蔽 `X-API-Key`、登录 Cookie 和账户响应内容。 [Nginx TLS 配置](https://nginx.org/en/docs/http/ngx_http_ssl_module.html#ssl_protocols)

### 行情看板子站点

`serve-public dashboard` 是独立的行情看板，默认端口 8773。全球市场页可见时，浏览器每秒尝试直连腾讯行情（A 股三指数、纳斯达克综合、标普500）和黄金价格网 `jin.js`（伦敦金、ICE 布伦特）。源数据更新可能慢于页面请求。比特币美元指数、中证全债和组合只展示日线。原 `/api/live` 兼容端点保留，页面不再调用。

看板服务不连接业务库，经公开 API 读历史、指标、资讯和板块资金流，离线序列缓存在本地 SQLite。生产用 `FINANCEDB_PUBLIC_DASHBOARD_URL`、`FINANCEDB_PUBLIC_API_URL` 指定两个 HTTPS 源地址，`FINANCEDB_DASHBOARD_API_KEY` 设为专用账号的密钥，仅在服务端使用。专用账号的数据集授权和每日额度由官网管理员在「管理用户」里设置。Nginx、systemd 和环境文件示例在 `deploy/dashboard/`，所需数据集和部署步骤见 `.cursor/skills/finance-data/SKILL.md`「行情看板」。

```sh
FINANCEDB_DASHBOARD_API_KEY=<本地预览账号的 API Key> .venv/bin/python -m financedb serve-public dashboard --preview
```

#### 看板日期和刷新

宏观页显示最近一次服务端同步时间，各卡分别标出数据日期或统计月份。切回宏观页、恢复窗口以及页面可见期间每 10 分钟都会重新获取读数。请求失败时保留上次成功的页面并提示。国债、期限利差和信用利差在全球市场和宏观页共用同一份读数。两条曲线更新不同步时，利差取两者都有数据的最近日期，并列出各自截止日。

新数据日期和修复通知优先同步。宏观序列已到目录最新日期时，服务每 6 小时复核近期数据，月表回看 200 天，日表回看 10 天。同日修订不需要清空缓存。复核失败时保留上次读数，错误见 `/api/status`。

组合固定七项资产。图中以首个真实共同日为 100 对比，缺少组合净值的日期不插值。缺少整项或共同日不足时，页面标出原因，有上次完整结果则同时显示截至日期。授权不足时不展示旧组合。状态接口的 `portfolio` 列出各项日期范围、共同日数量及五只股票指数都有收盘时黄金和全债各自未对齐的日期。黄金保留原始 GMT 标签，日期差异需核实日历和报价可用时点，不直接计作漏采。

#### 金银读数

第五个标签页同时显示伦敦金、伦敦银和上金所 Au(T+D)、Ag(T+D)。点报价卡可查看该品种的日线。选「涨跌对比」后，可切换伦敦美元、上金所延期、上金所现货或离岸人民币折算四种口径。曲线从区间内第一个共同收盘日起算。金银比和内外价差另有独立曲线。图上可滑动或用左右键查看每个观测日。

盘中报价复用隔离的黄金价格网行情页，仅在本页可见时每秒尝试一次。日线、持仓、宏观和历史快讯由 `/api/metals` 提供。首次同步金银专用历史前，服务先发布原有四页的读数。日线刷新失败时，浏览器保留上次读数并提示。看板账号缺少某项授权时，该项显示缺失原因，其他数据仍可查看。

**快讯刷新**　打开「金银读数」会立即请求 `/api/metals/news`，之后每 30 秒检查一次。离开标签或隐藏窗口时暂停，返回时立即检查。「刷新快讯」只更新新闻，保留当前图表和指标选择。页面分别标出新浪频道最新焦点的发布时间、上次成功检查时间和每条消息的发布时间。没有命中新标题时，列表可以保持不变。

看板把[新浪财经 7×24](https://finance.sina.com.cn/7x24/) 最新一页焦点标题与近 7 天归档合并，按编号处理更正，再按标题和链接去重。美联储、地缘和金银各保留最近 3 条。上游超时或被限频时保留上次结果并提示，收到 401 或 403 后隐藏旧快讯。归档仍由工作台原有增量任务维护，看板在行数变化或距上次同步满 10 分钟后复查最近两日，避免漏掉同日更新。金十快讯提供官网入口，未采集或转载金十内容。[金十免费引用服务已停用](https://www.jin10.com/example/jin10.com.html)，站外展示需先确认[授权范围](https://www.jin10.com/about/index.html)。

**部署和用量**　先更新公开 API，再更新看板。两端复用 `sina_flash_news` 读取授权，不需要新表或调整日采集时间。公开 API 的 `GET /v1/datasets/sina_flash_news/latest` 只取焦点第一页，返回最多 100 条标题及时间、编号和可用的原文链接，无正文。每个公开 API 进程共享 20 秒缓存，每次调用仍计入账号额度。每个看板进程在 30 秒内合并多位访客的请求，全天持续访问时约增加 2,880 次公开 API 调用。部署时请连同其他页面的用量核对看板专用账号额度。若只更新看板，快讯将提示刷新失败并显示归档。

**接入检查**　沿用原看板的 `fx_daily`（核对 XAUUSD.FXCM、XAGUSD.FXCM、USDCNH.FXCM）、`usd_index_daily`、`global_asset_daily`、`cn_pmi` 和 `sina_flash_news`。下列 9 张表均已在项目目录中，能否展示取决于实际入库和看板账号的授权。可按 `/api/status` 的 `metalDatasets` 检查授权，按 `series` 中各代码的首末日期检查覆盖。需要新增授权时，请在开放站点「管理用户」保留原有勾选。需要补采时，请在数据运营工作台处理。

| 用途 | 看板账号需读取的数据集 | 核查内容 |
| --- | --- | --- |
| 境内金银 | `sge_daily` | Au(T+D)、Ag(T+D)、Au99.99、Ag99.99 的收盘价，白银请核对单位 |
| 美元政策和实际利率 | `nyfed_reference_rate`、`us_tycr`、`us_trycr` | EFFR 生效日、2 年和 10 年美债名义收益率、10 年实际收益率 |
| 实物持仓和储备 | `issuer_bullion_holding`、`gold_reserves` | GLD 与 SLV 各自披露的吨数、中国官方黄金储备万盎司数。SLV 从实际采集日起累积 |
| 期货持仓 | `cftc_comex_gold`、`cftc_futures_cot` | COMEX 黄金及白银（084691）的非商业净多手数，按报告日排列 |
| 消费背景 | `cn_retail` | 城镇社零当期同比（110232460），1—2 月合并发布。单独的金银珠宝零售额尚未采集 |

**价格口径**　[FXCM 日线](https://tushare.pro/document/2?doc_id=179)保留 GMT 日期，取买价收盘。金银比只取同日美元金价除以银价，不沿用前值。美元价乘同日 USD/CNH，再除以每金衡盎司 31.1034768 克，得到元/克。[上金所白银合约](https://www.sge.com.cn/h5_cpfw/Ag%28T%2BD%29H5)按元/千克报价，[Tushare 日线](https://tushare.pro/document/2?doc_id=285)和外盘折算的元/克银价需乘 1,000，盘中原价无需换算。价差率取同日 T+D 收盘价相对折算价的涨幅。它受收盘时差、汇率和交易成本影响，不能直接用于判断进口盈亏。

**历史与联动**　日线图最多展示近 5 年，报价卡和金银比小图取最近 60 个有效收盘。分位统计最近 10 年中不高于最新收盘的样本占比，不足 244 个样本时留空。影响因素按披露频率展示，持仓差额不折算为资金流。美元指数、离岸汇率、美债实际利率、2 年美债收益率、[盈亏平衡通胀率](https://fred.stlouisfed.org/series/T10YIE)和布伦特原油分别对比金银美元收益率。联动系数只描述同日期间的变动关系，不用于判断因果或预测涨跌。

#### 宏观十项读数

页面按利率与资金面、汇率、物价和景气分组。利率和利差的变动用基点（bp）表示，资金面使用 FDR007 定盘利率。美元兑离岸人民币上涨表示人民币相对美元贬值。制造业 PMI 对照 50 荣枯线，月度同比指标显示增速比上月变化了多少个百分点。

月度分位沿用近 5 年的有效月份，含两端，最多 61 期。卡片标出起点、所属期和有效期数。缺少上月时显示上次有效值及月份，暂停上月比较。缺月列在 `/api/macro` 对应卡片的 `gaps` 中。另用 `comparison60` 核对含当月的最近 60 个自然月，缺任一期就不计算该对照分位。线上主读数仍取 `pct`。

#### 全球市场读数

沪深 300 与创业板指同时展示等额组合 PE-TTM 和指数整体法 PE-TTM。两条序列各自计算正值的历史分位，分别标出估值日和样本数。主读数优先用等额组合，上证指数继续明确使用沪深 300 代理。展开「计算口径与成分样本」可查看与估值日匹配的成分日期、匹配数和正 PE 家数。可选字段不可读时仍保留估值，不清空历史。

近 3 月与近 12 月分别回看 91 和 365 个自然日，基期取目标日或此前最近收盘。美股指数偏离度采用 732 个收盘价的移动平均。领涨只比较最近日线中收盘日和前收日均相同的资产，至少两项可比、涨幅为正且居首无并列时才显示。领涨单列日期与日涨幅，避免与实时报价混淆。

20 日年化波动率用 21 个有效收盘价计算 20 个简单收益率，样本标准差乘以 √244。发现应有交易日缺报时，保留价格并暂停该期波动率和分位。比特币按自然日核对，黄金、布伦特和中证全债按已有日线计算。授权目录中已有 `trade_cal`、`us_tradecal` 时可用相应市场日历，否则使用同市场股票指数的实收日期交叉核对，无法识别所有同类指数同时缺报的日期。API 的 `assets[].coverage` 说明核对依据与缺口。

全 A 成交额集中度只取能核对的月末交易日。最新完整月缺报时，保留上一个可核实的月份并标明原因。近 20 日均值需要完整的 20 个观测。升级时复用现有看板缓存和已授权字段。先核对两种估值、日期、样本和组合共同日，再切换页面。若新组件不可用，回退该批看板版本即可，无需修改业务库。

#### 申万行业估值与历史回刷

「行业数据读数」按申万一级行业整体法 PE-TTM 的历史分位排名，默认近 10 年，可切换近 5 年和全部历史。PE-TTM 中位数和整体法 PB 各算各的分位。交易日以行业表的最新数据日为准。每个指标的分位等于所选窗口内不高于当日读数的有效交易日占比，含当日。缺当日值、窗口内有待重算的旧记录或不足 244 个有效交易日时，页面提示原因，缺主指标分位的行业不入榜。

成分按估值日在册的 `index_member_all` 区间匹配 `daily_basic`。用正总市值和正 PE-TTM 对应的同一批股票求总市值合计，再除以各股「总市值 ÷ PE-TTM」的合计。PB 同理，单独选择正 PB 样本。反推的盈利和净资产受上游精度影响。中位数使用全部正 PE-TTM，允许个股总市值缺失。页面区分在册数、当日匹配数和各指标有效家数。

首次升级时按以下顺序处理。

1. 先升级运营工作台。在「目标数据库」确认已连接原业务库。工作台初始化时给 `industry_peer_valuation` 补齐 5 个可空字段，保留旧行。随后启动新版公开 API 和行情看板。若公开 API 先启动，补列后需重新启动以识别新增字段。
2. 在工作台核对 `index_member_all` 的当前及历史成分、`daily_basic` 的日期覆盖，更新缺失输入。到「单表历史回刷」选择「派生指标」下的「申万行业估值分布」，从历史起点回刷至最新交易日。第 2 版分片会重新计算旧日期。ROE 另依赖 `fina_indicator`。
3. 确认看板账号能读取该表的新字段。如果原授权限制了列，请在开放站点「管理用户」核实。检查 `/api/industry` 的 `asOf`、`ranked` 及 `items[].windows`，核对 31 个行业的样本和未入榜原因。已缓存的旧记录会在历史回刷后自动复查。

接口中 `windows` 分为 `5y`、`10y`、`all`，各含 `pe`、`median`、`pb`。其中 `count` 是当日该指标的有效家数，`days` 是有效交易日数。行业一级字段 `pe`、`pct`、`start` 和 `window` 现在对应默认窗口的整体 PE-TTM。原中位数读数请取 `windows.all.median`。

### 在其他机器调用 API

在官网生成 API Key，完整值在生成时显示一次。将密钥设置为调用端的 `FINANCEDB_API_KEY` 环境变量。使用以下命令，或在自己的程序里直接发 HTTPS 请求。将示例域名替换为实际的 API 地址。

```sh
printf 'X-API-Key: %s\n' "$FINANCEDB_API_KEY" | curl --fail-with-body -H @- 'https://api.example.com/v1/datasets'
```

每个账号最多有一枚有效密钥。重置或撤销会立即停用旧密钥，每日已用额度继续累积。登录 Cookie 只用于官网账户操作。每个接纳的查询计入调用额度，包括缓存命中。此前使用逐请求签名的程序应在官网创建 API Key，并改用 `X-API-Key` 请求头。

缓存未命中时，API 读取业务库当前可见的数据。JSON 数据页缓存 30 秒，目录和数据集定义缓存 5 分钟。分页期间采集可继续写入，后续页面可能反映新数据。游标有效期为 30 分钟，过期或服务重启后从第一页重新查询。

### 实时行情

实时采集沿用历史采集的目标数据库和 Tushare Token，在同一个 SQLite 或 MySQL 目标库内创建实时表。开市的数据集每 120 秒尝试更新，休市时暂停自动行情请求。数据运营页的「刷新数据」可随时手动执行一轮，并显示各表状态和快照数。每张实时表以 `ts_code` 为唯一键，只保留最新行。分钟表使用 `1MIN` 最新闭合 K 线，按已同步的基础名录批量请求。交易日历缺失时，采集器在可能的交易时段先尝试补齐日历。服务器可用 `FINANCEDB_REALTIME_SYNC=0` 关闭实时同步。

公开 API 的 `GET /v1/realtime` 返回 `FINANCEDB_REALTIME_PUBLISHED_DATASETS` 中已发布的表，不受按用户名的数据集授权影响。`GET /v1/realtime/{dataset_id}?codes=600000.SH,000001.SZ` 一次最多查询 20 个代码。每个代码依次尝试已启用的互联网行情、Tushare 官网实时 API 和平台快照。响应包含 `source`、`source_layer`、`source_time`、`collected_at`、`age_seconds`、`stale` 和 `missing_codes`。平台兜底仍可能返回陈旧值，调用端可用 `stale` 判断。实时查询使用相同的 API Key 和账号额度。

可转债实时日线 `rt_cb_k` 按每小时 1 次上游额度在沪、深交易所之间轮换。运营页会显示等待额度的状态，手动刷新也共用该额度。公开 API 查询该表时依次使用已启用的互联网行情和平台快照。 [Tushare 可转债实时日线](https://tushare.pro/document/2?doc_id=538)

| 公开 API 服务配置 | 用途 |
| --- | --- |
| `FINANCEDB_REALTIME_PUBLISHED_DATASETS` | 获准发布的实时表 ID，逗号分隔，例如 `rt_k,rt_etf_k`。 |
| `FINANCEDB_REALTIME_INTERNET_SOURCES` | 按许可启用 `tencent`。适配器提供可映射的 A 股、ETF、交易所指数、港股及可转债价格字段。 |
| `TUSHARE_TOKEN` | 服务端直取实时行情的 Tushare Token，由生产环境注入。 |
| `FINANCEDB_TENCENT_REALTIME` | 设为 `1` 时，按用户授权的 `rt_us_k` 逐请求直连腾讯行情（每个代码缓存 30 秒）；运营站设同一变量后实时循环刷新 `rt_global_idx`。默认不请求。 |
| `FINANCEDB_REALTIME_DATABASE_URL` | 可选的快照只读连接，留空时沿用公开 API 的业务库连接。账号需有已授权实时表的 `SELECT` 权限。 |

腾讯报价适配器按代码批量请求并校验行情时间。AKShare 提供的腾讯适配器以市场榜单为输入，未纳入按代码查询。Yahoo Finance 的数据说明限制再分发。公开服务按各来源的分发许可启用适配器及数据集。[AKShare 腾讯行情实现](https://raw.githubusercontent.com/akfamily/akshare/main/akshare/stock/quote/stock_zh_a_tx.py) · [Yahoo Finance 数据说明](https://help.yahoo.com/kb/finance/article-exchanges-data-delays-sln2310.html) · [Tushare 数据服务协议](https://tushare.pro/document/1?doc_id=405)

## 旧版发布模式

真实 Tushare 数据的公开展示、查询、下载和下游使用范围以单独许可为准。公开模式只连接独立的发布库。将获授权的数据集和字段写成 JSON 文件，例如 `{"daily":["ts_code","trade_date","close"]}`。在开发环境配置独立的 `FINANCEDB_PUBLISH_DATABASE_URL` 后运行 `.venv/bin/python -m financedb build-release --fields approved-fields.json`，从开发库创建只含这些字段的空发布库快照。工作台管理的库会拒绝命令行生成发布库。

部署时注入以下配置。生产服务使用只读数据库账号，部署于 HTTPS 反向代理之后。

| 配置项 | 用途 |
| --- | --- |
| `FINANCEDB_WEB_MODE=published` | 启用发布模式 |
| `FINANCEDB_PUBLISH_DATABASE_URL` | 独立发布库的只读连接 |
| `FINANCEDB_PUBLISHED_DATASETS` | 允许发布的数据集 ID，逗号分隔 |
| `FINANCEDB_PUBLISHED_FIELDS_JSON` | 与发布库一致的字段授权 JSON |
| `FINANCEDB_ACCOUNTS_PATH` | 账号与每日额度的独立数据库路径，默认 `data/accounts.sqlite3` |
| `FINANCEDB_SITE_ORIGIN` | 通过 HTTPS 反向代理提供服务时填写站点源，例如 `https://finance.example.com` |
| `FINANCEDB_API_KEYS_JSON` | 为已有集成提供的可选静态密钥策略，例如 `{"reader":{"key":"<独立长密钥>","datasets":["daily"],"csv":false,"requests_per_minute":60}}` |

启动 `.venv/bin/python -m financedb serve` 后，以 `X-API-Key` 请求头调用 `GET /v1/datasets`、`GET /v1/datasets/{id}`、`GET /v1/datasets/{id}/rows`。`/docs` 提供分类导航、接口参数、返回字段和请求示例，`/docs/openapi` 提供 Swagger UI，原始描述在 `/openapi.json`。发布模式也支持注册、登录、用户管理和每日额度。发布端只提供发布库授权的字段和数据集，采集运营后台随本地管理模式部署。定期生成新的发布快照并切换连接可更新对外数据。
