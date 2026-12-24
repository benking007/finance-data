"""Offline tests. Both upstream hosts are intercepted; the dashboard keeps its real CSP."""

from pathlib import Path
import shutil
import subprocess
import unittest
from urllib.parse import urlsplit

from fastapi.testclient import TestClient

from financedb.dashboard import create_dashboard

try:
    from playwright.sync_api import sync_playwright
except ImportError:
    sync_playwright = None


CHROME_AVAILABLE = shutil.which("google-chrome") or Path("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome").is_file()
SCRIPT = Path(__file__).resolve().parents[1] / "financedb" / "dashboard_static" / "quotes.js"
ORIGIN = "https://dashboard.example.test"
KEY = "local-only-quote-test"


class QuoteTests(unittest.TestCase):
    @unittest.skipUnless(shutil.which("node"), "node not installed")
    def test_market_clocks_symbols_overlay_and_polling(self):
        script = r"""
const assert = require('node:assert/strict');
const { parseJin, parseTencent, overlay, createFeed } = require(process.argv[1]);
const line = (symbol, code, time, p = 101) =>
  `v_${symbol}="0~name~${code}~${p}~100${'~'.repeat(26)}${time}~1~2~3~4";`;
const china = (stamp, p) => line('sh000001', '000001', stamp, p);
const rows = parseTencent([
  china('20261214102100'), line('sh000300','000300','20261214102101'),
  line('sz399006','399006','20261214102102'), line('usIXIC','.IXIC','2026-06-01 16:00:00'),
  line('usINX','.INX','2026-12-01 16:00:00'), line('usSPX','.SPX','2026-12-01 16:00:00', 999),
].join('\n'));
assert.deepEqual(Object.keys(rows), ['sse','hs300','cyb','nasdaq','spx']);
assert.equal(rows.sse.time, Date.parse('2026-12-14T02:21:00Z'));
assert.equal(rows.nasdaq.time, Date.parse('2026-06-01T20:00:00Z'));
assert.equal(rows.spx.time, Date.parse('2026-12-01T21:00:00Z'));
assert.equal(rows.spx.price, 101);
assert.equal(parseTencent(line('usIXIC','.NDX','2026-06-01 16:00:00')).nasdaq, undefined);
for (const bad of ['0','', '-1','--','NaN','Infinity','0x20','1e30']) {
  assert.equal(parseTencent(china('20261214102100',bad)).sse, null);
}
assert.equal(parseTencent(china('20260230140000')).sse, null);
const jin = parseJin({ hf_XAU: '101,1,2,3,4,5,10:21:00,100,8,9,10,11,2026-12-14',
  hf_OIL: '80,1,2,3,4,5,10:21:01,0,8,9,10,11,2026-12-14', hf_CL: '999', hf_GC: '999' });
assert.deepEqual(jin.gold, rows.sse);
assert.equal(jin.oil.price, 80);
assert.equal(jin.oil.chgPct, null);
const daily = { id: 'sse', date: '2026-12-14', price: 97, spark: [90,97], sparkD: ['2026-12-11','2026-12-14'] };
assert.deepEqual(overlay(daily, rows.sse).spark, [90,101]);
assert.deepEqual(overlay(daily, { ...rows.sse, day: '2026-12-15' }).spark, [90,97,101]);
assert.equal(overlay(daily, rows.spx), daily);
assert.deepEqual(daily.spark, [90,97]);

(async () => {
  const requests = [], events = [];
  Date.now = () => Date.parse('2026-12-14T02:21:00Z');
  global.fetch = (url, options) => new Promise(resolve => requests.push({ resolve, options }));
  const feed = createFeed((id, dir) => events.push([id,dir]));
  const reply = (index, stamp, p) => requests[index].resolve(new Response(china(stamp, p)));
  const first = feed.refresh(), again = feed.refresh();
  assert.equal(requests.length, 1);
  assert.equal(requests[0].options.credentials, 'omit');
  feed.stop();
  assert.equal(requests[0].options.signal.aborted, true);
  const second = feed.refresh();
  reply(1, '20261214102100', 101);
  await second;
  reply(0, '20261214102101', 333); // Late completion from the previous view.
  await Promise.all([first, again]);
  assert.deepEqual(events, [['sse', 0]]);
  async function tick(stamp, price) {
    const promise = feed.refresh();
    reply(requests.length - 1, stamp, price);
    await promise;
  }
  await tick('20261214102059', 105); // A lagging replica: ignored, still live.
  assert.equal(feed.current(daily).price, 101);
  assert.equal(feed.current(daily).fresh, true);
  assert.deepEqual(events, [['sse', 0]]);
  await tick('20261214102100', 106); // Same minute-resolution stamp, new price: a newer tick.
  assert.equal(feed.current(daily).price, 106);
  assert.equal(feed.current(daily).fresh, true);
  assert.deepEqual(events.at(-1), ['sse', 1]);
  await tick('20261214102131', 1000);
  assert.equal(feed.current(daily).price, 106);
  assert.equal(feed.current(daily).fresh, false);
  await tick('20261214102101', 102);
  assert.deepEqual(events.at(-1), ['sse', -1]);
  Date.now = () => Date.parse('2026-12-14T02:25:02Z');
  await tick('20261214102101', 102);
  assert.equal(feed.current(daily).fresh, false);
  await tick('20261214102502', 105);
  await tick('20261214102501', 104);
  assert.equal(feed.current(daily).price, 105);
  assert.equal(feed.current(daily).fresh, true);
  Date.now = () => Date.parse('2026-12-14T02:29:10Z');
  await tick('20261214102501', 104); // Only lagging replies, and the shown quote has aged out.
  assert.equal(feed.current(daily).price, 105);
  assert.equal(feed.current(daily).fresh, false);
  // Opened after the last print went stale (lunch break, after the close): shown, not marked live.
  const lunch = createFeed(() => {});
  const lunchPoll = lunch.refresh();
  requests.at(-1).resolve(new Response(china('20261214101500', 104)));
  await lunchPoll;
  assert.equal(lunch.current(daily).price, 104);
  assert.equal(lunch.current(daily).fresh, false);
  const timeouts = [];
  global.setTimeout = (fn, ms) => { assert.equal(ms, 5000); timeouts.push(fn); };
  global.fetch = (_, { signal }) => new Promise((resolve, reject) => signal.addEventListener('abort', reject));
  const hanging = feed.refresh();
  timeouts.forEach(fn => fn());
  await hanging;
  assert.equal(feed.current(daily).price, 105);
  assert.equal(feed.current(daily).fresh, false);
  feed.stop();
  console.log('done');
})().catch(err => { console.error(err); process.exitCode = 1; });
"""
        result = subprocess.run(["node", "-e", script, str(SCRIPT)], timeout=20, capture_output=True, text=True)
        self.assertEqual((result.returncode, result.stdout.strip()), (0, "done"), result.stderr)

    @unittest.skipUnless(shutil.which("node"), "node not installed")
    def test_metals_only_use_one_opaque_jin_frame_and_keep_native_units(self):
        script = r"""
const assert = require('node:assert/strict');
const { createMetalsFeed, parseJin } = require(process.argv[1]);
const frameScript = require('node:fs').readFileSync(process.argv[2], 'utf8');
const frames = [], changes = [];
const origin = 'https://dashboard.example.test';
let receive, interval, fetches = 0;
global.window = {
  addEventListener: (_, fn) => { receive = fn; },
  removeEventListener: (_, fn) => { assert.equal(fn, receive); receive = null; },
};
global.document = {
  createElement: () => ({ contentWindow: {}, setAttribute(k,v) { this[k] = v; }, remove() { this.removed = true; } }),
  body: { append: frame => frames.push(frame) },
};
global.fetch = async () => { fetches++; return new Response(''); };
global.setInterval = (fn, ms) => { assert.equal(ms, 1000); interval = fn; return 1; };
global.clearInterval = () => { interval = null; };
Date.now = () => Date.parse('2026-12-15T15:09:00Z');
const row = (price, prev, time = '23:09:00') => [price,0,1,2,3,4,time,prev,5,6,7,8,'2026-12-15'].join(',');
function respond(quotes) {
  const frame = frames.at(-1);
  assert.equal(frame.sandbox, 'allow-scripts');
  assert.equal(frame.credentialless, '');
  assert.equal(frame.referrerPolicy, 'no-referrer');
  const parent = { postMessage(data, target) {
    assert.equal(target, origin);
    assert.deepEqual(Object.keys(data).sort(), ['gds_AGTD','gds_AUTD','hf_XAG','hf_XAU']);
    receive({ source: frame.contentWindow, origin: 'null', data });
  } };
  require('node:vm').runInNewContext(frameScript, {
    window: { parent, ...quotes }, parent, location: new URL(frame.src, origin),
    document: { createElement: () => ({}), head: { append: script => script.onload() } },
  });
}
(async () => {
  const feed = createMetalsFeed((id, dir) => changes.push([id, dir]));
  const get = (id, date) => feed.current({ id, date });
  feed.start();
  const pending = interval();
  assert.equal(frames.length, 1);
  const data = { hf_XAG: row(999, 1) };
  receive({ source: {}, origin: 'null', data });
  receive({ source: frames[0].contentWindow, origin, data });
  assert.equal(changes.length, 0);
  assert.deepEqual(parseJin(data), {}); // The global market still only reads gold and oil.
  respond({ hq_str_hf_XAU: row(3000, 2999), hq_str_hf_XAG: row(41, 40),
    hq_str_gds_AUTD: row(710, 0), hq_str_gds_AGTD: row(9550, 9600, '23:08:31'), hq_str_hf_OIL: row(100, 1) });
  await pending;
  assert.deepEqual(['gold','silver','autd','agtd'].map(id => get(id).price), [3000,41,710,9550]);
  assert.equal(get('agtd').time, Date.parse('2026-12-15T15:08:31Z'));
  assert.equal(get('agtd').fresh, true);
  assert.equal(get('agtd', '2026-12-16'), null);
  assert.equal(get('oil'), null);
  assert.equal(get('autd').chgPct, null);
  assert.equal(get('silver').chgPct.toFixed(2), '2.50');
  const next = interval();
  respond({ hq_str_hf_XAG: row(42, 40), hq_str_gds_AGTD: row(0, 9600), hq_str_SGE_AU9999: row(888, 1) });
  await next;
  assert.equal(get('silver').price, 42);
  assert.equal(get('silver').fresh, true);
  assert.equal(get('agtd').fresh, false);
  assert.equal(get('agtd').price, 9550);
  assert.equal(get('autd').price, 710);
  const last = interval();
  feed.stop();
  await last;
  assert.equal(get('silver').fresh, false);
  assert.equal(receive, null);
  assert.equal(interval, null);
  assert.ok(frames.every(frame => frame.removed));
  assert.equal(fetches, 0);
  console.log('done');
})().catch(err => { console.error(err); process.exitCode = 1; });
"""
        result = subprocess.run(["node", "-e", script, str(SCRIPT), str(SCRIPT.with_name("jin-frame.js"))],
                                timeout=20, capture_output=True, text=True)
        self.assertEqual((result.returncode, result.stdout.strip()), (0, "done"), result.stderr)

    def test_dashboard_csp_isolates_jin_and_no_quote_api_is_requested(self):
        with dashboard() as client:
            page = client.get("/")
            csp = page.headers["Content-Security-Policy"]
            self.assertIn("script-src 'self';", csp)
            self.assertIn("connect-src 'self' https://qt.gtimg.cn;", csp)
            self.assertNotIn("huangjinjiage", csp)
            self.assertIn("frame-ancestors 'none'", csp)
            frame = client.get("/assets/jin-frame.html")
            policy = frame.headers["Content-Security-Policy"]
            self.assertIn("sandbox allow-scripts;", policy)
            self.assertNotIn("allow-same-origin", policy)
            self.assertIn("https://res.huangjinjiage.com.cn/jin.js", policy)
            self.assertIn("default-src 'none'", policy)
            for path in ("/", "/assets/dashboard.js", "/assets/quotes.js", "/assets/jin-frame.js", "/assets/jin-frame.html"):
                response = client.get(path)
                self.assertEqual(response.status_code, 200)
                for forbidden in (KEY, "/api/live", "/v1/realtime", "X-API-Key", "kraken.com"):
                    self.assertNotIn(forbidden, response.text)


