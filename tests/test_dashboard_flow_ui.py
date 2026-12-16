"""Run the actual funds tab controller with a small DOM and network stand-ins."""
from pathlib import Path
import shutil
import subprocess
import unittest


SCRIPT = Path(__file__).resolve().parents[1] / "financedb" / "dashboard_static" / "flow.js"

FIXTURE = r"""
const assert=require('node:assert/strict');
const fs=require('node:fs');
const nodes=new Map(), polls=new Map(), calls=[];
const el=id=>{
  if(!nodes.has(id)) nodes.set(id,{hidden:false,querySelector:el,addEventListener(_,cb){this.click=cb}});
  return nodes.get(id);
};
const document={getElementById:el,querySelector:el,querySelectorAll:()=>[]};
const window={renderFlowETF:(root, data)=>root.date=data?.asOf};
const tick=()=>new Promise(resolve=>setImmediate(resolve));
const request=(path,{signal})=>new Promise(resolve=>calls.push({path,signal,
  ok:value=>resolve({ok:true,json:async()=>value}), fail:()=>resolve({ok:false})}));
const setTimer=(fn,ms)=>{polls.set(ms, fn);return ms};
new Function('window','document','fetch','setInterval','clearInterval',fs.readFileSync(process.argv[1],'utf8'))
  (window,document,request,setTimer,key=>polls.delete(key));
const activate=window.flowPage.active;
const click=(dataset={},id='')=>el('view-flow').click({target:{closest:()=>({dataset,id,hasAttribute:()=>false})}});
const row={name:'<svg onload=bad>',net:150000000,pct:2.5,chg:1.8};
const data={positive:1,negative:0,total:1,totalNet:row.net,totalTop:100,inflow:[row],outflow:[],
            state:'live',asOf:'2026-12-16 10:42',source:'东财'};
const html=()=>el('fund-board').innerHTML;
(async()=>{
  activate(true);activate(true);
  assert.equal(calls.length,2);
  assert.deepEqual(calls.map(c=>c.path),['/api/flow?part=daily','/api/flow?part=live']);
  calls[0].ok({latest:data,etf:{asOf:'2026-12-15'}});
  calls[1].ok({live:{...data,stale:true,state:'archived',asOf:'2026-12-15 11:03'}});
  await tick();
  assert.match(html(),/历史快照/);
  assert.doesNotMatch(html(),/今日|样本合计|fund-ring|<svg/);
  assert.match(html(),/2026-12-15 11:03/);
  polls.get(60000)();polls.get(60000)();
  assert.equal(calls.length,3);
  calls[2].ok({live:{...data,source:'通达信',fallback:true,participation:{
    asOf:'2026-12-16 10:40',items:[{name:'电子',up:2,count:4,amountShare:13}]
  }}});
  await tick();
  assert.match(html(),/整榜切换到通达信/);
  assert.match(el('fund-participation').innerHTML,/上涨 2 \/ 4 家/);
  assert.doesNotMatch(html(),/样本合计/);
  click({fund:'etf'});
  polls.get(60000)();
  assert.equal(calls.length,3);
  assert.equal(el('fund-etf').date,'2026-12-15');
  click({fund:'main'});
  activate(false);
  assert.equal(polls.size,0);
  assert(calls.at(-1).signal.aborted);
  calls[3].ok({live:data});
  await tick();
  activate(true);
  calls.at(-1).ok({live:data});
  calls.at(-2).ok({});
  await tick();
  assert.match(html(),/净流入板块占比/);
  assert.match(html(),/&lt;svg/);
  polls.get(60000)();calls.at(-1).fail();
  await tick();
  assert.match(el('fund-error').textContent,/刷新失败/);
  assert.doesNotMatch(html(),/样本合计|fund-ring/);
  activate(false);
})().catch(e=>{console.error(e);process.exitCode=1});
"""


@unittest.skipUnless(shutil.which("node"), "Node required for funds UI")
class FundsUiTest(unittest.TestCase):
    def test_stale_switching_cancellation_and_escaping(self):
        result = subprocess.run(["node", "-e", FIXTURE, str(SCRIPT)], text=True, capture_output=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)
