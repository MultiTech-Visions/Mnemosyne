"""The localhost bridge: hydration, commands, exports, settings."""

from __future__ import annotations

import json

import pytest
from aiohttp.test_utils import TestClient, TestServer

from mnemosyne import debrief, roles
from mnemosyne.debrief import DebriefError
from mnemosyne.server import UIServer
from mnemosyne.store import KINDS


@pytest.fixture
async def ui(store, tmp_path, monkeypatch):
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    for key in ("SMTP_HOST", "SMTP_USER", "SMTP_PASSWORD", "SUMMARY_EMAIL_TO"):
        monkeypatch.delenv(key, raising=False)

    changed: list[dict] = []

    async def on_settings_changed(settings):
        changed.append(settings)

    async def on_session_reset():
        changed.append("session_reset")

    server = UIServer(
        store,
        export_dir=tmp_path / "exports",
        env_path=tmp_path / ".env",
        on_settings_changed=on_settings_changed,
        on_session_reset=on_session_reset,
        status_provider=lambda: {"model": "gpt-realtime-2.1", "tool_calls": 3},
    )
    client = TestClient(TestServer(server.app))
    await client.start_server()
    try:
        yield server, client, changed, tmp_path
    finally:
        await client.close()


async def _open_ws(client):
    ws = await client.ws_connect("/ws")
    hydrate = await ws.receive_json(timeout=5)
    assert hydrate["type"] == "hydrate"
    return ws, hydrate


class TestHydration:
    async def test_a_new_client_gets_the_whole_state(self, ui, store):
        server, client, *_ = ui
        await store.add_item("task", text="Existing task", detail=None, severity="high", emoji=None)
        ws, hydrate = await _open_ws(client)
        assert hydrate["items"]["task"][0]["text"] == "Existing task"
        assert hydrate["settings"]["model"]
        assert hydrate["status"]["tool_calls"] == 3
        assert hydrate["api_key_set"] is False
        assert hydrate["smtp_configured"] is False
        await ws.close()

    async def test_the_page_is_told_which_roles_exist(self, ui):
        server, client, *_ = ui
        ws, hydrate = await _open_ws(client)
        assert [role["key"] for role in hydrate["roles"]] == [role.key for role in roles.ROLES]
        assert all(role["setting"] in hydrate["settings"] for role in hydrate["roles"])
        assert hydrate["debrief_running"] is False
        await ws.close()

    async def test_sales_notes_are_hydrated_but_the_transcript_is_not(self, ui, store):
        server, client, *_ = ui
        await store.add_item("advice", text="Say this", detail="they said", severity=None, emoji=None,
                             data={"key_points": ["a", "b"], "signal": "goal"})
        await store.add_item("utterance", text="hello", detail=None, severity=None, emoji=None,
                             data={"speaker": "them"})
        ws, hydrate = await _open_ws(client)
        assert hydrate["items"]["advice"][0]["data"]["key_points"] == ["a", "b"]
        assert "utterance" not in hydrate["items"]
        await ws.close()

    async def test_state_is_also_available_over_http(self, ui):
        server, client, *_ = ui
        response = await client.get("/api/state")
        assert response.status == 200
        assert "settings" in await response.json()

    async def test_the_page_is_served(self, ui):
        server, client, *_ = ui
        response = await client.get("/")
        body = await response.text()
        assert response.status == 200
        assert "Mnemosyne" in body


class TestCommands:
    async def test_removing_an_item_deletes_it_and_tells_everyone(self, ui, store):
        server, client, *_ = ui
        item = await store.add_item("task", text="Delete me", detail=None, severity="low", emoji=None)
        ws, _ = await _open_ws(client)
        await ws.send_json({"type": "remove_item", "kind": "task", "id": item["id"]})
        message = await ws.receive_json(timeout=5)
        assert message == {"type": "item_removed", "kind": "task", "id": item["id"]}
        assert await store.list_items("task") == []
        await ws.close()

    async def test_clearing_a_list_reports_the_count(self, ui, store):
        server, client, *_ = ui
        for i in range(3):
            await store.add_item("topic", text=f"t{i}", detail=None, severity="low", emoji=None)
        ws, _ = await _open_ws(client)
        await ws.send_json({"type": "clear_list", "kind": "topic"})
        message = await ws.receive_json(timeout=5)
        assert message["type"] == "list_cleared" and message["removed"] == 3
        await ws.close()

    async def test_an_unknown_list_kind_is_an_error_not_a_crash(self, ui):
        server, client, *_ = ui
        ws, _ = await _open_ws(client)
        await ws.send_json({"type": "clear_list", "kind": "sandwich"})
        message = await ws.receive_json(timeout=5)
        assert message["type"] == "error"
        assert not ws.closed
        await ws.close()

    async def test_an_unknown_command_is_an_error_not_a_crash(self, ui):
        server, client, *_ = ui
        ws, _ = await _open_ws(client)
        await ws.send_json({"type": "launch_the_missiles"})
        message = await ws.receive_json(timeout=5)
        assert message["type"] == "error"
        await ws.close()

    async def test_broadcasts_reach_every_connected_client(self, ui):
        server, client, *_ = ui
        first, _ = await _open_ws(client)
        second, _ = await _open_ws(client)
        await server.broadcast({"type": "emotion", "emotion": {"primary_emotion": "calm"}})
        assert (await first.receive_json(timeout=5))["type"] == "emotion"
        assert (await second.receive_json(timeout=5))["type"] == "emotion"
        await first.close()
        await second.close()


