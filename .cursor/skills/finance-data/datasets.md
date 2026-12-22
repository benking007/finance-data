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
| `bls_release_calendar` | BLS 发布日程。按自然年读取 `https://www.bls.gov/schedule/{year}/`；增量含未来 90 天。当年读取成功但次年页 404 时告警，其余非 200 报错 |
| `cn_credit_curve` | 中债信用曲线与利差 |
| `fred_us_macro` | 美国 CPI、GDP 与联储资产负债表 |

`fred_us_macro` 只收 `CPIAUCSL`、`CPILFESL`、`A191RL1Q225SBEA`、`A191RO1Q156NBEA`、`WALCL`。CPI 与核心 CPI 是同比，两条 GDP 是原值，`WALCL` 取当月最后一次观测并记在月末。不要把别的 FRED 序列加进这张表。

`cn_credit_curve` 是 AA+、AAA（`mtn_aaa`，2026-12-12 为行情看板加入）中短期票据与国开债，以及 AA+ 与国开的同期限利差。加 AAA 时把 `request.version` 改成 2：历史分片 id 变了，工作台对这张表做单表历史回刷时会按天重取三条曲线（每天 3 次请求），AAA 才有历史。历史起点 2015-01-01，每天 18:30 增量回看 5 天。不含国债到期收益率，不写入 `yc_cb`。描述写明未获得中债单独授权。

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
| `cn_rmb_credit` | 金融机构人民币信贷收支。`item_code` 是从顶层起的路径（`各项存款/境内存款/住户存款/活期存款`）。fin-data 导入的旧行名在工作台「代码迁移」里改成路径代码，见 SKILL.md「代码迁移」 |
| `cn_bop_bpm6` | 国际收支与金融账户 |
| `us_tic_ltn` | 外资净买入美国长期国债 |
| `cn_cfets_valuation` | 中国货币网每日估值子集（第 1 页） |
| `cftc_comex_gold` | COMEX 黄金分类持仓 |

`fred_us_series` 的序列号是 `MTSR133FMS`、`MTSO133FMS`、`MTSDS133FMS`、`GFDEBTN`、`CIVPART`、`AHETPI`、`INDPRO`、`UMCSENT`、`MORTGAGE30US`、`CSUSHPINSA`、`BOPGSTB`、`IEABC`、`NFCI`、`DTWEXBGS`、`BAMLC0A0CM`、`BAMLH0A0HYM2`。`MORTGAGE30US` 按周保留。`AHETPI` 和 `INDPRO` 存同比，同时保留原始水平。同比 `value` 入库前量化到 18 位小数，列仍是 `DECIMAL(45, 18)`；`raw_value` 不量化。ICE 两条是 `BAMLC0A0CM` 和 `BAMLH0A0HYM2`，单位百分点。

`eia_weekly_petroleum` 是 `WCESTUS1`、`WGTSTUS1`、`WPULEUS3`，不含库欣现货 `RWTC`。库欣 `RWTC` 2026-12-14 起不迁，见 [migration.md](migration.md)。`eia_monthly_supply` 是 `MCRFPUS2`（千桶/日）和八个致密油产区的已实现月份；预测月不入库。

统计局、财政部、央行这几张的历史下界是 `2016-01-01`。`cn_bop_bpm6` 的增量窗口是 800 天，更早的修订要重跑历史。`cn_cfets_valuation` 标题是「每日估值子集（第 1 页）」。按日取最新已披露子集，最多约 10 个交易日，不逐年回补；子集是货币网每天第一页的 1000 只（全量约 4.6 万只），上游只能回查约 3 个月。不要默默改成全量翻页。这是债券估值，不是货币网汇率中间价原文；中间价原文 2026-12-14 起不迁，见 [migration.md](migration.md)。

## 第三批

18 张，都进公开 API 和在线说明书。

