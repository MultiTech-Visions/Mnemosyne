"""Persistence: the three lists, settings, and survival across restarts."""

from __future__ import annotations

import pytest

import sqlite3

from mnemosyne import roles
from mnemosyne.store import DEFAULT_SETTINGS, KINDS, SNAPSHOT_KINDS, Store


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

    async def test_clear_takes_several_kinds_in_one_go(self, store):
        for kind in ("task", "topic", "advice"):
            await add(store, kind, f"a {kind}")
        assert await store.clear_items("task", "advice") == 2
        grouped = await store.all_items()
        assert [kind for kind, items in grouped.items() if items] == ["topic"]

    async def test_clear_refuses_an_unknown_kind_and_deletes_nothing(self, store):
        await add(store, "task", "a task")
        with pytest.raises(ValueError):
            await store.clear_items("task", "sandwich")
        assert len(await store.list_items("task")) == 1

    async def test_all_items_can_be_narrowed_to_some_kinds(self, store):
        for kind in KINDS:
            await add(store, kind, f"a {kind}")
        grouped = await store.all_items(["task", "utterance"])
        assert set(grouped) == {"task", "utterance"}


class TestItemData:
    async def test_data_round_trips_as_structure(self, store):
        data = {"key_points": ["Two days back", "No migration"], "signal": "pain_point"}
        added = await store.add_item("advice", text="say", detail="heard", severity=None,
                                     emoji=None, data=data)
        assert added["data"] == data
        item, = await store.list_items("advice")
        assert item["data"] == data

    async def test_no_data_reads_back_as_none(self, store):
        await add(store, "topic", "plain")
        item, = await store.list_items("topic")
        assert item["data"] is None

    async def test_an_item_can_be_stamped_with_when_it_happened(self, store):
        await store.add_item("utterance", text="second", detail=None, severity=None, emoji=None,
                             data={"speaker": "me"}, created_at=2000.0)
        await store.add_item("utterance", text="first", detail=None, severity=None, emoji=None,
                             data={"speaker": "them"}, created_at=1000.0)
        # Transcripts can arrive out of order; they read back in spoken order.
        assert [item["text"] for item in await store.list_items("utterance")] == ["first", "second"]


class TestReset:
    async def test_a_new_session_clears_items_and_emotion_but_keeps_settings(self, store):
        for kind in KINDS:
            await add(store, kind, f"a {kind}")
        await store.set_emotion(primary_emotion="calm", intensity=0.2, emoji="😌", advice="ok")
        await store.update_settings({"sales_briefing": "We sell widgets."})

        assert await store.reset_session() == len(KINDS)

        snapshot = await store.snapshot(KINDS)
        assert all(items == [] for items in snapshot["items"].values())
        assert snapshot["emotion"] is None
        assert snapshot["settings"]["sales_briefing"] == "We sell widgets."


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

    async def test_every_role_has_a_flag_and_its_briefing_in_settings(self, store):
        settings = await store.get_settings()
        for role in roles.ROLES:
            assert settings[role.setting] is role.default
            if role.briefing_setting:
                assert settings[role.briefing_setting] == ""

    async def test_a_role_flag_round_trips_as_a_boolean(self, store):
        settings = await store.update_settings({"role_sales": False})
        assert settings["role_sales"] is False
        assert "sales" not in roles.enabled_from(await store.get_settings())

    async def test_updates_merge_over_defaults(self, store):
        settings = await store.update_settings({"vad_threshold": 0.9})
        assert settings["vad_threshold"] == 0.9
        assert settings["model"] == DEFAULT_SETTINGS["model"]

    async def test_unknown_settings_are_refused(self, store):
        with pytest.raises(ValueError, match="unknown setting"):
            await store.update_settings({"nonsense": 1})

    @pytest.mark.parametrize("values", [
        {"role_sales": "yes"}, {"role_sales": 1}, {"vad_threshold": "0.5"},
        {"vad_silence_ms": True}, {"sales_briefing": None}, {"summary_model": 7},
    ])
    async def test_a_wrong_typed_value_is_refused_before_it_is_stored(self, store, values):
        with pytest.raises(ValueError, match="must be"):
            await store.update_settings(values)
        assert await store.get_settings() == DEFAULT_SETTINGS

    async def test_a_whole_number_is_fine_where_a_fraction_is_expected(self, store):
        assert (await store.update_settings({"vad_threshold": 1}))["vad_threshold"] == 1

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

    async def test_snapshot_has_every_kind_the_page_draws_even_when_empty(self, store):
        snapshot = await store.snapshot()
        assert set(snapshot["items"]) == set(SNAPSHOT_KINDS)
        assert snapshot["emotion"] is None

    async def test_the_transcript_stays_out_of_the_page_snapshot(self, store):
        await store.add_item("utterance", text="hello", detail=None, severity=None, emoji=None,
                             data={"speaker": "them"})
        assert "utterance" not in (await store.snapshot())["items"]
        assert len((await store.snapshot(KINDS))["items"]["utterance"]) == 1

    async def test_a_database_from_before_the_data_column_is_upgraded_in_place(self, tmp_path):
        path = tmp_path / "old.db"
        old = sqlite3.connect(path)
        old.executescript("""
            CREATE TABLE items (
                id INTEGER PRIMARY KEY AUTOINCREMENT, kind TEXT NOT NULL, created_at REAL NOT NULL,
                text TEXT NOT NULL, detail TEXT, severity TEXT, emoji TEXT, session_id TEXT
            );
            INSERT INTO items (kind, created_at, text, severity) VALUES ('task', 1.0, 'Old task', 'high');
        """)
        old.commit()
        old.close()

        store = Store(path)
        await store.open()
        try:
            item, = await store.list_items("task")
            assert item["text"] == "Old task" and item["data"] is None
            await store.add_item("task", text="New task", detail=None, severity="low", emoji=None,
                                 data={"owner": "me", "deadline": None})
            assert (await store.list_items("task"))[-1]["data"]["owner"] == "me"
        finally:
            await store.close()