class TestExport:
    async def _export(self, client, kinds):
        ws, _ = await _open_ws(client)
        await ws.send_json({"type": "export", "kinds": kinds, "send_email": False})
        message = await ws.receive_json(timeout=5)
        await ws.close()
        return message

    async def test_one_list_writes_a_file(self, ui, store):
        server, client, changed, tmp_path = ui
        await store.add_item("task", text="Write the summary", detail="from the meeting",
                             severity="high", emoji=None)
        message = await self._export(client, ["task"])
        assert message["type"] == "export_ready"
        assert message["sent_to"] is None
        body = (tmp_path / "exports").glob("*.html")
        html = next(body).read_text(encoding="utf-8")
        assert "Write the summary" in html and "HIGH" in html

    async def test_combined_covers_all_three_lists(self, ui, store):
        server, client, changed, tmp_path = ui
        await store.add_item("task", text="A task", detail=None, severity="low", emoji=None)
        await store.add_item("topic", text="A topic", detail=None, severity="high", emoji=None)
        await store.add_item("thought", text="A thought", detail=None, severity=None, emoji="💭")
        message = await self._export(client, ["task", "topic", "thought"])
        html = next((tmp_path / "exports").glob("*.html")).read_text(encoding="utf-8")
        assert all(text in html for text in ("A task", "A topic", "A thought"))
        assert message["title"] == "Mnemosyne — Session Summary"

    async def test_the_raw_export_includes_sales_notes(self, ui, store):
        server, client, changed, tmp_path = ui
        await store.add_item("advice", text="We take that off your plate.", detail="two days a month",
                             severity=None, emoji=None,
                             data={"key_points": ["Two days back", "No migration"], "signal": "pain_point"})
        await self._export(client, ["task", "topic", "advice", "thought"])
        html = next((tmp_path / "exports").glob("*.html")).read_text(encoding="utf-8")
        assert "We take that off your plate." in html and "<li>Two days back</li>" in html

    async def test_empty_lists_still_produce_a_readable_file(self, ui, tmp_path):
        server, client, changed, tmp_path = ui
        await self._export(client, ["task"])
        html = next((tmp_path / "exports").glob("*.html")).read_text(encoding="utf-8")
        assert "No tasks captured." in html

    async def test_export_without_smtp_reports_the_problem(self, ui, store):
        server, client, *_ = ui
        ws, _ = await _open_ws(client)
        await ws.send_json({"type": "export", "kinds": ["task"], "send_email": True})
        message = await ws.receive_json(timeout=5)
        assert message["type"] == "error" and "SMTP" in message["message"]
        await ws.close()


GOOD_DEBRIEF = {
    "headline": "Acme discovery call",
    "rundown": "Acme wants reconciliation automated. A quote is due Friday.",
    "key_points": ["Two days a month lost"],
    "follow_ups": [
        {"action": "Send the revised quote", "owner": "You", "importance": "high",
         "deadline": "Fri 25 Dec", "why": "Budget meeting on Monday"},
    ],
}


