"""Use a tiny local DOM to exercise the tracker's charts without browser dependencies."""
from pathlib import Path
import shutil
import subprocess
import unittest


SCRIPT = Path(__file__).resolve().parents[1] / "financedb/dashboard_static/tracker-charts.js"
DOM = r"""
const fs = require('node:fs'), assert = require('node:assert/strict');
class Element {
  constructor(tag) {
    Object.assign(this, {tag, children:[], attrs:{}, style:{}, clientWidth:330, offsetWidth:128});
  }
  append(...children) { for (const c of children) { c.parent = this; this.children.push(c); } }
  replaceWith(next) {
    const i = this.parent.children.indexOf(this);
    this.parent.children[i] = next;
    next.parent = this.parent;
  }
  replaceChildren(...children) { this.children = []; this.append(...children); }
  setAttribute(key, value) { this.attrs[key] = String(value); }
  getBoundingClientRect() { return {left:30, width:this.clientWidth}; }
  all(tag) {
    const match = tag.startsWith('.') ? (this.className === tag.slice(1) || this.attrs.class === tag.slice(1)) : this.tag === tag;
    return [...(match ? [this] : []), ...this.children.flatMap(c => c.all(tag))];
  }
  querySelector(tag) { return this.all(tag)[0]; }
  set innerHTML(value) { throw Error('Rendered untrusted inline markup'); }
}
const document = {createElement: tag => new Element(tag), createElementNS: (_,tag) => new Element(tag)};
const window = {}, root = new Element('section');
new Function('window','document',fs.readFileSync(process.argv[1], 'utf8'))(window, document);
const items = [{code:'510300',group:'core'},{code:'159919',group:'core'}, {code:'159339',group:'watch'}];
const render = data => window.renderTrackerCharts(root,{items,...data});
const plot = i => root.all('.tc-plot')[i], note = i => root.all('.tc-note')[i];
const dates = [];
const start = Date.parse('2025-12-01');
for (let i=0; dates.length<250; i++) {
  const d = new Date(start + i*86400000);
  if (d.getUTCDay()>0 && d.getUTCDay()<6) dates.push(d.toISOString().slice(0,10).replaceAll('-',''));
}
const row = n => ({'510300':n,'159919':10,'159339':n*20});
"""


