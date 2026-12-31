"""Independent public website and API reference apps."""

from collections import defaultdict
from html import escape
from pathlib import Path
import json
import shlex
from urllib.parse import quote, urlencode, urlsplit

from fastapi import FastAPI
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, PlainTextResponse

from .api_reference import dataset_entry, dataset_paths, reference_dataset
from .public_agent_guide import AGENT_GUIDE_PATH, agent_guide_html, agent_guide_text
from .business_tables import business_tables
from .catalog import catalog_snapshot, is_tushare_link, load_profiles, public_profiles
from .public_accounts import mount_public_accounts
from .public_license import LICENSE_PATH, LICENSE_TITLE, MIT_PATH, MIT_TITLE, public_license_page, public_mit_page
from .realtime import realtime_catalog
from .realtime_query import PLATFORM_REFRESH_SECONDS, STALE_SECONDS
from .storage import as_of_field_name
from .web import fields_for


ASSETS = Path(__file__).with_name("public_static")
REALTIME_EXAMPLES = {
    "rt_k": ("600000.SH", "A 股盘中日 K，包含昨收、开盘、最高、最低和最新价。"),
    "rt_etf_k": ("510300.SH", "ETF 盘中日 K，包含最新价、日内价格区间和成交数据。"),
    "rt_idx_k": ("000001.SH", "沪深交易所指数盘中日 K，价格字段表示指数点位。"),
    "rt_sw_k": ("801053.SI", "申万行业指数的最新行情截面。"),
    "rt_hk_k": ("00700.HK", "港股盘中日 K，包含最新价、昨收和日内区间。"),
    "rt_cb_k": ("110101.SH", "可转债盘中日 K，含最新价和成交数据。公开查询使用已启用的互联网行情和平台快照，平台按每小时 1 次上游额度轮换沪市和深市。"),
    "rt_etf_sz_iopv": ("159103.SZ", "深市 ETF 的参考净值 IOPV、申赎笔数和份额。"),
    "rt_min": ("600000.SH", "A 股和可转债最近一根已闭合的 1 分钟 K 线。"),
    "rt_etf_min": ("510300.SH", "ETF 最近一根已闭合的 1 分钟 K 线。"),
    "rt_idx_min": ("000001.SH", "交易所指数最近一根已闭合的 1 分钟 K 线。"),
    "rt_fut_min": ("CU2701.SHF", "期货合约最近一根已闭合的 1 分钟 K 线，包含持仓量。"),
}
REALTIME_BUSINESS_FIELDS = {
    "ts_code": ("string", "带市场后缀的标的代码。"),
    "name": ("string", "标的名称。"),
    "freq": ("string", "分钟快照频率，当前为 1MIN。"),
    "pre_close": ("number", "上一交易日收盘值。"),
    "open": ("number", "周期开盘值。"),
    "high": ("number", "周期最高值。"),
    "low": ("number", "周期最低值。"),
    "close": ("number", "盘中日 K 的最新值，或已闭合分钟 K 的收盘值。"),
    "vol": ("number", "周期成交量，单位见该数据集的上游接口文档。"),
    "amount": ("number", "周期成交额，单位见该数据集的上游接口文档。"),
    "num": ("number", "开盘以来的成交笔数。"),
    "ask_price1": ("number", "卖一价。"),
    "ask_volume1": ("number", "卖一量。"),
    "bid_price1": ("number", "买一价。"),
    "bid_volume1": ("number", "买一量。"),
    "price": ("number", "最新成交价。"),
    "iopv": ("number", "最新基金份额参考净值。"),
    "pre_iopv": ("number", "上一交易日基金份额参考净值。"),
    "buy_num": ("number", "申购笔数。"),
    "buy_vol": ("number", "申购份额。"),
    "sell_num": ("number", "赎回笔数。"),
    "sell_vol": ("number", "赎回份额。"),
    "oi": ("number", "期货合约持仓量。"),
}
REALTIME_RESPONSE_FIELDS = {
    "dataset_id": ("string", "本次查询的数据集 ID。"),
    "status": ("string", "complete 表示所有请求代码均有返回，partial 表示部分缺失。"),
    "rows": ("array", "各代码的最新行情，沿用请求中去重后的代码顺序。"),
    "missing_codes": ("array", "本次未取得行情的代码列表。"),
    "platform_refresh_seconds": ("integer", f"平台快照轮询间隔，当前为 {PLATFORM_REFRESH_SECONDS} 秒。"),
    "source": ("string", "本行的来源，例如 tencent、tushare 或 platform。"),
    "source_layer": ("string", "取数层级，取值为 internet、tushare 或 platform。"),
    "source_time": ("string / null", "上游行情时间，使用 UTC。上游未提供时为 null。"),
    "collected_at": ("string", "服务实际取得快照的时间，使用 UTC。"),
    "age_seconds": ("integer", "行情时间距响应的秒数。上游未提供行情时间时，按采集时间计算。"),
    "stale": ("boolean", f"行情超过 {STALE_SECONDS} 秒或时间异常时为 true。每行独立判断。"),
}


