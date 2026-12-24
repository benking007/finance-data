"""Exercise the independent headlines request lifecycle without contacting external sites."""

from pathlib import Path
import shutil
import subprocess
import unittest


@unittest.skipUnless(shutil.which("node"), "node not installed")
class NewsPageTest(unittest.TestCase):
    def test_global_news_replaces_only_matching_titles_and_respects_cross_tab_denial(self):
        directory = Path(__file__).resolve().parents[1] / "financedb/dashboard_static"
        js = r"""
const assert = require('node:assert/strict'), fs = require('node:fs');
const nodes = {}, events = {}, calls = [];
const node = () => ({dataset:{}, children:[], append(...els){this.children.push(...els);},
  replaceChildren(...els){this.children=els;}});
const el = key => nodes[key] ??= node();
const tabs = [{dataset:{view:'market'},hash:'#market',classList:{toggle(){}},
  setAttribute(k,v){this[k]=v;}}];
const document = {createElement:node, getElementById:el, querySelector:el, querySelectorAll:s=>s==='.tab'?tabs:[],
  addEventListener:(name, cb)=>events[name]=cb, hidden:false};
const window = {location:{hash:''},addEventListener:(name,cb)=>events[name]=cb,scrollTo(){}};
const quotes = {createFeed:()=>({start(){},stop(){}})};
const fetch = (url, opts) => new Promise((resolve,reject)=>{
  if (url==='/api/assets') return;
  calls.push({url, resolve, reject, signal:opts.signal});
  opts.signal.addEventListener('abort',()=>reject(Error('abort')));
});
const read = file => fs.readFileSync(process.argv[1]+'/'+file,'utf8');
const flush = () => new Promise(r=>setImmediate(r));
const daily = {assets:[{id:'gold',news:{items:[{title:'离线'}]}},{id:'oil'}]};
new Function('document','window','fetch',read('metals-news.js'))(document,window,fetch);
const code = read('dashboard.js').replace('let DATA = null','let DATA = daily');
new Function('document','window','marketQuotes','fetch','setInterval','daily',code)
  (document,window,quotes,fetch,()=>{},daily);
(async()=>{
  assert.equal(calls.length,1);
  const first=calls.shift();
  assert.equal(first.url,'/api/assets/news');
  first.resolve({ok:true,json:async()=>({status:'ok',sourceLatest:'2026-12-16 12:02:13',
    checkedAt:'2026-12-16T04:03:00Z',assets:{gold:{items:[
      {title:'黄金 <b>快讯</b>',time:'12-16 11:58',url:'https://sina.cn.invalid/a'}
    ]},oil:{items:[]}}})});
  await flush();
  const list=el('news-gold'), meta=el('news-meta-gold');
  assert.match(list.innerHTML,/黄金 &lt;b&gt;/);
  assert.doesNotMatch(list.innerHTML,/href|离线/);
  assert.equal(el('news-oil').hidden,true);
  assert.match(meta.textContent,/本栏最新 12-16 11:58/);
  assert.match(meta.textContent,/最新焦点 12-16 12:02:13/);
  assert.match(meta.textContent,/上次成功检查 12-16 12:03:00/);
  document.hidden=true; events.visibilitychange(); assert.equal(calls.length,0);
  document.hidden=false; events.visibilitychange();
  const pending = calls.shift();
  document.hidden=true; events.visibilitychange(); await flush();
  assert.ok(pending.signal.aborted);
  window.metalsNews.active(true);
  calls.shift().resolve({ok:false,status:403});
  await flush();
  assert.equal(list.hidden,true); assert.equal(list.innerHTML,''); assert.match(meta.textContent,/无权/);
  window.metalsNews.active(false);
  console.log('ok');
})().catch(error=>{console.error(error); process.exit(1);});
"""
        result = subprocess.run(["node", "--unhandled-rejections=strict", "-e", js, str(directory)],
                                capture_output=True, text=True, timeout=10)
        self.assertEqual((result.returncode, result.stdout.strip()), (0, "ok"), result.stderr)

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
  assert.equal(nodes['pm-news-matched'].textContent,'本栏最新 12-16 11:02');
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
