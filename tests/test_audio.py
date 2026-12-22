"""Tests for the parts of the audio pipeline that do not touch a device.

Device capture itself is Windows-only and is verified by ear with
scripts/record_test.py. The resampler, the timestamp alignment and the mix
clip-guard are pure numpy and are tested here.
"""

from __future__ import annotations

import asyncio
import time

import numpy as np
import pytest

from mnemosyne import audio
from mnemosyne.audio import TARGET_RATE, AudioCapture, AudioUnavailable, Resampler, TimestampedBuffer


def _tone(freq: float, seconds: float, rate: int) -> np.ndarray:
    t = np.arange(int(seconds * rate)) / rate
    return np.sin(2 * np.pi * freq * t).astype(np.float32)


class TestResampler:
    def test_output_length_tracks_ratio(self):
        r = Resampler(48_000, 24_000)
        total = sum(r.process(np.zeros(480, dtype=np.float32)).size for _ in range(100))
        assert abs(total - 24_000) <= 2

    def test_no_length_drift_on_odd_chunk_sizes(self):
        r = Resampler(44_100, 24_000)
        total = sum(r.process(np.zeros(n, dtype=np.float32)).size for n in [441, 300, 1000, 17] * 40)
        expected = (441 + 300 + 1000 + 17) * 40 * 24_000 / 44_100
        assert abs(total - expected) <= 2

    def test_preserves_in_band_tone(self):
        """A 1 kHz tone survives 48k -> 24k intact."""
        r = Resampler(48_000, 24_000)
        src = _tone(1000, 1.0, 48_000)
        out = np.concatenate([r.process(src[i:i + 480]) for i in range(0, src.size, 480)])
        settled = out[2000:-2000]
        assert 0.9 < float(np.max(np.abs(settled))) <= 1.01

        spectrum = np.abs(np.fft.rfft(settled * np.hanning(settled.size)))
        peak_hz = float(np.fft.rfftfreq(settled.size, 1 / 24_000)[int(np.argmax(spectrum))])
        assert abs(peak_hz - 1000) < 5

    def test_rejects_out_of_band_tone(self):
        """18 kHz would alias to 6 kHz without the anti-alias filter."""
        r = Resampler(48_000, 24_000)
        src = _tone(18_000, 1.0, 48_000)
        out = np.concatenate([r.process(src[i:i + 480]) for i in range(0, src.size, 480)])
        assert float(np.max(np.abs(out[2000:-2000]))) < 0.1

    def test_chunk_boundaries_are_continuous(self):
        """Same input, different chunking, same output."""
        src = _tone(440, 0.25, 48_000)
        a = Resampler(48_000, 24_000)
        b = Resampler(48_000, 24_000)
        one = a.process(src)
        many = np.concatenate([b.process(src[i:i + 137]) for i in range(0, src.size, 137)])
        n = min(one.size, many.size)
        assert np.max(np.abs(one[:n] - many[:n])) < 1e-4


