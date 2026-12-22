"""The double-click path: set up, start, update — and never fail quietly."""

from __future__ import annotations

import asyncio
import subprocess
import sys

import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

from mnemosyne import launcher
from mnemosyne.launcher import LauncherError
from mnemosyne.server import UIServer


@pytest.fixture
def folder(tmp_path, monkeypatch):
    """A stand-in for the Mnemosyne folder, with nothing installed yet."""
    monkeypatch.setattr(launcher, "ROOT", tmp_path)
    monkeypatch.setattr(launcher, "VENV", tmp_path / ".venv")
    monkeypatch.setattr(launcher, "REQUIREMENTS", tmp_path / "requirements.txt")
    monkeypatch.setattr(launcher, "STAMP", tmp_path / ".venv" / "installed-requirements.sha256")
    (tmp_path / "requirements.txt").write_text("aiohttp>=3.9\n")
    (tmp_path / ".venv").mkdir()
    return tmp_path


@pytest.fixture
def commands(monkeypatch):
    """Record what would have been run, and let a test choose the exit code."""
    seen: list[list[str]] = []
    outcome = {"code": 0}

    def call(command, **kwargs):
        seen.append([str(part) for part in command])
        return outcome["code"]

    monkeypatch.setattr(launcher.subprocess, "call", call)
    return seen, outcome


class TestInstalling:
    def test_the_first_start_installs_the_requirements(self, folder, commands):
        seen, _ = commands
        launcher.install_requirements(always=False)
        (command,) = seen
        assert command[1:4] == ["-m", "pip", "install"]
        assert command[-2:] == ["-r", str(folder / "requirements.txt")]
        assert command[0] == str(launcher.venv_python()), "it must install into .venv, not the system"

    def test_a_normal_start_does_not_wait_on_pip(self, folder, commands):
        seen, _ = commands
        launcher.install_requirements(always=False)
        launcher.install_requirements(always=False)
        assert len(seen) == 1

    def test_changed_requirements_are_installed_on_the_next_start(self, folder, commands):
        seen, _ = commands
        launcher.install_requirements(always=False)
        (folder / "requirements.txt").write_text("aiohttp>=3.9\nnumpy>=1.26\n")
        launcher.install_requirements(always=False)
        assert len(seen) == 2

    def test_an_update_always_reinstalls(self, folder, commands):
        seen, _ = commands
        launcher.install_requirements(always=False)
        launcher.install_requirements(always=True)
        assert len(seen) == 2

    def test_a_failed_install_is_reported_and_retried_next_time(self, folder, commands):
        seen, outcome = commands
        outcome["code"] = 1
        with pytest.raises(LauncherError, match="Installing the required packages failed"):
            launcher.install_requirements(always=False)
        assert not launcher.STAMP.exists(), "a failed install must not be remembered as done"

        outcome["code"] = 0
        launcher.install_requirements(always=False)
        assert len(seen) == 2

    def test_a_missing_environment_is_created_with_the_python_that_is_running(self, folder, commands):
        seen, _ = commands
        launcher.ensure_venv()
        (command,) = seen  # venv_works() found no python in .venv, so it never ran one
        assert command[:3] == [sys.executable, "-m", "venv"]
        assert command[-1] == str(folder / ".venv")

    def test_a_python_that_is_too_old_is_named_not_tripped_over(self, monkeypatch):
        monkeypatch.setattr(launcher, "MIN_PYTHON", (99, 0))
        with pytest.raises(LauncherError, match="needs Python 99.0 or newer"):
            launcher.check_python()


class TestAlreadyRunning:
    @pytest.fixture
    async def serve(self, monkeypatch):
        """Put something on a port and point the launcher at it."""
        servers: list[TestServer] = []

        async def start(app: web.Application) -> None:
            server = TestServer(app)
            await server.start_server()
            servers.append(server)
            monkeypatch.setattr(launcher, "URL", str(server.make_url("/")))

        yield start
        for server in servers:
            await server.close()

    async def test_a_running_mnemosyne_is_recognised(self, serve, store, tmp_path):
        ui = UIServer(store, export_dir=tmp_path, env_path=tmp_path / ".env")
        await serve(ui.app)
        assert await asyncio.to_thread(launcher.running) is True

    async def test_nothing_on_the_port_means_not_running(self, monkeypatch, unused_tcp_port):
        monkeypatch.setattr(launcher, "URL", f"http://127.0.0.1:{unused_tcp_port}/")
        assert await asyncio.to_thread(launcher.running) is False

    async def test_another_program_on_the_port_is_explained(self, serve):
        await serve(web.Application())  # answers 404 to everything
        with pytest.raises(LauncherError, match="being used by another program"):
            await asyncio.to_thread(launcher.running)

    async def test_a_lookalike_answer_is_not_mistaken_for_mnemosyne(self, serve):
        async def health(request):
            return web.json_response({"app": "something-else"})

        app = web.Application()
        app.router.add_get("/api/health", health)
        await serve(app)
        with pytest.raises(LauncherError, match="being used by another program"):
            await asyncio.to_thread(launcher.running)


class FakeProcess:
    def __init__(self, code):
        self.code = code

    def wait(self):
        return self.code