@unittest.skipUnless(shutil.which("node"), "Node.js required for tracker chart tests")
class TrackerChartsTest(unittest.TestCase):
    def run_js(self, checks):
        result = subprocess.run(
            ["node", "-e", DOM + checks, str(SCRIPT), str(SCRIPT.with_name("tracker-info.js"))], capture_output=True, text=True, timeout=10,
        )
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_independent_periods_prior_day_base_and_refresh(self):
        self.run_js(r"""
const history = Object.fromEntries(dates.map((d,i) => [d,row(100+i)]));
const input = {shares_history:history, sessions:dates};
render(input);
assert.equal(plot(0).all('rect').length,242);
assert.equal(plot(1).attrs['aria-valuemax'],'243');
assert.ok(plot(0).attrs['aria-valuetext'].includes('+1.00 亿份'));
assert.ok(plot(1).attrs['aria-valuetext'].includes((359 / 117 * 100).toFixed(2)));
const buttons = root.all('button');
assert.equal(buttons[2].attrs['aria-pressed'],'true');
buttons[0].onclick();
assert.equal(plot(0).all('rect').length,60);
assert.equal(plot(1).attrs['aria-valuemax'],'243');
buttons[4].onclick();
assert.equal(plot(1).attrs['aria-valuemax'],'121');
assert.ok(plot(1).attrs['aria-valuetext'].includes('+' + (359/239*100-100).toFixed(2)+'%'));
const previous = plot(0);
render(input);
assert.equal(plot(0),previous);
history[dates.at(-1)] = row(347);
render(input);
assert.equal(plot(0).all('rect').length,60);
assert.equal(plot(1).attrs['aria-valuemax'],'121');
assert.match(plot(0).attrs['aria-valuetext'],/-1\.00 亿份/);
assert.equal(plot(0).all('rect').at(-1).attrs.fill, '#0274f4');
""")

    def test_calendar_gaps_missing_core_and_unsafe_values(self):
        self.run_js(r"""
const sessions = ['20261211','20261214','20261215','20261216','20261217','20261218'];
for (const missing of [undefined, {}, {'510300': null}, row(0), row(NaN), row(true), row(-1), row('<svg>')]) {
  const shares_history = {
    20261211:row(90),20261214:row(100),20261216:row(120),20261217:row(110),20261218:row(130),
    '20261301':row(4),'<img src=bad>':row(6),
  };
  if (missing !== undefined) shares_history[20261215] = missing;
  render({shares_history,sessions,latest_share_date:'20261217'});
  assert.equal(plot(0).all('rect').length,2);
  assert.equal(plot(1).all('path').filter(el=>el.attrs.stroke).length,2);
  assert.match(plot(1).attrs['aria-valuetext'],/2026-12-17 .*120\.00.*\+20\.00%/);
  assert.match(note(0).children[1].textContent,/留空/);
}
render({shares_history:{20261211:row(1),20261214:row(1)}});
assert.equal(plot(0).all('rect').length,1);
assert.match(plot(0).attrs['aria-valuetext'],/变化 0\.00/);
render({shares_history:{20261214:row(1),20261216:row(3)}});
assert.equal(plot(0).all('.tc-empty').length,1);
const holiday = {shares_history:{20261214:row(1),20261216:row(3)},sessions:['20261214','20261216']};
render(holiday);
assert.equal(plot(0).all('rect').length,1);
render({...holiday,calendar_verified:false});
assert.equal(plot(0).all('.tc-empty').length,1);
render({items:[items.at(-1)],shares_history:holiday.shares_history});
assert.equal(root.all('svg').length,0);
render({});
assert.equal(root.all('.tc-empty').length,2);
""")

    def test_keyboard_pointer_and_touch(self):
        self.run_js(r"""
render({shares_history:{20261211:row(90),20261214:row(95),20261215:row(100)}});
const chart = plot(1), tip = chart.querySelector('.tc-tip');
assert.equal(chart.tabIndex,0);
assert.equal(chart.attrs.role,'slider');
const press = key => chart.onkeydown({key, preventDefault(){}});
press('Home');
assert.match(tip.textContent,/2026-12-11.*\n指数 100\.00/);
press('ArrowRight');
assert.match(tip.textContent,/2026-12-14.*\n指数 105\.00/);
press('End');
assert.equal(chart.attrs['aria-valuenow'],'3');
press('ArrowLeft');
assert.equal(chart.attrs['aria-valuenow'],'2');
press('Escape');
assert.equal(tip.hidden,true);
chart.onpointerdown({clientX:30,pointerType:'touch'});
assert.equal(tip.hidden,false);
assert.equal(chart.attrs['aria-valuenow'],'1');
chart.onpointermove({clientX:359,pointerType:'mouse'});
assert.equal(chart.attrs['aria-valuenow'],'3');
assert.ok(parseFloat(tip.style.left)+tip.offsetWidth<=chart.clientWidth);
chart.onpointerleave({pointerType:'mouse'});
assert.equal(tip.hidden,true);
""")

    def test_benchmark_rebases_with_shares_and_preserves_independent_periods(self):
        self.run_js(r"""
const history = Object.fromEntries(dates.map((d,i) => [d,row(100+i)]));
const hs300 = Object.fromEntries(dates.map((d,i) => [d,4000+i*10]));
const input = {shares_history:history, sessions:dates, hs300};
render(input);
const benchmark = () => plot(1).all('path').filter(p => p.attrs['stroke-dasharray']==='5 3');
assert.equal(benchmark().length,1);
assert.equal(root.querySelector('.tc-benchmark').children[0].textContent,(6490/4070*100).toFixed(2));
const buttons = root.all('button');
buttons[3].onclick();
assert.equal(plot(0).all('rect').length,242);
assert.equal(plot(1).attrs['aria-valuemax'],'61');
assert.ok(plot(1).attrs['aria-valuetext'].includes('沪深300 '+(6490/5890*100).toFixed(2)));
const chart = plot(1);
chart.onkeydown({key:'Home',preventDefault(){}});
assert.match(chart.attrs['aria-valuetext'],/指数 100\.00.*\n沪深300 100\.00/);
chart.onpointerdown({clientX:359,pointerType:'touch'});
assert.ok(chart.querySelector('.tc-tip').textContent.includes('沪深300 '+(6490/5890*100).toFixed(2)));
render(input);
assert.equal(plot(1),chart);
hs300[dates.at(-1)] = 5890 * 2;
render(input);
assert.match(plot(1).attrs['aria-valuetext'],/沪深300 200\.00 .*\+100\.00%/);
assert.ok(plot(1).all('text').some(t=>Number(t.textContent)>200));
delete input.hs300;
render(input);
assert.equal(benchmark().length,0);
assert.equal(root.querySelector('.tc-benchmark').children[0].textContent,'—');
assert.match(note(1).children[1].textContent,/基期缺少沪深300收盘价/);
""")

    def test_benchmark_requires_the_same_base_and_breaks_at_unpaired_or_unverified_days(self):
        self.run_js(r"""
const sessions = dates.slice(0,5);
const shares_history = Object.fromEntries(sessions.map((d,i) => [d,row(100+i)]));
const hs300 = Object.fromEntries(sessions.map((d,i) => [d,4400+i*44]));
const input = {shares_history,sessions,hs300};
const curves = () => plot(1).all('path').filter(p => p.attrs.stroke);
for (const missing of [undefined, null, 0, -1, Infinity, true, '4300', '<svg>']) {
  hs300[sessions[0]] = missing;
  render(input);
  assert.equal(curves().length,1);
  assert.match(plot(1).attrs['aria-valuetext'],/103\.64.*\n沪深300 无法对照/);
}
hs300[sessions[0]] = 4400;
delete hs300[sessions[2]];
render(input);
assert.equal(curves().length,3); // One share path and two benchmark paths.
assert.match(note(1).children[1].textContent,/4 日可对照沪深300/);
plot(1).onkeydown({key:'Home',preventDefault(){}});
for(let i=0;i<2;i++) plot(1).onkeydown({key:'ArrowRight',preventDefault(){}});
assert.match(plot(1).attrs['aria-valuetext'],/指数 101\.82.*\n沪深300 无法对照/);
hs300[sessions[2]] = 4488;
delete shares_history[sessions[2]];
render(input);
assert.equal(curves().length,4);
delete shares_history[sessions[0]];
render(input);
assert.match(plot(1).attrs['aria-valuetext'],/沪深300 102\.97/);
shares_history[sessions[0]] = row(100);
render({...input, sessions:[], calendar_verified:false});
assert.equal(curves().length,4);
""")

    def test_dual_axis_separates_share_index_and_hs300_across_periods(self):
        self.run_js(r"""
const history = Object.fromEntries(dates.map((d,i) => [d,row(100+i)]));
// HS300 stays near 100 after rebase so a shared axis would hide its moves.
const hs300 = Object.fromEntries(dates.map((d,i) => [d, 4000 + Math.sin(i/8)*80]));
render({shares_history:history, sessions:dates, hs300});
const axisClass = el => el.attrs.class || el.className;
const leftTicks = () => plot(1).all('text').filter(t => axisClass(t) === 'tc-axis-left' && t.textContent !== '加仓指数');
const rightTicks = () => plot(1).all('text').filter(t => axisClass(t) === 'tc-axis-right' && t.textContent !== '沪深300');
const titles = () => plot(1).all('text').filter(t => axisClass(t) === 'tc-axis-left' || axisClass(t) === 'tc-axis-right').map(t => t.textContent);
function assertDual(period, size) {
  assert.equal(plot(1).attrs['aria-valuemax'], String(size + 1), period);
  assert.deepEqual(titles().filter(t => t === '加仓指数' || t === '沪深300'), ['加仓指数', '沪深300'], period);
  const left = leftTicks().map(t => Number(t.textContent));
  const right = rightTicks().map(t => Number(t.textContent));
  assert.equal(left.length, 5, period);
  assert.equal(right.length, 5, period);
  assert.ok(left.every(Number.isFinite) && right.every(Number.isFinite), period);
  // Share index swings far from 100; HS300 stays in a tight band around 100.
  const leftSpan = Math.max(...left) - Math.min(...left);
  const rightSpan = Math.max(...right) - Math.min(...right);
  assert.ok(leftSpan > rightSpan * 2, period + ' independent scales');
  assert.ok(rightSpan < 20, period + ' right span');
  const orange = plot(1).all('path').filter(p => p.attrs.stroke === '#fe6d1d');
  const blue = plot(1).all('path').filter(p => p.attrs['stroke-dasharray'] === '5 3');
  assert.equal(orange.length, 1, period);
  assert.equal(blue.length, 1, period);
  assert.match(root.querySelector('.tc-shares').textContent, /加仓指数 · 左轴/);
  assert.match(root.querySelector('.tc-benchmark').textContent, /沪深300 · 右轴/);
}
assertDual('近1年', 242);
const buttons = root.all('button');
buttons[3].onclick();
assert.equal(plot(0).all('rect').length, 242);
assert.equal(plot(0).all('text').some(t => axisClass(t) === 'tc-axis-right'), false);
assertDual('近3月', 60);
buttons[4].onclick();
assertDual('近6月', 120);
buttons[5].onclick();
assertDual('近1年', 242);
delete hs300[dates[0]];
render({shares_history:history, sessions:dates});
assert.equal(plot(1).all('text').some(t => axisClass(t) === 'tc-axis-right'), false);
assert.ok(plot(1).all('text').some(t => t.textContent === '指数'));
""")

    def test_chart_info_buttons(self):
        self.run_js(r"""
const nodes = {};
document.getElementById = id => nodes[id] ??= new Element('div');
const dialog = document.getElementById('tk-info-dialog');
dialog.showModal = () => { dialog.open = true; };
dialog.close = () => { dialog.open = false; };
const label = new Element('span');
label.dataset = {tkInfo: 'flow'};
document.querySelectorAll = () => [label];
new Function('window','document',fs.readFileSync(process.argv[2], 'utf8'))(window, document);
render({shares_history:{20261211:row(90),20261214:row(95)}});
const titles = [label, ...root.all('h3')];
assert.equal(titles.length, 3);
for (const [i, heading] of titles.entries()) {
  const icon = heading.querySelector('button');
  assert.equal(icon.attrs['aria-haspopup'],'dialog');
  assert.match(icon.attrs['aria-label'],/指标解释/);
  icon.onclick();
  assert.equal(dialog.open,true);
  assert.match(nodes['tk-info-calc'].textContent,[/单位净值/,/总份额/,/沪深300/][i]);
  assert.ok(nodes['tk-info-read'].textContent.length);
  nodes['tk-info-close'].onclick();
  assert.equal(dialog.open,false);
}
""")
