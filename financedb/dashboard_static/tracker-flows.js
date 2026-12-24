'use strict';

// End-of-day subscriptions use only the dashboard's dated fund observations.
// Neither intraday trades nor the reference snapshot supply missing balances.
(() => {
  const periods = [5, 20, 60];
  const positive = x => Number.isFinite(x) && x > 0;
  const mean = xs => xs.length ? xs.reduce((a, b) => a + b, 0) / xs.length : null;
  const yi = cents => Number.isFinite(cents) ? cents / 1e10 : null;
  const sum = xs => xs.length && xs.every(Number.isFinite) ? xs.reduce((a, b) => a + b, 0) : null;

  function adjacent(prev, day) {
    const date = d => Date.UTC(+d.slice(0, 4), +d.slice(4, 6) - 1, +d.slice(6));
    const before = date(prev);
    return date(day) - before === (new Date(before).getUTCDay() === 5 ? 3 : 1) * 86400000;
  }

  function observations(codes, history) {
    const {shares_history: shares = {}, nav_history: nav = {}, hs300 = {}, daily = {}} = history;
    const dates = history.sessions?.length ? history.sessions : Object.keys(shares).sort();
    const volumes = codes.map(code => new Map((daily[code] || []).map(row => [row.date, row.amount_yi])));
    return dates.map((day, i) => {
      const prev = dates[i - 1];
      const linked = i > 0 && (history.calendar_verified === true || adjacent(prev, day));
      const cents = {};
      for (const code of codes) {
        const a = shares[prev]?.[code], b = shares[day]?.[code], price = nav[day]?.[code];
        // Whole units and cents keep offsetting purchases/redemptions exactly flat.
        cents[code] = linked && positive(a) && positive(b) && positive(price)
          ? Math.round((Math.round(b * 1e8) - Math.round(a * 1e8)) * price * 100) : null;
      }
      const amount = sum(volumes.map(series => {
        const v = series.get(day);
        return Number.isFinite(v) && v >= 0 ? Math.round(v * 1e8) : null;
      }));
      return {day, linked, cents, value: yi(sum(Object.values(cents))), amount, close: hs300[day]};
    });
  }

  function totals(rows, codes) {
    const amounts = rows.slice(-60).map(row => sum(codes.map(code => row.cents[code])));
    return Object.fromEntries([1, ...periods].map(n =>
      [n, amounts.length < n ? null : yi(sum(amounts.slice(-n)))]));
  }

  function signals(rows, start) {
    const events = [], eligible = [];
    for (let i = Math.max(20, start); i < rows.length; i++) {
      const {day, value, amount} = rows[i];
      if (value === null || amount === null || !rows.slice(i - 19, i + 1).every(row => row.linked)) continue;
      const prior = sum(rows.slice(i - 20, i).map(row => row.amount));
      if (!(prior > 0)) continue;
      eligible.push(day);
      const ratio = amount * 20 / prior;
      if (value > 0 && ratio >= 1.8) events.push({day, ratio, value});
    }
    return {events, eligible};
  }

  function outcomes(rows, events, days) {
    const returns = [], drawdowns = [];
    for (const event of events) {
      const i = rows.findIndex(row => row.day === event.day);
      const path = rows.slice(i, i + days + 1);
      if (path.length !== days + 1 || !path.every((row, j) => positive(row.close) && (!j || row.linked))) continue;
      let peak = path[0].close, drawdown = 0;
      for (const {close} of path) {
        peak = Math.max(peak, close);
        drawdown = Math.min(drawdown, close / peak - 1);
      }
      returns.push(100 * (path[days].close / path[0].close - 1));
      drawdowns.push(100 * drawdown);
    }
    const count = returns.length;
    return {days, count, mean: mean(returns), drawdown: mean(drawdowns),
            winRate: count ? 100 * returns.filter(v => v > 0).length / count : null};
  }

  function analyze(items, history = {}) {
    const core = items.filter(item => item.group === 'core');
    const codes = core.map(item => item.code);
    const groups = new Map();
    for (const {index, code} of core) {
      if (!groups.has(index)) groups.set(index, []);
      groups.get(index).push(code);
    }
    const rows = observations(codes, history);
    rows.length = rows.findLastIndex(row => row.value !== null) + 1;
    const latest = rows.at(-1);
    const first = Math.max(rows.length - 242, rows.findIndex(row => row.value !== null), 0);
    const flows = rows.slice(first).map(({day, value}) => ({day, value}));
    const valid = flows.filter(row => row.value !== null);
    const {events, eligible} = signals(rows, first);
    return {
      day: latest?.day ?? null, start: flows[0]?.day ?? null, totals: totals(rows, codes),
      groups: Array.from(groups, ([index, members]) =>
        ({index, count: members.length, totals: totals(rows, members)})),
      byCode: Object.fromEntries(codes.map(code => [code, yi(latest?.cents[code])])),
      flows, sampleCount: valid.length,
      percentile: latest ? 100 * valid.filter(row => row.value <= latest.value).length / valid.length : null,
      eligible, events, study: periods.map(days => outcomes(rows, events, days)),
    };
  }

  const api = {analyze};
  if (typeof window !== 'undefined') window.trackerFlows = api;
  if (typeof module !== 'undefined') module.exports = api;
})();
