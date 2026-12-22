# 公募基金：东财披露

对照 [ifund ba9c384](https://github.com/benking007/ifund/tree/ba9c384c217623f3bd19e03b046f9944fde1ef44/backend/app/open_data) 的 `product_eastmoney`、`product_additional`、`product_base._holdings`、`product_collectors` 和 `product_reports.report_index`。持仓、公告同时核对 AkShare [持仓](https://github.com/akfamily/akshare/blob/main/akshare/fund/fund_portfolio_em.py)与[公告](https://github.com/akfamily/akshare/blob/main/akshare/fund/fund_announcement_em.py)的原始请求。仅迁移采集能力，不导入 ifund 库，不依赖 ifund 或 AkShare 运行。`provider=official`指本库采集通道，东方财富不是发行人，未确认采集或再分发授权。

## 范围和业务键

`catalog/fund_disclosure_profiles.json` 每表一项，`financedb.fund_disclosure.query(client, profile, params, cancelled)` 按 `id` 分派，固定 HTTPS 地址，经 `OfficialClient._send`，不跟随重定向、不执行网页脚本、不下载 PDF。**共享入口须先核验 `fund_basic` 的 E/O × D/I/L 六片、市场与后缀匹配、六位代码唯一，包括指定代码回刷。** 单片 `ts_code` 必须为六位加 `.OF`、`.SH` 或 `.SZ`。只在发请求时取六位；返回保留完整代码。财务、持仓不保证回显基金代码，校验已知回显、报告期和表头，无法据此独立证明返回内容一定属于请求的份额，不能绕过共享校验。当前主档不证明历史归属，多份额共享组合不能相加。

| 数据集（ifund） | 业务键、范围 | 每代码每分片请求量（不含重试） |
| --- | --- | --- |
| `fund_asset_allocation`（259） | `ts_code`，`zcpz` 最新报告期快照。按表头识别五列和六列，未列存托凭证时留空。股票、债券、现金、存托凭证占净值比例（%）；净资产亿元乘 1 亿转元。债券占比可超过 100%，不反算市值。 | 1 次 |
| `fund_industry_allocation`（264） | `ts_code,con_code`，`HYPZ` 按北京时间当年查询，在返回中取最新一期。`con_code` 是东财原行业码 HYDM，不映射申万。按基金整组替换（`current_membership`）；失败保留上次结果，不混入旧行业。行业空表、资产表四舍五入为零都不是无持股证明；不做发行人 PDF 零仓核实。 | 1 次 |
| `fund_financial_indicators`（273） | `ts_code,end_date`，`GetArrayCwzb`；6 月 30 日半年报 I、12 月 31 日年报 F，期间值不拆单季。年份页可带其他年份，核验后按目标期筛选去重。保留十项指标，元、元/份、% 不互换；列错位、同一期版本冲突、列出的年份缺明细均失败。 | 1830 天一窗，先取默认页，再按 `years` 与窗口年份交集逐年取，列表最多 50 年。增量回看 366 天。 |
| `fund_stock_holdings`（258）、`fund_bond_holdings`（261） | 各自 `ts_code,end_date,symbol`，`FundArchivesDatas.aspx` 的 `jjcc` / `zqcc`；季度标签转季末，证券代码保留原文。占基金净值比例（%），**不是** `fund_portfolio.stk_mkv_ratio`。保留原始万元、万股；债券不推数量。股票 `topline=100`，两表都只收网页列示项，不能声称全持仓。 | 各 366 天一窗，按窗内季末所在年份各 1 次，增量回看 185 天。无季末不用请求；空正文或未覆盖目标季末记待核，重复证券仍报错。 |
| `fund_announcements`（223） | `ts_code,ann_id`，`JJGG` 仅分红配送 2、定期报告 3、人事调整 4。以北京时间公告日截窗；保留 `AN` 加 18 位数字的 ID，其他格式待核验。基金名仅保留明确的 `FUNDNAME`。不同编号不推断修订关系；同编号跨类同内容合并类别，冲突失败。 | 14610 天一窗，增量回看 10 天。每窗均读完三类索引，100 条/页，每类最多 20 页，总计 3–60 次；校验页号、总数稳定、编号唯一、基金代码，缺页或超限整片失败。 |

两张快照用 `code_snapshot`，只存当前结果，不按采集日伪造历史。其余四张用 `code_window`，`history_probe_start=1990-01-01` 仅沿用本库基金持仓探测下界，不是最早覆盖日。主档的上市、退市日不是基金存续期，不用于裁剪窗口。所有表默认增量时间 22:00（北京时间），不表示来源在此时发布。`end_date` 是报告期末，不是公告日、复核日或当时可见日。历史表按业务键覆盖，撤回行不自动删除，不能用于还原逐次修订前状态。`--` 等缺数保留空，明确的 0 才写 0。

资产、行业快照拒绝较早的报告期覆盖新值。股债持仓与财务指标保留已核验记录，目标报告期不齐时不记完成，允许相同窗口再次查询。行业缺报告期或明确空列表时保留当前行业组和原观察时间。

## 验收与限制

- `tests/test_fund_disclosure.py` 只用合成响应、`MockTransport` 和内存 SQLite，覆盖身份、分页、版本、错列、单位、日期、快照替换与取消。未访问真实数据，不证明接口可用、历史深度、限流或实际覆盖；无效响应不降级成已核实空仓。
- 共享入口负责注册和主档核验。表默认可采集。在工作台检查主档与完整性；先用少量完整代码和短区间回刷历史，核对单位、缺报、失败分片和请求量，再决定是否扩大范围或打开按表增量。两张快照走按表更新，无单代码历史回刷。全名录请求量按上述数字乘合格代码数与分片数；公告增量也需各类全量分页。按每请求间隔 0.125 秒估算，仅 1 万代码的公告单窗至少 3 万次，单客户端节流约 62.5 分钟，未计网络、重试和共享限制。公开读取仍要在开放站点按用户授权，未授权不能读。
