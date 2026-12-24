"""Run the actual funds tab controller with a small DOM and network stand-ins."""
from pathlib import Path
import re
import shutil
import subprocess
import unittest


SCRIPT = Path(__file__).resolve().parents[1] / "financedb" / "dashboard_static" / "flow.js"

HARNESS = r"""
const assert=require('node:assert/strict');
const fs=require('node:fs');
const nodes=new Map(), polls=new Map(), calls=[];
const el=id=>{
  if(!nodes.has(id)) nodes.set(id,{hidden:false,querySelector:el,addEventListener(_,cb){this.click=cb}});
  return nodes.get(id);
};
const document={getElementById:el,querySelector:()=>null,querySelectorAll:()=>[]};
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
const latest=part=>calls.filter(c=>c.path==='/api/flow?part='+part).at(-1);
const noMarket={market:{reason:'沪深主力净额暂缺'}};
"""

FIXTURE = r"""
(async()=>{
  activate(true);activate(true);
  assert.deepEqual(calls.map(c=>c.path).sort(),['/api/flow?part=daily','/api/flow?part=live','/api/flow?part=market']);
  latest('daily').ok({latest:data,etf:{asOf:'2026-12-15'}});
  latest('market').ok(noMarket);
  latest('live').ok({live:{...data,stale:true,state:'archived',asOf:'2026-12-15 11:03'}});
  await tick();
  assert.match(html(),/历史快照/);
  assert.doesNotMatch(html(),/今日|样本合计|fund-ring|<svg/);
  assert.match(html(),/2026-12-15 11:03/);
  polls.get(60000)();polls.get(60000)();
  assert.equal(calls.length,5);
  latest('market').ok(noMarket);
  latest('live').ok({live:{...data,participation:{
    asOf:'2026-12-16 10:40',items:[{name:'电子',up:2,count:4,amountShare:13}]
  }}});
  await tick();
  assert.match(html(),/东财 · 1 个行业板块/);
  assert.doesNotMatch(html(),/行业历史快照/);
  assert.match(el('fund-participation').innerHTML,/上涨 2 \/ 4 家/);
  assert.doesNotMatch(html(),/样本合计/);
  activate(true,'etf');
  polls.get(60000)();
  assert.equal(calls.length,5);
  assert.equal(el('fund-etf').date,'2026-12-15');
  activate(true,'main');
  activate(false);
  assert.equal(polls.size,0);
  assert(latest('live').signal.aborted && latest('market').signal.aborted);
  latest('live').ok({live:data});
  latest('market').ok(noMarket);
  await tick();
  activate(true);
  latest('live').ok({live:data});
  latest('market').ok(noMarket);
  latest('daily').ok({});
  await tick();
  assert.match(html(),/净流入板块占比/);
  assert.match(html(),/&lt;svg/);
  polls.get(60000)();latest('live').fail();latest('market').ok(noMarket);
  await tick();
  assert.match(el('fund-error').textContent,/刷新失败/);
  assert.doesNotMatch(html(),/样本合计|fund-ring/);
  activate(false);
})().catch(e=>{console.error(e);process.exitCode=1});
"""


