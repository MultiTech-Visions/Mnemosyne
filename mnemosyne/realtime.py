"""OpenAI Realtime API client over a plain WebSocket.

Shape verified against the GA docs on 2026-07-28; see docs/realtime-notes.md for
what changed from the preview-era API the old build targeted. The short version:
session config nests under `session.audio`, `session.type` must be `"realtime"`,
the `OpenAI-Beta` header is gone, and audio output is switched off at the session
level rather than begged off in the prompt.

The API key is read from the environment by the process and put on the handshake.
It never goes near the browser.

Turn handling. The session runs with `create_response: false`, so the server
still detects and commits each turn but waits to be asked for a response. That
gap is where the speaker label goes in:

    speech_started / speech_stopped   which stretch of audio the turn covers
    input_audio_buffer.committed      -> send "[speaker: ...]" -> response.create

With auto-responses the model would already be answering by the time a label
could arrive. Labels come from speakers.py, measured per source before mixing.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import inspect
import json
import logging
import time
from collections import OrderedDict
from dataclasses import dataclass, field, fields
from typing import Any, Awaitable, Callable

import websockets

from . import roles as roles_module
from . import tools as tools_module
from .prompt import SPEAKER_NOTES, build_instructions
from .speakers import SpeakerTimeline

log = logging.getLogger(__name__)

REALTIME_URL = "wss://api.openai.com/v1/realtime"
DEFAULT_MODEL = "gpt-realtime-2.1"

# GA session cap is 60 minutes. We restart this many seconds before expiry
# rather than at a hard-coded 19 minutes like the old build.
SESSION_CAP_S = 60 * 60
RESTART_MARGIN_S = 120

RECONNECT_DELAYS = (1, 2, 4, 8, 15, 30)

# 24 kHz mono PCM16: what one millisecond of audio weighs on the wire.
PCM_BYTES_PER_MS = 24_000 * 2 / 1000

# Turns remembered for speaker lookup. A transcript can trail its turn by a few
# seconds, never by hundreds of turns.
TURN_HISTORY = 200

# Whether a response is outstanding. Asking for one while another is running is
# an API error, so a turn that ends mid-response is held and asked for after.
IDLE, REQUESTED, ACTIVE = "idle", "requested", "active"
RESPONSE_STALL_S = 30.0


def _blank_briefings() -> dict[str, str]:
    return {role.key: "" for role in roles_module.ROLES if role.briefing_setting is not None}


@dataclass
class Turn:
    """One stretch of speech the server's VAD cut out."""
    start_ms: float              # position in the session's audio
    spoken_at: float             # wall clock, for ordering the transcript
    speaker: str | None = None   # speakers.ME / THEM / BOTH; None = not measured