| id | 标题 |
| --- | --- |
| `ecb_key_rate` | ECB 三大政策利率。只存公布日，不前向填充 |
| `ecb_yield_curve` | 欧元区国债曲线，AAA 与全部国家，六个期限 |
| `ecb_fx` | 1 欧元兑 20 个仍在公布的货币 |
| `bis_policy_rate` | BIS 政策利率。名单冻结，欧元区只用 `XM`。不是有效汇率；有效汇率 2026-12-14 起不迁，见 [migration.md](migration.md) |
| `fed_h6_money` | H.6 货币存量。`value` 不乘 `multiplier` |
| `fed_h10_fx` | H.10 汇率。报价方向按文件原样 |
| `cftc_futures_cot` | 同一 CFTC 资源里除黄金以外的期货分类持仓 |
| `eia_weekly_stocks` | 战略储备、馏分油、本土 48 州天然气合计。不含现货价 |
| `lme_closing_stock` | LME 九种金属每个营业日的全球合计。不接逐仓 |
| `issuer_bullion_holding` | GLD、GLDM 档案实物持仓；IAU、SLV 只在写明吨或盎司的日期落行，没有历史档案，从 iShares 页面解析修复后首次采集起累积 |
| `us_etf_constituent` | SPY（SSGA xlsx）、QQQ（Invesco dng-api JSON）官方成分与权重，不含现金、抵押品、期货和 CONTRA 残留行。只有当天快照，不回补文件里没有的日期 |
| `cn_sf_flow` | 2021 年起社融增量 12 个当月分项。合计仍在 `sf_month` |
| `cn_budget_rev` | 一般公共预算累计收入 |
| `cn_gov_fund` | 政府性基金预算收支 |
| `cn_house_sales` | 商品房销售面积 |
| `cn_cb_assets` | 货币当局总资产 |
| `cn_annual_release` | 全年财政、保险资产、年末外储、年度货物贸易顺差。每行有官方稿 URL。索引不存在的来源跳过，单篇稿 404 跳过并在分区留警告，不写没有稿 URL 的行 |
| `hb_labor_ss` | 湖北就业与社保。不是全国城镇调查失业率。2026-12-10 起停用（`offline_enabled: false` 加 `retired`）：上游已没有湖北月度表格。不进增量、分类任务和回刷，已入库历史可查，工作台「已停用的数据表」里列出，见 SKILL.md「停用的表」 |

`cftc_comex_gold` 仍只有黄金。`eia_weekly_petroleum` 仍只有原来的三条。`fred_us_macro` 和 `fred_us_series` 不收 H.6、H.10。

## 派生指标

只由本库业务表算出，`provider` 为 `computed`，见 SKILL.md「派生指标」。都进可授权目录和在线说明书。