MARKET = r"""
const market={source:'东财', net:-34780490547, large:-20118676866, extraLarge:-14661813681,
              state:'close', asOf:'2026-12-18 15:00', check:{state:'pending'}};
const card=()=>html().split('</section>')[0];
const update=async (live,market)=>{
  polls.get(60000)();
  latest('live').ok({live});
  latest('market').ok({market});
  await tick();
};
(async()=>{
  activate(true);
  latest('daily').ok({market:{net:2e8,source:'东财',asOf:'2026-12-17'},
               latest:{...data,asOf:'2026-12-16'},month:{...data,days:30}});
  const missing={code:'BK0001.DC',name:'<行业>',reason:'未进入本轮快照'};
  const failed={reason:'东财 HTTP 502',at:'2026-12-18 14:51:00'};
  latest('market').ok({market});
  await tick();
  assert.match(html(),/正在读取行业榜/);
  assert.match(card(),/沪深主力净流出 <strong class="down">347\.80 亿元/);
  assert.match(card(),/东财 · 收盘快照 · 2026-12-18 15:00/);
  assert.match(card(),/-201\.19 亿元/);
  assert.match(card(),/-146\.62 亿元/);
  assert.match(card(),/等待盘后核对/);
  assert.doesNotMatch(card(),/历史快照|1\.50 亿/);
  latest('live').ok({live:{...data, stale:true, state:'archived', asOf:'2026-12-18 14:45',
    positive:132,negative:362,total:494,missing:1,missingBoards:[missing],rosterAsOf:'2026-12-16',
    collectedAt:'2026-12-18 14:45:35',lastFailure:failed}});
  await tick();
  assert.doesNotMatch(card(),/历史快照/);
  assert.match(html(),/行业历史快照/);
  assert.match(html(),/132 净流入/);
  assert.match(html(),/362 净流出/);
  assert.match(html(),/494 \/ 495/);
  assert.match(html(),/2026-12-16 名单.*&lt;行业&gt;.*BK0001.DC.*未进入本轮快照/);
  assert.match(html(),/采集成功 2026-12-18 14:45:35/);
  assert.match(html(),/未更新.*14:51:00/);
  assert.doesNotMatch(html(),/HTTP|502/);
  assert.doesNotMatch(html(),/<行业>|fund-ring/);

  await update({placeholder:true,reason:'行业榜未授权'}, {...market,check:{state:'matched'}});
  assert.match(card(),/与盘后净额一致/);
  assert.match(html(),/行业榜未授权/);
  assert.match(html(),/data-open-close/);
  await update({...data,missing:2,missingBoards:[missing, {code:'BK0002.DC',name:'BK0002.DC',reason:'<无净额>'}]},
    {...market,check:{state:'different',dailyNet:-34700000000,difference:-80490547}});
  assert.match(card(),/与盘后净额不一致.*-347\.00 亿元.*相差 8049\.05 万元/);
  assert.match(html(),/fund-missing/);
  assert.match(html(),/BK0002.DC.*&lt;无净额&gt;/);
  assert.doesNotMatch(html(),/fund-ring|<无净额>|BK0002.DC.*BK0002.DC/);

  await update(data,{...market,check:{state:'unavailable'}});
  assert.match(card(),/盘后净额暂不可核对/);
  await update(data,{...market,check:{state:'pending',reason:'正在核对大盘日表读取权限'}});
  assert.match(card(),/正在核对大盘日表读取权限/);
  assert.doesNotMatch(card(),/未授权/);
  await update(data,{...market,check:{state:'unavailable',reason:'未授权 <日表>'}});
  assert.match(card(),/未授权 &lt;日表&gt;/);
  assert.doesNotMatch(card(),/<日表>/);
  await update(data,{...market,stale:true,lastFailure:failed});
  assert.match(card(),/历史快照/);
  assert.match(card(),/未更新.*14:51:00/);
  assert.doesNotMatch(card(),/HTTP|502/);
  assert.doesNotMatch(card(),/收盘快照|盘后核对/);
  assert.match(html(),/fund-ring/);
  await update(data,noMarket.market);
  assert.equal(html().match(/沪深主力净额暂缺/g).length,1);
  await update(data,{reason:'未授权 <market>'});
  assert.match(html(),/沪深主力净额暂缺.*&lt;market&gt;/);
  assert.doesNotMatch(html(),/沪深主力净流[入出]|<market>|样本合计/);
  assert.match(html(),/fund-ring/);
  await update(data,{net:0,asOf:data.asOf,source:'东财',state:'live'});
  assert.match(card(),/沪深主力净额为零/);
  assert.doesNotMatch(card(),/沪深主力净流[入出]/);
  await update(data,{net:1e8,asOf:data.asOf,source:'东财',state:'live'});
  assert.match(card(),/沪深主力净流入 <strong class="up">1\.00 亿元/);
  polls.get(60000)();latest('market').fail();latest('live').ok({live:data});
  await tick();
  assert.match(el('fund-error').textContent,/沪深主力净额刷新失败/);
  assert.match(card(),/历史快照/);
  assert.doesNotMatch(card(),/盘中/);
  assert.match(html(),/fund-ring/);

  polls.get(60000)();latest('live').fail();latest('market').ok({market});
  await tick();
  assert.match(el('fund-error').textContent,/行业榜刷新失败/);
  assert.doesNotMatch(el('fund-error').textContent,/沪深/);
  assert.match(html(),/行业历史快照/);
  assert.doesNotMatch(card(),/历史快照/);
  assert.match(card(),/收盘快照/);

  click({period:'latest'});
  assert.match(card(),/2\.00 亿元/);
  assert.match(card(),/东财 · 盘后 · 2026-12-17 · 与行业榜日期不同/);
  assert.match(html(),/截至 2026-12-16/);
  click({period:'month'});
  assert.doesNotMatch(html(),/沪深主力|fund-market/);
  assert.match(html(),/累计 30 个交易日/);
  activate(false);
})().catch(e=>{console.error(e);process.exitCode=1});
"""


@unittest.skipUnless(shutil.which("node"), "Node required for funds UI")
class FundsUiTest(unittest.TestCase):
    def run_script(self, scenario):
        result = subprocess.run(["node", "-e", HARNESS + scenario, str(SCRIPT)], text=True, capture_output=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_stale_switching_cancellation_and_escaping(self):
        self.run_script(FIXTURE)

    def test_direct_subpage_skips_the_main_live_feeds_until_selected(self):
        self.run_script(r"""
const topics=[];
window.studyPages={active:key=>topics.push(key)};
activate(true,'crowding');
polls.get(60000)();polls.get(600000)();
assert.deepEqual(calls,[]);
activate(true,'etf');
activate(true,'etf');
polls.get(60000)();
assert.deepEqual(topics,['crowding','']);
assert.deepEqual(calls.map(c=>c.path),['/api/flow?part=daily']);
activate(true,'main');
assert(latest('live') && latest('market'));
activate(false);
calls.forEach(call=>{assert(call.signal.aborted); call.fail();});
assert.equal(polls.size,0);
""")

    def test_history_hint_is_separate_for_turnover_and_traded_amount(self):
        self.run_script(r"""
(async()=>{
  activate(true);
  const item={code:'A',name:'甲',amount_share_n:244,turnover_rate_n:12,breadth:[],heat:[]};
  latest('daily').ok({rotation:{asOf:'2026-12-22',items:[item],dates:[]}});
  latest('market').ok(noMarket);
  latest('live').ok({live:data});
  await tick();
  activate(true,'crowd');
  assert.match(el('fund-crowd').innerHTML,/等权换手有 1 个行业仅 12 日，还差 232 日/);
  assert.doesNotMatch(el('fund-crowd').innerHTML,/成交占比有 1 个/);
  activate(false);
})().catch(e=>{console.error(e);process.exitCode=1});
""")

    def test_industry_periods(self):
        html = SCRIPT.with_name("index.html").read_text(encoding="utf-8")
        section = html.partition('id="fund-main"')[2].partition("</section>")[0]
        self.assertEqual(re.findall(r'data-period="([^"]+)"', section), ["live", "latest", "month"])

    def test_independent_market_clock_direction_reconciliation_and_missing_boards(self):
        self.run_script(MARKET)
