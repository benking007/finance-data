"""Independent presentation and reference apps backed by schema metadata only."""

from collections import defaultdict
from html import escape
from pathlib import Path
import json
import shlex
from urllib.parse import quote, urlencode, urlsplit

from fastapi import FastAPI
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse

from .api_reference import dataset_entry, dataset_paths, reference_dataset
from .business_tables import business_tables
from .catalog import catalog_snapshot, load_profiles
from .web import fields_for


ASSETS = Path(__file__).with_name("public_static")
CLIENT_SCRIPT = Path(__file__).with_name("financedb_client.py")
CLIENT_DOWNLOAD = f"/downloads/{CLIENT_SCRIPT.name}"


def _origin(address):
    value = urlsplit(address)
    if (value.scheme not in {"http", "https"} or not value.hostname or value.username is not None
            or value.path not in {"", "/"} or value.query or value.fragment):
        raise ValueError("官网、文档与 API 地址须使用完整的 HTTP 或 HTTPS 源地址")
    return address.rstrip("/")


def _pack(value):
    return escape(json.dumps(value, ensure_ascii=False, indent=2))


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
<meta name="description" content="金融数据库的数据范围、个人 API 接入指南与字段说明。">
<title>{escape(title)}</title><link rel="stylesheet" href="/assets/public.css"><script defer src="/assets/public.js"></script></head>
<body><a class="skip-link" href="#main">跳到正文</a>
<header class="header"><div class="frame header-inner">
<a class="brand" href="{escape(website)}/"><span class="brand-mark" aria-hidden="true"><i></i><i></i><i></i></span>金融数据库</a>
<nav aria-label="主导航"><a href="{escape(website)}/"{home_state}>概览</a><a href="{escape(docs)}/"{docs_state}>API 说明书</a></nav>
</div></header>
<main id="main">{content}</main>
<footer class="footer"><div class="frame"><span>金融数据库</span><a href="{escape(docs)}/">API 说明书</a></div></footer>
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
<div class="actions"><a class="button primary" href="{escape(docs)}/">阅读 API 说明书</a>
<a class="button secondary" href="{CLIENT_DOWNLOAD}" download>下载签名客户端</a>
<a class="button secondary" href="#scope">查看数据范围</a></div>
</div><aside class="architecture" aria-label="查询流程">
<h2>一次查询如何完成</h2>
<ol><li><strong>自有程序签名</strong><span>使用内部签发的凭证</span></li>
<li><strong>HTTPS 接入</strong><span>校验签名、权限与额度</span></li>
<li><strong>返回查询结果</strong><span>命中内存缓存或直接查询业务库</span></li></ol>
</aside></div></section>
<section id="scope" class="frame section"><div class="section-heading"><h2>数据范围</h2><p>具体数据集、字段和筛选条件见说明书。</p></div>
<div class="markets">{catalog}</div></section>
<section class="frame section boundaries"><div class="section-heading"><h2>接入方式</h2><p>本人及自有程序使用签名凭证读取数据。公开页面展示接口说明和合成示例。</p></div>
<div class="facts"><div><h3>签名凭证</h3><p>私钥由内部工具签发，存放在调用端，用于生成短时请求签名。</p></div>
<div><h3>只读查询</h3><p>API 直接读取已入库的数据，采集写入由内部服务处理。</p></div>
<div><h3>查询缓存</h3><p>同权限的相同查询可短时复用内存结果，每次请求均校验凭证。</p></div></div></section>
"""


def _sidebar(entries, current=None):
    sections = []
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
    return _copyable(f'.venv/bin/python {CLIENT_SCRIPT.name} --key-file "$HOME/.config/financedb/key.json" {shlex.quote(url)}')


def _client_examples(url):
    python = f'''import json
from financedb_client import get

body = get("~/.config/financedb/key.json", {url!r})
print(json.loads(body))'''
    curl = f'''url={shlex.quote(url)}
headers="$(.venv/bin/python {CLIENT_SCRIPT.name} --sign-only --key-file "$HOME/.config/financedb/key.json" "$url")" &&
curl --fail-with-body --globoff --path-as-is \\
  -H "Signature-Input: $(jq -r '.\"Signature-Input\"' <<<"$headers")" \\
  -H "Signature: $(jq -r '.Signature' <<<"$headers")" \\
  "$url"'''
    return (f'<details><summary>Python 示例</summary>{_copyable(python, "复制代码")}</details>'
            f'<details><summary>cURL 示例</summary><p>在 Bash 中运行，使用 jq 读取生成的签名头。</p>'
            f'{_copyable(curl)}</details>')


def _docs_index(entries, api):
    setup = _copyable('python3 -m venv .venv\n.venv/bin/python -m pip install "cryptography>=41"')
    return f"""<div class="frame docs-layout">{_sidebar(entries)}<article class="documentation">