class TestStart:
    @pytest.fixture
    def ready(self, monkeypatch):
        """Nothing running, environment already prepared."""
        monkeypatch.setattr(launcher, "running", lambda: False)
        monkeypatch.setattr(launcher, "prepare", lambda **kwargs: None)

    def test_a_second_double_click_opens_the_page_instead_of_a_second_copy(self, monkeypatch):
        opened: list[str] = []
        monkeypatch.setattr(launcher, "running", lambda: True)
        monkeypatch.setattr(launcher.webbrowser, "open", opened.append)
        monkeypatch.setattr(launcher.subprocess, "Popen", lambda *a, **k: pytest.fail("started a second copy"))
        assert launcher.start() == 0
        assert opened == [launcher.URL]

    def test_it_runs_the_app_with_the_environments_python(self, ready, folder, monkeypatch):
        started: list[list[str]] = []

        def popen(command, **kwargs):
            started.append(command)
            return FakeProcess(0)

        monkeypatch.setattr(launcher.subprocess, "Popen", popen)
        assert launcher.start() == 0
        assert started == [[str(launcher.venv_python()), "-m", "mnemosyne.main"]]

    def test_stopping_from_the_page_is_a_clean_exit(self, ready, monkeypatch):
        monkeypatch.setattr(launcher.subprocess, "Popen", lambda *a, **k: FakeProcess(0))
        assert launcher.main(["start"]) == 0

    def test_a_crash_keeps_the_window_open(self, ready, monkeypatch, capsys):
        """Non-zero is what tells launch.bat to wait for a key press."""
        monkeypatch.setattr(launcher.subprocess, "Popen", lambda *a, **k: FakeProcess(3))
        assert launcher.main(["start"]) == 1
        assert "PROBLEM: Mnemosyne ended because of a problem (exit code 3)" in capsys.readouterr().out

    def test_a_bug_in_the_launcher_is_not_swallowed(self, monkeypatch):
        def broken():
            raise ZeroDivisionError("a bug")

        monkeypatch.setitem(launcher.ACTIONS, "start", broken)
        with pytest.raises(ZeroDivisionError):
            launcher.main(["start"])


def _git(cwd, *args):
    subprocess.run(
        ["git", "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
         "-c", "commit.gpgsign=false", *args],
        cwd=cwd, check=True, capture_output=True,
    )


class TestUpdate:
    @pytest.fixture
    def checkout(self, tmp_path, monkeypatch):
        """A published repository and this machine's clone of it."""
        origin = tmp_path / "origin"
        origin.mkdir()
        _git(origin, "init", "--initial-branch=main")
        (origin / "requirements.txt").write_text("aiohttp>=3.9\n")
        _git(origin, "add", ".")
        _git(origin, "commit", "-m", "first version")

        clone = tmp_path / "clone"
        _git(tmp_path, "clone", str(origin), str(clone))

        monkeypatch.setattr(launcher, "ROOT", clone)
        monkeypatch.setattr(launcher, "running", lambda: False)
        prepared: list[dict] = []
        monkeypatch.setattr(launcher, "prepare", lambda **kwargs: prepared.append(kwargs))
        return origin, clone, prepared

    def test_it_pulls_what_was_published_and_reinstalls(self, checkout, capfd):
        origin, clone, prepared = checkout
        (origin / "new_feature.py").write_text("print('new')\n")
        _git(origin, "add", ".")
        _git(origin, "commit", "-m", "Add the new feature")

        assert launcher.update() == 0
        assert (clone / "new_feature.py").exists()
        assert prepared == [{"always_install": True}]
        out = capfd.readouterr().out
        assert "Updated. What changed:" in out
        assert "Add the new feature" in out

    def test_nothing_new_says_so(self, checkout, capfd):
        _, _, prepared = checkout
        assert launcher.update() == 0
        assert "already the newest version" in capfd.readouterr().out
        assert prepared == [{"always_install": True}], "an update is also the repair path"

    def test_local_edits_that_block_the_pull_are_reported_not_overwritten(self, checkout):
        origin, clone, prepared = checkout
        (origin / "requirements.txt").write_text("aiohttp>=3.10\n")
        _git(origin, "commit", "-am", "Raise aiohttp")
        (clone / "requirements.txt").write_text("my own edit\n")

        with pytest.raises(LauncherError, match="Getting the newest version failed"):
            launcher.update()
        assert (clone / "requirements.txt").read_text() == "my own edit\n"
        assert prepared == [], "nothing is installed from a half-finished update"

    def test_it_refuses_while_mnemosyne_is_running(self, checkout, monkeypatch):
        monkeypatch.setattr(launcher, "running", lambda: True)
        with pytest.raises(LauncherError, match="Press Stop in its page first"):
            launcher.update()

    def test_a_folder_that_is_not_a_git_clone_is_explained(self, tmp_path, monkeypatch):
        monkeypatch.setattr(launcher, "ROOT", tmp_path)
        monkeypatch.setattr(launcher, "running", lambda: False)
        with pytest.raises(LauncherError, match="was not downloaded with Git"):
            launcher.update()

    def test_missing_git_is_explained(self, checkout, monkeypatch):
        monkeypatch.setattr(launcher.shutil, "which", lambda name: None)
        monkeypatch.delenv("LOCALAPPDATA", raising=False)
        with pytest.raises(LauncherError, match="Git was not found"):
            launcher.update()

    def test_git_bundled_with_github_desktop_is_found(self, tmp_path, monkeypatch):
        bundled = tmp_path / "GitHubDesktop" / "app-3.5.2" / "resources" / "app" / "git" / "cmd" / "git.exe"
        bundled.parent.mkdir(parents=True)
        bundled.touch()
        monkeypatch.setattr(launcher.shutil, "which", lambda name: None)
        monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
        assert launcher.find_git() == str(bundled)

    def test_the_update_reports_a_problem_as_exit_code_one(self, checkout, monkeypatch, capsys):
        monkeypatch.setattr(launcher, "running", lambda: True)
        assert launcher.main(["update"]) == 1
        assert "PROBLEM: Mnemosyne is running." in capsys.readouterr().out
