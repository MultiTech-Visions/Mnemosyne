"""Fallback inference ported from the old .gs files.

These fill fields the model left out. Every function here is applied
**explicitly**, at a named call site in tools.py, and only for fields the tool
schema documents as optional. None of it is an inline `or` default — see the
no-silent-defaults rule in the handoff §6. If a required field is missing, the
tool handler raises; it does not quietly land here.

Ported from text_extraction.gs, topic_extraction.gs, task_manager.gs,
tapic_manager.gs and emotion_analysis.gs.
"""

from __future__ import annotations

import re

# --- priority / importance inference (task_manager.gs, tapic_manager.gs) -----

HIGH_PRIORITY_KEYWORDS = (
    "urgent", "asap", "immediately", "critical", "emergency", "right away",
    "today", "tonight", "deadline", "due", "overdue", "blocker", "blocking",
    "must", "need to", "have to", "required", "escalate", "priority",
)

LOW_PRIORITY_KEYWORDS = (
    "eventually", "someday", "sometime", "when you get a chance", "no rush",
    "no hurry", "whenever", "if you have time", "nice to have", "optional",
    "maybe", "might", "could", "consider", "backlog", "later",
)

HIGH_IMPORTANCE_KEYWORDS = (
    "decision", "decided", "agreed", "budget", "contract", "legal", "deadline",
    "risk", "blocker", "escalation", "launch", "outage", "incident", "hiring",
    "fired", "layoff", "revenue", "customer", "critical", "strategy",
)

LOW_IMPORTANCE_KEYWORDS = (
    "aside", "tangent", "by the way", "small talk", "weather", "lunch",
    "coffee", "weekend", "joke", "anecdote", "minor", "trivial", "fyi",
)


def _match_score(text: str, keywords: tuple[str, ...]) -> int:
    lowered = text.lower()
    return sum(1 for word in keywords if word in lowered)


def infer_priority(text: str) -> str:
    """high / medium / low from the wording of a task.

    Medium is the honest answer when nothing in the text points either way.
    """
    high = _match_score(text, HIGH_PRIORITY_KEYWORDS)
    low = _match_score(text, LOW_PRIORITY_KEYWORDS)
    if high > low:
        return "high"
    if low > high:
        return "low"
    return "medium"


def infer_importance(text: str) -> str:
    high = _match_score(text, HIGH_IMPORTANCE_KEYWORDS)
    low = _match_score(text, LOW_IMPORTANCE_KEYWORDS)
    if high > low:
        return "high"
    if low > high:
        return "low"
    return "medium"


# --- text cleanup (text_extraction.gs) ---------------------------------------

# The trailing (?:[\s,]+|$) matters: a filler word can be the whole of what is
# left ("um, uh, so..."), and that must clean to nothing rather than to "So".
_FILLER_PREFIX = re.compile(
    r"^(?:so|and|but|um+|uh+|er+|like|okay|ok|well|yeah|right|anyway|basically|"
    r"i think|i mean|you know|kind of|sort of)(?:[\s,]+|$)",
    re.IGNORECASE,
)

_TASK_PREFIX = re.compile(
    r"^(?:we|i|you|they|he|she)?\s*(?:need to|needs to|have to|has to|should|"
    r"must|will|going to|gonna|want to|wants to|got to|gotta)\s+",
    re.IGNORECASE,
)

_WHITESPACE = re.compile(r"\s+")


def clean_text(text: str) -> str:
    """Strip filler, collapse whitespace, normalise terminal punctuation."""
    cleaned = _WHITESPACE.sub(" ", text).strip()
    previous = None
    while previous != cleaned:
        previous = cleaned
        # Strip punctuation each pass, so trailing "..." does not shield the
        # filler word in front of it from the next pass.
        cleaned = cleaned.strip(" ,;:.…-")
        cleaned = _FILLER_PREFIX.sub("", cleaned).strip()
    if cleaned and cleaned[0].islower():
        cleaned = cleaned[0].upper() + cleaned[1:]
    return cleaned


def clean_task_text(text: str) -> str:
    """Task-specific cleanup: also drop the modal lead-in.

    "So we need to send the invoice" -> "Send the invoice".
    """
    cleaned = clean_text(text)
    stripped = _TASK_PREFIX.sub("", cleaned).strip()
    if stripped:
        cleaned = stripped[0].upper() + stripped[1:] if stripped[0].islower() else stripped
    return cleaned


# --- topic de-duplication by word overlap (topic_extraction.gs) --------------

STOP_WORDS = frozenset(
    "a an the and or but if then than that this these those of in on at to for "
    "with from by as is are was were be been being it its we you they he she i "
    "our your their my me us them do does did done have has had will would can "
    "could should about into over under our".split()
)

DUPLICATE_OVERLAP = 0.6


def significant_words(text: str) -> set[str]:
    return {
        word
        for word in re.findall(r"[a-z0-9']+", text.lower())
        if len(word) > 2 and word not in STOP_WORDS
    }


def similarity(a: str, b: str) -> float:
    """Jaccard-ish overlap over significant words, 0.0–1.0.

    Divided by the smaller set so "Budget" matches "Budget for Q3 hiring"
    instead of being diluted by the longer phrase.
    """
    wa, wb = significant_words(a), significant_words(b)
    if not wa or not wb:
        return 0.0
    return len(wa & wb) / min(len(wa), len(wb))


