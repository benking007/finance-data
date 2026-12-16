'use strict';

(() => {
  const views=new WeakMap();
  const valid=Number.isFinite;
  const fmt=(n,d=2,u='')=>valid(n)?n.toLocaleString('zh-CN',{minimumFractionDigits:d,maximumFractionDigits:d})+u:'—';
  const pct=(x,n=2)=>fmt(x,n,'%');
  const ink=['','#ef7621','#ba8400','#559fdd','#536ae2'];
  const labels=['','前 5% 成交占比','近三年分位','全 A 成交额','上证指数收盘'];
  const limit=(x,low,high)=>Math.max(low,Math.min(high,x));

  function aggregate(data) {
    const shares=data.rows.map(r=>r[1]).filter(valid);
    const last=data.rows.at(-1);
    return {latest:last[1],rank:last[2],count:shares.length,low:Math.min(...shares),high:Math.max(...shares),
      mean:shares.reduce((s,x)=>s+x,0)/shares.length,threshold:data.threshold};
  }

  function windowStart(rows, years) {
    if (!years) return 0;
    const last=rows.at(-1)[0];
    const since=String(Number(last.slice(0,4))-years)+last.slice(4);
    return rows.findIndex(row=>row[0]>=since);
  }

  // A temporary fallback should follow the database again once it is ready.
  // Keep the archive pinned only when a reader explicitly selected it.
  function source(preference, current) {
    return preference!=='ref' && current?.rows?.length>=2 ? 'db' : 'ref';
  }

  function range(rows,key,extra=[]) {
    if (key===2) return [0,100];
    const values=rows.map(row=>row[key]).concat(extra).filter(valid);
    if (!values.length) return null;
    const lo=Math.min(...values), hi=Math.max(...values);
    if (key===3) return [0,Math.max(1,hi*1.1)];
    const pad=(hi-lo)*.12 || 1;
    return [Math.max(0,lo-pad),hi+pad];
  }

  function plot(canvas,rows,top,stats,shown) {
    const ctx=canvas.getContext('2d'), w=canvas.clientWidth,h=canvas.clientHeight;
    const pad=w<500?43:57, right=w-pad, first=14, bottom=h-26;
    const scale=Math.min(3,window.devicePixelRatio||1);
    canvas.width=Math.round(w*scale);
    canvas.height=Math.round(h*scale);
    ctx.scale(scale,scale);
    ctx.font=(w<500?'10':'11')+'px system-ui, sans-serif';
    ctx.lineJoin='round';
    const x=i=>pad+(right-pad)*i/Math.max(1,rows.length-1);
    const y=(limits,n)=>bottom-(bottom-first)*(n-limits[0])/(limits[1]-limits[0]);
    function rule(py,color,dash=[]) {
      ctx.beginPath();
      ctx.strokeStyle=color;
      ctx.lineWidth=1;
      ctx.setLineDash(dash);
      ctx.moveTo(pad,py);ctx.lineTo(right,py);ctx.stroke();
      ctx.setLineDash([]);
    }
    for (let i=0;i<=4;i++) rule(first+(bottom-first)*i/4,'#e9ecf1');
    const ticks=limit(Math.floor((right-pad)/94),1,rows.length-1);
    ctx.fillStyle='#747d8b';ctx.textAlign='center';
    for(let i=0;i<=ticks;i++) {
      const j=Math.round(i*(rows.length-1)/ticks);
      ctx.fillText(rows[j][0],x(j),h-5);
    }
    for (const k of top?[1,2]:[3,4]) {
      if (!shown[k]) continue;
      const axis=range(rows,k,k===1?[stats.mean,stats.threshold]:[]);
      if (!axis) continue;
      const left=k%2===1;
      ctx.textAlign=left?'right':'left';
      ctx.fillStyle='#707988';
      for(let i=0;i<=4;i++) {
        const v=axis[0]+(axis[1]-axis[0])*i/4;
        ctx.fillText(fmt(v,k===1?1:0,k<=2?'%':''),left?pad-6:right+6,y(axis,v)+4);
      }
      if (k===1) {
        rule(y(axis,stats.mean),'#949baa',[4,4]);
        if (valid(stats.threshold)) rule(y(axis,stats.threshold),'#dc3944',[6,4]);
      }
      if (k===3) {
        ctx.fillStyle='rgba(71,158,233,.50)';
        const bw=limit((right-pad)*.75/rows.length,.5,18);
        rows.forEach((r,i)=>{
          if (valid(r[k])) ctx.fillRect(x(i)-bw/2,y(axis,r[k]),bw,bottom-y(axis,r[k]));
        });
        continue;
      }
      ctx.strokeStyle=ink[k];ctx.lineWidth=k===2?1.2:1.7;
      ctx.setLineDash(k===2?[4,3]:[]);
      ctx.beginPath();
      let connected=false;
      rows.forEach((r,i)=>{
        if (!valid(r[k])) {connected=false;return;}
        if (connected) ctx.lineTo(x(i),y(axis,r[k]));
        else ctx.moveTo(x(i),y(axis,r[k]));
        connected=true;
      });
      ctx.stroke();
    }
    return {pad,width:right-pad};
  }

  function mount(root,title) {
    root.innerHTML=`<div class="ac-shell">
      <div class="ac-head">
        <h2>A 股拥挤度</h2>
        <div class="ac-choice" role="group" aria-label="拥挤度口径">
          <button type="button" data-ac-source="db">全 A · 数据库</button>
          <button type="button" data-ac-source="ref">剔除后 · 参考快照</button>
        </div>
      </div>
      <p class="ac-desc"></p>
      <div class="ac-kpis"></div>
      <div class="ac-panel">
        <div class="ac-head">
          <h3>成交集中度与市场走势</h3>
          <div class="ac-choice" role="group" aria-label="拥挤度区间">
            <button type="button" data-ac-years="1">近 1 年</button>
            <button type="button" data-ac-years="3">近 3 年</button>
            <button type="button" data-ac-years="5">近 5 年</button>
            <button type="button" data-ac-years="0">全部</button>
          </div>
        </div>
        <div class="ac-readout"></div>
        ${[0,1].map(i=>`<div class="ac-key">
          ${[i*2+1,i*2+2].map(k=>`<label style="--ink:${ink[k]}"><input type="checkbox" checked data-ac-line="${k}">${labels[k]}${k===3?'（亿元）':''} · ${k%2?'左':'右'}轴</label>`).join('')}
          ${i?'':'<span class="ac-limit"></span>'}
        </div>
        <div class="ac-plot" tabindex="0" role="slider" aria-label="${i?'全 A 成交额与上证收盘':'前 5% 成交额占比与分位'}，按左右方向键查阅">
          <canvas aria-hidden="true"></canvas><i></i>
        </div>`).join('')}
        <div class="ac-range">
          <span></span>
          <div class="ac-track">
            <i></i>
            <input type="range" aria-label="起始交易日" min="0">
            <input type="range" aria-label="结束交易日" min="0">
          </div>
          <span></span>
        </div>
        <p class="ac-note"></p>
      </div>
    </div>`;
    const $=selector=>root.querySelector(selector);
    const all=selector=>Array.from(root.querySelectorAll(selector));
    const plots=all('.ac-plot'), sliders=all('.ac-track input');
    let ref,db,choice='',preference='',data,stats,start=0,end=0,years=1,focus,geometry;
    const shown=[false,true,true,true,true];
    function inspect(i) {
      if (!geometry) return;
      focus=limit(i,start,end);
      const row=data.rows[focus];
      const values=[row[0],pct(row[1]),pct(row[2],1),fmt(row[3],1,' 亿'),fmt(row[4])];
      const summary=values.map((text,k)=>k===0?text:labels[k]+' '+text).join(' · ');
      const out=$('.ac-readout');
      out.replaceChildren();
      values.forEach((v,k)=>{
        if (k!==0 && !shown[k]) return;
        const node=document.createElement('span');
        if (k!==0) node.append(['','占比 ','分位 ','成交 ','上证 '][k]);
        const b=document.createElement('b');
        b.textContent=v;
        node.append(b);
        out.append(node);
      });
      for(const p of plots) {
        p.querySelector('i').style.left=(geometry.pad+geometry.width*(focus-start)/(end-start))+'px';
        p.setAttribute('aria-valuenow',String(focus));
        p.setAttribute('aria-valuetext',summary);
      }
    }

    function draw() {
      if (!data || !plots[0].clientWidth) return;
      const rows=data.rows.slice(start,end+1);
      plots.forEach((p,i)=>{
        geometry=plot(p.querySelector('canvas'),rows,i===0,stats,shown);
        p.setAttribute('aria-valuemin',String(start));
        p.setAttribute('aria-valuemax',String(end));
      });
      const n=data.rows.length-1;
      const handles=all('.ac-range span');
      sliders.forEach((slider,i)=>{
        const idx=i?end:start;
        slider.max=n;slider.value=idx;
        slider.setAttribute('aria-valuetext',data.rows[idx][0]);
        handles[i].textContent=data.rows[idx][0];
      });
      $('.ac-track i').style.left=100*start/n+'%';
      $('.ac-track i').style.right=100*(1-end/n)+'%';
      all('[data-ac-years]').forEach(b=>b.setAttribute('aria-pressed',String(+b.dataset.acYears===years)));
      inspect(focus??end);
    }

    function preset(value) {
      years=value;
      end=data.rows.length-1;
      start=Math.min(end-1,windowStart(data.rows,years));
      focus=end;
      draw();
    }

    function select(key) {
      choice=key;data=choice==='ref'?ref:db;
      stats=aggregate(data);
      const refMode=choice==='ref';
      all('[data-ac-source]').forEach(b=>{
        b.disabled=b.dataset.acSource==='db' && !db;
        b.setAttribute('aria-pressed',String(b.dataset.acSource===key));
      });
      title.textContent=(refMode?'快照 ':'全 A ')+data.asOf;
      const intro=refMode
        ? (db?'':'库中暂缺连续读数。')+'参考页剔除北交所、ST、次新和停牌股，未说明次新股上市天数。'
        : '全 A 口径与全球市场读数一致。沪深北成交额大于零的股票均纳入，前 5% 家数向上取整。';
      $('.ac-desc').textContent=intro+'成交额前 5% 的个股占比越高，交易越集中。两种口径独立展示。';
      const s=stats, high=valid(s.rank)&&s.rank>90;
      const box=(label,v,caption,alert=false)=>`<div${alert?' class="ac-hot"':''}><span>${label}</span><b>${v}</b><small>${caption}</small></div>`;
      $('.ac-kpis').innerHTML=box('最新成交占比',pct(s.latest),'警戒线 '+pct(s.threshold,1),high)+
        box('近三年分位',pct(s.rank,1),!valid(s.rank)?'连续样本不足':high?'超过 90% · 拥挤警戒':'超过 90% 提示警戒',high)+
        box('历史区间',pct(s.low)+' ~ '+pct(s.high),fmt(s.count,0)+' 个有效交易日')+
        box('长期均值',pct(s.mean),data.rows[0][0].slice(0,4)+' 年以来');
      $('.ac-limit').textContent='均值 '+pct(s.mean)+'　警戒 '+pct(s.threshold,1);
      const gaps=data.rows.filter(r=>!valid(r[1])).length;
      $('.ac-note').textContent='移动指针或触摸查看同日读数，拖动两端调整区间。'+
        (refMode?'快照沿用原页分位及警戒线。':'滚动分位按含当日的 750 个交易日计算。已知交易日缺值时，该窗口分位留空。')+
        '红色虚线为截至数据末日的近三年 90% 分位线，灰色虚线为全期均值。'+
        (gaps?'有 '+gaps+' 个交易日缺少成交占比。':'')+
        (!data.rows.some(r=>valid(r[3]))?'全 A 成交额暂不可用。':'')+
        (!data.rows.some(r=>valid(r[4]))?'上证指数收盘价暂不可用。':'');
      preset(years??1);
    }

    all('[data-ac-source]').forEach(b=>b.onclick=()=>{
      preference=b.dataset.acSource;
      select(preference);
    });
    all('[data-ac-years]').forEach(b=>b.onclick=()=>preset(+b.dataset.acYears));
    all('[data-ac-line]').forEach(b=>b.onchange=()=>{shown[+b.dataset.acLine]=b.checked;draw();});
    sliders.forEach((slider,i)=>slider.oninput=()=>{
      years=null;
      if (i) end=Math.max(start+1,+slider.value);
      else start=Math.min(end-1,+slider.value);
      focus=i?end:start;
      draw();
    });
    plots.forEach(p=>{
      p.onpointerdown=p.onpointermove=e=>{
        if (!geometry) return;
        const x=e.clientX-p.getBoundingClientRect().left-geometry.pad;
        inspect(start+Math.round(x/geometry.width*(end-start)));
      };
      p.onkeydown=e=>{
        const to={ArrowLeft:focus-1,ArrowRight:focus+1,Home:start,End:end}[e.key];
        if (valid(to)) {e.preventDefault();inspect(to);}
      };
    });
    if (typeof ResizeObserver!=='undefined') new ResizeObserver(draw).observe(plots[0]);
    return (archive,current)=>{
      const hadDatabase=!!db;
      ref=archive;
      db=current?.rows?.length>=2 ? current : null;
      const next=source(preference,db);
      if (hadDatabase===!!db && next===choice && (next==='ref' ? data===ref : JSON.stringify(data)===JSON.stringify(db))) {
        title.textContent=(next==='ref'?'快照 ':'全 A ')+data.asOf;
        all('[data-ac-source]')[0].disabled=!db;
        draw();
      } else select(next);
    };
  }
  if (typeof window!=='undefined') window.renderCrowding=(root,ref,current,title)=>{
    if (!views.has(root)) views.set(root,mount(root,title));
    views.get(root)(ref,current);
  };
  if (typeof module!=='undefined') module.exports={aggregate,windowStart,range,source};
})();