<h1>API 说明书</h1><p class="lead">直接查询已入库的金融数据。每个数据集均提供调用方法、字段说明和合成示例。</p>
<div class="actions"><a class="button secondary" href="/openapi.json" download="financedb-openapi.json">下载 OpenAPI</a></div>
<dl class="api-origin"><dt>API 地址</dt><dd><code>{escape(api)}</code></dd></dl>
<section id="quickstart"><h2>快速开始</h2><ol>
<li>在调用机器<a href="{CLIENT_DOWNLOAD}" download>下载签名客户端</a>，进入文件所在目录。以下命令适用于安装了 Python 3.11 或更高版本的 macOS 和 Linux。</li>
<li>创建虚拟环境并安装签名依赖。{setup}</li>
<li>将内部签发的私钥放到调用机器的 <code>~/.config/financedb/key.json</code>，执行 <code>chmod 600 "$HOME/.config/financedb/key.json"</code>。也可用 <code>--key-file</code> 指定实际路径。</li></ol>
{_command(api + '/v1/datasets')}
<p>从目录选择数据集，通过记录接口获取数据。把 <code>next_cursor</code> 传给下一次调用，并保持查询条件和字段顺序一致。分页期间，后续页面可能反映采集服务新写入的数据。</p>
<p>使用其他 HTTP 客户端时，可用 <code>--sign-only</code> 生成本次请求的签名头。每次请求或重试需使用新签名。</p>
{_client_examples(api + '/v1/datasets')}</section>
<section><h2>接口概览</h2><div class="table-scroll"><table><thead><tr><th scope="col">方法与路径</th><th scope="col">用途</th></tr></thead><tbody>
<tr><td><code>GET /v1/datasets</code></td><td>查看当前凭证可读取的数据集。</td></tr>
<tr><td><code>GET /v1/datasets/{{dataset_id}}</code></td><td>查看该数据集的字段及数据覆盖。</td></tr>
<tr><td><code>GET /v1/datasets/{{dataset_id}}/rows</code></td><td>筛选、分页读取记录，默认返回 JSON。</td></tr>
</tbody></table></div></section>
<section><h2>响应状态</h2><div class="table-scroll"><table><thead><tr><th scope="col">状态</th><th scope="col">处理方式</th></tr></thead><tbody>
<tr><td>401</td><td>检查凭证、签名和时间，再生成新签名。</td></tr>
<tr><td>403 / 404</td><td>检查操作权限或当前凭证可访问的数据集。</td></tr>
<tr><td>409</td><td>游标已失效，从第一页重新开始。</td></tr>
<tr><td>422</td><td>检查查询参数、字段和分页条件。</td></tr>
<tr><td>429</td><td>请求达到额度，按 <code>Retry-After</code> 等待后重试。</td></tr>
<tr><td>503</td><td>服务暂不可用，等待后使用新签名重试。</td></tr>
</tbody></table></div><p>错误返回包含 <code>error_code</code>、<code>message</code> 和 <code>request_id</code>。</p></section>
</article></div>"""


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
    return f"""<section><h2>{escape(operation['title'])}</h2>
<div class="endpoint"><span class="method">GET</span><code>{escape(operation['path'])}</code></div>
<p>{escape(operation['description'])}</p><div class="table-scroll"><table><thead><tr><th scope="col">参数</th>
<th scope="col">位置</th><th scope="col">说明</th></tr></thead><tbody>{parameters}</tbody></table></div>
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
<p><a href="/#quickstart">配置独立签名客户端</a></p>
<section><h2>字段字典</h2><div class="table-scroll"><table><thead><tr><th scope="col">字段</th><th scope="col">类型</th>
<th scope="col">单位</th><th scope="col">说明</th></tr></thead><tbody>{fields}</tbody></table></div></section>
{''.join(_operation(api, operation) for operation in doc['operations'])}</article></div>"""


def create_public_site(role, *, website_url, docs_url, api_url, openapi):
    if role not in {"website", "docs"}:
        raise ValueError("公开页面服务只支持 website 或 docs")
    website, docs, api = map(_origin, (website_url, docs_url, api_url))
    profiles = load_profiles()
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

    @app.get(CLIENT_DOWNLOAD, include_in_schema=False)
    def download_client():
        return FileResponse(CLIENT_SCRIPT, media_type="text/plain", filename=CLIENT_SCRIPT.name)

    @app.middleware("http")
    async def public_headers(request, call_next):
        response = await call_next(request)
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; connect-src 'none'; object-src 'none'; base-uri 'none'; frame-ancestors 'none'; form-action 'none'"
        )
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["Cache-Control"] = "public, max-age=300" if request.url.path.startswith("/assets/") else "no-cache"
        return response

    @app.get("/", response_class=HTMLResponse)
    def index():
        if role == "website":
            return _page("金融数据库", role, _website(entries, docs), website, docs)
        return _page("API 说明书 · 金融数据库", role, _docs_index(entries, api), website, docs)

    if role == "docs":
        @app.get("/datasets/{dataset_id}", response_class=HTMLResponse)
        def dataset(dataset_id):
            if dataset_id not in entries:
                return HTMLResponse(_page("数据集未开放 · 金融数据库", role,
                    '<section class="frame section"><h1>找不到该数据集</h1><p><a href="/">返回 API 说明书</a></p></section>',
                    website, docs), status_code=404)
            columns = business_tables[dataset_id].c.keys()
            fields = [field for field in fields_for(profiles[dataset_id]) if field["name"] in columns]
            detail = reference_dataset(entries[dataset_id], fields, local=False, admin=False)
            return _page(f"{detail['title']} · API 说明书", role, _dataset_page(entries, detail, api), website, docs)

        @app.get("/openapi.json")
        def openapi_document():
            return JSONResponse(openapi, headers={"Content-Disposition": 'attachment; filename="financedb-openapi.json"'})

    return app
