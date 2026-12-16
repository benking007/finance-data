"""Exercise the independent headlines request lifecycle without contacting external sites."""

from pathlib import Path
import shutil
import subprocess
import unittest


@unittest.skipUnless(shutil.which("node"), "node not installed")
class NewsPageTest(unittest.TestCase):
    def test_visible_only_cancellation_and_archive_race(self):
        script = Path(__file__).resolve().parents[1] / "financedb/dashboard_static/metals-news.js"
        js = r"""
const assert = require('node:assert/strict'), fs = require('node:fs');
const node = () => ({children:[], append(...els){this.children.push(...els);},
  replaceChildren(...els){this.children=els;}});
const nodes = {}, window = {}, document = {createElement:node,
  getElementById:id=>nodes[id] ??= node()};
let queue = [], timers = new Map(), serial=0;
function timeout(fn,ms){timers.set(++serial,{fn,ms});return serial;}
function clear(id){timers.delete(id);}
function tick(ms){
  const tasks = [...timers.entries()].filter(([,t])=>t.ms===ms);
  assert.equal(tasks.length,1);
  clear(tasks[0][0]);tasks[0][1].fn();
}
function fetch(url,opts) {
  assert.equal(url,'/api/metals/news');
  assert.equal(opts.cache,'no-store');
  return new Promise((resolve,reject)=>{
    queue.push({resolve,reject,signal:opts.signal});
    opts.signal.addEventListener('abort',()=>reject(Error('cancelled')));
  });
}
new Function('document','window','fetch','setTimeout','clearTimeout',fs.readFileSync(process.argv[1],'utf8'))
  (document,window,fetch,timeout,clear);
const {active,archive} = window.metalsNews;
const list=nodes['pm-news-list'], message=nodes['pm-news-message'], checked=nodes['pm-news-checked'];
const refresh=nodes['pm-news-refresh'], flush=()=>new Promise(r=>setImmediate(r));
const response=title=>({ok:true,json:async()=>({status:'ok',checkedAt:'2026-12-16T04:03:00Z',
  sourceLatest:'2026-12-16 12:02:13',news:[{title,topic:'金银',time:'2026-12-16 11:02',url:'https://sina.cn.invalid/a'}]})});
const title=()=>list.children[0].children[2].textContent;
(async()=>{
  active(false);assert.equal(queue.length,0);
  active(true);active(true);refresh.onclick();assert.equal(queue.length,1);
  assert.equal(refresh.disabled,true);
  archive({news:[{title:'离线'}]});assert.equal(title(),'离线');
  queue.shift().resolve(response('<b>最新</b>')); await flush();
  assert.equal(checked.textContent,'上次成功检查 12-16 12:03:00');
  assert.equal(nodes['pm-news-latest'].textContent,'最新焦点 12-16 12:02:13');
  assert.equal(list.children[0].children[2].children.length,0);
  archive({news:[{title:'晚到的日线'}]});assert.equal(title(),'<b>最新</b>');
  tick(30000);tick(9000);await flush();
  assert.equal(queue.shift().signal.aborted,true);
  assert.match(message.textContent,/连接中断/);assert.equal(title(),'<b>最新</b>');
  tick(30000);queue.shift().resolve(response('恢复'));await flush();
  assert.equal(title(),'恢复');assert.equal(message.hidden,true);
  tick(30000);const old=queue.shift();
  active(false);active(true);await flush();assert.equal(old.signal.aborted,true);
  assert.equal(queue.length,1);assert.equal(refresh.disabled,true);
  queue.shift().resolve({ok:false,status:403});await flush();
  archive({news:[{title:'已撤权'}]});assert.equal(list.hidden,true);
  assert.equal(checked.textContent,'');assert.match(message.textContent,/无权/);
  active(false);assert.equal(timers.size,0);
  console.log('ok');
})();
"""
        result = subprocess.run(["node", "--unhandled-rejections=strict", "-e", js, str(script)],
                                capture_output=True, text=True, timeout=10)
        self.assertEqual((result.returncode, result.stdout.strip()), (0, "ok"), result.stderr)
