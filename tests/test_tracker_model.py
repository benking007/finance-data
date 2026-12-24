"""Run the tracker's financial logic against the shipped reference and deterministic market sessions."""
from pathlib import Path
import shutil
import subprocess
import unittest


STATIC = Path(__file__).resolve().parents[1] / "financedb" / "dashboard_static"
HARNESS = r"""
const assert = require('node:assert/strict');
global.window = {};
const m = require(process.argv[1]), snapshot = require(process.argv[2]);
assert.equal(window.trackerModel, m);
function near(value, expected) {
  assert.ok(Number.isFinite(value) && Math.abs(value - expected) < 1e-9, value + ' != ' + expected);
}
const day = '20261217', yesterday = '20261216', next = '20261218';
const at = (time,d=day) => Date.parse(m.iso(d)+'T'+time+'+08:00');
const a = '510300', b = '159919', w = '159339';
const items = [a,b,w].map(code=>({...snapshot.items.find(i=>i.code===code),
  shape:[['09:35',.1],['11:30',.5],['13:05',.55],['15:00',1]]}));
const reference = {...snapshot,items,shares_history:{20261215:{[a]:50,[b]:80}}};
const prior = [];
for (let t=at('12:00:00')-86400000; prior.length<23; t-=86400000) {
  const d=new Date(t);
  if (d.getUTCDay()%6) prior.unshift(d.toISOString().slice(0,10).replaceAll('-',''));
}
const daily = Object.fromEntries([a,b].map(code=>[code,prior.map((date,i)=>({
  date, close:2, pct:1, amount_yi:i<3?9999:(code===a?100:50)
}))]));
const history = {daily, sessions:[...prior,day], calendar_verified:true,
  shares_history:{[yesterday]:{[a]:10,[b]:20}}};
const payload = {reference, history};
function quotes(t='113000',date=day) {
  return {quotes:{
    [a]:{date, ts:date+t, price:2, amount_yi:60, mktcap_yi:300, pct:1, outer_lots:3, inner_lots:1, shares_yi:14},
    [b]:{date, ts:date+t, price:3, amount_yi:30, mktcap_yi:100, pct:-1, outer_lots:2, inner_lots:3, shares_yi:18},
  }};
}
const noon={now:at('12:10:00')};
"""


