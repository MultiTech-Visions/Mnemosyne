"""Step 1 of the build order: record the mix to a WAV and listen to it.

    python scripts/record_test.py --seconds 10 --out mix.wav

Nothing downstream matters until this file sounds right. What to listen for:

  * Both sides clearly audible. If the far end is missing, the loopback endpoint
    is wrong or the far end is playing to a different output device.
  * No slap-back echo on the far end. If you hear the remote voice twice,
    slightly offset, you are on speakers and the mic is re-capturing them.
    Put headphones on. Mnemosyne does not do echo cancellation (see README).
  * No drift. Speak over the far end near the end of a long recording and check
    that the two still line up.

--split writes mix.far.wav and mix.near.wav alongside the mix so you can tell
which stream a problem lives in.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import logging
import sys
import time
import wave
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from mnemosyne.audio import (  # noqa: E402
    FRAME_MS,
    MIX_LAG_S,
    TARGET_RATE,
    AudioCapture,
    AudioUnavailable,
)


def write_wav(path: Path, pcm: bytes) -> None:
    with wave.open(str(path), "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(TARGET_RATE)
        wav.writeframes(pcm)
    print(f"wrote {path} ({len(pcm) / 2 / TARGET_RATE:.1f}s)")


async def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--seconds", type=float, default=10.0)
    ap.add_argument("--out", type=Path, default=Path("mix.wav"))
    ap.add_argument("--split", action="store_true", help="also write the two source streams separately")
    args = ap.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")

    loop = asyncio.get_running_loop()
    failure: list[Exception] = []
    capture = AudioCapture(loop, on_error=failure.append)

    try:
        far_dev, near_dev = capture.start()
    except AudioUnavailable as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1

    print(f"loopback : {far_dev.name}")
    print(f"mic      : {near_dev.name}")
    print(f"recording {args.seconds:.0f}s — talk, and get the far end talking too...")

    frames: list[bytes] = []
    far_frames: list[bytes] = []
    near_frames: list[bytes] = []
    started = time.monotonic()
    frame_s = FRAME_MS / 1000.0
    split_t = time.monotonic() - MIX_LAG_S

    try:
        while time.monotonic() - started < args.seconds:
            if failure:
                raise failure[0]
            with contextlib.suppress(asyncio.TimeoutError):
                frames.append((await asyncio.wait_for(capture.frames.get(), timeout=1.0)).pcm)
            if args.split:
                t1 = split_t + frame_s
                if time.monotonic() - MIX_LAG_S >= t1:
                    far, _ = capture.far.read(split_t, t1)
                    near, _ = capture.near.read(split_t, t1)
                    far_frames.append((far * 32767.0).astype("<i2").tobytes())
                    near_frames.append((near * 32767.0).astype("<i2").tobytes())
                    split_t = t1
    finally:
        capture.stop()

    write_wav(args.out, b"".join(frames))
    if args.split:
        write_wav(args.out.with_suffix(".far.wav"), b"".join(far_frames))
        write_wav(args.out.with_suffix(".near.wav"), b"".join(near_frames))
    print("stats:", capture.stats())
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
