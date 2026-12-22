"""WASAPI capture: loopback (far end) + microphone (near end), mixed to 24 kHz mono PCM16.

Windows only. Loopback capture is what makes both sides of a conversation
available without tab capture or a share picker, and pyaudiowpatch is the only
maintained way to reach it from Python.

The two streams are aligned by wall-clock timestamp rather than by sample count.
Two independent audio devices have two independent clocks; over a 45-minute
meeting they drift, and anything that assumes "n samples from A lines up with n
samples from B" slowly smears the far end against the near end.

The model is sent the mix, because the Realtime API takes one mono stream. But
each mixed frame also carries the level of each source on its own, measured
before they were summed. That is the only point at which "who is talking" is a
fact rather than a guess, and speakers.py turns it into speaker labels.
"""

from __future__ import annotations

import asyncio
import logging
import threading
import time
from collections import deque
from dataclasses import dataclass
from typing import Callable

import numpy as np

log = logging.getLogger(__name__)

TARGET_RATE = 24_000  # what the Realtime API expects; see docs/realtime-notes.md §5
FRAME_MS = 20         # chunk size we hand to the realtime client
FRAME_SAMPLES = TARGET_RATE * FRAME_MS // 1000

# How far behind real time the mixer runs. Both device callbacks must have
# delivered a frame's worth of audio before we can mix it, and callback delivery
# is jittery. 200 ms of slack costs 200 ms of latency and buys robustness.
MIX_LAG_S = 0.20

# A stream that has delivered nothing for this long is considered gone. Yanking
# the headphone jack kills the loopback endpoint without raising anything.
DEVICE_TIMEOUT_S = 2.0

# Callback-to-callback jitter below this is treated as a continuous timeline;
# above it, we resync to the wall clock. Bounds accumulated drift to this value.
RESYNC_THRESHOLD_S = 0.030


class DeviceLost(RuntimeError):
    """A capture device stopped delivering audio mid-session.

    Never recovered from silently: reconnecting to whatever device Windows
    promoted to default would change what is being recorded without the user
    knowing.
    """


class AudioUnavailable(RuntimeError):
    """Capture could not be started at all (no WASAPI, no device, bad config)."""


@dataclass(frozen=True)
class MixedFrame:
    """One frame for the model, plus how loud each side was inside it."""
    pcm: bytes          # 24 kHz mono PCM16, both sources summed
    far_level: float    # RMS of the far end alone, after gain, 0..1
    near_level: float   # RMS of the microphone alone, after gain, 0..1


def _rms(samples: np.ndarray) -> float:
    if samples.size == 0:
        return 0.0
    return float(np.sqrt(np.mean(np.square(samples, dtype=np.float64))))


@dataclass(frozen=True)
class DeviceInfo:
    index: int
    name: str
    rate: int
    channels: int
    is_loopback: bool


def _design_lowpass(cutoff_hz: float, rate: int, taps: int = 63) -> np.ndarray:
    """Windowed-sinc FIR. Anti-aliasing ahead of downsampling."""
    n = np.arange(taps) - (taps - 1) / 2.0
    fc = cutoff_hz / rate
    h = 2.0 * fc * np.sinc(2.0 * fc * n)
    h *= np.hamming(taps)
    h /= h.sum()
    return h.astype(np.float32)


