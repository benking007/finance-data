"""Offline checks for the reference dividend index and share-class rankings."""

from collections import Counter
import json
from pathlib import Path
import shutil
import subprocess
import unittest


STATIC = Path(__file__).resolve().parents[1] / "financedb" / "dashboard_static"
SNAPSHOT = STATIC / "dividend.json"


class DividendReferenceTest(unittest.TestCase):
    def test_reference_coverage_and_dates(self):
        data = json.loads(SNAPSHOT.read_text(encoding="utf-8"))
        self.assertEqual([data["snapshotDate"], data["yieldDate"], data["navDate"]],
                         ["2026-12-16", "2026-11-30", "2026-12-15"])
        indices, funds = data["indices"], data["funds"]
        self.assertEqual(len(indices), 46)
        self.assertEqual(len(funds), 351)
        self.assertEqual(len(set(f["code"] for f in funds)), 351)
        self.assertEqual(set(f["index"] for f in funds), set(range(len(indices))) - {37})
        self.assertEqual(indices[37]["name"], "中证红利增长")
        self.assertEqual(Counter(f["channel"] for f in funds), {"A": 226, "H": 92, "Q": 6, "F": 27})
        self.assertEqual(sum(r["gross"] is not None for r in indices), 45)
        self.assertEqual(sum(r["annual"] is not None for r in indices), 19)
        self.assertEqual(sum(r["annual"] is not None for r in funds), 57)
        for r in indices:
            self.assertTrue(0 <= r["hkWeight"] <= 100)
            if r["annual"] is not None:
                self.assertAlmostEqual(r["calmar"], r["annual"]/abs(r["drawdown"]), delta=.006)
        for f in funds:
            self.assertRegex(f["code"], r"^\d{6}$")
            self.assertGreaterEqual(f["fee"], 0)


