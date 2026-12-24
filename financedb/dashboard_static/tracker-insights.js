'use strict';

(() => {
  const $ = name => document.getElementById('tk-' + name);
  const {iso} = window.trackerModel;
  const tone = v => v>0 ? 'tk-positive' : v<0 ? 'tk-negative' : '';
  const number = (v, unit='', digits=2, sign=true) => Number.isFinite(v)
    ? (sign && v>0 ? '+' : '') + v.toLocaleString('zh-CN', {minimumFractionDigits:digits, maximumFractionDigits:digits}) + unit : '—';
  const element = (tag, text, cls='') => {
    const el = document.createElement(tag);
    el.className = cls;
    el.textContent = text;
    return el;
  };
  let data;
  const controls = [...$('periods').children];
  const short = day => iso(day).slice(5);
  function directions(period) {
    controls.forEach(b => b.setAttribute('aria-pressed',String(Number(b.value)===period)));
    const groups = [...data.groups].sort((a,b) => (b.totals[period]??-Infinity)-(a.totals[period]??-Infinity));
    const max = Math.max(...groups.map(row => Math.abs(row.totals[period])));
    $('directions').replaceChildren(...groups.map(row => {
      const v = row.totals[period];
      const item = element('div','','tk-group');
      const label = element('span',row.index);
      label.append(element('small',row.count+' 只'));
      const rail = element('div','','tk-rail');
      const bar = element('i','',tone(v));
      bar.style.width = (max ? Math.abs(v)/max*50 : 0) + '%';
      rail.append(bar);
      item.append(label,rail,element('b',number(v),tone(v)));
      return item;
    }));
    const first = data.flows.at(-period)?.day;
    $('groups-date').textContent = first && period>1 ? short(first)+' 至 '+short(data.day) : iso(data.day);
  }
  controls.forEach(b => b.onclick = () => directions(Number(b.value)));

  function trend(rows) {
    const box = $('trend');
    const max = Math.max(...rows.map(row => Math.abs(row.value)));
    box.replaceChildren(...rows.map(({value}) => {
      const column = element('div','','tk-column');
      const bar = element('i','',tone(value));
      if (value !== null) bar.style.height = Math.max(0.7, max ? Math.abs(value)/max*48 : 0)+'%';
      column.append(bar);
      return column;
    }));
    box.setAttribute('aria-valuemin', '1');
    box.setAttribute('aria-valuemax', rows.length);
    let current = rows.length-1;
    function inspect(i) {
      box.children[current].classList.remove('selected');
      current = Math.max(0, Math.min(rows.length-1,i));
      box.children[current].classList.add('selected');
      const {day, value} = rows[current];
      $('trend-date').textContent = iso(day);
      $('trend-value').textContent = number(value,' 亿');
      $('trend-value').className = tone(value);
      box.setAttribute('aria-valuenow', current+1);
      box.setAttribute('aria-valuetext', iso(day)+' '+number(value,' 亿元'));
    }
    inspect(current);
    box.onpointermove = box.onpointerdown = event => {
      const rect = box.getBoundingClientRect();
      inspect(Math.floor((event.clientX-rect.left)*rows.length/rect.width));
    };
    box.onpointerleave = event => { if (event.pointerType==='mouse') inspect(rows.length-1); };
    box.onkeydown = event => {
      const keys = {ArrowLeft:current-1, ArrowRight:current+1, Home:0, End:rows.length-1};
      if (Object.hasOwn(keys,event.key)) { event.preventDefault(); inspect(keys[event.key]); }
    };
    $('trend-range').replaceChildren(element('span',short(rows[0].day)),element('span',short(rows.at(-1).day)));
  }

  function performance() {
    const {events,study,eligible} = data;
    $('events').hidden = !eligible.length;
    if (!eligible.length) return;
    const last = events.at(-1);
    $('events-range').textContent = iso(eligible[0])+' 至 '+iso(eligible.at(-1))+' · '+eligible.length+' 日';
    $('event-summary').textContent = '成交额 ≥ 20 日均额的 1.8 倍，且当日净申购为正 · 共 '+events.length+' 次' +
      (last ? ' · 最近一次 '+iso(last.day) : '');
    $('study').closest('table').hidden = !last;
    $('study').replaceChildren(...study.map(row => {
      const tr = element('tr','');
      tr.append(element('td',row.days+' 日'),element('td',row.count+' 次'),
        element('td',number(row.mean,'%'),tone(row.mean)),element('td',number(row.winRate,'%',1,false)),
        element('td',number(row.drawdown,'%')));
      return tr;
    }));
  }

  function render(next) {
    data = next;
    $('money').hidden = $('events').hidden = !data;
    if (!data) return;
    $('money-date').textContent = '截至 '+iso(data.day)+' · 亿元';
    $('money-totals').replaceChildren(...[1,5,20,60].map(n => {
      const item = element('div',n===1?'单日':'近 '+n+' 日');
      const v = data.totals[n];
      item.append(element('strong',number(v),tone(v)));
      return item;
    }));
    $('percentile').textContent = number(data.percentile,'%',1,false);
    $('percentile-range').textContent = iso(data.start)+' 起 · '+data.sampleCount+' 日';
    trend(data.flows.slice(-60));
    directions(Number(controls.find(b => b.getAttribute('aria-pressed')==='true').value));
    performance();
  }
  window.trackerInsights = {render};
})();