def _origin(address):
    value = urlsplit(address)
    if (value.scheme not in {"http", "https"} or not value.hostname or value.username is not None
            or value.path not in {"", "/"} or value.query or value.fragment):
        raise ValueError("官网、文档与 API 地址须使用完整的 HTTP 或 HTTPS 源地址")
    return address.rstrip("/")


def _pack(value):
    return escape(json.dumps(value, ensure_ascii=False, indent=2))


def _doc_anchor(url) -> str:
    """Render an upstream document link. Missing values and tushare.pro links are omitted."""
    if is_tushare_link(url) or not isinstance(url, str) or not url.strip():
        return ""
    parsed = urlsplit(url.strip())
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        return ""
    return f'<a href="{escape(url.strip())}">接口说明</a>'


def _groups(entries):
    groups = defaultdict(list)
    for entry in entries.values():
        groups[entry["category"]].append(entry)
    return groups


def _page(title, current, content, website, docs):
    home_state = ' aria-current="page"' if current == "website" else ""
    docs_state = ' aria-current="page"' if current == "docs" else ""
    return f"""<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="description" content="金融数据库的数据范围、API 接入指南与字段说明。">
<title>{escape(title)}</title><link rel="stylesheet" href="/assets/public.css"><script defer src="/assets/public.js"></script></head>
<body><a class="skip-link" href="#main">跳到正文</a>
<header class="header"><div class="frame header-inner">
<a class="brand" href="{escape(website)}/"><span class="brand-mark" aria-hidden="true"><i></i><i></i><i></i></span>金融数据库</a>
<nav aria-label="主导航"><a href="{escape(website)}/"{home_state}>概览</a><a href="{escape(docs)}/"{docs_state}>API 说明书</a><a href="{escape(website)}/account">我的账户</a></nav>
</div></header>
<main id="main">{content}</main>
<footer class="footer"><div class="frame"><span>金融数据库</span><nav aria-label="页脚"><a href="{escape(docs)}/">API 说明书</a><a href="{LICENSE_PATH}">{LICENSE_TITLE}</a><a href="{MIT_PATH}">{MIT_TITLE}</a></nav></div></footer>
</body></html>"""


def _website(entries, docs):
    groups = _groups(entries)
    catalog = "".join(
        f'<article class="market"><h3>{escape(name)}</h3><p>{escape("、".join(entry["title"] for entry in group[:4]))}</p>'
        f'<a href="{escape(docs)}/?{escape(urlencode({"q": name}))}#catalog">查看数据集</a></article>'
        for name, group in groups.items()
    )
    return f"""
<section class="hero"><div class="frame hero-inner"><div>
<h1>金融数据库</h1>
<p class="hero-description">在自己的程序中读取已入库的金融数据。通过统一 API 查看数据集、按代码和日期筛选记录，并用游标获取后续页面。</p>
<div class="actions"><a class="button primary" href="/register">注册账户</a>
<a class="button secondary" href="{escape(docs)}/">阅读 API 说明书</a></div>
</div><aside class="architecture" aria-label="查询流程">
<h2>一次查询如何完成</h2>
<ol><li><strong>生成 API Key</strong><span>注册并在账户中生成密钥</span></li>
<li><strong>HTTPS 接入</strong><span>通过 X-API-Key 请求头提交密钥</span></li>
<li><strong>返回查询结果</strong><span>命中内存缓存或直接查询业务库</span></li></ol>
</aside></div></section>
<section id="scope" class="frame section"><div class="section-heading"><h2>数据范围</h2><p>具体数据集、字段和筛选条件见说明书。</p></div>
<div class="markets">{catalog}</div></section>
<section class="frame section boundaries"><div class="section-heading"><h2>接入方式</h2><p>可以通过 cURL、Python 或自己的程序读取数据。</p></div>
<div class="facts"><div><h3>API Key</h3><p>登录后可以生成、重置或撤销密钥，查看当天的调用额度。</p></div>
<div><h3>只读查询</h3><p>API 直接读取已入库的数据，采集写入由内部服务处理。</p></div>
<div><h3>查询缓存</h3><p>同权限的相同查询可短时复用内存结果，每次请求均校验凭证。</p></div></div></section>
"""


