"""Local HTTP + WebSocket bridge to the UI.

Serves public/ and pushes tool-call results to the page. This is the seam that
used to be a WebRTC data channel: the tool-call dispatch in app.js now hangs off
a localhost WebSocket instead, and the API key never leaves this process.

Bound to 127.0.0.1 only. There is no auth because there is nothing to
authenticate — single user, single machine, loopback interface.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
from pathlib import Path
from typing import Any, Awaitable, Callable

from aiohttp import WSMsgType, web

from . import DEFAULT_HOST, DEFAULT_PORT, __version__
from . import debrief as debrief_module
from . import roles as roles_module
from . import summary as summary_module
from .store import KINDS, Store

log = logging.getLogger(__name__)

PUBLIC_DIR = Path(__file__).parent / "public"


class UIServer:
    def __init__(
        self,
        store: Store,
        *,
        export_dir: Path,
        env_path: Path,
        host: str = DEFAULT_HOST,
        port: int = DEFAULT_PORT,
        on_settings_changed: Callable[[dict[str, Any]], Awaitable[None]] | None = None,
        on_session_reset: Callable[[], Awaitable[None]] | None = None,
        on_stop: Callable[[], None] | None = None,
        status_provider: Callable[[], dict[str, Any]] | None = None,
    ):
        self.store = store
        self.export_dir = export_dir
        self.env_path = env_path
        self.host = host
        self.port = port
        self._on_settings_changed = on_settings_changed
        self._on_session_reset = on_session_reset
        self._on_stop = on_stop
        self._status_provider = status_provider
        self._debrief_task: asyncio.Task | None = None

        self._clients: set[web.WebSocketResponse] = set()
        self._runner: web.AppRunner | None = None
        self.app = web.Application()
        self.app.router.add_get("/ws", self._ws_handler)
        self.app.router.add_get("/api/state", self._state_handler)
        self.app.router.add_get("/api/health", self._health_handler)
        self.app.router.add_get("/", self._index_handler)
        self.app.router.add_static("/", PUBLIC_DIR, show_index=False)

    # -- lifecycle -------------------------------------------------------

    async def start(self) -> str:
        self._runner = web.AppRunner(self.app, access_log=None)
        await self._runner.setup()
        site = web.TCPSite(self._runner, self.host, self.port)
        await site.start()
        url = f"http://{self.host}:{self.port}/"
        log.info("UI at %s", url)
        return url

    async def stop(self) -> None:
        if self._debrief_task is not None:
            self._debrief_task.cancel()
        for ws in list(self._clients):
            await ws.close()
        self._clients.clear()
        if self._runner is not None:
            await self._runner.cleanup()
            self._runner = None

    # -- outbound --------------------------------------------------------

    async def broadcast(self, message: dict[str, Any]) -> None:
        if not self._clients:
            return
        payload = json.dumps(message)
        dead = []
        for ws in list(self._clients):
            try:
                await ws.send_str(payload)
            except Exception:
                dead.append(ws)
        for ws in dead:
            self._clients.discard(ws)

    # -- handlers --------------------------------------------------------

    async def _index_handler(self, request: web.Request) -> web.FileResponse:
        return web.FileResponse(PUBLIC_DIR / "index.html")

    async def _snapshot(self) -> dict[str, Any]:
        snapshot = await self.store.snapshot()
        snapshot["status"] = self._status_provider() if self._status_provider else {}
        snapshot["roles"] = roles_module.describe()
        snapshot["debrief_running"] = self._debrief_running()
        snapshot["smtp_configured"] = summary_module.smtp_configured()
        snapshot["api_key_set"] = bool(os.environ.get("OPENAI_API_KEY"))
        return snapshot

    async def _state_handler(self, request: web.Request) -> web.Response:
        return web.json_response(await self._snapshot())

    async def _health_handler(self, request: web.Request) -> web.Response:
        """Who is on this port. The launcher asks before starting a second copy."""
        return web.json_response({"app": "mnemosyne", "version": __version__})

    async def _ws_handler(self, request: web.Request) -> web.WebSocketResponse:
        ws = web.WebSocketResponse(heartbeat=30)
        await ws.prepare(request)
        self._clients.add(ws)
        log.info("UI connected (%d client(s))", len(self._clients))
        try:
            await ws.send_str(json.dumps({"type": "hydrate", **await self._snapshot()}))
            async for msg in ws:
                if msg.type is not WSMsgType.TEXT:
                    continue
                try:
                    await self._handle_command(ws, json.loads(msg.data))
                except json.JSONDecodeError:
                    log.error("UI sent non-JSON: %r", msg.data[:200])
                except Exception as exc:
                    log.exception("UI command failed")
                    await ws.send_str(json.dumps({"type": "error", "message": str(exc)}))
        finally:
            self._clients.discard(ws)
            log.info("UI disconnected (%d client(s))", len(self._clients))
        return ws

    async def _handle_command(self, ws: web.WebSocketResponse, command: dict[str, Any]) -> None:
        kind = command.get("type")
        handler = self._COMMANDS.get(kind)
        if handler is None:
            log.warning("unknown UI command %r", kind)
            await ws.send_str(json.dumps({"type": "error", "message": f"unknown command {kind!r}"}))
            return
        await handler(self, ws, command)

    def _require_kind(self, command: dict[str, Any]) -> str:
        kind = command.get("kind")
        if kind not in KINDS:
            raise ValueError(f"unknown list kind {kind!r}")
        return kind

    async def _cmd_remove_item(self, ws, command: dict[str, Any]) -> None:
        kind = self._require_kind(command)
        item_id = command.get("id")
        if not isinstance(item_id, int):
            raise ValueError("id must be an integer")
        if await self.store.remove_item(kind, item_id):
            await self.broadcast({"type": "item_removed", "kind": kind, "id": item_id})

    async def _cmd_clear_list(self, ws, command: dict[str, Any]) -> None:
        kind = self._require_kind(command)
        removed = await self.store.clear_items(kind)
        await self.broadcast({"type": "list_cleared", "kind": kind, "removed": removed})

    async def _cmd_export(self, ws, command: dict[str, Any]) -> None:
        """One path for tasks-only, topics-only and combined. Sections differ."""
        kinds = command.get("kinds")
        if not isinstance(kinds, list) or not kinds or any(k not in KINDS for k in kinds):
            raise ValueError("kinds must be a non-empty list of known list kinds")
        send_email = bool(command.get("send_email"))

        snapshot = await self.store.snapshot(kinds)  # one trip: the lists and the emotion
        sections = summary_module.build_sections(kinds, snapshot["items"])
        titles = {
            ("task",): "Mnemosyne — Tasks",
            ("topic",): "Mnemosyne — Topics",
            ("thought",): "Mnemosyne — Train of Thought",
            ("advice",): "Mnemosyne — Sales Notes",
        }
        title = titles.get(tuple(kinds), "Mnemosyne — Session Summary")
        emotion = snapshot["emotion"] if len(kinds) > 1 else None

        body = summary_module.render_html(sections, title=title, emotion=emotion)
        path = summary_module.write_summary(self.export_dir, body, slug="-".join(kinds))
        result: dict[str, Any] = {"type": "export_ready", "path": str(path), "title": title, "sent_to": None}
        if send_email:
            result["sent_to"] = await asyncio.to_thread(summary_module.send_summary, title, body)
        await self.broadcast(result)

    # -- debrief ---------------------------------------------------------

    def _debrief_running(self) -> bool:
        return self._debrief_task is not None and not self._debrief_task.done()

    async def _cmd_debrief(self, ws, command: dict[str, Any]) -> None:
        """Start the after-the-call debrief.

        It runs as its own task: the model can take a minute, and this socket
        should keep answering pings and commands while it does. The outcome is
        broadcast as debrief_ready or debrief_failed.
        """
        if self._debrief_running():
            raise ValueError("A debrief is already being written.")
        send_email = bool(command.get("send_email"))
        self._debrief_task = asyncio.create_task(self._run_debrief(send_email), name="debrief")

    async def _run_debrief(self, send_email: bool) -> None:
        await self.broadcast({"type": "debrief_started"})
        try:
            # One trip to the database: every list, the transcript and settings.
            snapshot = await self.store.snapshot(KINDS)
            settings = snapshot["settings"]
            result = await debrief_module.generate(
                os.environ.get("OPENAI_API_KEY"),
                settings["summary_model"],
                snapshot["items"],
                session_context=settings["session_context"],
            )
            title = f"Debrief — {result['headline']}"
            sections = summary_module.debrief_sections(result, snapshot["items"])
            body = summary_module.render_html(sections, title=title, overview=result)
            path = summary_module.write_summary(self.export_dir, body, slug="debrief")
            sent_to = None
            if send_email:
                sent_to = await asyncio.to_thread(summary_module.send_summary, title, body)
        except asyncio.CancelledError:
            raise
        except debrief_module.DebriefError as exc:
            log.error("debrief failed: %s", exc)
            await self.broadcast({"type": "debrief_failed", "message": str(exc)})
            return
        except Exception as exc:
            log.exception("debrief failed unexpectedly")
            await self.broadcast({"type": "debrief_failed", "message": f"Debrief failed: {exc}"})
            return
        await self.broadcast({
            "type": "debrief_ready",
            "debrief": result,
            "title": title,
            "path": str(path),
            "sent_to": sent_to,
        })

    async def _cmd_new_session(self, ws, command: dict[str, Any]) -> None:
        """Wipe the last conversation and give the model a clean slate."""
        removed = await self.store.reset_session()
        if self._on_session_reset is not None:
            await self._on_session_reset()
        await self.broadcast({"type": "session_reset", "removed": removed})

    async def _cmd_stop(self, ws, command: dict[str, Any]) -> None:
        """The Stop button: every open page is told, then the process ends.

        The pages hear first so they can close themselves instead of sitting
        there trying to reconnect to a server that is gone on purpose.
        """
        if self._on_stop is None:
            raise RuntimeError("this server was started without a way to stop it")
        log.info("stop requested from the page")
        await self.broadcast({"type": "stopped"})
        self._on_stop()

    async def _cmd_update_settings(self, ws, command: dict[str, Any]) -> None:
        values = command.get("settings")
        if not isinstance(values, dict):
            raise ValueError("settings must be an object")
        api_key = values.pop("openai_api_key", None)
        if api_key is not None:
            if not isinstance(api_key, str) or not api_key.strip():
                raise ValueError("openai_api_key must be a non-empty string")
            self._write_api_key(api_key.strip())
        settings = await self.store.update_settings(values) if values else await self.store.get_settings()
        if self._on_settings_changed is not None:
            await self._on_settings_changed(settings)
        await self.broadcast({
            "type": "settings",
            "settings": settings,
            "api_key_set": bool(os.environ.get("OPENAI_API_KEY")),
        })

    def _write_api_key(self, api_key: str) -> None:
        """Persist to .env, not to SQLite, so there is one home for the key."""
        line = f"OPENAI_API_KEY={api_key}"
        if self.env_path.exists():
            text = self.env_path.read_text(encoding="utf-8")
            if re.search(r"^OPENAI_API_KEY=.*$", text, flags=re.MULTILINE):
                text = re.sub(r"^OPENAI_API_KEY=.*$", line, text, count=1, flags=re.MULTILINE)
            else:
                text = text.rstrip("\n") + f"\n{line}\n"
        else:
            text = f"{line}\n"
        self.env_path.write_text(text, encoding="utf-8")
        try:
            os.chmod(self.env_path, 0o600)
        except OSError:
            pass
        os.environ["OPENAI_API_KEY"] = api_key
        log.info("API key updated in %s", self.env_path)

    async def _cmd_restart_session(self, ws, command: dict[str, Any]) -> None:
        if self._on_settings_changed is not None:
            await self._on_settings_changed(await self.store.get_settings())

    async def _cmd_ping(self, ws, command: dict[str, Any]) -> None:
        await ws.send_str(json.dumps({
            "type": "status",
            **(self._status_provider() if self._status_provider else {}),
        }))

    _COMMANDS: dict[str, Callable[..., Awaitable[None]]] = {
        "remove_item": _cmd_remove_item,
        "clear_list": _cmd_clear_list,
        "export": _cmd_export,
        "debrief": _cmd_debrief,
        "new_session": _cmd_new_session,
        "stop": _cmd_stop,
        "update_settings": _cmd_update_settings,
        "restart_session": _cmd_restart_session,
        "ping": _cmd_ping,
    }