def find_duplicate(text: str, existing: list[str], threshold: float = DUPLICATE_OVERLAP) -> int | None:
    """Index of the first near-duplicate in `existing`, or None."""
    for index, candidate in enumerate(existing):
        if similarity(text, candidate) >= threshold:
            return index
    return None


# --- emotion maps (emotion_analysis.gs) --------------------------------------

EMOTION_EMOJI = {
    "happy": "😊", "joy": "😄", "excited": "🤩", "content": "🙂",
    "calm": "😌", "relaxed": "😎", "neutral": "😐", "focused": "🧐",
    "thoughtful": "🤔", "curious": "🤨", "surprised": "😲", "confused": "😕",
    "concerned": "😟", "worried": "😥", "anxious": "😰", "nervous": "😬",
    "stressed": "😖", "overwhelmed": "🥵", "tired": "😴", "bored": "🥱",
    "sad": "😢", "disappointed": "😞", "frustrated": "😤", "annoyed": "😠",
    "angry": "😡", "defensive": "🛡️", "skeptical": "🤨", "confident": "😏",
    "enthusiastic": "🔥", "grateful": "🙏", "hopeful": "🌱", "uncertain": "😅",
}

EMOTION_ADVICE = {
    "happy": "Good moment to raise something you need.",
    "joy": "Good moment to raise something you need.",
    "excited": "Slow down enough to capture the details.",
    "content": "Steady. Keep going.",
    "calm": "Steady. Keep going.",
    "relaxed": "Steady. Keep going.",
    "neutral": "Nothing to adjust.",
    "focused": "You are in it. Protect this stretch.",
    "thoughtful": "Say the thought out loud before it goes.",
    "curious": "Ask the question directly.",
    "surprised": "Pause before responding to this.",
    "confused": "Ask them to repeat that part.",
    "concerned": "Name the concern rather than hinting at it.",
    "worried": "Name the concern rather than hinting at it.",
    "anxious": "Slow your breathing. One point at a time.",
    "nervous": "Slow your breathing. One point at a time.",
    "stressed": "Take one breath before you answer.",
    "overwhelmed": "Ask for the one thing that matters most.",
    "tired": "Consider wrapping up or asking for a break.",
    "bored": "Steer to what you actually need from this.",
    "sad": "Be gentle with yourself here.",
    "disappointed": "Say what you expected instead.",
    "frustrated": "Pause before you answer. Keep it factual.",
    "annoyed": "Pause before you answer. Keep it factual.",
    "angry": "Do not reply from here. Take a breath.",
    "defensive": "Listen to the whole point before responding.",
    "skeptical": "Ask for the evidence directly.",
    "confident": "Good. Make the ask now.",
    "enthusiastic": "Capture the commitment while it's live.",
    "grateful": "Say it out loud, it lands well.",
    "hopeful": "Pin down the next concrete step.",
    "uncertain": "It is fine to say you need to think about it.",
}

DEFAULT_EMOJI = "😐"
DEFAULT_ADVICE = "Keep listening."


def emotion_emoji(emotion: str) -> str:
    return EMOTION_EMOJI.get(emotion.strip().lower(), DEFAULT_EMOJI)


def emotion_advice(emotion: str) -> str:
    return EMOTION_ADVICE.get(emotion.strip().lower(), DEFAULT_ADVICE)


# --- train-of-thought keyword -> emoji (text_extraction.gs) ------------------

THOUGHT_EMOJI = (
    (("money", "budget", "cost", "price", "invoice", "payment", "revenue", "spend"), "💰"),
    (("deadline", "date", "schedule", "calendar", "timeline", "when", "friday", "monday"), "📅"),
    (("meeting", "call", "sync", "standup", "review"), "🗓️"),
    (("bug", "error", "broken", "crash", "fail", "issue", "incident", "outage"), "🐛"),
    (("ship", "launch", "release", "deploy", "rollout"), "🚀"),
    (("customer", "client", "user", "account"), "🧑"),
    (("hire", "hiring", "candidate", "interview", "team", "headcount"), "👥"),
    (("design", "mockup", "ui", "ux", "layout", "figma"), "🎨"),
    (("data", "metric", "number", "report", "analytics", "dashboard"), "📊"),
    (("doc", "document", "spec", "write", "notes", "email"), "📝"),
    (("decision", "decide", "agreed", "approve", "sign off"), "✅"),
    (("risk", "concern", "problem", "blocker", "worry"), "⚠️"),
    (("idea", "think", "maybe", "what if", "proposal"), "💡"),
    (("question", "ask", "unclear", "confused"), "❓"),
    (("code", "api", "database", "server", "deploy", "repo", "build"), "⚙️"),
)

DEFAULT_THOUGHT_EMOJI = "💭"


def thought_emoji(text: str) -> str:
    """First keyword group that appears in the text wins; order is the priority."""
    lowered = text.lower()
    for keywords, emoji in THOUGHT_EMOJI:
        if any(keyword in lowered for keyword in keywords):
            return emoji
    return DEFAULT_THOUGHT_EMOJI