| id | 业务键 | 输入 | 口径 | 历史起点、调度 |
| --- | --- | --- | --- | --- |
| `equity_tech_indicator` | `ts_code`、`trade_date` | A 股 `daily`+`adj_factor`，场内基金 `fund_daily`+`fund_adj`，港股 `hk_daily`+`hk_adjfactor`，美股 `us_daily`+`us_adjfactor`（`cum_adjfactor`） | `tech_snapshot.py` 的 26 列，外加 `market`、未复权 `close`、`bar_count`。每天只用截至当天的最近 120 根日线、按当天因子前复权；窗口里缺因子的日子不写；美股同一天因子冲突也不写。港股、美股成交量除以 100。`price_vs_ma20`、`boll_pos`、`boll_break` 用当日收盘比，不是盘中现价 | 2026-01-01；按市场分片，31 天一窗；每天 22:30 增量回看 10 天 |
| `metal_indicator_daily` | `trade_date` | `fx_daily` 的 `XAUUSD.FXCM`、`XAGUSD.FXCM` `bid_close` | 金银比；金价 250 日分位（含当天、小于等于、除以 250，不足 250 个为空）；金银比 250 日分位（不含当天、严格小于、至少 60 个）。日频口径，盘中不随现价动 | 2010-01-01；次日 08:00 |
| `gold_factor_daily` | `date`、`factor_key` | `fund_daily`、`etf_share_size`、`fund_nav`（518880.SH，同一净值日取最新公告）、`sge_daily`（`Au99.99`）、`fx_daily`（XAU、XAG、USDCNH `bid_close`）、`us_trycr`（`y10`） | `factor_core.py` 六因子，状态词和说明照抄。按 518880.SH 交易日每天六行，每个分片都从头算全历史 | 2013-07-29；每天 22:00 增量回看 10 天 |
| `bullion_holding_change` | `ticker`、`as_of` | `issuer_bullion_holding` | 同一 ticker 相邻两次有吨数的记录相减，`prev_as_of` 写明跟哪天比，不插值。不是份额和净值推算的流量 | 2004-11-18；每天 23:30。SLV、IAU 从 iShares 解析修好（PR #19）后第二次采集才有值 |
| `usd_index_daily` | `trade_date` | `fx_daily` 的 `EURUSD`、`USDJPY`、`GBPUSD`、`USDCAD`、`USDSEK`、`USDCHF`（都是 `.FXCM`）`bid_close` | ICE 公式 `50.14348112 × EURUSD^−0.576 × USDJPY^0.136 × GBPUSD^−0.119 × USDCAD^0.091 × USDSEK^0.042 × USDCHF^0.036`，同 fin-data `gold_market_extra.py`。六个币种缺一个（或收盘不大于 0）那天不写。`dxy_pct_chg` 比的是上一个六币种齐全的日子，往前最多找 31 天，找不到为空。`dxy` 不做 2 位取整（fin-data 页面显示 2 位）。是 FXCM 复算，不是 ICE 官方收盘，也不是 `fred_us_series` 的 `DTWEXBGS` | 2010-01-01；366 天一窗；次日 08:00 增量回看 10 天 |
| `eps_consensus` | `ts_code`、`year`、`calc_date` | `report_rc` | 窗口同 fin-data `core/open_market_consensus.py`：每家机构（`org_name`）只取 `calc_date` 往前 180 个自然日内（含两端）最近的一份研报，机构等权，只用 `quarter` 为 `YYYYQ4` 的预测。某股票当天有新研报才写，每个预测年度一行，年度里没有任何 EPS 就不写。`n_institutions` 和 `eps_*` 是给了 EPS 的机构；`np_avg`（万元）只算给了净利润的机构；`max_price`、`min_price` 是这些机构最近研报里目标价的最大、最小值。研报按机构、日期、标题、作者归并；同一机构同一天几份研报对同一年度数字不一致，这家机构当天不计入（fin-data 是整只股票报错）；缺机构名或标题的行不计入。不是东方财富或同花顺的一致预期 | 2010-01-01；92 天一窗，每窗往前多读 180 天；次日 10:30 增量（`report_rc` 是 09:30）回看 10 天 |
| `industry_peer_valuation` | `trade_date`、`level`、`ind_code` | `daily_basic`（`pe_ttm`、`pb`、`total_mv`）、`index_member_all`、`fina_indicator`（`roe`） | 申万一级（`L1`）和二级（`L2`）各一行。第 2 版增加 `n_constituents`（在册股数）、`pe_ttm_aggregate`、`pe_ttm_valid_count`、`pb_aggregate`、`pb_valid_count`。两种整体法各选总市值与对应倍数均为正的股票，用总市值之和除以各股总市值与该倍数之比的和。保留原有分布统计，PE(TTM)、PB 只算大于 0 的，分位线性插值。每项有 `count`、`min`、`p25`、`median`、`p75`、`max`、`mean`。另有 PE 最低、最高的成分股代码，总市值合计和中位数（万元）。成分按 `in_date`、`out_date` 取当天在册的（两端都算），同一天落在两段时取 `in_date` 较晚的一段；fin-data 只用 `is_new=Y` 的当前成分，历史日期两边会不同。ROE 是截至当天已公告的最近一期年报（`end_date` 12-31），含负值，不用季报。`n_members` 是当天有 `daily_basic` 的成分股数。个股 PE 中位数使用 `pe_count`，不要求市值有效。`daily_basic` 当天没有数据不写，当天只入了一部分时下次增量重算 | 2010-01-01；31 天一窗；每天 18:30 增量（`daily_basic` 是 17:15）回看 10 天 |
| `index_ew_pe` | `trade_date`、`ts_code` | `daily_basic`（`pe_ttm`）、`index_weight`（`000300.SH`、`399006.SZ`） | 行情看板用。`000001.SH`、`000300.SH`、`399006.SZ` 各一行。`pe_ttm_ew` 是每只正 PE 成分股等额持有时组合的 PE，即正 PE(TTM) 的调和平均；Tushare 对亏损股不给 `pe_ttm`，这些股票计入 `loss_count`、不参与计算；另有正 PE 中位数。沪深300、创业板指的成分取 `index_weight` 当天或之前最近一期快照（`member_date`），快照超过 62 天就不写；上证指数（`method=exchange`）取当天全部沪市 A 股（60 开头，科创板 2020-07-23 起），不扣风险警示股和新股，是近似口径。`daily_basic` 当天没有数据不写 | 2015-01-01；31 天一窗；每天 18:30 增量回看 10 天 |
| `a_turnover_concentration` | `trade_date` | `daily`（`amount`） | 行情看板用。当天成交额大于 0 的沪深北 A 股里，成交额前 5%（只数向上取整）的成交额占全部的比例 `top_share`（%）；另有股票数、前 5% 只数、全部和前 5% 成交额（亿元）。`daily` 当天没有数据不写 | 2015-01-01；31 天一窗；每天 18:30 增量回看 10 天 |
| `sw_industry_rotation` | `trade_date`、`ind_code` | `trade_cal`、`index_member_all`、`daily`、`daily_basic`、`adj_factor` | 申万一级行业轮动。2021-12-13 起，31 天一片，默认 22:30 增量回算近 10 个自然日。5 日均成交额前 5% 个股行业分布、HHI、轮动速度、成交占比、等权换手率、上涨家数和站上复权 MA20 的比例。覆盖率保护与展示口径见 README。 |
| `fund_premium_daily` | `ts_code`、`trade_date` | `fund_basic` 市场 E、六位 `.SH`/`.SZ`、`fund_type` 在 `computed.UNIT_NAV_TYPES` 内；`fund_daily.close` 和 `fund_nav.unit_nav` | 未复权收盘对同日单位净值，`premium_pct = (close / unit_nav - 1) × 100`，单位 %，保留到小数点后 10 位。多版取最新公告并带 `nav_ann_date`（可空），不是收盘时可见值；两值必须为正。非实时 IOPV 折溢价 | 2000-01-03（同 `fund_daily`，实际取输入交集）；31 天一窗；每天 22:00（北京时间）增量回看 10 天；单表回刷可指定完整代码 |

