// Only dated, complete share counts enter the tracker. Today's quote never fills a historical hole.
(() => {
  'use strict';
  const windows = [[60, '近3月'], [120, '近6月'], [242, '近1年']];
  const views = new WeakMap();
  const orange = '#fe6d1d', red = '#ff2525', blue = '#0274f4';
  let nextId = 0;

  const iso = day => day.slice(0, 4) + '-' + day.slice(4, 6) + '-' + day.slice(6);
  function validDay(day) {
    if (!/^\d{8}$/.test(day)) return false;
    const date = new Date(iso(day) + 'T00:00:00Z');
    return Number.isFinite(date.getTime()) && date.toISOString().startsWith(iso(day)) &&
      date.getUTCDay() !== 0 && date.getUTCDay() !== 6;
  }
  function shareCount(value) {
    if (typeof value === 'string' && /^\d+(\.\d+)?$/.test(value)) value = Number(value);
    if (!Number.isFinite(value)) return null;
    const count = Math.round(value * 1e8);
    return Number.isSafeInteger(count) && count > 0 ? count : null;
  }
  function observations(data) {
    const history = data.shares_history || {};
    const codes = (Array.isArray(data.items) ? data.items : []).filter(i => i?.group === 'core')
      .map(i => String(i.code));
    if (!codes.length || new Set(codes).size !== codes.length || codes.some(c => !/^\d{6}$/.test(c))) return [];
    const available = Object.keys(history).filter(validDay).sort();
    if (!available.length) return [];
    const cutoff = validDay(String(data.latest_share_date)) ? String(data.latest_share_date) : available.at(-1);
    const calendar = new Set((Array.isArray(data.sessions) ? data.sessions : []).map(String).filter(validDay));
    const dates = [...new Set([...available, ...calendar, cutoff])].sort()
      .filter(d => d >= available[0] && d <= cutoff).slice(-243);
    return dates.map((day, i) => {
      // Do all additions/subtractions in whole shares to avoid phantom changes from float rounding.
      const values = codes.map(code => shareCount(history[day]?.[code]));
      const total = values.includes(null) ? null : values.reduce((a, b) => a + b, 0);
      const sum = Number.isSafeInteger(total) ? total : null;
      const prev = dates[i - 1];
      // Without a calendar, only consecutive weekdays and Fri → Mon are unambiguous.
      const adjacent = !prev || (data.calendar_verified !== false && calendar.has(prev) && calendar.has(day)) ||
        Date.parse(iso(day)) - Date.parse(iso(prev)) === (new Date(iso(prev)).getUTCDay() === 5 ? 3 : 1) * 86400000;
      return {day, sum, adjacent, count: codes.length};
    });
  }

  function series(rows, size, line) {
    const days = rows.slice(-size - 1);
    const base = days.find(d => d.sum !== null);
    const points = days.map((d, i) => {
      const previous = days[i - 1];
      let value = null;
      if (d.sum !== null) {
        if (line) value = 100 * (d.sum / base.sum);
        else if (d.adjacent && previous?.sum != null) value = (d.sum - previous.sum) / 1e8;
      }
      return {day: d.day, value: Number.isFinite(value) ? value : null, adjacent: d.adjacent};
    });
    return {base, points: line ? points : points.slice(1)};
  }

  function html(tag, cls, text) {
    const el = document.createElement(tag);
    el.className = cls;
    if (text !== undefined) el.textContent = text;
    return el;
  }
  function svg(parent, tag, attrs, text) {
    const el = document.createElementNS('http://www.w3.org/2000/svg', tag);
    for (const [name, value] of Object.entries(attrs)) el.setAttribute(name, String(value));
    if (text !== undefined) el.textContent = text;
    parent.append(el);
    return el;
  }
  function signed(v) {
    if (v && Math.abs(v) < 0.005) return v > 0 ? '增加不足 0.01' : '减少不足 0.01';
    return (v > 0 ? '+' : '') + v.toFixed(2);
  }
  function reading(point, line) {
    if (point.value === null) return line ? '份额数据不全' : '缺少可比数据';
    return line ? '指数 ' + point.value.toFixed(2) + ' · 较基期 ' + signed(point.value - 100) + '%' :
      '份额变化 ' + signed(point.value) + ' 亿份';
  }
  function ceiling(max) {
    if (!max) return 1;
    const power = 10 ** Math.floor(Math.log10(max));
    return power * [1, 2, 2.5, 5, 10].find(x => x * power >= max);
  }

  function draw(box, points, line, id) {
    const width = Math.max(248, Math.round(box.clientWidth || 560));
    const height = Math.min(306, Math.max(195, Math.round(width * 232 / 560)));
    const left = width < 380 ? 40 : 48, right = width - 12, top = 18, bottom = height - 26;
    const n = points.length, step = (right - left) / (line ? n - 1 : n);
    const x = i => left + (i + (line ? 0 : 0.5)) * step;
    const values = points.map(p => p.value).filter(Number.isFinite);
    let high, low;
    if (line) {
      low = Math.min(...values);
      high = Math.max(...values);
      const pad = Math.max(0.6, (high - low) * 0.18);
      low -= pad;
      high += pad;
    } else {
      high = ceiling(Math.max(...values.map(Math.abs)));
      low = -high;
    }
    const y = value => top + (high - value) / (high - low) * (bottom - top);
    const root = svg(box, 'svg', {viewBox: '0 0 ' + width + ' ' + height, 'aria-hidden': true});
    svg(root, 'text', {x: 4, y: 11}, line ? '指数' : '亿份');
    for (let i = 0; i <= 4; i++) {
      const value = high - (high - low) * i / 4;
      svg(root, 'line', {x1:left, x2:right, y1:y(value), y2:y(value), stroke:value === 0 ? '#c7c7c7' : '#ececec'});
      const label = line ? value.toFixed(1) : String(Number(value.toPrecision(4)));
      svg(root, 'text', {x:left - 6, y:y(value) + 4, 'text-anchor':'end'}, label);
    }
    const ticks = Math.min(n, Math.max(2, Math.floor((right - left) / 68)));
    for (let t = 0; t < ticks; t++) {
      const i = Math.round(t * (n - 1) / (ticks - 1 || 1)), day = points[i].day;
      svg(root, 'text', {x:x(i), y:height - 6, 'text-anchor':t === 0 ? 'start' : t === ticks - 1 ? 'end' : 'middle'},
        n > 200 ? day.slice(2, 4) + '/' + day.slice(4, 6) : iso(day).slice(5));
    }

    if (line) {
      const gradient = svg(svg(root, 'defs', {}), 'linearGradient', {id, x1:'0%', x2:'0%', y1:'0%', y2:'100%'});
      svg(gradient, 'stop', {offset:'0%', 'stop-color':orange, 'stop-opacity':0.25});
      svg(gradient, 'stop', {offset:'100%', 'stop-color':orange, 'stop-opacity':0});
      svg(root, 'line', {x1:left, x2:right, y1:y(100), y2:y(100), stroke:'#aaa', 'stroke-dasharray':'4 4'});
      svg(root, 'text', {x:right, y:y(100)-5, 'text-anchor':'end'}, '基期 100');
      const segments = [];
      points.forEach((p, i) => {
        if (p.value === null) return;
        if (!i || !p.adjacent || points[i - 1].value === null) segments.push([]);
        segments.at(-1).push([x(i), y(p.value)]);
      });
      for (const segment of segments) {
        const path = 'M' + segment.join(' L');
        if (segment.length > 1) {
          svg(root, 'path', {d:path + ' L' + segment.at(-1)[0] + ',' + bottom + ' L' + segment[0][0] + ',' + bottom + ' Z',
                            fill:'url(#' + id + ')'});
          svg(root, 'path', {d:path, fill:'none', stroke:orange, 'stroke-width':2, 'stroke-linejoin':'round'});
        }
        for (const [cx, cy] of n <= 70 ? segment : [segment.at(-1)]) {
          svg(root, 'circle', {cx, cy, r:3, fill:orange, stroke:'#fff', 'stroke-width':1.3});
        }
      }
    } else {
      const w = Math.min(34, step * (n > 140 ? 0.78 : 0.62));
      points.forEach(({value}, i) => {
        if (value === null) return;
        const h = Math.max(0.85, Math.abs(y(value) - y(0)));
        svg(root, 'rect', {x:x(i)-w/2, y:value > 0 ? y(0)-h : y(0), width:w, height:h, rx:w > 3 ? 1 : 0,
                           fill:value === 0 ? '#aaa' : value > 0 ? red : blue});
      });
    }
    const cursor = svg(root, 'line', {y1:top, y2:bottom, stroke:'#8c939d', 'stroke-dasharray':'3 3', visibility:'hidden'});
    const tip = html('div', 'tc-tip');
    tip.hidden = true;
    tip.setAttribute('aria-hidden','true');
    box.append(tip);
    let focus = n - 1;
    const label = i => iso(points[i].day) + ' · ' + reading(points[i], line);
    box.tabIndex = 0;
    box.setAttribute('role', 'slider');
    box.setAttribute('aria-label', (line ? '份额指数' : '每日份额变化') + '，按左右方向键查看各日读数');
    box.setAttribute('aria-valuemin', '1');
    box.setAttribute('aria-valuemax', String(n));
    function select(i, visible = true) {
      focus = Math.max(0, Math.min(n - 1, i));
      box.setAttribute('aria-valuenow', String(focus + 1));
      box.setAttribute('aria-valuetext', label(focus));
      if (!visible) return;
      const px = x(focus);
      cursor.setAttribute('x1', px);
      cursor.setAttribute('x2', px);
      cursor.setAttribute('visibility', 'visible');
      tip.textContent = iso(points[focus].day) + '\n' + reading(points[focus], line);
      tip.hidden = false;
      tip.style.left = Math.max(0, Math.min(box.clientWidth - tip.offsetWidth,
        px * box.clientWidth / width - tip.offsetWidth / 2)) + 'px';
      tip.style.top = (points[focus].value !== null && y(points[focus].value) < height / 2 ? 59 : 4) + '%';
    }
    select(focus, false);
    const hide = () => { tip.hidden = true; cursor.setAttribute('visibility', 'hidden'); };
    box.onpointerdown = box.onpointermove = event => {
      const rect = root.getBoundingClientRect();
      if (!rect.width) return;
      const u = ((event.clientX - rect.left) * width / rect.width - left) / step;
      select(line ? Math.round(u) : Math.floor(u));
    };
    box.onpointerleave = event => { if (event.pointerType !== 'touch') hide(); };
    box.onblur = box.onpointercancel = hide;
    box.onfocus = () => select(focus);
    box.onkeydown = event => {
      const keys = {ArrowLeft:focus - 1, ArrowRight:focus + 1, Home:0, End:n - 1};
      if (event.key === 'Escape') hide();
      else if (Object.hasOwn(keys, event.key)) { event.preventDefault(); select(keys[event.key]); }
    };
  }

  function createCard(line) {
    const card = html('section', 'tc-card');
    const header = html('div', 'tc-header');
    const title = line ? '汪汪队加仓指数估算' : '汪汪队每日份额变化估算';
    const controls = html('div', 'tc-periods');
    controls.setAttribute('role', 'group');
    controls.setAttribute('aria-label', title + '区间');
    header.append(html('h3', '', title), controls);
    const sub = html('div', 'tc-sub', line ? '区间首个完整交易日 = 100 · 跟踪总份额的相对变化' :
      '单位为亿份 · 红色表示份额增加，蓝色表示份额减少');
    const note = html('div', 'tc-note');
    const id = 'tracker-curve-' + (++nextId);
    let rows = [], size = 242, box = html('div', 'tc-plot');
    card.append(header, sub, box, note);
    const buttons = windows.map(([n, name]) => {
      const button = html('button', '', name);
      button.type = 'button';
      button.onclick = () => { size = n; paint(); };
      controls.append(button);
      return button;
    });
    function paint() {
      buttons.forEach((b, i) => b.setAttribute('aria-pressed', String(size === windows[i][0])));
      const current = html('div', 'tc-plot');
      box.replaceWith(current);
      box = current;
      const {base, points} = series(rows, size, line);
      const valid = points.filter(p => p.value !== null);
      const gaps = points.length - valid.length;
      if (valid.length < (line ? 2 : 1)) {
        box.append(html('div', 'tc-empty', line ? '至少需要两个份额齐全的交易日' : '暂无连续两个交易日的完整份额'));
        note.textContent = '待重点 ETF 份额齐全后再计算，缺少的份额不按零处理。';
        return;
      }
      draw(box, points, line, id);
      const last = points.at(-1);
      const start = line ? base.day : rows.at(-1 - points.length).day;
      const caption = iso(start) + ' 至 ' + iso(last.day) + ' · ' + reading(last, line);
      const formula = line ? '以首个完整交易日的总份额为基准。指数仅反映份额变化，不能据此确认机构持仓。' :
        base.count + ' 只重点 ETF 的总份额与上一交易日之差。份额变化可能来自不同投资者的申赎或基金份额折算。';
      const missing = gaps || points.some((p, i) => i && !p.adjacent);
      const coverage = valid.length + '/' + points.length + (line ? ' 日有完整份额' : ' 日可比');
      note.replaceChildren(html('strong', '', caption), html('div', '', coverage + '。' + formula +
        (missing ? ' 数据缺失或交易日无法核实处留空。' : '')));
    }
    let measured;
    if (window.ResizeObserver) {
      new window.ResizeObserver(([entry]) => {
        const width = Math.round(entry.contentRect.width);
        if (width > 0 && width !== measured) { measured = width; paint(); }
      }).observe(card);
    }
    return {card, update(data) {rows = data; paint();}};
  }

  window.renderTrackerCharts = (root, data) => {
    if (!root) return;
    if (!views.has(root) || !root.querySelector('.tc-layout')) {
      const charts = [createCard(false), createCard(true)];
      const layout = html('div', 'tc-layout');
      layout.append(...charts.map(chart => chart.card));
      root.replaceChildren(layout);
      views.set(root, {charts});
    }
    const rows = observations(data || {});
    // Quote-only refreshes must not discard a user's keyboard focus or current reading.
    const view = views.get(root);
    const fingerprint = JSON.stringify(rows);
    if (view.fingerprint === fingerprint) return;
    view.fingerprint = fingerprint;
    for (const chart of view.charts) chart.update(rows);
  };
})();
