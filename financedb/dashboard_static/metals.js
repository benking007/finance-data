'use strict';
/* Daily observations never inherit the price or date of a live tick. */
window.metalsPage = (() => {
  const $ = (s) => document.querySelector(s);
  const esc = (x) => String(x ?? '').replace(/[&<>"']/g, (c) =>
    ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
  const valid = Number.isFinite;
  const fmt = (v, dp = 2) => valid(v) ? v.toLocaleString('en-US', { minimumFractionDigits: dp, maximumFractionDigits: dp }) : '—';
  const signed = (v, dp = 2, unit = '%') => valid(v) ? `<span class="${v > 0 ? 'up' : v < 0 ? 'down' : ''}">${v > 0 ? '+' : ''}${fmt(v, dp)}${unit}</span>` : '—';
  const local = (ms) => new Date(ms + 8 * 3600000).toISOString().slice(0, 19).replace('T', ' ');
  const gold = '#b6770a', silver = '#456ab7', teal = '#14776e';
  const products = {
    gold: ['伦敦金', '美元/金衡盎司', 2, gold, 'XAU/USD'],
    autd: ['Au(T+D)', '元/克', 2, gold, '上金所'],
    silver: ['伦敦银', '美元/金衡盎司', 3, silver, 'XAG/USD'],
    agtd: ['Ag(T+D)', '元/千克', 0, silver, '上金所'],
    au9999: ['Au99.99', '元/克', 2, gold, '上金所'],
    ag9999: ['Ag99.99', '元/千克', 0, silver, '上金所'],
    goldCnh: ['黄金折算', '元/克', 2, gold, 'CNH'],
    silverCnh: ['白银折算', '元/千克', 2, silver, 'CNH'],
    ratio: ['金银比', '倍', 2, teal],
    goldSpread: ['黄金价差率', '%', 2, gold],
    silverSpread: ['白银价差率', '%', 2, silver],
  };
  const liveKeys = ['gold', 'autd', 'silver', 'agtd'];
  const ranges = { 1: '1月', 3: '3月', 12: '1年', 60: '5年' };
  let daily = {}, drivers = [], feed, period = 12, mode = 'returns', market = 'usd', group = '', currentDriver = '';
  const points = (key) => daily[key]?.points || [];
  const last = (key) => points(key).at(-1) || [];
  const change = (a, b) => valid(a) && valid(b) && b !== 0 ? 100 * (a / b - 1) : null;
  const rank = (key) => {
    const s = daily[key];
    if (!s?.rankCount) return '暂无分位';
    return `<span title="${esc(s.rankStart)} 至 ${last(key)[0]}，共 ${s.rankCount} 个样本">${valid(s.rank) ?
      `${esc(s.rankWindow)}分位 <strong>${fmt(s.rank, 1)}%</strong>` : '分位样本不足'}</span>`;
  };

  function windowed(rows, months) {
    if (!rows.length) return [];
    const end = new Date(rows.at(-1)[0]);
    const start = new Date(Date.UTC(end.getUTCFullYear(), end.getUTCMonth() - months + 1, 0));
    start.setUTCDate(Math.min(end.getUTCDate(), start.getUTCDate()));
    const floor = start.toISOString().slice(0, 10);
    return rows.filter(([day]) => day >= floor);
  }

  function spark(rows, color) {
    if (rows.length < 2) return '';
    const vs = rows.map((r) => r[1]), lo = Math.min(...vs), hi = Math.max(...vs);
    const path = vs.map((v, i) => `${i ? 'L' : 'M'}${(144*i/(vs.length-1)).toFixed(1)},${(hi === lo ? 20 : 36-32*(v-lo)/(hi-lo)).toFixed(1)}`).join('');
    return `<svg class="pm-spark" aria-hidden="true" viewBox="0 0 144 40" preserveAspectRatio="none">
      <path d="${path}V40H0Z" fill="${color}" opacity=".075"/>
      <path d="${path}" fill="none" stroke="${color}" stroke-width="1.6" vector-effect="non-scaling-stroke"/></svg>`;
  }

  function quotes() {
    $('#pm-quotes').innerHTML = liveKeys.map((key) => {
      const [name, , , color, venue] = products[key], s = daily[key];
      return `<button type="button" class="pm-card pm-price" data-pm-price="${key}" style="--metal:${color}" aria-label="查看${name}日线">
        <span class="pm-between"><strong>${name}</strong><small>${venue}</small></span>
        <span class="pm-tick"></span>
        <span class="pm-between pm-history"><span>${rank(key)}<small>${last(key)[0] ? '收盘 ' + last(key)[0] : esc(s?.reason || '等待日线')}</small></span>
        ${spark(points(key).slice(-60), color)}</span></button>`;
    }).join('');
    $('#pm-quotes').querySelectorAll('button').forEach((b) => b.onclick = () => {
      const id = b.dataset.pmPrice;
      mode = ['gold','autd'].includes(id) ? 'gold' : 'silver';
      market = ['gold','silver'].includes(id) ? 'usd' : 'td';
      renderPlot(true);
    });
    paint();
  }

  function paint() {
    let count = 0;
    for (const key of liveKeys) {
      const [, unit, dp] = products[key], [day, close] = last(key);
      const tick = feed?.current({ id: key, date: day });
      if (tick?.fresh) count++;
      const pct = tick ? tick.chgPct : change(close, points(key).at(-2)?.[1]);
      const stamp = tick ? `${tick.fresh ? '<i></i>实时' : '最近报价'} ${local(tick.time).slice(5)}` : day ? '日线 ' + day : '暂无报价';
      const el = $(`[data-pm-price="${key}"] .pm-tick`);
      if (!el) continue;
      const html = `<span class="pm-value">${fmt(tick?.price ?? close, dp)} <small>${unit}</small></span>
        <span class="pm-between"><b>${signed(pct)}</b><small>${stamp}</small></span>`;
      if (el.innerHTML !== html) el.innerHTML = html;
    }
    $('#pm-live').textContent = count ? `${count}/4 实时 · 北京时间` : '暂无实时报价';
  }

  function active(show, reload) {
    if (!show) { feed?.stop(); return; }
    if (!feed) {
      feed = marketQuotes.createMetalsFeed(paint);
      quotes();
      const btn = $('#pm-refresh');
      btn.onclick = async () => {
        btn.disabled = true;
        btn.textContent = '刷新中…';
        try { await Promise.all([feed.refresh(), reload()]); }
        finally { btn.disabled = false; btn.textContent = '刷新报价'; }
      };
    }
    feed.start();
  }

  // Markers use actual elapsed time. Each tooltip snaps to one recorded date.
  function draw(el, rows, lines) {
    if (rows.length < 2) {
      el.innerHTML = '<div class="pm-empty">至少需要两次有效观测才能画出走势。</div>';
      return;
    }
    const days = rows.map(([d]) => Date.parse(d)), span = days.at(-1) - days[0];
    const values = rows.flatMap((r) => r.slice(1));
    let lo = Math.min(...values), hi = Math.max(...values);
    const pad = (hi - lo || Math.abs(hi) * .05 || 1) * .09;
    lo -= pad; hi += pad;
    const x = (i) => 1000 * (days[i] - days[0]) / span;
    const y = (v) => (hi-v) / (hi-lo) * 230;
    const mid = new Date(days[0] + span/2).toISOString().slice(0, 10);
    const axis = [0,1,2,3,4].map((i) => {
      const v = hi - (hi-lo)*i/4;
      return `<span class="pm-grid" style="top:${i*25}%"><small>${fmt(v, lines[0].dp)}${lines[0].unit === '%' ? '%' : ''}</small></span>`;
    }).join('');
    const paths = lines.map((l, n) => {
      const d = rows.map((r, i) => `${i ? 'L' : 'M'}${x(i).toFixed(2)},${y(r[n+1]).toFixed(2)}`).join('');
      return `${lines.length === 1 ? `<path d="${d}V230H0Z" fill="${l.color}" opacity=".06"/>` : ''}
        <path d="${d}" fill="none" stroke="${l.color}" stroke-width="1.9" stroke-linejoin="round" vector-effect="non-scaling-stroke"/>`;
    }).join('');
    el.innerHTML = `<div class="pm-canvas" tabindex="0" role="slider" aria-label="${esc(lines.map((l) => l.name).join('、'))}，左右键查看各期读数"
      aria-valuemin="1" aria-valuemax="${rows.length}" aria-valuenow="${rows.length}">
      ${axis}${lo < 0 && hi > 0 ? `<span class="pm-zero" style="top:${y(0)/2.3}%"></span>` : ''}
      <svg viewBox="0 0 1000 230" preserveAspectRatio="none" aria-hidden="true">${paths}</svg>
      <span class="pm-guide" hidden></span><div class="pm-tip" hidden></div></div>
      <div class="pm-between pm-dates"><span>${rows[0][0]}</span>${rows.length > 2 ? `<span>${mid}</span>` : ''}<span>${rows.at(-1)[0]}</span></div>`;
    const area = el.querySelector('.pm-canvas'), tip = el.querySelector('.pm-tip'), guide = el.querySelector('.pm-guide');
    let at = rows.length - 1;
    function inspect(i) {
      at = i;
      const r = rows[i];
      const texts = lines.map((l, n) => `${l.name}  ${fmt(r[n+1], l.dp)}${l.unit}`);
      area.setAttribute('aria-valuenow', String(i+1));
      area.setAttribute('aria-valuetext', [r[0], ...texts].join('，'));
      tip.innerHTML = `<strong>${r[0]}</strong>${texts.map((s) => `<div>${esc(s)}</div>`).join('')}`;
      tip.hidden = guide.hidden = false;
      guide.style.left = x(i)/10 + '%';
      tip.style.left = Math.max(0, Math.min(area.clientWidth-tip.offsetWidth, x(i)/1000 * area.clientWidth + 9)) + 'px';
    }
    area.onpointerdown = area.onpointermove = (e) => {
      const rect = area.getBoundingClientRect(), t = days[0] + span * (e.clientX-rect.left)/rect.width;
      let i = days.findIndex((d) => d >= t);
      if (i === -1) i = rows.length - 1;
      if (i && t-days[i-1] < days[i]-t) i--;
      inspect(i);
    };
    area.onfocus = () => inspect(at);
    area.onblur = area.onpointerleave = () => { tip.hidden = guide.hidden = true; };
    area.onkeydown = (e) => {
      if (e.key === 'Escape') { area.onblur(); return; }
      const next = { ArrowLeft: at-1, ArrowRight: at+1, Home: 0, End: rows.length-1 }[e.key];
      if (!valid(next)) return;
      e.preventDefault();
      inspect(Math.max(0, Math.min(rows.length-1, next)));
    };
  }

  const controls = (items, selected, label) => `<div class="pm-options" role="group" aria-label="${label}">${
    Object.entries(items).map(([key, text]) =>
      `<button type="button" data-choice="${esc(key)}" aria-pressed="${String(selected) === key}">${esc(text)}</button>`).join('')}</div>`;
  const bind = (el, fn) => {
    el.querySelectorAll('[data-choice]').forEach((btn) => btn.onclick = () => {
      const key = btn.dataset.choice;
      fn(key);
      Array.from(el.querySelectorAll('[data-choice]')).find((b) => b.dataset.choice === key)?.focus({ preventScroll: true });
    });
  };
  const markets = { usd: '伦敦 · 美元', td: '上金所 · T+D', spot: '上金所 · 现货', cnh: '外盘 · 离岸折算' };
  const pairs = { usd: ['gold','silver'], td: ['autd','agtd'], spot: ['au9999','ag9999'], cnh: ['goldCnh','silverCnh'] };

  function renderPlot(scroll = false) {
    const el = $('#pm-plot');
    if (!el) return;
    const compare = mode === 'returns', spread = mode === 'spread';
    const keys = spread ? ['goldSpread', 'silverSpread'] : mode === 'ratio' ? ['ratio'] :
      compare ? pairs[market] : [pairs[market][mode === 'gold' ? 0 : 1]];
    const lines = keys.map((k) => {
      const [name, unit, dp, color] = products[k];
      return { name, color, dp: compare ? 2 : dp, unit: compare ? '%' : unit };
    });
    let rows = points(keys[0]);
    if (keys.length === 2) {
      const other = new Map(points(keys[1]));
      rows = rows.filter(([day]) => other.has(day)).map(([day,v]) => [day, v, other.get(day)]);
    }
    rows = windowed(rows, period);
    if (compare) rows = rows.map(([day,a,b]) => [day,change(a,rows[0][1]),change(b,rows[0][2])]);
    const end = compare && rows.length < 2 ? [] : rows.at(-1) || [];
    const selector = spread || mode === 'ratio' ? '' :
      `<select aria-label="报价市场">${Object.entries(markets).map(([k,v]) => `<option value="${k}" ${market === k ? 'selected' : ''}>${v}</option>`).join('')}</select>`;
    const legend = lines.map((l, i) => `<span><i style="background:${l.color}"></i>${l.name} <b>${compare || spread ?
      signed(end[i+1]) : fmt(end[i+1], l.dp) + ' ' + l.unit}</b></span>`).join('');
    const moves = !compare && !spread && rows.length > 1 ? `<span>区间 ${signed(change(end[1],rows[0][1]))}</span>` : '';
    const note = compare ? '从区间首个共同收盘日起算累计涨跌幅' : spread ? 'T+D 相对离岸折算价，正值表示境内较高' :
      mode === 'ratio' ? '1 盎司黄金可兑换的白银盎司数' : `${products[keys[0]][4]} · 日线收盘`;
    el.innerHTML = `<div class="pm-between pm-tools">${controls({returns:'涨跌对比',gold:'黄金',silver:'白银',ratio:'金银比',spread:'内外价差'},mode,'走势类型')}${selector}</div>
      <div class="pm-between pm-legend"><div>${legend}${moves}</div>${controls(ranges, period, '日线区间')}</div>
      <div class="pm-chart"></div><div class="pm-between pm-plot-note"><span>${note}</span><span>${rows.length} 个${keys.length > 1 ? '共同' : ''}观测日</span></div>`;
    const chart = el.querySelector('.pm-chart');
    if (rows.length) draw(chart, rows, lines);
    else chart.innerHTML = `<div class="pm-empty">${esc(keys.map((k) => daily[k]?.reason).find(Boolean) || '缺少共同收盘日')}，暂时无法绘制对比曲线。</div>`;
    bind(el, (key) => { if (ranges[key]) period = Number(key); else mode = key; renderPlot(); });
    const select = el.querySelector('select');
    if (select) select.onchange = () => {
      market = select.value;
      renderPlot();
      el.querySelector('select').focus({ preventScroll: true });
    };
    if (scroll && el.getBoundingClientRect().bottom > window.innerHeight) el.scrollIntoView({ block: 'start' });
  }

  function comparison() {
    const [day, ratio] = last('ratio');
    const fx = new Map(drivers.find((d) => d.id === 'usdcnh')?.points || []);
    const rows = [['黄金','gold','autd','au9999'], ['白银','silver','agtd','ag9999']].map(([name,k,td,spot]) => {
      const dp = k === 'gold' ? 2 : 0, unit = products[td][1];
      const [d, spread] = last(k+'Spread'), [cd, converted] = last(k+'Cnh');
      const ref = d ? points(k+'Cnh').find(([date]) => d === date)?.[1] : converted;
      const localPrice = d ? points(td).find(([date]) => d === date)?.[1] : null;
      const rate = fx.get(d || cd);
      return `<div class="pm-parity">
        <div class="pm-between"><strong>${name} <small>${unit}</small></strong><small>${d ? '共同日 '+d : '缺少共同日'}</small></div>
        <div class="pm-cols">
          <span>延期收盘<b>${fmt(localPrice,dp)}</b></span>
          <span>外盘折算<b>${fmt(ref,dp)}</b></span>
          <span>价差率<b>${signed(spread)}</b></span>
        </div>
        ${rate ? `<div class="pm-between pm-spot"><span>USD/CNH ${fmt(rate,4)}</span><span>${valid(localPrice) && valid(ref) ? '价差 '+signed(localPrice-ref,dp,' '+unit) : ''}</span></div>` : ''}
        <div class="pm-between pm-spot"><span>${products[spot][0]} 现货 ${fmt(last(spot)[1],dp)}</span><span>${last(spot)[0] || '暂无日线'}</span></div>
        ${!d && cd ? `<small>折算日 ${cd}</small>` : ''}
      </div>`;
    }).join('');
    return `<button class="pm-ratio" type="button"><span class="pm-between"><strong>金银比</strong><small>${day || '缺少共同日'}</small></span>
        <span class="pm-between"><b>${fmt(ratio)}</b>${spark(points('ratio').slice(-60), teal)}${rank('ratio')}</span></button>
      <div class="pm-between"><h3>内外盘对照</h3><button type="button" class="pm-link" id="pm-spread">价差走势 ↗</button></div>
      ${rows}<small class="pm-caution">按同日 USD/CNH 折算，未扣税费，不同市场收盘时间有差异。</small>`;
  }

  function delta(d) {
    const [day, value] = d.points.at(-1) || [], prev = d.points.at(-2);
    if (!prev) return '';
    const diff = value - prev[1];
    const move = d.unit === '%' && d.frequency === 'day' ? signed(diff*100, 0, ' bp')
      : d.unit === '%' ? signed(diff, d.digits, ' 个百分点')
      : ['dxy','usdcnh','oil'].includes(d.id) ? signed(change(value, prev[1])) : signed(diff, d.digits, ' '+esc(d.unit));
    const stamp = d.frequency === 'month' ? prev[0].slice(0,7) : day.slice(0,4) === prev[0].slice(0,4) ? prev[0].slice(5) : prev[0];
    return `较 ${stamp}  ${move}`;
  }

  function driverCard(d) {
    const [day, v] = d.points.at(-1) || [], monthly = d.frequency === 'month';
    const color = group === '美元与利率' ? silver : group === '资金与持仓' ? gold : teal;
    const links = d.links ? ['gold','silver'].map((k) => {
      const r = d.links[k];
      return `<span>${k === 'gold' ? '黄金' : '白银'} <b>${valid(r?.value) ? fmt(r.value) : '—'}</b></span>`;
    }).join('') : '';
    const active = d.id === currentDriver, rows = windowed(d.points, monthly ? 60 : 12);
    return `<article class="pm-card pm-factor" data-factor="${esc(d.id)}">
      <div class="pm-between"><h4>${esc(d.name)}</h4><small>${day ? monthly ? day.slice(0,7) : day : '暂缺'}</small></div>
      ${day ? `<div class="pm-between pm-observation"><span><strong>${fmt(v,d.digits)}<small> ${esc(d.unit)}</small></strong>
        <small>${delta(d)}</small></span>${spark(rows, color)}</div>` : `<p class="pm-muted">${esc(d.reason)}</p>`}
      <p>${esc(d.note)}</p>
      <div class="pm-between pm-factor-foot"><span>${links ? `联动 ${links}` : esc(d.source)}</span>
        ${d.points.length > 1 ? `<button type="button" class="pm-link" data-detail="${esc(d.id)}" aria-expanded="${active}">${active ? '收起' : '查看走势'} ${active ? '−' : '+'}</button>` : ''}</div>
      ${active ? `<div class="pm-detail"><small>${esc(d.source)} · ${esc(d.unit)} · ${d.points.length} 期</small><div class="pm-chart"></div>
        ${d.links ? Object.entries(d.links).map(([k, r]) => `<small>${k === 'gold' ? '黄金' : '白银'}联动 · ${r ? r.start+' 至 '+r.end : '有效样本不足或变动为常数'}</small>`).join('') : ''}</div>` : ''}
      </article>`;
  }

  function factors() {
    const el = $('#pm-drivers');
    const groups = [...new Set(drivers.map((d) => d.group))];
    if (!groups.includes(group)) group = groups[0];
    const show = drivers.filter((d) => d.group === group);
    el.innerHTML = `<div class="pm-between pm-section"><h3>影响因素</h3>${controls(Object.fromEntries(groups.map((g) => [g,g])), group, '指标类别')}</div>
      <div class="pm-factors">${show.map(driverCard).join('')}</div>
      ${show.some((d) => d.links) ? '<p class="pm-credit">联动显示美元金银与各指标最近 60 段共同日期变动的相关系数。越接近 +1 越同步，越接近 −1 越反向。展开走势可查看统计区间。</p>' : ''}`;
    bind(el, (key) => { group = key; currentDriver = ''; factors(); });
    el.querySelectorAll('[data-detail]').forEach((btn) => btn.onclick = () => {
      const key = btn.dataset.detail;
      currentDriver = currentDriver === key ? '' : key;
      factors();
      el.querySelector(`[data-detail="${key}"]`)?.focus({preventScroll: true});
    });
    const d = show.find((item) => item.id === currentDriver);
    if (d && el.querySelector('.pm-chart')) draw(el.querySelector('.pm-chart'), d.points, [{ name:d.name, unit:d.unit, dp:d.digits, color:teal }]);
  }

  function render(el, data) {
    daily = data.series;
    drivers = data.drivers;
    const stamp = Date.parse(data.updatedAt);
    $('#metals-date').textContent = valid(stamp) ? '日线同步 ' + local(stamp).slice(5,16) : '日线待同步';
    quotes();
    const warnings = [...new Set(Object.values(daily).map((d) => d.warning).filter(Boolean))];
    const items = data.news.map(({time, url, topic, title}) => {
      const text = url?.startsWith('https://') ? `<a href="${esc(url)}" target="_blank" rel="noopener noreferrer">${esc(title)}</a>` : esc(title);
      return `<li><time>${esc(time)}</time><span>${esc(topic)}</span><div>${text}</div></li>`;
    });
    el.innerHTML = `${warnings.length ? `<p class="reading-warning">${esc(warnings.join('，'))}</p>` : ''}
      <div class="pm-analysis"><article class="pm-card" id="pm-plot"></article><aside class="pm-card">${comparison()}</aside></div>
      <section id="pm-drivers"></section>
      <section class="pm-card pm-news"><div class="pm-between"><h3>政策、地缘与金银快讯</h3><small>新浪财经 · 近一周 · 北京时间</small></div>
        ${items.length ? `<ul>${items.join('')}</ul>` : `<p class="pm-muted">${esc(data.newsReason || '暂无匹配快讯')}</p>`}</section>`;
    $('#pm-notice').hidden = !data.nyfedNotice;
    $('#pm-notice').textContent = data.nyfedNotice || '';
    $('#pm-spread').onclick = () => { mode = 'spread'; renderPlot(true); };
    $('.pm-ratio').onclick = () => { mode = 'ratio'; renderPlot(true); };
    renderPlot();
    factors();
  }

  return { active, render };
})();
