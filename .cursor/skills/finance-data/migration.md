# 从 fin-data 导入历史，以及 2026-12-14 起不再迁移的范围

fin-data 在 ai-agent-platform。本库不在运行时依赖它。

「资金与行业轮动」也不从 fin-data 迁移。历史轮动由工作台按交易日成分和行情重算，盘中行业参与度复用本轮 A 股行情，ETF 份额与通达信盘后数据按原有接口采集。

全球黄金储备、美国经济事件日历和美联储发言通过运营工作台采集，不导入 fin-data 历史或附件快照。中国外汇局储备继续读取既有 `gold_reserves`。

汪汪队日内曲线 `etf_tracker_curve` 在运营工作台按交易日实时同步，历史缺口由工作台按区间调用 Tushare `etf_mins` 合成日内曲线，分钟行不入库。无需迁移 fin-data 分钟线，也不把参考快照写入业务表。

## 一次性导入

先把 fin-data 的四张表导出成一个本机 SQLite 文件，表名保持：

- `us_macro_monthly`
- `gold_cot_weekly`
- `open_supplementary_batch`
- `open_supplementary_fact`

目标业务表必须是空的。导入命令只能写本地开发库，碰到工作台管理的库会拒绝（见 SKILL.md「生产数据只在工作台处理」）：

```bash
python -m financedb --database-url sqlite:///data/dev.sqlite3 import-fin-data-history --source fin-data-export.sqlite
```

工作台还没有导入入口，生产上要导入先问用户。导入只写业务行，不写采集检查点。之后的增量在工作台「按表定时增量」里启用，从官方源抓。

不要传入 fin-data 的数据库地址。带 `://` 的参数会被拒绝。

会变换后导入的范围：`cftc_comex_gold`；`eia_weekly_petroleum`（产品 218、219）；`eia_monthly_supply` 里的 `MCRFPUS2`（产品 215）；`cn_retail`、`cn_fai`、`cn_goods_trade`、`cn_dev_inv`、`cn_budget_exp`、`cn_rmb_credit`、`cn_bop_bpm6`、`us_tic_ltn`（产品 192、194、195、198、197、199、201、211）；`cn_cfets_valuation`（产品 298）；`fred_us_series` 里除 `MORTGAGE30US` 以外的序列；`lme_closing_stock`（产品 289，且来源名是 `LME:official-public-closing-stock`）。同一事实取更新的、窗口盖住该日的那一批。`LME:licensed-warehouse-export` 不导入。

不导入：

- `MORTGAGE30US`。`us_macro_monthly` 里的 `mortgage_30y` 已被收成月末，本库要周观察日。
- 致密油八个产区。产品 216 只存加总 `150011054`，拆不回八个产区。
- 产品 220 的库欣现货 `RWTC`。2026-12-14 起不迁，见下文。
- `cn_macro_monthly` 的问财口径。导出文件里可以有这张表，导入程序不读它。2026-12-14 起不迁，见下文。
- `global_metal_etp_holdings` 和 `global_metal_etp_flow`。金银 ETF 持仓改从发行商页面抓。
- 产品 205 的湖北就业与社保事实。`hb_labor_ss` 2026-12-10 起已停用，不从 fin-data 再导入。
- 年度财政、保险资产、外储和货物贸易顺差的 JSON。年度表改从官方稿抓，不从月度表抄。

`fred_us_series` 的同比序列（`AHETPI`、`INDPRO`）只能带上已经算好的同比，源表没有原始水平，`raw_value` 留空。`us_macro_monthly` 的采集起点是 2015-01-01，更早的不在这张源表里。

## 2026-12-14：不再迁移，fin-data 可以整体下线

用户 2026-12-14 决定：还没迁进本库的部分不再迁移，fin-data 可以整体下线。范围以 Project 存储 `docs/fin-data-replacement-20261214.md` 为准。已迁入并在本库采集的表保持原样，采集配置不删，采集逻辑不改。

下线动作在 fin-data / ai-agent-platform 侧由人执行。本仓库的 agent 不关生产任务，不连生产库。

公募基金补差不恢复 `ifund_base_sync`，不迁 `fund_market_snapshot`，也不把 ifund 的业务行导入生产。`fund_premium_daily` 和其后的本地派生只读本库。`financedb/fund_migration.py` 的 `preview_export` 只在离线样本上预览带有 Tushare 或东财来源证据的份额、持仓和拆分，不写库、不生成采集回执。东财新表是新的采集适配器，默认可采集、默认可授权，不进全库离线；用户能不能读仍在开放站点按数据集授予。口径见 [datasets.md](datasets.md) 和 SKILL.md「公募基金补差」。

下面 8 个上游以前写在「还不能下线」里，当时本库没有采集器。现在改为不迁，不再加采集器。

