"""Check cross-tab readings and refresh behaviour with a disposable cache and fake browser clock."""
from contextlib import closing
from datetime import date, timedelta
from pathlib import Path
import shutil
import subprocess
import unittest

from financedb.dashboard import DashboardService, PORTFOLIO_WEIGHTS
from financedb.dashboard_data import SeriesCache
from financedb.dashboard_readings import portfolio_coverage


class DatedReadingTest(unittest.TestCase):
    def setUp(self):
        self.cache = self.enterContext(closing(SeriesCache(":memory:")))
        self.service = DashboardService(None, self.cache)

    def put(self, key, rows):
        self.cache.replace_rows(key, [(day, str(i), row) for i, (day, row) in enumerate(rows)],
                                since="2000-01-01", keep_from="2000-01-01")

    def test_each_bond_reading_uses_its_common_dates_on_both_pages(self):
        self.service.catalog = {"yc_cb": {}, "cn_credit_curve": {}, "index_daily": {}}
        d1, d2, d3 = "2026-12-10", "2026-12-11", "2026-12-14"
        self.put("yield:cn", [(day, {"curve_term": term, "yield": v})
                              for day, values in [(d1, [(2, 1), (3, 1), (10, 1.5)]),
                                                  (d2, [(3, 1.1), (10, 1.5)]), (d3, [(3, 1.2), (10, 1.6)])]
                              for term, v in values])
        self.put("credit:aaa", [(d1, {"yield_pct": 1.5}), (d2, {"yield_pct": 1.59})])
        self.put("close:bond", [(d1, {"close": 102}), (d3, {"close": 103})])
        self.service.rebuild()
        cards = {x["id"]: x for x in self.service.payloads["macro"]["cards"]}
        bond = next(x["val"] for x in self.service.payloads["assets"]["assets"] if x["id"] == "bond")
        for key, day, count in (("spread", d1, 1), ("credit", d2, 2), ("y10", d3, 3)):
            card = cards[key]
            self.assertEqual((card["date"], card["count"]), (day, count))
            for attr in ("date", "start", "count", "pct", "window"):
                self.assertEqual(card[attr], bond["readings"][key][attr])
        self.assertIsNone(cards["spread"]["pct"])
        self.assertEqual(cards["credit"]["v"], 49)
        self.assertIn(d3, cards["credit"]["timingNote"])
        self.assertIn(d2, cards["credit"]["timingNote"])

    def test_dxy_does_not_pair_an_earlier_price_with_a_later_change(self):
        self.service.catalog = {"usd_index_daily": {}}
        self.put("dxy", [("2026-12-10", {"dxy": 100, "dxy_pct_chg": 0.5}),
                          ("2026-12-11", {"dxy": None, "dxy_pct_chg": -5})])
        dxy = next(c for c in self.service._macro()["cards"] if c["id"] == "dxy")
        self.assertEqual((dxy["date"], dxy["chg"], dxy["pct"]), ("2026-12-10", None, None))

    def test_dxy_uses_the_same_unrounded_closes_on_both_pages(self):
        self.service.catalog = {"usd_index_daily": {}}
        for stored, mismatch in [(-0.02, True), (-0.17, False), (None, False)]:
            self.put("dxy", [("2026-12-20", {"dxy": 106.3400746991}),
                              ("2026-12-21", {"dxy": 106.1562328933, "dxy_pct_chg": stored})])
            self.service.rebuild()
            for group, key in (("macro", "cards"), ("metals", "drivers")):
                item = next(c for c in self.service.payloads[group][key] if c["id"] == "dxy")
                self.assertEqual((item["prevDate"], item["chg"]), ("2026-12-20", -0.17))
                self.assertEqual(bool(item.get("changeMismatch")), mismatch)
                self.assertEqual("复算" in item.get("timingNote", ""), mismatch)

    def test_cached_upstream_message_is_not_a_public_error(self):
        self.service.catalog = {"index_daily": {}}
        self.cache.set_state("close:bond", attempted_at=1, seen_max=None, error="网关 HTTP 502 https://example.invalid")
        self.assertNotIn("HTTP", self.service._missing_reason("close:bond", "index_daily"))
        self.assertEqual(self.service.status()["series"]["close:bond"]["error"], "数据暂未更新")

    def test_late_bond_explains_the_portfolio_date_until_the_same_day_close_arrives(self):
        self.service.catalog = {"index_daily": {}, "index_global": {}, "fx_daily": {}}
        days = [(date(2026, 11, 1) + timedelta(days=i)).isoformat() for i in range(52)]
        for code in PORTFOLIO_WEIGHTS:
            field = "bid_close" if code == "gold" else "close"
            self.put("close:" + code, [(d, {field: 100}) for d in days if code != "bond" or d < days[-1]])
        result = self.service._assets()
        self.assertEqual(result["portfolio"]["stats"]["date"], days[-1])
        self.assertIn(days[-1], result["portfolio"]["d"])
        for token in ("中证全债", days[-1], "沿用上一交易日"):
            self.assertIn(token, result["portfolioNotice"])
        self.put("close:bond", [(d, {"close": 100}) for d in days])
        result = self.service._assets()
        self.assertIsNone(result["portfolioNotice"])
        self.assertEqual(result["portfolio"]["stats"]["date"], days[-1])

    def test_never_reweight_or_replace_gold_by_a_weekend_quote(self):
        self.service.catalog = {"index_daily": {}, "index_global": {}, "fx_daily": {}}
        self.cache.save_snapshot("reading_grants", list(self.service.catalog))
        start = date(2026, 10, 1)
        days = [(start + timedelta(days=i)).isoformat() for i in range(55)]
        series = {asset: [(day, 100) for day in days] for asset in PORTFOLIO_WEIGHTS}
        series["gold"] = [p for p in series["gold"] if p[0] != "2026-11-06"]
        cover = portfolio_coverage(series, PORTFOLIO_WEIGHTS)
        self.assertEqual(cover["unmatchedOnStockDays"]["gold"],
                         {"count": 1, "fridays": 1, "days": ["2026-11-06"]})
        good, reason = self.service._portfolio(series)
        self.assertIsNone(reason)
        self.assertIn("2026-11-06", good["d"])
        self.assertIn("2026-11-07", good["d"])
        self.assertNotIn("2026-11-06", {day for day, _ in series["gold"]})
        del series["gold"]
        kept, reason = DashboardService(None, self.cache)._portfolio(series)
        self.assertIn("黄金", reason)
        self.assertTrue(kept["stale"])
        self.assertEqual(kept["missing"], ["gold"])
        self.assertEqual(kept["nav"], good["nav"])
        self.service.catalog = {"index_daily": {}}
        self.assertIsNone(self.service._portfolio(series)[0])


