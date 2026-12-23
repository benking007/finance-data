'use strict';

// Source dates and assumptions belong to the dividend snapshot, not the outer dashboard.
(() => {
  const channels = {A:'A 股', H:'港股通', Q:'QDII', F:'联接 QDII'};
  const defaults = {connect:20, qdii:10, amount:10000};
  const valid = Number.isFinite;
  const pct = (v, sign=false) => valid(v) ? (sign && v>0 ? '+' : '')+v.toFixed(2)+'%' : '—';
  const money = (v, amount) => valid(v) ? '约 '+Math.round(v*amount/100).toLocaleString('zh-CN')+' 元' : '—';
  const esc = text => String(text??'').replace(/[&<>"']/g, c =>
    ({'&':'&amp;', '<':'&lt;', '>':'&gt;', '"':'&quot;', "'":'&#39;'}[c]));
  const valuation = v => !valid(v)?'暂无':v<20?'偏贵':v<80?'适中':'偏低';
  const level = v => !valid(v)?'暂无':v>=.6?'优秀':v>=.4?'良好':v>=.2?'一般':'较低';
  const isQ = f => f.channel==='Q' || f.channel==='F';
  const options = {
    index:[['after','估算到手股息率'],['gross','税前股息率'],['percentile','股息率分位'],['calmar','卡玛比率']],
    fund:[['after','估算到手股息率'],['annual','近五年年化'],['fee','一年费用'],['size','基金规模']],
    region:[['','全部'],['A股','A 股'],['港股','港股'],['沪港深','沪港深'],['Q','有 QDII']],
    channel:[['','全部渠道'],['A','A 股'],['H','港股通'],['Q','QDII 及联接']],
    venue:[['','场内和场外'],['on','场内 ETF'],['off','场外基金']],
    months:[[3,'3 个月'],[6,'半年'],[12,'1 年'],[36,'3 年']],
  };
  const columns = {
    index:[['gross','税前股息率'],['cost','税费合计'],['after','估算到手'],['percentile','五年分位'],['annual','五年年化'],['calmar','卡玛比率']],
    fund:[['gross','税前股息率'],['net','扣税后'],['fee','一年费用'],['after','估算到手'],['size','基金规模'],['annual','五年年化']],
  };

  function rank(rows, key, ascending=false) {
    return [...rows].sort((a,b)=>{
      // Missing observations stay at the end in both directions.
      if (!valid(a[key]) || !valid(b[key])) return Number(valid(b[key]))-Number(valid(a[key]));
      const delta = a[key]-b[key] || (key==='calmar' ? a.annual-b.annual : 0);
      return ascending ? delta : -delta;
    });
  }

  function calculate(data, {connect,qdii}=defaults) {
    const indices = data.indices.map((r,id)=>({...r,id,
      region:r.market==='港股'?'港股':r.hkWeight>0?'沪港深':'A股',
      percentile:r.shortHistory?null:r.percentile, funds:[]}));
    const funds = data.funds.map((f,id)=>{
      const idx=indices[f.index], gross=idx.gross;
      const rate=f.channel==='H' ? connect : isQ(f) ? qdii : 0;
      const net=valid(gross) ? gross*(1-rate*idx.hkWeight/10000) : null;
      const after=valid(net) && valid(f.fee) ? net-f.fee : null;
      const fund={...f,id,gross,rate,net,after,indexName:idx.name,chargeCheck:idx.hkWeight>0 && f.channel==='A'};
      idx.funds.push(fund);
      return fund;
    });
    for (const idx of indices) {
      idx.funds=rank(idx.funds,'after');
      idx.best=idx.funds.find(f=>valid(f.after));
      idx.after=idx.best?.after ?? null;
      idx.cost=idx.best ? idx.gross-idx.after : null;
    }
    return {indices, funds};
  }

  function filtered(model, state) {
    const {tab,query,region,channel,venue,large,restrict}=state;
    const key=query.trim().toLowerCase();
    const matches=r=>[r.name,r.code,r.indexName,r.style].some(x=>x && x.toLowerCase().includes(key));
    if (tab==='index') return model.indices.filter(r=>
      (!region || (region==='Q' ? r.funds.some(isQ) : r.region===region)) &&
      (!key || matches(r) || r.funds.some(matches)));
    return model.funds.filter(f=>(restrict===null || restrict===f.index) &&
      (!channel || (channel==='Q' ? isQ(f) : f.channel===channel)) &&
      (!venue || (venue==='on')===Boolean(f.etf)) && (!large || f.size>=1) && (!key || matches(f)));
  }

  const note = text => `<small>${esc(text)}</small>`;
  const venueName = f => f.etf?'场内 ETF':f.unit?'场外 '+f.unit+' 类':'场外';
  const label = (item,key) => {
    switch (key) {
      case 'percentile': return valid(item.percentile)?item.percentile.toFixed(1):'—';
      case 'calmar': return valid(item.calmar)?item.calmar.toFixed(2):'—';
      case 'size': return valid(item.size)?item.size+' 亿':'—';
      case 'cost': return valid(item.cost)?item.cost.toFixed(2)+' 点':'—';
      default: return pct(item[key],key==='annual');
    }
  };

  function metric(r,key,amount) {
    const value=label(r,key);
    let extra='';
    if (key==='after') extra=valid(r.after)?money(r.after,amount):r.funds?.length===0?'暂无跟踪基金':'缺股息率';
    if (key==='percentile') extra=r.shortHistory?'不足 5 年':valuation(r.percentile);
    if (key==='annual') extra=valid(r.drawdown)?'回撤 '+pct(r.drawdown):'历史不足';
    if (key==='calmar') extra=level(r.calmar);
    if (key==='cost' && r.best) extra='税 '+(r.gross-r.best.net).toFixed(2)+' + 费 '+r.best.fee.toFixed(2);
    if (key==='fee') extra=money(r.fee,amount);
    if (key==='net') extra=r.chargeCheck?'渠道待核':'税率假设 '+r.rate+'%';
    if (key==='gross' && valid(r.gross)) extra=money(r.gross,amount);
    if (key==='size') extra=r.year+' 年成立';
    return `<span class="dv-value">${esc(value)}</span>${note(extra)}`;
  }

  function choices(field, values, selected) {
    return values.map(([v,name])=>`<button type="button" data-dv-set="${field}" data-value="${v}"
      aria-pressed="${v===selected}">${name}</button>`).join('');
  }

  function taxLine(r,f,amount) {
    if (!r.funds.length) return '<p>参考页未列出跟踪该指数的基金，无法估算扣费后的股息率。</p>';
    if (!valid(f?.after)) return '<p>参考页未给出该指数的税前股息率，暂不估算。</p>';
    return `<p>税前 ${pct(r.gross)} − 预估税负 ${(r.gross-f.net).toFixed(2)} 个百分点 − 费用 ${f.fee.toFixed(2)} 个百分点
      = <strong>${pct(f.after)}</strong>。按 ${amount.toLocaleString('zh-CN')} 元折算，${money(f.after,amount)}。</p>
      <p>港股权重 ${esc(r.hkWeight)}% · ${channels[f.channel]} · 港股股息税率假设 ${f.rate}%</p>
      ${f.chargeCheck?'<p class="dv-alert">参考页标为 A 股渠道，但指数含港股。此处沿用原页零税率假设，适用渠道及税负待核。</p>':''}`;
  }

  function detail(row, model, state) {
    const index=state.tab==='index', r=index?row:model.indices[row.index], f=index?r.best:row;
    const unit=state.tax.amount;
    const [limit,type]=r.shareClass;
    const cost=type==='always_c'?'参考页在各期限均将 C 类费用列为较低。':
      limit>0 ? `参考页估算 A、C 类费用在约 ${esc(limit)} 个月时持平。按所选期限，${state.months===limit?'两类费用接近':(state.months<limit?'C':'A')+' 类费用较低'}。`:'';
    const p=r.percentile;
    return `<div class="dv-detail">
      <div class="dv-summary">${columns[state.tab].map(([k,h])=>`<span>${h}<b>${esc(label(row,k))}</b></span>`).join('')}</div>
      <div class="dv-cols">
        <div>
          <h4>${index?'指数对应的基金':'跟踪 '+esc(r.name)}</h4>
          ${index && f?`<p>按估算值最高的 ${esc(f.code)} ${esc(f.name)} 计算。</p>`:''}
          ${taxLine(r,f,unit)}
          <p>${valid(row.annual)?`近五年年化 ${pct(row.annual,true)}，最大回撤 ${pct(row.drawdown)}。${unit.toLocaleString('zh-CN')} 元按该年化收益复利五年，期末约 ${Math.round(unit*(1+row.annual/100)**5).toLocaleString('zh-CN')} 元。`:'暂无完整的五年业绩。'}</p>
          ${index && cost?`<div class="dv-hold"><h4>比较 A、C 类费用</h4><div class="dv-buttons">${choices('months',options.months,state.months)}</div>
            <p>${cost} 此处只比较收费方式，榜单仍按一年费用估算。</p></div>`:''}
        </div>
        <div>
          <h4>${esc(r.name)} · 近五年股息率分位</h4>
          ${valid(p)?`<div class="dv-meter"><i style="left:${p}%"></i></div>
            <p>第 ${p.toFixed(1)} 百分位 · 按参考页分档，估值${valuation(p)}。</p>`:'<p>历史不足，暂不判断估值。</p>'}
          ${r.industries.map(([name,w])=>`<div class="dv-sector"><span>${esc(name)}</span><span><i style="width:${valid(w)?w:0}%"></i></span>${esc(w)}%</div>`).join('')}
          ${r.holdings.length?`<p>代表成分股　${esc([...new Set(r.holdings)].join('、'))}</p>`:''}
          ${index?`<h4>估算到手股息率前 3 只</h4>
            ${r.funds.filter(x=>valid(x.after)).slice(0,3).map(x=>`<div class="dv-fund"><span>${esc(x.code)} ${esc(x.name)}${note(venueName(x)+' · '+channels[x.channel]+' · 费用 '+pct(x.fee))}</span><b>${pct(x.after)}</b></div>`).join('')||'<p>暂无可比较的基金。</p>'}
            ${r.funds.length?`<button type="button" class="dv-link" data-dv-go="${r.id}">查看该指数全部 ${r.funds.length} 只基金 →</button>`:''}`:
            `<button type="button" class="dv-link" data-dv-back="${r.id}">← 查看跟踪指数</button>`}
        </div>
      </div>
    </div>`;
  }

  function ranking(rows,model,state) {
    const {tab,sort,asc,selected,tax,limit}=state;
    const index=tab==='index', current=sort[tab];
    const headers=columns[tab].map(([key,title])=>{
      const active=current===key;
      return `<button type="button" data-dv-sort="${key}" class="${active?'dv-active':''}">
        ${title} ${active?(asc[tab]?'↑':'↓'):'⇅'}</button>`;
    });
    const listed=index?rows:rows.slice(0,limit);
    const body=listed.map((r,i)=>{
      const open=selected===r.id;
      const meta=index?`${r.region} · ${r.style} · ${r.funds.length} 只基金`:
        `${r.code} · ${venueName(r)} · ${channels[r.channel]}`;
      const warning=index?r.best?.chargeCheck:r.chargeCheck;
      return `<div class="dv-entry">
        <button type="button" class="dv-grid dv-row" data-dv-row="${r.id}" aria-expanded="${open}">
          <span class="dv-rank">${i+1}</span>
          <span class="dv-name">${esc(r.name)}${note(meta)}${index?'':note(r.indexName)}${warning?'<small class="dv-alert">渠道待核</small>':''}</span>
          ${columns[tab].map(([k])=>`<span class="${current===k?'dv-active':''}">${metric(r,k,tax.amount)}</span>`).join('')}
          <span aria-hidden="true" class="dv-chevron">${open?'−':'＋'}</span>
        </button>
        ${open?detail(r,model,state):''}
      </div>`;
    }).join('');
    const more=rows.length-listed.length;
    return `<div class="dv-grid dv-head"><span>#</span><span>${index?'指数':'基金'} · 点击展开详情</span>${headers.join('')}<span></span></div>
      ${body||'<p class="dv-empty">没有符合条件的记录。请更换搜索词或筛选条件。</p>'}
      ${more?`<button type="button" class="dv-more" data-dv-more>再显示 ${Math.min(more,30)} 只 · 剩余 ${more} 只</button>`:''}`;
  }

  function overview(model,state) {
    const first=rank(model.indices,'after')[0], growth=rank(model.funds,'annual')[0];
    const mix=['偏贵','适中','偏低','暂无'].map(name=>({
      name,n:model.indices.filter(r=>valuation(r.percentile)===name).length}));
    return `<div>
        <span>指数 · 估算股息率最高</span>
        <strong>${pct(first.after)}</strong>${esc(first.name)}
        ${note(first.best?first.best.code+' · '+money(first.after,state.tax.amount):'缺少可比数据')}
      </div><div>
        <span>基金 · 五年年化最高</span>
        <strong>${pct(growth.annual,true)}</strong>${esc(growth.name)}
        ${note(growth.code+' · 最大回撤 '+pct(growth.drawdown))}
      </div><div>
        <span>估值分布 · 全部指数</span>
        <div class="dv-mix">${mix.map(x=>`<i style="width:${100*x.n/model.indices.length}%"></i>`).join('')}</div>
        <div class="dv-legend">${mix.map(x=>`<span>${x.name} ${x.n}</span>`).join('')}</div>
        ${note('与各指数自身近五年的股息率比较')}
      </div>`;
  }

  function scatter(indices) {
    const items=indices.filter(r=>valid(r.annual) && valid(r.drawdown));
    const label=r=>r.name+' · 年化 '+pct(r.annual,true)+' · 最大回撤 '+pct(r.drawdown);
    const code=items.map(r=>`<button type="button" data-dv-back="${r.id}" data-dv-dot
      style="left:${Math.abs(r.drawdown)/45*100}%;bottom:${(r.annual+6)/18*100}%"
      class="${r.region==='A股'?'':'dv-hk'}" aria-label="${esc(label(r))}"></button>`).join('');
    return `<summary>近五年收益与回撤 · ${items.length} 个指数</summary>
      <div class="dv-axis">年化收益率 <span>● A 股</span><span>● 港股或沪港深</span></div>
      <div class="dv-scatter">
        ${[-5,0,5,10].map(y=>`<span class="dv-y" style="bottom:${(y+6)/18*100}%"><i>${y}%</i></span>`).join('')}
        ${[0,10,20,30,40].map(x=>`<span class="dv-x" style="left:${x/45*100}%"><i>${-x}%</i></span>`).join('')}
        ${code}
      </div>
      <p>最大回撤 · 越靠右，回撤越深</p>
      <div class="dv-readout" aria-live="polite">悬停或聚焦查看数值，点选圆点查看指数详情。</div>`;
  }

  // Never carry a missing rate or percentile forward from the archive.
  function withRates(reference,batch) {
    if (!batch) return reference;
    return {...reference,yieldDate:batch.asOf,indices:reference.indices.map(r=>{
      const {gross,percentile}=batch.indices[r.name];
      return {...r,gross,percentile,shortHistory:percentile===null};
    })};
  }

  function mount(root,reference) {
    const state={
      tab:'index',selected:null,region:'',channel:'',venue:'',large:false,months:12,restrict:null,
      tax:{...defaults},limit:30,query:'',sort:{index:'after',fund:'after'},asc:{index:false,fund:false},
    };
    let data=reference, model=calculate(data), current={}, archive=false, signature;
    root.innerHTML=`<section class="dv-panel" aria-label="红利股息率排行榜">
      <div class="dv-title"><h2>红利股息率排行榜</h2>
        <span class="dv-dates"></span></div>
      <div class="dv-source"></div>
      <div class="dv-overview"></div>
      <div class="dv-board">
        <div class="dv-tabs" role="group" aria-label="红利排行范围">
          <button type="button" data-dv-set="tab" data-value="index">按指数看 <span>${model.indices.length} 个</span></button>
          <button type="button" data-dv-set="tab" data-value="fund">按基金看 <span>${model.funds.length} 只</span></button>
        </div>
        <div class="dv-tools">
          <div class="dv-line"><div class="dv-buttons dv-sorts"></div>
          <input class="dv-search" type="search" aria-label="搜索指数、基金或代码" placeholder="搜指数、基金或代码"></div>
          <div class="dv-buttons dv-filters"></div>
          <div class="dv-line"><span class="dv-count" role="status"></span>
            <div class="dv-jumps"><button type="button" class="dv-link" data-dv-chart>查看收益回撤图</button>
              <button type="button" class="dv-link" data-dv-reset>清除筛选</button></div></div>
          <details class="dv-assumptions">
            <summary></summary>
            <form class="dv-form">
              <label>港股通税率假设(%) <input type="number" name="connect" value="20" min="0" max="100" step="0.01" required></label>
              <label>QDII 税率假设(%) <input type="number" name="qdii" value="10" min="0" max="100" step="0.01" required></label>
              <label>折算本金(元) <input type="number" name="amount" value="10000" min="1" max="1000000000" required></label>
              <button type="button" data-dv-default>恢复默认</button>
              <button type="submit">重新计算</button>
            </form>
            <p>估算到手股息率 = 税前股息率 ×（1 − 港股权重 × 假设税率）− 一年费用率。指数取跟踪基金中估算值最高的一只。计算按未舍入值排序，显示值保留两位小数。</p>
            <p>参考页假设 A 股持股超一年、按零税率估算，港股通按 20%、QDII 及其联接基金按 10%。沪港深指数港股权重按前十大持仓估算。华证沪深港红利50 的港股权重为 44%，原页却按 A 股渠道计算，需另行核对。</p>
            <p>一年费用沿用参考页数据，计入申购费（一折）、赎回费、管理费、托管费及销售服务费。实际税费因产品及持有条件而异。修改假设仅影响当前页面。</p>
          </details>
          <p class="dv-hint">榜单按一年期税费假设测算，基金实际派发的现金红利可能不同。</p>
        </div>
        <div class="dv-list"></div>
      </div>
      <details class="dv-chart">${scatter(model.indices)}</details>
      <details class="dv-method">
        <summary>数据来源与计算口径</summary>
        <p>参考数据来自 ${esc(data.snapshotDate)} 《红利擂台 · 股息率排行榜（改版）》快照。按原页说明，股息率和分位主要来自 iFinD，4 个标普或富时指数由 Wind 补充。各份额类别按基金代码分别计数。更新批次只替换税前股息率和五年分位。</p>
        <p>股息率分位低于 20 时标为「偏贵」，达到 80 时标为「偏低」，其余为「适中」。分位只能反映自身历史位置。股息率历史不足五年不作分档，缺失指标始终排在末尾。</p>
        <p>指数五年业绩取参考页中跟踪历史最长的基金测算值，含分红再投并已扣费。最大回撤为区间内从峰值到其后低点的最大跌幅。卡玛比率为年化收益率除以最大回撤的绝对值，分档界限为 0.2、0.4 和 0.6。</p>
        <p>历史业绩不能预测未来表现。申购限制、销售折扣及税费以产品实际条款为准。</p>
      </details>
    </section>`;
    const $=name=>root.querySelector('.dv-'+name);
    const tabs=$('tabs'), search=$('search'), list=$('list');
    function paintRows() {
      const {tab,sort,asc}=state;
      const rows=rank(filtered(model,state),sort[tab],asc[tab]);
      const suffix=tab==='index'?' 个指数':' 只基金';
      $('count').textContent=`匹配 ${rows.length}${suffix} · ${rows.filter(r=>valid(r[sort[tab]])).length} 项可比较`;
      list.innerHTML=ranking(rows,model,state);
    }
    function paint() {
      const {tab,sort,region,channel,venue,large,restrict,tax}=state;
      $('overview').innerHTML=overview(model,state);
      tabs.querySelectorAll('button').forEach(b=>b.setAttribute('aria-pressed',String(b.dataset.value===tab)));
      search.value=state.query;
      const extra=columns[tab].filter(([k])=>!options[tab].some(([key])=>key===k));
      $('sorts').innerHTML=choices('sort',options[tab],sort[tab])+
        '<div class="dv-mobile-sorts">'+choices('sort',extra,sort[tab])+'</div>';
      $('filters').innerHTML=tab==='index'?choices('region',options.region,region):
        choices('channel',options.channel,channel)+'<i></i>'+choices('venue',options.venue,venue)+
        `<i></i><button type="button" aria-pressed="${large}" data-dv-large>规模 ≥ 1 亿元</button>`+
        (restrict!==null?`<button type="button" data-dv-clear aria-pressed="true">${esc(model.indices[restrict].name)} ×</button>`:'');
      $('assumptions').querySelector('summary').textContent=
        `调整假设 · 港股通 ${tax.connect}% · QDII ${tax.qdii}% · ${tax.amount.toLocaleString('zh-CN')} 元`;
      paintRows();
    }
    const reset=()=>Object.assign(state,{query:'',large:false,channel:'',venue:'',region:'',restrict:null,selected:null,limit:30});
    search.oninput=()=>{
      state.query=search.value;
      state.selected=null;
      state.limit=30;
      paintRows();
    };
    const form=$('form');
    form.onsubmit=e=>{
      e.preventDefault();
      if (!form.checkValidity()) return;
      state.tax=Object.fromEntries(Object.keys(defaults).map(k=>[k,form.elements.namedItem(k).valueAsNumber]));
      model=calculate(data,state.tax);
      paint();
    };
    const chart=$('chart');
    chart.onfocusin=chart.onpointerover=e=>{
      if (e.target.hasAttribute('data-dv-dot')) $('readout').textContent=e.target.getAttribute('aria-label');
    };
    const panel=$('panel');
    function showBatch() {
      const batch=!archive && current.dividend;
      data=withRates(reference,batch);
      model=calculate(data,state.tax);
      $('dates').textContent=(batch?batch.source:'参考快照')+' · 股息率与分位 '+data.yieldDate+' · 净值 '+data.navDate;
      const coverage=model.indices.filter(r=>valid(r.gross)).length;
      $('source').innerHTML=(current.exportWarning?'<p class="dv-alert">新一批股息率未通过核验，请以标注日期为准。</p>':'')+
        (batch?`<p>税前股息率覆盖 ${coverage} / ${model.indices.length} 个指数。费用、权重、规模和历史业绩沿用 ${esc(reference.snapshotDate)} 快照。</p>`:
          '<p>以下为历史快照，不代表当前股息率。</p>')+
        (current.dividend?`<button type="button" class="dv-link" data-dv-archive>${archive?'返回更新批次':'查看原始快照'}</button>`:'');
      paint();
    }
    panel.onclick=e=>{
      const button=e.target.closest('button');
      if (!button || !panel.contains(button) || button.type==='submit') return;
      const d=button.dataset, {sort,asc,tab}=state;
      let target;
      if (d.dvArchive!==undefined) {
        archive=!archive;
        showBatch();
        $('source').querySelector('button')?.focus({preventScroll:true});
        return;
      } else if (d.dvChart!==undefined) {
        chart.open=true;
        chart.querySelector('summary').scrollIntoView({block:'start'});
        chart.querySelector('summary').focus({preventScroll:true});
        return;
      } else if (d.dvRow!==undefined) {
        const id=Number(d.dvRow);
        state.selected=state.selected===id?null:id;
        target='[data-dv-row="'+id+'"]';
      } else if (d.dvGo!==undefined || d.dvBack!==undefined) {
        reset();
        if (d.dvGo!==undefined) {
          state.tab='fund';
          state.restrict=Number(d.dvGo);
          sort.fund='after';
          asc.fund=false;
          target='[data-value="fund"]';
        } else {
          state.tab='index';
          state.selected=Number(d.dvBack);
          target='[data-dv-row="'+state.selected+'"]';
        }
      } else if (d.dvSet==='months') {
        state.months=Number(d.value);
        target='[data-value="'+state.months+'"]';
      } else if (d.dvMore!==undefined) {
        state.limit+=30;
      } else if (d.dvDefault!==undefined) {
        form.reset();
        form.requestSubmit();
        return;
      } else {
        state.selected=null;
        state.limit=30;
        if (d.dvSort || d.dvSet==='sort') {
          const key=d.dvSort || d.value;
          asc[tab]=sort[tab]===key ? !asc[tab] : key==='fee' || key==='cost';
          sort[tab]=key;
        } else if (d.dvSet==='tab') {
          reset();
          state.tab=d.value;
        } else if (d.dvSet) state[d.dvSet]=d.value;
        else if (d.dvLarge!==undefined) state.large=!state.large;
        else if (d.dvClear!==undefined) state.restrict=null;
        else if (d.dvReset!==undefined) reset();
      }
      paint();
      if (target) {
        const selected=panel.querySelector(target);
        selected?.focus({preventScroll:true});
        if (selected && (d.dvBack!==undefined || d.dvGo!==undefined || d.dvRow!==undefined)) {
          selected.scrollIntoView({block:d.dvRow!==undefined?'nearest':'start'});
        }
      }
    };
    return {reference,update(next) {
      const key=JSON.stringify(next);
      if (signature===key) return;
      signature=key;
      current=next;
      if (!current.dividend) archive=false;
      showBatch();
    }};
  }

  const mounted=new WeakMap();
  function renderDividend(root,data,current={}) {
    if (!root || !data?.indices?.length || !data?.funds?.length) {
      if (root) {
        mounted.delete(root);
        root.textContent='暂无可用的红利指数和基金数据。';
      }
      return;
    }
    let view=mounted.get(root);
    if (view?.reference!==data || !root.querySelector('.dv-list')) {
      view=mount(root,data);
      mounted.set(root,view);
    }
    view.update(current);
  }
  if (typeof window!=='undefined') window.renderDividend=renderDividend;
  if (typeof module!=='undefined') module.exports={calculate,rank,filtered,ranking,scatter,renderDividend,withRates};
})();
