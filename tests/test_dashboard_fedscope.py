"""Coverage for the FedScope archive and its isolated, independently dated readings."""

from collections import Counter
import json
from pathlib import Path
import shutil
import subprocess
import unittest


STATIC = Path(__file__).resolve().parents[1] / 'financedb' / 'dashboard_static'
SCRIPT = STATIC / 'fedscope.js'
DATA = STATIC / 'fedscope.json'


class FedScopeArchiveTest(unittest.TestCase):
    def test_reviewed_archive_counts_and_rate_contracts(self):
        text = DATA.read_text(encoding='utf-8')
        self.assertNotIn('<', text)
        data = json.loads(text)
        self.assertEqual(data['updatedAt'], '2026-12-16 08:35')
        self.assertEqual(len(data['calendar']), 146)
        self.assertEqual(len(data['committee']), 12)
        self.assertEqual(len(data['speakers']), 22)
        self.assertEqual(len(data['policy']['meetings']), 8)
        self.assertNotIn('tracking', data)
        odds = data['policy']['fw']
        self.assertEqual(Counter(item['meeting'] for item in odds), {'2026-12-09': 12, '2027-01-27': 5})
        self.assertEqual(odds[-1]['v'], data['policy']['hikeProb']['v'])
        self.assertEqual(odds[11]['v'], 100)
        self.assertEqual(odds[12]['v'], 73.5)


