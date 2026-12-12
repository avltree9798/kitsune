"""A deliberately small, *safe* Markdown renderer for mail (HTML is always escaped first)."""

from __future__ import annotations

import html
import re

LAYOUT = (
    "<!doctype html><html><head><meta charset='utf-8'><meta name='viewport' content='width=device-width'>"
    "<style>body{{font-family:-apple-system,Segoe UI,Helvetica,Arial,sans-serif;background:#f4f4f1;margin:0;padding:24px;color:#333}}"
    ".card{{max-width:600px;margin:0 auto;background:#fff;border-radius:8px;padding:32px}}"
    "h1{{font-size:20px}}a.button{{display:inline-block;background:#e8590c;color:#fff;padding:10px 18px;border-radius:6px;text-decoration:none}}"
    "code{{background:#f1f1f1;padding:2px 4px;border-radius:3px}}.footer{{text-align:center;color:#999;font-size:12px;margin-top:16px}}</style>"
    "</head><body><div class='card'>{body}</div><div class='footer'>{footer}</div></body></html>"
)

_URL_OK = re.compile(r"^(https?://|mailto:|/)", re.I)


def _inline(text: str) -> str:
    text = html.escape(text, quote=False)
    text = re.sub(r"`([^`]+)`", r"<code>\1</code>", text)
    text = re.sub(r"\*\*([^*]+)\*\*", r"<strong>\1</strong>", text)
    text = re.sub(r"(?<![\w*])\*([^*\n]+)\*(?![\w*])", r"<em>\1</em>", text)

    def link(m: re.Match[str]) -> str:
        label, url = m.group(1), html.unescape(m.group(2))
        if not _URL_OK.match(url):
            return label                                            # javascript:, data: ... are dropped
        return f'<a href="{html.escape(url)}">{label}</a>'

    return re.sub(r"\[([^\]]+)\]\(([^)\s]+)\)", link, text)


def render_markdown_mail(source: str, app_name: str = "") -> tuple[str, str]:
    """Markdown -> (HTML document, plain text). ``[Label](url){button}`` renders a call-to-action button."""
    out: list[str] = []
    para: list[str] = []
    items: list[str] = []

    def flush_para() -> None:
        if para:
            out.append("<p>" + " ".join(para) + "</p>")
            para.clear()

    def flush_list() -> None:
        if items:
            out.append("<ul>" + "".join(f"<li>{i}</li>" for i in items) + "</ul>")
            items.clear()

    for raw in source.strip().splitlines():
        line = raw.rstrip()
        if not line.strip():
            flush_para(); flush_list()
            continue
        if m := re.match(r"^(#{1,3})\s+(.*)", line):
            flush_para(); flush_list()
            out.append(f"<h{len(m.group(1))}>{_inline(m.group(2))}</h{len(m.group(1))}>")
        elif m := re.match(r"^\s*[-*]\s+(.*)", line):
            flush_para()
            items.append(_inline(m.group(1)))
        elif m := re.match(r"^\[([^\]]+)\]\(([^)\s]+)\)\{button\}$", line.strip()):
            flush_para(); flush_list()
            url = html.unescape(m.group(2))
            if _URL_OK.match(url):
                out.append(f'<p><a class="button" href="{html.escape(url)}">{html.escape(m.group(1), quote=False)}</a></p>')
        else:
            flush_list()
            para.append(_inline(line.strip()))
    flush_para(); flush_list()
    plain = re.sub(r"\[([^\]]+)\]\(([^)\s]+)\)(\{button\})?", r"\1: \2", source.strip())
    plain = re.sub(r"[*`]", "", re.sub(r"^#{1,3}\s+", "", plain, flags=re.M))
    return LAYOUT.format(body="\n".join(out), footer=html.escape(app_name, quote=False)), plain