## 公募基金补差

默认可采集、默认可授权，不进全库离线。下表时间都是北京时间。`history_probe_start=1990-01-01` 只是请求下界，不是已核实的最早日期。第三方逐代码请求串行。哪个用户能读仍在开放站点按用户和数据集授予。

| id | 业务键 | 来源与粒度 | 调度和请求 |
| --- | --- | --- | --- |
| `fund_share_otc` | `ts_code`,`trade_date` | Tushare `fund_share`，分页后只留 `.OF`，`fd_share` 万份 | 次日 09:00，回看 10 天；近 5 天空日不结案。每页 2000，最多 200 页 |
| `fund_purchase_status` | `ts_code`,`observed_at` | 东财当前申赎和申购限额（元）。整表一个批次，空限额不是 0 | 08:30 一次全量。只留最新完整批次 |
| `fund_classification` | `ts_code`,`observed_at` | 东财当前细分类原文，不覆盖 `fund_basic` | 08:30 一次全量 |
| `fund_money_income` | `ts_code`,`income_date` | 东财万份收益（元/万份）和七日年化（%）。只限当前类型「货币型」「货币市场型」 | 次日 08:30，366 天窗，回看 10 天。每页 20 条 |
| `fund_split` | `ts_code`,`ex_date` | 东财 F10 明示拆分，旧 1 份对应新 X 份。不限基金类型 | 次日 08:30，每代码读整页后裁窗，回看 31 天 |
| `fund_manager_tenure` | `ts_code`,`observed_date`,`snapshot_id`,`seq` | 东财团队任期和任职回报（%）。同日多版都留 | 21:30，每代码 1 次。自动范围 `status=L` |
| `fund_fee_tier` | 同上 | 东财原费率阶梯，% 或元，不采用优惠价 | 21:30，每代码 1 次。自动范围 `status=L` 或 `I` |
| `fund_peer_return` | `ts_code`,`observed_date`,`snapshot_id`,`period` | 东财基金与「同类平均」共同基日收益（%） | 21:30，每代码 1 次 |
| `fund_fee_change` | `ts_code`,`ann_id`,`fee_type` | 可核对六列表头的费率公告，调整前后年费率（%）和 PDF SHA-256 | 21:30，回看 10 天。索引最多 20 页，每窗最多 50 份 PDF |
| `fund_asset_allocation` | `ts_code` | 东财最新资产配置。比例为占净值（%），净资产由亿元转为元 | 22:00，每代码 1 次。只留最新一期 |
| `fund_industry_allocation` | `ts_code`,`con_code` | 东财原行业码，按基金整组替换。失败保留上次 | 22:00，每代码 1 次 |
| `fund_financial_indicators` | `ts_code`,`end_date` | 东财财务指标。6 月 30 日半年报、12 月 31 日年报，不拆单季 | 22:00，1830 天窗，回看 366 天 |
| `fund_stock_holdings` | `ts_code`,`end_date`,`symbol` | 东财列示股票，`topline=100`。市值、股数单位为万元、万股，比例占净值 | 22:00，366 天窗，回看 185 天 |
| `fund_bond_holdings` | `ts_code`,`end_date`,`symbol` | 东财列示债券，不推算数量 | 同上 |
| `fund_announcements` | `ts_code`,`ann_id` | 东财公告索引，只收 2 分红、3 定期报告、4 人事 | 22:00，14610 天窗，回看 10 天。三类索引每类最多 20 页 |
| `fund_report_index` | `ts_code`,`ann_id` | 发行人定期报告索引，按公告日保留版本 | 21:00，2000-01-01 起，366 天窗，回看 10 天 |
| `fund_report_relation` | 另加 `related_code` | 季报明确同级，代码保持六位 | 21:10。七表分开运行约 `7P+4Q+2L` 次，同任务全部复用约 `P+Q+L` 次/代码/窗 |
| `fund_report_flow` | `ts_code`,`ann_id` | 季报份额流量，单位份。不用余额差补申购、赎回 | 21:20 |
| `fund_report_holder` | `ts_code`,`ann_id` | 年报、中报，且只有单一份额 | 21:30 |
| `fund_report_quarter` | `ts_code`,`ann_id` | 季报利润和净值，单位元、元/份 | 21:40 |
| `fund_report_fof` | 另加 `holding_code` | 季报基金投资明细。前十不是全持仓 | 21:50 |
| `fund_report_stock` | 另加 `strategy`,`stock_code` | 年报、中报全持股。`is_complete=1` 才表示市值与股票总额勾稽 | 22:00 |
| `fund_benchmark_component` | `ts_code`,`seq` | 本库当前 `benchmark` 的显式加权分量。权重和必须为 100 | 22:30 整表替换。无外部请求 |
| `fund_return_snapshot` | `ts_code` | 最新复权净值的 1/3/6 月、1/3/5 年和年初以来收益（%） | 22:30。锚点最多早 10 天，终点最多晚 10 天 |
| `fund_risk_snapshot` | `ts_code`,`period` | 收益、回撤、波动和比率。基准须显式绑定，否则只算绝对指标 | 22:30。无风险 0，波动年化 252 |
| `fund_holding_stock_return` | `ts_code`,`symbol` | 已公告最近一期持仓的个股年初涨幅或同日总市值（元） | 22:30。最多 100 只，不是持仓贡献 |
| `fund_exposure` | `ts_code`,`taxonomy`,`class_code` | ETF 年报按总资产的当前申万一级；年报或中报按净值的当前同花顺 N | 22:30。最新版本不完整只记原因 |
| `fund_exposure_reverse` | 同上，代码字段是 `class_code` | 当天暴露和东财行业配置的反查。只代表已观察样本 | 23:00 |

