"""Campaign markup → the plain-text and HTML parts of a mail.

A campaign body starting with `Format: rich` uses a tiny markup, blocks separated by
blank lines: `## heading`, `> prompt to copy`, paragraphs with **bold** and
[label](url), and `{{recap:<utm_source>}}` for the personal block (recap.py). Any other
body is a plain-text mail, sent exactly as written. The HTML is deliberately a letter:
inline styles, no images, no tracking pixel.
"""
from __future__ import annotations
import html
import re
from . import recap

RICH = "Format: rich"
_RECAP_RE = re.compile(r"\{\{recap:([a-z0-9_-]+)\}\}")
_BOLD_RE = re.compile(r"\*\*(.+?)\*\*")
_LINK_RE = re.compile(r"\[([^\]]+)\]\((https?://[^)\s]+)\)")

_FONT = "font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,Helvetica,Arial,sans-serif;"
_ACCENT = "#4f46e5"


def is_rich(body: str) -> bool:
    return body.startswith(RICH + "\n")


def needs_recap(body: str) -> bool:
    return is_rich(body) and _RECAP_RE.search(body) is not None


def _blocks(body: str, person, base: str):
    """Yield markup blocks and the Card, with the recap expanded."""
    for block in re.split(r"\n\s*\n", body[len(RICH):].strip()):
        m = _RECAP_RE.fullmatch(block.strip())
        if not m:
            yield block.strip()
            continue
        card = recap.card(person)
        yield card.intro
        yield card
        yield from recap.after_card(person, base, m[1]).split("\n\n")


# --- plain text -------------------------------------------------------------

def _plain(text: str) -> str:
    text = _BOLD_RE.sub(r"\1", text)
    return _LINK_RE.sub(lambda m: m[2] if m[1] in m[2] else f"{m[1]} ({m[2]})", text)


def _card_text(c: recap.Card) -> str:
    rows = "\n".join(f"{'✅' if done else '⬜'} {label}" for done, label in c.rows)
    car = "🏆 Bonus: your car – unlocked!" if c.has_car else "🔒 Bonus: your car"
    text = (f"🔥 {c.badge}\n\n" if c.badge else "") + f"{c.title.upper()}\n{c.line}\n\n" + (f"{rows}\n{car}" if rows else car)
    return text + (f"\n\nYour assistant asked missingmcp {_times(c.calls)} for you." if c.calls else "")


def _times(n: int) -> str:
    return "once" if n == 1 else f"{n:,} times"


def to_text(body: str, person, base: str) -> str:
    out = []
    for b in _blocks(body, person, base):
        if isinstance(b, recap.Card):
            out.append(_card_text(b))
        elif b.startswith("## "):
            out.append(_plain(b[3:]).upper())
        elif b.startswith("> "):
            out.append(f'"{_plain(b[2:])}"')
        else:
            out.append(_plain(b))
    return "\n\n".join(out)


# --- HTML -------------------------------------------------------------------

def _inline(text: str) -> str:
    text = _BOLD_RE.sub(r"<strong>\1</strong>", html.escape(text, quote=False))
    return _LINK_RE.sub(rf'<a href="\2" style="color:{_ACCENT};">\1</a>', text).replace("\n", "<br>")


def _p(inner: str, margin: str = "0 0 16px", size: int = 16, color: str = "#222222") -> str:
    return (f'<p style="margin:{margin};{_FONT}font-size:{size}px;line-height:1.55;'
            f'color:{color};">{inner}</p>')


def _card_html(c: recap.Card) -> str:
    bar = "".join(
        f'<td height="10" style="height:10px;font-size:0;line-height:0;'
        f'background:{_ACCENT if i < c.done else "#d9dbe3"};border-right:3px solid #f5f5ff;">&nbsp;</td>'
        for i in range(len(c.rows)))
    rows = "".join(
        f'<tr><td style="padding:4px 0;{_FONT}font-size:15px;color:{"#222222" if done else "#6b6e7a"};">'
        f'{"✅" if done else "⬜"}&nbsp; {html.escape(label)}</td></tr>' for done, label in c.rows)
    car = ("🏆&nbsp; <strong>Bonus: your car</strong> &ndash; unlocked!" if c.has_car
           else "🔒&nbsp; <strong>Bonus: your car</strong>")
    table = '<table role="presentation" width="100%" cellpadding="0" cellspacing="0"'
    return (
        f'{table} style="margin:0 0 24px;background:#f5f5ff;border-radius:12px;"><tr>'
        f'<td style="padding:22px 22px 18px;">'
        + _p("Your year in missingmcp", "0 0 8px", 13, "#5b5e6b")
        + (f'<p style="margin:0 0 10px;"><span style="display:inline-block;padding:5px 12px;'
           f'background:{_ACCENT};border-radius:999px;{_FONT}font-size:14px;font-weight:700;'
           f'color:#ffffff;">🔥 {c.badge}</span></p>' if c.badge else "")
        + f'<p style="margin:0 0 2px;{_FONT}font-size:26px;font-weight:700;line-height:1.25;'
          f'color:#111111;">{html.escape(c.title)}</p>'
        + _p(html.escape(c.line, quote=False), "0 0 14px")
        + (f'{table} style="margin:0 0 14px;table-layout:fixed;"><tr>{bar}</tr></table>'
           f'{table}>{rows}</table>' if rows else "")
        + f'{table} style="margin:10px 0 0;border-top:1px dashed #b9bbd0;"><tr>'
          f'<td style="padding:10px 0 0;{_FONT}font-size:15px;'
          f'color:{"#222222" if c.has_car else "#6b6e7a"};">{car}</td></tr></table>'
        + (_p(f"Your assistant asked missingmcp <strong>{_times(c.calls)}</strong> for you.", "14px 0 0", 15)
           if c.calls else "")
        + "</td></tr></table>")


def to_html(body: str, person, base: str, subject: str, footer: str) -> str:
    """`footer` is trusted HTML (the unsubscribe line)."""
    out = []
    for b in _blocks(body, person, base):
        if isinstance(b, recap.Card):
            out.append(_card_html(b))
        elif b.startswith("## "):
            out.append(f'<h2 style="margin:34px 0 14px;{_FONT}font-size:19px;line-height:1.3;'
                       f'color:#111111;">{_inline(b[3:])}</h2>')
        elif b.startswith("> "):
            out.append(f'<div style="margin:0 0 20px;padding:12px 16px;background:#f3f4f6;'
                       f'border-left:3px solid {_ACCENT};border-radius:4px;{_FONT}font-size:15px;'
                       f'line-height:1.5;color:#222222;">&ldquo;{_inline(b[2:])}&rdquo;</div>')
        else:
            out.append(_p(_inline(b)))
    out.append('<div style="margin:32px 0 0;padding-top:14px;border-top:1px solid #dddddd;">'
               + _p(footer, "0", 13, "#777777") + "</div>")
    table = '<table role="presentation" width="100%" cellpadding="0" cellspacing="0"'
    return (
        '<!DOCTYPE html>\n<html lang="en"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width,initial-scale=1">'
        f'<title>{html.escape(subject)}</title></head>'
        f'<body style="margin:0;padding:0;background:#ffffff;">{table}><tr>'
        f'<td style="padding:24px 20px;">{table} style="max-width:600px;"><tr><td>\n'
        + "\n".join(out) + "\n</td></tr></table></td></tr></table></body></html>\n")
