"""Exercise both dashboard jobs without a server or production credentials."""

from pathlib import Path
import shutil
import subprocess
import unittest


STATIC = Path(__file__).resolve().parents[1] / "financedb" / "static"


DOM_FIXTURE = r"""
const assert = require("node:assert/strict"), fs = require("node:fs");
const assets = process.argv[1];
const elements = new Map();
class Node {
  constructor() { this.children = []; this.dataset = {}; this.classList = {toggle() {}}; }
  append(...children) {this.children.push(...children);}
  replaceChildren(...children) {this.children = children;}
  setAttribute(k, v) {this[k] = v;}
  addEventListener(k, listener) {this[k] = listener;}
}
function tag() {
  return new Node();
}
for (const [, id] of fs.readFileSync(assets + "/index.html", "utf8").matchAll(/ id="([^"]+)"/g)) {
  elements.set(id, tag());
}
const document = {getElementById: id => elements.get(id), createElement: tag};
const location = {search: ""}, window = {setInterval() {}, addEventListener() {}};
const tableScheduleFilter = require(assets + "/table-schedule-filter.js");
const queryKeyStorage = {listen() {}}, fetch = () => new Promise(() => {});
require("node:vm").runInThisContext(fs.readFileSync(assets + "/app.js", "utf8"), {filename: "app.js"});
const calls = [];

// Isolate unrelated panels. Keep the actual repair renderer, event handlers and POST lifecycle.
app.config = {demo: false};
renderOperations = state => {app.ops = state; renderDashboardCheck(state); renderDashboardRepair(state);};
request = async (path, options) => {
  calls.push([path, options.method, options.body]);
  const status = path.includes("/stop?") ? "stopping" : "queued";
  const field = app.ops.dashboard_check ? "dashboard_check" : "dashboard_repair";
  return {...app.ops, [field]: {...app.ops[field], status}};
};
"""


