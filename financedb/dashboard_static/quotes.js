'use strict';

const marketQuotes = (() => {
  const indexes = { sse: 'sh000001', hs300: 'sh000300', cyb: 'sz399006', nasdaq: 'usIXIC', spx: 'usINX' };
  const jin = { gold: 'hf_XAU', oil: 'hf_OIL' };
  // London spot in USD/troy oz. SGE deferred prices stay in CNY/g (Au) and CNY/kg (Ag).
  const metals = { gold: jin.gold, silver: 'hf_XAG', autd: 'gds_AUTD', agtd: 'gds_AGTD' };
  const supports = (id) => Object.hasOwn(indexes, id) || Object.hasOwn(jin, id);
  const MAX_AGE = 240000, FUTURE_TOLERANCE = 30000;
  const newYork = new Intl.DateTimeFormat('en-GB', {
    timeZone: 'America/New_York', hourCycle: 'h23', hour: '2-digit', minute: '2-digit', second: '2-digit',
    year: 'numeric', month: '2-digit', day: '2-digit',
  });

  function marketTime(raw, us) {
    if (!/^(?:\d{14}|\d{4}[-/]\d{2}[-/]\d{2} \d{2}:\d{2}:\d{2})$/.test(raw)) return null;
    const [, y, m, d, hh, mm, ss] = /^(\d{4})(\d\d)(\d\d)(\d\d)(\d\d)(\d\d)$/.exec(raw.replace(/\D/g, ''));
    const day = `${y}-${m}-${d}`, clock = `${hh}:${mm}:${ss}`;
    const wall = `${day}T${clock}`, utc = Date.parse(wall + 'Z');
    if (!Number.isFinite(utc) || !new Date(utc).toISOString().startsWith(wall)) return null;
    if (!us) return { day, time: utc - 8 * 3600000 };
    // Tencent timestamps US indices in New York wall time, including daylight saving.
    for (const offset of [4, 5]) {
      const time = utc + offset * 3600000;
      const local = Object.fromEntries(newYork.formatToParts(time).map(({ type, value }) => [type, value]));
      if (`${local.year}-${local.month}-${local.day}T${local.hour}:${local.minute}:${local.second}` === wall) {
        return { day, time };
      }
    }
    return null;
  }

  function positive(raw) {
    return /^\d{1,15}(?:\.\d{1,12})?$/.test(raw) && +raw > 0 ? +raw : null;
  }

  function quote(current, previous, stamp) {
    const price = positive(current), prev = positive(previous);
    if (!price || !stamp) return null;
    return { ...stamp, price, chgPct: prev ? (price / prev - 1) * 100 : null };
  }

  function parseTencent(text) {
    const quotes = {};
    for (const [, symbol, raw] of text.matchAll(/^\s*v_(\w+)="([^"\r\n]*)";?\s*$/gm)) {
      const id = Object.keys(indexes).find((key) => indexes[key] === symbol);
      if (!id) continue;
      const fields = raw.split('~'), us = symbol.startsWith('us');
      const code = symbol.slice(2);
      if (fields[2] !== code && !(us && fields[2] === '.' + code)) continue;
      quotes[id] = quote(fields[3], fields[4], marketTime(fields[30], us));
    }
    return quotes;
  }

  function parseJin(data, codes = jin) {
    const quotes = {};
    for (const [id, key] of Object.entries(codes)) {
      const raw = data?.[key];
      if (typeof raw !== 'string' || raw.length > 1024) continue;
      const fields = raw.split(',').map((v) => v.trim());
      quotes[id] = quote(fields[0], fields[7], marketTime(`${fields[12]} ${fields[6]}`, false));
    }
    return quotes;
  }

  async function readTencent(signal) {
    const response = await fetch('https://qt.gtimg.cn/q=' + Object.values(indexes).join(','), {
      signal, credentials: 'omit', cache: 'no-store', redirect: 'error', referrerPolicy: 'no-referrer',
    });
    if (!response.ok) throw new Error('腾讯行情不可用');
    return parseTencent(new TextDecoder('gb18030').decode(await response.arrayBuffer()));
  }

  // jin.js is classic script without CORS. Never run third-party code in the dashboard's origin.
  function readJin(signal, codes) {
    return new Promise((resolve) => {
      const frame = document.createElement('iframe');
      frame.hidden = true;
      frame.setAttribute('sandbox', 'allow-scripts');
      frame.setAttribute('credentialless', '');
      frame.referrerPolicy = 'no-referrer';
      frame.src = codes === metals ? '/assets/jin-frame.html?metals' : '/assets/jin-frame.html';
      function finish(quotes) {
        window.removeEventListener('message', receive);
        signal.removeEventListener('abort', abort);
        frame.remove();
        resolve(quotes);
      }
      function receive(event) {
        if (event.origin === 'null' && event.source === frame.contentWindow) finish(parseJin(event.data, codes));
      }
      const abort = () => finish({});
      signal.addEventListener('abort', abort);
      window.addEventListener('message', receive);
      document.body.append(frame);
    });
  }

  // Only one replaceable market-day point on top of the original, immutable daily closes.
  function overlay(asset, q) {
    if (!q || q.day < asset.date) return asset;
    const view = { ...asset, price: q.price, chgPct: q.chgPct, quote: q };
    if (!asset.placeholder) {
      const end = asset.sparkD.length - (q.day === asset.date ? 1 : 0);
      view.spark = [...asset.spark.slice(0, end), q.price];
      view.sparkD = [...asset.sparkD.slice(0, end), q.day];
    }
    return view;
  }

  function createFeed(update) {
    return pollingFeed(update, [{ read: readTencent, codes: indexes }, { read: readJin, codes: jin }]);
  }

  function createMetalsFeed(update) {
    return pollingFeed(update, [{ read: readJin, codes: metals }]);
  }

  function pollingFeed(update, sources) {
    const latest = {};
    let timer = null;

    function accept(id, q) {
      const old = latest[id], now = Date.now();
      // Tencent answers from replicas that can lag one tick behind. An older reply is ignored rather than
      // taken as a lost feed; the shown quote only stops being live once it is itself too old.
      const older = q && old && q.time < old.time;
      if (!q || q.time > now + FUTURE_TOLERANCE || older) {
        if (old?.fresh && (!older || now - old.time > MAX_AGE)) {
          old.fresh = false;
          update(id, 0);
        }
        return;
      }
      // jin.js stamps quotes to the minute, so a new price can carry the previous stamp. Polls of one
      // source never overlap, so that is a newer tick, not a late reply.
      const fresh = now - q.time <= MAX_AGE;
      if (old && old.fresh === fresh && old.time === q.time && old.price === q.price && old.chgPct === q.chgPct) return;
      // A quote too old to count as live (lunch break, after the close) still beats an older daily close.
      latest[id] = { ...q, fresh };
      update(id, old ? Math.sign(q.price - old.price) : 0);
    }

    function poll(source) {
      if (source.pending) return source.pending;
      const controller = new AbortController();
      source.controller = controller;
      const timeout = setTimeout(() => controller.abort(), 5000);
      source.pending = source.read(controller.signal, source.codes).catch(() => ({})).then((quotes) => {
        if (source.controller !== controller) return;
        for (const id of Object.keys(source.codes)) accept(id, controller.signal.aborted ? null : quotes[id]);
      }).finally(() => {
        clearTimeout(timeout);
        if (source.controller === controller) source.pending = null;
      });
      return source.pending;
    }

    const refresh = () => Promise.all(sources.map(poll));
    function start() {
      if (timer !== null) return;
      timer = setInterval(refresh, 1000);
      refresh();
    }
    function stop() {
      clearInterval(timer);
      timer = null;
      for (const source of sources) {
        source.controller?.abort();
        source.controller = source.pending = null;
        for (const id of Object.keys(source.codes)) accept(id, null);
      }
    }
    function current(asset) {
      const q = latest[asset.id];
      return q && (!asset.date || q.day >= asset.date) ? q : null;
    }
    return { current, view: (asset) => overlay(asset, current(asset)), start, stop, refresh };
  }

  return { createFeed, createMetalsFeed, parseTencent, parseJin, overlay, supports };
})();

if (typeof module !== 'undefined') module.exports = marketQuotes;