class Resampler:
    """Streaming rate conversion with state carried across chunks.

    Low-passes before decimating (a bare stride-2 decimation of 48 kHz folds
    everything above 12 kHz back into the band), then linear-interpolates at the
    output rate. Fractional phase and the trailing sample persist between calls,
    so chunk boundaries produce no clicks.
    """

    def __init__(self, in_rate: int, out_rate: int):
        self.in_rate = in_rate
        self.out_rate = out_rate
        self._step = in_rate / out_rate
        self._phase = 0.0
        self._last = np.float32(0.0)
        if out_rate < in_rate:
            self._fir = _design_lowpass(0.45 * out_rate, in_rate)
            self._tail = np.zeros(len(self._fir) - 1, dtype=np.float32)
        else:
            self._fir = None
            self._tail = None

    def process(self, x: np.ndarray) -> np.ndarray:
        if x.size == 0:
            return np.zeros(0, dtype=np.float32)
        if self.in_rate == self.out_rate and self._fir is None:
            return x.astype(np.float32, copy=False)

        if self._fir is not None:
            padded = np.concatenate([self._tail, x])
            filtered = np.convolve(padded, self._fir, mode="valid")
            self._tail = padded[-(len(self._fir) - 1):]
            x = filtered.astype(np.float32, copy=False)
            if x.size == 0:
                return np.zeros(0, dtype=np.float32)

        # extended[0] is the last sample of the previous chunk, so an output
        # position may legally fall between chunks.
        extended = np.concatenate([np.array([self._last], dtype=np.float32), x])
        n_in = x.size
        n_out = int(np.ceil((n_in - self._phase) / self._step))
        if n_out <= 0:
            self._phase -= n_in
            self._last = x[-1]
            return np.zeros(0, dtype=np.float32)

        pos = self._phase + np.arange(n_out, dtype=np.float64) * self._step
        pos = pos[pos < n_in]
        idx = pos.astype(np.int64)
        frac = (pos - idx).astype(np.float32)
        out = extended[idx] * (1.0 - frac) + extended[idx + 1] * frac

        consumed = self._phase + len(pos) * self._step
        self._phase = consumed - n_in
        self._last = x[-1]
        return out.astype(np.float32, copy=False)


class TimestampedBuffer:
    """Mono float32 samples at TARGET_RATE, indexed by wall-clock time.

    Written from a PortAudio callback thread, read from the event loop, guarded
    by a lock. Reads name an absolute time window; gaps come back as silence and
    are counted rather than papered over.
    """

    def __init__(self, name: str, rate: int = TARGET_RATE):
        self.name = name
        self.rate = rate
        self._lock = threading.Lock()
        self._chunks: deque[tuple[float, np.ndarray]] = deque()
        self._next_start: float | None = None
        self.last_append_at: float = 0.0
        self.gap_frames = 0
        self.resyncs = 0

    def append(self, samples: np.ndarray, arrived_at: float, source_duration: float) -> None:
        if samples.size == 0:
            return
        measured_start = arrived_at - source_duration
        with self._lock:
            if self._next_start is None or abs(measured_start - self._next_start) > RESYNC_THRESHOLD_S:
                if self._next_start is not None:
                    self.resyncs += 1
                    log.debug(
                        "%s: resync, wall clock moved %+.1f ms against the sample timeline",
                        self.name,
                        (measured_start - self._next_start) * 1000.0,
                    )
                start = measured_start
            else:
                start = self._next_start
            self._next_start = start + samples.size / self.rate
            self._chunks.append((start, samples))
            self.last_append_at = arrived_at

    def read(self, t0: float, t1: float) -> tuple[np.ndarray, bool]:
        """Samples covering [t0, t1). Returns (samples, had_gap)."""
        n = int(round((t1 - t0) * self.rate))
        out = np.zeros(n, dtype=np.float32)
        covered = 0
        with self._lock:
            while self._chunks and self._chunks[0][0] + self._chunks[0][1].size / self.rate <= t0:
                self._chunks.popleft()
            for start, arr in self._chunks:
                if start >= t1:
                    break
                end = start + arr.size / self.rate
                lo = max(start, t0)
                hi = min(end, t1)
                if hi <= lo:
                    continue
                src_from = int(round((lo - start) * self.rate))
                dst_from = int(round((lo - t0) * self.rate))
                count = min(int(round((hi - lo) * self.rate)), arr.size - src_from, n - dst_from)
                if count <= 0:
                    continue
                out[dst_from:dst_from + count] = arr[src_from:src_from + count]
                covered += count
        had_gap = covered < n
        if had_gap:
            self.gap_frames += 1
        return out, had_gap


def _wasapi():
    try:
        import pyaudiowpatch as pyaudio
    except ImportError as exc:  # pragma: no cover - platform guard
        raise AudioUnavailable(
            "pyaudiowpatch is required for WASAPI loopback capture. "
            "It is Windows-only: pip install pyaudiowpatch"
        ) from exc
    return pyaudio