def _sidebar(entries, current=None):
    live_current = ' aria-current="page"' if current == "realtime" else ""
    live_links = [f'<li data-dataset data-search="实时行情 实时数据集 使用说明 realtime">'
                  f'<a href="/realtime"{live_current}><span>实时行情使用说明</span></a></li>']
    for dataset in realtime_catalog():
        key, title = dataset["id"], dataset["title"]
        active = ' aria-current="page"' if key == current else ""
        live_links.append(f'<li data-dataset data-search="实时 {escape(key)} {escape(title)}">'
                          f'<a href="/realtime/{quote(key)}"{active}><span>{escape(title)}</span>'
                          f'<code>{escape(key)}</code></a></li>')
    sections = [f'<section data-category><h3>实时数据</h3><ul>{"".join(live_links)}</ul></section>']
    for category, group in _groups(entries).items():
        links = []
        for entry in group:
            dataset_id = entry["id"]
            active = ' aria-current="page"' if dataset_id == current else ""
            searchable = " ".join([category, *entry["path"], dataset_id, entry["title"]])
            links.append(f'<li data-dataset data-search="{escape(searchable)}"><a href="/datasets/{quote(dataset_id)}"{active}>'
                         f'<span>{escape(entry["title"])}</span><code>{escape(dataset_id)}</code></a></li>')
        sections.append(f'<section data-category><h3>{escape(category)}</h3><ul>{"".join(links)}</ul></section>')
    return f"""<aside class="sidebar" id="catalog" aria-label="数据集目录">
<h2>数据集目录</h2><label for="catalog-search">查找数据集</label>
<input id="catalog-search" type="search" placeholder="名称、分类或 ID" autocomplete="off">
<p id="catalog-empty" role="status" hidden>没有符合条件的数据集。</p><nav aria-label="数据集">{"".join(sections)}</nav></aside>"""


def _copyable(code, button="复制命令"):
    return (f'<div class="command"><button class="copy" type="button" data-copy hidden>{button}</button>'
            f'<pre><code>{escape(code)}</code></pre></div>')


def _command(url):
    return _copyable(
        f'''printf 'X-API-Key: %s\\n' "$FINANCEDB_API_KEY" | curl --fail-with-body -H @- {shlex.quote(url)}'''
    )


def _python_example(url):
    python = f'''import json
import os
from urllib.request import Request, urlopen

request = Request({url!r})
request.add_unredirected_header("X-API-Key", os.environ["FINANCEDB_API_KEY"])
with urlopen(request, timeout=15) as response:
    print(json.load(response))'''
    return f'<details><summary>Python 示例</summary>{_copyable(python, "复制代码")}</details>'