## 行情看板加的官方表

| id | 标题 | 业务键、口径 | 历史起点、调度 |
| --- | --- | --- | --- |
| `cn_repo_fixing` | 银行间回购定盘利率 | `rate_code`、`trade_date`。中国货币网 `cm-u-bk-currency/FrrHis`（同 `cn_cfets_valuation` 的主机和客户端）：FR001、FR007、FR014 和 FDR001、FDR007、FDR014，`---` 不写。FDR 2017-05-31 起才有数。一次请求一个窗口，上游限一年内 | 2015-01-01；180 天一窗；每天 11:45 增量回看 10 天 |
| `global_asset_daily` | 布伦特原油和比特币日线 | `ts_code`、`trade_date`。新浪财经：`OIL` 读 `GlobalFuturesService.getGlobalFuturesDailyKLine?symbol=OIL`（ICE 布伦特连续，美元/桶，2016-12-13 起），`BTCUSD` 读 `BtcService.getDayKLine?symbol=btcbtcusd`（比特币美元指数，2013 年起，按北京时间切日，字段顺序是日期、开、低、高、收、量、额）。每个请求都返回全部历史，按窗口截取；要带新浪 `Referer`。日线含当天未收盘的时段，次日增量覆盖；最高、最低按四个价格放宽。不是机构数据，没有单独授权，分类借用「官方公开数据」只因为走同一个非 Tushare 采集通道 | 2015-01-01；1830 天一窗（回刷约 3 个窗口、6 次请求）；每天 08:30 增量回看 10 天 |
| `sina_flash_news` | 新浪财经 7×24 焦点快讯 | `news_id`；日期列 `pub_date`（北京时间）。`zhibo.sina.com.cn/api/zhibo/feed`（`zhibo_id=152`、`tag_id=9` 焦点，一天约 200 条；全部快讯一天约 2500 条，没采），要带新浪 `Referer`。只能从最新一条往前翻，每页 100 条，超过 100 页都返回第 100 页，所以一个窗口翻到早于起点就停，翻满 100 页还没到就整段失败。标题取正文开头【】里的部分，没有就取前 60 字；正文去掉 HTML，最多 2000 字；已删除的快讯不写，翻页时新快讯把旧条目挤到下一页，重复的只留一条。没有单独授权，看板只显示标题和原文链接 | 2026-10-01，但历史回补只覆盖最近 45 天（`history_lookback_days`）；10 天一窗；每天 11:45 增量回看 2 天（含当天），盘中要新快讯就在工作台对这张表手动跑一次增量 |

看板的「资金面」卡用 `FDR007`，不是常说的 DR007 加权平均利率：货币网的质押式回购日报（`cm-u-dlrp/PrDlyBltn`、`pr-dly-bltn-mark.json`）只能查最近两周，补不了历史分位，所以没有采。FDR007 是用 DR 成交定的 7 天定盘利率，走势接近 DR007。要真正的 DR007 历史得另找来源，先问用户。

原油、比特币没有用 Tushare `fx_daily` 的 FXCM 代码（`fx_obasic` 有 COMMODITY、CRYPTO 两类，例如 `BTCUSD`），因为不连生产核对不了 `UKOIL.FXCM`、`BTCUSD.FXCM` 有没有入库、从哪年开始。布伦特新浪只有 2016-12-13 起的数，看板这一条的分位窗口从 2016 年算。

## 补进的 Tushare 表

下面这六张原先不在目录里。列和业务键按 Tushare 文档，不改已有表。历史起点是 profile 的 `history_probe_start`（探测下界，不代表生产已回补到那里，已入库范围在工作台「单表历史回刷」表单里看）；增量时间是北京时间。

