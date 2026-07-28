"""One renderer for every summary, taking a list of sections.

The old build had formatTasksToHtml, formatTopicsToHtml,
formatTasksForCombinedEmail and formatTopicsForCombinedEmail — four functions
that were one renderer taking a template descriptor — plus emailTaskList,
emailTopics and emailCombined, which were one function taking a list of
sections. This is that one function, twice (handoff §6).

Delivery: a summary is written to disk as a self-contained HTML file. §9 left
this open and observed that a written HTML file is probably enough for a
single-user local tool; the old MailApp path existed only because Apps Script
made it free. SMTP is used only if the user has configured it in .env, so the
"email" behaviour is still available without it being the only way out.
"""

from __future__ import annotations

import html
import logging
import os
import smtplib
import ssl
import time
from dataclasses import dataclass
from email.message import EmailMessage
from pathlib import Path
from typing import Any, Sequence

log = logging.getLogger(__name__)

SEVERITY_COLORS = {"high": "#d9534f", "medium": "#e0a800", "low": "#5a9e6f", None: "#8a8f98"}


@dataclass(frozen=True)
class Section:
    """One list rendered into a summary."""
    kind: str
    title: str
    items: Sequence[dict[str, Any]]
    severity_label: str | None  # "Priority" / "Importance" / None
    empty_text: str


SECTION_SPECS = {
    "task": {"title": "Tasks", "severity_label": "Priority", "empty_text": "No tasks captured."},
    "topic": {"title": "Topics", "severity_label": "Importance", "empty_text": "No topics captured."},
    "thought": {"title": "Train of Thought", "severity_label": None, "empty_text": "No thoughts captured."},
}


def build_sections(kinds: Sequence[str], items_by_kind: dict[str, list[dict]]) -> list[Section]:
    sections = []
    for kind in kinds:
        spec = SECTION_SPECS.get(kind)
        if spec is None:
            raise ValueError(f"no summary section defined for {kind!r}")
        sections.append(Section(
            kind=kind,
            title=spec["title"],
            items=items_by_kind.get(kind, []),
            severity_label=spec["severity_label"],
            empty_text=spec["empty_text"],
        ))
    return sections


def _fmt_time(epoch: float) -> str:
    return time.strftime("%H:%M", time.localtime(epoch))


def _render_section(section: Section) -> str:
    if not section.items:
        return (
            f"<section><h2>{html.escape(section.title)}</h2>"
            f"<p class='empty'>{html.escape(section.empty_text)}</p></section>"
        )

    rows = []
    for item in section.items:
        severity = item.get("severity")
        color = SEVERITY_COLORS.get(severity, SEVERITY_COLORS[None])
        badge = ""
        if section.severity_label and severity:
            badge = (
                f"<span class='badge' style='background:{color}'>"
                f"{html.escape(str(severity)).upper()}</span>"
            )
        emoji = item.get("emoji")
        prefix = f"{html.escape(str(emoji))} " if emoji else ""
        detail = item.get("detail")
        detail_html = f"<div class='detail'>{html.escape(str(detail))}</div>" if detail else ""
        rows.append(
            "<li>"
            f"<div class='row'><span class='time'>{_fmt_time(item['created_at'])}</span>"
            f"{badge}<span class='text'>{prefix}{html.escape(str(item['text']))}</span></div>"
            f"{detail_html}"
            "</li>"
        )
    return (
        f"<section><h2>{html.escape(section.title)} "
        f"<span class='count'>{len(section.items)}</span></h2>"
        f"<ul>{''.join(rows)}</ul></section>"
    )