def discover_devices() -> tuple[DeviceInfo, DeviceInfo]:
    """(loopback of the default output, default input microphone)."""
    pyaudio = _wasapi()
    pa = pyaudio.PyAudio()
    try:
        try:
            wasapi = pa.get_host_api_info_by_type(pyaudio.paWASAPI)
        except OSError as exc:
            raise AudioUnavailable("No WASAPI host API. This build is Windows-only.") from exc

        default_out = pa.get_device_info_by_index(wasapi["defaultOutputDevice"])
        loopback = None
        for candidate in pa.get_loopback_device_info_generator():
            if default_out["name"] in candidate["name"]:
                loopback = candidate
                break
        if loopback is None:
            raise AudioUnavailable(
                f"No loopback endpoint found for default output device {default_out['name']!r}."
            )

        mic = pa.get_device_info_by_index(wasapi["defaultInputDevice"])
        return (
            DeviceInfo(
                index=int(loopback["index"]),
                name=str(loopback["name"]),
                rate=int(loopback["defaultSampleRate"]),
                channels=int(loopback["maxInputChannels"]),
                is_loopback=True,
            ),
            DeviceInfo(
                index=int(mic["index"]),
                name=str(mic["name"]),
                rate=int(mic["defaultSampleRate"]),
                channels=min(int(mic["maxInputChannels"]), 2),
                is_loopback=False,
            ),
        )
    finally:
        pa.terminate()


def list_devices() -> list[dict]:
    """Every WASAPI input and loopback endpoint. Diagnostics only."""
    pyaudio = _wasapi()
    pa = pyaudio.PyAudio()
    found = []
    try:
        wasapi = pa.get_host_api_info_by_type(pyaudio.paWASAPI)
        for i in range(pa.get_device_count()):
            info = pa.get_device_info_by_index(i)
            if info["hostApi"] != wasapi["index"] or info["maxInputChannels"] < 1:
                continue
            found.append({
                "index": int(info["index"]),
                "name": str(info["name"]),
                "rate": int(info["defaultSampleRate"]),
                "channels": int(info["maxInputChannels"]),
                "is_loopback": bool(info.get("isLoopbackDevice", False)),
            })
    finally:
        pa.terminate()
    return found