class TestTimestampedBuffer:
    def test_reads_the_requested_window(self):
        buf = TimestampedBuffer("t")
        buf.append(np.ones(TARGET_RATE, dtype=np.float32), arrived_at=1.0, source_duration=1.0)
        out, gap = buf.read(0.5, 0.6)
        assert out.size == TARGET_RATE // 10
        assert not gap
        assert np.allclose(out, 1.0)

    def test_missing_audio_reads_as_silence_and_is_counted(self):
        buf = TimestampedBuffer("t")
        buf.append(np.ones(TARGET_RATE // 10, dtype=np.float32), arrived_at=0.1, source_duration=0.1)
        out, gap = buf.read(0.0, 0.2)
        assert gap and buf.gap_frames == 1
        assert np.allclose(out[:TARGET_RATE // 10], 1.0)
        assert np.allclose(out[TARGET_RATE // 10:], 0.0)

    def test_small_jitter_does_not_break_the_timeline(self):
        """Callback delivery jitter must not punch holes in the audio."""
        buf = TimestampedBuffer("t")
        n = TARGET_RATE // 100  # 10 ms
        for i in range(50):
            jitter = 0.004 * (1 if i % 2 else -1)
            buf.append(np.ones(n, dtype=np.float32), arrived_at=(i + 1) * 0.01 + jitter, source_duration=0.01)
        out, gap = buf.read(0.05, 0.45)  # inside the captured range, jitter and all
        assert not gap, "jitter punched a hole in the timeline"
        assert np.allclose(out, 1.0)
        assert buf.resyncs == 0

    def test_large_clock_step_resyncs(self):
        buf = TimestampedBuffer("t")
        n = TARGET_RATE // 100
        buf.append(np.ones(n, dtype=np.float32), arrived_at=0.01, source_duration=0.01)
        buf.append(np.ones(n, dtype=np.float32), arrived_at=5.00, source_duration=0.01)
        assert buf.resyncs == 1

    def test_stale_audio_is_dropped(self):
        buf = TimestampedBuffer("t")
        for i in range(20):
            buf.append(np.ones(TARGET_RATE // 10, dtype=np.float32), arrived_at=(i + 1) * 0.1, source_duration=0.1)
        buf.read(1.9, 2.0)
        assert len(buf._chunks) <= 2


class TestMix:
    def _capture(self) -> AudioCapture:
        return AudioCapture.__new__(AudioCapture)  # no event loop, no devices

    def test_both_sources_are_summed(self):
        cap = self._capture()
        cap.far, cap.near = TimestampedBuffer("far"), TimestampedBuffer("near")
        cap.far_gain = cap.near_gain = 1.0
        cap._clipped_frames = 0
        n = TARGET_RATE // 50
        cap.far.append(np.full(n, 0.25, dtype=np.float32), 0.02, 0.02)
        cap.near.append(np.full(n, 0.25, dtype=np.float32), 0.02, 0.02)
        pcm = np.frombuffer(cap.mix_window(0.0, 0.02).pcm, dtype="<i2")
        assert pcm.size == n
        assert np.allclose(pcm, int(0.5 * 32767), atol=2)

    def test_loud_sources_clip_instead_of_wrapping(self):
        """Two int16 arrays added directly would wrap to negative. Ours clips."""
        cap = self._capture()
        cap.far, cap.near = TimestampedBuffer("far"), TimestampedBuffer("near")
        cap.far_gain = cap.near_gain = 1.0
        cap._clipped_frames = 0
        n = TARGET_RATE // 50
        cap.far.append(np.full(n, 0.9, dtype=np.float32), 0.02, 0.02)
        cap.near.append(np.full(n, 0.9, dtype=np.float32), 0.02, 0.02)
        pcm = np.frombuffer(cap.mix_window(0.0, 0.02).pcm, dtype="<i2")
        assert pcm.min() > 0, "sum wrapped through negative"
        assert pcm.max() == 32767
        assert cap._clipped_frames == 1

    def test_one_silent_source_still_produces_the_other(self):
        cap = self._capture()
        cap.far, cap.near = TimestampedBuffer("far"), TimestampedBuffer("near")
        cap.far_gain = cap.near_gain = 1.0
        cap._clipped_frames = 0
        n = TARGET_RATE // 50
        cap.near.append(np.full(n, 0.5, dtype=np.float32), 0.02, 0.02)
        pcm = np.frombuffer(cap.mix_window(0.0, 0.02).pcm, dtype="<i2")
        assert np.allclose(pcm, int(0.5 * 32767), atol=2)


class TestQuiet:
    async def test_a_side_that_goes_quiet_does_not_end_the_session(self):
        """Loopback delivers nothing at all while nothing plays. That is a
        pause in the call, not a lost device: frames keep coming, as silence."""
        errors: list[Exception] = []
        cap = AudioCapture(asyncio.get_running_loop(), on_error=errors.append)
        ten_seconds_ago = time.monotonic() - 10.0
        n = TARGET_RATE // 50
        cap.far.append(np.full(n, 0.3, dtype=np.float32), ten_seconds_ago, 0.02)
        cap.near.append(np.full(n, 0.3, dtype=np.float32), ten_seconds_ago, 0.02)

        cap._running = True
        mixer = asyncio.create_task(cap._mix_loop())
        try:
            async with asyncio.timeout(3):
                frames = [await cap.frames.get() for _ in range(5)]
            await asyncio.sleep(0)  # let a pending error callback land, were there one
        finally:
            mixer.cancel()

        assert errors == []
        assert not mixer.done() or mixer.cancelled()
        assert all(frame.far_level == 0.0 and frame.near_level == 0.0 for frame in frames)
        assert all(not any(frame.pcm) for frame in frames), "quiet must reach the model as silence"


class TestMissingDevices:
    """A machine with no microphone or no speakers gets a sentence, not a traceback."""

    def _windows(self, monkeypatch, *, output: int, microphone: int):
        class FakePortAudio:
            def get_host_api_info_by_type(self, kind):
                return {"index": 0, "defaultOutputDevice": output, "defaultInputDevice": microphone}

            def get_device_info_by_index(self, index):
                return {"index": index, "name": "Speakers", "defaultSampleRate": 48000.0,
                        "maxInputChannels": 2}

            def get_loopback_device_info_generator(self):
                yield {"index": 9, "name": "Speakers [Loopback]", "defaultSampleRate": 48000.0,
                       "maxInputChannels": 2}

            def terminate(self):
                pass

        class FakeModule:
            paWASAPI = 13
            PyAudio = FakePortAudio

        monkeypatch.setattr(audio, "_wasapi", lambda: FakeModule)

    def test_no_microphone_is_said_in_words(self, monkeypatch):
        self._windows(monkeypatch, output=3, microphone=-1)
        with pytest.raises(AudioUnavailable, match="no default microphone"):
            audio.discover_devices()

    def test_no_speakers_is_said_in_words(self, monkeypatch):
        self._windows(monkeypatch, output=-1, microphone=1)
        with pytest.raises(AudioUnavailable, match="no default playback device"):
            audio.discover_devices()

    def test_both_present_are_found(self, monkeypatch):
        self._windows(monkeypatch, output=3, microphone=1)
        far, near = audio.discover_devices()
        assert (far.index, far.is_loopback) == (9, True)
        assert (near.index, near.is_loopback) == (1, False)


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-v"]))