| 上游 | fin-data 侧 | 本库 |
| --- | --- | --- |
| 华证 ESG | 产品 93，`supp_esg_093` | 不迁 |
| BIS 有效汇率 | 产品 212，`supp_bis_212`。本库 `bis_policy_rate` 只是政策利率，描述写明「不是有效汇率」 | 不迁 |
| SIA / WSTS 半导体销售额 | 产品 213，`supp_wsts_213`，来源 `sia` | 不迁 |
| 德国联邦银行 10 年期实际利率 | 产品 214，`supp_bundesbank_214` | 不迁 |
| 库欣 WTI 现货 `RWTC` | 产品 220，`supp_wti_220` | 不迁。`eia_weekly_petroleum` 仍只有 `WCESTUS1`、`WGTSTUS1`、`WPULEUS3` |
| 问财宏观 | `cn_macro_monthly` 的问财口径 | 不迁。导入程序继续不读这张表 |
| OECD CLI | `oecd_cli_us`、`oecd_cli_cn` | 不迁 |
| 中国货币网汇率中间价原文 | 产品 193，`supp_cfets_193` | 不迁。本库只有债券估值 `cn_cfets_valuation`；`fx_midrate` 是 Tushare 表，不是货币网原文 |

题材、情绪、ASPD、策略、快照、简报，以及评估里写明留在 fin-data 的其余任务，同样不迁。这些是 fin-data 自己的任务和产物，不在本库新建表。本库已经在采的同主题表继续采。

- 题材和情绪：`kaipanla_daily`、`ths_flash`、`yp_topic`、`xuangubao_pool`、`eastmoney_org_trade`（含盘后）、`emo_mover_interpret`、`sentiment_popular`、`sentiment_analysis`、`kline_stats`、`hk_kline_stats`
- ASPD：`aspd_research_daily`、`aspd_consensus_daily`、`aspd_announcements_daily`、`aspd_f10_daily`
- 策略：`redk_weekly_buy`、`redk_daily_check`、`redk_friday_close`；系统 crontab 里的行业龙头、选股和早盘指南。模拟盘在 crontab 里是注释占位，同样不迁
- 快照和详情：`fund_market_snapshot`、`a_share_market_preview` / `snapshot` / `evening`、`hk_etf_daily`、`financial_statement_daily`、`bank_indicator_daily`、`feeder_holdings_daily`、`us_sparse_fina_daily`、`us_temperature_daily_snapshot`、`danjuan_pe_refresh`、`ifund_base_sync`、`local_freshness`、`yahoo_cache_preheat`
- 简报和拼盘：`gold_pm_daily`、`gold_pm_freshness`、`gold_daily_brief`、`bond_daily`、`bond_freshness`、`bond_daily_brief`、`fred_macro_daily`、`macro_daily_brief`、`economy_flow_year_snapshot`、`mof_fiscal_yearly`、`insurance_assets_yearly`、`annual_macro_yearly`

健康探针、红 K 短波、OnePage、条件选股也不迁。它们不产生要在本库新建的业务表。

`fred_macro_daily` 里随任务写入的问财宏观和 OECD CLI 已含在上面 8 个上游里，不迁。本库已有的 `fred_us_macro`、`fred_us_series` 继续采，不往这两张表加序列来顶问财或 OECD。年度财政、保险资产、外储、货物贸易顺差仍由本库 `cn_annual_release` 从官方稿采集；fin-data 的年度拼盘任务不迁，也不从 fin-data 的 JSON 再导入。黄金、债券已经迁入的派生表和官方表继续采；fin-data 的黄金日报、债券日报和新鲜度任务不迁。

原先已经写明不迁的项保持不迁：`MORTGAGE30US` 的月末口径、产品 216 致密油加总、`global_metal_etp_holdings`、`global_metal_etp_flow`、`gold_etf_holdings_history`、LME 逐仓授权文件、产品 205（`hb_labor_ss` 已停用）、产品 283 和 285、申万三级和个股行业分位、铂钯和纽约银等其余贵金属、腾讯取不到或不实时的指数、`ggt_monthly`（不用 `ggt_daily` 汇总去顶）、`ccass_hold_detail` 的长历史、基金销售保有、DR007 加权平均、北向分时、网页行情、五档盘口、F10 正文、研报 PDF、组合看板和筛选执行。

盘点稿在仓库根目录的 `fin-data 非 Tushare 数据盘点.md`，对照的是 ai-agent-platform `10300a2`。它只作历史对照，不表示那些上游还要迁。

invstbot 例行任务（ai-agent-platform `58e9272c`）的日频计算已改由本库派生表提供：`tech_snapshot.py` → `equity_tech_indicator`，`metals_snapshot.py` 的金银比和两个分位 → `metal_indicator_daily`，`gold_factors` 六因子 → `gold_factor_daily`（输入改读本库表，不再读 fin-data 的 `panel.csv`），GLD、SLV 吨数变化 → `bullion_holding_change`。fin-data 的 `gold_etf_holdings_history` 不导入。

