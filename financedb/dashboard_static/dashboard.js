'use strict';
(() => {
  const $ = (selector) => document.querySelector(selector);
  const esc = (value) => String(value ?? '').replace(/[&<>"']/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
  const num = (value) => typeof value === 'number' && Number.isFinite(value);
  const chgCls = (v) => (v > 0 ? 'up' : v < 0 ? 'down' : '');
  const fmtChg = (v) => (num(v) ? (v > 0 ? '+' : '') + v.toFixed(2) + '%' : '—');
  const fmtPrice = (v, dp) => (num(v) ? v.toLocaleString('en-US', { minimumFractionDigits: dp, maximumFractionDigits: dp }) : '—');
  const fmtYi = (v) => (v >= 0 ? '+' : '') + (v / 1e8).toFixed(2);
  const show = (v, suffix = '') => (num(v) ? v + suffix : '—');

  function bandOf(p) {
    if (!num(p)) return ['—', '#9CA3AF'];
    if (p < 10) return ['冰点', '#3B82F6'];
    if (p < 30) return ['偏冷', '#7FA8F5'];
    if (p < 70) return ['中性', '#9CA3AF'];
    if (p < 90) return ['偏暖', '#F5A623'];
    return ['炙热', '#EF4444'];
  }
  function donut(pct, color, digits = 1) {
    if (!num(pct)) return '';
    const r = 22, c = 2 * Math.PI * r, v = Math.max(0, Math.min(100, pct || 0));
    return `<svg class="donut" viewBox="0 0 54 54" aria-hidden="true"><circle cx="27" cy="27" r="${r}" fill="none" stroke="#EEF0F3" stroke-width="5"/>
      <circle cx="27" cy="27" r="${r}" fill="none" stroke="${color}" stroke-width="5" stroke-linecap="round" stroke-dasharray="${(c * v / 100).toFixed(1)} ${c.toFixed(1)}" transform="rotate(-90 27 27)"/>
      <text x="27" y="31" text-anchor="middle" font-size="${digits ? 10 : 11}" font-weight="700" fill="#14171F">${num(pct) ? pct.toFixed(pct === 100 ? 0 : digits) + '%' : '—'}</text></svg>`;
  }
  const band = (p) => { const [label, color] = bandOf(p); return `<span class="band" style="background:${color}">${label}</span>`; };
  const pill = (v) => `<span class="pill ${chgCls(v)}">${fmtChg(v)}</span>`;
  const icon = (a) => `<span class="icon ${a.id === '__port' ? 'port' : esc(a.cls)}" aria-hidden="true">${esc((a.name || '').slice(0, 1))}</span>`;
  const pendingCard = (title, reason) => `<div class="mcard pending"><div class="mcard-title"><span class="mcard-tag">${esc(title)}</span><span class="pending-tag">待接入</span></div><div class="why">${esc(reason)}</div></div>`;

  async function getJSON(path) {
    const response = await fetch(path, { cache: 'no-store' });
    if (!response.ok) throw new Error('HTTP ' + response.status);
    return response.json();
  }

  /* ============ 全球市场读数 ============ */
  let DATA = null, SEL = null;
  const feed = marketQuotes.createFeed(updateQuote);
  const beijing = (time) => new Date(time + 8 * 3600000).toISOString().slice(0, 19).replace('T', ' ');

  function stamp(a, compact) {
    const q = a.quote;
    if (!q) return a.placeholder ? '暂无报价' : (compact ? '日线' : `日线 ${a.date}`);
    const status = q.fresh ? '实时' : '最近报价';
    return compact ? status : `${status} ${beijing(q.time)} 北京时间`;
  }

  function quoteFields(prefix, changeClass) {
    return `<span class="${prefix}-price" data-price></span><span class="${changeClass}" data-change></span>
      <span class="${prefix}-date" data-stamp></span>`;
  }

  function paint(root, a, direction = 0) {
    const price = root.querySelector('[data-price]'), change = root.querySelector('[data-change]');
    price.textContent = fmtPrice(a.price, a.dp);
    change.textContent = fmtChg(a.chgPct);
    change.classList.toggle('up', a.chgPct > 0);
    change.classList.toggle('down', a.chgPct < 0);
    const unit = root.id === 'adetail' && a.unit ? ` · ${a.unit}` : '';
    const label = root.querySelector('[data-stamp]');
    label.textContent = stamp(a, root.classList.contains('arow')) + unit;
    label.title = stamp(a, false);
    if (direction && a.quote?.fresh) {
      price.getAnimations().forEach((animation) => animation.cancel());
      price.animate([{ backgroundColor: direction > 0 ? '#ff9396' : '#64dda6' },
        { backgroundColor: 'transparent' }], { duration: 650, easing: 'ease-out' });
    }
  }

  function portAsset() {
    const P = DATA && DATA.portfolio;
    if (!P?.stats || P.members?.length !== 7 || !(P.d?.length >= 2) || P.d.length !== P.nav?.length ||
        P.d.at(-1) !== P.stats.date) return null;
    const s = P.stats;
    const sub = P.stale ? `截至 ${s.date}` : '债50% + 6资产等权';
    return { id: '__port', name: '组合', sub, stale: P.stale, price: s.nav, dp: 2, unit: '净值', date: s.date,
      chgPct: s.chg, spark: P.nav, sparkD: P.d, trend: { r12m: s.r12m }, stats: s };
  }
  const findAsset = (id) => (id === '__port' ? portAsset() : DATA.assets.find((x) => x.id === id));

  function alistHTML() {
    const pa = portAsset();
    const row = (a) => {
      return `<button type="button" class="arow" data-id="${esc(a.id)}">${icon(a)}
        <div><div class="arow-name">${esc(a.name)}</div><div class="arow-sub">${esc(a.sub || a.unit || '')}</div></div>
        <div class="arow-quote">${quoteFields('arow', 'arow-chg')}</div></button>`;
    };
    const leader = DATA.assets.find(a => a.id === DATA.banner);
    const summary = leader && leader.chgPct > 0
      ? `${esc(leader.date)} 日线领涨 · ${esc(leader.name)} ${fmtChg(leader.chgPct)}`
      : '选择资产查看价格和日线指标';
    const reason = DATA.portfolioReason || DATA.portfolio?.reason || '七项资产的共同日线不足';
    const note = pa && !pa.stale ? '' : `<div class="portfolio-note" role="status">组合暂停更新 · ${esc(reason)}${pa ? `。沿用 ${esc(pa.date)} 的净值` : ''}</div>`;
    return note + '<div class="alist-options">' + (pa ? row(pa) : '') + DATA.assets.map(row).join('') +
      `</div><div class="alist-foot" title="仅比较同日、前收日期相同的日线涨幅">${summary}</div>`;
  }

  function portSeries(a) {
    if (a.id === '__port' || !portAsset()) return null;
    const P = DATA.portfolio;
    const byDate = new Map(P.d.map((day, i) => [day, P.nav[i]]));
    // A quote can replace the last daily close even when its date is unchanged.
    const nav = a.sparkD.map((day, i) => {
      if (a.quote && i === a.sparkD.length - 1) return null;
      const value = byDate.get(day);
      return num(value) && value > 0 ? value : null;
    });
    const base = nav.findIndex(num);
    if (base < 0 || !nav.slice(base + 1).some(num)) return null;
    return { base, nav, indexed: nav.map(v => v == null ? null : v / nav[base] * 100) };
  }

  function chartGeometry(a) {
    const port = portSeries(a);
    const sp = a.spark.map(v => v / a.spark[port?.base ?? 0] * 100);
    const vals = port ? sp.concat(port.indexed.filter(num)) : sp;
    const min = Math.min(...vals), max = Math.max(...vals);
    return { sp, port, min, max, rng: (max - min) || 1 };
  }

  const chartWidth = 720, chartInset = 8, plotWidth = chartWidth - 2 * chartInset;
  const plotX = (i, length) => chartInset + i / Math.max(1, length - 1) * plotWidth;
  function bigChartSVG(a, { sp, port, min, rng }) {
    const up = ((a.trend && a.trend.r12m) || 0) > 0;
    const color = a.id === '__port' ? '#4861F2' : up ? '#E5484D' : '#12A56A';
    const W = chartWidth, H = 250, pt = 10, pb = 8, ih = H - pt - pb;
    const px = (i) => plotX(i, sp.length).toFixed(1);
    const py = (v) => (pt + (1 - (v - min) / rng) * ih).toFixed(1);
    const pts = sp.map((v, i) => `${px(i)},${py(v)}`).join(' ');
    // Start a separate subpath after each gap. Round caps keep isolated points visible.
    const portPath = port?.indexed.map((v, i, values) => {
      if (v == null) return '';
      const point = `${px(i)},${py(v)}`;
      return num(values[i - 1]) ? `L${point}` : `M${point}h0`;
    }).join(' ');
    const grid = [0.15, 0.38, 0.62, 0.85].map((f) => `<line x1="8" x2="${W - 8}" y1="${(pt + f * ih).toFixed(1)}" y2="${(pt + f * ih).toFixed(1)}" stroke="rgba(0,0,0,.06)" stroke-dasharray="1 3"/>`).join('');
    const last = sp.length - 1;
    return `<svg viewBox="0 0 ${W} ${H}" preserveAspectRatio="none" aria-label="${esc(a.name)}走势">
      <defs><linearGradient id="ag" x1="0" y1="0" x2="0" y2="1"><stop offset="0" stop-color="${color}" stop-opacity=".22"/><stop offset="1" stop-color="${color}" stop-opacity="0"/></linearGradient></defs>
      ${grid}<line x1="8" x2="${W - 8}" y1="${py(100)}" y2="${py(100)}" stroke="#D8DBE0" stroke-dasharray="4 4"/>
      <polygon points="8,${H - pb} ${pts} ${W - 8},${H - pb}" fill="url(#ag)"/>
      <polyline points="${pts}" fill="none" stroke="${color}" stroke-width="1.6" stroke-linejoin="round" vector-effect="non-scaling-stroke"/>
      ${portPath ? `<path d="${portPath}" fill="none" stroke="#4861F2" stroke-width="1.4" stroke-linecap="round" opacity=".85" vector-effect="non-scaling-stroke"/>` : ''}
      <circle class="${a.quote?.fresh ? 'live-dot' : ''}" cx="${px(last)}" cy="${py(sp[last])}" r="3.2" fill="${color}" stroke="#fff" stroke-width="1.5"/></svg>`;
  }

  function detailHTML(a) {
    const head = `<div class="adetail-head"><span class="adetail-name">${icon(a)}${esc(a.name)}</span>
        ${quoteFields('adetail', 'adetail-chg')}
        <button class="refresh-btn" id="refresh-btn" type="button">↻ 刷新行情</button></div>`;
    if (a.placeholder) {
      return head + `<div class="placeholder" style="margin-top:18px">历史日线：${esc(a.reason)}</div>`;
    }
    const chips = a.id === '__port'
      ? `<span class="chip">近12月涨幅<b>${fmtChg(a.stats.r12m)}</b></span><span class="chip">近20个共同日年化波动<b>${show(a.stats.vol20, '%')}</b></span>
         <span class="chip">区间最大回撤<b>${show(a.stats.maxDD, '%')}</b></span><span class="chip">再平衡<b>每个共同交易日</b></span>`
      : `<span class="chip">${esc((a.pos && a.pos.window) || '')}位置分位<b>${show(a.pos && a.pos.pct, '%')}</b></span><span class="chip">波动率(20日年化)<b>${show(a.vol && a.vol.ann20, '%')}</b></span>
         <span class="chip">近12月涨幅<b>${fmtChg(a.trend && a.trend.r12m)}</b></span><span class="chip">距52周高点<b>${show(a.pos && a.pos.fromHigh52w, '%')}</b></span>`;
    return head + `<div class="chips"><span class="chip">${a.id === '__port' ? '最近共同交易日' : '日线指标'} · ${esc(a.date)}</span>${chips}</div>
      <div class="legend"><span><i style="background:${a.id === '__port' ? '#4861F2' : ((a.trend && a.trend.r12m) || 0) > 0 ? '#E5484D' : '#12A56A'}"></i>${esc(a.id === '__port' ? '组合净值' : a.name)}</span>
        <span class="chart-basis"></span></div>
      <div class="achart"></div><div class="achart-x"></div>`;
  }

  function chartBasis(a, port) {
    if (port) return `<i style="background:#4861F2"></i>组合（仅共同日） · ${esc(a.sparkD[port.base])} 均折算为 100（虚线）`;
    if (a.id === '__port') return '中证全债 50% + 其余 6 项等权 · 虚线为起始净值 100';
    return '虚线为起始价格' + (portAsset() ? ' · 图中共同日不足，暂不对比组合' : '');
  }

  function chartTooltip(a, { port, sp }, i) {
    const last = i === a.spark.length - 1, quote = last && a.quote, portfolio = a.id === '__port';
    const source = quote ? (quote.fresh ? '实时' : '最近报价') : portfolio ? '组合净值' : '日线收盘';
    let text = `${esc(a.sparkD[i])} · ${source}<br><b>${fmtPrice(a.spark[i], a.dp)}</b>`;
    if (i > 0) {
      const change = last ? a.chgPct : (a.spark[i] / a.spark[i - 1] - 1) * 100;
      const label = quote ? (a.id === 'oil' ? '较昨结算' : '较昨收') : portfolio ? '较上一共同日'
        : last ? '较前一日线' : `区间涨跌（较 ${esc(a.sparkD[i - 1])}）`;
      if (num(change)) text += `<br>${label} ${fmtChg(change)}`;
    }
    if (port) {
      text += `<br>折算指数 ${sp[i].toFixed(2)}`;
      if (port.nav[i] != null) text += `<br>组合净值 ${port.nav[i].toFixed(2)} · 折算指数 ${port.indexed[i].toFixed(2)}`;
    }
    return text;
  }

  function drawChart(a) {
    const box = $('.achart');
    if (!box) return;
    const key = `${a.price}:${a.sparkD.at(-1)}:${a.quote?.fresh}:${a.chgPct}`;
    if (box.dataset.chart === key) return;
    box.dataset.chart = key;
    const geometry = chartGeometry(a);
    const { sp, port, min, max, rng } = geometry;
    $('.chart-basis').innerHTML = chartBasis(a, port);
    const scale = (v) => port ? fmtPrice(v, 2) : fmtPrice(v / 100 * a.spark[0], a.dp);
    box.innerHTML = `${bigChartSVG(a, geometry)}
      <span class="ylab" style="top:2%">${scale(max)}</span><span class="ylab" style="top:47%">${scale((min + max) / 2)}</span><span class="ylab" style="bottom:4%">${scale(min)}</span>
      <div class="vline" hidden></div><div class="tip" hidden></div>`;
    $('.achart-x').innerHTML = [a.sparkD[0], a.sparkD[Math.floor(a.sparkD.length / 2)], a.sparkD.at(-1)]
      .map((day) => `<span>${esc(day)}</span>`).join('');
    const vline = box.querySelector('.vline'), tip = box.querySelector('.tip');
    function tooltip(fx) {
      const ratio = (fx * chartWidth - chartInset) / plotWidth;
      const i = Math.round(Math.max(0, Math.min(1, ratio)) * (sp.length - 1));
      const x = plotX(i, sp.length) / chartWidth;
      const y = (sp[i] - min) / rng;
      vline.hidden = tip.hidden = false;
      tip.innerHTML = chartTooltip(a, geometry, i);
      vline.style.left = (x * 100) + '%';
      const margin = tip.offsetWidth / 2;
      tip.style.left = Math.max(margin, Math.min(box.clientWidth - margin, x * box.clientWidth)) + 'px';
      tip.style.top = ((1 - y) * 88 + 6) + '%';
      tip.style.transform = y > .5 ? 'translate(-50%, 8px)' : 'translate(-50%, calc(-100% - 8px))';
    }
    box.onmousemove = (e) => {
      const rect = box.getBoundingClientRect();
      box.dataset.hover = Math.min(1, Math.max(0, (e.clientX - rect.left) / rect.width));
      tooltip(+box.dataset.hover);
    };
    box.onmouseleave = () => { delete box.dataset.hover; vline.hidden = tip.hidden = true; };
    if (box.dataset.hover !== undefined) tooltip(+box.dataset.hover);
  }

  function select(id) {
    SEL = id;
    const a = feed.view(findAsset(id));
    document.querySelectorAll('.arow').forEach((r) => r.classList.toggle('sel', r.dataset.id === id));
    $('#adetail').innerHTML = detailHTML(a);
    paint($('#adetail'), a);
    drawChart(a);
    const btn = $('#refresh-btn');
    btn.hidden = !marketQuotes.supports(id);
    btn.onclick = async () => {
      btn.disabled = true;
      btn.textContent = '⟳ 刷新中…';
      try { await feed.refresh(); } finally { btn.disabled = false; btn.textContent = '↻ 刷新行情'; }
    };
  }

  /* 四张卡 */
  function cardPos(a) {
    const p = a.pos;
    // pct counts closes at or below today's; below 50 the card says how many closes were higher.
    const low = num(p.pct) && p.pct < 50;
    const share = low ? Math.round((100 - p.pct) * 10) / 10 : p.pct;
    return `<div class="mcard"><div class="mcard-title"><span class="mcard-tag">位置 · ${esc(p.window)}分位</span>${band(p.pct)}</div>
      <div class="mcard-main"><div><div class="big">${show(p.pct)}<small>%</small></div><div class="sub">${low ? '有 ' + show(share,'%') + ' 的收盘价更高' : '有 ' + show(share,'%') + ' 的收盘价不高于当日'}</div></div>${donut(p.pct, bandOf(p.pct)[1])}</div>
      <div class="mrows"><div class="mrow"><span class="mrow-label">距52周高点</span><span class="mrow-val ${chgCls(p.fromHigh52w)}">${show(p.fromHigh52w, '%')}</span></div>
      <div class="mrow"><span class="mrow-label">52周高点</span><span class="mrow-val">${fmtPrice(p.high52w, a.dp)}</span></div></div>
      <div class="mcard-foot"><span>${esc(p.start)} 起 · ${show(p.count)} 天</span><span>收盘 ${esc(a.date)}</span></div></div>`;
  }
  function multipleCard(v) {
    const ew = v.equalWeight || (v.source === 'index_ew_pe' ? v : null);
    const index = v.aggregate || (v.source === 'index_dailybasic' ? v : null);
    const proxy = v.proxy ? ' · ' + esc(v.proxy) + '代理' : '';
    const primary = v.source === 'index_ew_pe' ? '等额组合' : '整体法';
    const sample = v.sample;
    const sampleInfo = sample ? `成分日期 ${esc(sample.memberDate)} · 匹配 ${sample.matched} 家 · 正 PE ${sample.positive} 家`
      : '成分样本详情暂缺';
    const metric = (name, data) => data ? `<div class="pe-method">
      <div class="mrow"><span>${name} · ${esc(data.date)}</span><span class="mrow-val">${show(data.pe, ' 倍')}</span></div>
      <div class="sample-line">${esc(data.start)} 起 · ${show(data.count)} 天 · 分位 ${show(data.pePct, '%')}</div></div>`
      : `<div class="sample-line">${name}暂无有效读数</div>`;
    return `<div class="mcard"><div class="mcard-title"><span class="mcard-tag">PE-TTM${proxy}</span>${band(v.pePct)}</div>
      <div class="mcard-main"><div><div class="big">${show(v.pe)}<small>倍</small></div><div class="sub">${primary} · ${esc(v.date)}</div></div>
      ${num(v.pePct) ? donut(v.pePct,bandOf(v.pePct)[1],1) : ''}</div>
      <div class="mrows">${metric('等额组合',ew)}${metric('整体法',index)}</div>${timingNote(v)}
      <details class="pe-detail"><summary>计算口径与成分样本</summary>
      <div>等额组合取正 PE 成分股的调和平均。整体法取指数公布的滚动市盈率。两种估值各算各的历史分位。</div>
      <div>${esc(sampleInfo)}</div></details></div>`;
  }
  function cardVal(a) {
    const v = a.val;
    if (!v || v.type === 'placeholder') return pendingCard('估值', (v && v.reason) || '暂无估值数据');
    if (v.type === 'pe') return multipleCard(v);
    if (v.type === 'dev') {
      return `<div class="mcard"><div class="mcard-title"><span class="mcard-tag">${esc(v.label)}</span>${band(v.devPct)}</div>
        <div class="mcard-main"><div><div class="big ${chgCls(v.dev)}">${v.dev > 0 ? '+' : ''}${show(v.dev)}<small>%</small></div><div class="sub">收盘价相对 ${esc(v.span)} 日均线偏离</div></div>${donut(v.devPct, bandOf(v.devPct)[1])}</div>
        <div class="mrows"><div class="mrow"><span class="mrow-label">偏离度分位（${esc(v.window)}）</span><span class="mrow-val">${show(v.devPct, '%')}</span></div>
        ${sampleLine(v)}<div class="sample-line">价格偏离度，未使用盈利数据</div></div></div>`;
    }
    if (v.type === 'exp') {
      const good = v.winProb1y > 50;
      return `<div class="mcard"><div class="mcard-title"><span class="mcard-tag">持有体验 · 近1年</span><span class="band" style="background:${good ? 'var(--up)' : 'var(--down)'}">${good ? '过半盈利' : '盈利未过半'}</span></div>
        <div class="mcard-main"><div><div class="big">${show(v.winProb1y)}<small>%</small></div><div class="sub">各日买入并持有至今的盈利样本占比</div></div>${donut(v.winProb1y, good ? '#E5484D' : '#12A56A')}</div>
        <div class="mrows"><div class="sample-line">${esc(v.start)} 起 · ${v.wins} / ${v.count} 个买入日盈利</div>
      <div class="sample-line">${esc(a.id === 'gold' ? 'FXCM 伦敦金买入收盘 · GMT' : a.id === 'oil' ? '新浪布伦特连续合约日线' : '新浪 BTC/USD 指数日线')}</div></div></div>`;
    }
    return '';
  }
  function cardVol(a) {
    const v = a.vol;
    if (!v) {
      const gaps = a.coverage?.missing || [];
      const reason = gaps.length ? `最近应有的收盘中缺 ${gaps.length} 天，最近缺 ${gaps.at(-1)}。` : '缺少连续 21 个有效收盘价。';
      return `<div class="mcard"><div class="mcard-title"><span class="mcard-tag">波动 · 20 日年化</span><span class="pending-tag">待核对</span></div>
        <div class="reading-warning">${esc(reason)}暂不计算波动率和分位。</div><div class="sample-line">${esc(a.coverage?.note || '')}</div></div>`;
    }
    return `<div class="mcard"><div class="mcard-title"><span class="mcard-tag">波动 · 20日年化</span>${band(v.pctAll)}</div>
      <div class="mcard-main"><div><div class="big">${show(v.ann20)}<small>%</small></div><div class="sub">${esc(v.base)} 至 ${esc(a.date)}</div></div>${donut(v.pctAll, bandOf(v.pctAll)[1])}</div>
      <div class="mrows"><div class="mrow"><span class="mrow-label">${esc(v.window)}分位</span><span class="mrow-val">${show(v.pctAll, '%')}</span></div>
      <div class="mrow"><span class="mrow-label">口径</span><span class="mrow-val sub">样本标准差 × √${esc(v.perYear || 244)}</span></div>
      <div class="sample-line">${esc(v.firstWindow)} 起 · ${v.count} 个窗口</div>
      <div class="sample-line">${esc(a.coverage?.note || '')}</div></div></div>`;
  }
  function cardTrend(a) {
    const t = a.trend;
    if (!t) return pendingCard('趋势', '历史不足 1 年');
    return `<div class="mcard"><div class="mcard-title"><span class="mcard-tag">趋势 · 动量</span>${band(t.momPct)}</div>
      <div class="mcard-main"><div><div class="big ${chgCls(t.r12m)}">${fmtChg(t.r12m)}</div><div class="sub">近12月涨幅 · ${esc(t.window)}动量分位 ${show(t.momPct, '%')}</div></div>${donut(t.momPct, bandOf(t.momPct)[1])}</div>
      <div class="mrows"><div class="mrow"><span class="mrow-label">365 天 · 基期 ${esc(t.base12m)}</span>${pill(t.r12m)}</div>
      <div class="mrow"><span class="mrow-label">91 天 · 基期 ${esc(t.base3m)}</span>${pill(t.r3m)}</div>
      ${sampleLine(t)}<div class="sample-line">按自然日回看，取目标日或此前最近收盘</div></div></div>`;
  }
  function cardCrowd(a) {
    const c = a.top5;
    if (!c || c.placeholder) return pendingCard('拥挤度 · 成交TOP5%（全A）', (c && c.reason) || '暂无数据');
    const d = c.daily || {};
    if (!num(c.share)) return `<div class="mcard"><div class="mcard-tag">拥挤度 · 成交 TOP 5%（全 A）</div>
      <div class="reading-warning">${esc(c.reason || '还没有已核实的完整月份')}</div><div class="sample-line">日频 ${esc(d.date)} · ${show(d.share, '%')}</div></div>`;
    return `<div class="mcard"><div class="mcard-title"><span class="mcard-tag">拥挤度 · 成交TOP5%（全A）</span>${band(c.pct)}</div>
      <div class="mcard-main"><div><div class="big">${show(c.share)}<small>%</small></div><div class="sub">${esc(c.month)}末成交额前 5% 个股占全 A 成交额，越高越拥挤</div></div>${donut(c.pct, bandOf(c.pct)[1])}</div>
      <div class="mrows"><div class="mrow"><span class="mrow-label">${esc(c.window)}分位（月度）</span><span class="mrow-val">${show(c.pct, '%')}</span></div>
      <div class="mrow"><span class="mrow-label">${esc(c.window)}均值（月度）</span><span class="mrow-val">${show(c.mean, '%')}</span></div>
      <div class="mrow"><span class="mrow-label">日频 ${esc(d.date || '')}</span><span class="mrow-val sub">${show(d.share, '%')} · 近20日均 ${show(d.avg20, '%')}</span></div></div>
      ${c.reason ? `<div class="reading-warning">${esc(c.reason)}</div>` : ''}
      <div class="sample-line">${esc(c.start)} 起 · ${c.months} 个有效月末</div>
      <div class="mcard-foot"><span>${esc(c.basis)}</span><span>${esc(c.monthDay)}</span></div></div>`;
  }
  function sampleLine(c, unit = '天') {
    if (!c.count) return '';
    return `<div class="sample-line">${esc(c.start)} 起 · ${c.count} ${unit}${c.count < 2 ? ' · 样本不足，暂无分位' : ''}</div>`;
  }
  const timingNote = c => c.timingNote ? `<div class="reading-warning">${esc(c.timingNote)}</div>` : '';
  function bondCards(a) {
    const v = a.val;
    const one = (key, title, value, unit, pct, note) => {
      const obs = v.readings?.[key] || v;
      if (!num(value)) return pendingCard(title, key === 'y10' && num(v.yield)
        ? '有效样本不足，暂不计算债市温度' : '对应曲线暂无数据或未授权');
      return `<div class="mcard"><div class="mcard-title"><span class="mcard-tag">${title}</span>${band(pct)}</div>
        <div class="mcard-main"><div><div class="big">${value}<small>${unit}</small></div><div class="sub">${note}</div></div>${donut(pct, bandOf(pct)[1])}</div>
        <div class="mrows"><div class="mrow"><span class="mrow-label">${esc(obs.window)}分位</span><span class="mrow-val">${show(pct, '%')}</span></div>${sampleLine(obs)}</div>
        ${timingNote(obs)}<div class="mcard-foot"><span>中债</span><span>${esc(obs.date || '')}</span></div></div>`;
    };
    return one('y10', '债市温度 · 综合读数', v.temp, '°', v.temp, '100 减去 10 年国债收益率分位')
      + one('y10', '利率环境 · 10Y国债', v.yield, '%', v.yieldPct, '10 年国债到期收益率')
      + one('spread', '期限利差 · 10Y−2Y', v.spread, 'bp', v.spreadPct, '同日 10 年减 2 年国债收益率')
      + one('credit', '信用利差 · ' + esc(v.creditLabel), v.credit, 'bp', v.creditPct, '同日 3 年中票减 3 年国债收益率');
  }
  function newsStrip(a) {
    const n = a.news || {};
    const items = n.items || [];
    if (!items.length) {
      return `<div class="news-ph">相关资讯：${esc(n.reason || '近一周快讯里没有提到这项资产')}</div>`;
    }
    const link = (item) => (/^https:\/\//.test(item.url || '')
      ? `<a href="${esc(item.url)}" target="_blank" rel="noopener noreferrer">${esc(item.title)}</a>` : esc(item.title));
    return `<ul class="news">${items.map((item) => `<li><span class="news-time">${esc(item.time)}</span>${link(item)}</li>`).join('')}
      <li class="news-src">新浪财经 7×24 焦点快讯 · 标题含关键词即列出</li></ul>`;
  }
  function assetRow(a) {
    const head = `<section class="asset" id="asset-${esc(a.id)}"><div class="asset-head">${icon(a)}
      <span class="asset-name">${esc(a.name)}</span>${quoteFields('asset', 'chg-pill')}</div>`;
    if (a.placeholder) {
      return head + `<div class="placeholder">历史日线：${esc(a.reason)}</div></section>`;
    }
    const cards = a.id === 'bond' ? bondCards(a)
      : cardPos(a) + cardVal(a) + cardVol(a) + (a.id === 'hs300' ? cardCrowd(a) : cardTrend(a));
    return head + `${newsStrip(a)}<div class="cards">${cards}</div></section>`;
  }

  function renderMarket(d) {
    DATA = d;
    $('#asof').textContent = d.asOf ? `日线截至 ${d.asOf}` : '日线准备中';
    if (!d.assets) {
      $('#hero').innerHTML = `<div class="placeholder">${esc(d.reason || '看板数据正在准备，请稍后刷新')}</div>`;
      return;
    }
    $('#hero').innerHTML = `<div class="hero-crumb">行情看板 · 全部资产</div><div class="hero-title">全球大类资产 · 行情与日线指标</div>
      <div class="hero-body"><div class="alist" id="alist"></div><div class="adetail" id="adetail"></div></div>`;
    $('#rows').innerHTML = d.assets.map(assetRow).join('');
    $('#alist').innerHTML = alistHTML();
    document.querySelectorAll('.arow').forEach((row) => {
      row.onclick = () => select(row.dataset.id);
      const a = feed.view(findAsset(row.dataset.id));
      paint(row, a);
      if (a.id !== '__port') paint(document.getElementById('asset-' + a.id), a);
    });
    const first = d.assets.find((a) => !a.placeholder);
    select(SEL && findAsset(SEL) ? SEL : (d.banner || (first ? first.id : d.assets[0].id)));
    liveStatus();
  }

  function liveStatus() {
    const times = DATA.assets.map(feed.current).filter((q) => q?.fresh).map((q) => q.time);
    $('#livebox').hidden = !times.length;
    $('#live-ts').textContent = times.length ? `${times.length} 项 · ${beijing(Math.max(...times)).slice(11)}` : '';
  }

  function updateQuote(id, direction) {
    const asset = DATA?.assets && findAsset(id);
    if (!asset) return;
    const a = feed.view(asset);
    paint($(`.arow[data-id="${id}"]`), a, direction);
    paint(document.getElementById('asset-' + id), a, direction);
    if (SEL === id) {
      paint($('#adetail'), a, direction);
      drawChart(a);
    }
    liveStatus();
  }

  let loading = false;
  async function loadMarket() {
    if (loading) return;
    loading = true;
    try {
      const d = await getJSON('/api/assets');
      if (!DATA?.assets || (d.assets && (d.asOf !== DATA.asOf || d.updatedAt !== DATA.updatedAt))) renderMarket(d);
      $('#errbox').textContent = '';
    } catch (e) {
      if (DATA?.assets) return;
      $('#asof').textContent = '数据未就绪';
      $('#errbox').innerHTML = '<div class="err">数据加载失败，请稍后刷新重试。</div>';
    } finally {
      loading = false;
    }
  }

  /* ============ 宏观 ============ */
  const macroGroups = [
    ['利率与资金面', ['y10', 'spread', 'credit', 'dr007']],
    ['汇率', ['dxy', 'usdcnh']],
    ['物价、景气与货币', ['cpi', 'ppi', 'pmi', 'm2']],
  ];
  const macroNames = {
    y10: '10 年国债收益率', spread: '期限利差 · 10 年减 2 年', dr007: '资金面 · FDR007',
    dxy: '美元指数', usdcnh: '美元兑离岸人民币', pmi: '制造业 PMI',
  };
  const readingDate = (day, monthly) => monthly ? day?.slice(0, 7) : day;
  function describeChange(c) {
    if (c.changeMismatch) return '';
    const delta = c.monthly ? c.delta : num(c.deltaBp) ? c.deltaBp : c.chg;
    if (!num(delta)) return '';
    const period = c.monthly ? '上月' : '前值';
    if (delta === 0) return '与' + period + '持平';
    const actions = {
      spread: ['走阔', '收窄'], credit: ['走阔', '收窄'], dr007: ['上行', '下行'],
      y10: ['上行', '下行'], pmi: ['回升', '回落'], m2: ['增速加快', '增速放缓'],
    };
    const verb = (actions[c.id] || ['上升', '下降'])[delta > 0 ? 0 : 1];
    const unit = c.monthly ? ' 个百分点' : num(c.deltaBp) ? ' bp' : '%';
    return '较' + period + verb + ' ' + Math.abs(delta) + unit;
  }
  function macroReading(c) {
    switch (c.id) {
      case 'pmi': return c.v > 50 ? '高于 50，制造业处于扩张区间' :
        c.v < 50 ? '低于 50，制造业处于收缩区间' : '位于 50 荣枯线';
      case 'spread': return c.v < 0 ? '长短端利率倒挂' : c.v === 0 ? '长短端利率相同' : '10 年期收益率高于 2 年期';
      case 'credit': return c.label === 'AA+' ? 'AAA 暂无共同日，改用 AA+ 中票' : '同期限中票相对国债的收益率差';
      case 'dr007': return '7 天银银间回购定盘利率';
      case 'y10': return '国债收益率与债券价格通常反向变动';
      case 'usdcnh': return !num(c.chg) || !c.chg ? '每 1 美元可兑换的离岸人民币' :
        c.chg > 0 ? '美元兑离岸人民币上涨，人民币贬值' : '美元兑离岸人民币下跌，人民币升值';
      case 'dxy': return '按六种货币同日收盘价复算';
      default: return c.note || '';
    }
  }
  function macroCard(c) {
    const title = macroNames[c.id] || c.name;
    if (c.placeholder) return pendingCard(title, c.reason);
    const change = describeChange(c);
    const gaps = c.gaps || [];
    const period = c.monthly ? c.period || c.date : c.date;
    const prevStamp = readingDate(c.prevDate, c.monthly);
    const unit = c.unit === 'bp' ? ' bp' : c.unit || '';
    const prev = num(c.prev) && prevStamp ? `<div class="mrow"><span class="mrow-label">${c.monthly && !c.previousAdjacent ? '上次有效值' : '前值'} · ${esc(prevStamp)}</span><span class="mrow-val">${esc(c.prevRate ?? c.prev)}${esc(unit)}</span></div>` : '';
    const rank = num(c.pct) ? `<div class="mrow"><span class="mrow-label">${esc(c.window)}分位</span><span class="mrow-val">${show(c.pct,'%')}</span></div>` : '';
    const missing = gaps.length ? `<div class="reading-warning">缺 ${gaps.length} 期，最近缺 ${esc(gaps.at(-1))}。${c.previousAdjacent ? '分位仅按有效月份计算。' : '暂停上月比较。'}</div>` : '';
    return `<article class="mcard macro-card" data-indicator="${esc(c.id)}">
      <div class="mcard-title"><span class="mcard-tag">${esc(title)}</span><time>${esc(period)}</time></div>
      <div class="mcard-main"><div><div class="big">${esc(c.rate ?? c.v)}<small>${esc(unit)}</small></div>
        ${change ? `<div class="macro-change">${esc(change)}</div>` : ''}</div>
        ${num(c.pct) ? donut(c.pct, '#4861f2', 1) : ''}</div>
      <div class="macro-reading">${esc(macroReading(c))}</div>
      <div class="mrows">${prev}${rank}${sampleLine(c, c.monthly ? '期' : '天')}</div>
      ${timingNote(c)}${missing}
      <div class="mcard-foot">${esc(c.src)}</div></article>`;
  }
  function macroGrid(cards) {
    const byId = new Map(cards.map(c => [c.id, c]));
    return macroGroups.map(([label, ids]) => {
      const group = ids.map(id => byId.get(id)).filter(Boolean);
      if (!group.length) return '';
      return `<section class="macro-section"><h2>${label}</h2><div class="cards${ids.length === 2 ? ' fx-cards' : ''}">${group.map(macroCard).join('')}</div></section>`;
    }).join('');
  }
  async function loadMacro(box) {
    const d = await getJSON('/api/macro');
    if (!Array.isArray(d.cards) || !d.cards.length) throw new Error(d.reason || '宏观数据尚未就绪');
    const stamp = Date.parse(d.updatedAt);
    const label = Number.isFinite(stamp) ? '同步于 ' + beijing(stamp).slice(5, 16) : '同步时间待确认';
    const content = macroGrid(d.cards);
    box.innerHTML = `<div class="section-sub">分位表示历史有效读数中不高于当前值的比例。月度分位回看 5 年，含首尾两个月，最多 61 期。时间为北京时间。</div>
      ${content}`;
    $('#macro-date').textContent = label;
    $('#macro-error').hidden = true;
  }

  /* ============ 行业 ============ */
  let industryWindow = '10y', industryData = null;
  const industryLabels = { pe: '整体法 PE-TTM', median: 'PE-TTM 中位数', pb: '整体法 PB' };
  const industryPct = (p) => num(p) ? p.toFixed(1) + '%' : '—';
  const industryRange = (m) => m.start && m.end
    ? `${esc(m.start)} 至 ${esc(m.end)} · ${show(m.days)} 天` : '暂无有效区间';

  function industryRow(item, asOf) {
    const windowData = item.windows?.[industryWindow];
    const sameDay = asOf && item.date === asOf;
    function metric(key) {
      const m = windowData?.[key];
      if (!sameDay || !m || (num(m.value) && m.end !== asOf)) {
        return { reason: m?.reason || '估值日缺少数据' };
      }
      const valid = num(m.value) && m.value > 0;
      const ranked = valid && !m.reason && num(m.pct) && m.pct >= 0 && m.pct <= 100;
      return { ...m, value: valid ? m.value : null, pct: ranked ? m.pct : null,
        reason: m.reason || (ranked ? null : valid ? '分位暂不可用' : '估值日缺少数据') };
    }
    return { ...item, pe: metric('pe'), median: metric('median'), pb: metric('pb'),
      count: sameDay ? item.count : null, constituents: sameDay ? item.constituents : null };
  }

  function industryCard(row, rank, expanded) {
    const { pe } = row;
    const [label, color] = bandOf(pe.pct);
    const mark = rank ? `<span class="industry-band" style="--tone:${color}">${label}</span>`
      : '<span class="pending-tag">未入榜</span>';
    const note = (m) => m.reason ? `<div class="industry-note">${esc(m.reason)}</div>` : '';
    const other = (key) => `<div class="industry-values"><span>${industryLabels[key]}</span>
      <b>${fmtPrice(row[key].value, 2)}</b><b>${industryPct(row[key].pct)}</b></div>${note(row[key])}`;
    const detail = Object.keys(industryLabels).map((key) => `<div class="mrow">
      <span>${industryLabels[key]}</span><b>${show(row[key].count, ' 家')}</b></div>
      <div class="industry-range">${industryRange(row[key])}</div>`).join('');
    return `<article class="mcard industry-card" data-code="${esc(row.code)}">
      <div class="mcard-title"><h3>${rank ? `<span class="industry-rank">${rank}</span>` : ''}${esc(row.name)}</h3>${mark}</div>
      <div class="mcard-main"><div>
        <div class="big">${fmtPrice(pe.value, 2)}<small>倍</small></div>
        <div class="industry-caption">整体法 PE-TTM</div>
      </div><div class="industry-gauge" role="img" aria-label="整体法 PE-TTM 历史分位 ${industryPct(pe.pct)}">
        ${donut(pe.pct, color, 1)}<span>历史分位</span>
      </div></div>
      ${note(pe)}<div class="industry-range">${industryRange(pe)}</div>
      <div class="mrows">
        <div class="industry-values industry-caption"><span>辅助指标</span><span>倍数</span><span>分位</span></div>
        ${other('median')}${other('pb')}
      </div>
      <details class="industry-sample"${expanded.has(row.code) ? ' open' : ''}>
        <summary>在册 ${show(row.constituents)} · 当日匹配 ${show(row.count)} · PE 有效 ${show(pe.count)} 家</summary>
        ${detail}
      </details>
    </article>`;
  }

  function industryLeaders(ranked) {
    // Keep ties together and never show an industry in both groups.
    let size = Math.min(3, Math.floor(ranked.length / 2));
    while (size && ranked[size - 1].pe.pct === ranked.at(-size).pe.pct) size--;
    if (!size) return '';
    const names = (rows) => rows.map((row) => esc(row.name)).join('、');
    const high = ranked.filter((row) => row.pe.pct >= ranked[size - 1].pe.pct);
    const low = ranked.filter((row) => row.pe.pct <= ranked.at(-size).pe.pct).reverse();
    return `<div class="industry-leaders"><div><b>分位较高</b>${names(high)}</div>
      <div><b>分位较低</b>${names(low)}</div></div>`;
  }

  function renderIndustry(box) {
    const d = industryData;
    $('#industry-date').textContent = d?.asOf ? '估值日 ' + d.asOf : '暂无估值日';
    if (!d?.items?.length) {
      box.innerHTML = `<div class="placeholder">${esc(d?.reason || '行业估值暂无数据')}</div>`;
      return;
    }
    const rows = d.items.map((item) => industryRow(item, d.asOf));
    const ranked = rows.filter((row) => num(row.pe.pct)).sort((a, b) => b.pe.pct - a.pe.pct);
    const missing = rows.filter((row) => !num(row.pe.pct));
    const expanded = new Set([...document.querySelectorAll('.industry-sample[open]')]
      .map((panel) => panel.closest('article').dataset.code));
    let rank = 0;
    const cards = ranked.map((row, i) => {
      if (row.pe.pct !== ranked[i - 1]?.pe.pct) rank = i + 1;
      return industryCard(row, rank, expanded);
    });
    const skipped = missing.length ? `<h3 class="industry-skipped">未入榜 · ${missing.length} 个行业</h3>
      <div class="grid">${missing.map((row) => industryCard(row, null, expanded)).join('')}</div>` : '';
    box.innerHTML = `<div class="section-sub" role="status">${ranked.length} / ${rows.length} 个行业参与排名</div>
      ${d.reason ? `<div class="industry-note">${esc(d.reason)}</div>` : ''}
      ${industryLeaders(ranked)}<div class="grid">${cards.join('')}</div>${skipped}`;
  }

  const windowButtons = document.querySelectorAll('.industry-windows button');
  windowButtons.forEach((btn) => {
    btn.onclick = () => {
      industryWindow = btn.dataset.window;
      windowButtons.forEach((other) => other.setAttribute('aria-pressed', String(btn === other)));
      if (industryData) renderIndustry($('#industry-results'));
    };
  });
  async function loadIndustry(box) {
    industryData = await getJSON('/api/industry');
    renderIndustry(box);
  }

  /* ============ 资金流向 ============ */
  function flowBlock(sfx, d, capOut, capIn, hub) {
    const all = d.inflow.concat(d.outflow);
    const maxAbs = Math.max(1, ...all.map((x) => Math.abs(x.net)));
    const change = (x) => (num(x.chg) ? `<span class="fi-change ${chgCls(x.chg)}" title="对应周期板块涨跌幅">${fmtChg(x.chg)}</span>` : '');
    const item = (x, side) => `<div class="flow-item" data-side="${side}" data-net="${x.net}"><div class="fi-name">${esc(x.name)} ${change(x)}</div>
      <div class="fi-amt ${side === 'in' ? 'up' : 'down'}">${fmtYi(x.net)} 亿</div><div class="fi-pct">${num(x.pct) ? '主力净占比 ' + x.pct + '%' : ''}</div>
      <div class="fi-bar" style="width:${Math.max(5, Math.round(Math.abs(x.net) / maxAbs * 100))}%;background:${side === 'in' ? 'var(--up)' : 'var(--down)'}"></div></div>`;
    return `<div class="flow-wrap" id="flow-wrap-${sfx}"><svg class="flow-svg" id="flow-svg-${sfx}"></svg>
      <div class="flow-col"><div class="flow-cap down">▎${capOut} TOP${d.outflow.length}</div>${d.outflow.map((x) => item(x, 'out')).join('')}</div>
      <div class="flow-hub"><div class="hub-core"><div class="hub-total ${chgCls(d.totalNet)}">${fmtYi(d.totalNet)} 亿</div><div class="hub-lbl">${hub}</div></div></div>
      <div class="flow-col"><div class="flow-cap up">▎${capIn} TOP${d.inflow.length}</div>${d.inflow.map((x) => item(x, 'in')).join('')}</div></div>`;
  }
  function drawFlowLines(sfx) {
    const wrap = document.getElementById('flow-wrap-' + sfx), svg = document.getElementById('flow-svg-' + sfx);
    const hub = wrap && wrap.querySelector('.hub-core');
    if (!hub) return;
    const w = wrap.getBoundingClientRect(), h = hub.getBoundingClientRect();
    svg.setAttribute('viewBox', `0 0 ${w.width} ${w.height}`);
    const hx = h.left - w.left + h.width / 2, hy = h.top - w.top + h.height / 2;
    const items = [...wrap.querySelectorAll('.flow-item')];
    const maxAbs = Math.max(1, ...items.map((el) => Math.abs(+el.dataset.net)));
    svg.innerHTML = items.map((el) => {
      const r = el.getBoundingClientRect(), out = el.dataset.side === 'out';
      const x1 = out ? r.right - w.left : hx + h.width / 2, y1 = out ? r.top - w.top + r.height / 2 : hy;
      const x2 = out ? hx - h.width / 2 : r.left - w.left, y2 = out ? hy : r.top - w.top + r.height / 2;
      const mx = (x1 + x2) / 2;
      return `<path class="flow-line" d="M${x1.toFixed(1)},${y1.toFixed(1)} C${mx.toFixed(1)},${y1.toFixed(1)} ${mx.toFixed(1)},${y2.toFixed(1)} ${x2.toFixed(1)},${y2.toFixed(1)}" stroke="${out ? '#0F9D63' : '#D43030'}" stroke-width="${(1.2 + Math.abs(+el.dataset.net) / maxAbs * 3.2).toFixed(1)}" opacity=".6"/>`;
    }).join('');
  }
  async function loadFlow(box) {
    const d = await getJSON('/api/flow');
    const L = d.live;
    const refresh = '<button class="refresh-btn" id="flow-refresh" type="button">↻ 刷新</button>';
    let html = L && !L.placeholder
      ? `<div class="flow-head"><span class="flow-title">行业板块主力净流入（盘中快照）</span>
      <span class="flow-meta">东财 ${L.total} 个行业板块${L.missing ? ` · 盘后名单另有 ${L.missing} 个未计入` : ''}
      · ${L.timeIsCollection ? '采集于' : '截至'} ${esc(L.asOf || '—')}（北京时间） · 每 60 秒刷新 · 板块名后为当日涨跌幅${L.stale ? ' · <span class="pending-tag">含过期快照</span>' : ''}</span>${refresh}</div>`
        + flowBlock('live', L, '流出较大', '流入较大', `今日主力净流入合计<br>（流入/流出各前${L.totalTop}名）`)
      : `<div class="placeholder">行业板块主力净流入（盘中快照）：${esc((L && L.reason) || '待接入')}</div>`;
    if (!d.latest) {
      box.innerHTML = html + `<div class="placeholder" style="margin-top:14px">${esc(d.reason || '板块资金流向暂无数据')}</div>`;
      return;
    }
    html += `<div class="flow-head" style="margin-top:22px"><span class="flow-title">最近交易日板块主力净流入（盘后）</span>
      <span class="flow-meta">东财 ${d.latest.total} 个行业板块 · ${esc(d.latest.asOf)} · 板块名后为当日涨跌幅 · 红＝流入 绿＝流出</span>${L && !L.placeholder ? '' : refresh}</div>`
      + flowBlock('latest', d.latest, '流出较大', '流入较大', `当日主力净流入合计<br>（流入/流出各前${d.latest.totalTop}名）`);
    html += `<div class="flow-head"><span class="flow-title">近一个月板块主力净流入</span>
      <span class="flow-meta">东财 ${d.month.total} 个行业板块 · 近${d.month.days}个交易日累计（${esc(d.month.range)}）· 板块名后为同区间涨跌幅（区间前一交易日收盘至期末收盘） · 每日收盘后更新</span></div>`
      + flowBlock('month', d.month, '近一月流出较大', '近一月流入较大', `近${d.month.days}个交易日<br>主力净流入合计（全部板块）`);
    box.innerHTML = html;
    const btn = document.getElementById('flow-refresh');
    if (btn) btn.onclick = () => { btn.classList.add('spin'); loadFlow(box).finally(() => btn.classList.remove('spin')); };
    requestAnimationFrame(() => { ['live', 'latest', 'month'].forEach(drawFlowLines); });
  }

  /* ============ 标签页 ============ */
  async function loadMetals(box) {
    const data = await getJSON('/api/metals');
    if (data.placeholder) throw new Error(data.reason || '日线数据正在准备');
    window.metalsPage.render(box, data);
    $('#pm-error').hidden = true;
  }
  const loaders = { macro: loadMacro, industry: loadIndustry, flow: loadFlow, metals: loadMetals };
  const loaded = {};
  const pending = new Set();
  let current = 'market', flowTimer = null;
  async function load(key) {
    if (pending.has(key)) return;
    pending.add(key);
    const box = key === 'flow' ? $('#view-flow') : $('#' + key + '-results');
    if (!loaded[key]) box.innerHTML = '<div class="placeholder">正在加载…</div>';
    try {
      await loaders[key](box);
      loaded[key] = true;
    } catch (e) {
      if (key === 'metals') {
        $('#pm-error').hidden = false;
        $('#pm-error').textContent = loaded.metals ? '日线刷新失败，保留上次同步的读数。' : '日线暂不可用，盘中报价仍会独立更新。';
        if (!loaded.metals) {
          $('#metals-date').textContent = '日线未就绪';
          box.innerHTML = '';
        }
        return;
      }
      if (key === 'macro') {
        if (loaded.macro) {
          $('#macro-error').textContent = '刷新失败，保留上次同步的读数。';
          $('#macro-error').hidden = false;
          return;
        }
        $('#macro-date').textContent = '数据未就绪';
      }
      if (key === 'industry') {
        industryData = null;
        $('#industry-date').textContent = '数据未就绪';
      }
      box.innerHTML = `<div class="err">数据加载失败（${esc(e.message)}），请稍后刷新重试。</div>`;
    } finally {
      pending.delete(key);
    }
  }
  function switchView(key) {
    current = key;
    syncFeed();
    document.querySelectorAll('.tab').forEach((t) => t.classList.toggle('active', t.dataset.view === key));
    ['market', ...Object.keys(loaders)].forEach((v) => { document.getElementById('view-' + v).hidden = v !== key; });
    $('.top-meta').hidden = ['industry', 'macro', 'metals'].includes(key);
    $('#market-foot').hidden = key === 'metals';
    $('#metals-date').hidden = key !== 'metals';
    $('#macro-date').hidden = key !== 'macro';
    $('#industry-date').hidden = key !== 'industry';
    if (key !== 'market' && (!loaded[key] || key !== 'flow')) load(key);
    if (key === 'flow' && !flowTimer) flowTimer = setInterval(() => { if (current === 'flow') load('flow'); }, 60000);
    window.scrollTo({ top: 0 });
  }
  document.querySelectorAll('.tab').forEach((t) => { t.onclick = () => switchView(t.dataset.view); });
  window.addEventListener('resize', () => { if (current === 'flow') ['live', 'latest', 'month'].forEach(drawFlowLines); });

  function syncFeed() {
    if (current === 'market' && !document.hidden) feed.start();
    else feed.stop();
    window.metalsPage?.active(current === 'metals' && !document.hidden, () => load('metals'));
  }
  function refreshReadings() {
    if (['macro', 'industry', 'metals'].includes(current) && !document.hidden) load(current);
  }
  document.addEventListener('visibilitychange', () => { syncFeed(); refreshReadings(); });
  window.addEventListener('pagehide', feed.stop);
  window.addEventListener('pagehide', () => window.metalsPage?.active(false));
  window.addEventListener('pageshow', () => { syncFeed(); refreshReadings(); });
  loadMarket();
  syncFeed();
  setInterval(() => { refreshReadings(); return loadMarket(); }, 10 * 60000);
})();
