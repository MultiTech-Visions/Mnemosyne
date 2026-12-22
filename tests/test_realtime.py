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

from mnemosyne import roles, tools
from mnemosyne.realtime import RealtimeClient, SessionSettings
from mnemosyne.store import DEFAULT_SETTINGS
from mnemosyne.tools import ToolContext


class FakeRealtimeServer:
    """Stands in for wss://api.openai.com/v1/realtime."""

    def __init__(self):
        self.received: list[dict] = []
        self.headers: dict = {}
        self.path: str = ""
        self.connections = 0
        self.transcripts: list[tuple] = []  # what the client reported hearing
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

        async def on_transcript(text, speaker, spoken_at):
            server.transcripts.append((text, speaker, spoken_at))

        client = RealtimeClient(
            "sk-test-key",
            SessionSettings(),
            on_tool_call=on_tool_call,
            on_status=on_status,
            on_transcript=on_transcript,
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


FRAME = b"\x00\x00" * 480   # 20 ms of 24 kHz mono PCM16
SPEECH, ROOM, SILENT = 0.12, 0.006, 0.0


async def _play(client, seconds, far, near):
    """Send `seconds` of audio in which each source sat at the given level."""
    for _ in range(int(seconds * 50)):
        await client.send_audio(FRAME, (far, near))


async def _turn(client, server, item_id, *, far, near, seconds=2.0):
    """One full turn as the server's VAD reports it: speech, then the commit."""
    start_ms = int(client._timeline.position_ms)
    await _play(client, seconds, far, near)
    end_ms = int(client._timeline.position_ms)
    await server.emit({"type": "input_audio_buffer.speech_started",
                       "item_id": item_id, "audio_start_ms": start_ms})
    await server.emit({"type": "input_audio_buffer.speech_stopped",
                       "item_id": item_id, "audio_end_ms": end_ms})
    await server.emit({"type": "input_audio_buffer.committed",
                       "item_id": item_id, "previous_item_id": None})


def _after_audio(server):
    """Everything the client sent that is not an audio append, in order."""
    return [event for event in server.received
            if event["type"] not in ("input_audio_buffer.append", "session.update")]


def _note(text):
    return {
        "type": "conversation.item.create",
        "item": {"type": "message", "role": "system",
                 "content": [{"type": "input_text", "text": text}]},
    }


class TestSpeakerLabels:
    """The model is told who spoke, from hardware levels, before it is asked to respond."""

    async def test_responses_are_ours_to_ask_for(self, wired):
        _, server, *_ = wired
        turn = server.of_type("session.update")[0]["session"]["audio"]["input"]["turn_detection"]
        assert turn["create_response"] is False
        assert turn["interrupt_response"] is False

    async def test_the_other_party_is_labelled_then_a_response_is_requested(self, wired):
        client, server, *_ = wired
        await _play(client, 1.0, SILENT, ROOM)
        await _turn(client, server, "item_1", far=SPEECH, near=ROOM)
        await _wait_for(lambda: server.of_type("response.create"))
        assert _after_audio(server) == [_note("[speaker: OTHER PARTY]"), {"type": "response.create"}]

    async def test_the_user_is_labelled_as_the_user(self, wired):
        client, server, *_ = wired
        await _play(client, 1.0, SILENT, ROOM)
        await _turn(client, server, "item_1", far=SILENT, near=SPEECH)
        await _wait_for(lambda: server.of_type("response.create"))
        assert _after_audio(server)[0] == _note("[speaker: USER]")

    async def test_overlapping_speech_is_labelled_both(self, wired):
        client, server, *_ = wired
        await _play(client, 1.0, SILENT, ROOM)
        await _turn(client, server, "item_1", far=SPEECH, near=SPEECH)
        await _wait_for(lambda: server.of_type("response.create"))
        assert _after_audio(server)[0] == _note("[speaker: BOTH]")

    async def test_an_unmeasured_turn_gets_no_label_but_still_a_response(self, wired):
        """No levels means no measurement. The model is told nothing rather than a guess."""
        client, server, *_ = wired
        for _ in range(100):
            await client.send_audio(FRAME)
        await server.emit({"type": "input_audio_buffer.speech_started", "item_id": "i", "audio_start_ms": 0})
        await server.emit({"type": "input_audio_buffer.speech_stopped", "item_id": "i", "audio_end_ms": 2000})
        await server.emit({"type": "input_audio_buffer.committed", "item_id": "i"})
        await _wait_for(lambda: server.of_type("response.create"))
        assert _after_audio(server) == [{"type": "response.create"}]

    async def test_each_turn_is_judged_on_its_own_audio(self, wired):
        client, server, *_ = wired
        await _play(client, 1.0, SILENT, ROOM)
        await _turn(client, server, "item_1", far=SPEECH, near=ROOM)
        await _wait_for(lambda: len(server.of_type("response.create")) == 1)
        await server.emit({"type": "response.done", "response": {"status": "completed", "output": []}})
        await _play(client, 1.0, SILENT, ROOM)
        await _turn(client, server, "item_2", far=SILENT, near=SPEECH)
        await _wait_for(lambda: len(server.of_type("response.create")) == 2)
        notes = [e["item"]["content"][0]["text"] for e in server.of_type("conversation.item.create")]
        assert notes == ["[speaker: OTHER PARTY]", "[speaker: USER]"]

    async def test_a_new_socket_restarts_the_audio_clock(self, wired):
        """VAD offsets count from the start of the session's audio, per socket."""
        client, server, *_ = wired
        await _play(client, 2.0, SPEECH, ROOM)
        assert client._timeline.position_ms == 2000
        await server._ws.close()
        await _wait_for(lambda: server.connections >= 2, timeout=10)
        await _wait_for(lambda: client.connected, timeout=10)
        assert client._timeline.position_ms == 0


class TestResponsePacing:
    """One response at a time: asking while one runs is an API error."""

    async def test_a_turn_that_ends_mid_response_waits_for_it(self, wired):
        client, server, *_ = wired
        await _turn(client, server, "item_1", far=SPEECH, near=ROOM)
        await _wait_for(lambda: len(server.of_type("response.create")) == 1)
        await server.emit({"type": "response.created", "response": {"id": "resp_1"}})

        await _turn(client, server, "item_2", far=SPEECH, near=ROOM)
        await _turn(client, server, "item_3", far=SPEECH, near=ROOM)
        await _wait_for(lambda: len(server.of_type("conversation.item.create")) == 3)
        await asyncio.sleep(0.1)
        assert len(server.of_type("response.create")) == 1

        # Both held turns are covered by a single follow-up response.
        await server.emit({"type": "response.done", "response": {"status": "completed", "output": []}})
        await _wait_for(lambda: len(server.of_type("response.create")) == 2)
        await asyncio.sleep(0.1)
        assert len(server.of_type("response.create")) == 2

    async def test_an_already_active_error_is_retried_not_reported(self, wired):
        client, server, _, statuses, _ = wired
        await _turn(client, server, "item_1", far=SPEECH, near=ROOM)
        await _wait_for(lambda: len(server.of_type("response.create")) == 1)
        await server.emit({"type": "error", "error": {
            "code": "conversation_already_has_active_response",
            "message": "Conversation already has an active response in progress",
        }})
        await server.emit({"type": "response.done", "response": {"status": "completed", "output": []}})
        await _wait_for(lambda: len(server.of_type("response.create")) == 2)
        assert not any(status.get("state") == "error" for status in statuses)

    async def test_a_failed_request_does_not_block_the_next_turn(self, wired):
        client, server, *_ = wired
        await _turn(client, server, "item_1", far=SPEECH, near=ROOM)
        await _wait_for(lambda: len(server.of_type("response.create")) == 1)
        await server.emit({"type": "error", "error": {"message": "something else went wrong"}})
        await asyncio.sleep(0.05)
        await _turn(client, server, "item_2", far=SPEECH, near=ROOM)
        await _wait_for(lambda: len(server.of_type("response.create")) == 2)


class TestRoles:
    async def test_only_enabled_roles_reach_the_session(self, store, broadcasts, monkeypatch):
        async with FakeRealtimeServer() as server:
            monkeypatch.setattr("mnemosyne.realtime.REALTIME_URL", f"ws://127.0.0.1:{server.port}")

            async def on_tool_call(*_):
                return {"ok": True}

            settings = SessionSettings.from_settings(
                {**DEFAULT_SETTINGS, "role_sales": False, "role_emotion": False}
            )
            client = RealtimeClient("sk", settings, on_tool_call=on_tool_call)
            client.start()
            await server.wait_ready()
            try:
                session = server.of_type("session.update")[0]["session"]
                names = {tool["name"] for tool in session["tools"]}
                assert names == {"add_task", "add_topic", "what_was_i_talking_about", "continue_waiting"}
                assert "# Sales Advisor" not in session["instructions"]
                assert "`add_task`" in session["instructions"]
            finally:
                await client.stop()

    async def test_a_role_is_switched_on_live_without_reconnecting(self, wired):
        client, server, *_ = wired
        off = SessionSettings(roles=roles.DEFAULT_KEYS - {"sales"})
        await client.apply_settings(off)
        await _wait_for(lambda: len(server.of_type("session.update")) == 2)
        update = server.of_type("session.update")[-1]["session"]
        assert "suggest_sales_point" not in {tool["name"] for tool in update["tools"]}
        assert "# Sales Advisor" not in update["instructions"]
        # A running session refuses a model change and is already receiving audio.
        assert "model" not in update and "format" not in update["audio"]["input"]

        await client.apply_settings(SessionSettings())
        await _wait_for(lambda: len(server.of_type("session.update")) == 3)
        update = server.of_type("session.update")[-1]["session"]
        assert "suggest_sales_point" in {tool["name"] for tool in update["tools"]}
        assert server.connections == 1

    async def test_the_sales_briefing_travels_with_the_instructions(self, wired):
        client, server, *_ = wired
        await client.apply_settings(SessionSettings(briefings={"sales": "Forty a seat, no setup fee."}))
        await _wait_for(lambda: len(server.of_type("session.update")) == 2)
        assert "Forty a seat, no setup fee." in server.of_type("session.update")[-1]["session"]["instructions"]

    async def test_with_nothing_for_the_model_to_do_it_is_never_asked(self, wired):
        """Transcript only: turns are transcribed, but no response is paid for."""
        client, server, *_ = wired
        await client.apply_settings(SessionSettings(roles=frozenset({"transcript"})))
        await _wait_for(lambda: len(server.of_type("session.update")) == 2)
        update = server.of_type("session.update")[-1]["session"]
        assert [tool["name"] for tool in update["tools"]] == ["continue_waiting"]

        await _turn(client, server, "item_1", far=SPEECH, near=ROOM)
        await _wait_for(lambda: client.turns_heard == 1)
        await asyncio.sleep(0.1)
        assert _after_audio(server) == []


class TestTranscript:
    async def test_transcription_is_on_by_default_and_off_with_the_role(self, wired):
        client, server, *_ = wired
        audio_in = server.of_type("session.update")[0]["session"]["audio"]["input"]
        assert audio_in["transcription"] == {"model": "gpt-transcribe"}

        await client.apply_settings(SessionSettings(roles=roles.DEFAULT_KEYS - {"transcript"}))
        await _wait_for(lambda: len(server.of_type("session.update")) == 2)
        audio_in = server.of_type("session.update")[-1]["session"]["audio"]["input"]
        assert audio_in["transcription"] is None  # null is how the API switches it off

    async def test_a_transcribed_turn_is_reported_with_its_speaker(self, wired):
        client, server, *_ = wired
        await _play(client, 1.0, SILENT, ROOM)
        await _turn(client, server, "item_1", far=SPEECH, near=ROOM)
        await server.emit({"type": "conversation.item.input_audio_transcription.completed",
                           "item_id": "item_1", "content_index": 0,
                           "transcript": " What does it cost per seat? "})
        await _wait_for(lambda: server.transcripts)
        text, speaker, spoken_at = server.transcripts[0]
        assert text == "What does it cost per seat?"
        assert speaker == "them"
        assert isinstance(spoken_at, float)

    async def test_transcripts_carry_when_they_were_spoken_not_when_they_arrived(self, wired):
        """Completion order across turns is not guaranteed by the API."""
        client, server, *_ = wired
        await _turn(client, server, "item_1", far=SPEECH, near=ROOM, seconds=0.5)
        await asyncio.sleep(0.05)
        await _turn(client, server, "item_2", far=SILENT, near=SPEECH, seconds=0.5)
        for item_id, words in (("item_2", "second"), ("item_1", "first")):
            await server.emit({"type": "conversation.item.input_audio_transcription.completed",
                               "item_id": item_id, "transcript": words})
        await _wait_for(lambda: len(server.transcripts) == 2)
        by_time = sorted(server.transcripts, key=lambda entry: entry[2])
        assert [entry[0] for entry in by_time] == ["first", "second"]

    async def test_an_empty_transcript_is_noise_and_is_dropped(self, wired):
        client, server, *_ = wired
        await _turn(client, server, "item_1", far=SPEECH, near=ROOM, seconds=0.5)
        await server.emit({"type": "conversation.item.input_audio_transcription.completed",
                           "item_id": "item_1", "transcript": "   "})
        await asyncio.sleep(0.1)
        assert server.transcripts == []

    async def test_words_for_a_turn_we_never_saw_are_kept_without_a_speaker(self, wired):
        client, server, *_ = wired
        await server.emit({"type": "conversation.item.input_audio_transcription.completed",
                           "item_id": "item_from_nowhere", "transcript": "orphaned words"})
        await _wait_for(lambda: server.transcripts)
        assert server.transcripts[0][:2] == ("orphaned words", None)

    async def test_a_transcription_failure_is_surfaced_once(self, wired):
        client, server, _, statuses, _ = wired
        for _ in range(3):
            await server.emit({"type": "conversation.item.input_audio_transcription.failed",
                               "item_id": "item_1", "error": {"message": "model overloaded"}})
        await _wait_for(lambda: any(s.get("state") == "warning" for s in statuses))
        await asyncio.sleep(0.1)
        warnings = [s for s in statuses if s.get("state") == "warning"]
        assert len(warnings) == 1 and "model overloaded" in warnings[0]["detail"]


class TestSettingsMapping:
    def test_the_store_defaults_build_a_complete_session(self):
        settings = SessionSettings.from_settings(DEFAULT_SETTINGS)
        assert settings.roles == roles.DEFAULT_KEYS
        assert settings.briefings == {"sales": ""}
        assert settings.session_payload()["model"] == DEFAULT_SETTINGS["model"]

    def test_a_partial_settings_dict_is_an_error_not_a_default(self):
        partial = {key: value for key, value in DEFAULT_SETTINGS.items() if key != "vad_threshold"}
        with pytest.raises(KeyError):
            SessionSettings.from_settings(partial)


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