def _docs_index(entries, website, api):
    return f"""<div class="frame docs-layout">{_sidebar(entries)}<article class="documentation">
<h1>API 说明书</h1><p class="lead">直接查询已入库的金融数据。每个数据集均提供调用方法、字段说明和合成示例。</p>
<div class="actions"><a class="button secondary" href="/openapi.json" download="financedb-openapi.json">下载 OpenAPI</a>
<a class="button secondary" href="/agent">取数说明</a>
<a class="button secondary" href="{AGENT_GUIDE_PATH}">下载 llms.txt</a></div>
<dl class="api-origin"><dt>API 地址</dt><dd><code>{escape(api)}</code></dd></dl>
<section id="quickstart"><h2>快速开始</h2><ol>
<li><a href="{escape(website)}/register">注册账户</a>，然后在<a href="{escape(website)}/account">我的账户</a>生成 API Key。完整密钥仅在生成时显示。</li>
<li>在调用环境中设置 <code>FINANCEDB_API_KEY</code>，通过 <code>X-API-Key</code> 请求头查询数据。</li></ol>
{_command(api + '/v1/datasets')}
{_python_example(api + '/v1/datasets')}
<p>我的账户显示今日用量和剩余额度，额度在北京时间 00:00 重置。重置或撤销后，旧密钥立即失效。</p>
<p>数据集授权只在开放站点 <a href="{escape(website)}/admin/users">用户管理</a>办理。生产地址是 <code>https://open-api.invstbot.com/admin/users</code>。</p>
<p>从目录选择数据集，通过记录接口获取数据。把 <code>next_cursor</code> 传给下一次调用，并保持查询条件和字段顺序一致。分页期间，后续页面可能反映采集服务新写入的数据。</p>
</section>
<section id="fetch"><h2>推荐取数顺序</h2>
<ol>
<li>先 <code>GET /v1/datasets</code>，只看到已授权的表。</li>
<li>再 <code>GET /v1/datasets/{{dataset_id}}</code>，核对字段、业务键、覆盖和 <code>point_in_time</code>。</li>
<li>然后按 <code>code</code>、<code>start</code>、<code>end</code>、<code>fields</code> 取行；带公告日的表可用 <code>as_of</code>。</li>
<li>用 <code>next_cursor</code> 翻页。CSV 只下载当前页。</li>
</ol>
<p>外部 Agent 和脚本请按 <a href="/agent">取数说明</a> 或 <a href="{AGENT_GUIDE_PATH}"><code>/llms.txt</code></a> 调用。实时先看 <code>/v1/realtime</code>，按代码最多 20 个，必须读 <code>stale</code>。默认不穿透 Tushare。空值保持空，不要补零。未授权是 403，未登记是 404。大结果先落盘，对话只报摘要。</p>
</section>
<section id="windows"><h2>大表查询纪律</h2>
<p>有日期或代码字段的大表必须带代码或日期窗口，禁止用行接口无筛选扫全表。继续使用游标和 CSV。名录、日历等小表可以不带窗口。当前服务端仍接受缺窗口的大表请求；这是公开契约里的调用纪律。</p>
</section>
<section id="catalog-fields"><h2>目录字段</h2>
<p>目录和定义接口会返回 <code>complete_date</code>、<code>coverage_ratio</code>、<code>point_in_time</code>、<code>updated</code>。目录里的 <code>updated</code> 只表示最新一期覆盖达标，不是单只股票已经更新。陆续披露表看 <code>complete_date</code>，不要把表级 <code>max_date</code> 当成全部代码都已到齐。带公告日的表可用 <code>as_of</code>。</p>
</section>
<section><h2>接口概览</h2><div class="table-scroll"><table><thead><tr><th scope="col">方法与路径</th><th scope="col">用途</th></tr></thead><tbody>
<tr><td><code>GET /v1/datasets</code></td><td>查看当前凭证可读取的数据集。</td></tr>
<tr><td><code>GET /v1/datasets/{{dataset_id}}</code></td><td>查看该数据集的字段及数据覆盖。</td></tr>
<tr><td><code>GET /v1/datasets/{{dataset_id}}/rows</code></td><td>筛选、分页读取记录，默认返回 JSON。大表须带代码或日期窗口。</td></tr>
<tr><td><a href="/realtime#directory"><code>GET /v1/realtime</code></a></td><td>查看已开放的实时行情表和字段。</td></tr>
<tr><td><a href="/realtime#query"><code>GET /v1/realtime/{{dataset_id}}?codes=...</code></a></td><td>按代码批量查询最新行情及数据来源。最多 20 个代码，须读 stale。</td></tr>
</tbody></table></div></section>
<section id="realtime"><h2>实时行情</h2>
<p>查看各实时数据集的市场、支持的字段和代码示例，再选择要查询的数据集。</p>
<p><a class="button secondary" href="/realtime">查看实时行情使用说明</a></p>
{_command(api + '/v1/realtime')}
{_command(api + '/v1/realtime/rt_k?codes=600000.SH,000001.SZ')}
</section>
<section id="errors"><h2>响应状态</h2><div class="table-scroll"><table><thead><tr><th scope="col">状态</th><th scope="col">处理方式</th></tr></thead><tbody>
<tr><td>401</td><td>检查 X-API-Key 请求头，在账户中确认密钥仍有效。</td></tr>
<tr><td>403</td><td><code>dataset_forbidden</code>：账户未获授权读取该数据集。授权只在开放站点用户管理办理。<code>GET /v1/datasets</code> 只列出已授权的数据集。</td></tr>
<tr><td>404</td><td><code>dataset_not_found</code>：数据集未登记或未开放。检查数据集 ID。未授权是 403，不是 404。</td></tr>
<tr><td>409</td><td><code>cursor_expired</code>：游标已失效，从第一页重新开始。</td></tr>
<tr><td>422</td><td>检查查询参数、字段和分页条件。</td></tr>
<tr><td>429</td><td>按 <code>error_code</code> 区分：<code>rate_limited</code> 分钟频率超限，按 <code>Retry-After</code> 退避重试；<code>concurrency_limited</code> 并发上限；<code>limiter_saturated</code> 限流表打满；<code>daily_quota_exceeded</code> 今日额度用尽，停止自动重试，等到北京时间次日 00:00。四种情况都保留 <code>Retry-After</code>。旧调用方若写死 <code>quota_exceeded</code>，应把这四个码都视为 429。</td></tr>
<tr><td>503</td><td>服务暂不可用。查询超时或繁忙时可缩短日期窗口后重试。</td></tr>
</tbody></table></div><p>错误返回包含 <code>error_code</code>、<code>message</code> 和 <code>request_id</code>。</p></section>
</article></div>"""