@unittest.skipUnless(shutil.which('node'), 'Node.js required for FedScope UI checks')
class FedScopeUiTest(unittest.TestCase):
    def run_js(self, test):
        script = r"""
const assert = require('node:assert/strict');
global.window = {};
const ui=require(process.argv[1]), d=require(process.argv[2]);
assert.equal(typeof window.renderFedScope, 'function');
const state={zone:'bj',query:'',speaker:'',open:new Set(),category:'',range:'',stars:false};
const count = (text, regex) => (text.match(regex)||[]).length;
"""
        result = subprocess.run(['node', '-e', script + test, str(SCRIPT), str(DATA)],
                                text=True, capture_output=True, timeout=12)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_timezone_rollovers_undated_events_and_archive_filters(self):
        self.run_js(r"""
const decision=d.calendar.find(e=>e.d==='2027-01-27');
assert.deepEqual(ui.eventStamp(decision,'ny'), ['2027-01-27','14:00']);
assert.deepEqual(ui.eventStamp(decision,'bj'), ['2027-01-28','03:00']);
assert.deepEqual(ui.eventStamp({d:'2026-12-31',t:'16:00',off:13},'bj'), ['2027-01-01','05:00']);
assert.deepEqual(ui.eventStamp({d:'2026-10-10',t:'08:30',off:12},'bj'), ['2026-10-10','20:30']);
assert.deepEqual(ui.eventStamp({d:'2026-01-01',t:'',off:13},'bj'), ['2026-01-01','未注明时间']);
const archive=ui.timeline(d,'bj');
assert.equal(archive.filter(e=>e.past).length,128);
assert.equal(archive.find(e=>e.ev==='12 月费城联储制造业指数').time,'21:30');
assert.equal(archive.find(e=>e.ev==='11 月成屋签约销售指数').day,'2026-12-17');
assert.equal(archive.find(e=>e.ev==='11 月成屋销售（年化）').day,'2026-12-09');
assert.equal(archive.find(e=>e.ev==='12 月 CPI').day,'2027-01-13');
assert.equal(archive.filter(e=>e.week).length,9);
assert.equal(ui.timeline(d,'ny').filter(e=>e.week).length,9);
assert.equal(count(ui.calendar(d,state), /class="fs-event"/g),146);
assert.equal(count(ui.calendar(d,{...state,range:'week'}), /class="fs-event"/g),9);
const rate=ui.calendar(d,{...state,range:'2027-01',category:'美联储',stars:true});
assert.equal(count(rate,/class="fs-event"/g),1);
assert.match(rate,/03:00/);
assert.equal(count(ui.calendar(d,{...state,range:'week',category:'通胀'}),/data-event=/g),0);
""")

    def test_pages_separate_probability_targets_and_label_periods(self):
        self.run_js(r"""
const copy=JSON.stringify(d);
assert.equal(Object.keys(ui.pages).length,9);
for (const [key,page] of Object.entries(ui.pages)) {
  const body=page(d,state);
  assert.doesNotMatch(body,/undefined|NaN|<script|javascript:/,key);
  assert.ok(body.length>120,key);
}
assert.equal(count(ui.pages.policy(d,state), /<polyline/g),2);
assert.match(ui.pages.policy(d,state),/2026-12-09 会议/);
assert.match(ui.pages.policy(d,state),/2027-01-27 会议/);
assert.match(ui.pages.jobs(d,state),/11 月行业就业增减/);
assert.match(ui.pages.inflation(d,state),/11 月 CPI 分项环比/);
assert.match(ui.pages.inflation(d,state),/10 月 CPI 同比缺失/);
assert.equal(count(ui.pages.sources(d,state), /rel="noopener noreferrer"/g),6);
assert.equal(count(ui.pages.speakers(d,state), /<article/g),22);
assert.match(ui.pages.committee(d,state),/data-fs-member="Anna Paulson"/);
assert.equal(ui.matches(d,{...state,query:'john c. williams'}).length,4);
assert.equal(ui.matches(d,{...state,query:'Michael S. Barr'}).length,2);
assert.ok(ui.matches(d,{...state,speaker:'voter'}).every(x=>x.voter));
assert.ok(ui.matches(d,{...state,speaker:'hawk'}).every(x=>x.st==='hawk'));
assert.match(ui.brief(d),/参考快照/);
assert.match(ui.brief(d),/2026-12-16/);
assert.match(ui.brief(d),/80.4%/);
assert.equal(JSON.stringify(d),copy);
""")

    def test_rolling_feed_dates_isolation_and_safe_links(self):
        self.run_js(r"""
const s={...state,now:Date.parse('2026-12-16T08:30:00Z'),search:'',group:'',period:'upcoming',view:'official',
  macro:{
    calendar:[{d:'2026-12-16',t:'14:00',off:13,ev:'联储声明',cat:'美联储',src:'FOMC',checked:'2026-12-16',
      url:'https://www.federalreserve.gov/monetarypolicy/fomccalendars.htm'},
      {d:'2026-12-17',t:'',off:null,ev:'仅有日期',cat:'增长',src:'NYFed',url:'javascript:document.write(1)'}],
    speeches:[{speech_date:'2026-12-12',title:'<img src=x>',source_url:'https://fakefed.org/x',speaker:'Bowman'}],
    announcements:[{day:'2026-12-15',name:'就业',actual:'0',forecast:'12',prior:'10'}]}};
const schedule=ui.pages.calendar(d,s);
assert.match(schedule,/2026-12-17 <b>03:00/);
assert.match(schedule,/未注明时间/);
assert.equal(count(schedule,/rel="noopener noreferrer"/g),1);
assert.doesNotMatch(schedule,/javascript:|快照时的后续日程/);
assert.match(ui.pages.calendar(d,{...s,zone:'ny'}),/14:00/);
assert.match(ui.pages.calendar(d,{...s,view:'actual'}),/<b>0<\/b>/);
assert.match(ui.pages.calendar(d,{...s,view:'archive'}),/快照时的后续日程/);
assert.doesNotMatch(ui.pages.speakers(d,s),/<img|fakefed\.org/);
assert.match(ui.pages.speakers(d,s),/Bowman/);
assert.doesNotMatch(ui.pages.speakers(d,{...s,search:'other'}),/Bowman/);
""")

    def test_monthly_gaps_do_not_bridge_lines_fills_or_endpoint_labels(self):
        self.run_js(r"""
const current={name:'美国 CPI 同比',date:'2026-12-01',unit:'%',value:2.9,source:'FRED',
  points:[['2026-08-01',3],['2026-09-01',3.1],['2026-11-01',3.2],['2026-12-01',2.9]]};
for (const id of ['cpi','coreCpi','u6','balance']) {
  const graph=ui.observations({observed:[{...current,id}]},state);
  assert.match(graph,/2026-10 缺少读数/);
  assert.match(graph,/4 期/);
  assert.equal(count(graph,/<polyline/g),2);
  assert.equal(count(graph,/<polygon/g),2);
  assert.match(graph,/cx="113.0"/);
  assert.match(graph,/cx="323.0"/);
}
const daily=ui.observations({observed:[{...current,id:'us10'}]},state);
assert.doesNotMatch(daily,/缺少读数/);
assert.equal(count(daily,/<polyline/g),1);
""")

    def test_meeting_probabilities_and_archive_never_mix(self):
        self.run_js(r"""
const macro={exportWarning:true,fedwatch:{asOf:'2026-12-21',meeting:'2027-03-17',
  ranges:[{lowerBp:350,upperBp:375,probability:33.4},{lowerBp:375,upperBp:400,probability:66.6}]}};
const panel=ui.marketPricing(macro);
assert.match(panel,/2027-03-17 会议/);
assert.match(panel,/2026-12-21（美东）/);
assert.match(panel,/3.50% 至 3.75%/);
assert.match(panel,/66.60%/);
assert.match(panel,/未通过核验/);
assert.doesNotMatch(panel,/80.4%|加息/);
assert.match(ui.marketPricing({}),/仅有历史快照/);
assert.match(ui.marketPricing({}),/www.cmegroup.com/);
assert.match(ui.brief(d),/80.4%/);
assert.doesNotMatch(ui.pages.policy(d,{...state,macro}),/66.60%/);
""")

    def test_market_observations_have_their_own_date_and_notice(self):
        self.run_js(r"""
const archive=ui.brief(d);
for (const missing of [null,{}, {observed:[]}, {observed:[{id:'x',date:'2026-12-19',value:null}]}]) {
  const empty=ui.observations(missing,state);
  assert.match(empty,/暂无/);
  assert.doesNotMatch(empty,/80.4%|0.00%/);
}
const macro={observed:[
  {id:'effr',name:'EFFR',date:'2026-12-18',unit:'%',value:3.52,source:'纽约联储',
    points:[['2026-12-17',3.52],['2026-12-18',3.52]]},
  {id:'us2',name:'美债',date:'2026-12-17',unit:'%',value:0,source:'财政部',points:[]}
],nyfedNotice:'F.R. <Fed> & notice'};
const text=ui.observations(macro,state);
assert.match(text,/2026-12-18 · 纽约联储/);
assert.match(text,/3.52%/);
assert.match(text,/0.00%/);
assert.match(text,/F.R. &lt;Fed&gt; &amp; notice/);
assert.doesNotMatch(text,/BLS does not endorse/);
macro.observed.push({id:'u6',name:'U-6',value:9.1,date:'2026-11-01',source:'BLS',unit:'%'});
assert.match(ui.observations(macro,state),/BLS does not endorse any derived product or this redistribution\./);
assert.doesNotMatch(text,/NaN|80.4%/);
assert.match(text,/<polyline/);
assert.doesNotMatch(ui.observations(macro,{...state,indicator:'us2'}),/<polyline/);
assert.equal(ui.brief(d),archive);
""")

    def test_archive_content_and_invalid_links_remain_inert(self):
        self.run_js(r"""
d.calendar[0].ev='<img src=x onerror=alert(1)>';
d.sources.push({u:'javascript:alert(1)',n:'<svg>',p:'x',label:'bad'});
d.sources.push({u:'https://www.bls.gov.example.net',n:'x',p:'x',label:'bad'});
assert.match(ui.pages.calendar(d,state),/&lt;img/);
assert.doesNotMatch(ui.pages.calendar(d,state),/<img/);
assert.doesNotMatch(ui.pages.sources(d,state),/<svg>|javascript:|example\.net/);
assert.equal(count(ui.pages.sources(d,state), /<a href=/g),6);
""")


if __name__ == '__main__':
    unittest.main()
