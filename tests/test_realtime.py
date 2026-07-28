"""End-to-end against a fake Realtime server.

Verifies the wire contract this build depends on without calling OpenAI: the
session config we send has the GA shape, audio goes out as base64 appends, a
function call comes back through tools.dispatch into SQLite, and the result is
returned to the model without asking for another response.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import json

import pytest
import websockets

from mnemosyne import tools
from mnemosyne.realtime import RealtimeClient, SessionSettings
from mnemosyne.tools import ToolContext


class FakeRealtimeServer:
    """Stands in for wss://api.openai.com/v1/realtime."""

    def __init__(self):
        self.received: list[dict] = []
        self.headers: dict = {}
        self.path: str = ""
        self.connections = 0
        self._server = None
        self._ws = None
        self._ready = asyncio.Event()

    async def __aenter__(self):
        self._server = await websockets.serve(self._handle, "127.0.0.1", 0)
        self.port = self._server.sockets[0].getsockname()[1]
        return self

    async def __aexit__(self, *exc):
        self._server.close()
        await self._server.wait_closed()

    async def _handle(self, ws):
        self.connections += 1
        self._ws = ws
        request = getattr(ws, "request", None)
        self.path = getattr(request, "path", "") or ""
        # Keep the header object itself: HTTP header names are case-insensitive
        # and dict() over it would lowercase the keys.
        self.headers = getattr(request, "headers", {})

        await ws.send(json.dumps({
            "type": "session.created",
            "session": {"id": "sess_fake", "expires_at": 9_999_999_999},
        }))
        try:
            async for raw in ws:
                event = json.loads(raw)
                self.received.append(event)
                if event["type"] == "session.update":
                    await ws.send(json.dumps({
                        "type": "session.updated",
                        "session": event["session"],
                    }))
                    self._ready.set()
        except websockets.ConnectionClosed:
            pass

    async def wait_ready(self):
        await asyncio.wait_for(self._ready.wait(), timeout=5)

    async def emit(self, event: dict):
        await self._ws.send(json.dumps(event))

    def of_type(self, kind: str) -> list[dict]:
        return [event for event in self.received if event.get("type") == kind]


async def _wait_for(predicate, timeout=5.0):
    async with asyncio.timeout(timeout):
        while not predicate():
            await asyncio.sleep(0.01)


@pytest.fixture
async def wired(store, broadcasts, monkeypatch):
    """A client pointed at a fake server, dispatching into a real store."""
    async with FakeRealtimeServer() as server:
        monkeypatch.setattr("mnemosyne.realtime.REALTIME_URL", f"ws://127.0.0.1:{server.port}")

        ctx = ToolContext(store=store, broadcast=broadcasts, session_id="sess_fake")
        statuses: list[dict] = []

        async def on_tool_call(name, payload, call_id):
            return await tools.dispatch(name, payload, ctx)

        async def on_status(payload):
            statuses.append(payload)

        client = RealtimeClient(
            "sk-test-key",
            SessionSettings(),
            on_tool_call=on_tool_call,
            on_status=on_status,
            safety_identifier="test-machine",
        )
        client.start()
        await server.wait_ready()
        try:
            yield client, server, store, statuses, broadcasts
        finally:
            await client.stop()


class TestHandshake:
    async def test_model_is_in_the_url_and_key_on_the_header(self, wired):
        _, server, *_ = wired
        assert "model=gpt-realtime-2.1" in server.path
        assert server.headers["Authorization"] == "Bearer sk-test-key"
        assert server.headers["OpenAI-Safety-Identifier"] == "test-machine"

    async def test_the_beta_header_is_not_sent(self, wired):
        """OpenAI-Beta selects the preview interface, in which our config is invalid."""
        _, server, *_ = wired
        assert not any(key.lower() == "openai-beta" for key in server.headers)


class TestSessionConfig:
    async def test_session_has_the_ga_shape(self, wired):
        _, server, *_ = wired
        session = server.of_type("session.update")[0]["session"]
        assert session["type"] == "realtime"
        assert session["audio"]["input"]["format"] == {"type": "audio/pcm", "rate": 24_000}
        assert session["audio"]["input"]["turn_detection"]["type"] == "server_vad"

    async def test_audio_output_is_disabled_at_the_session_level(self, wired):
        """The premise of the app: it must never speak."""
        _, server, *_ = wired
        session = server.of_type("session.update")[0]["session"]
        assert session["output_modalities"] == ["text"]
        # Its mere presence re-enables audio tokens, so it must be absent.
        assert "output" not in session["audio"]
        assert "voice" not in session
        assert session["tool_choice"] == "required"

    async def test_every_tool_is_advertised(self, wired):
        _, server, *_ = wired
        session = server.of_type("session.update")[0]["session"]
        assert {tool["name"] for tool in session["tools"]} == set(tools.DISPATCH)

    async def test_vad_settings_are_applied_live_without_reconnecting(self, wired):
        client, server, *_ = wired
        await client.apply_settings(SessionSettings(vad_threshold=0.85, vad_silence_ms=250))
        await _wait_for(lambda: len(server.of_type("session.update")) >= 2)
        turn = server.of_type("session.update")[-1]["session"]["audio"]["input"]["turn_detection"]
        assert turn["threshold"] == 0.85
        assert turn["silence_duration_ms"] == 250
        assert server.connections == 1

    async def test_changing_the_model_forces_a_new_socket(self, wired):
        """model cannot be changed by session.update — it needs a new connection."""
        client, server, *_ = wired
        await client.apply_settings(SessionSettings(model="gpt-realtime-2.1-mini"))
        await _wait_for(lambda: server.connections >= 2, timeout=8)
        assert "model=gpt-realtime-2.1-mini" in server.path


