"""Entrypoint: starts capture, the realtime client and the local server.

Normally started by double-clicking "Start Mnemosyne.bat" (see launcher.py),
and ended with the Stop button in the page. By hand:

    python -m mnemosyne.main              # serve the UI, open it in a browser
    python -m mnemosyne.main --window     # native window shell (pywebview)
    python -m mnemosyne.main --no-audio   # UI only, no capture (useful off-Windows)
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import hashlib
import logging
import os
import platform
import signal
import sys
import uuid
import webbrowser
from pathlib import Path
from typing import Any

from . import tools as tools_module
from .audio import AudioCapture, AudioUnavailable
from .realtime import RealtimeClient, SessionSettings
from .server import DEFAULT_HOST, DEFAULT_PORT, UIServer
from .store import Store
from .tools import ToolContext

log = logging.getLogger("mnemosyne")

PACKAGE_DIR = Path(__file__).parent
ENV_PATH = PACKAGE_DIR / ".env"
DB_PATH = PACKAGE_DIR / "mnemosyne.db"
EXPORT_DIR = PACKAGE_DIR.parent / "exports"

# Shown in the page for as long as Mnemosyne is running but cannot listen.
NO_KEY = (
    "Not listening yet: there is no OpenAI API key. "
    "Open Settings (the gear, top right), paste your key and save."
)
RESTART_HINT = "Press Stop, then start Mnemosyne again."


def load_env(path: Path) -> None:
    """Read .env into the environment. Values already set win."""
    try:
        from dotenv import load_dotenv
    except ImportError:
        if path.exists():  # minimal fallback so a missing dep is not fatal
            for line in path.read_text(encoding="utf-8").splitlines():
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                key, _, value = line.partition("=")
                os.environ.setdefault(key.strip(), value.strip().strip("'\""))
        return
    load_dotenv(path, override=False)


def safety_identifier() -> str:
    """Stable, privacy-preserving machine id for OpenAI-Safety-Identifier."""
    seed = f"{platform.node()}:{uuid.getnode()}"
    return hashlib.sha256(seed.encode()).hexdigest()[:32]


class Mnemosyne:
    def __init__(self, args: argparse.Namespace):
        self.args = args
        self.store = Store(DB_PATH)
        self.server: UIServer | None = None
        self.capture: AudioCapture | None = None
        self.client: RealtimeClient | None = None
        self._pump: asyncio.Task | None = None
        self._stopping = asyncio.Event()
        # Why it is running but not listening, in words for the page. None
        # while all is well. The page shows it until it is cleared.
        self.problem: str | None = None

    # -- status ----------------------------------------------------------

    def status(self, event: dict[str, Any] | None = None) -> dict[str, Any]:
        """Counters and connection state for the page.

        `event` is something the realtime client has just reported. Its state
        wins over the steady one, so an error is not repainted as "connected".
        A standing problem wins over both: nothing else matters until it is
        fixed.
        """
        status: dict[str, Any] = {"audio": bool(self.capture)}
        if self.client is not None:
            status.update(self.client.stats())
            status["state"] = "connected" if self.client.connected else "connecting"
        if self.capture is not None:
            status["audio_stats"] = self.capture.stats()
        if event is not None:
            status.update(event)
        if self.problem is not None:
            status["state"] = "fatal"
            status["detail"] = self.problem
        return status

    async def broadcast(self, message: dict[str, Any]) -> None:
        if self.server is not None:
            await self.server.broadcast(message)

    async def on_status(self, payload: dict[str, Any]) -> None:
        await self.broadcast({"type": "status", **self.status(payload)})

    # -- tool calls ------------------------------------------------------

    async def on_tool_call(self, name: str, payload: dict[str, Any], call_id: str) -> dict[str, Any]:
        if self.client is None:
            raise RuntimeError("a tool call arrived with no realtime client running")
        ctx = ToolContext(
            store=self.store,
            broadcast=self.broadcast,
            session_id=self.client.session_id,
            roles=self.client.settings.roles,
        )
        log.info("tool %s %s", name, payload if name != "continue_waiting" else "")
        return await tools_module.dispatch(name, payload, ctx)

    async def on_transcript(self, text: str, speaker: str | None, spoken_at: float) -> None:
        """One transcribed turn. Kept for the debrief; the page does not show it."""
        await self.store.add_item(
            "utterance", text=text, detail=None, severity=None, emoji=None,
            session_id=self.client.session_id if self.client else None,
            data={"speaker": speaker}, created_at=spoken_at,
        )

    async def on_session_reset(self) -> None:
        """New conversation: the model must forget the last one too."""
        if self.client is not None:
            self.client.request_restart()

    # -- settings --------------------------------------------------------

    async def on_settings_changed(self, settings: dict[str, Any]) -> None:
        if self.client is None:
            # Not listening yet. Saving settings is how a missing key arrives,
            # so this is the moment to try again.
            self.start_listening(settings)
            await self.broadcast({"type": "status", **self.status()})
        else:
            await self.client.apply_settings(SessionSettings.from_settings(settings))
        if self.capture is not None:
            self.capture.far_gain = float(settings["far_gain"])
            self.capture.near_gain = float(settings["near_gain"])

    # -- audio -----------------------------------------------------------

    def start_listening(self, settings: dict[str, Any]) -> None:
        """Open capture and the realtime session, or record why that cannot happen.

        Called at startup and again whenever settings are saved while nothing
        is listening, so pasting the API key into Settings is enough to begin.
        """
        if self.args.no_audio:
            return
        api_key = os.environ.get("OPENAI_API_KEY", "").strip()
        if not api_key:
            self.problem = NO_KEY
            log.warning("%s (Or put it in %s.)", NO_KEY, ENV_PATH)
            return
        try:
            capture = AudioCapture(
                asyncio.get_running_loop(),
                far_gain=float(settings["far_gain"]),
                near_gain=float(settings["near_gain"]),
                on_error=self.on_audio_error,
            )
            capture.start()
        except AudioUnavailable as exc:
            self.problem = f"Not listening: {exc}"
            log.error("%s", self.problem)
            return

        self.problem = None
        self.capture = capture
        self.client = RealtimeClient(
            api_key,
            SessionSettings.from_settings(settings),
            on_tool_call=self.on_tool_call,
            on_status=self.on_status,
            on_transcript=self.on_transcript,
            safety_identifier=safety_identifier(),
        )
        self.client.start()
        self._pump = asyncio.create_task(self._pump_audio(), name="audio-pump")
        self._pump.add_done_callback(self._on_pump_done)

    def on_audio_error(self, exc: Exception) -> None:
        """Capture broke. Stop it cleanly and say so — never silently re-pick a device."""
        log.error("audio capture stopped: %s", exc)
        if self.capture is not None:
            self.capture.stop()
        self.problem = f"Listening stopped: audio capture failed ({exc}). {RESTART_HINT}"
        asyncio.create_task(self.broadcast({"type": "status", **self.status()}))

    def _on_pump_done(self, task: asyncio.Task) -> None:
        """The pump only ends by being cancelled. Anything else is a fault to show."""
        if task.cancelled():
            return
        exc = task.exception()
        if exc is not None:
            self.on_audio_error(exc)

    async def _pump_audio(self) -> None:
        assert self.capture is not None and self.client is not None
        while not self._stopping.is_set():
            frame = await self.capture.frames.get()
            await self.client.send_audio(frame.pcm, (frame.far_level, frame.near_level))

    # -- lifecycle -------------------------------------------------------

    async def run(self) -> int:
        load_env(ENV_PATH)
        await self.store.open()
        settings = await self.store.get_settings()

        self.server = UIServer(
            self.store,
            export_dir=EXPORT_DIR,
            env_path=ENV_PATH,
            host=self.args.host,
            port=self.args.port,
            on_settings_changed=self.on_settings_changed,
            on_session_reset=self.on_session_reset,
            on_stop=self.request_stop,
            status_provider=self.status,
        )
        url = await self.server.start()
        self.start_listening(settings)

        if self.args.open_browser:
            webbrowser.open(url)

        print(
            f"\n  Mnemosyne is running.  {url}\n"
            "  To end it, press Stop in the page. Leave this window open until then.\n"
        )
        await self._stopping.wait()
        return 0

    def request_stop(self) -> None:
        self._stopping.set()

    async def shutdown(self) -> None:
        self._stopping.set()
        if self._pump is not None and not self._pump.done():
            self._pump.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._pump
        if self.client is not None:
            await self.client.stop()
        if self.capture is not None:
            self.capture.stop()
        if self.server is not None:
            await self.server.stop()
        await self.store.close()
        log.info("stopped")


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="mnemosyne", description=__doc__)
    parser.add_argument("--host", default=DEFAULT_HOST)
    parser.add_argument("--port", type=int, default=DEFAULT_PORT)
    parser.add_argument("--window", action="store_true", help="native window shell via pywebview")
    parser.add_argument("--no-audio", action="store_true", help="serve the UI without capturing")
    parser.add_argument("--no-browser", dest="open_browser", action="store_false",
                        help="do not open a browser on start")
    parser.add_argument("-v", "--verbose", action="store_true")
    parser.set_defaults(open_browser=True)
    return parser.parse_args(argv)


async def _run(args: argparse.Namespace, on_ready=None) -> int:
    app = Mnemosyne(args)
    if on_ready is not None:
        on_ready(app)
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        with contextlib.suppress(NotImplementedError):  # Windows lacks add_signal_handler
            loop.add_signal_handler(sig, app.request_stop)
    try:
        return await app.run()
    except KeyboardInterrupt:
        return 0
    finally:
        await app.shutdown()


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
        datefmt="%H:%M:%S",
    )

    if args.window:
        return _run_windowed(args)
    try:
        return asyncio.run(_run(args))
    except KeyboardInterrupt:
        return 0


def _run_windowed(args: argparse.Namespace) -> int:
    """pywebview shell. Cosmetic — it wraps the same local page.

    webview.start() must own the main thread, so the event loop moves to a
    background thread.
    """
    try:
        import webview
    except ImportError:
        log.error("pywebview is not installed; run without --window or pip install pywebview")
        return 1

    import threading

    args.open_browser = False
    loop = asyncio.new_event_loop()
    result: list[int] = []
    app_ref: list[Mnemosyne] = []
    started = threading.Event()

    def on_ready(app: Mnemosyne) -> None:
        app_ref.append(app)
        started.set()

    def runner() -> None:
        asyncio.set_event_loop(loop)
        try:
            result.append(loop.run_until_complete(_run(args, on_ready)))
        finally:
            started.set()
            loop.close()

    thread = threading.Thread(target=runner, name="mnemosyne-loop", daemon=True)
    thread.start()
    started.wait(timeout=10)

    webview.create_window("Mnemosyne", f"http://{args.host}:{args.port}/", width=1100, height=760)
    webview.start()

    # Ask the loop to unwind through shutdown() rather than killing it outright.
    if app_ref:
        loop.call_soon_threadsafe(app_ref[0].request_stop)
    thread.join(timeout=10)
    return result[0] if result else 0


if __name__ == "__main__":
    sys.exit(main())
