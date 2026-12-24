"""Offline checks for bookmarkable dashboard tabs, using the links in index.html."""
from pathlib import Path
import shutil
import subprocess
import unittest


ASSETS = Path(__file__).resolve().parents[1] / "financedb/dashboard_static"


@unittest.skipUnless(shutil.which("node"), "node not installed")
class DashboardNavigationTest(unittest.TestCase):
    def test_direct_links_and_history_restore_the_visible_panel_and_its_feed(self):
        script = r"""
const assert = require('node:assert/strict'), fs = require('node:fs');
const read = file => fs.readFileSync(process.argv[1]+'/'+file, 'utf8');
const html = read('index.html');
const nodes = new Map([...html.matchAll(/id="([^"]+)"/g)].map(m=>['#'+m[1], {}]));
nodes.set('.top-meta', {});
const links = [...html.matchAll(/<a ([^>]+)>/g)].map(([_,tag])=>{
  const attr = Object.fromEntries([...tag.matchAll(/([\w-]+)="([^"]*)"/g)].map(m=>m.slice(1)));
  return {hash:attr.href, dataset:{view:attr['data-view'],study:attr['data-study'],fund:attr['data-fund']},
    classList:{toggle(){}}, scrollIntoView(){}, setAttribute(k,v){attr[k]=v;}, getAttribute(k){return attr[k];}};
});
const tabs = links.filter(l=>l.dataset.view);
const studies = [...html.matchAll(/data-study-view="([^"]+)"/g)].map(([,key])=>({
  dataset:{studyView:key}, querySelectorAll:()=>links.filter(l=>l.dataset.study!==undefined && l.hash.split('/')[0]==='#'+key)
}));
const groups = {'.tab':tabs, '[data-study-view]':studies, '[data-fund]':links.filter(l=>l.dataset.fund)};
const document = {querySelector:s=>nodes.get(s), getElementById:id=>nodes.get('#'+id),
  querySelectorAll:s=>groups[s] || [], addEventListener(){}};
const events = {}, calls = [], feeds = {};
const window = {location:{hash:'#flow/etf'}, addEventListener:(name,cb)=>events[name]=cb, scrollTo(){},
  flowPage:{active:(on,panel)=>feeds.flow=on && panel}, trackerPage:{active:on=>feeds.tracker=on},
  studyPages:{active:topic=>feeds.study=topic}, metalsPage:{active:on=>feeds.metals=on}};
const quotes = {createFeed:()=>({start(){feeds.market=true;}, stop(){feeds.market=false;}})};
const fetch = path=>{calls.push(path); return new Promise(()=>{});};
new Function('document','window','marketQuotes','fetch','setInterval',read('dashboard.js'))
  (document,window,quotes,fetch,()=>{});
const go = hash=>{window.location.hash=hash; events.hashchange();};
function check(view, panel) {
  assert.deepEqual(tabs.filter(t=>t.getAttribute('aria-current')==='page').map(t=>t.hash),['#'+view]);
  for (const tab of tabs) assert.equal(document.getElementById('view-'+tab.dataset.view).hidden,tab.dataset.view!==view);
  if (!panel) return;
  const children=links.filter(l=>l.getAttribute('aria-controls') && l.hash.split('/')[0]==='#'+view);
  assert(children.length>1);
  for (const child of children) {
    const id=child.getAttribute('aria-controls');
    assert.equal(child.getAttribute('aria-current')==='page',id===panel);
    assert.equal(document.getElementById(id).hidden,id!==panel);
  }
}
check('flow','fund-etf');
assert.equal(feeds.flow,'etf');
assert.equal(feeds.market,false);
go('#tracker');check('tracker');assert.equal(feeds.tracker,true);
go('#metals/reserves');check('metals','study-reserves');
assert.equal(feeds.tracker,false);assert.equal(feeds.study,'reserves');assert.equal(feeds.metals,false);
go('#macro/fedscope');check('macro','study-fedscope');
go('#industry/dividend');check('industry','study-dividend');
assert.deepEqual(calls,[]);
go('#metals');check('metals','overview-metals');assert.equal(feeds.metals,true);
go('#flow/etf');check('flow','fund-etf');
go('#flow');check('flow','fund-main');assert.equal(feeds.flow,'main');
for (const fund of ['rotation','crowding','crowd']) {
  go('#flow/'+fund);check('flow','fund-'+fund);assert.equal(feeds.flow,fund);
}
go('#macro/dividend');check('macro','overview-macro');
go('#industry');check('industry','overview-industry');
go('#__proto__');check('market');assert.equal(feeds.market,true);
assert.deepEqual(calls,['/api/metals','/api/macro','/api/industry','/api/assets']);
go('#tracker');go('');check('market');
"""
        result = subprocess.run(["node", "-e", script, str(ASSETS)], capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)