class TestAudio:
    async def test_frames_go_out_as_base64_appends(self, wired):
        client, server, *_ = wired
        pcm = b"\x01\x02" * 480
        await client.send_audio(pcm)
        await _wait_for(lambda: server.of_type("input_audio_buffer.append"))
        event = server.of_type("input_audio_buffer.append")[0]
        assert base64.b64decode(event["audio"]) == pcm

    async def test_we_never_commit_the_buffer_under_server_vad(self, wired):
        client, server, *_ = wired
        await client.send_audio(b"\x00\x00" * 480)
        await _wait_for(lambda: server.of_type("input_audio_buffer.append"))
        assert server.of_type("input_audio_buffer.commit") == []

    async def test_audio_sent_while_disconnected_is_counted_not_queued(self, store, broadcasts):
        async def on_tool_call(*_):
            return {"ok": True}

        client = RealtimeClient("sk", SessionSettings(), on_tool_call=on_tool_call)
        await client.send_audio(b"\x00\x00" * 480)
        assert client.dropped_frames == 1
        assert client.audio_sent_bytes == 0


class TestToolCalls:
    async def test_a_function_call_lands_in_sqlite_and_is_answered(self, wired):
        client, server, store, _, broadcasts = wired
        await server.emit({
            "type": "response.function_call_arguments.done",
            "name": "add_task",
            "call_id": "call_1",
            "arguments": json.dumps({"task_text": "Send the Q3 invoice", "priority": "high"}),
        })
        await _wait_for(lambda: server.of_type("conversation.item.create"))

        item, = await store.list_items("task")
        assert item["text"] == "Send the Q3 invoice"
        assert item["severity"] == "high"

        output = server.of_type("conversation.item.create")[0]["item"]
        assert output["type"] == "function_call_output"
        assert output["call_id"] == "call_1"
        assert json.loads(output["output"])["ok"] is True

        assert broadcasts.sent[-1]["type"] == "item_added"

    async def test_we_do_not_ask_for_another_response(self, wired):
        """response.create after a tool result is how a listener becomes a talker."""
        client, server, *_ = wired
        await server.emit({
            "type": "response.function_call_arguments.done",
            "name": "continue_waiting",
            "call_id": "call_2",
            "arguments": "{}",
        })
        await _wait_for(lambda: server.of_type("conversation.item.create"))
        await asyncio.sleep(0.1)
        assert server.of_type("response.create") == []

    async def test_the_same_call_id_is_only_run_once(self, wired):
        """response.done repeats the call the streaming event already delivered."""
        client, server, store, *_ = wired
        args = json.dumps({"task_text": "Book the venue"})
        await server.emit({
            "type": "response.function_call_arguments.done",
            "name": "add_task", "call_id": "call_3", "arguments": args,
        })
        await _wait_for(lambda: server.of_type("conversation.item.create"))
        await server.emit({
            "type": "response.done",
            "response": {"status": "completed", "output": [
                {"type": "function_call", "name": "add_task", "call_id": "call_3", "arguments": args},
            ]},
        })
        await asyncio.sleep(0.2)
        assert len(await store.list_items("task")) == 1
        assert client.tool_calls == 1

    async def test_response_done_catches_a_call_the_stream_missed(self, wired):
        client, server, store, *_ = wired
        await server.emit({
            "type": "response.done",
            "response": {"status": "completed", "output": [
                {"type": "function_call", "name": "add_topic", "call_id": "call_4",
                 "arguments": json.dumps({"topic_text": "Renewal terms"})},
            ]},
        })
        await _wait_for(lambda: server.of_type("conversation.item.create"))
        assert len(await store.list_items("topic")) == 1

    async def test_malformed_arguments_are_reported_back_not_crashed_on(self, wired):
        client, server, store, *_ = wired
        await server.emit({
            "type": "response.function_call_arguments.done",
            "name": "add_task", "call_id": "call_5", "arguments": "{not json",
        })
        await _wait_for(lambda: server.of_type("conversation.item.create"))
        result = json.loads(server.of_type("conversation.item.create")[0]["item"]["output"])
        assert result["ok"] is False
        assert await store.list_items("task") == []
        assert client.connected

    async def test_a_rejected_payload_answers_the_model_and_keeps_the_session(self, wired):
        client, server, store, *_ = wired
        await server.emit({
            "type": "response.function_call_arguments.done",
            "name": "add_task", "call_id": "call_6", "arguments": json.dumps({"priority": "high"}),
        })
        await _wait_for(lambda: server.of_type("conversation.item.create"))
        result = json.loads(server.of_type("conversation.item.create")[0]["item"]["output"])
        assert result["ok"] is False and "task_text" in result["error"]
        assert client.connected


class TestResilience:
    async def test_an_error_event_is_surfaced_not_swallowed(self, wired):
        client, server, _, statuses, _ = wired
        await server.emit({"type": "error", "error": {"message": "rate limit reached"}})
        await _wait_for(lambda: any(s.get("state") == "error" for s in statuses))
        assert any("rate limit" in (s.get("detail") or "") for s in statuses)

    async def test_a_dropped_socket_reconnects(self, wired):
        client, server, *_ = wired
        await server._ws.close()
        await _wait_for(lambda: server.connections >= 2, timeout=10)
        await _wait_for(lambda: client.connected, timeout=10)

    async def test_unknown_events_do_not_break_the_loop(self, wired):
        client, server, *_ = wired
        await server.emit({"type": "response.output_audio_transcript.delta", "delta": "hi"})
        await server.emit({"type": "some.future.event"})
        await asyncio.sleep(0.1)
        assert client.connected
