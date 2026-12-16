'use strict';

// The dated FedScope archive is read-only. The separately dated market observations
// are replaced on each refresh, never used to rewrite an archived forecast or vote.
(() => {
  const views = new WeakMap();
  const tabs = {
    overview:'总览', calendar:'经济日历', policy:'利率与政策', inflation:'通胀', jobs:'就业',
    speakers:'官员发言', committee:'票委图谱', impacts:'市场影响', sources:'数据源',
  };
  const stances = {hawk:'鹰派', dove:'鸽派', neutral:'中性'};
  const outcomes = {beat:'超预期', miss:'不及预期', inline:'符合预期', wait:'待公布'};
  const hosts = new Set(['www.federalreserve.gov','www.bls.gov','www.bea.gov','www.cmegroup.com']);
  const esc = x => String(x ?? '').replace(/[&<>"']/g, c =>
    ({'&':'&amp;', '<':'&lt;', '>':'&gt;', '"':'&quot;', "'":'&#39;'}[c]));
  const fmt = (x, unit='%', sign=false) => Number.isFinite(x)
    ? (sign && x>0?'+':'')+x.toFixed(1)+unit : '—';
  const date = day => day.slice(5).replace('-','/');
  const button = (key, value, label, active) =>
    `<button type="button" data-fs-${key}="${esc(value)}" aria-pressed="${active}">${esc(label)}</button>`;
  const card = (title,body,sub='') => `<section class="fs-card"><h4>${esc(title)}</h4>${sub?`<p class="fs-sub">${esc(sub)}</p>`:''}${body}</section>`;
  const row = (name,value) => `<div class="fs-row"><span>${esc(name)}</span><b>${esc(value)}</b></div>`;
  const note = body => `<p class="fs-note">${esc(body)}</p>`;
  function tiles(items) {
    return `<div class="fs-tiles">${items.map(([label,v,sub]) =>
      `<div class="fs-card"><span>${esc(label)}</span><strong>${esc(v)}</strong><small>${esc(sub)}</small></div>`).join('')}</div>`;
  }
  function reads(items) {
    return items.map(x => `<details class="fs-read"><summary>${esc(x.t)}</summary><p>${esc(x.b)}</p></details>`).join('');
  }
  // No browser locale conversions. The source gives each timed event's NY wall
  // clock and its Beijing offset. Date-only releases retain their original date.
  function eventStamp(e, zone) {
    if (!e.t) return [e.d,'未注明时间'];
    if (zone==='ny') return [e.d,e.t];
    const instant=Date.parse(e.d+'T'+e.t+':00Z') + e.off*3600000;
    const wall=new Date(instant).toISOString();
    return [wall.slice(0,10),wall.slice(11,16)];
  }
  function timeline(d, zone) {
    const anchor=Date.parse(d.updatedAt.replace(' ','T')+':00+08:00');
    return d.calendar.map((e,i)=>{
      const [day,time]=eventStamp(e,zone);
      const [bj,bt]=eventStamp(e,'bj');
      const ts=e.t ? Date.parse(bj+'T'+bt+':00+08:00') : null;
      const past=ts===null ? e.d<d.asOf || (e.d===d.asOf && e.act!=null) : ts<anchor;
      const week=!past && (ts===null ? Date.parse(e.d)-Date.parse(d.asOf) : ts-anchor)<7*86400000;
      return {...e,i,day,time,past,week};
    }).sort((a,b)=>(a.day+a.time).localeCompare(b.day+b.time));
  }
  function calendar(d,s) {
    const all=timeline(d,s.zone);
    const visible=all.filter(e=>(!s.category||e.cat===s.category) && (!s.stars||e.imp===3) &&
      (!s.range || (s.range==='week'?e.week:e.day.startsWith(s.range))));
    const months=[...new Set(all.map(e=>e.day.slice(0,7)))];
    const categories=['','美联储','通胀','就业','增长','休市'].map(k=>button('cat',k,k||'全部',s.category===k)).join('');
    const periods=['','week',...months].map(k=>button('range',k,k==='week'?'快照后 7 天':k||'全部日期',s.range===k)).join('');
    const future=visible.filter(e=>!e.past), past=visible.filter(e=>e.past).reverse();
    function items(list) {
      return list.map(e=>{
        const result=e.act??(e.past?'快照未收录':'待公布');
        const outcome=!e.past && e.cat==='休市'?'日程':e.fc && e.fc!=='—' && e.act ? outcomes[e.beat]:'';
        const detail=`<div class="fs-pairs">${row('前值',e.prev||'—')}${row('预期',e.fc||'—')}${row('快照记录',result)}</div>`;
        return `<details class="fs-event" data-event="${e.i}" ${s.open.has(e.i)?'open':''}>
          <summary><time>${esc(e.day)} <b>${esc(e.time)}</b></time>
            <span class="fs-event-name"><b>${esc(e.ev)}</b> <small>${esc(e.cat)} <span class="fs-stars">${'★'.repeat(e.imp)}</span></small></span>
            <span class="fs-outcome">${esc(result)} ${outcome?`<small>${esc(outcome)}</small>`:''}</span>
          </summary>
          ${detail}<p>${esc(e.note)}</p><small>快照来源 · ${esc(e.src)}</small></details>`;
      }).join('');
    }
    return `<div class="fs-card">
      <div class="fs-buttons">${categories}${button('stars','3','仅看 ★★★',s.stars)}</div>
      <div class="fs-buttons">${periods}</div>
      <div class="fs-split"><p class="fs-sub">${visible.length} 条 · ${s.zone==='bj'?'北京时间':'美东时间'} · 未注明时间的事件保留原日期</p>
      ${past.length?button('fold','past',(past.every(e=>s.open.has(e.i))?'收起':'展开')+'过往 '+past.length+' 条',past.every(e=>s.open.has(e.i))):''}</div>
      ${future.length?'<h4>快照时的后续日程</h4>'+items(future):''}
      ${past.length?'<div data-fs-past><h4>过往事件 · 按时间倒序</h4>'+items(past)+'</div>':''}
      ${!visible.length?note('没有符合条件的事件，请调整筛选。'):''}
    </div>`;
  }
  function bars(values,unit='%',sign=true) {
    const max=Math.max(0.1,...values.map(x=>Math.abs(x.v)));
    const signed=values.some(x=>x.v<0), zero=signed?50:0;
    return `<div class="fs-bars">${values.map(({l,v,n})=>{
      const w=Math.abs(v)/max*(100-zero);
      return `<div class="fs-bar" title="${esc(n||l)}"><span>${esc(l)}</span>
      <div class="fs-track"><i class="${v<0?'fs-negative':''}" style="left:${v<0?zero-w:zero}%;width:${w}%"></i>
      <em style="left:${zero}%"></em></div><b>${esc(fmt(v,unit,sign))}</b></div>`;
    }).join('')}</div>`;
  }
  function line(points,unit,precision,description) {
    if (points.length<2) return '';
    const vals=points.map(p=>p[1]);
    const lo=Math.min(...vals),hi=Math.max(...vals), span=hi-lo;
    const coords=vals.map((v,i)=>[(8+420*i/(vals.length-1)).toFixed(1),span?(102-90*(v-lo)/span).toFixed(2):57]);
    const dots=coords.map(([x,y],i)=>`<circle cx="${x}" cy="${y}" r="${i===coords.length-1?4:coords.length>40?1:2.6}"><title>${esc(points[i][0])} · ${esc(vals[i].toFixed(precision)+unit)}</title></circle>`).join('');
    return `<div class="fs-line"><svg viewBox="0 0 436 112" role="img" aria-label="${esc(description)}">
      <path d="M8 12H428M8 57H428M8 102H428" stroke="#e6e8ee" stroke-dasharray="4 4"/>
      <polygon points="8,106 ${coords.join(' ')} 428,106" fill="currentColor" opacity=".08"/>
      <polyline points="${coords.join(' ')}" fill="none" stroke="currentColor" stroke-linejoin="round" stroke-width="2.5"/>
      <g fill="currentColor">${dots}</g></svg>
      <div><span>${esc(points[0][0])}</span><span>${esc(lo.toFixed(precision))}–${esc(hi.toFixed(precision)+unit)}</span>
      <span>${esc(points.at(-1)[0])}</span></div></div>`;
  }

  function observations(macro,s) {
    const records=(Array.isArray(macro?.observed)?macro.observed:[]).filter(x=>x && Number.isFinite(x.value) && x.date);
    if (!records.length) return note('金融数据库暂无可用的美国指标，以下内容可按快照日期回看。');
    const current=records.find(x=>x.id===s.indicator)||records[0];
    const points=(Array.isArray(current.points)?current.points:[]).filter(p=>Array.isArray(p)&&p[0]&&Number.isFinite(p[1]));
    const buttons=records.map(r=>`<button type="button" data-fs-indicator="${esc(r.id)}" aria-pressed="${r===current}">
      <span>${esc(r.name)}</span><b>${esc(r.value.toFixed(2)+r.unit)}</b><small>${esc(r.date)} · ${esc(r.source)}</small>
      </button>`).join('');
    const curve=line(points,current.unit,2,current.name);
    const notices=[macro.nyfedNotice];
    if (records.some(x=>x.id==='u6')) notices.push('BLS does not endorse any derived product or this redistribution.');
    return card('金融数据库 · 已同步读数', `<div class="fs-observed">
      <div class="fs-series">${buttons}</div>
      ${curve?`<div class="fs-trend"><b>${esc(current.name)}</b>${curve}</div>`:''}</div>
      ${notices.filter(Boolean).map(n=>`<div class="fs-notice"><p lang="en">${esc(n)}</p></div>`).join('')}`,
      '各项按自己的观察日或统计期显示。选择指标查看趋势，数据更新不改写下方快照。');
  }
  function brief(d) {
    const p=d.policy,i=d.inflation,j=d.jobs.nov;
    return [
      '美联储观察台 · '+d.updatedAt+' 北京时间参考快照',
      p.last.date+' · '+p.last.action+'，目标区间 '+p.range+'，投票 '+p.last.vote+'。',
      '11 月核心 CPI 同比 '+fmt(i.nov.coreYoy)+'，环比 '+fmt(i.nov.coreMom,'%',true)+'。10 月核心 PCE 同比 '+fmt(i.corePce.yoy)+'。',
      '11 月非农就业变动 '+fmt(j.nfp,' 万人',true)+'，市场预期 '+fmt(j.fc,' 万人',true)+'。失业率 '+fmt(j.unemp)+'。',
      '快照记录的 '+p.next.decision+' 会议加息 25 bp 概率为 '+fmt(p.hikeProb.v)+'，读数日 '+p.hikeProb.date+'。',
      '以上为历史快照，数据与市场预期可能已修订。请以官方发布为准。',
    ].join('\n');
  }
  function overview(d,s) {
    const p=d.policy,i=d.inflation,j=d.jobs.nov;
    const recent=timeline(d,s.zone).filter(e=>!e.past && e.imp>=2).slice(0,5);
    return tiles([
      ['联邦基金目标区间',p.range,p.last.date+' · '+p.last.action+' · '+p.last.vote],
      ['11 月核心 CPI 同比',fmt(i.nov.coreYoy),'预期 '+fmt(i.nov.fcCoreYoy)+' · 环比 '+fmt(i.nov.coreMom,'%',true)],
      ['11 月非农就业变动',fmt(j.nfp,' 万人',true),'预期 '+fmt(j.fc,' 万人',true)+' · 失业率 '+fmt(j.unemp)],
      ['1 月加息 25 bp 概率',fmt(p.hikeProb.v),p.hikeProb.date+' · CME FedWatch'],
    ])+`<div class="fs-columns">
      ${card('快照简报', `<p class="fs-lead">11 月 PPI 环比下降，核心 PPI 仍在上涨</p>
        <p>11 月 PPI 同比 ${fmt(i.ppi.yoy)}，低于预期的 ${fmt(i.ppi.fcYoy)}。环比 ${fmt(i.ppi.mom,'%',true)}，核心 PPI 环比 ${fmt(i.ppi.coreMom,'%',true)}。</p>
        <p>11 月非农就业比预期少 ${fmt(j.fc-j.nfp,' 万人')}，失业率则从 ${fmt(d.jobs.oct.unemp)} 降至 ${fmt(j.unemp)}。</p>
        <details class="fs-read"><summary>展开完整简报</summary><p class="fs-brief">${esc(brief(d))}</p></details>`)}
      ${card('快照时的后续日程', recent.map(e=>`<div class="fs-focus"><time>${esc(date(e.day))} · ${esc(e.time)}</time><b>${esc(e.ev)}</b></div>`).join('')+
        `<button type="button" class="fs-link" data-fs-tab="calendar">查看经济日历 →</button>`,s.zone==='bj'?'北京时间':'美东时间')}
    </div>`;
  }

  function policy(d) {
    const p=d.policy;
    const decisions=[p.last,p.prev].map(m=>`<div class="fs-vote">
      <b>${esc(m.date)} · ${esc(m.action)}</b> <span class="fs-chip">${esc(m.vote)}</span>
      <p>${esc(m.dissent)}</p><small>${esc(m.src)}</small></div>`).join('');
    const meetings=p.meetings.map(m=>row(m.label+(m.sep?' · SEP':''),m.r+(m.note && m.note!=='SEP'?' · '+m.note:''))).join('');
    const charts=[p.last.date,p.next.decision].map(meeting=>{
      const events=p.fw.filter(x=>x.meeting===meeting);
      return card(meeting+' 会议',line(events.map(x=>[x.d,x.v]),'%',1,'加息概率')+
        `<details class="fs-read"><summary>逐日记录与来源 · ${events.length} 条</summary>${events.slice().reverse().map(e=>
          `<p><b>${esc(e.d)} · ${fmt(e.v)}</b>　${esc(e.t)}<br><small>${esc(e.src)}</small></p>`).join('')}</details>`,
          (meeting===p.last.date?'加息概率，含不同幅度':'加息 25 bp 概率')+' · 观察区间末值 '+fmt(events.at(-1)?.v));
    }).join('');
    return tiles([
      ['目标利率区间',p.range,'调整前 '+p.from],
      ['准备金余额利率',p.iorb.toFixed(2)+'%','IORB'],
      ['贴现率',p.discount.toFixed(2)+'%',p.effective+' 生效'],
      ['隔夜逆回购利率',p.rrp.toFixed(2)+'%','ON RRP'],
    ])+`<div class="fs-columns">
      ${card('2026 年议息会议',meetings,'SEP 表示该次会议附经济预测。日期按美东时间。')}
      ${card('决议与投票',decisions+row('12 月会议纪要',p.next.minutes)+row('下次会议',p.next.start+' 至 '+p.next.decision))}
      </div>
      <h4>市场定价 · CME FedWatch</h4>${note('12 月 10 日起，参考页将观察对象从 12 月会议切换到次年 1 月会议。两段概率分开显示。')}
      <div class="fs-columns">${charts}
      ${card('截至 2027 年 3 月的累计变动概率',bars(p.march,'%',false)+note('各档按快照四舍五入，合计可能不等于 100%。'),p.hikeProb.date+' 市场定价')}
      ${card('原页政策观察',reads(p.decWatch)+`<details class="fs-read"><summary>议息安排与政策框架</summary>${p.reforms.map(t=>`<p>${esc(t)}</p>`).join('')}</details>`)}
      </div>`;
  }
  function inflation(d) {
    const i=d.inflation;
    const strip=tiles([
      ['11 月 CPI 同比',fmt(i.nov.yoy),'环比 '+fmt(i.nov.mom,'%',true)],
      ['11 月核心 CPI 同比',fmt(i.nov.coreYoy),'环比 '+fmt(i.nov.coreMom,'%',true)],
      ['10 月核心 PCE 同比',fmt(i.corePce.yoy),'预期 '+fmt(i.corePce.fc)],
      ['11 月 PPI 同比',fmt(i.ppi.yoy),'预期 '+fmt(i.ppi.fcYoy)],
    ]);
    const actual=(name,x)=>row(name,fmt(x.yoy)+' / '+fmt(x.mom,'%',true));
    return strip+`<div class="fs-columns">
      ${card('11 月 CPI 分项环比',bars(i.components)+note(i.nov.note),i.nov.release+' · BLS')}
      ${card('核心 PCE 同比',bars(i.corePceSeries,'%',false)+note('10 月整体 PCE 同比 '+fmt(i.pce.yoy)+'，核心 PCE 同比 '+fmt(i.corePce.yoy)+'。'),i.corePce.release+' · BEA')}
      ${card('同比与环比',actual('9 月 CPI',i.cpi)+actual('10 月 CPI',i.oct)+actual('11 月 CPI',i.nov)+
         actual('10 月 PCE',i.pce)+actual('11 月 PPI',i.ppi)+row('11 月核心 PPI',fmt(i.ppi.coreYoy)+' / '+fmt(i.ppi.coreMom,'%',true))+
         note('核心 PPI 按原页剔除食品、能源与贸易服务。10 月 CPI 同比缺失。'),'左为同比，右为环比')}
      ${card('原页通胀观察',reads(i.reads))}
      </div>`;
  }
  function employment(d) {
    const j=d.jobs,x=j.nov;
    return tiles([
      ['11 月非农变动',fmt(x.nfp,' 万人',true),'预期 '+fmt(x.fc,' 万人',true)],
      ['失业率',fmt(x.unemp),'预期 '+fmt(x.unempFc)+' · 前值 '+fmt(j.oct.unemp)],
      ['平均时薪同比',fmt(x.wageYoy),'环比 '+fmt(x.wageMom,'%',true)+' · '+x.wageLevel],
      ['劳动参与率',fmt(x.part),'就业人口比 '+fmt(x.epop)],
    ])+`<div class="fs-columns">
      ${card('11 月非农预期差',bars([{l:'10 月修正后',v:x.prev},{l:'预期',v:x.fc},{l:'实际',v:x.nfp}],' 万人')+
         note('9 月和 10 月非农合计修正 '+fmt(x.revTwo,' 万人',true)+'。'),x.release+' · BLS')}
      ${card('11 月行业就业增减',bars(j.sectors,' 万人'),'快照只收录部分行业，不能直接合计为非农变动。')}
      </div>${card('原页就业观察',reads(j.reads))}`;
  }
  function matches(d,s) {
    const q=s.query.trim().toLowerCase();
    return d.speakers.filter(x=>(s.speaker==='voter' ? x.voter : !s.speaker || s.speaker===x.st) &&
      [x.n,x.en,x.r,x.b,x.venue,x.q].some(t=>t.toLowerCase().includes(q)));
  }
  function speakerList(d,s) {
    const found=matches(d,s);
    if (!found.length) return note('当前筛选没有发言记录，可更换立场或搜索词。');
    return note(found.length+' 条发言 · 立场按参考页对当次发言的解读归类。引文为原页转述。')+
      found.map(x=>`<article class="fs-card">
        <div class="fs-split"><h4>${esc(x.n)} <small>${esc(x.en)} · ${esc(x.r)}</small></h4>
          <span>${esc(x.d)}　<span class="fs-chip fs-${esc(x.st)}">${esc(stances[x.st])}</span> ${x.voter?'2026 票委':''}</span></div>
        <small>${esc(x.venue)}</small><blockquote>${esc(x.q)}</blockquote>
        <details class="fs-read"><summary>原页解读</summary><p>${esc(x.b)}</p></details>
        <small>转述来源 · ${esc(x.src)}</small></article>`).join('');
  }
  function speakers(d,s) {
    const filters=[['','全部'],...Object.entries(stances),['voter','仅票委']];
    return `<div class="fs-split"><div class="fs-buttons">${filters.map(([key,name])=>button('speaker',key,name,s.speaker===key)).join('')}</div>
      <input class="fs-search" type="search" value="${esc(s.query)}" placeholder="搜姓名、职务或发言" aria-label="搜索官员姓名、职务或发言"></div>
      <div class="fs-speakers">${speakerList(d,s)}</div>`;
  }
  function committee(d) {
    return note('按快照列出 '+d.policy.last.date+' 的投票记录。立场是原页对委员的归类，可能与某次发言的解读不同。选择姓名查看发言。')+
      `<div class="fs-members">${d.committee.map(m=>{
        const count=d.speakers.filter(e=>e.en===m.n).length;
        return `<div class="fs-card"><div class="fs-split"><h4>${esc(m.cn)}</h4><span class="fs-chip fs-${esc(m.st)}">${esc(stances[m.st])}</span></div>
          <small>${esc(m.n)}</small><p>${esc(m.r)}</p>
          <p>${esc(m.v)}</p>${count?`<button type="button" class="fs-link" data-fs-member="${esc(m.n)}">查看发言 · ${count} 条 →</button>`:'<small>快照无发言</small>'}</div>`;
      }).join('')}</div>`;
  }
  function impacts(d) {
    return note('这些情景用于复盘。市场反应受预期、持仓和增长前景等因素影响，方向可能不同。')+
      d.playbook.map(x=>card(x.t,`<div class="fs-chain">${x.chain.map(step=>`<span>${esc(step)}</span>`).join('<b aria-hidden="true">→</b>')}</div>${note('原页案例 · '+x.case)}`)).join('');
  }
  function sources(d) {
    return note('快照来自《FedScope · 美联储观察台》，原页标注 '+d.updatedAt+' 北京时间。以下为参考页列出的核对入口，链接内容可能已更新。')+
      `<div class="fs-columns">${d.sources.map(x=>{
        let link='';
        try {
          const url=new URL(x.u);
          if (url.protocol==='https:' && hosts.has(url.hostname) && !url.username && !url.password) {
            link=`<a href="${esc(url.href)}" rel="noopener noreferrer" target="_blank">${esc(x.label)} ↗</a>`;
          }
        } catch { /* Malformed links cannot navigate. */ }
        return card(x.n,`<p>${esc(x.p)}</p>${link}`);
      }).join('')}</div>`;
  }
  const pages={overview,calendar,policy,inflation,jobs:employment,speakers,committee,impacts,sources};

  function mount(root) {
    const state={tab:'overview',zone:'bj',indicator:null,category:'',stars:false,range:'',open:new Set(),speaker:'',query:''};
    const el=document.createElement('section');
    el.className='fs-shell';
    root.replaceChildren(el);
    el.innerHTML=`<header class="fs-split">
      <h3>美联储观察台</h3>
      <div class="fs-buttons"><span class="fs-zone"></span><button type="button" data-fs-copy>复制快照简报</button></div></header>
      <div class="fs-feedback" role="status" hidden></div>
      <div class="fs-current"></div>
      <div class="fs-snapshot"></div>
      <nav class="fs-tabs" aria-label="美联储观察台栏目"></nav><div class="fs-body"></div>`;
    const find=selector=>el.querySelector(selector);
    function sync() {
      const d=state.data;
      find('.fs-current').hidden=state.tab!=='overview';
      find('.fs-snapshot').innerHTML=`<b>参考快照 · ${esc(d.updatedAt)} 北京时间</b><span>会议、概率、发言和票委均按原页记录，未实时更新。</span>`;
      find('.fs-zone').innerHTML=button('zone','bj','北京',state.zone==='bj')+button('zone','ny','美东',state.zone==='ny');
      find('.fs-tabs').innerHTML=Object.entries(tabs).map(([key,title])=>button('tab',key,title,state.tab===key)).join('');
      find('.fs-body').innerHTML=pages[state.tab](d,state);
    }
    function update(d,macro) {
      const changed=state.data?.updatedAt!==d.updatedAt;
      state.data=d;
      state.macro=macro;
      find('.fs-current').innerHTML=observations(macro,state);
      if (changed) { state.open.clear(); sync(); }
    }
    async function copy() {
      const message=find('.fs-feedback');
      const text=brief(state.data);
      try {
        await navigator.clipboard.writeText(text);
        message.textContent='已复制 '+state.data.asOf+' 参考快照简报。';
      } catch {
        message.innerHTML=`<p>浏览器未允许自动复制，可选中下方简报手动复制。</p><textarea aria-label="快照简报" readonly></textarea>`;
        const field=message.querySelector('textarea');
        field.value=text;
        message.hidden=false;
        field.select();
      }
      message.hidden=false;
    }
    el.addEventListener('toggle',e=>{
      if (e.target.matches?.('.fs-event')) {
        const index=Number(e.target.dataset.event);
        if (e.target.open) state.open.add(index);
        else state.open.delete(index);
      }
    },true);
    el.addEventListener('input',e=>{
      if (e.target.matches('.fs-search')) {
        state.query=e.target.value;
        find('.fs-speakers').innerHTML=speakerList(state.data,state);
      }
    });
    el.addEventListener('click',e=>{
      const target=e.target.closest('button');
      if (!target) return;
      const key=target.dataset;
      if ('fsCopy' in key) { copy(); return; }
      if ('fsIndicator' in key) {
        state.indicator=key.fsIndicator;
        find('.fs-current').innerHTML=observations(state.macro,state);
        find('.fs-series [aria-pressed=true]')?.focus({preventScroll:true});
        return;
      }
      if ('fsTab' in key) state.tab=key.fsTab;
      if ('fsZone' in key) state.zone=key.fsZone;
      if ('fsCat' in key) state.category=key.fsCat;
      if ('fsStars' in key) state.stars=!state.stars;
      if ('fsRange' in key) state.range=key.fsRange;
      if ('fsSpeaker' in key) state.speaker=key.fsSpeaker;
      if ('fsMember' in key) {
        state.tab='speakers';
        state.query=key.fsMember;
        state.speaker='';
      }
      if ('fsFold' in key) {
        const past=Array.from(el.querySelectorAll('[data-fs-past] .fs-event'));
        const open=!past.every(x=>x.open);
        past.forEach(x=>{
          x.open=open;
          if (open) state.open.add(Number(x.dataset.event));
          else state.open.delete(Number(x.dataset.event));
        });
        target.setAttribute('aria-pressed',String(open));
        target.textContent=(open?'收起':'展开')+'过往 '+past.length+' 条';
        return;
      }
      sync();
      const pressed=Object.keys(key)[0];
      const next=pressed==='fsMember' ? find('.fs-tabs [aria-pressed=true]') :
        Array.from(el.querySelectorAll('button')).find(b=>b.dataset[pressed]===key[pressed]);
      next?.focus({preventScroll:true});
      if (pressed==='fsTab' || pressed==='fsMember') {
        const active=find('.fs-tabs [aria-pressed=true]');
        if (active?.getBoundingClientRect().top<110 || pressed==='fsMember') {
          active?.scrollIntoView({block:'center',inline:'nearest'});
        }
      }
    });
    return {el,update};
  }
  function renderFedScope(root,data,macro) {
    if (!root || !data) return;
    let view=views.get(root);
    if (!view || !root.contains(view.el)) {
      view=mount(root);
      views.set(root,view);
    }
    view.update(data,macro);
  }
  if (typeof window!=='undefined') window.renderFedScope=renderFedScope;
  if (typeof module!=='undefined') module.exports={eventStamp,timeline,brief,calendar,observations,pages,matches};
})();
