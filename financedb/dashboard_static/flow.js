// Daily series and sector quotes have different dates, grants and refresh schedules.
(() => {
  'use strict';
  const $ = id => document.getElementById(id);
  const esc = s => String(s ?? '').replace(/[&<>"']/g, c => ({
    '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'
  })[c]);
  const valid = Number.isFinite;
  const number = (x, places = 2) => valid(x) ? x.toFixed(places) : '—';
  const pct = (x, places = 2) => valid(x) ? number(x, places) + '%' : '—';
  const signed = (x, unit) => valid(x) ? (x > 0 ? '+' : '') + number(x) + unit : '—';
  const sign = x => x > 0 ? 'up' : x < 0 ? 'down' : '';
  const note = text => `<div class="reading-warning">${esc(text)}</div>`;
  const pending = text => `<div class="card fund-empty">${esc(text || '数据同步中…')}</div>`;
  const states = {live:'盘中', partial:'部分板块缺失', lunch:'午间休市', close:'收盘快照', archived:'历史快照'};
  let panel = 'main', period = 'live', daily, live, active = false;
  const order = {rotation: 'excess_share', crowd: 'amount_share_pct'};
  const inflight = new Map(), errors = new Map();
  let poll, dailyPoll;
  function amount(x) {
    const n = Math.abs(x);
    return n >= 1e8 ? signed(x / 1e8, ' 亿') : n >= 1e4 ? signed(x / 1e4, ' 万') : signed(x, ' 元');
  }

  function ranking(rows, side, peak) {
    const out = side === 'out';
    const items = rows.map((x, i) => `<li>
      <span class="fund-rank">${i+1}</span>
      <div class="fund-name">${esc(x.name)} <span class="${sign(x.chg)}">${signed(x.chg, '%')}</span>
        <div class="fund-track"><i style="width:${Math.max(1, Math.abs(x.net) * 100 / peak)}%"></i></div>
      </div>
      <div class="fund-money"><b class="${sign(x.net)}">${amount(x.net)}</b>
        ${valid(x.pct) ? `<small>主力净占比 ${pct(x.pct)}</small>` : ''}</div>
    </li>`).join('');
    return `<div class="card fund-ranking ${out ? 'fund-out' : 'fund-in'}">
      <div class="fund-cap">${out ? '净流出' : '净流入'} <span>${rows.length ? 'TOP ' + rows.length : ''}</span></div>
      <ol>${items}</ol>${rows.length ? '' : '<div class="fund-empty">暂无符合条件的板块</div>'}</div>`;
  }

  function participation() {
    const root = $('fund-participation'), group = live?.participation;
    root.hidden = period !== 'live' || !group || errors.has('live');
    if (root.hidden) return;
    if (!group.items?.length) {
      root.innerHTML = note(group.reason);
      return;
    }
    const open = root.querySelector('details')?.open ?? (live.stale || live.placeholder);
    const rows = group.items.map(r => `<div><b>${esc(r.name)}</b><span>${pct(r.amountShare)}</span>
      <small>上涨 ${r.up} / ${r.count} 家</small></div>`).join('');
    root.innerHTML = `<details class="card" ${open ? 'open' : ''}><summary>
      申万一级 · 成交占比与上涨家数 <span>${esc(group.asOf)} · ${group.items.length} 个行业</span></summary>
      <p>按有效成分股成交额占比排序。上涨家数以有最新价和昨收的股票为分母，成交活跃不代表净流入。</p>
      <div class="fund-part-grid">${rows}</div></details>`;
  }

  function board() {
    participation();
    const realtime = period === 'live';
    const d = realtime ? live : period === 'tdx' ? daily?.tdx?.board : daily?.[period];
    const box = $('fund-board');
    const stamp = d?.range || d?.asOf;
    const helpOpen = box.querySelector('details')?.open;
    const old = realtime && (d?.stale || d?.state==='archived' || errors.has('live'));
    $('flow-date').textContent = stamp ? (realtime ? (old ? '历史快照' : states[d.state] || '快照') : '盘后') + ' · ' + d.asOf : '等待读数';
    if (!d || d.placeholder || !d.total) {
      const reason = d?.reason || (!realtime && daily?.reason) || (realtime && errors.has('live') ? '盘中主力资金暂不可用' : '');
      box.innerHTML = pending(reason || (realtime ? '正在读取盘中快照…' : '正在读取盘后数据…')) +
        (realtime && daily?.latest ? `<button type="button" data-open-close class="refresh-btn">查看 ${esc(daily.latest.asOf)} 盘后榜</button>` : '');
      return;
    }
    const stale = old;
    const tdx = d.source === '通达信';
    const warnings = [];
    if (stale) warnings.push('盘中数据未更新，以下为历史快照。请以标注日期为准。');
    if (d.missing) warnings.push(`有 ${d.missing} 个板块未进入本轮快照，仅展示已收到的样本。`);
    if (d.fallback) warnings.push('东财快照缺失或已过期，整榜切换到通达信。时间取同批板块行情，资金字段仅提供交易日。');
    const peak = Math.max(1, ...[...d.inflow, ...d.outflow].map(x => Math.abs(x.net)));
    const timeLabel = d.timeIsCollection ? '采集于' : d.range ? '' : '截至';
    const share = d.positive * 100 / d.total;
    const date = `${timeLabel} ${esc(stamp || '时间未核实')}${realtime ? '（北京）' : ''}`;
    const center = stale || d.missing ?
      `<div class="fund-muted">${stale ? '上次快照' : '样本未齐'}</div><b>${d.total} 个板块</b><small>${esc(d.asOf)}</small>` :
      `<div class="fund-ring" style="--share:${share}%"><div><b>${pct(share,1)}</b><small>净流入板块占比</small></div></div>
       <div class="fund-counts"><b class="up">${d.positive} 流入</b><b class="down">${d.negative} 流出</b></div>
       <small>共 ${d.total} 个 · ${d.total-d.positive-d.negative} 个持平</small>`;
    const sample = !stale && !d.missing && !tdx && valid(d.totalNet) ?
      `${d.totalTop ? '净流入与净流出各取前 ' + d.totalTop + ' 名' : '本期所列板块'}，样本合计 ${amount(d.totalNet)}。板块层级可能重叠，合计未对成分股去重。` : '';
    const validation = daily?.tdx;
    box.innerHTML = `<div class="fund-meta"><strong>${tdx ? '通达信' : '东财'} · ${d.total} 个行业板块</strong>
        <span>${realtime ? (stale ? '历史快照' : states[d.state]) + ' · ' : ''}${date}</span>
        <span>${realtime ? '每 60 秒检查 · 约 2 分钟采集一次' : period === 'month' ? '累计 ' + d.days + ' 个交易日' : '日线'}</span></div>
      ${warnings.length ? note(warnings.join(' ')) : ''}
      <div class="fund-columns">${ranking(d.outflow,'out',peak)}
        <div class="fund-center">${center}</div>${ranking(d.inflow,'in',peak)}</div>
      <details class="fund-help" ${helpOpen ? 'open' : ''}><summary>统计范围与数据来源</summary>
      <p>板块名称旁为区间涨跌幅，金额为行业股票的主力净流入。净流入板块占比按板块个数计算，和单个板块的主力净占比含义不同。${sample}</p>
      <p>${tdx ? '按已配置的通达信同层行业统计。缺少净占比时留空。' : '东财盘中快照与盘后数据分开统计。行业分类含不同层级，同一股票可能影响多个排名。'} ETF 份额变化请查看「ETF 申赎」。</p>
      ${validation?.asOf ? `<p>通达信盘后核对 · ${esc(validation.asOf)} · 主力净额有效 ${validation.valid} / ${validation.expected}。${esc(validation.reason || '')}</p>` : ''}</details>`;
  }

  function stat(label, value, caption) {
    return `<div><small>${esc(label)}</small><strong>${esc(value)}</strong><small>${esc(caption)}</small></div>`;
  }
  function tile(x, day, width) {
    if (!valid(x)) return `<td class="fund-tile missing" title="${esc(day)} 暂无数据">—</td>`;
    const delta = width ? (x-50)/50 : x/8;
    const value = width ? pct(x,0) : Math.abs(x)<0.05 ? '0.0' : (x>0?'+':'') + number(x,1);
    const color = delta >= 0 ? '211,54,62' : '4,141,91';
    return `<td class="fund-tile" style="background:rgba(${color},${0.04+0.30*Math.min(1,Math.abs(delta))})"
      title="${esc(day)} · ${width ? pct(x) : signed(x,' 个百分点')}">${value}</td>`;
  }
  function ranks(row, key) {
    const x = row[key+'_pct'], count = row[key+'_n'];
    return `<td><div class="fund-meter" title="${count} 个有效交易日">
      <div style="width:${x || 0}%"></div><span>${pct(x,1)}</span></div></td>`;
  }

  function rotation(crowd) {
    const box = $('fund-'+panel), data = daily?.rotation;
    $('flow-date').textContent = data?.asOf ? '行业数据 · '+data.asOf : '等待行业数据';
    if (!data?.items?.length) {
      box.innerHTML = pending(data?.reason || (daily ? '行业轮动尚未同步，主力资金与 ETF 可单独查看。' : '正在加载行业数据…'));
      return;
    }
    const {items, dates} = data;
    const field = order[panel];
    const by = key => [...items].sort((a,b) => (b[key] ?? -Infinity) - (a[key] ?? -Infinity) || a.code.localeCompare(b.code));
    const leader = by('excess_share')[0], hottest = by('amount_share_pct')[0];
    const active = items.reduce((s,r) => s+(r.active_count || 0),0);
    const breadth = items.filter(r => valid(r.above_ma20));
    const validRanks = items.filter(r => valid(r.amount_share_pct));
    const labels = crowd ?
      [['amount_share_pct','成交占比分位'],['turnover_rate_pct','换手分位'],['above_ma20','站上均线占比']] :
      [['excess_share','活跃股占比差'],['active_count','活跃股数'],['amount_share','成交占比']];
    const metrics = crowd ?
      stat('成交占比分位最高', validRanks.length ? hottest.name : '—', pct(hottest.amount_share_pct,1)) +
      stat('成交占比分位 ≥ 90%', validRanks.length ? validRanks.filter(r=>r.amount_share_pct>=90).length+' / '+validRanks.length : '—', '行业数 / 有效行业') +
      stat('过半个股站上 MA20', breadth.length ? breadth.filter(r=>r.above_ma20>50).length+' / '+breadth.length : '—', '行业数 / 有效行业') :
      stat('活跃股占比差最高',valid(leader.excess_share)?leader.name:'—',signed(leader.excess_share,' 个百分点')) +
      stat('行业集中度',number(data.hhi,4),active ? '活跃股 '+active+' 只' : '等待连续 5 日成交额') +
      stat('轮动速度',pct(data.speed),'活跃股分布变化');
    const buttons = labels.map(([key,name]) => `<button type="button" data-order="${key}" aria-pressed="${key===field}">${name} ↓</button>`).join('');
    const cols = crowd ? ['成交占比','历史分位','等权换手','历史分位','MA20 上方'] : ['活跃家数','活跃股占比','占比差 (百分点)','成交占比','上涨家数'];
    const lines = by(field).map(r => {
      const current = crowd ?
        `<td>${pct(r.amount_share)}</td>${ranks(r,'amount_share')}<td title="${r.turnover_count} 家有效">${pct(r.turnover_rate)}</td>${ranks(r,'turnover_rate')}
         <td title="${r.breadth_count} 家有效">${pct(r.above_ma20,1)}</td>` :
        `<td>${r.active_count ?? '—'}</td><td>${pct(r.active_share)}</td><td class="${sign(r.excess_share)}"><b>${signed(r.excess_share,'')}</b></td>
         <td>${pct(r.amount_share)}</td><td>${valid(r.advancers) && r.change_count ? r.advancers+' / '+r.change_count : '—'}</td>`;
      return `<tr><th scope="row" title="${esc(r.code)} · 在册 ${r.n_members} · 有成交 ${r.n_traded}">${esc(r.name)}</th>${current}
        ${(crowd?r.breadth:r.heat).map((x,i)=>tile(x,dates[i],crowd)).join('')}</tr>`;
    }).join('');
    const help = crowd ?
      `统计区间 ${esc(data.start)} 至 ${esc(data.asOf)}，最多近 3 年。每个行业与自身历史对比，分位为不高于当日的有效交易日占比，少于 244 日留空。换手率按有效股票等权计算。宽度按复权收盘价高于 20 日均线的股票占比计算。换手率和宽度各自要求有效样本达到该行业交易股票的 90%。` :
      '按最近 5 个交易日均有成交的股票计算日均成交额，排名前 5% 为活跃股。占比差是行业在活跃股中的家数占比减去在候选股中的家数占比。行业集中度为各行业活跃股占比的平方和，数值越大越集中。轮动速度为各行业活跃股占比单日变化绝对值之和的一半。上涨家数以可比涨跌幅的股票为分母。';
    const open = box.querySelector('details')?.open, left = box.querySelector('.fund-scroll')?.scrollLeft || 0;
    box.innerHTML = `<div class="fund-heading"><h2>申万一级 · ${crowd?'交易拥挤度与市场宽度':'行业轮动'}</h2>
        <span>${esc(data.asOf)} · ${items.length} 个行业 · 成交股归类覆盖 ${pct(data.coverage,1)}</span></div>
      ${data.notice?note(data.notice):''}
      ${crowd && validRanks.length<items.length ? note('历史分位至少需要 244 个有效交易日。样本不足的行业保留当日指标。') : ''}
      <div class="fund-stats card">${metrics}</div>
      <div class="fund-heading"><div class="fund-period" role="group" aria-label="排序方式">${buttons}</div>
        <span><button type="button" class="fund-jump" data-heat>查看热力图 →</button> 近 ${dates.length} 期 · ${crowd?'站上 MA20 的股票占比，红色高于 50%':'活跃股占比差，红色为正、绿色为负'}</span></div>
      <div class="fund-scroll card" tabindex="0" role="region" aria-label="行业数据，可横向滚动">
        <table><thead><tr><th scope="col">行业</th>${cols.map(x=>`<th scope="col">${x}</th>`).join('')}
        ${dates.map(day=>`<th scope="col">${esc(day.slice(5))}</th>`).join('')}</tr></thead><tbody>${lines}</tbody></table>
      </div><details class="fund-help" ${open?'open':''}><summary>指标算法与样本范围</summary>
      <p>${help}</p><p>使用交易日当时的行业成分。成交占比按已归类股票的成交额计算。交易活跃度无法单独判断主力买卖方向。</p></details>`;
    const grid = box.querySelector('.fund-scroll');
    grid.scrollLeft = left;
    grid.onscroll = () => {
      box.querySelector('[data-heat]').textContent = grid.scrollLeft > 0 ? '← 返回读数' : '查看热力图 →';
    };
  }

  function select(key) {
    period = key;
    document.querySelectorAll('[data-period]').forEach(b => b.setAttribute('aria-pressed', b.dataset.period === period));
  }
  function paint() {
    if (!active) return;
    const warn = $('fund-error');
    if (panel === 'crowding') {
      warn.hidden = true;
      return;
    }
    const error = errors.get(panel === 'main' && period === 'live' ? 'live' : 'daily');
    warn.textContent = error || '';
    warn.hidden = !error;
    if (panel === 'main') board();
    else if (panel === 'etf') {
      $('flow-date').textContent = daily?.etf?.asOf ? 'ETF 份额 · '+daily.etf.asOf : '等待 ETF 数据';
      window.renderFlowETF($('fund-etf'), daily?.etf);
    } else rotation(panel === 'crowd');
  }
  function choose(key) {
    panel = key;
    document.querySelectorAll('[data-fund]').forEach(b => {
      $('fund-' + b.dataset.fund).hidden = b.dataset.fund !== panel;
      b.setAttribute('aria-pressed', b.dataset.fund === panel);
    });
    window.studyPages?.active(panel==='crowding' ? panel : '');
    paint();
  }
  async function read(part) {
    if (!active || inflight.has(part)) return;
    const request = new AbortController();
    inflight.set(part, request);
    $('flow-refresh').disabled = true;
    const timeout = setTimeout(() => request.abort(), 18000);
    try {
      const response = await fetch('/api/flow?part='+part, {cache:'no-store',signal:request.signal});
      if (!response.ok) throw Error('unavailable');
      const value = await response.json();
      if (inflight.get(part)!==request) return;
      errors.delete(part);
      if (part === 'live') live = value.live;
      else {
        daily = value;
        document.querySelector('[data-period="tdx"]').hidden = !daily.tdx?.board;
        if (!daily.tdx?.board && period==='tdx') select('latest');
      }
    } catch {
      if (inflight.get(part)!==request) return;
      errors.set(part,'本次刷新失败，请核对数据日期后再使用。');
      if (part==='live' && live && !live.placeholder) live = {...live,stale:true,state:'archived'};
    } finally {
      clearTimeout(timeout);
      if (inflight.get(part)===request) {
        inflight.delete(part);
        $('flow-refresh').disabled = inflight.size>0;
        if (part==='daily' || panel==='main' && period==='live') paint();
      }
    }
  }
  $('view-flow').addEventListener('click', e => {
    const b = e.target.closest('button');
    if (!b) return;
    if (b.dataset.fund) {
      choose(b.dataset.fund);
      b.scrollIntoView?.({block:'nearest',inline:'nearest'});
      if (panel!=='crowding' && !daily) read('daily');
      if (panel==='main' && period==='live') read('live');
    }
    if (b.dataset.period || b.hasAttribute('data-open-close')) {
      select(b.dataset.period || 'latest');
      if (period==='live') read('live');
      paint();
    }
    if (b.hasAttribute('data-heat')) {
      const grid = $('fund-'+panel).querySelector('.fund-scroll');
      grid.scrollLeft = grid.scrollLeft > 0 ? 0 : grid.scrollWidth;
      b.textContent = grid.scrollLeft > 0 ? '← 返回读数' : '查看热力图 →';
    }
    if (b.dataset.order) {
      order[panel] = b.dataset.order;
      paint();
      document.querySelector('#fund-'+panel+' [data-order="'+b.dataset.order+'"]').focus({preventScroll:true});
    }
    if (b.id==='flow-refresh') {
      if (panel==='crowding') return window.studyPages?.refresh();
      read('daily');
      if (panel==='main' && period==='live') read('live');
    }
  });
  window.flowPage = {
    active(on) {
      if (active===on) return;
      active=on;
      if (!active) {
        if (panel==='crowding') window.studyPages?.leaveCrowding();
        clearInterval(poll);
        clearInterval(dailyPoll);
        inflight.forEach(r=>r.abort());
        inflight.clear();
        return;
      }
      // The previous view may have slept through a session boundary.
      live = null;
      window.studyPages?.active(panel==='crowding' ? panel : '');
      paint();
      if (panel!=='crowding') read('daily');
      if (panel==='main' && period==='live') read('live');
      poll=setInterval(()=>{ if (panel==='main' && period==='live') read('live'); },60000);
      dailyPoll=setInterval(()=>{ if (panel!=='crowding') read('daily'); },600000);
    }
  };
})();
