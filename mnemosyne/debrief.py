"""The after-the-call debrief: one request, one structured answer.

Everything the session captured — the speaker-labelled transcript, the topics,
the tasks, the sales notes — goes to a text model in a single call, and comes
back as a rundown plus a list of follow-ups, each with who owns it, how much it
matters and when it is due.

Structured Outputs (`text.format` with a strict JSON schema) is what makes the
answer safe to render without guessing at its shape. Verified against the
Responses API docs on 2026-12-22; see docs/realtime-notes.md §9.

Nothing here falls back to a partial debrief. A refusal, a truncated answer or
an answer that is not the schema raises DebriefError with the reason, and the
UI shows it.
"""

from __future__ import annotations

import json
import logging
import time
from typing import Any

import aiohttp

from . import speakers

log = logging.getLogger(__name__)

RESPONSES_URL = "https://api.openai.com/v1/responses"
REQUEST_TIMEOUT_S = 180
MAX_OUTPUT_TOKENS = 16_000  # reasoning tokens count against this too

IMPORTANCES = ("high", "medium", "low")

SPEAKER_NAMES = {
    speakers.ME: "USER",
    speakers.THEM: "OTHER PARTY",
    speakers.BOTH: "BOTH",
    None: "UNKNOWN",
}


class DebriefError(RuntimeError):
    """The debrief could not be produced. The message says why."""


# Strict mode: every property is required and no extras are allowed, so a field
# that may be absent is a required field that may be null.
SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "headline": {
            "type": "string",
            "description": "What this conversation was, in under 12 words.",
        },
        "rundown": {
            "type": "string",
            "description": "Two to four sentences: what was discussed and where it was left.",
        },
        "key_points": {
            "type": "array",
            "description": "Three to six short bullets: decisions, facts and numbers worth keeping.",
            "items": {"type": "string"},
        },
        "follow_ups": {
            "type": "array",
            "description": "Every action item and follow-up that needs attention after the call.",
            "items": {
                "type": "object",
                "properties": {
                    "action": {
                        "type": "string",
                        "description": "What has to happen, as an imperative sentence.",
                    },
                    "owner": {
                        "type": "string",
                        "description": (
                            "Who it goes to: \"You\" for the user, a person's name if one "
                            "was said, otherwise \"Other party\". \"Unassigned\" if nobody took it."
                        ),
                    },
                    "importance": {"type": "string", "enum": list(IMPORTANCES)},
                    "deadline": {
                        "type": ["string", "null"],
                        "description": (
                            "The deadline if one was stated, resolved to a date where "
                            "possible with the spoken wording in brackets. null if none was stated."
                        ),
                    },
                    "why": {
                        "type": ["string", "null"],
                        "description": "One short line of context, or null.",
                    },
                },
                "required": ["action", "owner", "importance", "deadline", "why"],
                "additionalProperties": False,
            },
        },
    },
    "required": ["headline", "rundown", "key_points", "follow_ups"],
    "additionalProperties": False,
}

INSTRUCTIONS = """\
You write the debrief for a conversation that has just ended. The reader is the
person who was in it ("the user", marked USER in the transcript) and they want
to know, at a glance, what was covered and what now needs doing.

You are given:
- TRANSCRIPT: what was said, each line marked USER, OTHER PARTY, BOTH (they
  overlapped) or UNKNOWN. It comes from automatic transcription and may contain
  mishearings; prefer the reading that makes sense in context.
- NOTES: items a live assistant captured during the call (topics, tasks, sales
  notes). They are hints, not ground truth: the transcript wins where they
  disagree, and a task in the notes that the transcript shows was dropped or
  done on the call should be left out.

Write:
- headline and rundown: brief and plain. No preamble, no "in this call".
- key_points: the decisions, facts and numbers worth keeping.
- follow_ups: every action item or follow-up that needs attention. Merge
  duplicates. For each one say who it goes to, how important it is, and the
  deadline if one was stated.
  - owner: "You" when the user took it on or it falls to them; the person's name
    when one was said; "Other party" when the other side owns it and no name was
    given; "Unassigned" when nobody took it.
  - importance: high for anything the deal, decision or relationship depends on
    or that has a near deadline; low for nice-to-haves; medium otherwise.
  - deadline: only if one was actually stated. Resolve relative dates against
    today's date and keep the spoken wording, e.g. `Fri 15 Jan ("by Friday")`.
    Never invent a deadline.

Never invent names, numbers, commitments or deadlines that are not in the
material. If the material is too thin to say anything, say so in the rundown and
return empty lists.
"""


def _notes_block(items: dict[str, list[dict[str, Any]]]) -> str:
    """The captured items as plain lines. Reads the shapes tools.py writes."""
    lines: list[str] = []

    for item in items["topic"]:
        detail = f" — {item['detail']}" if item["detail"] else ""
        lines.append(f"TOPIC [{item['severity']}]: {item['text']}{detail}")

    for item in items["task"]:
        parts = [f"TASK [{item['severity']}]: {item['text']}"]
        data = item["data"]
        if data is not None:
            if data["owner"]:
                parts.append(f"owner: {data['owner']}")
            if data["deadline"]:
                parts.append(f"deadline: {data['deadline']}")
        if item["detail"]:
            parts.append(f"context: {item['detail']}")
        lines.append(" | ".join(parts))

    for item in items["advice"]:
        lines.append(
            f"SALES NOTE [{item['data']['signal']}]: they said \"{item['detail']}\""
        )

    return "\n".join(lines) if lines else "(nothing was captured)"


