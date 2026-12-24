"""Offline checks of the market chart using the actual dashboard and quote overlay."""

from pathlib import Path
import shutil
import subprocess
import unittest


STATIC = Path(__file__).resolve().parents[1] / "financedb" / "dashboard_static"

FIXTURE = r"""
const assert = require("node:assert/strict");
const fs = require("node:fs");
const assets = process.argv[1];
const {overlay} = require(assets + "/quotes.js");
const tip = {style:{}, offsetWidth:200}, vline = {style:{}};
const box = {
  dataset:{}, clientWidth:720, querySelector: sel => sel === ".tip" ? tip : vline,
  getBoundingClientRect: () => ({left:0, width:720})
};
const legend = {};
const elements = {".chart-basis":legend, ".achart":box, ".achart-x":{}};
const document = {querySelector: sel => elements[sel]};
// Expose the closures only in this test. Stop before timers and network requests.
const source = fs.readFileSync(assets + "/dashboard.js", "utf8");
const api = {};
const injected = source.replace("  function select(id) {", `
  Object.assign(api, {load: data => {DATA = data;}, portAsset, alistHTML, detailHTML,
                      chartGeometry, chartTooltip, drawChart});
  return;
  function select(id) {`);
new Function("document", "marketQuotes", "api", injected)(document, {createFeed: () => ({})}, api);
const asset = {
  id:"sse", name:"上证指数", dp:2, price:120, date:"2026-12-15", chgPct:1.25,
  spark:[75,100,106,110,112,120],
  sparkD:["2026-12-01","2026-12-08","2026-12-09","2026-12-11","2026-12-14","2026-12-15"],
};
const portfolio = {
  members:["sse","hs300","cyb","nasdaq","spx","gold","bond"],
  d:["2026-11-27","2026-12-08","2026-12-09","2026-12-14"], nav:[100,125,127.5,130],
  stats:{date:"2026-12-14", nav:130, chg:1.96}
};
const data = {assets:[asset], portfolio};
api.load(data);
"""


