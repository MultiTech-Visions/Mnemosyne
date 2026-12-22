"""The glue in main.py: frames to the client with their levels, transcripts to the store."""

from __future__ import annotations

import argparse
import asyncio

import pytest

from mnemosyne import main as main_module
from mnemosyne.audio import MixedFrame
from mnemosyne.realtime import SessionSettings


class FakeClient:
    session_id = "sess_main"

    def __init__(self, enabled=frozenset({"topics"})):
        self.settings = SessionSettings(roles=enabled)
        self.sent: list[tuple] = []
        self.restarts = 0

    async def send_audio(self, pcm, levels=None):
        self.sent.append((pcm, levels))

    def request_restart(self):
        self.restarts += 1


class FakeCapture:
    def __init__(self):
        self.frames: asyncio.Queue = asyncio.Queue()
        self.far_gain = self.near_gain = None
        self.stopped = False

    def stop(self):
        self.stopped = True

    def stats(self):
        return {}


@pytest.fixture
async def app(tmp_path, monkeypatch):
    monkeypatch.setattr(main_module, "DB_PATH", tmp_path / "main.db")
    app = main_module.Mnemosyne(argparse.Namespace(no_audio=False))
    await app.store.open()
    try:
        yield app
    finally:
        await app.store.close()


@pytest.fixture
def broadcasts(app, monkeypatch):
    """Everything the page would have been sent."""
    sent: list[dict] = []

    async def broadcast(message):
        sent.append(message)

    monkeypatch.setattr(app, "broadcast", broadcast)
    return sent


async def test_each_frame_reaches_the_model_with_its_per_source_levels(app):
    """Without the levels there are no speaker labels, so this hand-off matters."""
    app.capture, app.client = FakeCapture(), FakeClient()
    await app.capture.frames.put(MixedFrame(pcm=b"\x01\x00", far_level=0.12, near_level=0.006))
    pump = asyncio.create_task(app._pump_audio())
    try:
        async with asyncio.timeout(2):
            while not app.client.sent:
                await asyncio.sleep(0.01)
    finally:
        pump.cancel()
    assert app.client.sent == [(b"\x01\x00", (0.12, 0.006))]


async def test_a_transcribed_turn_is_stored_with_speaker_and_spoken_time(app):
    app.client = FakeClient()
    await app.on_transcript("What does it cost?", "them", 1234.5)
    item, = await app.store.list_items("utterance")
    assert item["text"] == "What does it cost?"
    assert item["data"] == {"speaker": "them"}
    assert item["created_at"] == 1234.5


async def test_an_unmeasured_speaker_is_stored_as_unknown_not_guessed(app):
    app.client = FakeClient()
    await app.on_transcript("mumble", None, 1.0)
    item, = await app.store.list_items("utterance")
    assert item["data"] == {"speaker": None}


async def test_tool_calls_are_gated_by_the_roles_switched_on_right_now(app):
    app.client = FakeClient(enabled=frozenset({"topics"}))
    accepted = await app.on_tool_call("add_topic", {"topic_text": "Pricing"}, "call_1")
    refused = await app.on_tool_call("add_task", {"task_text": "Send the quote"}, "call_2")
    assert accepted["ok"] is True
    assert refused["ok"] is False and "switched off" in refused["error"]
    assert await app.store.list_items("task") == []


async def test_a_new_session_restarts_the_listener_so_it_forgets_too(app):
    app.client = FakeClient()
    await app.on_session_reset()
    assert app.client.restarts == 1


class TestGains:
    async def test_saved_gains_reach_the_mixer(self, app):
        app.capture, app.client = FakeCapture(), FakeListener()
        settings = await app.store.update_settings({"far_gain": 0.5, "near_gain": 1.5})
        await app.on_settings_changed(settings)
        assert (app.capture.far_gain, app.capture.near_gain) == (0.5, 1.5)

    async def test_a_missing_gain_is_an_error_not_a_quiet_default(self, app):
        app.capture, app.client = FakeCapture(), FakeListener()
        settings = await app.store.get_settings()
        del settings["far_gain"]
        with pytest.raises(KeyError, match="far_gain"):
            await app.on_settings_changed(settings)