def _transcript_block(utterances: list[dict[str, Any]]) -> str:
    if not utterances:
        return "(no transcript was kept for this conversation)"
    lines = []
    for item in utterances:
        stamp = time.strftime("%H:%M", time.localtime(item["created_at"]))
        speaker = SPEAKER_NAMES[item["data"]["speaker"]]
        lines.append(f"[{stamp}] {speaker}: {item['text']}")
    return "\n".join(lines)


def has_material(items: dict[str, list[dict[str, Any]]]) -> bool:
    """Is there anything at all to debrief?"""
    return any(items[kind] for kind in ("utterance", "topic", "task", "advice"))


def build_request(
    model: str,
    items: dict[str, list[dict[str, Any]]],
    *,
    session_context: str,
    now: float,
) -> dict[str, Any]:
    """The Responses API request body. `items` must hold every item kind."""
    today = time.strftime("%A %d %B %Y", time.localtime(now))
    context = session_context.strip() if session_context.strip() else "(none given)"
    user_message = (
        f"TODAY: {today}\n\n"
        f"CONTEXT THE USER GAVE: {context}\n\n"
        f"NOTES:\n{_notes_block(items)}\n\n"
        f"TRANSCRIPT:\n{_transcript_block(items['utterance'])}\n"
    )
    return {
        "model": model,
        "input": [
            {"role": "system", "content": INSTRUCTIONS},
            {"role": "user", "content": user_message},
        ],
        "text": {
            "format": {
                "type": "json_schema",
                "name": "conversation_debrief",
                "strict": True,
                "schema": SCHEMA,
            },
        },
        "max_output_tokens": MAX_OUTPUT_TOKENS,
    }


def parse_response(payload: dict[str, Any]) -> dict[str, Any]:
    """Pull the debrief out of a Responses API reply, or raise saying why not."""
    status = payload.get("status")
    if status == "incomplete":
        details = payload.get("incomplete_details")
        reason = details.get("reason") if isinstance(details, dict) else None
        raise DebriefError(f"The model's answer was cut short (reason: {reason}). Nothing was written.")
    if status != "completed":
        error = payload.get("error")
        message = error.get("message") if isinstance(error, dict) else None
        raise DebriefError(f"The model did not complete the debrief (status {status!r}, error: {message}).")

    for output in payload["output"]:
        if output.get("type") != "message":
            continue  # reasoning items and the like
        for part in output["content"]:
            if part.get("type") == "refusal":
                raise DebriefError(f"The model declined to write the debrief: {part['refusal']}")
            if part.get("type") == "output_text":
                return validate(json.loads(part["text"]))
    raise DebriefError("The model's reply contained no text.")


def validate(debrief: Any) -> dict[str, Any]:
    """Check the shape the renderer and the UI rely on. Strict mode should
    guarantee it; this is what notices if it ever does not."""
    if not isinstance(debrief, dict):
        raise DebriefError("The debrief was not a JSON object.")
    for key in ("headline", "rundown"):
        if not isinstance(debrief.get(key), str):
            raise DebriefError(f"The debrief is missing {key!r}.")
    key_points = debrief.get("key_points")
    if not isinstance(key_points, list) or not all(isinstance(p, str) for p in key_points):
        raise DebriefError("The debrief's key_points are not a list of strings.")
    follow_ups = debrief.get("follow_ups")
    if not isinstance(follow_ups, list):
        raise DebriefError("The debrief's follow_ups are not a list.")
    for index, entry in enumerate(follow_ups):
        if not isinstance(entry, dict):
            raise DebriefError(f"follow_ups[{index}] is not an object.")
        for key in ("action", "owner"):
            if not isinstance(entry.get(key), str) or not entry[key].strip():
                raise DebriefError(f"follow_ups[{index}] is missing {key!r}.")
        if entry.get("importance") not in IMPORTANCES:
            raise DebriefError(f"follow_ups[{index}] has importance {entry.get('importance')!r}.")
        for key in ("deadline", "why"):
            if key not in entry or not (entry[key] is None or isinstance(entry[key], str)):
                raise DebriefError(f"follow_ups[{index}].{key} must be text or null.")
    return debrief


async def generate(
    api_key: str | None,
    model: str,
    items: dict[str, list[dict[str, Any]]],
    *,
    session_context: str,
) -> dict[str, Any]:
    """Ask the model for the debrief. One HTTP request."""
    if not api_key:
        raise DebriefError("OPENAI_API_KEY is not set. Add it in Settings first.")
    if not has_material(items):
        raise DebriefError("Nothing has been captured yet, so there is nothing to debrief.")

    body = build_request(model, items, session_context=session_context, now=time.time())
    log.info("requesting debrief from %s (%d transcript lines)", model, len(items["utterance"]))

    timeout = aiohttp.ClientTimeout(total=REQUEST_TIMEOUT_S)
    try:
        async with aiohttp.ClientSession(timeout=timeout) as http:
            async with http.post(
                RESPONSES_URL,
                json=body,
                headers={"Authorization": f"Bearer {api_key}"},
            ) as response:
                text = await response.text()
                if response.status != 200:
                    raise DebriefError(
                        f"OpenAI returned HTTP {response.status} for the debrief: {_api_message(text)}"
                    )
    except aiohttp.ClientError as exc:
        raise DebriefError(f"Could not reach OpenAI for the debrief: {exc}") from exc
    except TimeoutError as exc:
        raise DebriefError(f"The debrief request timed out after {REQUEST_TIMEOUT_S}s.") from exc

    return parse_response(json.loads(text))


def _api_message(body: str) -> str:
    """The API's own error message when the body is its JSON error shape."""
    try:
        parsed = json.loads(body)
    except json.JSONDecodeError:
        return body[:300]
    if isinstance(parsed, dict) and isinstance(parsed.get("error"), dict):
        return str(parsed["error"].get("message"))
    return body[:300]
