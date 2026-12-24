"""Exercise the public dashboard script with an offline API and just the DOM it needs."""

from pathlib import Path
import shutil
import subprocess
import unittest


ASSETS = Path(__file__).resolve().parents[1] / "financedb" / "dashboard_static"


class IndustryUiTests(unittest.TestCase):
    @unittest.skipUnless(shutil.which("node"), "node not installed")
    def test_industry_windows_ranking_missing_samples_and_refresh(self):
        script = r"""
const assert = require('node:assert/strict');
const node = dataset => ({
  dataset, classList:{toggle(){}}, setAttribute(k,v){this[k]=v}
});
const tabs = ['market','industry'].map(view=>({...node({view}),hash:'#'+view}));
const buttons = ['5y','10y','all'].map(window=>node({window}));
const openSamples = [];
const elements = {}, listeners = {}, timers = {};
const select = key => elements[key] ||= node({});
global.document = {
  querySelector:select, getElementById:id=>select('#'+id),
  querySelectorAll:s=>s==='.tab'?tabs:s==='.industry-windows button'?buttons:
    s==='.industry-sample[open]'?openSamples:[],
  addEventListener:(name,fn)=>{listeners[name]=fn}
};
global.window = {location:{hash:''}, addEventListener:(name,fn)=>{listeners[name]=fn}, scrollTo(){}};
const navigate = tab => { window.location.hash=tab.hash; listeners.hashchange(); };
global.setInterval=(fn,ms)=>{timers[ms]=fn};
global.marketQuotes={createFeed:()=>({stop(){},start(){}})};
const date='2026-12-14', previous='2026-12-11';
const metric=(value,pct,count)=>({value,pct,count,start:'2016-12-14',end:date,days:2416});
const readings=p=>({pe:metric(31,p,300),median:metric(52.92,27.8,301),pb:metric(5.14,90.6,490)});
const row=(code,p)=>({name:code,code,date,constituents:519,count:498,
  windows:{'5y':readings(100-p),'10y':readings(p),all:readings(30)}});
const items=[row('A',29.9),row('B',90),row('C',70),row('D',70),row('E',0),
  row('F',99),row('G',100),row('H',98),row('I',10)];
items[5].date=previous;
items[6].windows['10y'].pe=Object.assign(metric(null,null,0),{end:previous,reason:'当日无有效样本'});
items[7].windows['10y'].pe=Object.assign(metric(11,null,4),{days:1,reason:'有效交易日不足 244 天'});
items.push({code:'old',name:'旧缓存',date,pe:900,pct:100});
let result={asOf:date,items,reason:'<核对>'}, calls=0;
global.fetch=async path=>{
  if(path==='/api/assets') return {ok:true,json:()=>({reason:'offline'})};
  assert.equal(path,'/api/industry');
  calls++;
  return {ok:Boolean(result),status:500,json:()=>result};
};
const html=()=>select('#industry-results').innerHTML;
const codes=()=>Array.from(html().matchAll(/data-code="([^"]+)"/g),m=>m[1]);
const card=code=>html().split('data-code="'+code+'">')[1].split('</article>')[0];
const tick=()=>new Promise(resolve=>setImmediate(resolve));
require(process.argv[1]);
(async()=>{
  navigate(tabs[1]);
  await tick();
  assert.equal(select('#industry-date').textContent, '估值日 '+date);
  assert.equal(select('.top-meta').hidden,true);
  assert.deepEqual(codes().slice(0,6),['B','C','D','A','I','E']);
  assert.match(html(), /6 \/ 10 个行业参与排名/);
  assert.match(html(), /&lt;核对&gt;/);
  assert.match(html(), /分位较高<\/b>B、C、D/);
  assert.match(html(), /分位较低<\/b>E、I、A/);
  assert.doesNotMatch(html(), /900\.00|undefined|NaN/);
  for(const [code,band] of Object.entries({B:'炙热',C:'偏暖',I:'偏冷',A:'偏冷',E:'冰点'}))
    assert.ok(card(code).includes(band));
  for (const code of ['C','D']) assert.match(card(code), /industry-rank">2</);
  for (const code of ['F','G','H','old']) assert.match(card(code), /未入榜/);
  assert.match(card('G'), /PE 有效 0 家/);
  assert.match(card('H'), /有效交易日不足 244 天/);
  for(const label of ['31.00','29.9%','5.14','90.6%','52.92','27.8%','519','498','300','301','490',
                      '2016-12-14 至 2026-12-14','2416 天']) assert.ok(card('A').includes(label),label);
  openSamples.push({closest:()=>node({code:'A'})});
  buttons[0].onclick();
  assert.equal(codes()[0],'E');
  assert.match(card('A'), /class="industry-sample" open/);
  assert.equal(buttons[0]['aria-pressed'],'true');
  assert.equal(buttons[1]['aria-pressed'],'false');
  buttons[2].onclick();
  assert.match(card('A'),/中性/);
  assert.doesNotMatch(html(),/分位较高|分位较低/);
  assert.equal(calls,1);
  navigate(tabs[0]);
  assert.equal(select('#industry-date').hidden,true);
  assert.equal(select('.top-meta').hidden,false);
  timers[600000]();
  assert.equal(calls,1);
  navigate(tabs[1]);
  await tick();
  assert.equal(calls,2);
  assert.match(card('A'),/中性/);
  document.hidden=true;
  timers[600000]();
  assert.equal(calls,2);
  document.hidden=false;
  result={asOf:date,items:[],reason:'历史数据待重算'};
  listeners.visibilitychange();
  await tick();
  assert.match(html(),/历史数据待重算/);
  result=null;
  timers[600000]();
  await tick();
  buttons[1].onclick();
  assert.match(html(),/数据加载失败/);
  console.log('pass');
})().catch(err=>{console.error(err);process.exitCode=1});
"""
        result = subprocess.run(["node", "-e", script, str(ASSETS / "dashboard.js")],
                                timeout=20, capture_output=True, text=True)
        self.assertEqual((result.returncode, result.stdout.strip()), (0, "pass"), result.stderr)