@dataclass
class SessionSettings:
    model: str = DEFAULT_MODEL
    vad_type: str = "server_vad"
    vad_threshold: float = 0.5
    vad_silence_ms: int = 500
    vad_prefix_padding_ms: int = 300
    vad_eagerness: str = "auto"
    session_context: str = ""
    transcription_model: str = "gpt-transcribe"
    roles: frozenset[str] = roles_module.DEFAULT_KEYS
    briefings: dict[str, str] = field(default_factory=_blank_briefings)

    @classmethod
    def from_settings(cls, settings: dict[str, Any]) -> "SessionSettings":
        """Build from the full settings dict the store returns.

        Strict on purpose: a settings dict missing a key this needs is a bug,
        and a KeyError here is how it gets found.
        """
        plain = {f.name for f in fields(cls)} - {"roles", "briefings"}
        return cls(
            **{key: settings[key] for key in plain},
            roles=roles_module.enabled_from(settings),
            briefings=roles_module.briefings_from(settings),
        )

    def turn_detection(self) -> dict[str, Any]:
        # create_response is off in both modes: the turn is still detected and
        # committed, but we ask for the response ourselves, after the speaker
        # label has gone in. interrupt_response is off because there is no
        # audio reply to interrupt, and letting a new utterance cancel an
        # in-flight tool call just loses the call.
        if self.vad_type == "semantic_vad":
            return {
                "type": "semantic_vad",
                "eagerness": self.vad_eagerness,
                "create_response": False,
                "interrupt_response": False,
            }
        return {
            "type": "server_vad",
            "threshold": self.vad_threshold,
            "prefix_padding_ms": self.vad_prefix_padding_ms,
            "silence_duration_ms": self.vad_silence_ms,
            "create_response": False,
            "interrupt_response": False,
        }

    def transcription(self) -> dict[str, Any] | None:
        """Input transcription config; None switches it off."""
        if "transcript" not in self.roles:
            return None
        return {"model": self.transcription_model}

    def session_payload(self) -> dict[str, Any]:
        return {
            "type": "realtime",
            "model": self.model,
            "instructions": build_instructions(
                self.roles, session_context=self.session_context, briefings=self.briefings
            ),
            # Text is the floor — there is no empty modality list. What actually
            # keeps prose from being emitted is tool_choice: required below.
            "output_modalities": ["text"],
            "audio": {
                "input": {
                    "format": {"type": "audio/pcm", "rate": 24_000},
                    "turn_detection": self.turn_detection(),
                    "transcription": self.transcription(),
                },
                # Deliberately no "output" key. Its mere presence makes the
                # service treat the session as audio-capable and emit audio
                # tokens even when output_modalities says text.
            },
            "tools": tools_module.schemas(self.roles),
            "tool_choice": "required",
            "max_output_tokens": 4096,
        }

    def live_payload(self) -> dict[str, Any]:
        """The same config, minus what a session that is already running refuses."""
        payload = self.session_payload()
        del payload["model"]                      # fixed for the life of the socket
        del payload["audio"]["input"]["format"]   # audio is already flowing in it
        return payload


