'use strict';

// Tencent replies with JS assignments. Decode them as inert text on the existing CSP origin.
(() => {
  const allowed = new Set([
    'sh510300', 'sh510310', 'sh510050', 'sh510330', 'sz159919', 'sh512100',
    'sh588080', 'sz159915', 'sh510500', 'sz159845', 'sh560010', 'sh510180',
    'sz159629', 'sh510230', 'sz159922', 'sh512500', 'sh515800', 'sz159952',
    'sh588050', 'sz159901', 'sh588000', 'sh512050', 'sz159338', 'sz159339',
  ]);
  const UTC8 = 8 * 3600000, INTERVAL = 20000, MAX_AGE = 240000, TIMEOUT = 5000;

  function trading(ms) {
    const local = new Date(ms + UTC8);
    const minutes = local.getUTCHours() * 60 + local.getUTCMinutes();
    return local.getUTCDay() % 6 !== 0 &&
      ((minutes >= 570 && minutes < 690) || (minutes >= 780 && minutes < 900));
  }

  function marketTime(ts) {
    const parts = /^(\d{4})(\d\d)(\d\d)(\d\d)(\d\d)(\d\d)$/.exec(ts);
    if (!parts) return null;
    const [, y, m, d, hh, mm, ss] = parts;
    const wall = y + '-' + m + '-' + d + 'T' + hh + ':' + mm + ':' + ss;
    const utc = Date.parse(wall + 'Z');
    return Number.isFinite(utc) && new Date(utc).toISOString().startsWith(wall) ? utc - UTC8 : null;
  }

  function number(raw, signed = false) {
    if (!/^-?\d{1,15}(?:\.\d{1,10})?$/.test(raw)) return null;
    return signed || +raw >= 0 ? +raw : null;
  }

  function parse(text, tcodes, now) {
    const received = {}, seen = new Set();
    for (const line of text.split(/[;\r\n]/)) {
      const match = /^\s*v_((?:sh|sz)\d{6})="([^"]+)"\s*$/.exec(line);
      if (!match || !tcodes.has(match[1])) continue;
      const tcode = match[1], code = tcode.slice(2);
      if (seen.has(code)) {
        delete received[code];
        continue;
      }
      seen.add(code);
      const f = match[2].split('~');
      if (f[2] !== code) continue;
      const ts = f[30], time = marketTime(ts);
      const price = number(f[3]), prev = number(f[4]), amount = number(f[37]);
      if (time === null || time > now + 30000 || !price || !prev || amount === null) continue;
      // Lots (6/7/8), 10k CNY (37), 100m CNY (45) and individual units (72).
      // Missing optional values must not become measured zeroes.
      const shares = number(f[72]) || null;
      received[code] = {
        code, tcode, ts, date: ts.slice(0, 8), price, prev_close: prev,
        pct: number(f[32], true) ?? (price / prev - 1) * 100,
        volume_lots: number(f[6]), outer_lots: number(f[7]), inner_lots: number(f[8]),
        amount_wan: amount, amount_yi: amount / 1e4, turnover: number(f[38]),
        mktcap_yi: number(f[45]) || null, shares, shares_yi: shares ? shares / 1e8 : null,
      };
    }
    return received;
  }

  async function read(symbols, signal) {
    const response = await fetch('https://qt.gtimg.cn/q=' + symbols.join(','), {
      signal, credentials: 'omit', cache: 'no-store', redirect: 'error', referrerPolicy: 'no-referrer',
    });
    if (!response.ok) throw new Error();
    const bytes = await response.arrayBuffer();
    if (bytes.byteLength > 256 * 1024) throw new Error();
    return new TextDecoder('gb18030').decode(bytes);
  }

  function createFeed(tcodes, onUpdate) {
    if (!Array.isArray(tcodes) || !tcodes.length || tcodes.length > allowed.size ||
        new Set(tcodes).size !== tcodes.length || tcodes.some(s => !allowed.has(s))) {
      throw new TypeError('ETF 行情代码不在观察名单内或有重复');
    }
    const symbols = [...tcodes], requested = new Set(symbols), codes = symbols.map(s => s.slice(2));
    const latest = {};
    let pending = null, timer = null, running = false, previouslyTrading = false, latestDay = '';
    const hidden = () => typeof document !== 'undefined' && document.hidden;

    function publish(text, failure) {
      const receivedAt = Date.now(), quotes = {}, missing = [], stale = [];
      const parsed = parse(text, requested, receivedAt);
      // Never fill a current-day gap with a previous session's response or another poll.
      for (const row of Object.values(parsed)) if (row.date > latestDay) latestDay = row.date;
      for (const code of codes) {
        const row = parsed[code], old = latest[code];
        if (!row || row.date !== latestDay || (old && (row.ts < old.ts ||
            (row.date === old.date && row.amount_wan < old.amount_wan)))) {
          missing.push(code);
          continue;
        }
        if (trading(receivedAt) && receivedAt - marketTime(row.ts) > MAX_AGE) stale.push(code);
        latest[code] = {ts: row.ts, date: row.date, amount_wan: row.amount_wan};
        quotes[code] = row;
      }
      const error = failure || (missing.length ? missing.length + ' 只 ETF 未取得有效行情' :
        stale.length ? stale.length + ' 只 ETF 行情已延迟' : null);
      onUpdate({quotes, missing, stale, error, receivedAt});
    }

    function refresh() {
      if (hidden()) return Promise.resolve();
      if (pending) return pending.promise;
      const controller = new AbortController();
      const timeout = setTimeout(() => controller.abort(), TIMEOUT);
      const request = {controller, timeout};
      pending = request;
      request.promise = read(symbols, controller.signal).then(text => {
        if (pending !== request || hidden()) return;
        if (controller.signal.aborted) publish('', '腾讯行情请求超时');
        else publish(text, null);
      }, () => {
        if (pending === request && !hidden()) {
          publish('', controller.signal.aborted ? '腾讯行情请求超时' : '腾讯行情暂不可用');
        }
      }).finally(() => {
        clearTimeout(timeout);
        if (pending === request) pending = null;
      });
      return request.promise;
    }

    function pause() {
      clearInterval(timer);
      timer = null;
      if (pending) {
        clearTimeout(pending.timeout);
        pending.controller.abort();
        pending = null;
      }
    }

    function resume() {
      if (hidden()) {
        pause();
        return Promise.resolve();
      }
      if (timer !== null) return pending?.promise ?? Promise.resolve();
      previouslyTrading = trading(Date.now());
      timer = setInterval(() => {
        const open = trading(Date.now());
        // One last snapshot crossing 11:30 or 15:00, then no background requests during the break.
        const due = open || previouslyTrading;
        previouslyTrading = open;
        if (due) return refresh();
      }, INTERVAL);
      return refresh();
    }

    function start() {
      if (!running && typeof document !== 'undefined') document.addEventListener('visibilitychange', resume);
      running = true;
      return resume();
    }

    function stop() {
      running = false;
      if (typeof document !== 'undefined') document.removeEventListener('visibilitychange', resume);
      pause();
    }

    return {start, stop, refresh};
  }

  const api = {createFeed};
  if (typeof window !== 'undefined') window.trackerQuotes = api;
  if (typeof module !== 'undefined') module.exports = api;
})();