@unittest.skipUnless(shutil.which("node"), "node not installed")
class MacroRefreshTest(unittest.TestCase):
    def test_tab_timer_recovery_and_failed_refresh(self):
        script = Path(__file__).resolve().parents[1] / "financedb/dashboard_static/dashboard.js"
        checks = r"""
const assert = require('node:assert/strict'), fs = require('node:fs');
const html = fs.readFileSync(process.argv[1].replace('dashboard.js','index.html'), 'utf8');
const els = new Map([...html.matchAll(/id="([^"]+)"/g)].map(x=>['#'+x[1], {}]));
els.set('.top-meta', {});
const tabs = ['market','macro'].map(view=>({dataset:{view},hash:'#'+view,classList:{toggle(){}},
  setAttribute(k,v){this[k]=v;}}));
const events = {}, document = {querySelector:s=>els.get(s), getElementById:id=>els.get('#'+id),
  querySelectorAll:s=>s==='.tab'?tabs:[], addEventListener:(n,f)=>events[n]=f};
const window = {location:{hash:''},addEventListener:(n,f)=>events[n]=f,scrollTo(){}};
const navigate = tab => { window.location.hash=tab.hash; events.hashchange(); };
const marketQuotes = {createFeed:()=>({start(){},stop(){}})};
let tick, fail=false, calls=0;
const setInterval=(fn,ms)=>{if(ms===600000)tick=fn;};
const fetch=async path=>{
  if(path!=='/api/macro')return new Promise(()=>{});
  calls++;
  if(fail) throw Error('offline');
  return {ok:true,json:async()=>({updatedAt:'2026-12-15T13:29:52Z',
    cards:[{id:'pmi',name:'制造业PMI',unit:'',date:'2026年11月',monthly:true,v:49.4,count:1,pct:null}]})};
};
new Function('document','window','marketQuotes','fetch','setInterval',fs.readFileSync(process.argv[1],'utf8'))
    (document,window,marketQuotes,fetch,setInterval);
const flush=()=>new Promise(r=>setImmediate(r));
(async()=>{
  const box=els.get('#macro-results'), err=els.get('#macro-error');
  navigate(tabs[1]); events.pageshow({persisted:false}); await flush();
  assert.equal(calls,1); assert.match(box.innerHTML,/49.4/); assert.match(box.innerHTML,/样本不足/);
  assert.match(els.get('#macro-date').textContent,/21:29/);
  const first=box.innerHTML;
  fail=true; tick(); await flush();
  assert.equal(calls,2); assert.equal(box.innerHTML,first); assert.equal(err.hidden,false);
  document.hidden=true; tick(); await flush(); assert.equal(calls,2);
  document.hidden=false; fail=false; events.visibilitychange(); await flush();
  assert.equal(calls,3); assert.equal(err.hidden,true);
  navigate(tabs[0]); tick(); await flush(); assert.equal(calls,3);
  navigate(tabs[1]); await flush(); assert.equal(calls,4);
})().catch(e=>{console.error(e);process.exitCode=1});
"""
        result = subprocess.run(["node", "-e", checks, str(script)], text=True, capture_output=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_macro_explanation_matches_the_indicator_and_period(self):
        script = Path(__file__).resolve().parents[1] / "financedb/dashboard_static/dashboard.js"
        checks = r"""
const assert = require('node:assert/strict'), fs = require('node:fs');
const js=fs.readFileSync(process.argv[1],'utf8').replace('  let industryWindow', '  api.card=macroCard; return; let industryWindow');
const api={};
new Function('marketQuotes','api',js)({createFeed:()=>({})},api);
const pmi = {id:'pmi',v:49.4,monthly:true,period:'2026-11',prev:49.3,prevDate:'2026-10-01',
  previousAdjacent:true,delta:0.1,pct:44.3,count:61,start:'2021-11-01',window:'近5年'};
const rendered=api.card(pmi);
assert.match(rendered,/收缩区间/);assert.match(rendered,/回升 0.1 个百分点/);
assert.match(rendered,/2026-10/);assert.match(rendered,/61 期/);assert.doesNotMatch(rendered,/偏冷|炙热|中性/);
assert.match(api.card({...pmi,id:'m2',delta:0}),/与上月持平/);
const gap = api.card({...pmi,prevDate:'2026-08-01',previousAdjacent:false,delta:null,gaps:['2026-09','2026-10']});
assert.match(gap,/上次有效值 · 2026-08/);assert.doesNotMatch(gap,/较上月/);
assert.match(api.card({id:'usdcnh',chg:-0.01}),/人民币升值/);
assert.match(api.card({id:'usdcnh',chg:0.01}),/人民币贬值/);
assert.match(api.card({id:'spread',deltaBp:-2.5,v:-1}),/收窄 2.5 bp/);
assert.match(api.card({id:'credit',deltaBp:2.5,label:'AA+'}),/AA\+ 中票/);
assert.match(api.card({id:'dr007'}),/定盘利率/);
"""
        result = subprocess.run(["node", "-e", checks, str(script)], text=True, capture_output=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)