def _realtime_fields(fields, details):
    rows = []
    for name in fields:
        kind, description = details[name]
        rows.append(f'<tr><th scope="row"><code>{escape(name)}</code></th><td>{escape(kind)}</td>'
                    f'<td>{escape(description)}</td></tr>')
    return ('<div class="table-scroll"><table><thead><tr><th scope="col">字段</th><th scope="col">类型</th>'
            f'<th scope="col">说明</th></tr></thead><tbody>{"".join(rows)}</tbody></table></div>')


def _realtime_guide(entries, realtime, website, api):
    rows = []
    for key, entry in realtime.items():
        code, summary = REALTIME_EXAMPLES[key]
        rows.append(f'<tr><th scope="row"><a href="/realtime/{quote(key)}">{escape(entry["title"])}</a>'
                    f'<br><code>{escape(key)}</code></th><td>{escape(summary)}</td><td><code>{escape(code)}</code></td></tr>')
    directory_example = {"datasets": [realtime["rt_k"]], "platform_refresh_seconds": PLATFORM_REFRESH_SECONDS}
    quote_example = {
        "dataset_id": "rt_k", "status": "partial", "rows": [{
            "ts_code": "600000.SH", "close": 10.62, "source": "platform", "source_layer": "platform",
            "source_time": "2026-11-25T02:00:00Z", "collected_at": "2026-11-25T02:04:00Z",
            "age_seconds": 260, "stale": True,
        }], "missing_codes": ["000001.SZ"], "platform_refresh_seconds": PLATFORM_REFRESH_SECONDS,
    }
    sample_query = api + "/v1/realtime/rt_k?codes=600000.SH,000001.SZ"
    return f"""<div class="frame docs-layout">{_sidebar(entries, 'realtime')}<article class="documentation">
<p class="breadcrumb"><a href="/">API 说明书</a> / 实时行情</p>
<h1>实时行情使用说明</h1>
<p class="lead">先选择标的所属的数据集，再按代码读取最新行情。每条结果会标明取数来源和行情时间。</p>
<dl class="api-origin"><dt>API 地址</dt><dd><code>{escape(api)}</code></dd></dl>
<section id="realtime-datasets"><h2>实时数据集</h2>
<p>点击数据集查看其字段和调用示例。实际开放范围以 <a href="#directory"><code>GET /v1/realtime</code></a> 返回为准。</p>
<div class="table-scroll"><table><thead><tr><th scope="col">数据集</th><th scope="col">数据范围</th>
<th scope="col">代码示例</th></tr></thead><tbody>{''.join(rows)}</tbody></table></div></section>
<section id="directory"><h2>获取已开放的实时数据集</h2>
<div class="endpoint"><span class="method">GET</span><code>/v1/realtime</code></div>
<p>在<a href="{escape(website)}/account">我的账户</a>生成 API Key，将其放入 <code>FINANCEDB_API_KEY</code> 环境变量。两个接口均通过 <code>X-API-Key</code> 请求头鉴权。目录使用无参数请求。</p>
{_command(api + '/v1/realtime')}
<p>每个数据集包含 <code>id</code>、<code>title</code>、<code>doc_url</code>、<code>fields</code> 和 <code>frequency</code>。分钟行情的频率为 <code>1MIN</code>，快照数据集的频率为 <code>null</code>。<code>datasets</code> 为空表示该服务当前没有开放的实时数据集。</p>
<details><summary>目录合成响应示例</summary><pre><code>{_pack(directory_example)}</code></pre></details></section>
<section id="query"><h2>按代码查询最新行情</h2>
<div class="endpoint"><span class="method">GET</span><code>/v1/realtime/{{dataset_id}}</code></div>
<div class="table-scroll"><table><thead><tr><th scope="col">参数</th><th scope="col">位置</th><th scope="col">说明</th></tr></thead><tbody>
<tr><th scope="row"><code>dataset_id</code></th><td>路径 · 必填</td><td>使用实时目录返回的 ID，例如 <code>rt_k</code>。</td></tr>
<tr><th scope="row"><code>codes</code></th><td>查询 · 必填</td><td>传一次，使用英文逗号分隔，最多 20 个不同代码。代码须为具体标的，按数据集示例填写交易所后缀。服务会去掉首尾空格、转为大写并去重。</td></tr>
</tbody></table></div>
<p>接口只接受 <code>codes</code> 查询参数。按市场和频率选择数据集即可读取最新快照。</p>
{_command(sample_query)}
{_python_example(sample_query)}
<h3>合成响应示例</h3><pre><code>{_pack(quote_example)}</code></pre>
<p>示例中，<code>600000.SH</code> 命中了平台保存的旧快照，<code>000001.SZ</code> 未能取得行情。返回状态为 HTTP 200，<code>status</code> 为 <code>partial</code>。</p></section>
<section id="response"><h2>返回字段与行情来源</h2>
<p>服务按代码先查已启用的互联网行情，再查平台快照。只有账号开通「Tushare 实时穿透」后，服务才会向 Tushare 补查仍缺失或快照已过期的代码。</p>
<p>未取得新行情时，接口会保留已有的平台快照，并用 <code>stale: true</code> 标记过期行情。同一次查询可能返回多个来源的数据，字段以各来源实际提供的内容为准。</p>
<p><code>rt_cb_k</code> 查询使用已启用的互联网行情和平台快照。该表的上游额度由后台统一使用，按每小时 1 次轮换更新沪市和深市。</p>
{_realtime_fields(REALTIME_RESPONSE_FIELDS, REALTIME_RESPONSE_FIELDS)}
<p>平台在各市场交易时段每 {PLATFORM_REFRESH_SECONDS} 秒尝试更新。休市时可在数据运营手动刷新，调用方仍可读取最后一条平台快照，并按 <code>stale</code> 判断新鲜度。</p></section>
<section id="errors"><h2>常见响应</h2><div class="table-scroll"><table><thead><tr><th scope="col">状态</th>
<th scope="col">含义</th></tr></thead><tbody>
<tr><th scope="row">401</th><td>检查 <code>X-API-Key</code> 是否有效。</td></tr>
<tr><th scope="row">404</th><td>数据集不存在或未开放，先查询实时目录。</td></tr>
<tr><th scope="row">422</th><td>检查代码格式、数量及是否重复传了 <code>codes</code> 参数。</td></tr>
<tr><th scope="row">429</th><td>按 <code>error_code</code> 区分分钟限流、日额度、并发上限和限流表打满，并按 <code>Retry-After</code> 处理。日额度用尽后停止自动重试。</td></tr>
<tr><th scope="row">503</th><td><code>realtime_unavailable</code> 表示本次请求的代码均无可用行情。</td></tr>
</tbody></table></div></section></article></div>"""