@unittest.skipUnless(shutil.which("node"), "Node.js required for dividend view tests")
class DividendRankingTest(unittest.TestCase):
    def check_js(self, code):
        setup = """
const assert = require('node:assert/strict');
const {calculate, rank, filtered, ranking, scatter, renderDividend, withRates} = require(process.argv[1]);
const data = require(process.argv[2]);
const saved = JSON.stringify(data), model = calculate(data);
const {indices,funds} = model;
const state = {query:'', tab:'index', region:'', venue:'', channel:'', large:false, restrict:null,
               sort:{index:'after', fund:'after'}, asc:{index:false, fund:false},
               tax:{connect:20, qdii:10, amount:10000}, months:12, limit:30, selected:null};
const rows = changes=>filtered(model,{...state,...changes});
const near = (actual,expected)=>assert.ok(Number.isFinite(actual) && Math.abs(actual-expected)<1e-8);
"""
        result = subprocess.run(["node", "-e", setup + code, str(STATIC / "dividend.js"), str(SNAPSHOT)],
                                text=True, capture_output=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_same_day_rates_reprice_related_funds_without_overwriting_reference(self):
        self.check_js("""
const batch={asOf:'2026-12-20',indices:Object.fromEntries(data.indices.map(r=>
  [r.name,{gross:3,percentile:30}]))};
batch.indices[data.indices[0].name]={gross:11.5,percentile:90};
batch.indices[data.indices[31].name]={gross:null,percentile:null};
const update=withRates(data,batch), current=calculate(update);
assert.equal(update.yieldDate,batch.asOf);
assert.equal(update.navDate,data.navDate);
assert.equal(rank(current.indices,'gross')[0].id,0);
assert.equal(current.indices[0].percentile,90);
assert.ok(current.indices[0].funds.every(r=>r.gross===11.5));
assert.equal(current.indices[31].after,null);
assert.equal(current.indices[31].percentile,null);
assert.equal(current.indices[0].annual,data.indices[0].annual);
assert.equal(withRates(data,null),data);
assert.equal(JSON.stringify(data),saved);
""")

    def test_switch_reference_and_refresh_keep_filters_and_clear_retracted_rates(self):
        self.check_js("""
const elements=new Map();
function get(name) {
  if (!elements.has(name)) elements.set(name,{querySelector:get,querySelectorAll:()=>[],contains:()=>true,focus(){}});
  return elements.get(name);
}
const batch={asOf:'2026-12-20',source:'Wind',indices:Object.fromEntries(data.indices.map(r=>
  [r.name,{gross:9.5,percentile:30}]))};
const mount=get('root');
renderDividend(mount,data,{dividend:batch});
assert.match(get('.dv-dates').textContent,/Wind.*2026-12-20/);
assert.match(get('.dv-list').innerHTML,/9.50%/);
const search=get('.dv-search');
search.value='中证红利';
search.oninput();
const toggle=()=>get('.dv-panel').onclick({target:{closest:()=>({dataset:{dvArchive:''}})}});
toggle();
assert.match(get('.dv-dates').textContent,/参考快照.*2026-11-30/);
assert.equal(search.value,'中证红利');
renderDividend(mount,data,{dividend:{...batch,asOf:'2026-12-21'}});
assert.match(get('.dv-dates').textContent,/参考快照/);
toggle();
assert.match(get('.dv-dates').textContent,/2026-12-21/);
renderDividend(mount,data,{exportWarning:true});
assert.match(get('.dv-source').innerHTML,/未通过核验/);
assert.doesNotMatch(get('.dv-source').innerHTML,/data-dv-archive/);
assert.match(get('.dv-dates').textContent,/参考快照/);
assert.equal(search.value,'中证红利');
assert.equal(JSON.stringify(data),saved);
""")

    def test_rates_choose_fund_after_costs_without_mutating_history(self):
        self.check_js("""
const ordered = rank(indices,'after');
assert.deepEqual(ordered.slice(0,3).map(r=>r.best.code), ['159207','024029','019259']);
near(ordered[0].after,5.56);
near(ordered[1].after,5.145);
near(ordered[2].after,5.01);
assert.equal(ordered[1].best.channel,'F');
near(ordered[1].best.net,6.05*.9);
assert.equal(indices[11].best.code,'023389');
assert.ok(indices[29].best.chargeCheck);
near(indices[29].after,4.72);
const changed=calculate(data,{connect:0,qdii:0});
const top=rank(changed.indices,'after')[0];
assert.equal(top.best.code,'159545');
near(top.after,5.85);
near(indices[11].funds.find(f=>f.channel==='H').net,indices[11].gross*.8);
near(indices[35].best.net,indices[35].gross*(1-.55*.2));
near(ordered[1].after,5.145);
assert.equal(saved,JSON.stringify(data));
""")

    def test_missing_observations_are_last_in_both_sort_directions(self):
        self.check_js("""
assert.equal(indices[31].after,null);
assert.ok(indices[31].funds.every(r=>r.after===null && r.net===null));
for (const asc of [true,false]) {
  assert.deepEqual(rank(indices,'after',asc).slice(-2).map(r=>r.id),[31,37]);
  assert.equal(rank(indices,'annual',asc)[19].annual,null);
  assert.equal(rank(funds,'annual',asc)[57].annual,null);
  assert.ok(rank(indices,'percentile',asc).slice(-3).every(x=>x.shortHistory));
}
assert.equal(rank(indices,'calmar')[0].name,'标普中国A股大盘红利低波50');
assert.equal(rank(funds,'annual')[0].code,'512890');
assert.equal(rank(indices,'gross')[0].name,'中华预期高股息');
assert.equal(rank(indices,'percentile')[0].name,'华证沪港深红利100');
assert.equal(indices.filter(i=>i.percentile!==null&&i.percentile<20).length,22);
assert.equal(indices.filter(i=>i.percentile>=80).length,3);
""")

    def test_index_drilldown_filter_search_and_risk_plot(self):
        self.check_js("""
assert.equal(rows({region:'沪港深'}).length,5);
assert.equal(rows({region:'Q'}).length,3);
assert.equal(rows({tab:'fund',channel:'Q'}).length,33);
assert.equal(rows({tab:'fund',channel:'H',venue:'on',large:true}).length,25);
assert.equal(rows({tab:'fund',venue:'off'}).length,256);
assert.equal(rows({tab:'fund',query:' 159207 '})[0].code,'159207');
const matched=rows({query:'159207'});
assert.equal(matched.length,1);
assert.equal(matched[0].name,'中证智选高股息');
assert.equal(rows({tab:'fund',restrict:matched[0].id}).length,3);
assert.equal(rows({tab:'fund',restrict:0}).length,32);
assert.equal(rows({query:'未列出的基金'}).length,0);
assert.equal((scatter(indices).match(/data-dv-dot/g)||[]).length,19);
const expand=(id,months)=>ranking([indices[id]],model,{...state,selected:id,months});
assert.match(expand(20,12),/556 元/);
assert.match(expand(20,3),/C 类费用较低/);
assert.match(expand(20,36),/A 类费用较低/);
assert.match(expand(29,12),/适用渠道及税负待核/);
assert.match(expand(31,12),/暂不估算/);
assert.match(expand(37,12),/未列出跟踪该指数的基金/);
assert.doesNotMatch(expand(37,12),/data-dv-go/);
assert.doesNotMatch(expand(10,12),/null 个月/);
indices[0].name='<img src=x>';
assert.doesNotMatch(expand(0,12),/<img/);
assert.doesNotMatch(scatter(indices),/<img/);
const root={}; renderDividend(root,null); assert.match(root.textContent,/暂无可用/);
""")