@unittest.skipUnless(shutil.which("node"), "Node.js required for the ETF tracker")
class TrackerModelTest(unittest.TestCase):
    def run_js(self, checks):
        result = subprocess.run(
            ["node", "-e", HARNESS + checks, str(STATIC / "tracker-model.js"), str(STATIC / "tracker-snapshot.json")],
            capture_output=True, text=True, timeout=10,
        )
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_attachment_roundtrip_and_isolated_replay(self):
        self.run_js(r"""
const source = JSON.stringify(snapshot);
history.shares_history['20261215']={[a]:345.6};
history.hs300={'20261215':4030};
const saved = {reference:snapshot,history,curves:{[yesterday]:{[a]:Array(48).fill(1)}}};
const replay = m.build(saved,quotes(),{...noon,replay:true});
assert.equal(replay.origin,'file');
assert.equal(replay.replay,true);
assert.equal(replay.closed,true);
assert.equal(replay.day,'20261216');
assert.equal(replay.ts,'20261216153808');
assert.equal(replay.items.length,24);
assert.equal(replay.count,20);
assert.ok(replay.items.every(x=>x.baseOrigin==='file' && x.shapeOrigin==='file'));
const s = replay.stats;
near(s.amount,448.0903);
near(s.base,579.55);
near(s.adjusted,579.55);
near(s.ratio,448.0903/579.55);
near(s.net,68.98077412001327);
near(s.pct,.2789802330695751);
near(s.tail,.136229456741197);
near(s.normalTail,.16822377422586474);
near(replay.items.find(i=>i.code===a).net,-7.242933535235016);
assert.equal(replay.signal.tone,'cool');
const old=m.chartData(saved,true), merged=m.chartData(saved,false);
assert.equal(old.latest_share_date,'20261215');
assert.equal(merged.latest_share_date,yesterday);
assert.equal(Object.keys(old.shares_history).length,273);
assert.equal(Object.keys(old.shares_history['20261106']).length,13);
near(old.shares_history['20261215'][a],599.3239);
near(merged.shares_history['20261215'][a],345.6);
near(merged.shares_history['20261215'][b],old.shares_history['20261215'][b]);
near(merged.shares_history[yesterday][a],10);
assert.deepEqual(old.sessions,[]);
assert.deepEqual(old.hs300,{});
assert.deepEqual(merged.hs300,history.hs300);
assert.equal(JSON.stringify(snapshot),source);
""")

    def test_signal_boundaries_and_missing_direction(self):
        self.run_js(r"""
function signal(delta) {
  return m.signals({amount:100,ratio:1,net:1,pct:0,tail:0,normalTail:.125,...delta});
}
assert.equal(signal({ratio:null}).tone,'none');
assert.equal(signal({ratio:2,net:null}).tone,'none');
assert.equal(signal({ratio:1.8}).tone,'hot');
assert.equal(signal({ratio:1.8,net:0}).tone,'mid');
assert.equal(signal({ratio:1.7999}).tone,'mid');
assert.equal(signal({ratio:1.3}).tone,'mid');
assert.equal(signal({ratio:1.2999}).tone,'cool');
assert.equal(signal({tail:.2}).tone,'cool');
assert.equal(signal({tail:.2001}).tone,'mid');
assert.equal(signal({tail:.2001,net:-1}).tone,'cool');
assert.match(signal({pct:.2}).title,/走高/);
assert.match(signal({pct:-.2,net:5}).title,/仍有承接/);
assert.match(signal({pct:-.2,net:4.99}).title,/少量承接/);
assert.match(signal({net:5}).title,/买盘占优/);
assert.match(signal({net:-5}).title,/卖盘占优/);
assert.match(signal({net:-4.99}).title,/均衡/);
assert.equal(m.netBuy({outer_lots:0,inner_lots:0,amount_yi:100}),null);
assert.equal(m.netBuy({outer_lots:10,amount_yi:100}),null);
near(m.netBuy({outer_lots:1,inner_lots:3,amount_yi:100}),-50);
""")

    def test_stale_daily_history_cannot_supply_twenty_day_average(self):
        self.run_js(r"""
const staleHistory = {...history, sessions: prior};
const future = m.build({reference, history:staleHistory},quotes('113000',next),{now:at('11:30:00',next)});
assert.equal(future.stats.base,null);
assert.equal(future.stats.ratio,null);
assert.equal(future.signal.tone,'none');
""")

    def test_beijing_lunch_restart_and_close(self):
        self.run_js(r"""
const lunch=m.build(payload,quotes(),noon);
assert.equal(lunch.origin,'quotes');
assert.equal(lunch.stale,false);
assert.equal(lunch.closed,false);
assert.equal(lunch.count,2);
assert.equal(lunch.missing,1); // missing watch quote cannot spoil the core readings
assert.equal(lunch.shapeFile,true);
near(lunch.stats.amount,90);
near(lunch.stats.base,150);
near(lunch.stats.adjusted,75);
near(lunch.stats.ratio,1.2);
near(lunch.stats.net,24);
near(lunch.stats.pct,.5);
assert.equal(lunch.stats.tail,null);
assert.equal(m.build(payload,quotes('110000'),noon).stale,true);
assert.equal(m.build(payload,quotes(),{now:at('13:00:01')}).stale,true);
const pm=m.build(payload,quotes('130500'),{now:at('13:05:30')});
assert.equal(pm.stale,false);
near(pm.stats.adjusted,82.5);
assert.equal(m.build(payload,quotes('130500'),{now:at('13:09:01')}).stale,true);
assert.equal(m.build(payload,quotes('145959'),{now:at('15:00:01')}).stale,true);
const close=m.build(payload,quotes('150000'),{now:at('15:30:00')});
assert.equal(close.closed,true);
assert.equal(close.stale,false);
near(close.stats.adjusted,150);
near(close.stats.ratio,.6);
near(m.progress([[575,.1],[580,.2]],577),.14);
""")

    def test_mixed_missing_or_outdated_quotes_and_daily_fallback(self):
        self.run_js(r"""
const mixed=quotes(), partial=quotes(), lagged=quotes();
mixed.quotes[b]=quotes('151000',yesterday).quotes[b];
delete partial.quotes[b];
lagged.quotes[a].ts=day+'112559';
for (const batch of [null, mixed, partial, lagged, quotes('101500',yesterday)]) {
  const result=m.build(payload,batch,noon);
  assert.equal(result.origin,'file');
  assert.equal(result.day,yesterday);
}
const addBar = code => [...daily[code],{date:day, amount_yi:code===a?180:30, close:2, pct:code===a?1:-1}];
daily[a]=addBar(a);
assert.equal(m.build(payload,null,noon).origin,'file');
daily[b]=addBar(b);
history.shares_history[day]={[a]:12,[b]:18};
const closed={now:at('16:30:00')};
for (const batch of [null,mixed,partial,quotes('140000'),quotes('150000',yesterday)]) {
  const x=m.build(payload,batch,closed);
  assert.equal(x.origin,'daily');
  assert.equal(x.day,day);
  assert.equal(x.closed,true);
  near(x.stats.amount,210);
  near(x.stats.ratio,1.4);
  near(x.stats.pct,-.2);
  assert.equal(x.stats.net,null);
  assert.equal(x.signal.tone,'none');
  near(x.items[0].subscription,4);
}
assert.equal(m.build(payload,quotes('150000'),closed).origin,'quotes');
""")

    def test_missing_previous_shares_do_not_span_sessions(self):
        self.run_js(r"""
const full=m.build(payload,quotes(),noon);
near(full.items[0].subscription,8);
near(full.items[1].subscription,-6);
assert.equal(full.items[0].compareDate,yesterday);
delete history.shares_history[yesterday][a];
const partial=m.build(payload,quotes(),noon);
assert.equal(partial.items[0].subscription,null);
near(partial.items[1].subscription,-6);
delete history.shares_history[yesterday];
assert.equal(m.build(payload,quotes(),noon).items[0].subscription,null);
const unverified={reference,history:{sessions:['20261215',day],calendar_verified:false}};
assert.equal(m.build(unverified,quotes(),noon).items[0].subscription,null);
history.shares_history[yesterday]={[a]:10,[b]:20};
const noSize=quotes();
noSize.quotes[a].shares_yi=null;
assert.equal(m.build(payload,noSize,noon).items[0].subscription,null);
// A missing baseline session may not be replaced by a 21st, older bar.
daily[a].splice(-4,1);
const incomplete=m.build(payload,quotes(),noon);
assert.equal(incomplete.items[0].base,null);
near(incomplete.items[1].base,50);
assert.equal(incomplete.stats.ratio,null);
assert.equal(incomplete.signal.tone,'none');
""")

    def test_unchanged_shares_are_screened_by_exchange(self):
        self.run_js(r"""
const sh=snapshot.items.filter(i=>i.group==='core' && i.tcode.startsWith('sh')).slice(0,10);
const pair=quotes(), previous=history.shares_history[yesterday];
const data={reference:{...reference,items:[...sh,items[1]]},history};
const template=pair.quotes[a];
sh.forEach(({code},i)=>{
  previous[code]=10;
  pair.quotes[code]={...template,shares_yi:i<7?10:11};
});
const flagged=m.build(data,pair,noon);
assert.ok(flagged.items.slice(0,10).every(i=>i.suspect && i.subscription===null));
near(flagged.items[10].subscription,-6); // Shanghai cannot suppress Shenzhen
pair.quotes[sh[6].code].shares_yi=11;
const back=m.build(data,pair,noon);
near(back.items[0].subscription,0);
near(back.items[6].subscription,2);
""")

    def test_backfill_counts_whole_days_and_never_uses_today_for_the_baseline(self):
        self.run_js(r"""
const shape=Array.from({length:48},(_,i)=>(i+1)/48);
const curves={[yesterday]:{[a]:shape,[w]:shape},[day]:{[a]:shape,[b]:shape}};
const backfilled={[yesterday]:[a],[day]:[a,b]};
const first=m.build({...payload,curves,backfilled},quotes(),noon);
assert.deepEqual(first.coverage,[
  {day,count:2,automatic:0,filled:2,missing:[w]},
  {day:yesterday,count:2,automatic:0,filled:1,missing:[b]},
]);
assert.deepEqual(first.items.map(row=>[row.sampleDays,row.filledDays]),[[1,1],[0,0],[1,0]]);
assert.equal(first.shapeFile,true);
const later=m.build({...payload,curves,backfilled},quotes('113000',next),{now:at('11:30:01',next)});
assert.deepEqual(later.items.map(row=>[row.sampleDays,row.filledDays]),[[2,2],[1,1],[1,0]]);
assert.deepEqual(m.build({...payload,curves,backfilled},null,{replay:true}).coverage,[]);
""")

    def test_live_coverage_is_separate_from_quotes_and_historical_samples(self):
        self.run_js(r"""
const intraday={day,through:'11:30',slots:24,count:2,total:3,closed:false,stale:false};
const data={...payload,intraday};
const current=m.build(data,quotes(),noon), baseline=m.build(payload,quotes(),noon);
assert.deepEqual(current.intraday,intraday);
assert.deepEqual(current.stats,baseline.stats);
assert.deepEqual(current.signal,baseline.signal);
assert.deepEqual(current.items,baseline.items);
assert.deepEqual(current.coverage,[]);
assert.equal(m.build(data,quotes(),{...noon,replay:true}).intraday,null);
assert.equal(m.build(data,quotes(),{now:at('11:29:00')}).intraday,null);
assert.equal(m.build(data,quotes(),{now:at('13:20:00')}).intraday.stale,true);
assert.equal(m.build(data,quotes(),{now:at('09:30:00',next)}).intraday,null);
const complete=Array(48).fill(1);
const curves={[day]:{[a]:complete,[b]:complete,[w]:complete}};
const full={...payload,curves,automatic:{[day]:[a]},backfilled:{[day]:[b]}};
const later=m.build(full,quotes('113000',next),{now:at('11:30:01',next)});
assert.deepEqual(later.coverage,[{day,count:3,automatic:1,filled:1,missing:[]}]);
assert.deepEqual(later.items.map(x=>[x.sampleDays,x.automaticDays,x.filledDays]),[[1,1,0],[1,0,1],[1,0,0]]);
""")

    def test_independent_last_twenty_complete_intraday_curves(self):
        self.run_js(r"""
// 11:30 is grid point 24. Different instruments may miss different sessions.
const shape=fraction=>Array.from({length:48},(_,i)=>i<24?fraction*(i+1)/24:fraction+(1-fraction)*(i-23)/24);
const curves={};
prior.forEach((d,i)=>{
  curves[d]={};
  if (i<21) curves[d][a]=shape(i===0?.99:.25);
  if (i>=3) curves[d][b]=shape(.75);
});
curves[prior.at(-1)][a]=[.99]; // one incomplete sample, two out-of-window days
curves[day]={[a]:shape(.99),[b]:shape(.99)};
curves[next]={[a]:shape(.99),[b]:shape(.99)};
const run=()=>m.build({...payload,curves},quotes(),noon);
const full=run();
assert.equal(full.items[0].shapeOrigin,'rolling');
assert.equal(full.items[1].shapeOrigin,'rolling');
assert.equal(full.shapeFile,false);
near(full.items[0].adjusted,25);
near(full.items[1].adjusted,37.5);
near(full.stats.ratio,90/62.5);
const close=m.build({...payload,curves},quotes('150000'),{now:at('15:02:00')});
near(close.stats.tail,1-shape(.99)[41]);
near(close.stats.normalTail,(2*(1-shape(.25)[41])+1-shape(.75)[41])/3);
delete curves[prior[4]][b];
const sparse=run();
assert.equal(sparse.shapeFile,true);
near(sparse.items[0].adjusted,25);
near(sparse.items[1].adjusted,25);
assert.equal(sparse.items[1].shapeOrigin,'file');
""")