| id | 标题 | 不并进 | 历史起点、增量 |
| --- | --- | --- | --- |
| `ggt_daily` | 港股通每日成交统计。金额亿元，笔数万笔 | `hsgt_top10` | 2014-11-17；每天 20:15 |
| `ggt_monthly` | 港股通每月成交统计。空月不补零。Tushare 已下线接口，2026-12-09 起停用采集（`offline_enabled: false`），已入库历史可查 | `ggt_daily` | 停用，不采 |
| `ccass_hold` | 中央结算系统持股汇总。数量和占比保持文本。按 `hk_tradecal` 分日。业务键 `trade_date`、`ts_code`（接口只有六列，没有参与者和 `hk_code`）；同日同代码数量不同时上游混了两只证券，该代码当天不入库并记 WARN `data.key_conflict_dropped`（已知 `ETF67.HK` 7 天）；同一次响应冲突超过 5 个代码（`max_conflicting_keys`）时整天不入库并记 WARN `data.key_conflicts_rejected`（已知 20260630，81 个 A 股代码混进 ETF 行） | `hm_detail`、`stock_hsgt` | 1990-01-01（官网未给起点）；次日 09:30 采前一交易日 |
| `ccass_hold_detail` | 中央结算系统持股明细。按 `hk_tradecal` 分日。整日触顶 6000 行时按当日 `ccass_hold` 的 `ts_code` 逐代码补采；每分钟 300 次 | `ccass_hold` | 增量同 `ccass_hold`；2026-12-13 起不进全库离线、不补历史（`full_offline_enabled: false`），要某几天时按需单表回刷，触顶日约 20 分钟一天，先跑 `ccass_hold` |
| `dc_concept` | 东财概念题材。历史从 2026-02-03 起。上游某个交易日返回空时记失败，不记空分区。未获得东方财富单独商业授权 | `dc_index` | 2026-02-03；每天 20:15 |
| `dc_concept_cons` | 东财概念题材成分。整日触顶 3000 行时按当日 `dc_concept` 的 `theme_code` 逐题材补采 | `dc_member` | 2026-02-03；每天 20:15，回刷先跑 `dc_concept` |

`ccass_hold_detail` 业务键 `trade_date`、`ts_code`、`col_participant_id`。同意披露的投资者户口持有人（个人或公司）在港交所只列名称、没有参与者编号，这类行的 `col_participant_id` 写成 `IP:` 加名称（NFKC、连续空白收成一个、转大写），`col_participant_name` 保留上游原文，每个分片记一条 INFO `data.key_fallback_filled`（行数和前 20 个样本）；编号和名称都为空的行不入库，逐行记 WARN `data.unidentified_row_dropped`，分片检查点 message 写明丢了几行。真实参与者编号是一个字母加五位数字，不会以 `IP:` 开头。`name`、`col_participant_name` 里的 `\'` 收成 `'`（在合成 `IP:` 键之前）；同一业务键两行只差这两个名称的写法时合并成一行，持股量或占比不同仍整片失败，见 SKILL.md「`ccass_hold_detail` 的名称写法」。

`ccass_hold_detail` 2026-12-13 起不进全库离线（用户定：不需要历史数据），也不再整段回刷 2025-11-27 至今。每日增量照常，工作台「单表历史回刷」入口保留，只在用户要某几天的明细时按需提交。表里已有的行保留，库里的历史只有零散的几天，不要拿它算长窗口统计。见 SKILL.md「`ccass_hold_detail` 不进全库离线」。

自选和产品详情回复（Project 存储 `docs/watchlist-detail-reply.md` 第 6 项）又补了一张：

| id | 标题 | 不并进 | 历史起点、增量 |
| --- | --- | --- | --- |
| `ggt_top10` | 港股通十大成交股。业务键 `trade_date`、`market_type`、`ts_code`，`market_type` 2 是港股通（沪）、4 是港股通（深），按市场各请求一次。同一只股票同一天可以两市各一行，`rank` 可以为空、按文档是文本。金额单位元。按上交所交易日分片，港股休市日上游返回空就记空分区 | `hsgt_top10`、`ggt_daily`、`ccass_hold` | 2014-11-17；每天 20:15 |

`ggt_top10` 的文档 `doc_id=49` 已经不在 Tushare 目录侧栏，页面 2026-12-09 返回「文档不存在」，字段按 Web Archive 存的旧页。接口是否还返回近期数据没有用 Token 验证：上线后先在工作台对最近一周做「单表历史回刷」，空表或报权限错误就停用，回来改说明，不要拿 `hsgt_top10` 顶。`ts_code` 原样保存，旧页样例是 `00700` 这种不带 `.HK` 的写法，以实际返回为准。

`ggt_monthly` 的列、`month`（`YYYYMM`）参数和 Web Archive 存的 2026-05-03 文档页一致，配置没有写错。Tushare 服务端已经不认这个接口名：带 Token 返回 40101「请指定正确的接口名」（waditu/tushare#1963，2026-11-13 实测，同批还有 `bo_daily`、`fund_sales_ratio` 等 11 个），`doc_id=197` 页面 2026-12-09 也返回「文档不存在」。没有可替换的同名接口，所以 2026-12-09 起停用采集，已入库的月份照常可查、可授权。不要用 `ggt_daily` 汇总顶这张表；要月度数据先问用户。Tushare 恢复后把 `offline_enabled` 去掉，再在工作台补回刷。同一个侧栏里消失的还有 `ggt_daily`（196）、`ccass_hold`（295）、`ccass_hold_detail`（274），它们不在 #1963 的 40101 清单里，`ccass_hold` 2026-12-09 仍有数据入库，没有停用；哪天也报 40101「请指定正确的接口名」（运行日志错误分类「接口已下线」），照 `ggt_monthly` 处理。

