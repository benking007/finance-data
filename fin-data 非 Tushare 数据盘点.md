# fin-data 非 Tushare 数据盘点

盘点以 2026-12-05 核对的 `ai-agent-platform/main` 提交 `10300a2` 为基准，覆盖 `fin-data` 内置定时任务、版本化同步、独立开放采集器、按需查询和历史补采，并追踪了 MyBot 的读取入口。本文记录仓库定义的默认节奏和标的范围。线上启停、服务授权、最近成功时间与实际历史覆盖仍待运行态核验。 [盘点版本](https://github.com/benking007/ai-agent-platform/commit/10300a22fd92ac6e7405036cac1cdde62caf8465) · [MyBot 数据代理](https://github.com/benking007/ai-agent-platform/blob/10300a22fd92ac6e7405036cac1cdde62caf8465/services/invstbot/app/proxy.py#L1-L16)

[下载完整 Excel 清单](fin-data%20非%20Tushare%20数据清单.xlsx)

本文和附件中的源码链接需要 `ai-agent-platform` 仓库访问权限。

- **数据清单**共 138 行。90 行有独立上游，其中 72 行定义了定时或批量更新、15 行按需查询、3 行需要单独启用或手动执行。其余包含混合来源及候补路径、外部服务、本地派生、授权导入、历史回填和用于界定范围的条目。
- **开放采集作业**列出独立采集器 11 份清单中的 151 个任务，可按供数关系筛选。其中 39 个有独立上游，13 个使用 Tushare 公告目录和官方原文，8 个产出本地派生数据，91 个由 Tushare 主供。 [独立采集器清单](https://github.com/benking007/ai-agent-platform/blob/10300a22fd92ac6e7405036cac1cdde62caf8465/services/fin_data_runtime/deploy/compose.yaml#L144-L151)
- **宏观序列**展开 60 条核心指标映射，列出来源代码或查询原文、观察频率、单位和加工方式。时间以仓库计划为准，同一数据可能同时由内部任务和开放采集器供应。清单行数以数据项和供数链路计，同源数据可以对应多行。 [宏观序列定义](https://github.com/benking007/ai-agent-platform/blob/10300a22fd92ac6e7405036cac1cdde62caf8465/services/fin_data/core/macro_store.py#L34-L95)

## 主要独立数据

| 领域 | 数据和来源 | 默认采集方式举例 |
| --- | --- | --- |
| 行情与资金流 | 腾讯 A 股、港股、美股和指数即时行情，通达信五档及逐笔，东方财富个股与场内基金资金流、沪深港通资金与机构龙虎榜，同花顺全市场资金流 | 盘口和逐笔按需查询。东方财富开放全市场资金流每分钟尝试刷新，场内基金日资金流每小时刷新。 [行情入口](https://github.com/benking007/ai-agent-platform/blob/10300a22fd92ac6e7405036cac1cdde62caf8465/services/fin_data/routes/realtime_routes.py) · [资金流调度](https://github.com/benking007/ai-agent-platform/blob/10300a22fd92ac6e7405036cac1cdde62caf8465/services/fin_data/config/stock-signals-runtime.json#L6) |
| 题材与情绪 | 开盘啦个股题材、标签及竞价过程，财联社概念归属与板块行情，优品题材，选股通股票池，同花顺人气榜和东方财富股吧、基金吧舆情输入 | 开盘啦工作日盘后每 6 分钟分批采集。财联社每日更新概念关系，已观察板块按分钟刷新。股吧帖子用于计算舆情，定时任务主要持久化聚合结果。 [开盘啦调度](https://github.com/benking007/ai-agent-platform/blob/10300a22fd92ac6e7405036cac1cdde62caf8465/services/fin_data/cron/cron_store.py#L239-L289) · [财联社任务](https://github.com/benking007/ai-agent-platform/blob/10300a22fd92ac6e7405036cac1cdde62caf8465/services/fin_data/config/open-market-runtime.json#L2337-L2401) |
| 资讯、研报与公司资料 | 同花顺快讯和机构 EPS 一致预期，东方财富全球快讯、研报目录和原始 PDF，巨潮直采公告，通达信 F10，东方财富银行经营指标 | 同花顺快讯的内部任务每 10 分钟采集，开放任务每 60 秒维护滚动档案。研报、公告、盈利预期和 F10 有工作日轮采任务。 [内部定时任务](https://github.com/benking007/ai-agent-platform/blob/10300a22fd92ac6e7405036cac1cdde62caf8465/services/fin_data/cron/cron_store.py#L252-L341) · [开放研报和快讯任务](https://github.com/benking007/ai-agent-platform/blob/10300a22fd92ac6e7405036cac1cdde62caf8465/services/fin_data/open_products/research_runtime_jobs.json) |
| 基金与证券主档 | 港交所和 Nasdaq Trader 的 ETF 名录，东方财富联接基金与 FOF 持仓，SPY 与 QQQ 官方持仓，同花顺港股股本及现金分红，华证 ESG，上交所融资融券标的名单 | 名录由版本化同步定义维护。基金持仓和华证 ESG 有各自刷新节奏，覆盖以配置标的及上游披露为限。 [ETF 主档同步定义](https://github.com/benking007/ai-agent-platform/blob/10300a22fd92ac6e7405036cac1cdde62caf8465/services/fin_data/jobs/sync_definitions.py#L297-L366) · [港股与两融任务](https://github.com/benking007/ai-agent-platform/blob/10300a22fd92ac6e7405036cac1cdde62caf8465/services/fin_data/config/hk-margin-runtime.json) |
| 宏观、债券与大宗商品 | FRED、问财与境内外官方宏观数据，中债国债及信用收益率曲线，中国货币网汇率中间价与债券估值，EIA 能源，LME 公开库存，CFTC 持仓，金银 ETF 发行商持仓 | 宏观与债券多数按日尝试更新，按各源真实观察期入库。LME 公开工作簿按月发布，计量为每日库存量，逐仓授权文件另有人工导入入口。 [宏观与能源任务](https://github.com/benking007/ai-agent-platform/blob/10300a22fd92ac6e7405036cac1cdde62caf8465/services/fin_data/open_products/remaining_runtime_jobs.json) · [LME 任务](https://github.com/benking007/ai-agent-platform/blob/10300a22fd92ac6e7405036cac1cdde62caf8465/services/fin_data/open_products/chain_runtime_jobs.json#L37) |

## 与 Tushare 离线数据的衔接

- **海外日线按主供和补缺分别核对。** 美股全市场日线由 Tushare 主供，Yahoo 和 Google 是单证券补采路径。港股与港股 ETF 日线可用东方财富、腾讯补缺。Stooq 归档用于人工导入。独立即时行情属于另外的接口。 [美股日线同步](https://github.com/benking007/ai-agent-platform/blob/10300a22fd92ac6e7405036cac1cdde62caf8465/services/fin_data/sync/us_daily.py#L37) · [港股日线回补](https://github.com/benking007/ai-agent-platform/blob/10300a22fd92ac6e7405036cac1cdde62caf8465/services/fin_data/clients/hk_daily_fallback.py#L37)
- **公告分别核对目录和原文。** ASPD 的巨潮直采有独立入口。开放平台的部分公告正文、重大合同、诉讼仲裁、可转债预案及产业链提取，仍依赖 Tushare `anns_d` 发现公告和发行人 PDF。公告索引可覆盖的日期随目录数据而变。 [巨潮直采](https://github.com/benking007/ai-agent-platform/blob/10300a22fd92ac6e7405036cac1cdde62caf8465/services/fin_data/crawl/crawl_aspd_announcements.py#L222) · [公告目录](https://github.com/benking007/ai-agent-platform/blob/10300a22fd92ac6e7405036cac1cdde62caf8465/services/fin_data/core/open_announcement_catalog.py#L49-L93)
- **实时和第三方服务各有调用入口。** 开放平台的深交所 ETF IOPV 实际调用 Tushare `rt_etf_sz_iopv`。iFund 的基金持仓和净值、Resonance 的 ETF 信号、盈米且慢和金十的工具由各自服务提供。外部服务代理及基于本地数据计算的温度、筛选、策略和报告在清单中单独标注。 [ETF IOPV 实现](https://github.com/benking007/ai-agent-platform/blob/10300a22fd92ac6e7405036cac1cdde62caf8465/services/fin_data/open_products/etf_realtime_worker.py#L5-L13) · [外部服务关系](https://github.com/benking007/ai-agent-platform/blob/10300a22fd92ac6e7405036cac1cdde62caf8465/services/fin_data/README.md#L12-L23)
