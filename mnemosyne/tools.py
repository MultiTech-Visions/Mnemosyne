"""Tool schemas and dispatch.

Adding a tool is one `Tool(...)` entry in TOOLS. There is no if/elif chain and
no match statement to extend — DISPATCH is built from the list (handoff §6).

The no-silent-defaults rule lives here, at the boundary where model output
enters the app:

  * `require()` raises ToolPayloadError when a required field is missing or
    empty. It is never `payload.get(x) or fallback`.
  * `optional()` returns None for an absent field. The caller then decides,
    on its own visible line, whether to call an enrich.py fallback.

A tool call that raises is reported back to the model as an error result and
logged loudly. It does not become a half-populated row.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any, Awaitable, Callable

from . import enrich
from .store import Store, coerce_severity

log = logging.getLogger(__name__)

PRIORITIES = ("high", "medium", "low")
IMPORTANCES = ("high", "medium", "low")
THOUGHT_HISTORY = 5  # the panel shows the 5 most recent points


class ToolPayloadError(ValueError):
    """A tool call arrived with a missing, empty or invalid field."""


def require(payload: dict[str, Any], field: str, tool: str) -> Any:
    if field not in payload:
        raise ToolPayloadError(f"{tool}: required field {field!r} missing from tool call")
    value = payload[field]
    if value is None or (isinstance(value, str) and not value.strip()):
        raise ToolPayloadError(f"{tool}: required field {field!r} was empty")
    return value


def require_text(payload: dict[str, Any], field: str, tool: str) -> str:
    value = require(payload, field, tool)
    if not isinstance(value, str):
        raise ToolPayloadError(f"{tool}: field {field!r} must be a string, got {type(value).__name__}")
    return value.strip()


def require_number(payload: dict[str, Any], field: str, tool: str, lo: float, hi: float) -> float:
    value = require(payload, field, tool)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ToolPayloadError(f"{tool}: field {field!r} must be a number, got {type(value).__name__}")
    if not lo <= float(value) <= hi:
        raise ToolPayloadError(f"{tool}: field {field!r} must be between {lo} and {hi}, got {value}")
    return float(value)


def optional_text(payload: dict[str, Any], field: str) -> str | None:
    """None when absent or blank. Callers apply a fallback explicitly, or not."""
    value = payload.get(field)
    if value is None:
        return None
    if not isinstance(value, str):
        raise ToolPayloadError(f"optional field {field!r} must be a string, got {type(value).__name__}")
    stripped = value.strip()
    return stripped or None


@dataclass(frozen=True)
class ToolContext:
    """What a handler is allowed to touch."""
    store: Store
    broadcast: Callable[[dict[str, Any]], Awaitable[None]]
    session_id: str | None = None


@dataclass(frozen=True)
class Tool:
    name: str
    description: str
    parameters: dict[str, Any]
    handler: Callable[[dict[str, Any], ToolContext], Awaitable[dict[str, Any]]]

    def schema(self) -> dict[str, Any]:
        """The GA session.tools entry. Flat `type: function`, not nested."""
        return {
            "type": "function",
            "name": self.name,
            "description": self.description,
            "parameters": self.parameters,
        }


# --- handlers ----------------------------------------------------------------


async def handle_update_emotion_analysis(payload: dict[str, Any], ctx: ToolContext) -> dict[str, Any]:
    tool = "update_emotion_analysis"
    primary = require_text(payload, "primary_emotion", tool).lower()
    intensity = require_number(payload, "emotion_intensity", tool, 0.0, 1.0)

    # emoji and advice are documented optional; fall back explicitly.
    emoji = optional_text(payload, "emoji")
    if emoji is None:
        emoji = enrich.emotion_emoji(primary)
    advice = optional_text(payload, "advice")
    if advice is None:
        advice = enrich.emotion_advice(primary)

    emotion = await ctx.store.set_emotion(
        primary_emotion=primary, intensity=intensity, emoji=emoji, advice=advice
    )
    await ctx.broadcast({"type": "emotion", "emotion": emotion})
    return {"ok": True}


async def handle_add_task(payload: dict[str, Any], ctx: ToolContext) -> dict[str, Any]:
    tool = "add_task"
    text = enrich.clean_task_text(require_text(payload, "task_text", tool))
    if not text:
        raise ToolPayloadError(f"{tool}: task_text was nothing but filler")

    raw_priority = optional_text(payload, "priority")
    if raw_priority is None:
        priority = enrich.infer_priority(text)
    else:
        priority = coerce_severity(raw_priority, PRIORITIES, "priority")

    context = optional_text(payload, "context")

    existing = await ctx.store.item_texts("task")
    if enrich.find_duplicate(text, existing) is not None:
        log.info("add_task: %r suppressed as a duplicate", text)
        return {"ok": True, "skipped": "duplicate"}

    item = await ctx.store.add_item(
        "task", text=text, detail=context, severity=priority,
        emoji=None, session_id=ctx.session_id,
    )
    await ctx.broadcast({"type": "item_added", "kind": "task", "item": item})
    return {"ok": True}


async def handle_add_topic(payload: dict[str, Any], ctx: ToolContext) -> dict[str, Any]:
    tool = "add_topic"
    text = enrich.clean_text(require_text(payload, "topic_text", tool))
    if not text:
        raise ToolPayloadError(f"{tool}: topic_text was nothing but filler")

    raw_importance = optional_text(payload, "importance")
    if raw_importance is None:
        importance = enrich.infer_importance(text)
    else:
        importance = coerce_severity(raw_importance, IMPORTANCES, "importance")

    details = optional_text(payload, "details")

    existing = await ctx.store.item_texts("topic")
    if enrich.find_duplicate(text, existing) is not None:
        log.info("add_topic: %r suppressed as a duplicate", text)
        return {"ok": True, "skipped": "duplicate"}

    item = await ctx.store.add_item(
        "topic", text=text, detail=details, severity=importance,
        emoji=None, session_id=ctx.session_id,
    )
    await ctx.broadcast({"type": "item_added", "kind": "topic", "item": item})
    return {"ok": True}


async def handle_what_was_i_talking_about(payload: dict[str, Any], ctx: ToolContext) -> dict[str, Any]:
    tool = "what_was_i_talking_about"
    point = enrich.clean_text(require_text(payload, "point", tool))
    if not point:
        raise ToolPayloadError(f"{tool}: point was nothing but filler")

    context = optional_text(payload, "context")
    emoji = enrich.thought_emoji(f"{point} {context or ''}")

    item = await ctx.store.add_item(
        "thought", text=point, detail=context, severity=None,
        emoji=emoji, session_id=ctx.session_id,
    )
    recent = await ctx.store.list_items("thought", limit=THOUGHT_HISTORY)
    await ctx.broadcast({"type": "item_added", "kind": "thought", "item": item, "recent": recent})
    return {"ok": True}


async def handle_continue_waiting(payload: dict[str, Any], ctx: ToolContext) -> dict[str, Any]:
    """No-op. Lets the model decline to act on audio that is not worth acting on.

    keep_waiting is documented optional; absent means yes. This is the one place
    a default is fine, because the tool exists precisely to mean "do nothing".
    """
    keep = payload.get("keep_waiting")
    if keep is not None and not isinstance(keep, bool):
        raise ToolPayloadError("continue_waiting: keep_waiting must be a boolean")
    await ctx.broadcast({"type": "waiting"})
    return {"ok": True}


# --- schemas -----------------------------------------------------------------

TOOLS: tuple[Tool, ...] = (
    Tool(
        name="update_emotion_analysis",
        description=(
            "Report the apparent emotional state of the user (the person running this "
            "application), when it changes in a way that would be visible to someone in "
            "the room. Not for the other parties in the conversation."
        ),
        parameters={
            "type": "object",
            "properties": {
                "primary_emotion": {
                    "type": "string",
                    "description": "One lowercase word, e.g. calm, frustrated, anxious, focused.",
                },
                "emotion_intensity": {
                    "type": "number",
                    "description": (
                        "Strength of the emotion, 0.0 to 1.0. Lower it when you are "
                        "unsure which speaker you are reading."
                    ),
                    "minimum": 0.0,
                    "maximum": 1.0,
                },
                "emoji": {
                    "type": "string",
                    "description": "Optional. A single emoji for the emotion. Omit to have one chosen.",
                },
                "advice": {
                    "type": "string",
                    "description": (
                        "Optional. At most 25 words of what the user could do right now. "
                        "Omit to have one chosen."
                    ),
                },
            },
            "required": ["primary_emotion", "emotion_intensity"],
            "additionalProperties": False,
        },
        handler=handle_update_emotion_analysis,
    ),
    Tool(
        name="add_task",
        description=(
            "Record an action item somebody committed to, was asked to do, or agreed to. "
            "Only for work that happens after this conversation ends."
        ),
        parameters={
            "type": "object",
            "properties": {
                "task_text": {
                    "type": "string",
                    "description": "The action, in the words used. Imperative, one sentence.",
                },
                "priority": {
                    "type": "string",
                    "enum": list(PRIORITIES),
                    "description": "Optional. Omit unless the audio actually indicates urgency.",
                },
                "context": {
                    "type": "string",
                    "description": "Optional. One line on why this came up, or who it is for.",
                },
            },
            "required": ["task_text"],
            "additionalProperties": False,
        },
        handler=handle_add_task,
    ),
    Tool(
        name="add_topic",
        description=(
            "Record that the conversation has moved onto a distinct subject worth "
            "remembering as a landmark. Not a transcript — a handful per conversation."
        ),
        parameters={
            "type": "object",
            "properties": {
                "topic_text": {
                    "type": "string",
                    "description": "Short label for the subject, a few words.",
                },
                "details": {
                    "type": "string",
                    "description": "Optional. One line on what was actually said about it.",
                },
                "importance": {
                    "type": "string",
                    "enum": list(IMPORTANCES),
                    "description": "Optional. Omit unless the audio makes the weight clear.",
                },
            },
            "required": ["topic_text"],
            "additionalProperties": False,
        },
        handler=handle_add_topic,
    ),
    Tool(
        name="what_was_i_talking_about",
        description=(
            "Call when the speaker loses their thread, trails off, self-interrupts, or "
            "asks aloud what they were saying. Returns the thread to the screen."
        ),
        parameters={
            "type": "object",
            "properties": {
                "point": {
                    "type": "string",
                    "description": "The point they were making, in 5 to 8 words.",
                },
                "context": {
                    "type": "string",
                    "description": "Optional. At most 10 words of surrounding context.",
                },
            },
            "required": ["point"],
            "additionalProperties": False,
        },
        handler=handle_what_was_i_talking_about,
    ),
    Tool(
        name="continue_waiting",
        description=(
            "Do nothing. Call this when the latest audio is silence, background noise, "
            "music, a side conversation, small talk, something already captured, or is "
            "unclear. This is the correct call most of the time."
        ),
        parameters={
            "type": "object",
            "properties": {
                "keep_waiting": {
                    "type": "boolean",
                    "description": "Optional. Always true; present so the call has a body.",
                },
            },
            "required": [],
            "additionalProperties": False,
        },
        handler=handle_continue_waiting,
    ),
)

DISPATCH: dict[str, Tool] = {tool.name: tool for tool in TOOLS}


def schemas() -> list[dict[str, Any]]:
    return [tool.schema() for tool in TOOLS]


async def dispatch(name: str, payload: dict[str, Any], ctx: ToolContext) -> dict[str, Any]:
    """Run a tool call. Returns the result to send back to the model.

    Errors are returned, not raised, so one bad call does not tear down the
    session — but they are logged at error level, never swallowed.
    """
    tool = DISPATCH.get(name)
    if tool is None:
        log.error("model called unknown tool %r", name)
        return {"ok": False, "error": f"unknown tool {name!r}"}
    try:
        return await tool.handler(payload, ctx)
    except (ToolPayloadError, ValueError) as exc:
        log.error("tool %s rejected: %s", name, exc)
        return {"ok": False, "error": str(exc)}
    except Exception as exc:
        log.exception("tool %s failed", name)
        return {"ok": False, "error": f"internal error: {exc}"}