def dashboard():
    app = create_dashboard(origin=ORIGIN, api_url="https://api.example.test", api_key=KEY,
                           cache_path=":memory:", refresh_seconds=0)
    return TestClient(app, base_url=ORIGIN)


@unittest.skipUnless(sync_playwright and CHROME_AVAILABLE, "optional Playwright + Chrome not installed")
class QuoteBrowserTest(unittest.TestCase):
    def test_dashboard_prices_spark_tooltip_flashes_and_disconnect(self):
        client = self.enterContext(dashboard())
        runner = self.enterContext(sync_playwright())
        browser = runner.chromium.launch(channel="chrome")
        self.addCleanup(browser.close)
        page = browser.new_page(timezone_id="America/Los_Angeles")
        page.set_default_timeout(4000)
        errors, external = [], []
        page.on("pageerror", lambda exc: errors.append(str(exc)))
        page.add_init_script("""
          Date.now = () => Date.parse('2026-12-14T02:21:00Z');
          window.intervals = {};
          window.setInterval = (fn, ms) => { intervals[ms] = fn; return ms; };
          window.clearInterval = ms => delete intervals[ms];
          window.flashes = [];
          const animate = Element.prototype.animate;
          Element.prototype.animate = function(frames, opts) {
            flashes.push([this.className, frames[0].backgroundColor]);
            return animate.call(this, frames, opts);
          };
        """)
        price, second = 100, 0
        history = {"id": "sse", "name": "上证指数", "cls": "equity-cn", "dp": 2, "price": 98,
                   "date": "2026-12-11", "chgPct": -1, "spark": [90, 110, 98],
                   "sparkD": ["2026-12-09", "2026-12-10", "2026-12-11"], "pos": {"pct": 50, "window": "近5年"}}
        payload = {"assets": [history, {**history, "id": "btc", "name": "比特币"},
                              {"id": "gold", "name": "黄金", "dp": 2, "placeholder": True, "reason": "暂无"}]}

        def serve(route):
            request = route.request
            url = urlsplit(request.url)
            if url.hostname == "dashboard.example.test":
                if url.path == "/api/agent/status":
                    self.assertEqual(request.method, "GET")
                    route.fulfill(json={"enabled": False})
                    return
                if url.path == "/api/assets":
                    route.fulfill(json=payload)
                    return
                if url.path == "/api/assets/news":
                    route.fulfill(json={"status": "ok", "sourceLatest": "2026-12-14 10:20:00",
                                        "checkedAt": "2026-12-14T02:21:00Z",
                                        "assets": {"gold": {"items": [{"time": "12-14 10:19", "title": "黄金测试快讯"}]}}})
                    return
                if url.path not in ("/", "/api/macro") and not url.path.startswith("/assets/"):
                    errors.append(url.path)
                    route.abort()
                    return
                response = client.get(url.path)
                route.fulfill(status=response.status_code, body=response.content, headers=dict(response.headers))
                return
            external.append((url.hostname, request.headers))
            if price is None:
                route.abort()
            elif url.hostname == "qt.gtimg.cn":
                data = f'v_sh000001="0~sse~000001~{price}~110{"~" * 26}202612141021{second:02}~1~1~1~1";'
                route.fulfill(body=data, content_type="text/html; charset=GBK", headers={"Access-Control-Allow-Origin": "*"})
            elif url.hostname == "res.huangjinjiage.com.cn":
                # No CORS header; the external script can set its own globals but cannot read the dashboard.
                data = f'var hq_str_hf_XAU="123,1,2,3,4,5,10:21:{second:02},100,8,9,10,11,2026-12-14";'
                route.fulfill(body=data + "try {parent.document.title='leaked'} catch (e) {}", content_type="application/javascript")
            else:
                errors.append(url.hostname)
                route.abort()

        page.route("**/*", serve)
        page.goto(ORIGIN)
        page.wait_for_function("document.querySelector('#live-ts')?.textContent.startsWith('2 项')")
        self.assertNotEqual(page.title(), "leaked")
        page.get_by_text("黄金测试快讯", exact=False).first.wait_for()
        meta = page.inner_text("#news-meta-gold")
        for stamp in ("本栏最新 12-14 10:19", "最新焦点 12-14 10:20", "上次成功检查 12-14 10:21"):
            self.assertIn(stamp, meta)
        self.assertEqual(page.inner_text("#asset-gold .asset-price"), "123.00")
        self.assertIn("日线", page.inner_text("#asset-btc .asset-date"))
        self.assertEqual(page.inner_text(".adetail-chg"), "-9.09%")
        self.assertEqual(page.evaluate("flashes"), [])
        self.assertIn("10:21:00 北京时间", page.inner_text(".adetail-date"))
        path = ".achart polyline"
        before = page.get_attribute(path, "points").split()
        self.assertEqual(len(before), 4)
        box = page.locator(".achart").bounding_box()
        page.mouse.move(box["x"] + 1, box["y"] + 50)
        self.assertEqual(page.inner_text(".tip b"), "90.00")
        price, second = 102, 1
        page.evaluate("intervals[1000]()")
        self.assertEqual(page.inner_text(".tip b"), "90.00")
        after = page.get_attribute(path, "points").split()
        self.assertEqual(before[:-1], after[:-1])
        self.assertNotEqual(before[-1], after[-1])
        for selector in ('.arow[data-id=sse] .arow-price', '.adetail-price', '#asset-sse .asset-price'):
            self.assertEqual(page.inner_text(selector), "102.00")
        self.assertEqual(page.evaluate("flashes.map(x=>x[1])"), ["#ff9396"] * 3)
        self.assertEqual(page.inner_text(".adetail-chg"), "-7.27%")  # Up tick, still down on yesterday.
        page.mouse.move(box["x"] + box["width"] - 1, box["y"] + 50)
        second = 2
        page.evaluate("intervals[1000]()")
        self.assertEqual(page.evaluate("flashes.length"), 3)
        price = None
        page.evaluate("intervals[1000]()")
        self.assertTrue(page.is_hidden("#livebox"))
        self.assertIn("最近报价", page.inner_text(".adetail-date"))
        self.assertEqual(page.inner_text(".adetail-price"), "102.00")
        price, second = 101, 3
        page.evaluate("intervals[1000]()")
        self.assertEqual(page.evaluate("flashes.slice(3).map(x=>x[1])"), ["#64dda6"] * 3)
        self.assertEqual(page.inner_text(".tip b"), "101.00")
        self.assertEqual(page.inner_text(".achart-x span:last-child"), "2026-12-14")
        self.assertEqual(len(page.get_attribute(path, "points").split()), 4)
        history.update(date="2026-12-14", spark=[90, 95], sparkD=["2026-12-09", "2026-12-14"])
        payload["updatedAt"] = "next-refresh"
        page.evaluate("intervals[600000]()")
        self.assertEqual(len(page.get_attribute(path, "points").split()), 2)
        self.assertEqual(page.inner_text(".adetail-price"), "101.00")
        price, second = 103, 4
        page.evaluate("() => {document.querySelector('#refresh-btn').click(); return intervals[1000]();}")
        self.assertEqual(page.inner_text(".adetail-price"), "103.00")
        self.assertIn("10:21:04", page.inner_text("#livebox"))
        self.assertTrue(page.is_enabled("#refresh-btn"))
        page.click(".arow[data-id=btc]")
        self.assertIn("日线", page.inner_text(".adetail-date"))
        self.assertTrue(page.is_hidden("#refresh-btn"))
        self.assertEqual(page.inner_text(".adetail-price"), "98.00")
        page.click(".tab[data-view=macro]")
        self.assertFalse(page.evaluate("1000 in intervals"))
        self.assertEqual(page.locator("iframe").count(), 0)
        self.assertTrue(page.is_hidden("#assistant-launch"))
        self.assertEqual(errors, [])
        self.assertEqual(len(external), 12)
        for _, headers in external:
            self.assertFalse({"authorization", "cookie", "referer", "x-api-key"}.intersection(headers))
