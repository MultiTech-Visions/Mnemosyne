"""Persistence: the three lists, settings, and survival across restarts."""

from __future__ import annotations

import pytest

from mnemosyne.store import DEFAULT_SETTINGS, KINDS, Store


async def add(store, kind, text, severity=None, detail=None, emoji=None):
    return await store.add_item(kind, text=text, detail=detail, severity=severity, emoji=emoji)


class TestItems:
    async def test_the_three_kinds_share_one_surface(self, store):
        for kind in KINDS:
            await add(store, kind, f"a {kind}")
        grouped = await store.all_items()
        assert {kind: len(items) for kind, items in grouped.items()} == {k: 1 for k in KINDS}

    async def test_unknown_kind_is_refused(self, store):
        with pytest.raises(ValueError):
            await add(store, "sandwich", "nope")

    async def test_items_come_back_oldest_first(self, store):
        for i in range(5):
            await add(store, "task", f"task {i}")
        assert [item["text"] for item in await store.list_items("task")] == [f"task {i}" for i in range(5)]

    async def test_limit_returns_the_most_recent_still_in_order(self, store):
        for i in range(10):
            await add(store, "thought", f"thought {i}")
        recent = await store.list_items("thought", limit=3)
        assert [item["text"] for item in recent] == ["thought 7", "thought 8", "thought 9"]

    async def test_remove_takes_one_item(self, store):
        first = await add(store, "task", "one")
        await add(store, "task", "two")
        assert await store.remove_item("task", first["id"]) is True
        assert [item["text"] for item in await store.list_items("task")] == ["two"]

    async def test_removing_a_missing_item_reports_false(self, store):
        assert await store.remove_item("task", 9999) is False

    async def test_remove_will_not_cross_kinds(self, store):
        task = await add(store, "task", "a task")
        assert await store.remove_item("topic", task["id"]) is False
        assert len(await store.list_items("task")) == 1

    async def test_clear_only_touches_one_list(self, store):
        await add(store, "task", "a task")
        await add(store, "topic", "a topic")
        assert await store.clear_items("task") == 1
        assert await store.list_items("task") == []
        assert len(await store.list_items("topic")) == 1


class TestEmotion:
    async def test_latest_emotion_replaces_the_previous_one(self, store):
        await store.set_emotion(primary_emotion="calm", intensity=0.2, emoji="😌", advice="ok")
        await store.set_emotion(primary_emotion="tense", intensity=0.8, emoji="😬", advice="breathe")
        emotion = await store.get_emotion()
        assert emotion["primary_emotion"] == "tense"
        assert emotion["intensity"] == 0.8

    async def test_no_emotion_yet_reads_as_none(self, store):
        assert await store.get_emotion() is None


class TestSettings:
    async def test_defaults_are_returned_when_nothing_is_stored(self, store):
        assert await store.get_settings() == DEFAULT_SETTINGS

    async def test_updates_merge_over_defaults(self, store):
        settings = await store.update_settings({"vad_threshold": 0.9})
        assert settings["vad_threshold"] == 0.9
        assert settings["model"] == DEFAULT_SETTINGS["model"]

    async def test_unknown_settings_are_refused(self, store):
        with pytest.raises(ValueError, match="unknown setting"):
            await store.update_settings({"nonsense": 1})

    async def test_types_survive_a_round_trip(self, store):
        await store.update_settings({"vad_silence_ms": 250, "session_context": "standup"})
        settings = await store.get_settings()
        assert settings["vad_silence_ms"] == 250
        assert isinstance(settings["vad_silence_ms"], int)
        assert settings["session_context"] == "standup"


class TestPersistence:
    async def test_everything_survives_a_restart(self, tmp_path):
        path = tmp_path / "restart.db"
        store = Store(path)
        await store.open()
        await add(store, "task", "Survive the restart", severity="high")
        await add(store, "topic", "Persistence", severity="medium")
        await add(store, "thought", "Where was I", emoji="💭")
        await store.set_emotion(primary_emotion="focused", intensity=0.6, emoji="🧐", advice="carry on")
        await store.update_settings({"vad_threshold": 0.75})
        await store.close()

        reopened = Store(path)
        await reopened.open()
        try:
            snapshot = await reopened.snapshot()
            assert snapshot["items"]["task"][0]["text"] == "Survive the restart"
            assert snapshot["items"]["topic"][0]["severity"] == "medium"
            assert snapshot["items"]["thought"][0]["emoji"] == "💭"
            assert snapshot["emotion"]["primary_emotion"] == "focused"
            assert snapshot["settings"]["vad_threshold"] == 0.75
        finally:
            await reopened.close()

    async def test_snapshot_has_every_kind_even_when_empty(self, store):
        snapshot = await store.snapshot()
        assert set(snapshot["items"]) == set(KINDS)
        assert snapshot["emotion"] is None
