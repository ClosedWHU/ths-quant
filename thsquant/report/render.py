"""报告渲染：结构化数据 → 自包含 HTML →（可选）PDF。

HTML 内联 CSS、图表内嵌 base64，单文件可打印、可投递、可提交老师。
PDF 用 Playwright 的 page.pdf()（复用登录用的 Chrome，无需 weasyprint/GTK）。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any


def _md(text: str) -> str:
    try:
        from markdown_it import MarkdownIt
        return MarkdownIt("commonmark").enable("table").render(text)
    except Exception:
        import html
        return "<pre>" + html.escape(text) + "</pre>"


def render_html(title: str, subtitle: str, blocks: list[dict[str, Any]],
                footer: str = "") -> str:
    """blocks 每项 type ∈ {kpis, md, table, image}。

    kpis:  {"type":"kpis", "items":[(label, value, hint), ...]}
    md:    {"type":"md", "text": "markdown"}
    table: {"type":"table", "columns":[...], "rows":[[...], ...]}
    image: {"type":"image", "alt": "...", "b64": "..."}
    """
    body = []
    for b in blocks:
        t = b.get("type")
        if t == "kpis":
            cards = "".join(
                f'<div class="kpi"><div class="kpi-v">{v}</div>'
                f'<div class="kpi-l">{l}</div><div class="kpi-h">{h or ""}</div></div>'
                for l, v, h in b.get("items", []))
            body.append(f'<div class="kpis">{cards}</div>')
        elif t == "md":
            body.append(f'<section class="prose">{_md(b["text"])}</section>')
        elif t == "table":
            head = "".join(f"<th>{c}</th>" for c in b["columns"])
            rows = "".join("<tr>" + "".join(f"<td>{c}</td>" for c in r) + "</tr>"
                           for r in b["rows"])
            body.append(f'<section class="tbl-wrap"><table><thead><tr>{head}</tr></thead>'
                        f"<tbody>{rows}</tbody></table></section>")
        elif t == "image":
            body.append(f'<figure><img src="data:image/png;base64,{b["b64"]}" alt="{b.get("alt","")}"/>'
                        f'<figcaption>{b.get("alt","")}</figcaption></figure>')
        elif t == "html":
            body.append(b["html"])

    css = """
    <style>
      :root { --up:#d43f3f; --down:#1e9e6a; --ink:#1f2937; --muted:#6b7280; --line:#e5e7eb; }
      * { box-sizing: border-box; }
      body { font-family: "Microsoft YaHei","PingFang SC",sans-serif; color:var(--ink);
             max-width: 900px; margin: 0 auto; padding: 28px 32px; line-height:1.6; }
      h1 { font-size:1.7em; margin:0 0 2px; } h2 { border-bottom:2px solid var(--line); padding-bottom:4px; margin-top:26px; }
      .subtitle { color:var(--muted); font-size:0.92em; margin-bottom:18px; }
      .kpis { display:flex; flex-wrap:wrap; gap:12px; margin:14px 0; }
      .kpi { flex:1 1 150px; background:#f8fafc; border:1px solid var(--line); border-radius:8px; padding:12px 14px; }
      .kpi-v { font-size:1.5em; font-weight:700; }
      .kpi-l { color:var(--muted); font-size:0.85em; }
      .kpi-h { color:var(--muted); font-size:0.75em; }
      .prose { margin: 10px 0; }
      .tbl-wrap { overflow-x:auto; }
      table { border-collapse:collapse; width:100%; font-size:0.9em; margin:10px 0; }
      th,td { border:1px solid var(--line); padding:6px 10px; text-align:left; }
      th { background:#f1f5f9; }
      tr.up td { color:var(--up); } tr.down td { color:var(--down); }
      figure { margin:14px 0; text-align:center; }
      figure img { max-width:100%; border:1px solid var(--line); border-radius:6px; }
      figcaption { color:var(--muted); font-size:0.8em; margin-top:4px; }
      .footer { color:var(--muted); font-size:0.8em; margin-top:30px; border-top:1px solid var(--line); padding-top:8px; }
      @media print { body { max-width:none; } .kpis { gap:6px; } }
    </style>
    """
    footer_html = f'<div class="footer">{footer}</div>' if footer else ""
    return ("<!DOCTYPE html><html><head><meta charset='utf-8'>"
            f"<title>{title}</title>{css}</head><body>"
            f"<h1>{title}</h1><div class='subtitle'>{subtitle}</div>"
            + "".join(body) + footer_html + "</body></html>")


def html_to_pdf(html: str, out_path: str | Path, *, headless: bool = True) -> Path:
    """用 Playwright 把 HTML 转 PDF。返回输出路径。

    浏览器配置与 BrowserSession 一致：channel 走 THS_BROWSER_CHANNEL（空=自带
    Chromium），root 容器里加 --no-sandbox。不能在容器里硬编码 channel="chrome"。
    """
    import os
    out = Path(out_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    from playwright.sync_api import sync_playwright
    channel = os.environ.get("THS_BROWSER_CHANNEL", "chrome")
    launch = {"headless": headless}
    if channel:
        launch["channel"] = channel
    args = []
    if os.environ.get("THS_BROWSER_NO_SANDBOX") == "1":
        args += ["--no-sandbox", "--disable-dev-shm-usage"]
    if args:
        launch["args"] = args
    with sync_playwright() as pw:
        browser = pw.chromium.launch(**launch)
        page = browser.new_page()
        page.set_content(html, wait_until="networkidle")
        page.pdf(path=str(out), format="A4", print_background=True,
                 margin={"top": "16mm", "bottom": "16mm", "left": "14mm", "right": "14mm"})
        browser.close()
    return out


def save_html(html: str, out_path: str | Path) -> Path:
    out = Path(out_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(html, encoding="utf-8")
    return out