class FakeListener(FakeClient):
    """A realtime client as main.py builds and drives it."""
    connected = True

    def __init__(self, *args, **kwargs):
        super().__init__()
        self.started = False
        self.applied: list = []

    def start(self):
        self.started = True

    async def apply_settings(self, settings):
        self.applied.append(settings)

    def stats(self):
        return {"model": "gpt-realtime-2.1"}


class TestProblemsAreShown:
    """Running but not listening has to be readable in the page, not only in a console."""

    async def test_no_api_key_is_stated_and_listening_does_not_start(self, app, monkeypatch):
        monkeypatch.delenv("OPENAI_API_KEY", raising=False)
        app.start_listening(await app.store.get_settings())
        assert app.client is None
        status = app.status()
        assert status["state"] == "fatal"
        assert "no OpenAI API key" in status["detail"]

    async def test_saving_the_key_in_settings_starts_listening_without_a_restart(
            self, app, broadcasts, monkeypatch):
        monkeypatch.delenv("OPENAI_API_KEY", raising=False)
        settings = await app.store.get_settings()
        app.start_listening(settings)

        captures: list = []

        class Capture(FakeCapture):
            def __init__(self, loop, *, far_gain, near_gain, on_error):
                super().__init__()
                captures.append(self)

            def start(self):
                pass

        monkeypatch.setattr(main_module, "AudioCapture", Capture)
        monkeypatch.setattr(main_module, "RealtimeClient", FakeListener)
        monkeypatch.setenv("OPENAI_API_KEY", "sk-test")  # what saving the key in Settings does
        try:
            await app.on_settings_changed(settings)
            assert app.client.started is True
            assert app.problem is None
            assert broadcasts[-1]["type"] == "status" and broadcasts[-1]["state"] == "connected"
        finally:
            app._pump.cancel()

    async def test_audio_that_cannot_start_is_stated(self, app, monkeypatch):
        class NoAudio:
            def __init__(self, *args, **kwargs):
                raise main_module.AudioUnavailable("No loopback endpoint found.")

        monkeypatch.setattr(main_module, "AudioCapture", NoAudio)
        monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
        app.start_listening(await app.store.get_settings())
        assert app.client is None
        assert app.status()["detail"] == "Not listening: No loopback endpoint found."

    async def test_ui_only_mode_is_a_choice_not_a_problem(self, app, monkeypatch):
        monkeypatch.delenv("OPENAI_API_KEY", raising=False)
        app.args.no_audio = True
        app.start_listening(await app.store.get_settings())
        assert app.problem is None and "state" not in app.status()

    async def test_an_api_error_is_not_repainted_as_connected(self, app, broadcasts):
        app.client = FakeListener()
        await app.on_status({"state": "error", "detail": "Incorrect API key provided."})
        (message,) = broadcasts
        assert message["state"] == "error"
        assert message["detail"] == "Incorrect API key provided."
        assert message["model"] == "gpt-realtime-2.1"  # the counters still ride along

    async def test_a_capture_failure_stays_on_screen_after_the_next_status(self, app, broadcasts):
        app.capture, app.client = FakeCapture(), FakeListener()
        app.on_audio_error(OSError("device went away"))
        await asyncio.sleep(0)
        assert app.capture.stopped is True
        assert broadcasts[-1]["state"] == "fatal"
        assert "device went away" in broadcasts[-1]["detail"]
        # The realtime socket is still up and says so; the problem must not vanish.
        await app.on_status({"state": "connected"})
        assert broadcasts[-1]["state"] == "fatal"

    async def test_a_pump_that_dies_is_reported_not_left_silent(self, app, broadcasts):
        class BrokenClient(FakeListener):
            async def send_audio(self, pcm, levels=None):
                raise RuntimeError("socket is gone")

        app.capture, app.client = FakeCapture(), BrokenClient()
        await app.capture.frames.put(MixedFrame(pcm=b"\x01\x00", far_level=0.1, near_level=0.0))
        pump = asyncio.create_task(app._pump_audio())
        pump.add_done_callback(app._on_pump_done)
        async with asyncio.timeout(2):
            while app.problem is None:
                await asyncio.sleep(0.01)
        assert "socket is gone" in app.problem
