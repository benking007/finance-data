# 已在 main 的官方表

业务表名等于数据集 `id`。都在 `catalog/official_profiles.json`，分类是「官方公开数据」。

## 第一批

PR #1，合并提交 `9f533d7`。

| id | 标题 |
| --- | --- |
| `sec_filing_index` | SEC 每日申报索引 |
| `sec_company_facts` | SEC XBRL Company Facts |
| `sec_form4_trade` | SEC Form 4 内部人交易 |
| `sec_13f_holding` | SEC 13F 机构持仓 |
| `nyfed_reference_rate` | 纽约联储参考利率 |
| `treasury_auction` | 美国国债拍卖结果 |
| `treasury_avg_rate` | 美国未偿债务平均利率 |
| `dol_ui_claims` | 美国每周失业金申请 |
| `bls_u6` | 美国 U-6 失业率 |
| `bls_release_calendar` | BLS 发布日程。按自然年读取 `https://www.bls.gov/schedule/{year}/`；非 200 仍按 HTTP 状态报错 |
| `cn_credit_curve` | 中债信用曲线与利差 |
| `fred_us_macro` | 美国 CPI、GDP 与联储资产负债表 |

`fred_us_macro` 只收 `CPIAUCSL`、`CPILFESL`、`A191RL1Q225SBEA`、`A191RO1Q156NBEA`、`WALCL`。CPI 与核心 CPI 是同比，两条 GDP 是原值，`WALCL` 取当月最后一次观测并记在月末。不要把别的 FRED 序列加进这张表。

`cn_credit_curve` 是 AA+ 中短期票据与国开债，以及二者同期限利差。不含国债到期收益率，不写入 `yc_cb`。描述写明未获得中债单独授权。

`sec_company_facts` 只写入当日 10-K、10-Q、20-F、40-F 及其修订申报公司在该申报日的 us-gaap 事实。采集按公司解析并按业务键覆盖，写完一家就释放；列和业务键不变。SEC 每日索引缓存最多保留 32 个日期。

## 第二批

PR #2，合并提交 `06628736`。

| id | 标题 |
| --- | --- |
| `eia_weekly_petroleum` | EIA 周度原油库存与炼厂开工率 |
| `eia_monthly_supply` | EIA 月度原油产量与致密油 |
| `fred_us_series` | 美国财政、活动与信用利差 |
| `cn_retail` | 社会消费品零售总额 |
| `cn_fai` | 固定资产投资累计同比 |
| `cn_goods_trade` | 人民币货物进出口 |
| `cn_dev_inv` | 房地产开发投资 |
| `cn_budget_exp` | 全国一般公共预算累计支出 |
| `cn_rmb_credit` | 金融机构人民币信贷收支 |
| `cn_bop_bpm6` | 国际收支与金融账户 |
| `us_tic_ltn` | 外资净买入美国长期国债 |
| `cn_cfets_valuation` | 中国货币网债券估值 |
| `cftc_comex_gold` | COMEX 黄金分类持仓 |

`fred_us_series` 的序列号是 `MTSR133FMS`、`MTSO133FMS`、`MTSDS133FMS`、`GFDEBTN`、`CIVPART`、`AHETPI`、`INDPRO`、`UMCSENT`、`MORTGAGE30US`、`CSUSHPINSA`、`BOPGSTB`、`IEABC`、`NFCI`、`DTWEXBGS`、`BAMLC0A0CM`、`BAMLH0A0HYM2`。`MORTGAGE30US` 按周保留。`AHETPI` 和 `INDPRO` 存同比，同时保留原始水平。同比 `value` 入库前量化到 18 位小数，列仍是 `DECIMAL(45, 18)`；`raw_value` 不量化。ICE 两条是 `BAMLC0A0CM` 和 `BAMLH0A0HYM2`，单位百分点。

`eia_weekly_petroleum` 是 `WCESTUS1`、`WGTSTUS1`、`WPULEUS3`，不含库欣现货 `RWTC`。`eia_monthly_supply` 是 `MCRFPUS2`（千桶/日）和八个致密油产区的已实现月份；预测月不入库。

统计局、财政部、央行这几张的历史下界是 `2016-01-01`。`cn_bop_bpm6` 的增量窗口是 800 天，更早的修订要重跑历史。`cn_cfets_valuation` 按日取最新已披露子集，最多约 10 个交易日，不逐年回补。
