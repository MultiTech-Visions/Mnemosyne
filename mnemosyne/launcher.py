"""What the two double-click files run: set up, start, update.

    Start Mnemosyne.bat   ->  python -m mnemosyne.launcher start
    Update Mnemosyne.bat  ->  python -m mnemosyne.launcher update

This runs under whatever Python the .bat found, before a single dependency has
been installed, so it uses the standard library only. Everything Mnemosyne
needs goes into .venv inside this folder; nothing is installed machine-wide.

A problem is never allowed to scroll past and vanish. It is printed in plain
words, the exit code is non-zero, and scripts/launch.bat keeps the window open
on a non-zero exit code. A bug in here ends the same way: the traceback is
printed and the window stays.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import platform
import shutil
import subprocess
import sys
import urllib.error
import urllib.request
import webbrowser
from pathlib import Path
from typing import Callable

from . import DEFAULT_HOST, DEFAULT_PORT

ROOT = Path(__file__).resolve().parent.parent
VENV = ROOT / ".venv"
REQUIREMENTS = ROOT / "requirements.txt"
# The requirements file as it was the last time it was installed. Lives inside
# .venv so that deleting .venv also forgets it.
STAMP = VENV / "installed-requirements.sha256"
MIN_PYTHON = (3, 11)
URL = f"http://{DEFAULT_HOST}:{DEFAULT_PORT}/"
HEALTH_TIMEOUT_S = 3


class LauncherError(Exception):
    """Something the person at the screen has to read. The message is for them."""


def say(text: str = "") -> None:
    print(f"  {text}" if text else "", flush=True)


def step(text: str) -> None:
    print(f"\n  == {text}", flush=True)


def run(command: list[str], *, what: str) -> None:
    """Run one command with its output on screen. A failure names the step."""
    code = subprocess.call(command, cwd=ROOT)
    if code != 0:
        raise LauncherError(f"{what} failed (exit code {code}). The messages above say why.")


# ---------------------------------------------------------------- environment

def check_python() -> None:
    if sys.version_info < MIN_PYTHON:
        need = ".".join(str(part) for part in MIN_PYTHON)
        raise LauncherError(
            f"Mnemosyne needs Python {need} or newer, and this computer started it with "
            f"Python {platform.python_version()} ({sys.executable}). Install a newer Python "
            "from https://www.python.org/downloads/ and try again."
        )


def venv_python() -> Path:
    if os.name == "nt":
        return VENV / "Scripts" / "python.exe"
    return VENV / "bin" / "python"


def venv_works() -> bool:
    """True when .venv has a Python that starts and has pip.

    A .venv outlives the Python it was made from: uninstall or upgrade that
    Python and the folder is still there but nothing in it runs.
    """
    python = venv_python()
    if not python.exists():
        return False
    return subprocess.call(
        [str(python), "-c", "import pip"],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    ) == 0


def ensure_venv() -> None:
    if venv_works():
        return
    step("Setting up Mnemosyne's own Python environment (first run only)")
    run([sys.executable, "-m", "venv", "--clear", str(VENV)], what="Creating the Python environment")


def requirements_digest() -> str:
    return hashlib.sha256(REQUIREMENTS.read_bytes()).hexdigest()


def install_requirements(*, always: bool) -> None:
    """Install requirements.txt into .venv.

    Start passes always=False and skips the work when the file has not changed
    since the last install, so a normal start does not wait on pip. Update
    passes always=True: it is also the repair path.
    """
    digest = requirements_digest()
    if not always and STAMP.exists() and STAMP.read_text(encoding="ascii").strip() == digest:
        return
    step("Installing what Mnemosyne needs (a few minutes the first time)")
    run(
        [str(venv_python()), "-m", "pip", "install", "--disable-pip-version-check",
         "-r", str(REQUIREMENTS)],
        what="Installing the required packages",
    )
    STAMP.write_text(digest, encoding="ascii")


def prepare(*, always_install: bool) -> None:
    """Everything between "a Python exists" and "Mnemosyne can be started"."""
    check_python()
    ensure_venv()
    install_requirements(always=always_install)


# ------------------------------------------------------------ already running

def running() -> bool:
    """Is a Mnemosyne already answering on its port?

    False when nothing is listening there. Anything else on the port is an
    error worth explaining: starting would fail, and updating underneath a
    running copy breaks it.
    """
    taken = LauncherError(
        f"Port {DEFAULT_PORT} on this computer is being used by another program, or by a "
        "copy of Mnemosyne that is not answering. Close that program (or the other "
        "Mnemosyne window) and try again."
    )
    # No proxy: this is a question for this machine only.
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(URL + "api/health", timeout=HEALTH_TIMEOUT_S) as response:
            body = response.read()
    except urllib.error.HTTPError as exc:
        raise taken from exc  # something answered, and it was not Mnemosyne
    except OSError:
        return False  # refused or timed out: nothing is serving there
    try:
        payload = json.loads(body)
    except ValueError as exc:
        raise taken from exc
    if not isinstance(payload, dict) or payload.get("app") != "mnemosyne":
        raise taken
    return True


# ------------------------------------------------------------------------ git

def find_git() -> str:
    found = shutil.which("git")
    if found:
        return found
    # GitHub Desktop carries its own git and does not put it on PATH.
    local = os.environ.get("LOCALAPPDATA")
    if local:
        bundled = sorted(Path(local).glob("GitHubDesktop/app-*/resources/app/git/cmd/git.exe"))
        if bundled:
            return str(bundled[-1])
    raise LauncherError(
        "Updating needs Git, and Git was not found on this computer. Install Git for "
        "Windows from https://git-scm.com/download/win (the default options are fine), "
        "then run the update again."
    )


def git_output(git: str, *args: str) -> str:
    result = subprocess.run([git, *args], cwd=ROOT, capture_output=True, text=True)
    if result.returncode != 0:
        raise LauncherError(f"git {' '.join(args)} failed:\n{result.stderr.strip()}")
    return result.stdout.strip()


def require_checkout() -> None:
    if not (ROOT / ".git").exists():
        raise LauncherError(
            f"This copy of Mnemosyne ({ROOT}) was not downloaded with Git - there is no "
            ".git folder in it - so there is nothing for it to pull updates from. Clone "
            "the repository with GitHub Desktop or Git and use that folder instead. To "
            "keep your key and history, copy mnemosyne\\.env and mnemosyne\\mnemosyne.db "
            "into the same place in the new folder."
        )


# -------------------------------------------------------------------- console

def disable_quick_edit() -> Callable[[], None]:
    """Stop a stray click in the black window from freezing Mnemosyne.

    A Windows console in "QuickEdit" mode treats a click as the start of a text
    selection and accepts no more output until Enter is pressed. A program that
    logs to it - this one - then stalls in the middle of a call, with nothing
    on screen to say why. So QuickEdit is off while Mnemosyne runs.

    Returns the function that puts the console back as it was. That happens
    before the window waits on an error, so the error can still be selected
    with the mouse and copied.
    """
    if os.name != "nt":
        return lambda: None
    import ctypes
    from ctypes import wintypes

    STD_INPUT_HANDLE = -10
    ENABLE_QUICK_EDIT_MODE = 0x0040
    ENABLE_EXTENDED_FLAGS = 0x0080  # required for the QuickEdit bit to be honoured

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.GetStdHandle.argtypes = [wintypes.DWORD]
    kernel32.GetStdHandle.restype = wintypes.HANDLE
    kernel32.GetConsoleMode.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
    kernel32.GetConsoleMode.restype = wintypes.BOOL
    kernel32.SetConsoleMode.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    kernel32.SetConsoleMode.restype = wintypes.BOOL

    handle = kernel32.GetStdHandle(STD_INPUT_HANDLE)
    mode = wintypes.DWORD()
    if not kernel32.GetConsoleMode(handle, ctypes.byref(mode)):
        return lambda: None  # input is not a console (redirected), so nothing can be clicked
    before = mode.value
    kernel32.SetConsoleMode(handle, (before & ~ENABLE_QUICK_EDIT_MODE) | ENABLE_EXTENDED_FLAGS)

    def restore() -> None:
        kernel32.SetConsoleMode(handle, before | ENABLE_EXTENDED_FLAGS)

    return restore


# -------------------------------------------------------------------- actions

def start() -> int:
    check_python()
    if running():
        say("Mnemosyne is already running. Opening its page.")
        webbrowser.open(URL)
        return 0
    prepare(always_install=False)
    step("Starting Mnemosyne")
    restore_console = disable_quick_edit()
    process = subprocess.Popen([str(venv_python()), "-m", "mnemosyne.main"], cwd=ROOT)
    try:
        while True:
            try:
                code = process.wait()
                break
            except KeyboardInterrupt:
                continue  # Ctrl-C reaches Mnemosyne too; let it finish closing down
    finally:
        restore_console()
    if code != 0:
        raise LauncherError(
            f"Mnemosyne ended because of a problem (exit code {code}). "
            "The messages above say what it was."
        )
    return 0


def update() -> int:
    check_python()
    if running():
        raise LauncherError(
            "Mnemosyne is running. Press Stop in its page first, then run the update again."
        )
    require_checkout()
    git = find_git()

    step("Getting the newest version")
    before = git_output(git, "rev-parse", "HEAD")
    run([git, "pull", "--ff-only"], what="Getting the newest version")
    after = git_output(git, "rev-parse", "HEAD")

    prepare(always_install=True)

    step("Done")
    if before == after:
        say("This was already the newest version. Nothing changed.")
    else:
        say("Updated. What changed:")
        run([git, "--no-pager", "log", "--oneline", "--no-decorate", f"{before}..{after}"],
            what="Listing what changed")
    say("Start Mnemosyne the usual way when you are ready.")
    return 0


ACTIONS: dict[str, Callable[[], int]] = {"start": start, "update": update}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="mnemosyne.launcher", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("action", choices=sorted(ACTIONS))
    args = parser.parse_args(argv)
    try:
        return ACTIONS[args.action]()
    except LauncherError as exc:
        print(f"\n  PROBLEM: {exc}\n", flush=True)
        return 1


if __name__ == "__main__":
    sys.exit(main())