def _realtime_dataset_page(entries, dataset, api):
    key, title = dataset["id"], dataset["title"]
    code, description = REALTIME_EXAMPLES[key]
    query = urlencode({"codes": code})
    fields = (*dataset["fields"], "source", "source_layer", "age_seconds", "stale")
    frequency = dataset["frequency"]
    frequency_note = f'此数据集的 <code>freq</code> 固定为 {escape(frequency)}。' if frequency else ""
    doc_anchor = _doc_anchor(dataset.get("doc_url"))
    doc_note = f" {doc_anchor}" if doc_anchor else ""
    return f"""<div class="frame docs-layout">{_sidebar(entries, key)}<article class="documentation">
<p class="breadcrumb"><a href="/">API 说明书</a> / <a href="/realtime">实时行情</a></p>
<h1>{escape(title)}</h1><p><code class="dataset-id">{escape(key)}</code></p>
<p class="lead">{escape(description)}</p>
<section id="request"><h2>调用方式</h2>
<div class="endpoint"><span class="method">GET</span><code>/v1/realtime/{quote(key)}</code></div>
<p>通过 <code>X-API-Key</code> 请求头鉴权。<code>codes</code> 为必填查询参数，可用英文逗号分隔最多 20 个不同代码。{frequency_note}</p>
{_command(f'{api}/v1/realtime/{quote(key)}?{query}')}
<p>确认该服务已开放此数据集，并查看批量返回的合成响应示例。<a href="/realtime#directory">开放目录</a> · <a href="/realtime#query">响应示例</a></p></section>
<section id="fields"><h2>字段字典</h2>
<p>行情字段随实际来源而变化，未提供的值可能为空或省略。成交字段的量纲见该市场的上游文档。{doc_note}</p>
{_realtime_fields(fields, REALTIME_BUSINESS_FIELDS | REALTIME_RESPONSE_FIELDS)}</section></article></div>"""


