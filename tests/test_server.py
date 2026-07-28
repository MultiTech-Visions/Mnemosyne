"""The localhost bridge: hydration, commands, exports, settings."""

from __future__ import annotations

import json

import pytest
from aiohttp.test_utils import TestClient, TestServer

from mnemosyne.server import UIServer


@pytest.fixture
async def ui(store, tmp_path, monkeypatch):
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    for key in ("SMTP_HOST", "SMTP_USER", "SMTP_PASSWORD", "SUMMARY_EMAIL_TO"):
        monkeypatch.delenv(key, raising=False)

    changed: list[dict] = []

    async def on_settings_changed(settings):
        changed.append(settings)

    server = UIServer(
        store,
        export_dir=tmp_path / "exports",
        env_path=tmp_path / ".env",
        on_settings_changed=on_settings_changed,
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


class TestSettings:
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
