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


@pytest.fixture
async def app(tmp_path, monkeypatch):
    monkeypatch.setattr(main_module, "DB_PATH", tmp_path / "main.db")
    app = main_module.Mnemosyne(argparse.Namespace())
    await app.store.open()
    try:
        yield app
    finally:
        await app.store.close()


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
