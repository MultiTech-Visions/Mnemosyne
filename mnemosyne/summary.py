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

The after-the-call debrief (debrief.py) is rendered here too. Its follow-ups are
handed to the same renderer as one more section, shaped like task items, so a
follow-up and a captured task look identical on the page because they are drawn
by the same code.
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

from . import speakers

log = logging.getLogger(__name__)

SEVERITY_COLORS = {"high": "#d9534f", "medium": "#e0a800", "low": "#5a9e6f", None: "#8a8f98"}


SPEAKER_LABELS = {
    speakers.ME: "You",
    speakers.THEM: "Them",
    speakers.BOTH: "Both",
    None: "Unknown",
}


@dataclass(frozen=True)
class Section:
    """One list rendered into a summary.

    The last four fields say which parts of an item's `data` this section
    draws, so a kind with extra structure is a spec entry, not a new renderer.
    """
    kind: str
    title: str
    items: Sequence[dict[str, Any]]
    severity_label: str | None  # "Priority" / "Importance" / None
    empty_text: str
    meta_fields: Sequence[tuple[str, str]] = ()  # (label, data key) shown under the text
    bullets_field: str | None = None             # data key holding a list of short points
    detail_label: str | None = None              # prefix for the detail line
    speaker_field: str | None = None             # data key naming who said it
    collapsed: bool = False                      # render folded away behind a summary line


_OWNED = (("Who", "owner"), ("Due", "deadline"))

SECTION_SPECS: dict[str, dict[str, Any]] = {
    "task": {"title": "Tasks", "severity_label": "Priority",
             "empty_text": "No tasks captured.", "meta_fields": _OWNED},
    "topic": {"title": "Topics", "severity_label": "Importance", "empty_text": "No topics captured."},
    "thought": {"title": "Train of Thought", "severity_label": None, "empty_text": "No thoughts captured."},
    "advice": {"title": "Sales notes", "severity_label": None, "empty_text": "No sales notes.",
               "meta_fields": (("Signal", "signal"),), "bullets_field": "key_points",
               "detail_label": "They said"},
    "utterance": {"title": "Transcript", "severity_label": None, "empty_text": "No transcript kept.",
                  "speaker_field": "speaker", "collapsed": True},
    # Not a stored kind: the debrief's follow-ups, shaped like tasks.
    "follow_up": {"title": "Follow-ups and action items", "severity_label": "Importance",
                  "empty_text": "Nothing needs following up.", "meta_fields": _OWNED},
}


def build_sections(kinds: Sequence[str], items_by_kind: dict[str, list[dict]]) -> list[Section]:
    sections = []
    for kind in kinds:
        spec = SECTION_SPECS.get(kind)
        if spec is None:
            raise ValueError(f"no summary section defined for {kind!r}")
        if kind not in items_by_kind:
            raise ValueError(f"no items were supplied for the {kind!r} section")
        sections.append(Section(kind=kind, items=items_by_kind[kind], **spec))
    return sections


def debrief_sections(debrief: dict[str, Any], items_by_kind: dict[str, list[dict]]) -> list[Section]:
    """The sections of a debrief file: follow-ups first, then what was captured.

    `debrief` is the validated answer from debrief.py. Its follow-ups become
    items in the shape the store uses, so they go through the same renderer.
    The tasks captured live are left out: the follow-ups are those same tasks
    after the model has checked them against the transcript and merged them.
    """
    follow_ups = [
        {
            "created_at": None,  # a conclusion about the whole call, not a moment in it
            "text": entry["action"],
            "detail": entry["why"],
            "severity": entry["importance"],
            "emoji": None,
            "data": {"owner": entry["owner"], "deadline": entry["deadline"]},
        }
        for entry in debrief["follow_ups"]
    ]
    kinds = ["follow_up", "topic", "advice", "utterance"]
    return build_sections(kinds, {**items_by_kind, "follow_up": follow_ups})


def _fmt_time(epoch: float) -> str:
    return time.strftime("%H:%M", time.localtime(epoch))


