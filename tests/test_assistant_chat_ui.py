"""Run the dashboard chat with simulated screen readings and a chunked event stream."""
from pathlib import Path
import shutil
import subprocess
import unittest


ASSETS = Path(__file__).resolve().parents[1] / "financedb/dashboard_static"


@unittest.skipUnless(shutil.which("node"), "node not installed")
class AssistantChatTest(unittest.TestCase):
    def test_screen_quote_stream_sources_copy_navigation_and_stop(self):
        script = r"""
const assert = require('node:assert/strict'), fs = require('node:fs');
const read = name => fs.readFileSync(process.argv[1] + '/' + name, 'utf8');
const source = read('assistant.js'), html = read('index.html');
assert.match(html, /id="assistant" hidden/);
assert.match(html, /src="\/assets\/assistant.js/);
assert.match(html, /href="\/assets\/assistant.css/);
assert.doesNotMatch(source, /innerHTML|localStorage/);
const turn = () => new Promise(resolve => setImmediate(resolve));
const node = (tag='div') => ({
  tagName:tag.toUpperCase(), children:[], dataset:{}, attrs:{}, style:{}, value:'', textContent:'',
  focus(){}, setAttribute(k,v){this.attrs[k]=v;}, getAttribute(k){return this.attrs[k];},
  append(...args){for (const a of args) typeof a === 'string' ? this.textContent+=a : this.children.push(a);},
  prepend(...args){this.children.unshift(...args);},replaceChildren(...args){this.children=args;},
  closest(){return null;}, querySelector(){return null;}, querySelectorAll(){return [];},
  contains(){return true;}, getClientRects(){return [1];},remove(){this.removed=true;}
});
const nodes = new Map([...html.matchAll(/id="([^"]+)"/g)].map(m=>[m[1],node()]));
const $ = name => nodes.get('assistant-'+name);
const root=nodes.get('assistant'), log=$('log'), input=$('message'), launch=$('launch');
const view=nodes.get('view-industry'), other=nodes.get('view-tracker'), sub=nodes.get('overview-industry');
const quoteText=node(), trash=node(), header=node(), main=node();
root.hidden=true; $('panel').hidden=true;
$('quote').querySelector = s=>s==='span'?quoteText:trash;
const tab=Object.assign(node(),{dataset:{view:'industry'},hash:'#industry',innerText:'行业数据读数'});
const btn=Object.assign(node('button'),{innerText:'近 5 年'});
const date=Object.assign(node(),{innerText:'估值日 2026-12-23'});
const links=[...html.matchAll(/href="(#[a-z/]+)"/g)].map(m=>m[1]);
for (const link of new Set(links)) assert(source.includes("'"+link+"'"),link);
view.querySelector=()=>({getAttribute:()=>'overview-industry',hash:'#industry',innerText:'申万行业估值'});
sub.querySelectorAll=()=>[btn];
sub.innerText='电子 PE 15.1 倍 ' + '""'.repeat(5000);
other.innerText='盘中报价';
const hooks={}, docEvents={};
const document={
  getElementById:id=>nodes.get(id),createElement:node,createDocumentFragment:()=>node('fragment'),
  addEventListener:(name,fn)=>docEvents[name]=fn,
  querySelector:s=>({'.tab.active':tab,'.top':header,main})[s],
  querySelectorAll:()=>[date],elementFromPoint:()=>null
};
const selection={rangeCount:1,isCollapsed:false,toString:()=>'电子\n15.1 倍',
  getRangeAt:()=>({startContainer:node(),commonAncestorContainer:sub,getBoundingClientRect:()=>({left:100,top:190})}),
  removeAllRanges(){this.isCollapsed=true;}};
const size={matches:false,addEventListener(){}};
const copied=[];
const navigator={clipboard:{writeText:async text=>{copied.push(text);}}};
let resetCopy;
const schedule=(fn,delay)=>{
  if (delay===1800) resetCopy=fn;
  return setTimeout(fn,delay).unref();
};
const window={addEventListener:(name,fn)=>hooks[name]=fn, matchMedia:()=>size, getSelection:()=>selection,
  innerWidth:1024, innerHeight:768, navigator, setTimeout:schedule, clearTimeout};
const shared = process.argv[1] + '/../static/';
window.marked = require(shared + 'marked-18.4.4.umd.js');
const renderer = fs.readFileSync(shared + 'agent-markdown.js', 'utf8');
assert.doesNotMatch(renderer, /innerHTML|insertAdjacentHTML/);
new Function('window','document',renderer)(window,document);
const tree = n => [n,...n.children.flatMap(tree)];
const actions = () => log.children.filter(n=>n.className==='assistant-actions');
const copyButton = row => row.children.find(n=>n.className==='assistant-copy');
const firstAnswer = ['### 电子\n\n- 估值 **15.',
  '1 倍**\n- <img> 见 [来源](javascript:alert)\n\n',
  '1. 日期\n2. 样本\n\n|读数|放量|\n|---|---:|\n|ETF|0.88×|'];
const secondAnswer = '目前 **0.88×**，\n\n未见放量。';
let enabled=false;
const calls=[];
const fetch = async (url,options)=>{
  if (url==='/api/agent/status') return {ok:true,json:()=>({enabled,name:'研究助手',avatar:'jade'})};
  calls.push({url,body:JSON.parse(options.body),signal:options.signal});
  if (url.endsWith('/clear')) return {ok:true};
  if (calls.length===4) return new Promise((_,reject)=>options.signal.addEventListener('abort',()=>reject(Error())));
  const events=[{type:'session',session_id:'s1'}, {type:'status',text:'正在核对…'}];
  if (calls.length===1) {
    events.push(...firstAnswer.map(text=>({type:'delta',text})),
      {type:'done',sources:[{href:'#market',title:'市场',detail:'数据日期'},
                            {href:'javascript:alert(1)',title:'<img>'}]});
  } else if (calls.length===2) {
    events.push({type:'delta',text:secondAnswer},{type:'done',sources:[]});
  } else {
    events.push({type:'delta',text:'未完成的回答'},{type:'error',text:'查询超时'});
  }
  const raw=Buffer.from(':keepalive\n\n'+events.map(e=>'data: '+JSON.stringify(e)+'\r\n\r\n').join(''));
  const chunks=Array.from(raw,byte=>new Uint8Array([byte]));
  return {ok:true,body:{getReader:()=>({read:async()=>({done:!chunks.length,value:chunks.shift()}),releaseLock(){}})}};
};
const init = new Function('window','document','fetch','CSS','navigator','setTimeout',source);
const mount = () => init(window,document,fetch,{supports:()=>true},navigator,schedule);
async function test() {
  mount();
  await turn();
  assert(root.hidden);assert.equal(launch.onclick,undefined);
  enabled=true;
  mount();
  await turn();
  assert(!root.hidden);assert.equal(root.dataset.avatar,'jade');
  launch.onclick();assert(!$('panel').hidden);
  assert.equal($('questions').children.length,2);
  $('questions').children[0].onclick();
  const draft=input.value;
  $('close').onclick();assert($('panel').hidden);
  docEvents.selectionchange();$('ask').onclick();
  assert.equal(input.value,draft);assert.equal(quoteText.textContent,'电子\n15.1 倍');
  assert.equal(calls.length,0);
  input.onkeydown({key:'Enter',isComposing:true});assert.equal(calls.length,0);
  $('compose').onsubmit({preventDefault(){}});
  tab.hash='#tracker';tab.dataset.view='tracker';tab.innerText='汪汪队跟踪器';hooks.hashchange();
  await turn();
  const {body}=calls[0];
  assert.equal(body.session_id,'');assert.equal(body.context.page,'#industry');
  assert.equal(body.selection,'电子\n15.1 倍');assert.equal(body.context.filters,'近 5 年');
  assert.equal(body.context.as_of,'估值日 2026-12-23');assert(JSON.stringify(body.context).length<=6000);
  const rendered=tree(log.children[1]);
  const tags=name=>rendered.filter(n=>n.tagName===name);
  assert.equal(tags('H4')[0].textContent,'电子');
  assert.equal(tags('STRONG')[0].textContent,'15.1 倍');
  assert.equal(tags('UL').length,1);
  assert.equal(tags('OL').length,1);
  assert.equal(tags('LI')[1].textContent,'<img> 见 来源');
  assert.equal(tags('IMG').length+tags('A').length,0);
  assert.equal(tags('TD')[1].textContent,'0.88×');
  assert.equal(tags('TD')[1].className,'align-right');
  assert.match($('page').textContent,/汪汪队/);
  assert.equal(actions().length,1);
  const first=actions()[0], copy=copyButton(first);
  assert.equal(first.tagName,'DIV');
  assert.equal(copy.tagName,'BUTTON');
  assert.equal(copy.title,'复制问答为 Markdown');
  assert.equal(copy.getAttribute('aria-label'),copy.title);
  const rows=first.children.find(n=>n.className==='assistant-sources').children;
  assert.equal(rows[1].children[0].href,'#market');
  assert.equal(rows[2].children[0].href,undefined);
  input.value='现在呢？';input.onkeydown({key:'Enter',preventDefault(){}});
  await turn();
  assert.equal(calls[1].body.session_id,'s1');assert.equal(calls[1].body.context.page,'#tracker');
  assert.equal(calls[1].body.selection,'');
  assert.equal(actions().length,2);
  const second=actions()[1];
  assert(!second.children.some(n=>n.className==='assistant-sources'));
  assert.deepEqual(copied,[]);
  const status=second.children.find(n=>n.className==='assistant-copy-status');
  const write=navigator.clipboard.writeText;
  navigator.clipboard.writeText=async()=>{throw Error('clipboard denied');};
  await copyButton(second).onclick();
  assert.equal(status.textContent,'复制失败，请重试');
  assert.equal(copyButton(second).dataset.state,'error');
  navigator.clipboard.writeText=write;
  await copyButton(second).onclick();
  assert.equal(status.textContent,'');
  assert.equal(copyButton(second).dataset.state,'copied');
  assert.equal(copyButton(second).getAttribute('aria-label'),'复制成功');
  assert.equal(copy.dataset.state,'idle');
  resetCopy();
  assert.equal(copyButton(second).dataset.state,'idle');
  assert.equal(copyButton(second).getAttribute('aria-label'),copy.title);
  await copy.onclick();
  assert.deepEqual(copied,[
    '## 提问\n\n现在呢？\n\n## 回答\n\n'+secondAnswer,
    '## 提问\n\n> 电子\n> 15.1 倍\n\n'+draft+'\n\n## 回答\n\n'+firstAnswer.join('')
  ]);
  input.value='失败的提问';$('compose').onsubmit({preventDefault(){}});await turn();
  assert.equal(log.children.at(-1).textContent,'查询超时');
  assert.equal(actions().length,2);
  input.value='取消的提问';$('compose').onsubmit({preventDefault(){}});await turn();
  assert.equal(actions().length,2);
  $('stop').onclick();await turn();
  assert(calls[3].signal.aborted);assert($('stop').hidden);
  assert.equal(actions().length,2);
  $('new').onclick();
  assert.equal(calls[4].url,'/api/agent/clear');assert.equal(calls[4].body.session_id,'s1');
  assert.deepEqual(log.children,[$('starters')]);
  size.matches=true;launch.onclick();launch.onclick();assert(main.inert && header.inert);
  docEvents.keydown({key:'Escape'});assert(!main.inert && !header.inert && $('panel').hidden);
}
test().catch(e=>{console.error(e);process.exitCode=1;});
"""
        result = subprocess.run(["node", "-e", script, str(ASSETS)], capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)
