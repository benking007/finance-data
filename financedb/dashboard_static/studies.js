'use strict';

// Each study has a small self-hosted renderer and a dated reference file.
// Never load the downloaded HTML or execute scripts embedded in it.
(() => {
  const topics = {
    fedscope: {render:'renderFedScope', label:(r,c)=>{
      const latest=Object.values(c?.synced||{}).filter(Boolean).sort().at(-1);
      return latest?'看板同步 '+latest:'快照 '+r.asOf;
    }},
    reserves: {render:'renderReserves', label:(r,c)=>c?.global?.latest_month?c.global.latest_month+' 净变动':'全球快照 '+r.latest_month},
    dividend: {render:'renderDividend', label:r=>'股息率 '+r.yieldDate, archiveOnly:true},
    crowding: {render:'renderCrowding'},
  };
  const badge = document.getElementById('study-date');
  let active='', timer=null, pending=null;

  function asset(url, tag) {
    return new Promise((resolve,reject) => {
      const node=document.createElement(tag);
      if (tag==='link') {
        node.rel='stylesheet';
        node.href=url;
      } else node.src=url;
      node.onload=resolve;
      node.onerror=()=>{node.remove(); reject(new Error('asset unavailable'));};
      document.head.append(node);
    });
  }

  function loadModule(state, name) {
    const path='/assets/'+name;
    state.script ??= asset(path+'.js?v=2','script').catch(e=>{state.script=null; throw e;});
    state.style ??= asset(path+'.css?v=2','link').catch(e=>{state.style=null; throw e;});
    return Promise.all([state.script,state.style]);
  }

  async function read(path, signal) {
    const r=await fetch('/api/studies/'+path, {signal, cache:'no-store', credentials:'same-origin'});
    if (!r.ok) throw new Error('study unavailable');
    return r.json();
  }

  function surface(state,name) {
    if (state.body) return;
    const root=document.getElementById(name==='crowding'?'fund-crowding':'study-'+name);
    state.note=document.createElement('div');
    state.note.setAttribute('role','status');
    state.note.className='reading-warning';
    state.note.hidden=true;
    state.body=document.createElement('div');
    root.replaceChildren(state.note,state.body);
  }

  function notify(state,warning) {
    state.note.hidden=!warning;
    state.note.textContent=warning;
    if (warning) {
      const retry=document.createElement('button');
      retry.className='refresh-btn';
      retry.type='button';
      retry.textContent='重新加载';
      retry.onclick=refresh;
      state.note.append(' ',retry);
    }
  }

  async function refresh() {
    const name=active, state=topics[name];
    if (!state || document.hidden || pending) return;
    surface(state,name);
    const title=name==='crowding'?document.getElementById('flow-date'):badge;
    if (!state.ready) {
      state.body.className='placeholder';
      state.body.textContent='正在加载…';
      title.textContent='数据加载中…';
    } else if (state.label) title.textContent=state.label(state.ref,state.current);

    const request=new AbortController();
    pending=request;
    const timer=setTimeout(()=>request.abort(),12000);
    try {
      const archive=state.ref || read(name+'/reference',request.signal);
      const [ref, current]=await Promise.all([archive,
        state.archiveOnly?{}:read(name,request.signal).catch(()=>null),
        loadModule(state,name)]);
      if (pending!==request) return;
      state.ref=ref;
      notify(state, current===null?'本次未能读取库中数据，仅显示参考快照。':'');
      state.current=current;
      if (state.label) title.textContent=state.label(ref,current);
      state.body.className='';
      if (!state.ready) state.body.replaceChildren();
      window[state.render](state.body,ref,current||{},title);
      state.ready=true;
    } catch {
      if (pending!==request) return;
      notify(state,'专题暂时无法加载。');
      if (!state.ready) {
        title.textContent='专题待加载';
        state.body.replaceChildren();
        state.body.className='';
      }
    } finally {
      clearTimeout(timer);
      if (pending===request) pending=null;
    }
  }

  function setTopic(next) {
    const name=Object.hasOwn(topics,next)?next:'';
    if (active===name) return;
    clearInterval(timer);
    pending?.abort();
    pending=null;
    active=name;
    badge.hidden=!active || name==='crowding';
    if (!active) return;
    refresh();
    if (!topics[name].archiveOnly) timer=setInterval(refresh,600000);
  }
  window.studyPages={active:setTopic, refresh, leaveCrowding:()=>{if (active==='crowding') setTopic('');}};
})();
