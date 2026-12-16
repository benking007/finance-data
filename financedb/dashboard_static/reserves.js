// The global ranking and its month-by-month observations are a dated reference.
// The domestic data feed has its own reporting clock and cannot update a global ranking.
(() => {
  'use strict';
  const views = new WeakMap();
  const TONNES_PER_TEN_THOUSAND_OZT = 0.311034768;
  const valid = Number.isFinite;
  const fmt = (v,n=1) => valid(v) ? v.toLocaleString('zh-CN',{minimumFractionDigits:n,maximumFractionDigits:n}) : '—';
  const signed = (v,n=1) => (v>0 ? '+' : '') + fmt(v,n);
  const tone = n => n>0 ? 'rv-up' : n<0 ? 'rv-down' : '';
  const clamp = (x,lo,hi) => Math.max(lo,Math.min(x,hi));
  const numericMonth = m => Number(m.slice(0,4))*12 + Number(m.slice(5,7)) - 1;
  const dateLabel = i => Math.floor(i/12)+'-'+String(i%12+1).padStart(2,'0');
  let sequence=0;

  function tag(kind, cls, text) {
    const node=document.createElement(kind);
    if (cls) node.className=cls;
    if (text!=null) node.textContent=text;
    return node;
  }

  function button(label, cls, action) {
    const node=tag('button',cls,label);
    node.type='button';
    node.onclick=action;
    return node;
  }

  function graphic(parent, kind, attrs) {
    const node=document.createElementNS('http://www.w3.org/2000/svg',kind);
    for (const [k,v] of Object.entries(attrs)) node.setAttribute(k,v);
    parent.append(node);
    return node;
  }

  // A gap occupies its real place on the time axis. Never bridge it for a change or a line.
  function calendar(points, scale=1) {
    const months=new Map();
    for (const [date,value] of points) {
      if (!/^\d{4}-(0[1-9]|1[0-2])(-\d{2})?$/.test(date)) continue;
      const m=numericMonth(date);
      if (months.has(m) || !valid(value) || value<=0) months.set(m,null);
      else months.set(m,value*scale);
    }
    if (!months.size) return [];
    const start=Math.min(...months.keys()), end=Math.max(...months.keys());
    if (end-start>1200) return [];
    return Array.from({length:end-start+1},(_,i)=>{
      const m=start+i, value=months.get(m), prev=months.get(m-1);
      return {month:dateLabel(m),value,delta:valid(value)&&valid(prev) ? value-prev : null};
    });
  }

  function china(strip, metals) {
    const source=metals?.drivers?.find(i=>i.id==='reserves');
    const records=calendar(source?.points || [],TONNES_PER_TEN_THOUSAND_OZT);
    const last=records.at(-1);
    strip.replaceChildren(tag('b','','中国黄金储备 · 金融数据库'));
    if (!valid(last?.value)) {
      strip.append(tag('span','',source?.reason || '暂无中国月度数据。下方仍可查看全球快照。'));
      return;
    }
    strip.append(tag('span','',last.month),
      tag('strong','',fmt(last.value,2)+' 吨'),
      tag('span',tone(last.delta), valid(last.delta) ? '较上月 '+signed(last.delta,2)+' 吨' : '缺少可比上月数据'),
      tag('span','rv-origin','国家外汇管理局 · '+fmt(last.value/TONNES_PER_TEN_THOUSAND_OZT,2)+' 万金衡盎司'));
  }

  function highlights(data) {
    const grid=tag('div','rv-metrics');
    const first=data.bars[0], cn=data.bars.find(r=>r.code==='CHN'), base=data.hist.CHN[0];
    const metric=(title,value,note,cls='')=>{
      const item=tag('div','rv-card');
      item.append(tag('span','',title),tag('strong',cls,value),tag('span','',note));
      grid.append(item);
    };
    metric('报告国净变动',signed(data.reported_net)+' 吨','快照汇总 · 全部报告国',tone(data.reported_net));
    metric('第一大持有国',fmt(first.tonnes)+' 吨',first.name+' · '+first.month);
    metric('中国持有量',fmt(cn.tonnes)+' 吨',cn.month+' · 环比 '+signed(cn.diff)+' 吨',tone(cn.diff));
    metric('中国连续'+(cn.diff>=0?'增持':'减持'),cn.streak+' 个月','截至 '+cn.month,tone(cn.diff));
    metric('中国累计变化',signed(cn.tonnes-base[1])+' 吨',base[0]+' 至 '+cn.month,tone(cn.tonnes-base[1]));
    return grid;
  }

  function ranking(rows, select, controls) {
    const card=tag('section','rv-card rv-ranking');
    const note=tag('div','rv-sub','单位为吨 · 红色增持，蓝色减持，灰色持平');
    const list=tag('div','rv-bars'), info=tag('div','rv-info');
    const details=r=>r.name+' · '+r.month+'　较上月 '+signed(r.diff,2)+' 吨　占储备 '+fmt(r.share,2)+'%';
    let selected;
    card.append(tag('h3','','黄金持有量前 15 名'),note,list,info);
    for (const row of rows) {
      const b=button(null,'rv-bar '+tone(row.diff),()=>select(row.code,true));
      b.setAttribute('aria-label',details(row)+'　持有量 '+fmt(row.tonnes,2)+' 吨，查看历史');
      const track=tag('span','rv-track'),fill=tag('span','rv-fill');
      fill.style.width=(100*row.tonnes/rows[0].tonnes)+'%';
      track.append(fill);
      b.append(tag('span','',row.name),track,tag('span','',fmt(row.tonnes)));
      b.onpointerenter=b.onfocus=()=>{info.textContent=details(row);};
      b.onpointerleave=b.onblur=()=>{info.textContent=details(selected);};
      list.append(b);
      controls.push([b,row.code]);
    }
    return {card, show(row){selected=row; info.textContent=details(row);}};
  }

  function table(rows, select, controls) {
    const card=tag('section','rv-card rv-detail');
    const scroll=tag('div','rv-scroll'), grid=tag('table'), head=tag('thead'), header=tag('tr'), body=tag('tbody');
    card.append(tag('h3','','前 15 名明细'),tag('div','rv-sub','各行使用各自的报告月份。点击名称查看历史持有量。'),scroll);
    scroll.tabIndex=0;
    scroll.setAttribute('aria-label','黄金储备明细，可横向滚动');
    scroll.append(grid);
    grid.append(head,body);
    head.append(header);
    for (const s of ['排名 · 国家或机构','报告月','持有量（吨）','环比（吨）','连续增减','黄金市值（亿美元）','占储备比']) {
      header.append(tag('th','',s));
    }
    rows.forEach((r,i)=>{
      const tr=tag('tr'), name=tag('td'), b=button(r.name,'rv-link',()=>select(r.code,true));
      name.append(tag('span','rv-rank',i+1),b);
      if (['TWN','UZB'].includes(r.code)) name.append(tag('span','rv-est','估算'));
      const streak=r.streak>1 ? (r.diff>0?'增持 ':'减持 ')+r.streak+' 个月' : '—';
      tr.append(name,tag('td','',r.month),tag('td','',fmt(r.tonnes,2)),
        tag('td',tone(r.diff),r.diff===0?'持平':signed(r.diff,2)),tag('td',tone(r.diff),streak),
        tag('td','',fmt(r.value_usd/1e8)),tag('td','',fmt(r.share,2)+'%'));
      body.append(tr);
      controls.push([b,r.code]);
    });
    return card;
  }

  function historyCard(rows, select, controls) {
    const id='rv-fill-'+(++sequence);
    const card=tag('section','rv-card rv-history'), title=tag('h3'), buttons=tag('div','rv-choices');
    const periods=tag('div','rv-choices rv-periods'), readout=tag('div','rv-readout'), panel=tag('div','rv-panel');
    const box=tag('div','rv-plot'), empty=tag('p','rv-empty'), slider=tag('input','rv-slide'), dates=tag('div','rv-dates');
    const range=tag('div','rv-range');
    slider.type='range';
    slider.min=0;
    slider.step=1;
    slider.setAttribute('aria-label','平移历史月份区间');
    range.append(dates,slider);
    const help=tag('div','rv-sub','滚轮缩放，拖动平移。悬停、轻触或按方向键查看每月读数。');
    panel.append(readout,box,range,help);
    const heading=tag('div','rv-chart-head');
    heading.append(title,periods);
    card.append(heading,buttons,panel,empty);
    for (const r of rows) {
      const b=button(r.name,'',()=>select(r.code));
      buttons.append(b);
      controls.push([b,r.code]);
    }
    const presets=new Map();
    let data=[], start=0, count=0, cursor=0, drag=null;
    let marker,guide;
    for (const [months,label] of [[12,'1 年'],[36,'3 年'],[60,'5 年'],[0,'全部']]) {
      const b=button(label,'',()=>setWindow(data.length-(months||data.length),months||data.length));
      periods.append(b);
      presets.set(months,b);
    }
    box.tabIndex=0;
    box.setAttribute('role','slider');
    box.setAttribute('aria-label','每月黄金持有量');
    const fraction=e=>{
      const rect=box.getBoundingClientRect();
      return clamp((e.clientX-rect.left)/rect.width,0,1);
    };
    function inspect(index) {
      cursor=clamp(index,start,start+count-1);
      const row=data[cursor];
      const x=(cursor-start)*100/(count-1);
      guide.style.left=marker.style.left=x+'%';
      marker.hidden=!valid(row.value);
      if (!marker.hidden) marker.style.top=boxY(row.value)+'%';
      const text=valid(row.value) ? fmt(row.value)+' 吨' : '当月缺数';
      const change=valid(row.delta) ? '较上月 '+signed(row.delta)+' 吨' : '环比 —';
      readout.replaceChildren(tag('span','',row.month),tag('strong','',text),tag('span',tone(row.delta),change));
      box.setAttribute('aria-valuenow',cursor);
      box.setAttribute('aria-valuetext',row.month+'，'+text+'，'+change);
    }
    let lo, hi;
    const boxY=value=>100*(hi-value)/(hi-lo);
    function setWindow(offset,length) {
      if (!data.length) return;
      count=clamp(length,Math.min(6,data.length),data.length);
      start=clamp(offset,0,data.length-count);
      const end=start+count-1;
      slider.max=data.length-count;
      slider.value=start;
      slider.disabled=count===data.length;
      slider.setAttribute('aria-valuetext',data[start].month+' 至 '+data[end].month);
      dates.replaceChildren(tag('span','',data[start].month),tag('span','',data[end].month));
      for (const [n,b] of presets) {
        b.disabled=n>data.length;
        b.setAttribute('aria-pressed',count===(n||data.length)&&end===data.length-1);
      }
      box.setAttribute('aria-valuemin',start);
      box.setAttribute('aria-valuemax',end);
      box.replaceChildren();
      const values=data.slice(start,end+1).map(r=>r.value).filter(valid);
      const min=values.length?Math.min(...values):0, max=values.length?Math.max(...values):1;
      const bound=Math.max(.25,(max-min)*.10);
      lo=Math.max(0,min-bound);
      hi=max+bound;
      for (let i=0;i<=4;i++) {
        const line=tag('span','rv-grid');
        line.style.top=(i*25)+'%';
        line.append(tag('span','',fmt(hi-(hi-lo)*i/4,hi-lo<2?2:hi-lo<20?1:0)));
        box.append(line);
      }
      const svg=graphic(box,'svg',{viewBox:'0 0 1000 215',preserveAspectRatio:'none','aria-hidden':true});
      const gradient=graphic(graphic(svg,'defs',{}),'linearGradient',{id,x1:0,y1:0,x2:0,y2:1});
      graphic(gradient,'stop',{offset:0,'stop-color':'#f69a22','stop-opacity':.28});
      graphic(gradient,'stop',{offset:1,'stop-color':'#f69a22','stop-opacity':.01});
      let path=[], first=0,last=0;
      const flush=()=>{
        if (!path.length) return;
        const d=path.join(' ');
        graphic(svg,'path',{d:d+' L'+last+' 215 L'+first+' 215 Z',fill:'url(#'+id+')'});
        graphic(svg,'path',{d,fill:'none',stroke:'#ed7917','stroke-width':2,'vector-effect':'non-scaling-stroke'});
        path=[];
      };
      for (let i=start;i<=end;i++) {
        if (!valid(data[i].value)) {flush();continue;}
        last=((i-start)*1000/(count-1)).toFixed(2);
        if (!path.length) first=last;
        path.push((path.length?'L':'M')+last+' '+(boxY(data[i].value)*2.15).toFixed(2));
      }
      flush();
      guide=tag('span','rv-guide');
      marker=tag('span','rv-marker');
      box.append(guide,marker);
      inspect(end);
    }

    slider.oninput=()=>setWindow(Number(slider.value),count);
    box.onwheel=e=>{
      if (!data.length || e.ctrlKey) return;
      const next=clamp(count+Math.sign(e.deltaY)*Math.ceil(count/5),6,data.length);
      if (next===count) return;
      e.preventDefault();
      setWindow(start+Math.round(fraction(e)*(count-next)),next);
    };
    box.onpointerdown=e=>{
      if (!data.length || e.button!==0) return;
      box.setPointerCapture(e.pointerId);
      drag={x:fraction(e),start};
      inspect(start+Math.round(drag.x*(count-1)));
    };
    box.onpointermove=e=>{
      if (!data.length) return;
      const x=fraction(e);
      if (drag && count<data.length) setWindow(drag.start+Math.round((drag.x-x)*(count-1)),count);
      inspect(start+Math.round(x*(count-1)));
    };
    box.onpointerup=box.onpointercancel=box.onlostpointercapture=()=>{drag=null;};
    box.onkeydown=e=>{
      const steps={ArrowLeft:cursor-1,ArrowRight:cursor+1,Home:start,End:start+count-1};
      if (Object.hasOwn(steps,e.key)) {e.preventDefault();inspect(steps[e.key]);}
    };
    return {card, show(row,points) {
      data=calendar(points);
      drag=null;
      const ready=data.length>1;
      title.textContent=row.name+' · 历史持有量';
      empty.hidden=ready;
      periods.hidden=panel.hidden=!ready;
      if (ready) setWindow(data.length-36,36);
      else {
        box.replaceChildren();
        empty.textContent=row.name+'的快照仅提供估算值，缺少可核实的月度持有量。'+row.month+' 估算为 '+fmt(row.tonnes,2)+' 吨。';
      }
    }};
  }

  window.renderReserves = (root,data,metals) => {
    if (!root) return;
    const previous=views.get(root);
    if (!data?.bars?.length || !data.hist?.CHN?.length) {
      const strip=tag('div','rv-card rv-local');
      china(strip,metals);
      root.replaceChildren(strip,tag('p','rv-sub','全球黄金储备快照暂不可用。'));
      views.delete(root);
      return;
    }
    if (previous && previous.board.parentNode===root && (previous.source===data ||
        JSON.stringify(previous.source)===JSON.stringify(data))) {
      china(previous.strip,metals);
      return;
    }
    const board=tag('div','rv-board'), strip=tag('div','rv-card rv-local'), header=tag('div','rv-head');
    const rows=data.bars, controls=[], view={board,strip,source:data};
    header.append(tag('h2','','央行黄金储备监测'),tag('span','rv-sub','月度统计 · 各国报告通常滞后约两个月'));
    const snapshot=tag('div','rv-head');
    const months=rows.map(r=>r.month).sort();
    snapshot.append(tag('b','','全球快照 · '+data.latest_month),
      tag('span','rv-sub','各行报告期从 '+months[0]+' 到 '+months.at(-1)+'，非同月排名。'));
    function select(code,scroll) {
      const selected=rows.find(r=>r.code===code);
      view.selected=code;
      for (const [b,key] of controls) b.setAttribute('aria-pressed',key===code);
      rank.show(selected);
      chart.show(selected,data.hist[code]);
      if (scroll && (chart.card.getBoundingClientRect().top<100 || chart.card.getBoundingClientRect().top>innerHeight*.6)) {
        chart.card.scrollIntoView({block:'start'});
      }
    }
    const rank=ranking(rows,select,controls),chart=historyCard(rows,select,controls);
    const pair=tag('div','rv-pair');
    pair.append(rank.card,chart.card);
    const notes=tag('div','rv-sub rv-foot');
    notes.append(tag('p','','全球数据来自《央行黄金储备监测》快照，原页标注来源为 IMF IRFCL / IL。报告国净变动沿用原页汇总，覆盖范围不限于榜单，不能代表所有国家。各国市值按报告期估值，黄金占比为黄金市值除以含黄金的官方总储备。'),
      tag('p','','乌兹别克斯坦和中国台湾的持有量由参考页按官方估值折算，原页历史序列均为零，暂不绘图。中国数据库读数按每万金衡盎司 0.311034768 吨换算，仅展示相邻月份的变化，不改写全球快照。'));
    board.append(header,strip,snapshot,highlights(data),pair,table(rows,select,controls),notes);
    root.replaceChildren(board);
    china(strip,metals);
    select(rows.some(r=>r.code===previous?.selected)?previous.selected:'CHN');
    views.set(root,view);
  };
})();