## 受限实时表

不在 `REALTIME_DATASETS`，不进说明书 `/realtime`，也不看 `FINANCEDB_REALTIME_PUBLISHED_DATASETS`；`/v1/realtime/{id}` 只对在 `/admin/users` 勾选过的账户开放（`lingwu`；行情看板专用账号另勾 `rt_global_idx`、`rt_precious`、`rt_global_quote`、`rt_sector_flow`、`rt_market_flow`、`rt_sw_participation`，用户 2026-12-11 同意在看板上公开展示）。只有最新快照，没有历史。见 SKILL.md「贵金属实时」「港美股指数和美股实时（腾讯）」和「原油、比特币实时（新浪）」「盘中板块资金流（东财）」。

| id | 代码 | 来源 | 刷新 |
| --- | --- | --- | --- |
| `rt_precious` | `XAUUSD`、`XAGUSD`、`GC`、`AUTD`（元/克）、`AU9999` | `jin.js` 的 `hf_XAU`、`hf_XAG`、`hf_GC`、`gds_AUTD`；AU9999 东方财富 push2，回退 `jin.js` `SGE_AU9999` | 运营站实时循环，北京时间周一 06:00 至周六 06:00 每 120 秒；`FINANCEDB_PRECIOUS_REALTIME=1` |
| `gold_cross_spread` | `AU9999-XAU` | 同一轮 `rt_precious`，汇率腾讯 `whUSDCNY`，回退 `fx_daily` | 同上 |
| `rt_global_idx` | `HSI`、`HSTECH`、`HSCEI`、`NDX`、`SPX`、`DJI`、`IXIC`（固定名单）；别名 `DJIA`、`INDU`→`DJI`，`COMP`→`IXIC`，`GSPC`、`INX`→`SPX`，读同一行 | 腾讯 `qt.gtimg.cn`，`hkHSI` 等，`SPX` 读 `usINX`；时间按香港、纽约本地时间换成 UTC；港股指数晚约 15 分钟，`source_time` 超过 20 分钟才算 stale，美股指数仍是 240 秒 | 运营站实时循环，北京时间周一 06:00 至周六 08:00 每 120 秒；`FINANCEDB_TENCENT_REALTIME=1` |
| `rt_us_k` | 同 `us_daily`，例如 `AAPL`、`BRK.B`，按请求 | 腾讯 `us{代码}`；不落库 | 公开 API 收到请求时直连，每个代码缓存 30 秒；`FINANCEDB_TENCENT_REALTIME=1` |
| `rt_sector_flow` | 东财行业板块，代码同 `moneyflow_ind_dc`（`BK1032.DC`），一轮全部板块 | 东方财富 push2 `clist`（`fs=m:90+t:2`），按 `f12` 代码翻页，收齐后按 `f62` 主力净流入（元）排名；缺页、重复、总数异常整轮不写 | 运营站实时循环，工作日北京时间 09:25–15:05 每 120 秒；`FINANCEDB_SECTOR_FLOW_REALTIME=1`，工作台「实时数据同步」查看开关及手动刷新 |
| `rt_global_quote` | `OIL`（ICE 布伦特）、`BTCUSD`（比特币美元指数） | 新浪 `hq.sinajs.cn` 的 `hf_OIL`、`btc_btcbtcusd`（带 `Referer`）；布伦特回退 `jin.js` `hf_OIL` | 运营站实时循环每 120 秒，比特币全天交易所以不分时段；`FINANCEDB_GLOBAL_QUOTE_REALTIME=1` |
| `rt_market_flow` | `SHSZ` | 东方财富两市分时，主力净额单位元 | 运营站实时循环，与 `rt_sector_flow` 同一开关 `FINANCEDB_SECTOR_FLOW_REALTIME=1` |
| `rt_sw_participation` | 申万一级行业 | 本轮完整 `rt_k` 与当日 `index_member_all` | 运营站与看板可选 `FINANCEDB_SW_PARTICIPATION_REALTIME=1` |

## 行情看板读的表

专题 `dashboard_studies` 新增下列三表，授权、回刷和验收见 README「行情看板专题」。增量同时给 `bls_release_calendar` 和 `eco_cal` 增加前瞻窗口。

