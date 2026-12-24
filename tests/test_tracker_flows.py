"""Deterministic ETF flows and post-signal returns. No quote or API requests."""
from pathlib import Path
import shutil
import subprocess
import unittest


SCRIPT = Path(__file__).resolve().parents[1] / "financedb" / "dashboard_static" / "tracker-flows.js"
FIXTURE = r"""
const assert = require('node:assert/strict');
global.window = {};
const api = require(process.argv[1]);
assert.equal(window.trackerFlows, api);
const {analyze} = api;
const near = (v, target) => assert.ok(Number.isFinite(v) && Math.abs(v-target)<1e-8, v+' != '+target);
const items = [
  {code:'a',group:'core',index:'300'}, {code:'b',group:'core',index:'300'},
  {code:'c',group:'core',index:'500'}, {code:'d',group:'watch',index:'500'},
];
function history(n) {
  const h = {sessions:[],calendar_verified:true,shares_history:{},nav_history:{},hs300:{},
             daily:{a:[],b:[],c:[]}};
  for (let t = Date.UTC(2025,0,1); h.sessions.length<n; t+=86400000) {
    const date = new Date(t);
    if (!date.getUTCDay() || date.getUTCDay() === 6) continue;
    const day = date.toISOString().slice(0,10).replaceAll('-','');
    const i = h.sessions.length;
    h.sessions.push(day);
    h.shares_history[day] = {a:1+i,b:200-i/2,c:3+i,d:5000+i};
    h.nav_history[day] = {a:2,b:3,c:1,d:20};
    h.hs300[day] = 100;
    for (const bars of Object.values(h.daily)) bars.push({date:day,amount_yi:10,close:55});
  }
  return h;
}
"""


@unittest.skipUnless(shutil.which("node"), "Node.js required for tracker flow tests")
class TrackerFlowsTest(unittest.TestCase):
    def run_js(self, checks):
        result = subprocess.run(
            ["node", "-e", FIXTURE + checks, str(SCRIPT)], capture_output=True, text=True, timeout=10,
        )
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_same_day_nav_and_windows_by_index_excluding_watch(self):
        self.run_js(r"""
const h = history(61), days = h.sessions;
h.nav_history[days[60]].a = 4;
const original = JSON.stringify(h);
const x = analyze(items,h);
assert.deepEqual(x.totals, {1:3.5,5:9.5,20:32,60:92});
assert.deepEqual(x.byCode,{a:4,b:-1.5,c:1});
assert.deepEqual(x.groups,[
  {index:'300',count:2,totals:{1:2.5,5:4.5,20:12,60:32}},
  {index:'500',count:1,totals:{1:1,5:5,20:20,60:60}},
]);
assert.equal(x.start,days[1]);
assert.equal(x.day,days[60]);
assert.equal(x.sampleCount,60);
assert.equal(x.percentile,100);
assert.equal(JSON.stringify(h),original);
delete h.nav_history[days[60]].c;
const prior = analyze(items,h);
assert.equal(prior.day,days[59]);
assert.equal(prior.totals[1],1.5);
assert.equal(prior.totals[60],null);
""")

    def test_no_reference_or_price_fallback_and_no_cross_gap_totals(self):
        self.run_js(r"""
const empty = analyze(items);
assert.equal(empty.day,null);
assert.equal(empty.percentile,null);
assert.deepEqual(empty.totals,{1:null,5:null,20:null,60:null});
assert.equal(empty.study[0].mean,null);
const h = history(8), d = h.sessions;
delete h.shares_history[d[4]].a;
h.nav_history[d[2]].b = 0;
h.nav_history[d[6]].a = 3;
const x = analyze(items,h);
assert.deepEqual(x.flows.map(f=>f.value),[1.5,null,1.5,null,null,2.5,1.5]);
assert.equal(x.sampleCount,4);
assert.equal(x.percentile,75);
assert.equal(x.totals[5],null);
assert.equal(x.groups[0].totals[5],null);
assert.equal(x.groups[1].totals[5],5);
delete h.nav_history;
assert.equal(analyze(items,h).day,null);
""")

    def test_calendar_breaks_and_rolling_sample(self):
        self.run_js(r"""
const h = history(260);
h.calendar_verified = false;
h.nav_history[h.sessions[1]].a = 50;
const x = analyze(items,h);
assert.equal(x.start,h.sessions[18]);
assert.equal(x.sampleCount,242);
assert.equal(x.percentile,100);
h.sessions.splice(-2,1);
assert.equal(analyze(items,h).day,h.sessions.at(-2));
h.calendar_verified = true;
assert.equal(analyze(items,h).day,h.sessions.at(-1));
""")

    def test_signal_boundaries_and_peak_to_trough_drawdown(self):
        self.run_js(r"""
const h = history(81), d = h.sessions;
h.daily.a[20].amount_yi = 34;
for (const [i,close] of [100,90,120,96,105,110].entries()) h.hs300[d[20+i]] = close;
const x = analyze(items,h);
assert.deepEqual(x.events,[{day:d[20],ratio:1.8,value:1.5}]);
assert.deepEqual(x.eligible,d.slice(20));
assert.deepEqual(x.study.map(r=>[r.days,r.count,r.winRate]),[[5,1,100],[20,1,0],[60,1,0]]);
near(x.study[0].mean,10);
near(x.study[0].drawdown,-20);
delete h.hs300[d[26]];
assert.deepEqual(analyze(items,h).study.map(r=>r.count),[1,0,0]);
h.daily.a[20].amount_yi = 33.999;
assert.equal(analyze(items,h).events.length,0);
h.daily.a[20].amount_yi = 35;
h.nav_history[d[20]].b = 6; // All three funds offset one another.
assert.equal(analyze(items,h).events.length,0);
h.nav_history[d[20]].b = 3;
delete h.daily.c[0].amount_yi;
assert.equal(analyze(items,h).events.length,0);
assert.deepEqual(analyze(items,h).eligible,d.slice(21));
assert.deepEqual(analyze(items,{...h,daily:{}}).eligible,[]);
""")

    def test_incomplete_outcomes_excluded_per_horizon(self):
        self.run_js(r"""
const h = history(50), d = h.sessions;
for (const i of [20,43,49]) h.daily.a[i].amount_yi = 60;
h.hs300[d[25]] = 110;
h.hs300[d[48]] = 80;
const x = analyze(items,h);
assert.deepEqual(x.events.map(e=>e.day),[d[20],d[43],d[49]]);
assert.deepEqual(x.study.map(row=>row.count),[2,1,0]);
near(x.study[0].mean,-5);
near(x.study[0].drawdown,-10);
assert.equal(x.study[0].winRate,50);
assert.deepEqual(x.study[2],{days:60,count:0,winRate:null,mean:null,drawdown:null});
""")