def _render_item(item: dict[str, Any], section: Section) -> str:
    data = item["data"]

    time_html = ""
    if item["created_at"] is not None:
        time_html = f"<span class='time'>{_fmt_time(item['created_at'])}</span>"

    severity = item["severity"]
    badge = ""
    if section.severity_label and severity:
        color = SEVERITY_COLORS.get(severity, SEVERITY_COLORS[None])
        badge = (
            f"<span class='badge' style='background:{color}'>"
            f"{html.escape(str(severity)).upper()}</span>"
        )

    speaker = ""
    if section.speaker_field is not None:
        speaker = f"<b class='speaker'>{html.escape(SPEAKER_LABELS[data[section.speaker_field]])}</b> "

    emoji = item["emoji"]
    prefix = f"{html.escape(str(emoji))} " if emoji else ""

    meta_html = ""
    if data is not None:  # None on rows written before items carried data
        pairs = [(label, data[key]) for label, key in section.meta_fields if data[key]]
        if pairs:
            meta_html = "<div class='meta'>" + " &middot; ".join(
                f"<b>{html.escape(label)}</b> {html.escape(str(value).replace('_', ' '))}"
                for label, value in pairs
            ) + "</div>"

    detail_html = ""
    if item["detail"]:
        label = f"{html.escape(section.detail_label)}: " if section.detail_label else ""
        detail_html = f"<div class='detail'>{label}{html.escape(str(item['detail']))}</div>"

    bullets_html = ""
    if section.bullets_field is not None:
        bullets_html = "<ul class='points'>" + "".join(
            f"<li>{html.escape(str(point))}</li>" for point in data[section.bullets_field]
        ) + "</ul>"

    return (
        "<li>"
        f"<div class='row'>{time_html}{badge}"
        f"<span class='text'>{speaker}{prefix}{html.escape(str(item['text']))}</span></div>"
        f"{meta_html}{detail_html}{bullets_html}"
        "</li>"
    )


def _render_section(section: Section) -> str:
    if not section.items:
        return (
            f"<section><h2>{html.escape(section.title)}</h2>"
            f"<p class='empty'>{html.escape(section.empty_text)}</p></section>"
        )

    rows = "".join(_render_item(item, section) for item in section.items)
    heading = (
        f"{html.escape(section.title)} <span class='count'>{len(section.items)}</span>"
    )
    if section.collapsed:
        return (
            f"<section><details><summary><h2>{heading}</h2></summary>"
            f"<ul>{rows}</ul></details></section>"
        )
    return f"<section><h2>{heading}</h2><ul>{rows}</ul></section>"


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
.meta { font-size: 13px; margin: 2px 0 0 42px; }
.meta b { color: #6b7280; font-weight: 600; font-size: 11px; letter-spacing: .04em;
          text-transform: uppercase; margin-right: 2px; }
.points { list-style: disc; margin: 4px 0 0 60px; font-size: 13px; }
.points li { padding: 0; border: none; }
.speaker { color: #6b7280; font-size: 12px; }
.overview { background: #f9fafb; border: 1px solid #e5e7eb; border-radius: 8px;
            padding: 14px 16px; margin-bottom: 8px; }
.overview p { margin: 0 0 8px; }
.overview ul { list-style: disc; margin: 0 0 0 20px; }
.overview li { padding: 2px 0; border: none; }
details summary { cursor: pointer; list-style-position: outside; }
details summary h2 { display: inline-block; border: none; margin-bottom: 0; }
.empty { color: #9ca3af; font-style: italic; }
.emotion { background: #f9fafb; border: 1px solid #e5e7eb; border-radius: 8px;
           padding: 12px 14px; margin-bottom: 8px; }
"""


def _render_overview(overview: dict[str, Any]) -> str:
    """The debrief's rundown and key points, above the sections."""
    points = "".join(f"<li>{html.escape(str(point))}</li>" for point in overview["key_points"])
    points_html = f"<ul>{points}</ul>" if points else ""
    return (
        "<div class='overview'>"
        f"<p>{html.escape(str(overview['rundown']))}</p>{points_html}"
        "</div>"
    )


def render_html(
    sections: Sequence[Section],
    *,
    title: str,
    emotion: dict | None = None,
    overview: dict[str, Any] | None = None,
) -> str:
    """`overview` is a debrief's {"rundown", "key_points"}; absent for plain exports."""
    overview_html = _render_overview(overview) if overview is not None else ""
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
        f"{overview_html}{emotion_html}{body}</body></html>"
    )


def write_summary(directory: Path, body_html: str, *, slug: str) -> Path:
    """Write an already rendered summary. The caller renders once and can then
    both write and email the same bytes."""
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"mnemosyne-{slug}-{time.strftime('%Y%m%d-%H%M%S')}.html"
    path.write_text(body_html, encoding="utf-8")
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
