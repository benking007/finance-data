"""Reference holdings, independent China feed, calendar gaps and navigation."""
import json
from pathlib import Path
import shutil
import subprocess
import unittest


STATIC = Path(__file__).resolve().parents[1] / "financedb" / "dashboard_static"
DOM = r"""
const assert = require('node:assert/strict'), fs = require('node:fs');
const data = JSON.parse(fs.readFileSync(process.argv[1]+'/reserves.json','utf8'));
class Node {
  constructor(tag) { Object.assign(this,{tag,attrs:{},style:{},children:[]}); }
  append(...nodes) { for (const n of nodes) { n.parentNode=this; this.children.push(n); } }
  replaceChildren(...nodes) { this.children=[]; this.append(...nodes); }
  setAttribute(k,v) { this.attrs[k]=String(v); }
  getBoundingClientRect() { return {top:155,left:50,width:300}; }
  setPointerCapture() {}
  set innerHTML(s) { throw Error('Do not interpolate HTML'); }
  matches(key) { return this.tag===key || (this.className||'').split(' ').includes(key); }
  find(key) { return [...(this.matches(key)?[this]:[]),...this.children.flatMap(n=>n.find(key))]; }
  text() { return [this.textContent,...this.children.map(n=>n.text())].join(' '); }
}
global.innerHeight=750;
global.document={createElement:t=>new Node(t), createElementNS:(_,t)=>new Node(t)};
global.window={};
const root=new Node('section'), pick=key=>root.find(key)[0];
const inject=points=>window.renderReserves(root,data,{drivers:[{id:'reserves',points}]});
require(process.argv[1]+'/reserves.js');
"""


class ReserveDataTest(unittest.TestCase):
    def test_reference_scope_and_units(self):
        data = json.loads((STATIC / "reserves.json").read_text(encoding="utf8"))
        rows, history = data["bars"], data["hist"]
        self.assertEqual(len(rows), 15)
        self.assertEqual({r["code"] for r in rows}, set(history))
        self.assertEqual(rows, sorted(rows, key=lambda r: -r["tonnes"]))
        self.assertEqual(data["latest_month"], "2026-10")
        self.assertEqual(data["reported_net"], 85.7)
        self.assertEqual({r["month"] for r in rows}, {"2026-07", "2026-09", "2026-10", "2026-11"})
        self.assertEqual({code for code, series in history.items() if not series}, {"TWN", "UZB"})
        self.assertAlmostEqual(history["CHN"][-1][1] - history["CHN"][0][1], 777)
        for row in rows:
            series = history[row["code"]]
            if not series:
                continue
            self.assertEqual(series[-1][0], row["month"])
            self.assertAlmostEqual(series[-1][1], row["tonnes"], delta=.051)
            self.assertTrue(all(v>0 for _,v in series))
            self.assertEqual([m for m,_ in series],sorted({m for m,_ in series}))


@unittest.skipUnless(shutil.which("node"), "Node.js required for reserve charts")
class ReserveChartsTest(unittest.TestCase):
    def check(self, js):
        result = subprocess.run(["node", "-e", DOM + js, str(STATIC)], text=True, capture_output=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_domestic_updates_cannot_change_reference_or_bridge_gaps(self):
        self.check(r"""
inject([['2026-10-01',7000],['2026-11-01',7010]]);
assert.match(pick('rv-local').text(),/2026-11.*2,180.35.*\+3.11 吨/);
assert.match(pick('rv-metrics').text(),/\+85.7.*2,435.4.*24 个月.*\+777.0/);
assert.equal(root.find('rv-bar').length,15);
assert.equal(root.find('rv-link').length,15);
assert.match(pick('rv-readout').text(),/2026-10.*2,435.4.*\+25.8/);
const board=pick('rv-board');
inject([['2026-10-01',7000],['2026-12-01',7010]]);
assert.match(pick('rv-local').text(),/缺少可比/);
assert.equal(pick('rv-board'),board);
assert.equal(root.find('rv-link')[4].attrs['aria-pressed'],'true');
inject([]);
assert.match(pick('rv-local').text(),/暂无中国月度/);
assert.equal(pick('rv-board'),board);
window.renderReserves(root, null, {drivers:[{id:'reserves',points:[['2026-10-01',7000]]}]});
assert.match(pick('rv-local').text(),/2,177.24/);
""")

    def test_switch_issuers_without_inventing_zero_histories(self):
        self.check(r"""
inject([]);
root.find('rv-link')[0].onclick();
assert.match(pick('rv-readout').text(),/2026-07.*8,133.5/);
root.find('rv-bar')[13].onclick();
assert.match(pick('rv-empty').text(),/乌兹别克斯坦.*430.78/);
assert.equal(pick('rv-panel').hidden,true);
assert.equal(root.find('path').length,0);
root.find('rv-bar')[10].onclick();
pick('rv-periods').children.at(-1).onclick();
assert.ok(root.find('path').filter(x=>x.attrs.stroke).length>1);
window.renderReserves(root,JSON.parse(JSON.stringify(data)));
assert.equal(root.find('rv-bar')[10].attrs['aria-pressed'],'true');
assert.equal(pick('rv-periods').children.at(-1).attrs['aria-pressed'],'true');
""")

    def test_chart_touch_wheel_keyboard_and_slider(self):
        self.check(r"""
inject([]);
const box=pick('rv-plot'), value=()=>box.attrs['aria-valuetext'];
const key=key=>box.onkeydown({key,preventDefault(){}});
key('ArrowLeft');
assert.match(value(),/2026-09/);
box.onpointerdown({pointerId:1,button:0,clientX:350});
assert.match(value(),/2026-10/);
box.onpointermove({clientX:50});
box.onpointerup();
assert.match(value(),/2023-11/);
box.onwheel({deltaY:-1,clientX:350,preventDefault(){}});
assert.ok(+box.attrs['aria-valuemax']-box.attrs['aria-valuemin']<35);
const slider=pick('rv-slide');
slider.value=0; slider.oninput();
key('Home');
assert.match(value(),/2015-06.*环比 —/);
key('ArrowRight');
assert.match(value(),/2015-07/);
""")
