"""Mnemosyne — a silent listener for live conversations.

Windows-only, single user, local. See README.md.

Nothing here may import a dependency: launcher.py reads these before the
packages in requirements.txt have been installed.
"""

__version__ = "0.3.0"

# Where the page is served. Loopback only: one user, one machine.
DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8420