class RealtimeClient:
    """Owns one logical listening session across however many sockets it takes."""

    def __init__(
        self,
        api_key: str,
        settings: SessionSettings,
        *,
        on_tool_call: Callable[[str, dict[str, Any], str], Awaitable[dict[str, Any]]],
        on_status: Callable[[dict[str, Any]], Awaitable[None]] | None = None,
        on_transcript: Callable[[str, str | None, float], Awaitable[None]] | None = None,
        safety_identifier: str | None = None,
    ):
        """`on_transcript(text, speaker, spoken_at)` gets each transcribed turn."""
        if not api_key:
            raise ValueError("OPENAI_API_KEY is required")
        self._api_key = api_key
        self.settings = settings
        self._on_tool_call = on_tool_call
        self._on_status = on_status
        self._on_transcript = on_transcript
        self._safety_identifier = safety_identifier

        self._ws = None
        self._send_lock = asyncio.Lock()
        self._connected = asyncio.Event()
        self._stopped = False
        self._task: asyncio.Task | None = None
        self._expires_at: float | None = None
        self._handled_calls: set[str] = set()
        self._restart_requested = asyncio.Event()

        self._timeline = SpeakerTimeline()
        self._turns: OrderedDict[str, Turn] = OrderedDict()
        self._response_state = IDLE
        self._response_since = 0.0
        self._response_pending = False
        self._transcription_fault_reported = False

        self.session_id: str | None = None
        self.audio_sent_bytes = 0
        self.dropped_frames = 0
        self.tool_calls = 0
        self.turns_heard = 0
        self.responses_requested = 0

    # -- lifecycle -------------------------------------------------------

    def start(self) -> None:
        if self._task is not None:
            raise RuntimeError("client already started")
        self._stopped = False
        self._task = asyncio.create_task(self._run_forever(), name="realtime-client")

    async def stop(self) -> None:
        self._stopped = True
        if self._task is not None:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
            self._task = None
        await self._close_socket()

    async def _close_socket(self) -> None:
        ws, self._ws = self._ws, None
        self._connected.clear()
        if ws is not None:
            with contextlib.suppress(Exception):
                await ws.close()

    @property
    def connected(self) -> bool:
        return self._connected.is_set()

    async def _status(self, **payload: Any) -> None:
        if self._on_status is not None:
            await self._on_status(payload)

    # -- connection ------------------------------------------------------

    async def _connect(self):
        url = f"{REALTIME_URL}?model={self.settings.model}"
        headers = {"Authorization": f"Bearer {self._api_key}"}
        if self._safety_identifier:
            headers["OpenAI-Safety-Identifier"] = self._safety_identifier
        # NB: no "OpenAI-Beta: realtime=v1". That header selects the old
        # preview interface, in which none of the config below is valid.

        connect = getattr(websockets, "connect")
        with contextlib.suppress(Exception):
            from websockets.asyncio.client import connect as asyncio_connect
            connect = asyncio_connect

        # websockets renamed extra_headers -> additional_headers in v14.
        kwarg = "additional_headers"
        try:
            params = inspect.signature(connect).parameters
            if "additional_headers" not in params and "extra_headers" in params:
                kwarg = "extra_headers"
        except (TypeError, ValueError):
            pass

        return await connect(url, **{kwarg: headers}, max_size=None, ping_interval=20, ping_timeout=20)

    async def _run_forever(self) -> None:
        attempt = 0
        while not self._stopped:
            try:
                await self._session_once()
                attempt = 0
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                await self._close_socket()
                if self._stopped:
                    return
                delay = RECONNECT_DELAYS[min(attempt, len(RECONNECT_DELAYS) - 1)]
                attempt += 1
                log.warning("realtime session ended (%s); reconnecting in %ss", exc, delay)
                await self._status(state="reconnecting", detail=str(exc), retry_in=delay)
                await asyncio.sleep(delay)

    async def _session_once(self) -> None:
        log.info("connecting to realtime, model=%s", self.settings.model)
        await self._status(state="connecting", model=self.settings.model)
        ws = await self._connect()
        self._ws = ws
        self._handled_calls.clear()
        self._restart_requested.clear()
        self._expires_at = time.time() + SESSION_CAP_S
        # A new socket is a new conversation and a new audio clock.
        self._timeline.reset()
        self._turns.clear()
        self._response_state = IDLE
        self._response_pending = False
        self._transcription_fault_reported = False

        try:
            await self._send({"type": "session.update", "session": self.settings.session_payload()})
            self._connected.set()
            await self._status(state="connected", model=self.settings.model)

            restart = asyncio.create_task(self._restart_watchdog(), name="realtime-restart")
            try:
                async for raw in ws:
                    await self._handle_event(raw)
            finally:
                restart.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await restart
        finally:
            self._connected.clear()
            await self._close_socket()
            await self._status(state="disconnected")

    async def _restart_watchdog(self) -> None:
        """Roll the session before the server closes it out from under us."""
        while True:
            deadline = (self._expires_at or time.time() + SESSION_CAP_S) - RESTART_MARGIN_S
            wait = max(1.0, deadline - time.time())
            try:
                await asyncio.wait_for(self._restart_requested.wait(), timeout=wait)
                reason = "settings changed"
            except asyncio.TimeoutError:
                reason = "approaching session limit"
            log.info("restarting realtime session (%s)", reason)
            await self._status(state="restarting", detail=reason)
            await self._close_socket()
            return

    def request_restart(self) -> None:
        """Roll the session now — used when the model or API key changes."""
        self._restart_requested.set()

    # -- sending ---------------------------------------------------------

    async def _send(self, event: dict[str, Any]) -> None:
        ws = self._ws
        if ws is None:
            raise ConnectionError("not connected")
        async with self._send_lock:
            await ws.send(json.dumps(event))

    async def send_audio(self, pcm16: bytes, levels: tuple[float, float] | None = None) -> None:
        """Append one mixed frame. Dropped, and counted, while disconnected.

        `levels` is the (far, near) loudness of the frame's two sources before
        they were mixed. It is what speaker labels are measured from; without
        it the frame still goes to the model but labels nobody.
        """
        if not self._connected.is_set() or self._ws is None:
            self.dropped_frames += 1
            return
        try:
            await self._send({
                "type": "input_audio_buffer.append",
                "audio": base64.b64encode(pcm16).decode("ascii"),
            })
        except Exception:
            # The receive loop owns reconnection; just account for the loss.
            self.dropped_frames += 1
            return
        self.audio_sent_bytes += len(pcm16)
        # Only frames the server received advance the clock its VAD reports in.
        self._timeline.add(len(pcm16) / PCM_BYTES_PER_MS, levels)

    async def apply_settings(self, settings: SessionSettings) -> None:
        """Push what can be changed live; restart for what cannot.

        Roles, briefings, context, transcription and turn detection all change
        on the running session — a role toggled mid-call takes effect on the
        next turn. `model` cannot be changed by session.update and needs a new
        socket.
        """
        needs_restart = settings.model != self.settings.model
        self.settings = settings
        if needs_restart:
            self.request_restart()
            return
        if self._connected.is_set():
            try:
                await self._send({"type": "session.update", "session": settings.live_payload()})
            except Exception as exc:
                # Not lost: the reconnect that follows a dead socket configures
                # the new session from self.settings.
                log.warning("could not push settings to the live session (%s); "
                            "they apply on reconnect", exc)

    async def _request_response(self) -> None:
        """Ask the model to act on what it has heard, one response at a time."""
        now = time.monotonic()
        if self._response_state != IDLE:
            waited = now - self._response_since
            if waited < RESPONSE_STALL_S:
                self._response_pending = True  # asked for when the current one ends
                return
            log.warning("a response has been outstanding for %.0fs; asking again", waited)
        self._response_state = REQUESTED
        self._response_since = now
        self._response_pending = False
        self.responses_requested += 1
        await self._send({"type": "response.create"})

    # -- receiving -------------------------------------------------------

    async def _handle_event(self, raw: str | bytes) -> None:
        try:
            event = json.loads(raw)
        except json.JSONDecodeError:
            log.error("realtime sent non-JSON frame of %d bytes", len(raw))
            return

        kind = event.get("type")
        if kind is None:
            log.error("realtime event has no type: %s", str(event)[:200])
            return

        handler = self._EVENTS.get(kind)
        if handler is not None:
            await handler(self, event)
        elif kind.startswith("response.output_audio"):
            # The whole premise of the app is that this never happens.
            log.error("model emitted AUDIO despite output_modalities=[text] — check session config")
            await self._status(state="warning", detail="model emitted audio output")

    async def _on_session_created(self, event: dict[str, Any]) -> None:
        session = event.get("session") or {}
        self.session_id = session.get("id")
        expires_at = session.get("expires_at")
        if isinstance(expires_at, (int, float)) and expires_at > 0:
            self._expires_at = float(expires_at)
            log.info("session %s expires in %.0f min", self.session_id,
                     (self._expires_at - time.time()) / 60)
        else:
            self._expires_at = time.time() + SESSION_CAP_S
            log.info("session %s created (no expires_at; assuming %d min cap)",
                     self.session_id, SESSION_CAP_S // 60)

    async def _on_session_updated(self, event: dict[str, Any]) -> None:
        session = event.get("session") or {}
        modalities = session.get("output_modalities")
        if modalities and "audio" in modalities:
            log.error("session has audio output enabled — it must be text-only")
        log.info("session configured: modalities=%s tools=%d roles=%s",
                 modalities, len(session.get("tools") or []), sorted(self.settings.roles))

    # -- turns -----------------------------------------------------------

    async def _on_speech_started(self, event: dict[str, Any]) -> None:
        item_id = event.get("item_id")
        start_ms = event.get("audio_start_ms")
        if not isinstance(item_id, str) or isinstance(start_ms, bool) or not isinstance(start_ms, (int, float)):
            log.error("speech_started without item_id/audio_start_ms: %s", str(event)[:200])
            return
        self._turns[item_id] = Turn(start_ms=float(start_ms), spoken_at=time.time())
        while len(self._turns) > TURN_HISTORY:
            self._turns.popitem(last=False)

    async def _on_speech_stopped(self, event: dict[str, Any]) -> None:
        item_id = event.get("item_id")
        end_ms = event.get("audio_end_ms")
        turn = self._turns.get(item_id) if isinstance(item_id, str) else None
        if turn is None or isinstance(end_ms, bool) or not isinstance(end_ms, (int, float)):
            log.error("speech_stopped for a turn that never started, or without audio_end_ms: %s",
                      str(event)[:200])
            return
        turn.speaker = self._timeline.speaker(turn.start_ms, float(end_ms))
        log.debug("turn %s: %.0f-%.0f ms, speaker=%s", item_id, turn.start_ms, end_ms, turn.speaker)

    async def _on_committed(self, event: dict[str, Any]) -> None:
        """A turn is in the conversation. Label it, then ask for a response."""
        self.turns_heard += 1
        if not tools_module.has_work(self.settings.roles):
            return  # nothing switched on needs the model; the turn is only transcribed
        item_id = event.get("item_id")
        turn = self._turns.get(item_id) if isinstance(item_id, str) else None
        if turn is not None and turn.speaker is not None:
            await self._send({
                "type": "conversation.item.create",
                "item": {
                    "type": "message",
                    "role": "system",
                    "content": [{"type": "input_text", "text": SPEAKER_NOTES[turn.speaker]}],
                },
            })
        # No label when the speaker was not measured: the instructions tell the
        # model an unlabelled turn means "unknown", which is the truth.
        await self._request_response()

    async def _on_transcription_completed(self, event: dict[str, Any]) -> None:
        transcript = event.get("transcript")
        if not isinstance(transcript, str):
            log.error("transcription event without a transcript: %s", str(event)[:200])
            return
        text = transcript.strip()
        if not text or self._on_transcript is None:
            return  # an empty transcript is a turn that was noise, not speech
        item_id = event.get("item_id")
        turn = self._turns.get(item_id) if isinstance(item_id, str) else None
        if turn is None:
            # The turn predates this socket or fell out of history. The words
            # are still worth keeping; who said them and when is not known.
            log.warning("transcript for unknown turn %r; stored without a speaker", item_id)
            await self._on_transcript(text, None, time.time())
            return
        await self._on_transcript(text, turn.speaker, turn.spoken_at)

    async def _on_transcription_failed(self, event: dict[str, Any]) -> None:
        error = event.get("error")
        message = error.get("message") if isinstance(error, dict) else None
        if not isinstance(message, str):
            message = json.dumps(event)[:300]  # not the documented shape; show what came
        log.error("transcription failed: %s", message)
        if not self._transcription_fault_reported:
            # Once per socket: one bad turn should not hide the connection state.
            self._transcription_fault_reported = True
            await self._status(state="warning", detail=f"transcription failed: {message}")

    async def _on_response_created(self, event: dict[str, Any]) -> None:
        self._response_state = ACTIVE

    async def _on_function_call_done(self, event: dict[str, Any]) -> None:
        """Dispatch as soon as arguments finish, ahead of response.done."""
        await self._run_tool(
            name=event.get("name"),
            call_id=event.get("call_id"),
            arguments=event.get("arguments"),
        )

    async def _on_response_done(self, event: dict[str, Any]) -> None:
        """Backstop: catch any function call the streaming event missed."""
        response = event.get("response") or {}
        status = response.get("status")
        if status == "failed":
            error = (response.get("status_details") or {}).get("error") or {}
            log.error("response failed: %s", error.get("message") or status)
            await self._status(state="warning", detail=str(error.get("message") or "response failed"))
        for item in response.get("output") or []:
            if item.get("type") == "function_call":
                await self._run_tool(
                    name=item.get("name"),
                    call_id=item.get("call_id"),
                    arguments=item.get("arguments"),
                )
        self._response_state = IDLE
        if self._response_pending:
            # A turn (or several) ended while that response ran. One more
            # response covers all of them.
            await self._request_response()

    async def _on_text_delta(self, event: dict[str, Any]) -> None:
        log.warning("model emitted text instead of a tool call: %r", str(event.get("delta"))[:120])

    async def _on_error(self, event: dict[str, Any]) -> None:
        error = event.get("error") or {}
        message = error.get("message") or json.dumps(error)[:300]
        if error.get("code") == "conversation_already_has_active_response":
            # We asked while one was running. Not a fault: ask again when it ends.
            log.info("response already in progress; will ask again when it finishes")
            self._response_state = ACTIVE
            self._response_pending = True
            return
        if self._response_state == REQUESTED:
            # The request never became a response; do not wait on it.
            self._response_state = IDLE
        log.error("realtime error: %s", message)
        await self._status(state="error", detail=message)

    async def _run_tool(self, *, name: Any, call_id: Any, arguments: Any) -> None:
        if not isinstance(name, str) or not isinstance(call_id, str):
            log.error("function call missing name or call_id: name=%r call_id=%r", name, call_id)
            return
        if call_id in self._handled_calls:
            return
        self._handled_calls.add(call_id)
        if len(self._handled_calls) > 500:
            self._handled_calls = set(list(self._handled_calls)[-250:])

        if isinstance(arguments, str):
            try:
                payload = json.loads(arguments) if arguments.strip() else {}
            except json.JSONDecodeError:
                log.error("tool %s: arguments were not valid JSON: %r", name, arguments[:200])
                await self._send_tool_output(call_id, {"ok": False, "error": "arguments were not valid JSON"})
                return
        elif isinstance(arguments, dict):
            payload = arguments
        elif arguments is None:
            payload = {}
        else:
            log.error("tool %s: unexpected arguments type %s", name, type(arguments).__name__)
            return

        if not isinstance(payload, dict):
            log.error("tool %s: arguments were not an object: %r", name, payload)
            await self._send_tool_output(call_id, {"ok": False, "error": "arguments must be an object"})
            return

        self.tool_calls += 1
        result = await self._on_tool_call(name, payload, call_id)
        await self._send_tool_output(call_id, result)

    async def _send_tool_output(self, call_id: str, result: dict[str, Any]) -> None:
        """Return the result and stop.

        Deliberately no response.create afterwards: asking for another response
        is how a listener turns into a talker.
        """
        with contextlib.suppress(Exception):
            await self._send({
                "type": "conversation.item.create",
                "item": {
                    "type": "function_call_output",
                    "call_id": call_id,
                    "output": json.dumps(result),
                },
            })

    _EVENTS: dict[str, Callable[["RealtimeClient", dict[str, Any]], Awaitable[None]]] = {
        "session.created": _on_session_created,
        "session.updated": _on_session_updated,
        "input_audio_buffer.speech_started": _on_speech_started,
        "input_audio_buffer.speech_stopped": _on_speech_stopped,
        "input_audio_buffer.committed": _on_committed,
        "conversation.item.input_audio_transcription.completed": _on_transcription_completed,
        "conversation.item.input_audio_transcription.failed": _on_transcription_failed,
        "response.created": _on_response_created,
        "response.function_call_arguments.done": _on_function_call_done,
        "response.done": _on_response_done,
        "response.output_text.delta": _on_text_delta,
        "error": _on_error,
    }

    def stats(self) -> dict[str, Any]:
        return {
            "connected": self.connected,
            "session_id": self.session_id,
            "model": self.settings.model,
            "audio_sent_mb": round(self.audio_sent_bytes / 1e6, 2),
            "dropped_frames": self.dropped_frames,
            "tool_calls": self.tool_calls,
            "turns_heard": self.turns_heard,
            "responses_requested": self.responses_requested,
            "expires_in_s": int(self._expires_at - time.time()) if self._expires_at else None,
        }
