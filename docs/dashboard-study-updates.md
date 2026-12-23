# 更新红利榜和美联储会议概率

看板默认展示有日期的参考快照。取得数据使用和对外展示授权后，可以让现有导出任务定期提供 JSON 文件。看板只读这些文件，不连接数据商，也不写业务库。

## 部署与核验

1. 将导出目录以只读方式提供给看板服务，设置 `FINANCEDB_DASHBOARD_STUDY_DIR` 为该目录的绝对路径。目录和文件均不得使用符号链接。更改环境变量后重启看板服务。
2. 按下文格式生成 UTF-8 JSON，每份不超过 64 KiB。先写临时文件，再原子改名。每个专题每天保留一份完整文件，并保留上次有效文件。文件名中的日期必须与 `asOf` 一致。不要在文件中存放密钥。
3. 服务在下一轮看板同步时读取文件，已打开的专题每 10 分钟查询一次看板。可通过 `/api/studies/dividend` 的 `dividend.asOf` 和 `/api/studies/fedscope` 的 `fedwatch.asOf` 核对生效日期。原始附件仍在各自的 `/reference` 路径。

只使用晚于参考读数且不晚于当地当天的批次。最新文件未通过核验时，服务向前查找有效文件，页面提示核对日期，响应中的 `exportWarning` 为 `true`。没有可用文件时展示原始快照。目录不可读时也会回到原始快照。撤下全部更新文件或取消目录配置即可停止使用授权批次。

## 红利榜

文件名为 `dividend-YYYY-MM-DD.json`，日期按北京时间。以下为格式示例，省略了其余 45 个指数，不能直接发布。

```json
{
  "asOf": "2026-12-21",
  "source": "iFinD + Wind",
  "metric": "index_gross_yield_pct_5y_percentile",
  "indices": [
    {"name": "中证红利", "gross": 4.2, "percentile": 33.0}
  ]
}
```

- 来源可填 `iFinD`、`Wind` 或 `iFinD + Wind`。按 `/api/studies/dividend/reference` 中的 46 个指数全名逐一匹配，不能重名、增删或混用不同日期。
- `gross` 为指数税前股息率，4.2 表示 4.2%。`percentile` 为同口径近五年分位，33 表示第 33 百分位。两者范围均为 0 至 100。只允许原快照中缺股息率的指数继续将该项留为 `null`，只有原标记为历史不足的指数可将分位留为 `null`。缺股息率时必须同时留空分位。
- 导出方应核实指数身份、股息率口径、统计日和历史长度。请勿用个股股息率、基金分红率或不同时间窗的分位替代。看板按新批次重算到手股息率和排名，费用、权重、基金规模和业绩仍以标注的参考快照为准。

## CME FedWatch

文件名为 `fedwatch-YYYY-MM-DD.json`，观察日和决议日按美东时间。以下数字仅演示格式。

```json
{
  "asOf": "2026-12-21",
  "source": "CME FedWatch",
  "metric": "target_range_probability_pct",
  "meeting": "2027-01-27",
  "ranges": [
    {"lowerBp": 350, "upperBp": 375, "probability": 40.0},
    {"lowerBp": 375, "upperBp": 400, "probability": 60.0}
  ]
}
```

每份文件只含一次会议的完整目标利率分布，决议日须晚于观察日。上下限为整数基点，350 至 375 表示 3.50% 至 3.75%。每档宽 25 个基点，最多 32 档，区间不得重叠。概率按百分数填写，合计与 100% 相差不得超过 0.1 个百分点。看板不归一化、不把不同会议的概率连线，也不改写历史简报。

导出方请按 [CME FedWatch](https://www.cmegroup.com/markets/interest-rates/cme-fedwatch-tool) 的会议和观察日核对原始记录。这里展示期货隐含概率，不将联邦基金有效利率当作未来会议概率。
