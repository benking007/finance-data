"""Run the workbench's polling and submission code with a virtual clock and no server."""

import shutil
import subprocess
import unittest

from tests.test_repair_panel import STATIC


PANEL = r"""
const assert = require("node:assert/strict"), fs = require("node:fs");
const assets = process.argv[1], elements = new Map();
class Node {
  constructor() {
    this.children = []; this.dataset = {}; this.classList = {toggle() {}};
    this.value = ""; this.textContent = ""; this.hidden = false;
  }
  get firstChild() {return this.children[0] || null;}
  get lastChild() {return this.children.at(-1);}
  get options() {return this.children;}
  insertBefore(child) {child.parentNode = this; this.append(child);}
  append(...children) {this.children.push(...children);}
  replaceChildren(...children) {this.children = children;}
  setAttribute(k, v) {this[k] = v;}
  addEventListener(k, listener) {this[k] = listener;}
}
for (const [, id] of fs.readFileSync(assets + "/index.html", "utf8").matchAll(/ id="([^"]+)"/g)) {
  elements.set(id, new Node());
}
const document = {getElementById: id => elements.get(id), createElement: () => new Node(), querySelectorAll: () => []};
let tick, now = 0;
Date.now = () => now;
const location = {search: ""}, window = {setInterval(fn, ms) {if (ms === 2000) tick = fn;}, addEventListener() {}};
const timers = new Map();
global.setTimeout = (fn, ms) => {timers.set(fn, ms); return fn;};
global.clearTimeout = fn => timers.delete(fn);
const tableScheduleFilter = require(assets + "/table-schedule-filter.js");
const queryKeyStorage = {listen() {}}, fetch = () => new Promise(() => {});
require("node:vm").runInThisContext(fs.readFileSync(assets + "/app.js", "utf8"), {filename: "app.js"});
app.config = {demo: false, operations: true};
element("settings-panel").hidden = true;
const calls = [], states = [], resets = [], responses = [];
const flush = () => new Promise(resolve => setImmediate(resolve));
const full = (fields = {}) => ({ops_target_id: "A", has_token: true, active_jobs: [],
  target: {kind: "sqlite", status: "ready"}, database: [], ...fields});
request = async (path, options = {}) => {
  calls.push({path, ...options});
  const next = responses.shift();
  if (!next) throw new Error("Unexpected request " + path);
  return typeof next === "function" ? next(options) : next;
};
const read = renderOperations;
renderOperations = (state, progressOnly) => {read(state, progressOnly); states.push(state);};
resetForDatabaseTarget = state => resets.push(state.ops_target_id);
renderRealtime = loadOpsLog = () => {};
renderFullJob = renderHistoryBackfill = renderScheduleCards = () => {};
const paths = () => calls.map(c => c.path);
const fireTimeout = ms => {
  const timer = [...timers].find(([fn, delay]) => delay === ms);
  assert(timer, "timeout not scheduled"); timer[0]();
};
const stuck = ({signal}) => new Promise((resolve, reject) => {
  signal.addEventListener("abort", () => reject(new Error("aborted")));
});
(async () => {
"""


