'use strict';

(() => {
  const $ = name => document.getElementById('tk-' + name);
  const {build, chartData, iso, clock} = window.trackerModel;
  const valid = Number.isFinite;
  const esc = value => String(value ?? '').replace(/[&<>"']/g, c =>
    ({'&':'&amp;', '<':'&lt;', '>':'&gt;', '"':'&quot;', "'":'&#39;'}[c]));
  const fmt = (v, n=2, suffix='', signed=false) => valid(v)
    ? (signed && v>0 ? '+' : '') + v.toLocaleString('zh-CN', {minimumFractionDigits:n, maximumFractionDigits:n}) + suffix : '—';
  const tone = v => v>0 ? 'tk-positive' : v<0 ? 'tk-negative' : '';
  const ratio = v => fmt(v,2,'×');
  const bar = v => valid(v) ? `<span class="tk-bar ${v>=1.8?'hot':v>=1.3?'mid':''}"><i style="width:${Math.max(0,Math.min(100,v*50))}%"></i></span>` : '';
  const dateBadge = document.getElementById('tracker-date');
  let visible=false, replay=false, payload=null, feed=null, batch=null, view=null;
  let money=null;
  let historyRequest=null, timer=null, historyIssue='', quoteIssue='', previous=null;

  function spark(hist) {
    if (!hist?.length) return '—';
    const values=hist.map(p=>p.amount_yi), end=hist.at(-1).date;
    const max=Math.max(...values), min=Math.min(...values);
    const points=values.map((v,i)=>[2+88*i/Math.max(1,values.length-1),max===min?13:23-20*(v-min)/(max-min)]);
    const color=values.at(-1)>=values[0]?'#ed4347':'#1377e2';
    const label=iso(hist[0].date)+' 至 '+iso(end)+' · '+hist.length+' 日，末日成交 '+fmt(values.at(-1),2,' 亿');
    return `<div title="${esc(label)}"><svg width="92" height="26" role="img" aria-label="${esc(label)}">
      <polyline points="${points.map(([x,y])=>x.toFixed(1)+','+y.toFixed(1)).join(' ')}" fill="none" stroke="${color}" stroke-width="1.5" stroke-linejoin="round"/>
      <circle cx="${points.at(-1)[0]}" cy="${points.at(-1)[1]}" r="2" fill="${color}"/></svg>
      <small>至 ${esc(iso(end))}</small></div>`;
  }

  function detail(item) {
    const x=item;
    const navFlow=money?.byCode[x.code];
    const note=money
      ? (valid(navFlow)?(navFlow<0?'净赎回 ':'净申购 ')+fmt(Math.abs(navFlow),2,' 亿'):'')
      : x.suspect?'份额待更新':valid(x.subscription)?'估算 '+fmt(x.subscription,2,' 亿',true):'申赎待核';
    const days=[`${x.sampleDays}/20 日`];
    if (x.automaticDays) days.push(`自动 ${x.automaticDays} 日`);
    if (x.filledDays) days.push(`回刷 ${x.filledDays} 日`);
    const sample=replay?'':`<small>${days.join(' · ')}</small>`;
    const day=money ? '净申购估算截至 '+iso(money.day)
      : x.compareDate ? '与 '+iso(x.compareDate)+' 的份额比较' : '缺少可比份额';
    return `<tr data-code="${esc(x.code)}">
      <td><b>${esc(x.name)}</b><small>${esc(x.code)} · ${x.group==='core'?'重点':'观察'}</small></td>
      <td>${esc(x.index)}</td><td>${fmt(x.mktcap_yi,1)}</td><td><b>${fmt(x.amount_yi)}</b></td>
      <td title="20 日均额 ${fmt(x.base,2,' 亿')}">${ratio(x.ratio)}${bar(x.ratio)}${sample}</td>
      <td class="${tone(x.net)}">${fmt(x.net,2,' 亿',true)}</td>
      <td class="${tone(x.pct)}">${fmt(x.pct,2,'%',true)}</td>
      <td title="${esc(day)}">${fmt(x.shares_yi,1)}<small class="${tone(money?navFlow:x.subscription)}">${note}</small></td>
      <td>${spark(x.hist)}</td><td>${x.holding>0?fmt(x.holding):'—'}</td>
    </tr>`;
  }

  function table() {
    if (!view) return;
    const query=$('search').value.trim().toLowerCase(), scope=$('scope').value, key=$('sort').value;
    const order=(a,b,k)=> (b[k]??-Infinity)-(a[k]??-Infinity);
    const rows=view.items.filter(x=>(scope==='all'||x.group===scope) &&
      [x.code,x.tcode,x.name,x.index].some(s=>s.toLowerCase().includes(query)));
    rows.sort((a,b)=>order(a,b,key) || order(a,b,'mktcap_yi'));
    let html='';
    for (const group of ['core','watch']) {
      const items=rows.filter(i=>i.group===group);
      if (!items.length) continue;
      const label=group==='core'?'汪汪队重点关注':'扩展观察';
      html+=`<tr class="tk-section tk-${group}"><td>${label}<span>${items.length} 只</span></td>
        <td colspan="9">${group==='core'?'计入合计':'不计入合计'}</td></tr>` + items.map(detail).join('');
    }
    $('rows').innerHTML=html || '<tr><td colspan="10">没有匹配的 ETF，请修改搜索条件。</td></tr>';
    const s=view.stats;
    $('th').textContent=view.closed?'较20日均':'较20日同期';
    $('total').innerHTML=`<tr><td>重点合计 · ${view.count} 只</td><td></td><td></td><td>${fmt(s.amount)}</td>
      <td>${ratio(s.ratio)}</td><td class="${tone(s.net)}">${fmt(s.net,2,' 亿',true)}</td>
      <td class="${tone(s.pct)}">${fmt(s.pct,2,'%',true)}</td><td colspan="3">合计不随筛选变化</td></tr>`;
    $('meta').textContent=`显示 ${rows.length}/${view.items.length} 只 · ${replay?'参考快照':$('auto').checked?'盘中每 20 秒刷新':'已暂停自动刷新'}`;
  }

  function summary() {
    const {stats:s,closed,signal,day,origin,count}=view;
    const label=closed?'20 日均额':'20 日同期均额';
    const stamp=origin==='file'?'参考快照':closed?'收盘复盘':'盘中观察';
    $('stamp').textContent=iso(day)+' · '+stamp;
    $('verdict').dataset.tone=signal.tone;
    let title=signal.title;
    if (origin==='daily') {
      const volume=s.ratio>=1.8?'显著放量':s.ratio>=1.3?'温和放量':'收盘';
      const v=money?.day===day?money.totals[1]:null;
      if (valid(v)) title=volume+' · '+(v<0?'净赎回':v>0?'净申购':'申赎持平')+(v?' '+fmt(Math.abs(v),2,' 亿元'):'');
      else title=volume+' · '+count+' 只重点 ETF 成交 '+fmt(s.amount,1,' 亿元');
    }
    $('headline').textContent=title;
    $('multiple').textContent=ratio(s.ratio);
    $('baseline').textContent='较'+label;
    const reason=[];
    if (valid(s.ratio)) {
      const gap=s.ratio-1;
      reason.push('成交额较'+label+(Math.abs(gap)<0.0005?'基本持平':(gap>0?'增加 ':'减少 ')+fmt(Math.abs(gap)*100,1,'%')));
    }
    if (valid(s.net)) reason.push('主动净'+(s.net<0?'卖出 ':'买入 ')+fmt(Math.abs(s.net),2,' 亿元'));
    if (valid(s.pct)) reason.push('池内加权涨跌 '+fmt(s.pct,2,'%',true));
    $('reason').textContent=reason.join(' · ');
    $('tail').hidden=!(s.normalTail>0 && valid(s.tail));
    if (!$('tail').hidden) {
      const multiple=s.tail/s.normalTail;
      $('tail-value').textContent=fmt(s.tail*100,1,'%');
      $('tail-base').textContent='平时 '+fmt(s.normalTail*100,1,'%')+' · '+ratio(multiple)+(multiple>1.6?' 尾盘集中':'');
      $('tail').classList.toggle('tk-positive',multiple>1.6);
    }
    const kpi=(index,value,sub,color='') => {
      const card=$('kpis').children[index];
      const reading=card.querySelector('strong');
      reading.textContent=value;
      reading.className=color;
      card.querySelector('small').textContent=sub;
    };
    const delta=previous && previous.day===day && previous.origin===origin && valid(previous.stats.net) && valid(s.net)
      ? '较上次报价 '+fmt(s.net-previous.stats.net,2,' 亿',true) : '按内外盘手数估算';
    kpi(0,fmt(s.amount,1,' 亿'),label+' '+fmt(s.adjusted,1,' 亿'));
    kpi(1,ratio(s.ratio),'1.3× 温和 · 1.8× 显著');
    $('volume-bar').innerHTML=bar(s.ratio);
    kpi(2,fmt(s.net,2,' 亿',true),delta,tone(s.net));
    kpi(3,fmt(s.pct,2,'%',true),'按 '+count+' 只 ETF 规模加权',tone(s.pct));
  }

  function samples() {
    $('samples').hidden=replay;
    if (replay) return;
    const {coverage,items,count,day,intraday}=view;
    const ready=items.filter(i=>i.group==='core' && i.sampleDays===20).length;
    const latest=coverage[0];
    const label=latest
      ? `最近完整曲线 ${iso(latest.day)} · ${latest.count}/${items.length} 只`
      : '暂未收到完整曲线';
    const progress=intraday
      ? `自动采集至 ${iso(intraday.day)} ${intraday.through} · ${intraday.count}/${intraday.total} 只${intraday.stale?' · 更新延迟':''}`
      : label;
    $('sample-title').innerHTML=`日内样本 · ${ready}/${count} 只重点 ETF 已满 20 日　<span>${esc(progress)}</span>`;
    const hint=`仅统计 ${iso(day)} 之前每只 ETF 最近 20 个完整交易日。当天收齐的曲线从下一交易日起参与放量比较。每只 ETF 的样本天数见明细。`;
    $('sample-days').innerHTML=(intraday?`<p>${esc(label)}。自动采集只统计已采到上述时点的 ETF。</p>`:'')+
      `<p>${esc(hint)}</p>`+coverage.slice(0,5).map(x=>
      `<p>${esc(iso(x.day))}　实采 ${x.count-x.filled-x.automatic} 只 · 自动采集 ${x.automatic} 只 · 手动回刷 ${x.filled} 只${x.missing.length?' · 缺少 '+esc(x.missing.join('、')):''}</p>`).join('');
  }

  function status() {
    const {origin,closed,stale,day,ts,firstTime,baseFile,shapeFile}=view;
    const file=origin==='file', live=origin==='quotes' && !closed && !stale && !quoteIssue && $('auto').checked;
    const stamp=origin==='daily'?'日线收盘':file?'参考快照':stale||quoteIssue?'最近报价':closed?'已收盘':live?'盘中报价':'报价已暂停';
    dateBadge.textContent=(file?'快照 ':origin==='daily'?'日线 ':'行情 ')+iso(day);
    $('badge').dataset.live=String(live);
    $('badge').textContent=stamp+' · '+(file?'历史复盘':origin==='daily'?'金融数据库':'腾讯行情');
    const times=origin==='daily'?'':(firstTime===ts?' '+clock(ts):' '+clock(firstTime)+'–'+clock(ts));
    $('time').textContent=iso(day)+times+'（北京时间）';
    $('share-note').textContent=money ? '重点 ETF 净申购估算截至 '+iso(money.day)+'，按当日单位净值计算。' : file
      ? '快照沿用原页估算的申赎金额，比较基准为 '+iso(payload.reference.prev_share_date)+' 的份额。份额图与成交额走势分别标明截止日期。'
      : '以相邻交易日的份额差乘当日价格估算申赎金额。若同一市场多数份额疑似未更新，暂不估算。走势下方标明成交额截止日期。';
    const notes=[];
    if (!replay) {
      if (historyIssue) notes.push(historyIssue);
      if (quoteIssue && !closed) notes.push(quoteIssue+'。');
      if (stale) notes.push('行情已延迟，请留意报价时间。');
      if (file) notes.push('当前展示 '+iso(day)+' 参考快照，未取得更新的完整行情。');
      if (baseFile && !file) notes.push('20 日均额使用参考快照中的基准。');
      if (shapeFile) {
        const n=view.items.filter(i=>i.group==='core' && i.shapeOrigin==='file').length;
        notes.push(`${n} 只重点 ETF 的日内曲线不足 20 天，暂用参考页的成交进度估算盘中放量倍数。`);
      }
      if (payload.curveWarning) notes.push(payload.curveWarning);
      notes.push(...(payload.history?.warnings||[]));
    }
    $('warning').textContent=notes.join(' ');
    $('warning').hidden=!notes.length;
    $('replay').disabled=false;
    $('replay').setAttribute('aria-pressed',String(replay));
    $('replay').textContent=replay?'返回最新行情':'回看参考快照';
    $('auto').disabled=replay;
    $('refresh').disabled=replay;
  }

  function render(historyChanged=false) {
    if (!visible || !payload) return;
    view=build(payload,batch,{replay});
    $('content').hidden=false;
    if (historyChanged) {
      const data=replay ? null : window.trackerFlows.analyze(payload.reference.items,payload.history);
      money=data?.day ? data : null;
      window.trackerInsights.render(money);
      window.renderTrackerCharts($('charts'),chartData(payload,replay));
    }
    status();
    samples();
    summary();
    table();
  }

  function onQuotes(next) {
    if (!visible || replay) return;
    // Reject an incomplete update as a whole. Never borrow prices from older batches.
    const candidate=build(payload,next);
    quoteIssue=next.error||'';
    if (candidate.origin==='quotes') {
      previous=view?.origin==='quotes' ? view : null;
      batch=next;
    } else if (!quoteIssue && (candidate.origin!=='daily' || view?.origin==='quotes')) {
      quoteIssue='没有同一时段的完整报价';
    }
    render();
  }

  async function loadHistory() {
    if (historyRequest || !visible || replay) return;
    const request=new AbortController();
    historyRequest=request;
    const timeout=setTimeout(()=>request.abort(),10000);
    try {
      const response=await fetch('/api/tracker',{cache:'no-store',signal:request.signal});
      if (!response.ok) throw new Error();
      const data=await response.json();
      if (historyRequest!==request) return;
      if (!data.reference?.items?.length) throw new Error();
      if (!feed) feed=window.trackerQuotes.createFeed(data.reference.items.map(i=>i.tcode),onQuotes);
      historyIssue='';
      payload=data;
      $('retry').hidden=true;
      render(true);
    } catch {
      if (historyRequest!==request) return;
      historyIssue='历史数据刷新失败，已保留上次读数。';
      if (payload) render();
      else {
        dateBadge.textContent='数据未就绪';
        $('warning').textContent='跟踪器暂时无法加载，请稍后重试。';
        $('badge').textContent='暂时无法加载';
        $('warning').hidden=false;
        $('retry').hidden=false;
      }
    } finally {
      clearTimeout(timeout);
      if (historyRequest===request) historyRequest=null;
    }
  }

  function stop() {
    feed?.stop();
    clearInterval(timer);
    timer=null;
    historyRequest?.abort();
    historyRequest=null;
  }

  function start() {
    if (!visible) return;
    if (payload) render(true);
    if (replay || (payload && !$('auto').checked)) return;
    const refresh=()=>{
      feed?.start();
      return loadHistory().then(()=>{
        if (visible && !replay && $('auto').checked) feed?.start();
      });
    };
    refresh();
    if (timer===null) timer=setInterval(refresh,600000);
  }

  $('replay').onclick=()=>{
    stop();
    replay=!replay;
    previous=null;
    start();
  };
  $('retry').onclick=start;
  $('auto').onchange=()=>{stop(); start();};
  $('refresh').onclick=async()=>{
    $('refresh').disabled=true;
    try { await Promise.all([loadHistory(),feed?.refresh()]); }
    finally { $('refresh').disabled=replay; }
  };
  $('explain').onclick=()=>{
    $('method').open=true;
    $('method').scrollIntoView({block:'start'});
    $('method').querySelector('summary').focus({preventScroll:true});
  };
  $('sort').onchange=$('scope').onchange=$('search').oninput=table;
  window.trackerPage={active(on) {
    if (visible===on) return;
    visible=on;
    if (on) start();
    else stop();
  }};
})();
