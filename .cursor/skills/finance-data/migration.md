# 从 fin-data 导入历史，以及还不能下线的上游

fin-data 在 ai-agent-platform。本库不在运行时依赖它。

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
- 产品 220 的库欣现货 `RWTC`。
- `cn_macro_monthly` 的问财口径。导出文件里可以有这张表，导入程序不读它。
- `global_metal_etp_holdings` 和 `global_metal_etp_flow`。金银 ETF 持仓改从发行商页面抓。
- 产品 205 的湖北就业与社保事实。增量从湖北人社页面抓。
- 年度财政、保险资产、外储和货物贸易顺差的 JSON。年度表改从官方稿抓，不从月度表抄。

`fred_us_series` 的同比序列（`AHETPI`、`INDPRO`）只能带上已经算好的同比，源表没有原始水平，`raw_value` 留空。`us_macro_monthly` 的采集起点是 2015-01-01，更早的不在这张源表里。

## 还不能下线 fin-data

本库还没有这些独立上游的采集器。迁完，或明确停用之后，再关 fin-data。

- 华证 ESG
- BIS 有效汇率
- SIA 半导体销售额
- 德国联邦银行 10 年期实际利率
- 库欣 WTI 现货（`RWTC`）
- 问财宏观
- OECD CLI
- 中国货币网汇率中间价原文（本库只有债券估值 `cn_cfets_valuation`）

盘点稿在仓库根目录的 `fin-data 非 Tushare 数据盘点.md`，对照的是 ai-agent-platform `10300a2`。

invstbot 例行任务（ai-agent-platform `58e9272c`）的日频计算已改由本库派生表提供：`tech_snapshot.py` → `equity_tech_indicator`，`metals_snapshot.py` 的金银比和两个分位 → `metal_indicator_daily`，`gold_factors` 六因子 → `gold_factor_daily`（输入改读本库表，不再读 fin-data 的 `panel.csv`），GLD、SLV 吨数变化 → `bullion_holding_change`。fin-data 的 `gold_etf_holdings_history` 不导入。

fin-data 的 `/api/v1/realtime/precious-metals`（`hf_XAU`、`hf_XAG`、`hf_GC`、`gds_AUTD`）、`/api/v1/realtime/sge` 的 `AU9999` 和 `/gold-spread` 的现货、期货价差，已由受限实时表 `rt_precious`（代码 `XAUUSD`、`XAGUSD`、`GC`、`AUTD`、`AU9999`）、`gold_cross_spread` 提供，只给 invstbot。`AUTD` 的 `change_percent` 相对昨收，fin-data 相对开盘价。fin-data 其余贵金属产品（铂 `hf_XPT`、钯 `hf_XPD`、纽约银 `hf_SI`、白银 T+D `gds_AGTD`）、买卖价、`change_from_open`、AU 持仓排名和价差解读文字没有迁。

fin-data 的 `/api/v1/realtime/quotes`（腾讯 `qt.gtimg.cn` 原样转发）里，港股、美股指数由受限实时表 `rt_global_idx`（固定 7 个：`HSI`、`HSTECH`、`HSCEI`、`NDX`、`SPX`、`DJI`、`IXIC`）提供，美股个股和 ETF 由 `rt_us_k`（逐请求直连、30 秒缓存）提供，只给 invstbot。A 股、ETF、交易所指数、港股个股本来就在 Tushare 实时表里。别名 `DJIA`、`INDU`、`COMP`、`GSPC`、`INX` 读名单里同一指数的行。没有迁的：腾讯取不到的美股指数 `RUT`、`SOX`、`NYA`、`OEX`、`MID`（腾讯 `usMID` 是 ETF）和不实时的 `VIX`（停在 2026-11-30），名单外的其他指数（例如日经、欧洲指数）、腾讯外汇短格式（`whUSDCNY` 只在 `gold_cross_spread` 里当汇率用）、腾讯返回的涨跌额和涨跌幅（调用方用 `close`、`pre_close` 算）、美股市值和市盈率等扩展字段、美股分钟线。

自选和产品详情（Project 存储 `docs/watchlist-detail-reply.md`）这一批：fin-data gold-snapshot 的 `dxy`（`gold_market_extra.py`）→ 派生表 `usd_index_daily`；`/api/v1/tushare/hk/ggt/top10`（港股 dossier 的 `southbound_top10_net`）→ Tushare 表 `ggt_top10`。fin-data 旧 DXY 快照（`gold_pm_daily_snapshot.dxy`）不导入，历史由工作台回刷 `usd_index_daily` 重算。gold-snapshot 的其余列早已有对应表，见回复第 8 项。onepage 的前瞻 PE（fin-data 读同花顺 `aspd/eps-forecast`）可改读派生表 `eps_consensus`，它按 fin-data 自己的 `report_rc` 一致预期方法（`core/open_market_consensus.py`，产品 282、284 的 EPS 和净利润部分）重算，数值和同花顺不同。产品 283（预期修正）、285（评级分布）没有迁。fin-data `/api/v1/composite/industry-valuation`（申万成分股估值分布）可改读派生表 `industry_peer_valuation`（一级、二级）。没有迁的：申万三级、个股行业分位和估值标签（客户端用 `daily_basic` 对本表分位自己算）、最便宜和最贵前 5 名单（本表只存最低、最高各一只），以及 onepage `peers.py` 的同业对比明细表（前 10 只的 PE、ROE、毛利率逐只列出，客户端按 `index_member_all` 取成分后读 `daily_basic`、`fina_indicator`）。

升级稿第 6 节点名、并且这次已经加进 Tushare 目录的是 `ggt_daily`、`ggt_monthly`、`ccass_hold`、`ccass_hold_detail`、`dc_concept`、`dc_concept_cons`。其中 `ggt_monthly` 的 Tushare 接口已下线（40101「请指定正确的接口名」），2026-12-09 起停用采集，只保留已入库的月份；fin-data `/api/v1/findata/hk/ggt/monthly` 在本库没有持续更新的替代，要不要用 `ggt_daily` 另做月度汇总先问用户。`ccass_hold_detail` 2026-12-10 之前每天都触顶 6000 行失败，一天也没有入库；改成触顶后按当日 `ccass_hold` 的代码逐个补采之后只靠每日增量往前累积：用户 2026-12-13 定不需要历史数据，这张表不进全库离线、不整段回刷（`full_offline_enabled: false`，见 SKILL.md「`ccass_hold_detail` 不进全库离线」），单表回刷只在要某几天时按需跑。所以它只能替代 fin-data 的近期 CCASS 明细，fin-data 的历史明细本库没有，也不打算补。2026-12-12 起空参与者编号的投资者户口持有人以 `IP:名称` 入库（#55），对照 fin-data 的机构持股时要先筛掉；`ccass_hold` 丢掉的冲突代码（#53）那几天明细也没有。基金销售保有上游仍是 503，没有加。北向分时、网页行情、五档盘口、F10 正文、研报 PDF、组合看板、模拟盘和筛选执行仍然没有采集器。
