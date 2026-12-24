"""Exercise the shipped dashboard scripts in Node with synthetic closes and a fake quote feed."""

from pathlib import Path
import shutil
import subprocess
import unittest


STATIC = Path(__file__).resolve().parents[1] / "financedb" / "dashboard_static"

FIXTURE = r"""
const assert = require('node:assert/strict'), fs = require('node:fs');
const read = name => fs.readFileSync(process.argv[1] + '/' + name, 'utf8');
const nodes = new Map();
function el(selector) {
  if (!nodes.has(selector)) nodes.set(selector, {
    innerHTML:'', style:{}, focus(){}, querySelector:el, querySelectorAll:()=>[],
    getBoundingClientRect:()=>({bottom:0}), setAttribute(k,v){ this[k] = v; },
  });
  return nodes.get(selector);
}
const events = {}, listen = (name, fn) => { events[name] = fn; };
const tabs = [...read('index.html').matchAll(/data-view="([^"]+)"/g)]
  .map(([,view]) => ({dataset:{view}, hash:'#'+view, classList:{toggle(){}},
    setAttribute(k,v){this[k]=v;}}));
const document = {querySelector:el, getElementById:id=>el('#'+id), addEventListener:listen,
                  querySelectorAll:s=>s==='.tab'?tabs:[]};
const window = {location:{hash:''}, addEventListener:listen, scrollTo(){}, innerHeight:700};
const navigate = view => {
  window.location.hash=tabs.find(t=>t.dataset.view===view).hash;
  events.hashchange();
};
const plot = el('#pm-plot'), chart = el('.pm-chart'), box = el('#metals-results');
const text = node => node.innerHTML.replace(/<[^>]*>/g,' ').replace(/\s+/g,' ').trim();
const buttons = {};
plot.querySelectorAll = () => [...plot.innerHTML.matchAll(/data-choice="([^"]+)"/g)]
  .map(([,choice]) => buttons[choice] ??= {dataset:{choice},focus(){}});
const choose = key => buttons[key].onclick();
const market = value => { const s = el('select'); s.value = value; s.onchange(); };
const tick = id => text(el('[data-pm-price="'+id+'"] .pm-tick'));
let paint, running = false, ticks = {};
const marketQuotes = {
  createFeed: () => ({start(){},stop(){}}),
  createMetalsFeed: render => {
    paint = render;
    return {start(){running=true;},stop(){running=false;},refresh:async()=>paint(),current:({id})=>ticks[id]};
  },
};
new Function('document','window','marketQuotes',read('metals.js'))(document,window,marketQuotes);
const page = window.metalsPage;
const a = '2026-09-10', b = '2026-11-30', c = '2026-12-14', d = '2026-12-15';
const data = {updatedAt:'2026-12-15T10:00:00Z', drivers:[], news:[], series:{
  gold:{points:[['2026-09-01',1000],[a,2000],[b,2200],[c,2400],[d,2500]]},
  silver:{points:[[a,40],[b,45],['2026-12-11',99],[c,36]]},
  autd:{points:[[b,500],[c,600],[d,620]]}, agtd:{points:[[b,7000],[c,6300]]},
  au9999:{points:[[b,501],[c,598]]}, ag9999:{points:[[b,7100],[c,6250]]},
  goldCnh:{points:[[c,575],[d,595]]}, goldSpread:{points:[[c,4.347826]]},
  ratio:{points:[[a,50],[c,66.666667]]},
}};
"""


