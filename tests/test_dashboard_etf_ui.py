"""Exercise the ETF controls with local data and a minimal browser DOM."""
from pathlib import Path
import shutil
import subprocess
import unittest


@unittest.skipUnless(shutil.which("node"), "node not installed")
class ETFPageTest(unittest.TestCase):
    def test_sort_filter_paging_refresh_and_missing_permissions(self):
        script = Path(__file__).resolve().parents[1] / "financedb/dashboard_static/flow-etf.js"
        js = r"""
const assert = require('node:assert/strict'), fs = require('node:fs');
const nodes = {}, buttons = [{}, {}], stats = [{}, {}, {}, {}];
const element = () => ({
  children: [], append(child){ this.children.push(child); }, replaceChildren(...children){ this.children=children; },
  style: {setProperty(){}}, querySelectorAll(selector){ return selector === 'button' ? buttons : stats; }
});
const root = {
  querySelector(selector){return nodes[selector] || null;},
  set innerHTML(template){
    for(const selector of ['.ef-panel','input','select','.ef-notice','.ef-content','.ef-date','.ef-coverage',
                            'tbody','.ef-pages span']) nodes[selector] = element();
    nodes.select.value = 'amount:desc';
    nodes.input.value = '';
  }
};
const window = {};
new Function('document','window',fs.readFileSync(process.argv[1],'utf8'))({createElement:element},window);
const render = data => window.renderFlowETF(root, data);
const data = {
  asOf:'2026-12-14', previous:'2026-12-11', latest:'2026-12-15', checked:0, valued:9, matched:10,
  totals:{in:12000,out:-500,net:11500}, minimumPct:90, unmatched:1,
  items:Array.from({length:10},(_,i)=>({code:510000+i+'.SH',name:'ETF'+i,shares:1000,nav:2,
    change:4-i,amount:i===9?null:2*(4-i),issue:i===9?'factor':null}))
};
data.items[0].name = '<img onerror=alert(1)>';
render(data);
const first = () => nodes.tbody.children[0].children[0].textContent;
assert.equal(first(),data.items[0].name);
assert.equal(stats[0].textContent, '+1.15 亿元');
assert.match(nodes['.ef-notice'].textContent,/1 只未计入金额（复权因子变动 1 只）/);
assert.match(nodes['.ef-notice'].textContent,/10 只缺少复权因子.*不重复扣减/);
assert.match(nodes['.ef-notice'].textContent,/2026-12-15/);
assert.equal(nodes.tbody.children.length,8);
buttons[1].onclick();
assert.equal(nodes.tbody.children.length,2);
assert.equal(nodes.tbody.children[1].children[4].textContent,'—');
nodes.select.value='amount:asc'; nodes.select.onchange();
assert.equal(first(),'ETF8');
nodes.input.value='510003.sh'; nodes.input.oninput();
render({...data, totals:null});
assert.equal(first(),'ETF3');
assert.equal(stats[0].textContent, '—');
nodes.input.value='no match'; nodes.input.oninput();
assert.equal(nodes.tbody.children.length,0);
assert.ok(buttons.every(button=>button.disabled));
render({reason:'未授权'});
assert.equal(nodes['.ef-content'].hidden,true);
assert.equal(nodes['.ef-notice'].textContent,'未授权');
assert.equal(stats[0].textContent,'');
"""
        result = subprocess.run(["node", "-e", js, str(script)], capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)