| 数据集 | 业务键 | 增量 |
| --- | --- | --- |
| `imf_gold_reserves` | `month, country_code` | 每日回看 366 天。IRFCL 优先，IL 仅取实物。持有量和变化均为吨 |
| `us_event_calendar` | `event_id` | 每 6 小时回看 40 天、前瞻 90 天。按美东日历核对改期 |
| `fed_official_speeches` | `speech_id` | 按官方 URL 去重。理事会 RSS 每 15 分钟，地区联储每小时，回看 30 天 |

美联储观察台读取 `nyfed_reference_rate` 的 EFFR 和同日目标上下限、`us_tycr`、`us_trycr`、`fred_us_macro`（CPIAUCSL、CPILFESL、WALCL）及 `bls_u6`（LNS13327709）。中国黄金储备复用 `gold_reserves.gold_oz`。全 A 拥挤度读取 `a_turnover_concentration.top_share` 和 `total_amount`，配合 `index_daily` 与 `trade_cal` 核对交易日。红利擂台按参考页快照估算，不用个股股息率代替跨市场指数股息率。

「汪汪队跟踪器」从公开 API 按名单取 `fund_daily` 近 90 天（成交额千元）和 `etf_share_size` 近 13 个月（总份额万份），用 `trade_cal` 核对交易日，日历不完整时参考 `index_daily` 和实际观测日。盘中报价由浏览器直连腾讯。可选 `rt_etf_k` 在看板本地积累日内成交进度。工作台 `etf_tracker_curve` 按 `ts_code, trade_date` 保存 24 只 ETF 的腾讯分时曲线。启用实时同步后，09:35 起每 5 分钟一个时点，`progress` 先存含 `amounts_yuan` 的累计金额对象，15:05 起收齐后存 48 点比例数组和 15:00 累计成交额（元）。两种结构均编码为 JSON 字符串。单表历史回刷支持区间补缺。多日从 `etf_mins` 按代码取 1 分钟成交额，每次最多 31 个自然日，仅保存 `tushare_etf_mins` 日内曲线。单日优先腾讯，未覆盖的日期可转用 Tushare。当天 15:05 后可回刷。参考快照只用于复盘和标明来源的历史基准，不回灌业务库。

行情看板（SKILL.md「行情看板」）经公开 API 读历史和非报价数据：`index_ew_pe`（三个指数）、`a_turnover_concentration`、`index_daily`（`000001.SH`、`000300.SH`、`399006.SZ`、`H11001.CSI`）、`index_global`（`IXIC`、`SPX`）、`global_asset_daily`（`OIL`、`BTCUSD`）、`fx_daily`（`XAUUSD.FXCM`、`USDCNH.FXCM`）、`usd_index_daily`、`yc_cb`（`1001.CB`、`curve_type=0`，2、3、10 年）、`cn_credit_curve`（AAA 中票 3 年，没有时退回 AA+）、`cn_repo_fixing`（`FDR007`）、`cn_cpi`、`cn_ppi`、`cn_pmi`、`cn_m`、`moneyflow_ind_dc`（行业）、`index_dailybasic`（`pe_ttm`）、`industry_peer_valuation`（申万一级）、`sina_flash_news`（近 7 天标题），盘中行业资金流读 `rt_sector_flow`，沪深大盘资金流读 `rt_market_flow`。可选 `rt_sw_participation` 汇总申万一级盘中参与度。新增的 `dashboard_flow.FLOW_SPECS` 使用 `sw_industry_rotation`、`etf_share_size`、`fund_adj`、`moneyflow_mkt_dc`。改这些表的列或代码前先看 `financedb/dashboard_data.py` 的 `series_specs()`。

2026-12-14 起，全球市场页实时报价不读表，浏览器直连腾讯 `sh000001`、`sh000300`、`sz399006`、`usIXIC`、`usINX` 和黄金价格网 `jin.js` 的 `hf_XAU`、`hf_OIL`。比特币只显示 `global_asset_daily.BTCUSD` 的新浪指数日线，不混用交易所现货；中证全债和组合也只显示日线。`rt_idx_k`、`rt_global_idx`、`rt_precious`、`rt_global_quote` 仍供旧 `/api/live` 兼容端点使用，原表和授权不变。

看板各序列的缓存长度见 SKILL.md「行情看板」（2026-12-14 起）：收盘价、等权 PE、整体法 PE、成交额集中度、行业估值缓存表里的全部历史，行业排名默认按近 10 年整体法 PE-TTM 分位，另有近 5 年及全部历史，位置分位要近 10 年；国债曲线和信用利差 24 个月；FDR007 3 个月；美元指数、离岸人民币和月度宏观 60 个月。所以为看板回刷时，`index_daily`、`index_global`、`global_asset_daily`、`fx_daily`（`XAUUSD.FXCM`）至少补到最新日往前 10 年，能更早就更早（波动、动量分位用全部历史）；`index_ew_pe`、`a_turnover_concentration`、`industry_peer_valuation` 补到表的 `history_start`；`yc_cb`、`cn_credit_curve` 只要近 2 年，不用为看板回刷更早。
