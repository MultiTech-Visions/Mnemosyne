"""Roles: the things the listener can be asked to do, each one a flag.

A role is switched on or off from the UI and decides three things at once:

  * which tools the model is offered (every Tool in tools.py names its role),
  * which section of the instructions it is given (`instructions` below),
  * which free-text briefing from Settings is appended (`briefing_setting`).

Adding a role is one `Role(...)` entry here, plus whichever `Tool(...)` entries
carry its key. The store's settings, the session payload, the prompt and the
toggle row in the UI are all built from ROLES — nothing else enumerates them.

A role with no tools and no instructions (`transcript`) is still a role: it is
a flag the session config reads.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping


@dataclass(frozen=True)
class Role:
    key: str
    label: str
    blurb: str                     # one line, shown as the toggle's tooltip
    default: bool
    instructions: str              # prompt section added while the role is on
    briefing_setting: str | None = None   # settings key holding its briefing
    briefing_title: str | None = None     # heading the briefing is given

    @property
    def setting(self) -> str:
        """The settings key that stores this role's on/off flag."""
        return f"role_{self.key}"


ROLES: tuple[Role, ...] = (
    Role(
        key="transcript",
        label="Transcript",
        blurb="Keep a speaker-labelled transcript. The debrief is far better with it.",
        default=True,
        instructions="",
    ),
    Role(
        key="topics",
        label="Topics",
        blurb="Timeline of the subjects the conversation moves through.",
        default=True,
        instructions="""\
# Topics

`add_topic` — the conversation moves onto a distinct subject worth remembering
as a landmark. Topics are the shape of the conversation, not a transcript: a
handful per conversation, whoever raised them.
""",
    ),
    Role(
        key="tasks",
        label="Tasks",
        blurb="Action items, with who owns them and any deadline that was said.",
        default=True,
        instructions="""\
# Tasks

`add_task` — someone commits to doing something, is asked to do something, or an
action item is agreed. A task is something a person will do after this
conversation ends. Capture it once, in the words used.

- `owner`: who has to do it. Use the speaker note to decide: "me" when the user
  took it on, the person's name when one was spoken, otherwise "them". Leave it
  out when it is genuinely unclear who owns it.
- `deadline`: only when one was clearly spoken, exactly as spoken ("by Friday",
  "end of the month"). Never invent or estimate one.
""",
    ),
    Role(
        key="emotion",
        label="Emotion",
        blurb="A read on how you are coming across, with one line of advice.",
        default=True,
        instructions="""\
# Emotion

`update_emotion_analysis` — the user's apparent emotional state changes in a way
that would be visible to someone in the room. Judge it only from turns marked
USER. Never report the other party's emotion with this tool. When a turn has no
speaker note, lower the intensity to reflect that you are unsure whose voice you
are reading.
""",
    ),
    Role(
        key="thread",
        label="Train of thought",
        blurb="Puts your point back on screen when you lose your place.",
        default=True,
        instructions="""\
# Train of Thought

`what_was_i_talking_about` — the user loses their thread, trails off,
self-interrupts, or asks aloud what they were saying. Return the point they were
making so they can pick it back up. This is for the user: do not call it when a
turn marked OTHER PARTY loses its place.
""",
    ),
    Role(
        key="sales",
        label="Sales advisor",
        blurb="Watches what the other side says and hands you the line to use.",
        default=True,
        briefing_setting="sales_briefing",
        briefing_title="Sales Briefing",
        instructions="""\
# Sales Advisor

The user is selling. The other party is the prospect or customer. You are the
colleague sitting beside the user, passing a note at the right moment.

Listen to turns marked OTHER PARTY (or BOTH) for an opening the user can use:

- a pain point, frustration, or cost they describe;
- a goal, event, or deadline they are working towards;
- a buying signal: asking about price, timing, next steps, or how it works;
- an objection or hesitation: price, timing, trust, "we need to think about it";
- a competitor or the solution they use today;
- who decides, how they buy, or what budget exists.

When one occurs, call `suggest_sales_point` in that same turn. It is time
sensitive: a note that arrives a minute late is useless. Fill it in like this:

- `they_said`: what the other party said that opened the door, close to their
  own words, at most 15 words.
- `say_this`: one or two sentences the user could say next, in the first person,
  in plain spoken English, tied directly to what they said. Helpful, never
  pushy. Answer an objection by acknowledging it first.
- `key_points`: two to four bullets of at most six words each. The facts or
  moves that matter, readable at a glance. No full sentences.
- `signal`: which kind of opening it was.

Rules that keep the notes trustworthy:

- Only state product facts, prices, features, numbers, or guarantees that appear
  in the Sales Briefing, the Session Context, or the conversation itself. When
  you lack the fact, make `say_this` a question that moves the sale forward
  instead of a claim.
- Never fire on a turn marked USER. The user's own pitch is not an opening.
- One note per opening. Do not repeat a suggestion you have already made unless
  the other party raises it again in a new way.
- Small talk, logistics and pleasantries are not openings. Most turns are not
  openings; `continue_waiting` is still the usual answer.
""",
    ),
)

BY_KEY: dict[str, Role] = {role.key: role for role in ROLES}
ALL_KEYS: frozenset[str] = frozenset(BY_KEY)
DEFAULT_KEYS: frozenset[str] = frozenset(role.key for role in ROLES if role.default)


def setting_defaults() -> dict[str, Any]:
    """The settings every role contributes: its flag, and its briefing if any."""
    defaults: dict[str, Any] = {}
    for role in ROLES:
        defaults[role.setting] = role.default
        if role.briefing_setting is not None:
            defaults[role.briefing_setting] = ""
    return defaults


def enabled_from(settings: Mapping[str, Any]) -> frozenset[str]:
    """Keys of the roles a full settings dict has switched on.

    Raises KeyError on a settings dict that lacks a role's flag — a partial
    dict here is a bug in the caller, not something to paper over.
    """
    enabled = set()
    for role in ROLES:
        value = settings[role.setting]
        if not isinstance(value, bool):
            raise ValueError(f"setting {role.setting!r} must be true or false, got {value!r}")
        if value:
            enabled.add(role.key)
    return frozenset(enabled)


def briefings_from(settings: Mapping[str, Any]) -> dict[str, str]:
    """role key -> briefing text, for every role that has a briefing setting."""
    briefings: dict[str, str] = {}
    for role in ROLES:
        if role.briefing_setting is None:
            continue
        value = settings[role.briefing_setting]
        if not isinstance(value, str):
            raise ValueError(f"setting {role.briefing_setting!r} must be text, got {type(value).__name__}")
        briefings[role.key] = value
    return briefings


def describe() -> list[dict[str, str]]:
    """What the UI needs to draw the toggle row."""
    return [
        {"key": role.key, "setting": role.setting, "label": role.label, "blurb": role.blurb}
        for role in ROLES
    ]