def _operation(api, operation):
    replacements = {
        "code": "按数据集代码字段精确匹配，最长 128 字符。发送前按 URL 规则编码。",
        "cursor": "原样传入上一页的 next_cursor，并保留筛选条件、字段顺序及每页行数。第一页省略。",
    }
    parameters = "".join(
        f'<tr><th scope="row"><code>{escape(parameter["name"])}</code></th>'
        f'<td>{escape(parameter["location"])} · {"必填" if parameter["required"] else "可选"}</td>'
        f'<td>{escape(replacements.get(parameter["name"], parameter["description"]))}</td></tr>'
        for parameter in operation["parameters"]
    )
    query = urlencode(operation.get("example_query", {}))
    url = f'{api}{operation["path"]}' + (f"?{query}" if query else "")
    response_fields = "".join(
        f'<tr><th scope="row"><code>{escape(field["name"])}</code></th><td>{escape(field["type"] or "—")}</td>'
        f'<td>{escape(field["description"])}</td></tr>'
        for field in operation.get("response_fields") or ()
    )
    response_table = (
        '<h3>返回字段</h3><div class="table-scroll"><table><thead><tr><th scope="col">字段</th>'
        f'<th scope="col">类型</th><th scope="col">说明</th></tr></thead><tbody>{response_fields}</tbody></table></div>'
        if response_fields else ""
    )
    return f"""<section><h2>{escape(operation['title'])}</h2>
<div class="endpoint"><span class="method">GET</span><code>{escape(operation['path'])}</code></div>
<p>{escape(operation['description'])}</p><div class="table-scroll"><table><thead><tr><th scope="col">参数</th>
<th scope="col">位置</th><th scope="col">说明</th></tr></thead><tbody>{parameters}</tbody></table></div>
{response_table}
<h3>调用示例</h3>{_command(url)}<h3>合成响应示例</h3><pre><code>{_pack(operation['response_example'])}</code></pre></section>"""


def _dataset_page(entries, doc, api):
    fields = "".join(
        f'<tr><th scope="row"><code>{escape(field["name"])}</code></th><td>{escape(field["type"] or "—")}</td>'
        f'<td>{escape(field["unit"] or "—")}</td><td>{escape(field["description"] or "—")}</td></tr>'
        for field in doc["fields"]
    )
    return f"""<div class="frame docs-layout">{_sidebar(entries, doc['id'])}<article class="documentation">
<p class="breadcrumb"><a href="/">API 说明书</a><span> / {escape(' / '.join(doc['path'][:-1]))}</span></p>
<h1>{escape(doc['title'])}</h1><p><code class="dataset-id">{escape(doc['id'])}</code></p>
<p class="lead">{escape(doc['description'])}</p>
<p><a href="/#quickstart">获取 API Key 与调用指南</a></p>
<section><h2>字段字典</h2><p>单位以数据集标注为准。破折号表示该字段没有单位或未明确标注，接口保留原始数值。</p>
<div class="table-scroll"><table><thead><tr><th scope="col">字段</th><th scope="col">类型</th>
<th scope="col">单位</th><th scope="col">说明</th></tr></thead><tbody>{fields}</tbody></table></div></section>
{''.join(_operation(api, operation) for operation in doc['operations'])}</article></div>"""


