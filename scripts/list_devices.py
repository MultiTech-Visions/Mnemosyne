"""Print every WASAPI input and loopback endpoint, and the two we would pick.

    python scripts/list_devices.py

First thing to run when record_test.py captures the wrong far end.
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from mnemosyne.audio import AudioUnavailable, discover_devices, list_devices  # noqa: E402


def main() -> int:
    try:
        devices = list_devices()
    except AudioUnavailable as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1

    print(f"{'idx':>4}  {'kind':<9} {'rate':>6} {'ch':>3}  name")
    for dev in devices:
        kind = "loopback" if dev["is_loopback"] else "input"
        print(f"{dev['index']:>4}  {kind:<9} {dev['rate']:>6} {dev['channels']:>3}  {dev['name']}")

    try:
        far, near = discover_devices()
    except AudioUnavailable as exc:
        print(f"\nselection failed: {exc}", file=sys.stderr)
        return 1
    print(f"\nfar end (loopback): [{far.index}] {far.name}")
    print(f"near end (mic)    : [{near.index}] {near.name}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