fin-data 的 `/api/v1/realtime/precious-metals`（`hf_XAU`、`hf_XAG`、`hf_GC`、`gds_AUTD`）、`/api/v1/realtime/sge` 的 `AU9999` 和 `/gold-spread` 的现货、期货价差，已由受限实时表 `rt_precious`（代码 `XAUUSD`、`XAGUSD`、`GC`、`AUTD`、`AU9999`）、`gold_cross_spread` 提供，只给 invstbot。`AUTD` 的 `change_percent` 相对昨收，fin-data 相对开盘价。fin-data 其余贵金属产品（铂 `hf_XPT`、钯 `hf_XPD`、纽约银 `hf_SI`、白银 T+D `gds_AGTD`）、买卖价、`change_from_open`、AU 持仓排名和价差解读文字不迁。

fin-data 的 `/api/v1/realtime/quotes`（腾讯 `qt.gtimg.cn` 原样转发）里，港股、美股指数由受限实时表 `rt_global_idx`（固定 7 个：`HSI`、`HSTECH`、`HSCEI`、`NDX`、`SPX`、`DJI`、`IXIC`）提供，美股个股和 ETF 由 `rt_us_k`（逐请求直连、30 秒缓存）提供，只给 invstbot。A 股、ETF、交易所指数、港股个股本来就在 Tushare 实时表里。别名 `DJIA`、`INDU`、`COMP`、`GSPC`、`INX` 读名单里同一指数的行。不迁的：腾讯取不到的美股指数 `RUT`、`SOX`、`NYA`、`OEX`、`MID`（腾讯 `usMID` 是 ETF）和不实时的 `VIX`（停在 2026-11-30），名单外的其他指数（例如日经、欧洲指数）、腾讯外汇短格式（`whUSDCNY` 只在 `gold_cross_spread` 里当汇率用）、腾讯返回的涨跌额和涨跌幅（调用方用 `close`、`pre_close` 算）、美股市值和市盈率等扩展字段、美股分钟线。

自选和产品详情（Project 存储 `docs/watchlist-detail-reply.md`）这一批：fin-data gold-snapshot 的 `dxy`（`gold_market_extra.py`）→ 派生表 `usd_index_daily`；`/api/v1/tushare/hk/ggt/top10`（港股 dossier 的 `southbound_top10_net`）→ Tushare 表 `ggt_top10`。fin-data 旧 DXY 快照（`gold_pm_daily_snapshot.dxy`）不导入，历史由工作台回刷 `usd_index_daily` 重算。gold-snapshot 的其余列早已有对应表，见回复第 8 项。onepage 的前瞻 PE（fin-data 读同花顺 `aspd/eps-forecast`）可改读派生表 `eps_consensus`，它按 fin-data 自己的 `report_rc` 一致预期方法（`core/open_market_consensus.py`，产品 282、284 的 EPS 和净利润部分）重算，数值和同花顺不同。ASPD 日更任务不迁。产品 283（预期修正）、285（评级分布）不迁。fin-data `/api/v1/composite/industry-valuation`（申万成分股估值分布）可改读派生表 `industry_peer_valuation`（一级、二级）。不迁的：申万三级、个股行业分位和估值标签（客户端用 `daily_basic` 对本表分位自己算）、最便宜和最贵前 5 名单（本表只存最低、最高各一只），以及 onepage `peers.py` 的同业对比明细表（前 10 只的 PE、ROE、毛利率逐只列出，客户端按 `index_member_all` 取成分后读 `daily_basic`、`fina_indicator`）。

升级稿第 6 节点名、并且这次已经加进 Tushare 目录的是 `ggt_daily`、`ggt_monthly`、`ccass_hold`、`ccass_hold_detail`、`dc_concept`、`dc_concept_cons`。其中 `ggt_monthly` 的 Tushare 接口已下线（40101「请指定正确的接口名」），2026-12-09 起停用采集，只保留已入库的月份。fin-data `/api/v1/findata/hk/ggt/monthly` 不迁，不用 `ggt_daily` 汇总去顶。`ccass_hold_detail` 2026-12-10 之前每天都触顶 6000 行失败，一天也没有入库；改成触顶后按当日 `ccass_hold` 的代码逐个补采之后只靠每日增量往前累积：用户 2026-12-13 定不需要历史数据，这张表不进全库离线、不整段回刷（`full_offline_enabled: false`，见 SKILL.md「`ccass_hold_detail` 不进全库离线」），单表回刷只在要某几天时按需跑。所以它只能替代 fin-data 的近期 CCASS 明细。fin-data 的历史明细不迁。2026-12-12 起空参与者编号的投资者户口持有人以 `IP:名称` 入库（#55），对照 fin-data 的机构持股时要先筛掉；`ccass_hold` 丢掉的冲突代码（#53）那几天明细也没有。基金销售保有、北向分时、网页行情、五档盘口、F10 正文、研报 PDF、组合看板、模拟盘和筛选执行不迁，不为它们加采集器。
