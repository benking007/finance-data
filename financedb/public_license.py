"""Public license and usage statement for the website, docs, and dashboard."""

from html import escape
from pathlib import Path


LICENSE_PATH = "/license"
MIT_PATH = "/mit"
LICENSE_TITLE = "许可与使用说明"
MIT_TITLE = "MIT 许可证"
ROOT_LICENSE = Path(__file__).resolve().parent.parent / "LICENSE"

# Public copy: no upstream product names, no pass-through wording, no per-source attribution list.
LICENSE_SECTIONS = (
    ("软件", (
        "本站软件和随附文档按 MIT 许可证提供。您可以按该许可证使用、复制和分发软件。"
        "软件按现状提供，不附带任何明示或默示保证。MIT 许可证只适用于软件，不适用于本站提供的数据。",
    )),
    ("数据不可再分发", (
        "本站数据不可再分发。您通过网页、接口或下载取得的数据，只供本账号在授权范围内查询和使用。"
        "请勿向他人提供、转售、转载、镜像，请勿汇编成对外提供的数据产品，"
        "也请勿做成可供未授权方继续取用的数据服务。下载得到的查询结果同样属于本站数据，适用同一规则。",
    )),
    ("查询使用", (
        "查询须使用本站账户和有效密钥。您能读取哪些数据集，以开放站点按账号授予的范围为准。"
        "注册账户本身不授予数据读取权。授权可以调整或撤销。",
    )),
    ("禁止事项", (
        "请勿出借、转让或公开密钥。请勿绕过授权、额度或访问控制。"
        "请勿把本站数据再分发给未获本站授权的一方。请勿把本站数据或计算结果表述为投资建议。",
    )),
    ("来源归属", (
        "本站数据来自公开披露、数据服务和本库计算。页面或接口如已标明来源，请保留。"
        "本站展示或提供数据，不表示相关来源机构对本站或您的使用作出背书。",
    )),
    ("不保证", (
        "数据和计算结果按现状提供。本站不保证完整、准确或及时，也不构成投资建议。"
        "您根据本站数据所作的判断和决定，由您自行承担。",
    )),
    ("授权仍按账号", (
        "每个账号能查询的范围，仍以开放站点的数据集授权为准。本说明不扩大任何账号的读取范围。",
    )),
)

REGISTER_CONSENT_ERROR = "请先阅读并同意许可与使用说明"


def mit_license_text():
    return ROOT_LICENSE.read_text(encoding="utf-8")


def license_article_html():
    blocks = [
        "<p>请在使用本站前阅读本说明。软件许可和数据规则分开适用。</p>",
    ]
    for heading, paragraphs in LICENSE_SECTIONS:
        blocks.append(f"<section><h2>{escape(heading)}</h2>")
        for paragraph in paragraphs:
            blocks.append(f"<p>{escape(paragraph)}</p>")
        if heading == "软件":
            blocks.append(f'<p>MIT 许可证全文见<a href="{MIT_PATH}">本站 MIT 许可证页</a>。</p>')
        blocks.append("</section>")
    return "".join(blocks)


def mit_article_html():
    return (
        "<p>本站软件和随附文档按 MIT 许可证提供。MIT 许可证只适用于软件，不适用于本站提供的数据。"
        f'数据使用规则见<a href="{LICENSE_PATH}">许可与使用说明</a>。</p>'
        f'<pre class="license-text">{escape(mit_license_text())}</pre>'
    )


def public_license_page():
    return (
        f'<article class="frame section license-page"><h1>{LICENSE_TITLE}</h1>'
        f"{license_article_html()}</article>"
    )


def public_mit_page():
    return (
        f'<article class="frame section license-page"><h1>{MIT_TITLE}</h1>'
        f"{mit_article_html()}</article>"
    )


def dashboard_document(title, body):
    return f"""<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>{escape(title)} · 行情看板</title>
<link rel="icon" href="data:,">
<link rel="stylesheet" href="/assets/dashboard.css">
<link rel="stylesheet" href="/assets/license.css"></head>
<body class="license-body">
<header class="top"><div class="top-in"><a class="brand" href="/"><span class="logo" aria-hidden="true">行</span>行情看板</a></div></header>
<main class="wrap license-page"><h1>{escape(title)}</h1>{body}
<p class="license-back"><a href="/">返回行情看板</a></p></main>
<footer class="foot"><p><a href="{LICENSE_PATH}">{LICENSE_TITLE}</a> · <a href="{MIT_PATH}">{MIT_TITLE}</a></p></footer>
</body></html>"""


def dashboard_license_html():
    return dashboard_document(LICENSE_TITLE, license_article_html())


def dashboard_mit_html():
    return dashboard_document(MIT_TITLE, mit_article_html())
