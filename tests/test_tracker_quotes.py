"""Browser-direct ETF feed tests. Stubbed network and Beijing market clock."""

from pathlib import Path
import shutil
import subprocess
import unittest


SCRIPT = Path(__file__).resolve().parents[1] / "financedb" / "dashboard_static" / "tracker-quotes.js"


@unittest.skipUnless(shutil.which("node"), "node not installed")
class TrackerQuotesTest(unittest.TestCase):
    def test_full_batch_units_partial_snapshots_and_inert_transport(self):
        self.run_node(r"""
const symbols = [
  'sh510300','sh510310','sh510050','sh510330','sz159919','sh512100',
  'sh588080','sz159915','sh510500','sz159845','sh560010','sh510180',
  'sz159629','sh510230','sz159922','sh512500','sh515800','sz159952',
  'sh588050','sz159901','sh588000','sh512050','sz159338','sz159339',
];
for (const invalid of [[], ['sh510300','sh510300'], ['sz510300'], ['sh510300&extra'], ['sh000001']]) {
  assert.throws(() => createFeed(invalid, () => {}), TypeError);
}
const decoder = TextDecoder, encodings = [];
global.TextDecoder = class extends decoder { constructor(label) { super(label); encodings.push(label); } };
const results = [];
const feed = createFeed(symbols, item => results.push(item));
const initial = feed.refresh();
assert.deepEqual(Object.keys(feed).sort(), ['refresh','start','stop']);
assert.equal(feed.refresh(), initial);
assert.equal(requests.length, 1);
const {url, opts} = requests[0];
assert.equal(url, 'https://qt.gtimg.cn/q=' + symbols.join(','));
assert.equal(opts.credentials, 'omit');
assert.equal(opts.cache, 'no-store');
assert.equal(opts.redirect, 'error');
assert.equal(opts.referrerPolicy, 'no-referrer');
assert.equal(opts.headers, undefined);
const rows = symbols.map(s => line(s, '20261216101445'));
reply(rows.join('\r\n'));
await initial;
const result = results.at(-1);
assert.ok(encodings.includes('gb18030'));
assert.equal(Object.keys(result.quotes).length, 24);
assert.equal(result.error, null);
assert.deepEqual(result.missing, []);
assert.deepEqual(result.stale, []);
assert.equal(result.receivedAt, Date.now());
assert.deepEqual(result.quotes['510300'], {
  code:'510300', tcode:'sh510300', ts:'20261216101445', date:'20261216', price:4.071,
  prev_close:4.065, pct:0.15, volume_lots:9644298, outer_lots:3932764, inner_lots:5711534,
  amount_wan:392704, amount_yi:39.2704, turnover:1.61, mktcap_yi:2439.85,
  shares:59932387700, shares_yi:599.323877,
});
async function poll(text) {
  const request = feed.refresh();
  reply(text);
  await request;
  return results.at(-1);
}
const partial = await poll([
  'globalThis.executed = true;',
  line('sh510300','20261216101447',{7:'0',8:'',38:'',45:'--',72:'-'}),
  line('sz159919','20261216101440',{3:'99'}), // older replica
  line('sh510050','20261216101450',{2:'159919'}), // wrong echo
  line('sh588050','20261216101450',{3:'0'}),
  line('sh510500','20261216101450',{37:'oops'}),
  line('sh510330','20261216101450',{37:'123'}), // lower cumulative amount
  line('sh588000','20261216101450'), line('sh588000','20261216101450'),
  line('sh510310','20261216101531'), // more than 30 s in the future
  line('sz159845','20260230123000'),
  line('sh512050','20261215150000'), // different session
  line('sz159338','20261216101448',{3:'1.23junk'}),
  line('sz159339','20261216101449',{4:'Infinity'}),
  line('sh600519','20261216101450'),
].join('\n'));
assert.equal(globalThis.executed, undefined);
assert.deepEqual(Object.keys(partial.quotes), ['510300']);
assert.equal(partial.missing.length, 23);
assert.match(partial.error, /23/);
const q = partial.quotes['510300'];
assert.equal(q.outer_lots, 0);
for (const key of ['inner_lots','turnover','mktcap_yi','shares','shares_yi']) assert.equal(q[key], null);
clock('2026-12-16T10:20:00');
assert.deepEqual((await poll(line('sh510300','20261216101447'))).stale, ['510300']);
clock('2026-12-17T09:30:12');
const next = await poll(line('sh510300','20261217093011',{37:'0',32:'-0.41'}));
assert.equal(next.quotes['510300'].amount_yi, 0);
assert.equal(next.quotes['510300'].pct, -0.41);
assert.equal(next.stale.length, 0);
const delayed = await poll(line('sz159919','20261216150000'));
assert.deepEqual(delayed.quotes, {});
feed.stop();
""")

    def test_market_sessions_manual_refresh_timeout_and_stop(self):
        self.run_node(r"""
let timer = null, visibility = null;
global.document = {
  hidden: false,
  addEventListener(event, fn) { assert.equal(event, 'visibilitychange'); visibility = fn; },
  removeEventListener(event, fn) { assert.equal(event, 'visibilitychange'); assert.equal(fn, visibility); visibility = null; },
};
global.setInterval = (fn, delay) => { assert.equal(delay, 20000); timer = fn; return 1; };
global.clearInterval = () => { timer = null; };
const results = [];
const feed = createFeed(['sh510300'], item => results.push(item));
clock('2026-12-16T09:10:00');
const first = feed.start();
assert.equal(requests.length, 1);
assert.equal(feed.start(), first);
reply(line('sh510300','20261215153000'));
await first;
assert.equal(results.at(-1).quotes['510300'].date, '20261215');
assert.equal(results.at(-1).error, null);
await timer();
assert.equal(requests.length, 1);
async function tick(local, ts) {
  clock('2026-12-16T' + local);
  const count = requests.length;
  const promise = timer();
  assert.equal(requests.length, count + (ts ? 1 : 0));
  if (ts) reply(line('sh510300',ts));
  await promise;
}
await tick('09:30:01','20261216093000');
await tick('09:30:21','20261216093020');
await tick('11:30:01','20261216113000');
await tick('12:00:01');
await tick('12:59:41');
await tick('13:00:01','20261216130000');
const old = feed.refresh(), late = requests.at(-1), total = results.length;
document.hidden = true;
await visibility();
assert.equal(timer, null);
assert.equal(late.opts.signal.aborted, true);
await feed.refresh();
assert.equal(requests.at(-1), late);
document.hidden = false;
const resume = visibility();
reply(line('sh510300','20261216130001'));
await resume;
late.resolve(new Response(line('sh510300','20261216130002',{3:'5.1'})));
await old;
assert.equal(results.length, total + 1);
assert.equal(results.at(-1).quotes['510300'].price, 4.071);
await tick('15:00:01','20261216150000');
await tick('16:10:32');
const manual = feed.refresh();
reply(line('sh510300','20261216161000'));
await manual;
assert.equal(results.at(-1).quotes['510300'].ts, '20261216161000');
clock('2026-12-19T10:00:00'); // Saturday
const before = requests.length;
await timer();
assert.equal(requests.length, before);
const failed = feed.refresh();
requests.at(-1).resolve(new Response('', {status:502}));
await failed;
assert.deepEqual(results.at(-1).quotes, {});
assert.deepEqual(results.at(-1).missing, ['510300']);
assert.match(results.at(-1).error, /不可用/);
let timeout;
global.setTimeout = (fn, ms) => { assert.equal(ms, 5000); timeout = fn; return 100; };
const pending = feed.refresh(), last = requests.at(-1);
last.opts.signal.addEventListener('abort', () => last.reject(new Error('vendor message')));
timeout();
await pending;
assert.match(results.at(-1).error, /超时/);
const cancelled = feed.refresh(), size = results.length;
feed.stop();
assert.equal(visibility, null);
assert.equal(timer, null);
assert.equal(requests.at(-1).opts.signal.aborted, true);
reply(line('sh510300','20261218150000'));
await cancelled;
assert.equal(results.length, size);
""")

    def run_node(self, test):
        harness = r"""
const assert = require('node:assert/strict');
global.window = {};
const {createFeed} = require(process.argv[1]);
assert.equal(window.trackerQuotes.createFeed, createFeed);
function clock(time) { Date.now = () => Date.parse(time + '+08:00'); }
clock('2026-12-16T10:15:00');
const requests = [];
global.fetch = (url, opts) => new Promise((resolve, reject) => requests.push({url, opts, resolve, reject}));
function reply(text) { requests.at(-1).resolve(new Response(text)); }
function line(symbol, ts, changes = {}) {
  const f = Array(88).fill('');
  Object.assign(f, {0:'1',1:'ETF',2:symbol.slice(2),3:'4.071',4:'4.065',6:'9644298',
    7:'3932764',8:'5711534',30:ts,32:'0.15',37:'392704',38:'1.61',45:'2439.85',72:'59932387700'}, changes);
  return 'v_' + symbol + '="' + f.join('~') + '";';
}
(async () => {
"""
        result = subprocess.run(
            ["node", "-e", harness + test + "\nconsole.log('done');})().catch(e=>{console.error(e);process.exitCode=1});",
             str(SCRIPT)], timeout=15, capture_output=True, text=True,
        )
        self.assertEqual((result.returncode, result.stdout.strip()), (0, "done"), result.stderr)
