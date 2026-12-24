'use strict';

// Quotes are one batch. Never infer the buyer from a secondary-market trade or
// carry missing shares across a date boundary to manufacture a zero change.
(() => {
  const valid = Number.isFinite;
  const sum = xs => xs.reduce((a,b)=>a+b,0);
  const mean = xs => xs.length ? sum(xs)/xs.length : null;
  const time = hhmm => Number(hhmm.slice(0,2))*60 + Number(hhmm.slice(-2));
  const minute = ts => time(ts.slice(8,12));
  const iso = d => d ? d.slice(0,4)+'-'+d.slice(4,6)+'-'+d.slice(6,8) : '—';
  const clock = ts => ts ? ts.slice(8,10)+':'+ts.slice(10,12)+':'+ts.slice(12,14) : '—';
  const stamp = ts => Date.parse(iso(ts.slice(0,8))+'T'+clock(ts)+'+08:00');
  const beijing = ms => new Date(ms+28800000).toISOString().slice(0,19).replace(/\D/g,'');
  const tradingMinute = t => t >= 690 && t < 780 ? 690 : Math.min(t,900);
  const grid = Array.from({length:48},(_,i)=>575+i*5+(i>=24?90:0));

  function progress(points, t) {
    if (t >= 900) return 1;
    const i = points.findIndex(([x])=>x >= t);
    if (i === 0) return points[0][1];
    if (i < 0) return points.at(-1)?.[1] ?? null;
    const [x0,y0] = points[i-1], [x1,y1] = points[i];
    return y0+(y1-y0)*(t-x0)/(x1-x0);
  }

  function netBuy(row) {
    const {outer_lots:a,inner_lots:b,amount_yi:v} = row;
    return valid(a) && valid(b) && valid(v) && a+b>0 ? (a-b)/(a+b)*v : null;
  }

  function signals({ratio,net,pct,amount,tail,normalTail}) {
    if (!valid(ratio)) return {tone:'none',title:'20 日成交基准不足，暂不判断'};
    if (!valid(net)) return {tone:'none',title:'缺少内外盘，暂不判断买卖方向'};
    if (ratio>=1.8) return net>0
      ? {tone:'hot',title:'显著放量，出现较强承接信号'}
      : {tone:'mid',title:'显著放量，主动买盘未占优'};
    if (ratio>=1.3) return {tone:'mid',title:net>0?'温和放量，有承接迹象':'成交活跃，买盘证据不足'};
    if (net>0 && normalTail>0 && tail>1.6*normalTail) return {tone:'mid',title:'全天未明显放量，尾盘成交集中'};
    const share = amount ? net/amount : 0;
    let detail = '买卖相对均衡';
    if (valid(pct) && pct>=0.2) detail = net>0?'宽基走高，主动买盘占优':'宽基走高，主动买盘未占优';
    else if (valid(pct) && pct<=-0.2)
      detail = share>=0.05?'下跌中仍有承接':net>0?'下跌中有少量承接':'宽基回落，主动买盘未占优';
    else if (share>=0.05) detail='主动买盘占优';
    else if (share<=-0.05) detail='主动卖盘占优';
    return {tone:'cool',title:'未见明显放量，'+detail};
  }

  function chartData(payload, replay) {
    const {reference:r, history:h={}} = payload;
    // Replace a dated observation only with the same ETF on that date.
    const shares = {...r.shares_history};
    if (!replay) for (const [day,rows] of Object.entries(h.shares_history||{})) {
      shares[day] = {...shares[day],...rows};
    }
    const dates = Object.keys(shares).sort();
    return {items:r.items, shares_history:shares, latest_share_date:dates.at(-1), hs300:replay ? {} : h.hs300 || {},
      sessions:replay ? [] : h.sessions || [], calendar_verified:!replay && h.calendar_verified===true};
  }

  function baseline(item, history, sessions, day, anchor, prior) {
    const daily = history.filter(p=>p.date<day);
    const values = daily.slice(-20);
    const expected = sessions.filter(d=>d<day).slice(-20);
    const complete = prior && expected.at(-1)===prior && values.length===20 && expected.length===20 &&
      values.every((v,i)=>v.date===expected[i]);
    // The HTML's mini-series ends earlier than its supplied 20-day baseline.
    if (complete) return {value:mean(values.map(p=>p.amount_yi)), origin:'daily'};
    if (day===anchor && item.avg20_yi>0) return {value:item.avg20_yi, origin:'file'};
    return {value:null,origin:'missing'};
  }

  function curveFor(item, curves, days) {
    const sessions = days.filter(day=>curves[day]?.[item.code]?.length===grid.length).slice(-20);
    const samples = sessions.map(day=>curves[day][item.code]);
    if (samples.length===20) return {
      origin:'rolling',sessions,points:grid.map((m,i)=>[m,mean(samples.map(row=>row[i]))]),
    };
    return {origin:'file',sessions,points:item.shape.map(([hhmm,p])=>[time(hhmm),p])};
  }

  function groupStats(core) {
    const total = key => core.every(x=>valid(x[key])) ? sum(core.map(x=>x[key])) : null;
    const amount=total('amount_yi'), base=total('base'), adjusted=total('adjusted'), net=total('net');
    const weight=total('mktcap_yi');
    const pct = weight>0 && core.every(x=>valid(x.pct)) ? sum(core.map(x=>x.mktcap_yi*x.pct))/weight : null;
    const weighted = key => amount>0 && core.every(x=>valid(x[key])) ? sum(core.map(x=>x.amount_yi*x[key]))/amount : null;
    const tail=weighted('tail'), normalTail=weighted('normalTail');
    const ratio = adjusted>0 && valid(amount) ? amount/adjusted : null;
    return {amount,base,adjusted,ratio,net,pct,tail,normalTail};
  }

  function changes(items) {
    for (const market of ['sh','sz']) {
      const known = items.filter(x=>x.tcode.startsWith(market) && valid(x.subscription));
      if (known.length>=3 && known.filter(x=>Math.abs(x.subscription)<0.005).length/known.length>=0.7) {
        known.forEach(x=>{x.suspect=true; x.subscription=null;});
      }
    }
  }

  function build(payload, batch, {replay=false,now=Date.now()}={}) {
    const r=payload.reference, history=replay?{}:payload.history||{}, curves=replay?{}:payload.curves||{};
    const core=r.items.filter(x=>x.group==='core');
    const codes=core.map(x=>x.code);
    const quotes=batch?.quotes||{}, times=codes.map(k=>quotes[k]?.ts).filter(Boolean).sort();
    const same=times.length===codes.length && times[0].slice(0,8)===times.at(-1).slice(0,8);
    const quoteDay=same ? times[0].slice(0,8) : '';
    const closeBatch=same && times.every(ts=>minute(ts)>=900);
    const coherent=same && (closeBatch || stamp(times.at(-1))-stamp(times[0])<=240000);
    const daily=history.daily||{};
    const lastClose = (daily[codes[0]]||[]).map(p=>p.date).reverse()
      .find(day=>codes.every(k=>daily[k]?.some(p=>p.date===day))) || '';
    const useQuotes=!replay && coherent && quoteDay>=r.trade_date &&
      (quoteDay>lastClose || (quoteDay===lastClose && closeBatch)) && (quoteDay>r.trade_date || closeBatch);
    const useDaily=!replay && !useQuotes && lastClose>r.trade_date;
    const origin=useQuotes?'quotes':useDaily?'daily':'file';
    const day=useQuotes?quoteDay:useDaily?lastClose:r.trade_date;
    const ts=useQuotes?times.at(-1):useDaily?day+'150000':r.generated_at.replace(/\D/g,'');
    const closed=!useQuotes || closeBatch;
    const local=beijing(now), today=local.slice(0,8), m=minute(local);
    const stale = useQuotes && !closed && (day!==today || m>=900 ||
      (m>=780 && minute(times[0])<780) || (m>=690 && m<780 ? minute(times[0])<686 : now-stamp(times[0])>240000));
    const shares=chartData(payload,replay);
    const sessions=[...new Set([...(history.sessions||[]),...Object.values(daily).flat().map(x=>x.date)])].sort();
    const observed=[...sessions,...Object.keys(shares.shares_history)].filter(d=>d<day).sort().at(-1);
    const adjacent=observed && Date.parse(iso(day))-Date.parse(iso(observed))===
      (new Date(iso(observed)).getUTCDay()===5?3:1)*86400000;
    const prior=adjacent || (shares.calendar_verified && sessions.includes(day) && sessions.includes(observed))
      ? observed : null;
    const shapeDays=Object.keys(curves).filter(d=>d<day).sort();
    const items=r.items.map(item=>{
      const code=item.code, bars=(daily[code]||[]).filter(p=>p.date<=day);
      const closing=bars.find(row=>row.date===day);
      const current=quotes[code];
      let row;
      if (useDaily) {
        const price=closing?.close, shares_yi=shares.shares_history[day]?.[code] ?? null;
        row={price,shares_yi,mktcap_yi:price && shares_yi ? price*shares_yi:null,
             amount_yi:closing?.amount_yi,pct:closing?.pct,ts};
      } else if (useQuotes) row=current?.date===day?current:{};
      else row=item;
      const hist=bars.length && bars.at(-1).date>=item.hist.at(-1)?.date ? bars.slice(-30) : item.hist;
      const base=baseline(item,bars,sessions,day,r.trade_date,prior);
      const shape=curveFor(item,curves,shapeDays);
      const clockValue = row.ts ? tradingMinute(minute(row.ts)) : null;
      const done = closed?1:clockValue===null?null:progress(shape.points,clockValue);
      const adjusted = base.value>0 && done>0 ? base.value*done : null;
      const ratio = adjusted && valid(row.amount_yi) ? row.amount_yi/adjusted : null;
      const profile = curves[day]?.[code];
      const tail=closed ? (day===r.trade_date ? item.tail_ratio : profile ? 1-profile[41] : null) : null;
      const normalTail=day===r.trade_date ? item.tail_ratio_base : shape.origin==='rolling'?1-shape.points[41][1]:null;
      const prev=shares.shares_history[prior]?.[code];
      const subscription=origin==='file'?item.subscr_net_yi:
        prev>0 && row.shares_yi>0 && row.price>0 ? (row.shares_yi-prev)*row.price:null;
      return {code,tcode:item.tcode,name:item.name,index:item.index,group:item.group,holding:item.huijin_yi,
        amount_yi:row.amount_yi,mktcap_yi:row.mktcap_yi,pct:row.pct,shares_yi:row.shares_yi,ts:row.ts,
        hist,base:base.value,baseOrigin:base.origin,shapeOrigin:shape.origin,adjusted,ratio,net:netBuy(row),
        sampleDays:shape.sessions.length,
        automaticDays:shape.sessions.filter(d=>payload.automatic?.[d]?.includes(code)).length,
        filledDays:shape.sessions.filter(d=>payload.backfilled?.[d]?.includes(code)).length,
        subscription,compareDate:origin==='file'?r.prev_share_date:prior,tail,normalTail};
    });
    changes(items);
    const watched = items.filter(i=>i.group==='core');
    const stats=groupStats(watched);
    const coverage=Object.keys(curves).sort().reverse().map(d=>{
      const completed=items.filter(i=>curves[d]?.[i.code]?.length===grid.length);
      const filled=completed.filter(i=>payload.backfilled?.[d]?.includes(i.code)).length;
      const automatic=completed.filter(i=>payload.automatic?.[d]?.includes(i.code)).length;
      const missing=items.filter(i=>!completed.includes(i)).map(i=>i.code);
      return {day:d,count:completed.length,automatic,filled,missing};
    }).filter(x=>x.count>0);
    // Coverage follows the dashboard refresh, independent of Tencent's quote clock.
    // A tab may remain open over lunch or into the next trading day.
    const live=payload.intraday;
    const intraday=!replay && live?.day===today && grid[live.slots-1]<=m
      ? {...live,stale:live.stale || (!live.closed && m>=grid[live.slots]+10)}
      : null;
    return {items,stats,day,ts,closed,stale,origin,replay,coverage,intraday,
      signal:signals(stats), count:watched.length, firstTime:useQuotes?times[0]:ts,
      baseFile:watched.some(i=>i.baseOrigin==='file'), shapeFile:!closed && watched.some(i=>i.shapeOrigin==='file'),
      missing:useQuotes?items.filter(i=>!i.ts).length:codes.length-times.length};
  }

  const api={build,chartData,signals,progress,netBuy,iso,clock};
  if (typeof window!=='undefined') window.trackerModel=api;
  if (typeof module!=='undefined') module.exports=api;
})();