@unittest.skipUnless(shutil.which("node"), "node not installed")
class RepairPanelTest(unittest.TestCase):
    def run_js(self, assertions):
        result = subprocess.run(["node", "-e", DOM_FIXTURE + assertions, str(STATIC)],
                                capture_output=True, text=True, timeout=15)
        self.assertEqual((result.returncode, result.stdout.strip()), (0, "done"), result.stderr)

    def test_one_click_progress_stop_resume_and_completed_lock(self):
        self.run_js(r"""
const get = name => elements.get("dashboard-repair-" + name);
const click = name => get(name).click();
const render = (status, extra = {}, has_token = true) => renderOperations({has_token,
  dashboard_repair: {id: "run/1", status, total: 22, completed: 6, progress: 29, current: "核对指数", ...extra}});
(async () => {
  renderOperations({});
  assert.equal(get("panel").hidden, true);
  render("idle", {}, false);
  assert(get("start").disabled);
  render("idle");
  assert(get("report").hidden);
  await Promise.all([click("start"), click("start")]);
  assert.deepEqual(calls, [["/ops/jobs/dashboard-repair", "POST", undefined]]);
  assert.equal(get("state").textContent, "排队中");
  assert(get("start").hidden && !get("stop").disabled);
  render("running");
  assert.equal(get("progress").value, 29);
  assert.equal(get("percent").textContent, "29%");
  assert.equal(get("current").textContent, "核对指数");
  assert.equal(get("count").textContent, "已完成 6 / 22 步");
  await click("stop");
  assert.deepEqual(calls[1], ["/ops/jobs/stop?job_id=run%2F1", "POST", undefined]);
  assert(get("stop").disabled);
  for (const status of ["cancelled", "interrupted", "failed", "partial"]) {
    render(status, {issues: ["<b>上游缺报</b>"]});
    assert.equal(get("list").children[0].textContent, "<b>上游缺报</b>");
    assert(!get("start").hidden && !get("start").disabled);
  }
  await click("start");
  assert.deepEqual(calls[2], calls[0]);
  render("complete", {completed: 22, progress: 100});
  assert.equal(get("percent").textContent, "100%");
  assert(get("start").hidden && get("stop").hidden && get("issues").hidden);
  await click("start");
  assert.equal(calls.length, 3);
  console.log("done");
})().catch(e => {console.error(e); process.exitCode = 1;});
""")

    def test_repair_separates_blockers_from_warnings_and_does_not_claim_completion_while_waiting(self):
        self.run_js(r"""
const get = name => elements.get("dashboard-repair-" + name);
const gold = "黄金 GMT 日期未对齐", m2 = "M2 同比缺少 2026-11";
const render = fields => renderOperations({has_token:true, dashboard_repair:{
  id:"run-2", status:"partial", total:22, completed:20, progress:90, issues:[gold, m2],
  warnings:[gold], blockers:[m2], ...fields}});
render({});
assert.equal(get("blockers").hidden, false);
assert.deepEqual(get("blocker-list").children.map(li => li.textContent), [m2]);
assert.deepEqual(get("list").children.map(li => li.textContent), [gold]);
assert.match(get("summary").textContent, /不影响完成/);
assert.match(get("current").textContent, /最终校验/);
assert.equal(get("start").textContent, "重试未完成步骤");
render({waiting_for_source:{dataset:"cn_m", month:"2026-11"}, message:"Tushare 未返回 2026-11"});
assert.equal(get("state").textContent, "待上游更新");
assert.equal(get("count").textContent, "已通过 20 / 22 步");
assert.equal(get("percent").textContent, "90%");
assert.equal(get("message").textContent, "Tushare 未返回 2026-11");
assert.equal(get("start").textContent, "复核并补采 M2");
assert(!get("start").disabled && get("stop").hidden && get("blockers").hidden);
render({status:"complete", completed:22, progress:100, issues:[gold], blockers:[]});
assert.equal(get("progress").value, 100);
assert(get("start").hidden && get("blockers").hidden && !get("issues").hidden);
assert.equal(get("current").textContent, "");
assert.equal(calls.length, 0);
console.log("done");
""")

    def test_check_is_read_only_and_reusable_and_fix_is_bound_to_current_report(self):
        self.run_js(r"""
const get = name => elements.get("dashboard-check-" + name);
const render = (status, extra = {}, has_token = true, once = "idle") => renderOperations({
  has_token, dashboard_repair: {status: once}, dashboard_check: {
    id: "recent/1", status, total: 1, completed: 1, progress: 100, mode: "check", ...extra}});
const report = {
  can_fix: true, check_id: "report/1", start: "2026-11-15", end: "2026-12-14",
  gaps: [{title: "指数日线行情", date: "2026-11-27", code: "000300.SH", reason: "无收盘价"},
         {dataset_id: "cn_m", date: "2026-11", reason: "<b>无记录</b>"}],
  issues: ["上游尚未发布"]};
(async () => {
  render("idle", {}, true, "running");
  assert(get("start").disabled);
  render("idle", {}, false);
  assert(!get("start").disabled && get("fix").hidden);
  await get("start").click();
  assert.deepEqual(calls, [["/ops/jobs/dashboard-check", "POST", undefined]]);
  assert(elements.get("dashboard-repair-start").disabled);
  render("complete", report, false);
  assert.equal(get("state").textContent, "确认缺失 2 处");
  assert.match(get("summary").textContent, /待核实 · 不自动修复/);
  const rows = get("gaps").children[0].children[1].children;
  assert.deepEqual(rows.map(row => row.children.map(cell => cell.textContent)), [
    ["指数日线行情", "2026-11-27", "000300.SH", "无收盘价"], ["cn_m", "2026-11", "当月", "<b>无记录</b>"]]);
  assert(!get("issues").hidden && get("fix").disabled && !get("start").disabled);
  render("complete", {...report, can_fix: false});
  assert(get("fix").disabled);
  render("complete", {...report, check_id: "new-report"});
  assert(!get("fix").disabled);
  await get("fix").click();
  assert.deepEqual(calls[1], ["/ops/jobs/dashboard-fix", "POST", JSON.stringify({check_id: "new-report"})]);
  render("running", {mode: "fix"});
  assert(get("start").hidden && get("fix").hidden);
  await get("stop").click();
  assert.equal(calls[2][0], "/ops/jobs/stop?job_id=recent%2F1");
  for (const status of ["cancelled", "interrupted", "failed", "complete"]) {
    render(status, {issues: ["仅提示"]});
    assert(!get("start").disabled && get("fix").hidden && get("gaps").hidden);
  }
  await get("start").click();
  assert.deepEqual(calls[3], calls[0]);
  console.log("done");
})().catch(e => {console.error(e); process.exitCode = 1;});
""")

    def test_combined_panel_preserves_snapshot_and_table_refresh_progress(self):
        self.run_js(r"""
assert(!elements.has("freshness-scan"));
const report = {checked: 2, snapshot_tables: [], unknown_tables: [], stale_tables: [
  {dataset_id:"stock_basic", retention:"current_entity", title:"股票列表"},
  {dataset_id:"daily", retention:"history", title:"日线行情"},
]};
const state = {has_token:true, dashboard_check:{id:"check-id", status:"complete", freshness:report}};
renderFreshness(state);
const results = elements.get("freshness-results");
assert.equal(elements.get("freshness-report").hidden, false);
assert.equal(elements.get("freshness-summary").textContent, "最新入库日期与名录同步 · 2 张表待刷新");
assert.deepEqual(results.children[0].children[1].children.map(row => row.children[5].children[0].textContent),
  ["同步名录", "单表刷新"]);
// A single-table refresh completed. Polling the original check should keep this newer result.
setFreshnessReport({...report, stale_tables: []});
renderFreshness(state);
assert.equal(results.children[0].textContent, "本次检测未发现需要刷新的数据表。");
renderFreshness({...state, dashboard_check:{...state.dashboard_check, id:"next-check"}});
assert.equal(app.freshness.stale_tables.length, 2);
console.log("done");
""")

    def test_manual_ranges_prefill_exact_table_and_code_without_submitting_or_enlarging_fix(self):
        self.run_js(r"""
Node.prototype.dispatchEvent = function (event) { this[event.type](event); };
Node.prototype.scrollIntoView = () => {};
const get = name => elements.get("history-backfill-" + name);
get("codes").value = "";
app.historyTree = [
  {title: "指数", children: [{dataset_id:"index_daily", title:"指数日线", code_list:{param:"ts_code"}}]},
  {title: "派生指标", group:"computed", children:[{dataset_id:"sw_industry_rotation", title:"轮动",
    needs_token:false, code_list:{reason:"按日期采集"}}]}];
const manual = [
  {dataset_id:"index_daily", code:"H11001.CSI", start:"2025-12-22", end:"2025-12-22", reason:"请核对"},
  {dataset_id:"sw_industry_rotation", code:"", start:"2022-12-22", end:"2025-12-22", reason:"核对历史"}];
const render = check_id => renderOperations({has_token:false, dashboard_check:{
  status:"complete", check_id, manual, can_fix:true, needs_token:false,
  gaps:[{dataset_id:"usd_index_daily", date:"2025-12-22", reason:"涨跌幅"}]}});
render("first");
assert(!elements.get("dashboard-check-fix").disabled);
const rows = elements.get("dashboard-manual-rows").children[0].children[1].children;
const select = i => rows[i].children[3].children[0].onclick();
select(0);
assert.equal(app.historyTable.dataset_id, "index_daily");
assert.equal(get("codes").value, "H11001.CSI");
assert(get("submit").disabled);
select(1);
assert.equal(app.historyTable.dataset_id, "sw_industry_rotation");
assert.equal(get("codes").value, "");
assert.equal(get("start").value, "2022-12-22");
assert.equal(get("end").value, "2025-12-22");
assert(!get("submit").disabled);
render("later");
select(0);
assert.equal(app.historyTable.dataset_id, "sw_industry_rotation");
assert.equal(calls.length, 2);
assert(calls.every(([path]) => path.endsWith("/coverage")));
console.log("done");
""")
