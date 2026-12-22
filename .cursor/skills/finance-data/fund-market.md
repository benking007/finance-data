# 东财基金：申赎、分类、货基收益与拆分

只复用 ifund 的来源和口径，不依赖 ifund 服务、AkShare、浏览器或 JS 运行时。`fund_market.query` 按 profile 的 `id` 分派。请求走 `OfficialClient._send`，固定 HTTPS 地址，禁止重定向。`provider=official` 指采集通道，不表示东财是监管机构或已授权。已用公开样本核对申赎和分类的响应格式。实际覆盖取决于当日主档，历史深度、限流、采集和再分发权限仍需单独确认。

## 身份契约

- 四表都依赖 `fund_basic`。共享层用**完整主档**核验同六位代码只有一个角色，且 `market=O` 对应 `.OF`、`market=E` 对应 `.SH` 或 `.SZ`。不可先按后缀、状态或类型过滤再判断唯一性。没有主档、身份冲突都不猜。
- 两张全量快照在适配器内先核验整批，返回东财六位 `fund_code`（保留前导零），**由共享层补齐 `ts_code` 后才能落表**。业务键都是 `ts_code × observed_at`；一次响应共用一个北京时间戳。查当前批次用整张表最近一次有效 `observed_at`，不能对每个代码取最近一行拼接。旧批次不是公告、生效或变更历史。
- 无法唯一匹配的代码写入 `fund.identity_unmatched` 日志。仅发布身份已核验样本并提示覆盖缺口。旧代码身份不明、换市场或缺失超过半数时保留整批。其余退出需在下一次独立观测中确认缺失集合相同。
- 历史分片使用完整 `ts_code`，仅向东财发送其中六位，结果保留原完整代码。**`fund_money_income` 只接受当前 `fund_basic.fund_type` 精确为 `货币型` 或 `货币市场型`**。白名单设在 `request.code_source_filters`；手填代码会绕过规划过滤，必须由共享层在发请求前再次核验。不要用名称、`invest_type`、细分类或数值大小推断。ifund 对自己的分类用前缀匹配；这里不扩展到带后缀的类别。当前主档不证明历史期间没有转型。`fund_split` 不限基金类型。

## 四表口径

目录显示「公募基金（第三方）」。均按自然日调度，配置发布时间为北京时间 08:30。两张快照各一请求，仅保留最近一个完整观察批次，整批替换，不支持单表历史回刷。两张历史表次日采到昨天，探测下界沿用 `fund_nav` 的 1990-01-01，不是已验证的历史起点。

| 表 | 来源和检查 |
| --- | --- |
| `fund_purchase_status`（238） | `Fund_JJJZ_Data.aspx`，`t=8`，按代码排序，一次请求 `1,50000`。只解析 `var reData` 字面量，页数、当前页都是 1，实收数等于 `record` 且在 1–50000；13 列、代码唯一。单条状态缺失留空，申购或赎回整列缺失则拒绝发布。按从 0 开始的索引取 5 申购、6 赎回原文，9 日累计申购限额（元），不拿购买起点或净值日期顶。空值和横线为空，明确的 0 保留。没有赎回限额证据。 |
| `fund_classification` | `fundcode_search.js` 的 `var r`，1–100000 行、每行 5 列、代码唯一，取简称和原类型；未给类型保留空值，不从简称猜 FOF，不覆盖主档。全部无类型失败。源没有独立总数，只能验证收到的字典，不能证明覆盖全市场。 |
| `fund_money_income`（247） | `f10/lsjz`，`ts_code × income_date`，366 天一窗，每页 20 条，每窗 1–19 次请求；增量回看 10 天。`FSRQ` 收益日，`DWJZ` 万份收益（元/万份），`LJJZ` 七日年化（%，`1.5` 和 `1.5%` 均入 1.5），不写净值。允许单项为空、零和负值，不补休息日。要求 `ErrCode=0`、`Data.LSJZList` 与 `TotalCount` 一致；空数组且总数 0 才是空窗。检查页码、页长和代码回显（若有）、总数稳定、日期不重复且在窗内。上游适配器不保证回显代码；主档校验和单代码请求不能排除未回显的上游错配。 |
| `fund_split`（257） | `fhsp_六位代码.html`，每代码每窗读完整 F10 页后裁窗，36525 天一窗；增量回看 31 天。`ts_code × ex_date`，只存拆分；核对标题代码、唯一四列拆分表，原类型、原比例和旧 1 份对应的新份数 X。只认正数 `1:X` 或 `1：X`，同日重复失败。仅明确「暂无拆分信息!」或完整表中无窗内事件才记空；空壳、缺表或 404 不算空。不混现金分红，不重算复权。 |

## 依据与验收

- ifund `ba9c384`：[申赎全量](https://github.com/benking007/ifund/blob/ba9c384c217623f3bd19e03b046f9944fde1ef44/backend/app/open_data/product_additional.py#L84-L113)、[分类](https://github.com/benking007/ifund/blob/ba9c384c217623f3bd19e03b046f9944fde1ef44/backend/app/open_data/product_base.py#L140-L181)、[货基类型](https://github.com/benking007/ifund/blob/ba9c384c217623f3bd19e03b046f9944fde1ef44/backend/app/open_data/product_universe.py#L35-L66)、[货基收益](https://github.com/benking007/ifund/blob/ba9c384c217623f3bd19e03b046f9944fde1ef44/backend/app/open_data/product_collectors.py#L157-L165)、[拆分](https://github.com/benking007/ifund/blob/ba9c384c217623f3bd19e03b046f9944fde1ef44/backend/app/open_data/product_base.py#L336-L379)。
- AkShare：[申赎及分类列序](https://github.com/akfamily/akshare/blob/681b6468e3ee7e683af440a40189e713376863d6/akshare/fund/fund_em.py#L152-L232)、[旧版 `fund_money_fund_info_em`](https://github.com/akfamily/akshare/blob/0f420a23bc274435f1ec1b92d4a2dbfabec1c196/akshare/fund/fund_em.py#L566-L622) 与 [新版 `fund_money_yield_hist_em`](https://github.com/akfamily/akshare/blob/681b6468e3ee7e683af440a40189e713376863d6/akshare/fund/fund_em.py#L737-L787)。两版示例均传空起止日；本适配器传非空日期，若返回窗外行整窗失败，不能据合成测试认定服务端支持日期过滤。
- 离线测试 `tests.test_fund_market`。集成测试另覆盖无匹配、同号多角色、市场错配、显式传入非货基，以及快照补齐 `ts_code`。表默认可采集。在工作台核验主档、观察批次及少量完整代码短窗，核对分页和单位后再扩大范围。公开读取仍在开放站点 `/admin/users` 按用户授予，保留原勾选。