STYLE = """
body { font: 15px/1.5 -apple-system, Segoe UI, Roboto, sans-serif; color: #1b1d22;
       background: #fff; max-width: 720px; margin: 32px auto; padding: 0 20px; }
h1 { font-size: 22px; margin: 0 0 4px; }
.generated { color: #6b7280; font-size: 13px; margin: 0 0 28px; }
h2 { font-size: 16px; margin: 28px 0 10px; padding-bottom: 6px; border-bottom: 1px solid #e5e7eb; }
.count { color: #9ca3af; font-weight: 400; }
ul { list-style: none; padding: 0; margin: 0; }
li { padding: 8px 0; border-bottom: 1px solid #f3f4f6; }
.row { display: flex; align-items: baseline; gap: 8px; }
.time { color: #9ca3af; font-size: 12px; font-variant-numeric: tabular-nums; }
.badge { color: #fff; font-size: 10px; font-weight: 600; letter-spacing: .04em;
         padding: 2px 6px; border-radius: 3px; }
.detail { color: #6b7280; font-size: 13px; margin: 2px 0 0 42px; }
.empty { color: #9ca3af; font-style: italic; }
.emotion { background: #f9fafb; border: 1px solid #e5e7eb; border-radius: 8px;
           padding: 12px 14px; margin-bottom: 8px; }
"""


def render_html(sections: Sequence[Section], *, title: str, emotion: dict | None = None) -> str:
    emotion_html = ""
    if emotion:
        pct = int(round(float(emotion.get("intensity", 0)) * 100))
        emotion_html = (
            "<div class='emotion'>"
            f"<strong>{html.escape(str(emotion.get('emoji', '')))} "
            f"{html.escape(str(emotion.get('primary_emotion', ''))).title()}</strong>"
            f" &middot; {pct}% intensity<br>"
            f"<span class='detail' style='margin:0'>{html.escape(str(emotion.get('advice', '')))}</span>"
            "</div>"
        )
    body = "".join(_render_section(section) for section in sections)
    generated = time.strftime("%A %d %B %Y, %H:%M", time.localtime())
    return (
        "<!doctype html><html lang='en'><head><meta charset='utf-8'>"
        f"<title>{html.escape(title)}</title><style>{STYLE}</style></head><body>"
        f"<h1>{html.escape(title)}</h1>"
        f"<p class='generated'>Generated {html.escape(generated)}</p>"
        f"{emotion_html}{body}</body></html>"
    )


def write_summary(directory: Path, sections: Sequence[Section], *, title: str,
                  emotion: dict | None = None) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    slug = "-".join(section.kind for section in sections)
    path = directory / f"mnemosyne-{slug}-{time.strftime('%Y%m%d-%H%M%S')}.html"
    path.write_text(render_html(sections, title=title, emotion=emotion), encoding="utf-8")
    log.info("wrote summary %s", path)
    return path


def smtp_configured() -> bool:
    return all(os.environ.get(key) for key in ("SMTP_HOST", "SMTP_USER", "SMTP_PASSWORD", "SUMMARY_EMAIL_TO"))


def send_summary(subject: str, body_html: str) -> str:
    """Send via SMTP if .env configures it. Raises if it is not configured."""
    if not smtp_configured():
        raise RuntimeError(
            "SMTP is not configured. Set SMTP_HOST, SMTP_PORT, SMTP_USER, "
            "SMTP_PASSWORD and SUMMARY_EMAIL_TO in .env to enable sending."
        )
    host = os.environ["SMTP_HOST"]
    port = int(os.environ.get("SMTP_PORT", "587"))
    user = os.environ["SMTP_USER"]
    password = os.environ["SMTP_PASSWORD"]
    recipient = os.environ["SUMMARY_EMAIL_TO"]

    message = EmailMessage()
    message["Subject"] = subject
    message["From"] = os.environ.get("SUMMARY_EMAIL_FROM", user)
    message["To"] = recipient
    message.set_content("This summary is formatted as HTML.")
    message.add_alternative(body_html, subtype="html")

    context = ssl.create_default_context()
    if port == 465:
        with smtplib.SMTP_SSL(host, port, context=context, timeout=30) as smtp:
            smtp.login(user, password)
            smtp.send_message(message)
    else:
        with smtplib.SMTP(host, port, timeout=30) as smtp:
            smtp.starttls(context=context)
            smtp.login(user, password)
            smtp.send_message(message)
    log.info("sent summary to %s", recipient)
    return recipient