@unittest.skipUnless(shutil.which("node"), "node not installed")
class OpsPollingTest(unittest.TestCase):
    def run_js(self, body):
        source = PANEL + body + r"""
assert.equal(timers.size, 0);
assert.equal(responses.length, 0);
console.log("done");
})().catch(error => {console.error(error); process.exitCode = 1;});
"""
        result = subprocess.run(["node", "-e", source, str(STATIC)], capture_output=True, text=True, timeout=10)
        self.assertEqual((result.returncode, result.stdout.strip()), (0, "done"), result.stderr)

    def test_idle_full_manual_hidden_and_stats_first_load(self):
        self.run_js(r"""
const tables = {fund_sources: [{dataset_id:"fund", strategy:"snapshot"}], retired_datasets:[{dataset_id:"old"}]};
responses.push(full({...tables, status_refresh:{refreshing:true, updated_at:null}}));
await pollOperations();
assert.match(element("ops-last-refresh").textContent, /上次刷新.*统计更新中/);
const cells = id => element(id).children[0].children[1].firstChild.children.map(cell => cell.textContent);
assert.deepEqual(cells("fund-sources").slice(4, 6), ["等待统计", "等待统计"]);
assert.deepEqual(cells("retired-datasets").slice(3, 5), ["等待统计", "等待统计"]);
now = 2000;
responses.push(full({...tables, status_refresh:{stale:true, updated_at:"2026-12-14T11:33:10Z"}}));
tick(); await flush();
assert.equal(cells("fund-sources")[4], "0");
assert.match(element("ops-last-refresh").textContent, /统计待更新.*统计时间/);
for (now = 4000; now <= 10000; now += 2000) tick();
assert.equal(calls.length, 2);
document.hidden = true; tick(); await flush();
assert.equal(calls.length, 2);
document.hidden = false; responses.push(full()); tick(); await flush();
responses.push(full()); element("ops-refresh").click(); await flush();
assert.deepEqual(paths(), Array(4).fill("/ops/state"));
""")

    def test_legacy_jobs_still_guard_target_changes_without_panels(self):
        self.run_js(r"""
assert(!element("data-audit-form") && !element("code-migration-panel"));
const target = element("database-target-submit");
renderOperations(full({data_audit:{id:"old", status:"repairing"}}));
assert(target.disabled && element("clear-token").disabled);
assert(jobBlockedReason(app.ops, "offline"));
renderOperations(full({code_migrations:[{id:"legacy", run:{status:"running"}}]}));
assert(target.disabled);
assert(!element("clear-token").disabled);
renderOperations(full({code_migrations:[{id:"legacy", run:{status:"complete"}}]}));
assert(!target.disabled);
assert.deepEqual(paths(), []);
""")

    def test_progress_updates_visible_table_and_resyncs_on_completion_or_target_change(self):
        self.run_js(r"""
const job = completed => ({id:"J", status:"running", datasets:[{dataset_id:"daily", status:"running", completed, planned:5}]});
const schedules = [{dataset_id:"daily", category:"daily", enabled:true, active_job_id:"J", calendar_pending:true}];
const history = [{id:"J", status:"running", message:"running"}, {id:"old", status:"complete"}];
responses.push(full({active_jobs:[job(1)], incremental_jobs:[job(1)], table_schedules:schedules, history}));
await pollOperations();
const row = app.tableScheduleRows.get("daily");
assert.equal(row.next.textContent, "等待读取日历");
assert.match(row.progressSummary.textContent, /1 \/ 5/);
now = 2000;
const alias = {id:"J", status:"running", mode:"incremental", lane:"incremental"};
responses.push({ops_target_id:"A", active_jobs:[alias], incremental_job:alias, job:alias,
  incremental_jobs:[job(2)], history:[{id:"J"}], offline_job:{id:"off", is_full:true}, full_job:null});
await pollOperations();
assert.equal(app.ops.history, history);
assert.equal(app.ops.full_job, app.ops.offline_job);
assert.equal(app.ops.incremental_job.datasets[0].completed, 2);
assert.equal(app.ops.table_schedules, schedules);
assert.equal(app.ops.target.kind, "sqlite");
assert.match(row.progressSummary.textContent, /2 \/ 5/);
assert.equal(row.next.textContent, "等待读取日历");
now = 4000;
responses.push({ops_target_id:"A", active_jobs:[]}, full({active_jobs:[job(3)]}));
await pollOperations();
now = 6000;
responses.push({ops_target_id:"B", active_jobs:[job(4)]}, full({ops_target_id:"B"}));
await pollOperations();
assert.deepEqual(paths(), ["/ops/state", "/ops/progress", "/ops/progress", "/ops/state", "/ops/progress", "/ops/state"]);
assert.deepEqual(resets, ["B"]);
assert.deepEqual(states.map(s => s.ops_target_id), ["A", "A", "A", "B"]);
assert.equal(app.ops.table_schedules, undefined);
""")

    def test_busy_polls_progress_until_periodic_full_or_a_new_job(self):
        self.run_js(r"""
const active = {ops_target_id:"A", active_jobs:[{id:"J", status:"running"}]};
responses.push(full(active), active, active, active, active, full(active));
for (now = 0; now <= 10000; now += 2000) await pollOperations();
assert.deepEqual(paths(), ["/ops/state", ...Array(4).fill("/ops/progress"), "/ops/state"]);
const next = full({active_jobs:[...active.active_jobs, {id:"K", status:"queued"}]});
responses.push(next, next);
await pollOperations();
assert.deepEqual(paths().slice(-2), ["/ops/progress", "/ops/state"]);
assert.equal(app.ops.active_jobs[1].id, "K");
""")

    def test_finished_check_report_is_reused_until_check_id_changes(self):
        self.run_js(r"""
const active = {ops_target_id:"A", active_jobs:[{id:"J", status:"running"}]};
const report = {id:"one", status:"complete", check_id:"one", can_fix:true,
                gaps:[{dataset_id:"daily", date:"2026-12-11", code:"", reason:"缺数据"}]};
responses.push(full({...active, dashboard_check:report}), {...active, dashboard_check:{id:"one", status:"complete"}});
await pollOperations();
await pollOperations();
assert.equal(app.ops.dashboard_check, report);
assert(!element("dashboard-check-fix").disabled);
const done = {id:"two", status:"complete", check_id:"two", gaps:[]};
responses.push({...active, dashboard_check:{id:"two", status:"complete"}}, full({...active, dashboard_check:done}));
await pollOperations();
assert.equal(app.ops.dashboard_check, done);
assert(element("dashboard-check-fix").disabled);
assert.deepEqual(paths(), ["/ops/state", "/ops/progress", "/ops/progress", "/ops/state"]);
""")

    def test_returning_a_full_snapshot_unlocks_batch_and_dashboard_controls(self):
        self.run_js(r"""
const state = full({dashboard_check:{status:"idle"}, table_schedules:[{dataset_id:"daily", category:"daily"}]});
app.targetSubmitting = true;
responses.push(state);
await performOperation("/ops/database-target", "POST", {kind:"sqlite"}, "已保存");
assert(!element("dashboard-check-start").disabled);
assert(!element("table-schedule-run-all").disabled);
""")

    def test_timeout_single_flight_exponential_retry_and_recovery_keeps_action_feedback(self):
        self.run_js(r"""
feedback("ops-status", "已提交。");
responses.push(stuck);
const first = pollOperations();
for (now = 2000; now < 15000; now += 2000) tick();
assert.equal(calls.length, 1);
now = 15000; fireTimeout(15000); await first;
assert.match(element("ops-poll-status").textContent, /超时.*2 秒/);
for (const seconds of [4, 8, 16, 30, 30]) {
  const before = calls.length;
  now = opsPoll.retryAt - 1; await pollOperations();
  assert.equal(calls.length, before);
  now++; responses.push(() => {throw new Error("busy");}); await pollOperations();
  assert.equal(opsPoll.retryAt, now + seconds * 1000);
}
responses.push(full()); element("ops-refresh").click(); await flush();
assert.equal(opsPoll.failures, 0);
assert.equal(element("ops-poll-status").textContent, "");
assert.equal(element("ops-status").textContent, "已提交。");
assert.match(element("ops-last-refresh").textContent, /上次刷新/);
""")

    def test_accepted_job_survives_slow_failed_read_and_cannot_be_posted_twice(self):
        self.run_js(r"""
applyOperations(full({dashboard_repair:{status:"idle"}, dashboard_check:{status:"idle"}}));
const start = element("dashboard-repair-start");
let resolveOld;
responses.push(() => new Promise(resolve => {resolveOld = resolve;}));
const old = pollOperations(true);
responses.push({accepted:true, job_id:"job-7"}, stuck);
await Promise.all([start.click(), start.click()]);
assert(calls[0].signal.aborted);
assert.equal(calls[1].headers.Prefer, "return=minimal");
assert.equal(calls[1].method, "POST");
assert.match(element("dashboard-repair-feedback").textContent, /job-7/);
assert(!app.opsBusy);
assert(element("dashboard-check-start").disabled);
assert.equal(await performOperation("/ops/jobs/dashboard-check", "POST"), false);
resolveOld(full({ops_target_id:"B"})); await old;
assert.equal(app.ops.ops_target_id, "A");
fireTimeout(15000); await flush();
assert.match(element("ops-poll-status").textContent, /超时/);
assert.match(element("dashboard-repair-feedback").textContent, /job-7/);
await start.click();
await performOperation("/ops/jobs/dashboard-repair", "POST");
now = opsPoll.retryAt;
responses.push(full({dashboard_repair:{status:"running", id:"job-7", issues:[]}}));
await pollOperations();
assert.deepEqual(paths(), ["/ops/state", "/ops/jobs/dashboard-repair", "/ops/state", "/ops/state"]);
assert.equal(element("ops-poll-status").textContent, "");
assert.match(element("dashboard-repair-feedback").textContent, /job-7/);
assert(start.hidden);
responses.push(full({dashboard_repair:{status:"partial", id:"job-7", total:22, completed:20,
  waiting_for_source:{dataset:"cn_m", month:"2026-11"}, message:"2026-11 的 M2 同比仍缺失。"}}));
await pollOperations(true);
assert.equal(element("dashboard-repair-feedback").textContent, "本次任务编号 job-7");
assert.equal(element("dashboard-repair-state").textContent, "待上游更新");
assert(!start.hidden && !start.disabled);
assert.equal(calls.filter(c => c.method === "POST").length, 1);
""")

    def test_ambiguous_submit_timeout_only_retries_reads_and_releases_after_sync(self):
        self.run_js(r"""
applyOperations(full());
responses.push(stuck, stuck);
const post = () => performOperation("/ops/jobs", "POST", {mode:"history"}, "已受理。");
const first = post();
fireTimeout(30000);
assert.equal(await first, false);
assert.match(element("ops-status").textContent, /请勿重复提交/);
assert.equal(await post(), false);
fireTimeout(15000); await flush();
assert.equal(await post(), false);
responses.push(full());
now = opsPoll.retryAt; await pollOperations();
assert.deepEqual(paths(), ["/ops/jobs", "/ops/state", "/ops/state"]);
assert.match(element("ops-status").textContent, /状态已刷新.*核对运行记录/);
assert.equal(opsPoll.submitted.size, 0);
responses.push({accepted:true, job_id:"next"}, full());
assert(await post()); await flush();
assert.match(element("ops-status").textContent, /next/);
""")

    def test_minimal_launch_headers_batch_ids_and_legacy_stop(self):
        self.run_js(r"""
for (const path of ["/ops/jobs", "/ops/jobs/history-backfill", "/ops/jobs/dashboard-check",
    "/ops/jobs/dashboard-fix", "/ops/category-jobs", "/ops/table-jobs", "/ops/realtime/refresh"]) {
  responses.push({accepted:true, job_id:"single"}, full());
  assert(await performOperation(path, "POST", {dataset_id:"daily"}, "已提交。"));
  await flush();
  assert.equal(calls.at(-2).headers.Prefer, "return=minimal");
  assert.equal(calls.at(-1).path, "/ops/state");
  assert.match(element("ops-status").textContent, /single/);
}
responses.push({accepted:true, batch:{started:["daily"], skipped:["other"], job_ids:["batch-9"]}}, full());
await submitTableBatch(["daily", "other"]); await flush();
assert.equal(calls.at(-2).headers.Prefer, "return=minimal");
assert.match(element("table-schedule-feedback").textContent, /已提交 1 张表.*1 张未提交.*batch-9/);
responses.push(full());
await stopCollection({status:"running", id:"J"}, "已请求停止。");
assert.equal(calls.at(-1).path, "/ops/jobs/stop?job_id=J");
assert.equal(calls.at(-1).headers, undefined);
responses.push({accepted:true, job_id:"refresh-1"}, full());
await Promise.all([startTableRefresh("daily"), startTableRefresh("daily")]); await flush();
assert.equal(calls.at(-2).headers.Prefer, "return=minimal");
assert.equal(paths().filter(path => path === "/ops/jobs/table-refresh").length, 1);
assert.match(element("freshness-feedback").textContent, /refresh-1/);
""")