class AudioCapture:
    """Two WASAPI streams in, one 24 kHz mono PCM16 frame stream out."""

    def __init__(
        self,
        loop: asyncio.AbstractEventLoop,
        *,
        far_gain: float = 1.0,
        near_gain: float = 1.0,
        on_error: Callable[[Exception], None] | None = None,
    ):
        self._loop = loop
        self.far_gain = far_gain
        self.near_gain = near_gain
        self._on_error = on_error

        self.frames: asyncio.Queue[MixedFrame] = asyncio.Queue(maxsize=200)
        self.far = TimestampedBuffer("loopback")
        self.near = TimestampedBuffer("microphone")

        self._pa = None
        self._streams: list = []
        self._mixer: asyncio.Task | None = None
        self._running = False
        self._clipped_frames = 0
        self._t_next: float | None = None
        self.devices: tuple[DeviceInfo, DeviceInfo] | None = None

    # -- capture ---------------------------------------------------------

    def _make_callback(self, buf: TimestampedBuffer, device: DeviceInfo, resampler: Resampler):
        channels = device.channels
        rate = device.rate
        pyaudio = _wasapi()
        cont, abort = pyaudio.paContinue, pyaudio.paAbort

        def callback(in_data, frame_count, time_info, status):  # PortAudio thread
            try:
                arrived = time.monotonic()
                pcm = np.frombuffer(in_data, dtype=np.int16).astype(np.float32) / 32768.0
                if channels > 1:
                    usable = (pcm.size // channels) * channels
                    pcm = pcm[:usable].reshape(-1, channels).mean(axis=1)
                buf.append(resampler.process(pcm), arrived, frame_count / rate)
            except Exception as exc:  # pragma: no cover - callback must not raise into C
                self._fail(exc)
                return (None, abort)
            return (None, cont)

        return callback

    def start(self) -> tuple[DeviceInfo, DeviceInfo]:
        if self._running:
            raise RuntimeError("capture already running")
        pyaudio = _wasapi()
        far_dev, near_dev = discover_devices()
        self.devices = (far_dev, near_dev)
        log.info("loopback: %s (%d Hz, %d ch)", far_dev.name, far_dev.rate, far_dev.channels)
        log.info("microphone: %s (%d Hz, %d ch)", near_dev.name, near_dev.rate, near_dev.channels)

        self._pa = pyaudio.PyAudio()
        try:
            for dev, buf in ((far_dev, self.far), (near_dev, self.near)):
                stream = self._pa.open(
                    format=pyaudio.paInt16,
                    channels=dev.channels,
                    rate=dev.rate,
                    input=True,
                    input_device_index=dev.index,
                    frames_per_buffer=max(256, dev.rate // 50),
                    stream_callback=self._make_callback(buf, dev, Resampler(dev.rate, TARGET_RATE)),
                )
                self._streams.append(stream)
        except OSError as exc:
            self.stop()
            raise AudioUnavailable(f"Could not open capture stream: {exc}") from exc

        self._running = True
        self._t_next = None
        self._mixer = self._loop.create_task(self._mix_loop(), name="audio-mixer")
        return far_dev, near_dev

    def stop(self) -> None:
        self._running = False
        if self._mixer is not None:
            self._mixer.cancel()
            self._mixer = None
        for stream in self._streams:
            try:
                stream.stop_stream()
                stream.close()
            except Exception:
                pass
        self._streams.clear()
        if self._pa is not None:
            try:
                self._pa.terminate()
            except Exception:
                pass
            self._pa = None

    def _fail(self, exc: Exception) -> None:
        if not self._running:
            return
        self._running = False
        if self._on_error is not None:
            self._loop.call_soon_threadsafe(self._on_error, exc)

    # -- mixing ----------------------------------------------------------

    def mix_window(self, t0: float, t1: float) -> MixedFrame:
        """Both sources over [t0, t1), summed in float32 and clip-guarded.

        Adding two int16 arrays wraps: two loud-ish sources sum past 32767 and
        come out the far side as a crack. Sum in float, then clip.

        The per-source levels are taken here, from the same read, so the mix
        and its speaker measurement can never describe different audio.
        """
        far, _ = self.far.read(t0, t1)
        near, _ = self.near.read(t0, t1)
        far = far * self.far_gain
        near = near * self.near_gain
        far_level, near_level = _rms(far), _rms(near)
        mixed = far + near
        peak = float(np.max(np.abs(mixed))) if mixed.size else 0.0
        if peak > 1.0:
            self._clipped_frames += 1
            if self._clipped_frames % 50 == 1:
                log.warning("mix clipping (peak %.2f); lower far/near gain", peak)
            np.clip(mixed, -1.0, 1.0, out=mixed)
        return MixedFrame(
            pcm=(mixed * 32767.0).astype("<i2").tobytes(),
            far_level=far_level,
            near_level=near_level,
        )

    async def _mix_loop(self) -> None:
        frame_s = FRAME_MS / 1000.0
        self._t_next = time.monotonic() - MIX_LAG_S
        try:
            while self._running:
                t0 = self._t_next
                t1 = t0 + frame_s
                wait = (t1 + MIX_LAG_S) - time.monotonic()
                if wait > 0:
                    await asyncio.sleep(wait)

                now = time.monotonic()
                for buf in (self.far, self.near):
                    if buf.last_append_at and now - buf.last_append_at > DEVICE_TIMEOUT_S:
                        raise DeviceLost(
                            f"{buf.name} stopped delivering audio "
                            f"({now - buf.last_append_at:.1f}s ago). "
                            "A device was probably unplugged or switched."
                        )

                frame = self.mix_window(t0, t1)
                self._t_next = t1
                try:
                    self.frames.put_nowait(frame)
                except asyncio.QueueFull:
                    # Consumer is wedged; drop oldest so we stay near real time.
                    try:
                        self.frames.get_nowait()
                        self.frames.put_nowait(frame)
                    except (asyncio.QueueEmpty, asyncio.QueueFull):
                        pass

                # A long stall would otherwise make us chase an unreachable
                # window forever; skip forward instead.
                behind = time.monotonic() - MIX_LAG_S - self._t_next
                if behind > 1.0:
                    log.warning("mixer %.1fs behind, skipping ahead", behind)
                    self._t_next = time.monotonic() - MIX_LAG_S
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self._fail(exc)

    def stats(self) -> dict:
        return {
            "far_gaps": self.far.gap_frames,
            "near_gaps": self.near.gap_frames,
            "far_resyncs": self.far.resyncs,
            "near_resyncs": self.near.resyncs,
            "clipped_frames": self._clipped_frames,
            "queued_frames": self.frames.qsize(),
        }