def create_public_site(role, *, website_url, docs_url, api_url, openapi, accounts_path=None, preview=False):
    if role not in {"website", "docs"}:
        raise ValueError("公开页面服务只支持 website 或 docs")
    website, docs, api = map(_origin, (website_url, docs_url, api_url))
    profiles = public_profiles(load_profiles())
    paths = dataset_paths(catalog_snapshot(profiles))
    entries = {key: dataset_entry(profile, paths.get(key), columns=business_tables[key].c.keys(), csv_allowed=True)
               for key, profile in profiles.items() if key in business_tables}
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)

    @app.get("/assets/public.css", include_in_schema=False)
    def stylesheet():
        return FileResponse(ASSETS / "public.css", media_type="text/css")

    @app.get("/assets/public.js", include_in_schema=False)
    def script():
        return FileResponse(ASSETS / "public.js", media_type="text/javascript")

    @app.middleware("http")
    async def public_headers(request, call_next):
        response = await call_next(request)
        response.headers.setdefault("Content-Security-Policy",
            "default-src 'self'; connect-src 'none'; object-src 'none'; base-uri 'none'; frame-ancestors 'none'; form-action 'none'"
        )
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers.setdefault(
            "Cache-Control", "public, max-age=300" if request.url.path.startswith("/assets/") else "no-cache"
        )
        return response

    @app.get("/", response_class=HTMLResponse)
    def index():
        if role == "website":
            return _page("金融数据库", role, _website(entries, docs), website, docs)
        return _page("API 说明书 · 金融数据库", role, _docs_index(entries, website, api), website, docs)

    @app.get(LICENSE_PATH, response_class=HTMLResponse)
    def license_page():
        return _page(f"{LICENSE_TITLE} · 金融数据库", role, public_license_page(), website, docs)

    @app.get(MIT_PATH, response_class=HTMLResponse)
    def mit_page():
        return _page(f"{MIT_TITLE} · 金融数据库", role, public_mit_page(), website, docs)

    if role == "website":
        mount_public_accounts(app, origin=website, docs_url=docs, profiles=profiles, accounts_path=accounts_path,
                              preview=preview)

    if role == "docs":
        realtime = {item["id"]: item for item in realtime_catalog()}

        @app.get("/realtime", response_class=HTMLResponse)
        def realtime_guide():
            return _page("实时行情使用说明 · 金融数据库", role,
                         _realtime_guide(entries, realtime, website, api), website, docs)

        @app.get("/realtime/{dataset_id}", response_class=HTMLResponse)
        def realtime_dataset(dataset_id):
            item = realtime.get(dataset_id)
            if item is None:
                return HTMLResponse(_page("实时数据集不存在 · 金融数据库", role,
                    '<section class="frame section"><h1>找不到该实时数据集</h1><p><a href="/realtime">查看实时数据集</a></p></section>',
                    website, docs), status_code=404)
            return _page(f"{item['title']} · 实时行情", role, _realtime_dataset_page(entries, item, api), website, docs)

        @app.get("/datasets/{dataset_id}", response_class=HTMLResponse)
        def dataset(dataset_id):
            if dataset_id not in entries:
                return HTMLResponse(_page("数据集未开放 · 金融数据库", role,
                    '<section class="frame section"><h1>找不到该数据集</h1><p><a href="/">返回 API 说明书</a></p></section>',
                    website, docs), status_code=404)
            columns = business_tables[dataset_id].c.keys()
            fields = [field for field in fields_for(profiles[dataset_id]) if field["name"] in columns]
            field = as_of_field_name(profiles[dataset_id], business_tables[dataset_id])
            detail = reference_dataset(entries[dataset_id], fields, local=False, admin=False, as_of_field=field)
            return _page(f"{detail['title']} · API 说明书", role, _dataset_page(entries, detail, api), website, docs)

        @app.get("/agent", response_class=HTMLResponse)
        def agent_guide():
            return _page("取数说明 · 金融数据库", role, agent_guide_html(api_url=api, docs_url=docs), website, docs)

        @app.get(AGENT_GUIDE_PATH)
        def agent_guide_text_file():
            return PlainTextResponse(agent_guide_text(api_url=api, docs_url=docs),
                                     media_type="text/plain; charset=utf-8")

        @app.get("/openapi.json")
        def openapi_document():
            return JSONResponse(openapi, headers={"Content-Disposition": 'attachment; filename="financedb-openapi.json"'})

    return app