@unittest.skipUnless(shutil.which("node"), "node not installed")
class ChartIntegrityTest(unittest.TestCase):
    def run_chart(self, checks):
        result = subprocess.run(["node", "-e", FIXTURE + checks, str(STATIC)],
                                timeout=10, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_daily_leader_stays_separate_from_a_negative_intraday_quote(self):
        self.run_chart(r"""
api.load({...data, banner:"sse"});
const quote = overlay(asset, {day:"2026-12-16", price:116.4, chgPct:-3, fresh:true});
assert.equal(quote.chgPct,-3);
assert.doesNotMatch(api.alistHTML(),/🔥/);
assert.match(api.alistHTML(),/2026-12-15 日线领涨 · 上证指数 \+1.25%/);
""")

    def test_union_days_share_the_baseline_without_interpolating_missing_overlay_points(self):
        self.run_chart(r"""
api.load({...data, portfolio:{...portfolio,
  d:["2026-11-27","2026-12-08","2026-12-09","2026-12-11","2026-12-14","2026-12-15"],
  nav:[100,125,127.5,128,130,131], stats:{date:"2026-12-15", nav:131, chg:0.77}}});
const geometry = api.chartGeometry(asset);
assert.equal(geometry.port.base, 1);
assert.deepEqual(geometry.sp.slice(0,2), [75,100]);
assert.deepEqual(geometry.port.indexed.map(v => v == null ? null : Number(v.toFixed(4))), [null,100,102,102.4,104,104.8]);
api.drawChart(asset);
assert.match(legend.innerHTML, /休市沿用上日价格.*2026-12-08.*100/);
assert.doesNotMatch(legend.innerHTML, /仅共同日/);
const path = box.innerHTML.match(/<path d="([^"]+)"/)[1];
assert.deepEqual(path.match(/[ML]/g), ["M","L","L","L","L"]);
assert.doesNotMatch(box.innerHTML, /NaN|Infinity/);
assert.match(api.chartTooltip(asset, geometry, 4), /组合净值 130\.00.*折算指数 104\.00/);
api.load(data);
box.dataset.chart = "";
const gapped = api.chartGeometry(asset);
assert.deepEqual(gapped.port.indexed, [null,100,102,null,104,null]);
api.drawChart(asset);
const gappedPath = box.innerHTML.match(/<path d="([^"]+)"/)[1];
assert.deepEqual(gappedPath.match(/[ML]/g), ["M","L","M"]);
for (const i of [0,3,5]) assert.doesNotMatch(api.chartTooltip(asset, gapped, i), /组合/);
box.onmousemove({clientX:8 + 704 * 3 / 5});
assert.match(tip.innerHTML, /2026-12-11.*区间涨跌.*2026-12-09/);
assert.doesNotMatch(tip.innerHTML, /组合/);
box.onmousemove({clientX:719});
assert.match(tip.innerHTML, /日线收盘.*较前一日线 \+1\.25%/);
assert.equal(tip.style.left, "620px");
box.onmouseleave();
assert(tip.hidden && vline.hidden);
""")

    def test_quote_tail_is_not_a_daily_observation_even_on_the_same_date(self):
        self.run_chart(r"""
const daily = {...asset, date:"2026-12-14", spark:asset.spark.slice(0,-1), sparkD:asset.sparkD.slice(0,-1)};
const live = overlay(daily, {day:daily.date, price:119, chgPct:-2.1, fresh:true});
const geometry = api.chartGeometry(live);
assert.equal(geometry.port.nav.at(-1), null);
assert.equal(api.chartGeometry(daily).port.nav.at(-1), 130);
const text = api.chartTooltip(live, geometry, 4);
assert.match(text, /实时.*119\.00.*较昨收 -2\.10%/);
assert.doesNotMatch(text, /组合|日线收盘|区间涨跌/);
const recent = overlay({...daily, id:"oil"}, {day:"2026-12-15", price:120, chgPct:2.5, fresh:false});
assert.match(api.chartTooltip(recent, api.chartGeometry(recent), 5), /最近报价.*较昨结算 \+2\.50%/);
assert.deepEqual(daily.spark, [75,100,106,110,112]);
""")

    def test_insufficient_overlap_has_no_comparison_line_or_misleading_legend(self):
        self.run_chart(r"""
api.load({...data, portfolio:{...portfolio, d:["2026-11-27","2026-12-14"], nav:[100,130]}});
assert.equal(api.chartGeometry(asset).port, null);
api.drawChart(asset);
assert.doesNotMatch(box.innerHTML, /<path /);
assert.doesNotMatch(legend.innerHTML, /<i /);
assert.match(legend.innerHTML, /可对比的组合点不足/);
api.load({...data, portfolio:null, portfolioReason:"缺少黄金的有效日线"});
assert.match(api.alistHTML(), /组合暂停更新.*缺少黄金/);
assert.doesNotMatch(api.alistHTML(), /data-id="__port"/);
""")

    def test_last_verified_portfolio_keeps_its_original_date_and_weights(self):
        self.run_chart(r"""
api.load({...data, portfolio:{...portfolio, stale:true, missing:["gold"], reason:"缺少<黄金>的有效日线"}});
assert.match(api.alistHTML(), /缺少&lt;黄金&gt;的有效日线.*沿用 2026-12-14 的净值/);
const p = api.portAsset();
assert.equal(p.date,"2026-12-14");
assert.match(api.detailHTML(p), /最近组合交易日 · 2026-12-14.*每个组合交易日/s);
assert.equal(api.chartGeometry(p).port, null);
assert.match(api.chartTooltip(p, api.chartGeometry(p), 2), /组合净值.*较上一组合日 \+2\.00%/);
api.drawChart(p);
assert.match(legend.innerHTML, /中证全债 50%.*6 项等权/);
api.load({...data, portfolio:{...portfolio, members:portfolio.members.slice(1)}});
assert.equal(api.portAsset(), null);
""")