class TestDebrief:
    @pytest.fixture
    def model(self, monkeypatch):
        """Replaces the OpenAI call. Records what it was given."""
        calls: list[dict] = []
        outcome: dict = {"result": GOOD_DEBRIEF, "error": None}

        async def fake_generate(api_key, model, items, *, session_context):
            calls.append({"api_key": api_key, "model": model, "items": items,
                          "session_context": session_context})
            if outcome["error"] is not None:
                raise outcome["error"]
            return outcome["result"]

        monkeypatch.setattr(debrief, "generate", fake_generate)
        monkeypatch.setenv("OPENAI_API_KEY", "sk-from-env")
        return calls, outcome

    async def _run(self, client):
        ws, _ = await _open_ws(client)
        await ws.send_json({"type": "debrief", "send_email": False})
        started = await ws.receive_json(timeout=5)
        finished = await ws.receive_json(timeout=5)
        await ws.close()
        return started, finished

    async def test_it_sends_everything_once_and_returns_the_follow_ups(self, ui, store, model):
        server, client, changed, tmp_path = ui
        calls, _ = model
        await store.add_item("utterance", text="We need a quote by Friday.", detail=None,
                             severity=None, emoji=None, data={"speaker": "them"})
        await store.add_item("topic", text="Pricing", detail=None, severity="high", emoji=None)
        await store.update_settings({"session_context": "Acme discovery", "summary_model": "gpt-test"})

        started, finished = await self._run(client)

        assert started == {"type": "debrief_started"}
        assert finished["type"] == "debrief_ready"
        assert finished["debrief"] == GOOD_DEBRIEF
        assert finished["sent_to"] is None

        assert len(calls) == 1
        call = calls[0]
        assert call["api_key"] == "sk-from-env"
        assert call["model"] == "gpt-test"
        assert call["session_context"] == "Acme discovery"
        assert set(call["items"]) == set(KINDS)  # the transcript goes too
        assert call["items"]["utterance"][0]["text"] == "We need a quote by Friday."

    async def test_the_debrief_is_written_to_a_file(self, ui, store, model):
        server, client, changed, tmp_path = ui
        await store.add_item("utterance", text="Forty a seat works for us.", detail=None,
                             severity=None, emoji=None, data={"speaker": "them"})
        _, finished = await self._run(client)
        path = next((tmp_path / "exports").glob("mnemosyne-debrief-*.html"))
        assert str(path) == finished["path"]
        html = path.read_text(encoding="utf-8")
        assert "Acme discovery call" in html
        assert "Send the revised quote" in html and "<b>Who</b> You" in html and "<b>Due</b> Fri 25 Dec" in html
        assert "Forty a seat works for us." in html  # transcript, folded at the bottom

    async def test_a_model_failure_is_reported_and_nothing_is_written(self, ui, store, model):
        server, client, changed, tmp_path = ui
        _, outcome = model
        outcome["error"] = DebriefError("The model's answer was cut short (reason: max_output_tokens).")
        await store.add_item("topic", text="Pricing", detail=None, severity="high", emoji=None)
        started, finished = await self._run(client)
        assert finished["type"] == "debrief_failed"
        assert "cut short" in finished["message"]
        assert not (tmp_path / "exports").exists()

    async def test_an_unexpected_failure_is_also_reported_not_swallowed(self, ui, store, model):
        server, client, *_ = ui
        _, outcome = model
        outcome["error"] = RuntimeError("boom")
        _, finished = await self._run(client)
        assert finished["type"] == "debrief_failed" and "boom" in finished["message"]

    async def test_a_second_debrief_can_run_after_the_first(self, ui, store, model):
        server, client, *_ = ui
        calls, _ = model
        await self._run(client)
        await self._run(client)
        assert len(calls) == 2


class TestStop:
    @pytest.fixture
    async def stoppable(self, store, tmp_path):
        stops: list[str] = []
        server = UIServer(
            store, export_dir=tmp_path / "exports", env_path=tmp_path / ".env",
            on_stop=lambda: stops.append("stop"),
        )
        client = TestClient(TestServer(server.app))
        await client.start_server()
        try:
            yield client, stops
        finally:
            await client.close()

    async def test_stop_tells_every_open_page_then_ends_the_process(self, stoppable):
        client, stops = stoppable
        presser, _ = await _open_ws(client)
        bystander, _ = await _open_ws(client)
        await presser.send_json({"type": "stop"})
        assert (await presser.receive_json(timeout=5)) == {"type": "stopped"}
        assert (await bystander.receive_json(timeout=5)) == {"type": "stopped"}
        assert stops == ["stop"]

    async def test_a_server_that_cannot_stop_says_so(self, ui):
        _, client, _, _ = ui
        ws, _ = await _open_ws(client)
        await ws.send_json({"type": "stop"})
        message = await ws.receive_json(timeout=5)
        assert message["type"] == "error" and "without a way to stop" in message["message"]

    async def test_the_launcher_can_ask_who_is_on_the_port(self, ui):
        _, client, _, _ = ui
        response = await client.get("/api/health")
        assert response.status == 200
        payload = await response.json()
        assert payload["app"] == "mnemosyne" and payload["version"]


