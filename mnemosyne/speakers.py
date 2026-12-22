"""Who was speaking, measured from the hardware instead of guessed from the voice.

The Realtime API takes one mono stream and has no diarization, so the model
cannot tell the two sides of a call apart on its own. We can: the far end
arrives on WASAPI loopback and the user arrives on the microphone, as two
separate streams, before they are mixed. Whichever stream was carrying speech
during a turn is who was talking.

`SpeakerTimeline` records, for every frame sent to the model, whether each
source was active. The server's VAD events name a turn's start and end in
milliseconds of audio written to the session, which is the same clock this
timeline keeps, so a turn can be looked up and labelled.

This relies on the headphone assumption (README): on speakers the microphone
also hears the far end, and every remote turn reads as BOTH.
"""

from __future__ import annotations

from collections import deque

ME = "me"
THEM = "them"
BOTH = "both"
SPEAKERS = (ME, THEM, BOTH)

# A turn is one-sided when this share of its active audio came from one source.
ONE_SIDED_SHARE = 0.8

# How much history to keep. Server VAD only ends a turn on silence, so a long
# monologue is one long turn; ten minutes covers any real one.
HISTORY_MS = 10 * 60 * 1000


class LevelGate:
    """Is this source carrying speech right now, or only its own noise floor?

    A fixed threshold fails on a noisy microphone, which would then read as
    "active" through every pause in the far end's speech. So the floor is
    measured: it is the quietest frame of the last few seconds (minimum
    statistics). Speech always dips between words, so the minimum sits on the
    room, not on the voice, and it follows the room if the room changes.

    Two guards keep that honest at the edges:

      * Exact zeros are a dropped buffer or an idle loopback, not a quiet
        room. They are never speech and never enter the window.
      * The floor is capped. A source that has only ever produced loud audio
        (the far end, whose "silence" is those zeros) must not have its own
        speech level mistaken for its noise.
    """

    ABSOLUTE_FLOOR = 0.004   # about -48 dBFS; nothing quieter counts as speech
    RATIO = 3.0              # speech must clear the noise floor by this factor
    NOISE_CEILING = 0.025    # about -32 dBFS; no usable source idles above this
    DIGITAL_SILENCE = 1e-5
    WINDOW_FRAMES = 250      # 5 s of 20 ms frames

    def __init__(self) -> None:
        self._recent: deque[float] = deque(maxlen=self.WINDOW_FRAMES)

    @property
    def noise(self) -> float:
        """The current floor estimate; 0.0 until something has been heard."""
        if not self._recent:
            return 0.0
        return min(min(self._recent), self.NOISE_CEILING)

    def active(self, level: float) -> bool:
        if level < self.DIGITAL_SILENCE:
            return False
        self._recent.append(level)
        return level > max(self.ABSOLUTE_FLOOR, self.noise * self.RATIO)


class SpeakerTimeline:
    """Per-frame activity of the two sources, indexed by session audio time."""

    def __init__(self) -> None:
        self._frames: deque[tuple[float, bool, bool]] = deque()  # (end_ms, far, near)
        self._far_gate = LevelGate()
        self._near_gate = LevelGate()
        self.position_ms = 0.0

    def reset(self) -> None:
        """A new socket starts a new audio clock. The noise floors carry over."""
        self._frames.clear()
        self.position_ms = 0.0

    def add(self, duration_ms: float, levels: tuple[float, float] | None) -> None:
        """Account for one frame sent to the model.

        `levels` is (far, near) RMS in 0..1, or None when the caller has no
        per-source measurement — the clock still advances so later frames stay
        aligned, and the frame counts for neither side.
        """
        self.position_ms += duration_ms
        if levels is None:
            far_active = near_active = False
        else:
            far_level, near_level = levels
            far_active = self._far_gate.active(far_level)
            near_active = self._near_gate.active(near_level)
        self._frames.append((self.position_ms, far_active, near_active))
        horizon = self.position_ms - HISTORY_MS
        while self._frames and self._frames[0][0] < horizon:
            self._frames.popleft()

    def speaker(self, start_ms: float, end_ms: float) -> str | None:
        """ME, THEM or BOTH for the audio in [start_ms, end_ms].

        None when neither source was active in the window, which means there is
        no measurement to report — the caller must not turn that into a guess.
        """
        far_frames = near_frames = 0
        for frame_end_ms, far_active, near_active in self._frames:
            if frame_end_ms <= start_ms:
                continue
            if frame_end_ms > end_ms:
                break
            far_frames += far_active
            near_frames += near_active
        total = far_frames + near_frames
        if total == 0:
            return None
        far_share = far_frames / total
        if far_share >= ONE_SIDED_SHARE:
            return THEM
        if far_share <= 1.0 - ONE_SIDED_SHARE:
            return ME
        return BOTH
