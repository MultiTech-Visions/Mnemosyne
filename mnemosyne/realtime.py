"""OpenAI Realtime API client over a plain WebSocket.

Shape verified against the GA docs on 2026-07-28; see docs/realtime-notes.md for
what changed from the preview-era API the old build targeted. The short version:
session config nests under `session.audio`, `session.type` must be `"realtime"`,
the `OpenAI-Beta` header is gone, and audio output is switched off at the session
level rather than begged off in the prompt.

The API key is read from the environment by the process and put on the handshake.
It never goes near the browser.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import inspect
import json
import logging
import time
from dataclasses import dataclass
from typing import Any, Awaitable, Callable

import websockets

from . import tools as tools_module
from .prompt import build_instructions

log = logging.getLogger(__name__)

REALTIME_URL = "wss://api.openai.com/v1/realtime"
DEFAULT_MODEL = "gpt-realtime-2.1"

# GA session cap is 60 minutes. We restart this many seconds before expiry
# rather than at a hard-coded 19 minutes like the old build.
SESSION_CAP_S = 60 * 60
RESTART_MARGIN_S = 120

RECONNECT_DELAYS = (1, 2, 4, 8, 15, 30)


@dataclass
class SessionSettings:
    model: str = DEFAULT_MODEL
    vad_type: str = "server_vad"
    vad_threshold: float = 0.5
    vad_silence_ms: int = 500
    vad_prefix_padding_ms: int = 300
    vad_eagerness: str = "auto"
    session_context: str = ""

    @classmethod
    def from_settings(cls, settings: dict[str, Any]) -> "SessionSettings":
        """Pick the session-relevant keys out of the full settings dict."""
        known = set(cls.__dataclass_fields__)
        return cls(**{key: value for key, value in settings.items() if key in known})

    def turn_detection(self) -> dict[str, Any]:
        if self.vad_type == "semantic_vad":
            return {
                "type": "semantic_vad",
                "eagerness": self.vad_eagerness,
                "create_response": True,
                # No audio response exists to interrupt, and letting a new
                # utterance cancel an in-flight tool call just loses the call.
                "interrupt_response": False,
            }
        return {
            "type": "server_vad",
            "threshold": self.vad_threshold,
            "prefix_padding_ms": self.vad_prefix_padding_ms,
            "silence_duration_ms": self.vad_silence_ms,
            "create_response": True,
            "interrupt_response": False,
        }

    def session_payload(self) -> dict[str, Any]:
        return {
            "type": "realtime",
            "model": self.model,
            "instructions": build_instructions(self.session_context),
            # Text is the floor — there is no empty modality list. What actually
            # keeps prose from being emitted is tool_choice: required below.
            "output_modalities": ["text"],
            "audio": {
                "input": {
                    "format": {"type": "audio/pcm", "rate": 24_000},
                    "turn_detection": self.turn_detection(),
                },
                # Deliberately no "output" key. Its mere presence makes the
                # service treat the session as audio-capable and emit audio
                # tokens even when output_modalities says text.
            },
            "tools": tools_module.schemas(),
            "tool_choice": "required",
            "max_output_tokens": 4096,
        }


class RealtimeClient:
    """Owns one logical listening session across however many sockets it takes."""

    def __init__(
        self,
        api_key: str,
        settings: SessionSettings,
        *,
        on_tool_call: Callable[[str, dict[str, Any], str], Awaitable[dict[str, Any]]],
        on_status: Callable[[dict[str, Any]], Awaitable[None]] | None = None,
        safety_identifier: str | None = None,
    ):
        if not api_key:
            raise ValueError("OPENAI_API_KEY is required")
        self._api_key = api_key
        self.settings = settings
        self._on_tool_call = on_tool_call
        self._on_status = on_status
        self._safety_identifier = safety_identifier

        self._ws = None
        self._send_lock = asyncio.Lock()
        self._connected = asyncio.Event()
        self._stopped = False
        self._task: asyncio.Task | None = None
        self._expires_at: float | None = None
        self._handled_calls: set[str] = set()
        self._restart_requested = asyncio.Event()

        self.session_id: str | None = None
        self.audio_sent_bytes = 0
        self.dropped_frames = 0
        self.tool_calls = 0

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

    async def send_audio(self, pcm16: bytes) -> None:
        """Append one mixed frame. Dropped, and counted, while disconnected."""
        if not self._connected.is_set() or self._ws is None:
            self.dropped_frames += 1
            return
        try:
            await self._send({
                "type": "input_audio_buffer.append",
                "audio": base64.b64encode(pcm16).decode("ascii"),
            })
            self.audio_sent_bytes += len(pcm16)
        except Exception:
            # The receive loop owns reconnection; just account for the loss.
            self.dropped_frames += 1

    async def apply_settings(self, settings: SessionSettings) -> None:
        """Push what can be changed live; restart for what cannot.

        `model` and `voice` cannot be changed by session.update — that needs a
        new socket.
        """
        needs_restart = settings.model != self.settings.model
        context_changed = settings.session_context != self.settings.session_context
        self.settings = settings
        if needs_restart:
            self.request_restart()
            return
        if self._connected.is_set():
            payload: dict[str, Any] = {
                "type": "realtime",
                "audio": {"input": {"turn_detection": settings.turn_detection()}},
            }
            if context_changed:
                payload["instructions"] = build_instructions(settings.session_context)
            with contextlib.suppress(Exception):
                await self._send({"type": "session.update", "session": payload})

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
        log.info("session configured: modalities=%s tools=%d",
                 modalities, len(session.get("tools") or []))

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

    async def _on_text_delta(self, event: dict[str, Any]) -> None:
        log.warning("model emitted text instead of a tool call: %r", str(event.get("delta"))[:120])

    async def _on_error(self, event: dict[str, Any]) -> None:
        error = event.get("error") or {}
        message = error.get("message") or json.dumps(error)[:300]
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
            "expires_in_s": int(self._expires_at - time.time()) if self._expires_at else None,
        }