class TestNewSession:
    async def test_it_wipes_the_call_and_resets_the_listener(self, ui, store):
        server, client, changed, _ = ui
        for kind in KINDS:
            await store.add_item(kind, text=f"a {kind}", detail=None, severity=None, emoji=None,
                                 data={"speaker": "me", "key_points": ["a", "b"], "signal": "goal",
                                       "owner": None, "deadline": None})
        await store.set_emotion(primary_emotion="calm", intensity=0.3, emoji="😌", advice="ok")
        await store.update_settings({"sales_briefing": "We sell widgets."})

        ws, _ = await _open_ws(client)
        await ws.send_json({"type": "new_session"})
        message = await ws.receive_json(timeout=5)
        assert message == {"type": "session_reset", "removed": len(KINDS)}
        await ws.close()

        snapshot = await store.snapshot(KINDS)
        assert all(items == [] for items in snapshot["items"].values())
        assert snapshot["emotion"] is None
        assert snapshot["settings"]["sales_briefing"] == "We sell widgets."
        assert changed == ["session_reset"]  # the model's context is dropped too


class TestSettings:
    async def test_a_role_toggle_persists_and_reaches_the_session(self, ui, store):
        server, client, changed, _ = ui
        ws, _ = await _open_ws(client)
        await ws.send_json({"type": "update_settings", "settings": {"role_sales": False}})
        message = await ws.receive_json(timeout=5)
        assert message["settings"]["role_sales"] is False
        assert message["settings"]["role_topics"] is True  # the others are untouched
        assert changed[-1]["role_sales"] is False
        await ws.close()

    async def test_saving_settings_persists_and_notifies(self, ui, store):
        server, client, changed, _ = ui
        ws, _ = await _open_ws(client)
        await ws.send_json({"type": "update_settings", "settings": {"vad_threshold": 0.8}})
        message = await ws.receive_json(timeout=5)
        assert message["type"] == "settings"
        assert message["settings"]["vad_threshold"] == 0.8
        assert (await store.get_settings())["vad_threshold"] == 0.8
        assert changed[-1]["vad_threshold"] == 0.8
        await ws.close()

    async def test_the_api_key_goes_to_env_not_the_database(self, ui, store, monkeypatch):
        server, client, changed, tmp_path = ui
        ws, _ = await _open_ws(client)
        await ws.send_json({"type": "update_settings",
                            "settings": {"openai_api_key": "sk-secret-value"}})
        message = await ws.receive_json(timeout=5)
        assert message["api_key_set"] is True

        env_text = (tmp_path / ".env").read_text(encoding="utf-8")
        assert "OPENAI_API_KEY=sk-secret-value" in env_text
        assert "sk-secret-value" not in json.dumps(await store.get_settings())
        await ws.close()

    async def test_an_existing_key_line_is_replaced_not_appended(self, ui, tmp_path):
        server, client, changed, tmp_path = ui
        env = tmp_path / ".env"
        env.write_text("OPENAI_API_KEY=old\nSMTP_HOST=smtp.example.com\n", encoding="utf-8")
        ws, _ = await _open_ws(client)
        await ws.send_json({"type": "update_settings", "settings": {"openai_api_key": "new-key"}})
        await ws.receive_json(timeout=5)
        text = env.read_text(encoding="utf-8")
        assert text.count("OPENAI_API_KEY=") == 1
        assert "OPENAI_API_KEY=new-key" in text
        assert "SMTP_HOST=smtp.example.com" in text  # other entries survive
        await ws.close()

    async def test_an_unknown_setting_is_refused(self, ui):
        server, client, *_ = ui
        ws, _ = await _open_ws(client)
        await ws.send_json({"type": "update_settings", "settings": {"nonsense": 1}})
        message = await ws.receive_json(timeout=5)
        assert message["type"] == "error"
        await ws.close()

    async def test_a_blank_api_key_is_refused(self, ui):
        server, client, *_ = ui
        ws, _ = await _open_ws(client)
        await ws.send_json({"type": "update_settings", "settings": {"openai_api_key": "  "}})
        message = await ws.receive_json(timeout=5)
        assert message["type"] == "error"
        await ws.close()
