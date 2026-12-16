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
    const match = tag.startsWith('.') ? this.className === tag.slice(1) : this.tag === tag;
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
            ["node", "-e", DOM + checks, str(SCRIPT)], capture_output=True, text=True, timeout=10,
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