@unittest.skipUnless(shutil.which("node"), "node not installed")
class MetalPageTest(unittest.TestCase):
    def run_page(self, checks):
        # An unresolved Promise alone does not keep Node alive. Require explicit completion.
        script = FIXTURE + "\n(async()=>{\n" + checks + "\nconsole.log('done');\n})();"
        result = subprocess.run(["node", "--unhandled-rejections=strict", "-e", script, str(STATIC)],
                                timeout=10, capture_output=True, text=True)
        self.assertEqual((result.returncode, result.stdout.strip()), (0, "done"), result.stderr)

    def test_comparison_rebases_on_common_dates_after_range_and_market_changes(self):
        self.run_page(r"""
page.render(box, data);
assert.match(text(plot), /伦敦金 \+20\.00% 伦敦银 -10\.00%/);
assert.match(text(chart), /2026-09-10 2026-10-27 2026-12-14/); // Calendar midpoint, not the median observation.
const area = el('.pm-canvas');
area.onkeydown({key:'Home', preventDefault(){}});
assert.match(text(el('.pm-tip')), /2026-09-10 伦敦金 0\.00% 伦敦银 0\.00%/);
area.onkeydown({key:'ArrowRight', preventDefault(){}});
assert.match(text(el('.pm-tip')), /2026-11-30 伦敦金 10\.00% 伦敦银 12\.50%/);
choose('1');
assert.match(text(plot), /伦敦金 \+9\.09% 伦敦银 -20\.00%/);
market('td');
assert.match(text(plot), /Au\(T\+D\) \+20\.00% Ag\(T\+D\) -10\.00%/);
choose('silver');
assert.match(text(plot), /Ag\(T\+D\) 6,300 元\/千克/);
market('spot');
assert.match(text(plot), /Ag99\.99 6,250 元\/千克/);
market('usd');
assert.match(text(plot), /伦敦银 36\.000 美元\/金衡盎司/);
assert.match(text(plot), /XAG\/USD/);
choose('gold');
market('cnh');
assert.match(text(plot), /黄金折算 595\.00 元\/克/);
choose('ratio');
assert.match(text(plot), /金银比 66\.67 倍/);
""")

    def test_live_prices_and_stale_ticks_leave_the_chart_and_common_day_spread_unchanged(self):
        self.run_page(r"""
page.active(true);
page.render(box, data);
choose('gold');
assert.match(tick('gold'), /2,500\.00.*日线 2026-12-15/);
assert.match(text(box), /共同日 2026-12-14.*600\.00.*575\.00.*\+4\.35%/);
const before = [chart.innerHTML, plot.innerHTML, box.innerHTML, JSON.stringify(data)];
const time = Date.parse('2026-12-16T02:03:04Z');
ticks = {gold:{price:2560, chgPct:-1, time, fresh:true}, agtd:{price:7900, chgPct:2, time, fresh:false}};
paint();
assert.match(tick('gold'), /2,560\.00.*-1\.00%.*实时 12-16 10:03:04/);
assert.match(tick('agtd'), /7,900 元\/千克.*最近报价/);
assert.match(el('#pm-live').textContent, /1\/4/);
assert.match(text(plot), /伦敦金 2,500\.00/);
assert.deepEqual([chart.innerHTML, plot.innerHTML, box.innerHTML, JSON.stringify(data)], before);
""")

    def test_absent_or_disjoint_series_never_fabricate_a_return(self):
        self.run_page(r"""
page.render(box, {...data, series:{}});
assert.match(tick('gold'), /暂无报价/);
assert.match(text(chart), /共同收盘日/);
page.render(box, {...data, series:{gold:{points:[[a,3000],[b,3100]]}, silver:{points:[[c,35],[d,36]]}}});
assert.doesNotMatch(plot.innerHTML + chart.innerHTML, /<svg|NaN|Infinity|\d+\.\d+%/);
assert.match(text(chart), /共同收盘日/);
choose('gold');
assert.match(text(plot), /3,100\.00/);
""")

    def test_one_common_observation_is_not_a_zero_percent_return(self):
        self.run_page(r"""
const gold = {points:[[a,2000],[b,2000]]};
page.render(box, {...data, series:{gold, silver:{points:[[b,40],[c,40]]}}});
assert.match(text(chart), /至少需要两次/);
assert.match(text(plot), /伦敦金 — 伦敦银 —/);
assert.doesNotMatch(text(plot), /0\.00%/);
page.render(box, {...data, series:{gold, silver:{points:[[a,40],[b,40]]}}});
assert.match(text(plot), /伦敦金 0\.00% 伦敦银 0\.00%/);
""")

    def test_failed_first_load_and_refresh_recover_without_losing_the_last_chart(self):
        self.run_page(r"""
let fail = true, calls = 0, timer;
const fetch = async path => {
  if (path !== '/api/metals') return new Promise(()=>{});
  calls++;
  if (fail) throw Error('offline');
  return {ok:true,json:async()=>data};
};
const schedule = (fn, ms) => { if (ms === 600000) timer=fn; };
new Function('document','window','marketQuotes','fetch','setInterval',read('dashboard.js'))
  (document,window,marketQuotes,fetch,schedule);
const flush = () => new Promise(resolve=>setImmediate(resolve));
const error = el('#pm-error'), refresh = el('#pm-refresh');
assert.equal(calls,0);
navigate('metals');
await flush();
assert.ok(running);
assert.equal(error.hidden,false);
assert.equal(box.innerHTML,'');
fail=false;
await refresh.onclick();
assert.equal(error.hidden,true);
assert.match(chart.innerHTML,/<svg/);
const stored = chart.innerHTML;
fail=true;
await refresh.onclick();
assert.equal(refresh.disabled,false);
assert.equal(error.hidden,false);
assert.match(error.textContent,/保留/);
assert.equal(chart.innerHTML,stored);
document.hidden=true; events.visibilitychange(); timer(); await flush();
assert.equal(running,false);
assert.equal(calls,3);
document.hidden=false; fail=false; events.visibilitychange(); await flush();
assert.equal(error.hidden,true);
assert.equal(calls,4);
navigate('market'); timer(); await flush();
assert.equal(running,false);
assert.equal(calls,4);
""")
