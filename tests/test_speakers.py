"""Speaker labels measured from per-source levels, not guessed from voices."""

from __future__ import annotations

from mnemosyne.speakers import BOTH, ME, THEM, LevelGate, SpeakerTimeline

FRAME_MS = 20.0
SPEECH = 0.12     # a normal speaking level
ROOM = 0.006      # a fairly noisy microphone at rest
SILENT = 0.0      # loopback with nothing playing is exact digital silence


def feed(timeline, seconds, far, near):
    for _ in range(int(seconds * 1000 / FRAME_MS)):
        timeline.add(FRAME_MS, (far, near))


class TestLabels:
    def test_far_end_alone_is_them(self):
        timeline = SpeakerTimeline()
        feed(timeline, 1.0, SILENT, ROOM)
        feed(timeline, 3.0, SPEECH, ROOM)
        assert timeline.speaker(1000, 4000) == THEM

    def test_microphone_alone_is_me(self):
        timeline = SpeakerTimeline()
        feed(timeline, 1.0, SILENT, ROOM)
        feed(timeline, 3.0, SILENT, SPEECH)
        assert timeline.speaker(1000, 4000) == ME

    def test_overlap_is_both(self):
        timeline = SpeakerTimeline()
        feed(timeline, 1.0, SILENT, ROOM)
        feed(timeline, 2.0, SPEECH, SPEECH)
        assert timeline.speaker(1000, 3000) == BOTH

    def test_a_turn_split_between_the_two_is_both(self):
        timeline = SpeakerTimeline()
        feed(timeline, 1.0, SILENT, ROOM)
        feed(timeline, 2.0, SPEECH, ROOM)
        feed(timeline, 2.0, SILENT, SPEECH)
        assert timeline.speaker(1000, 5000) == BOTH

    def test_a_short_interjection_does_not_flip_the_turn(self):
        """ "Mm-hm" from the user during a long answer from them is still their turn."""
        timeline = SpeakerTimeline()
        feed(timeline, 1.0, SILENT, ROOM)
        feed(timeline, 5.0, SPEECH, ROOM)
        feed(timeline, 0.4, SPEECH, SPEECH)
        feed(timeline, 3.0, SPEECH, ROOM)
        assert timeline.speaker(1000, 9400) == THEM

    def test_only_the_window_asked_about_counts(self):
        timeline = SpeakerTimeline()
        feed(timeline, 1.0, SILENT, ROOM)
        feed(timeline, 2.0, SPEECH, ROOM)   # 1000-3000 them
        feed(timeline, 1.0, SILENT, ROOM)
        feed(timeline, 2.0, SILENT, SPEECH)  # 4000-6000 me
        assert timeline.speaker(1000, 3000) == THEM
        assert timeline.speaker(4000, 6000) == ME


class TestNoMeasurement:
    def test_silence_on_both_sides_is_not_a_guess(self):
        timeline = SpeakerTimeline()
        feed(timeline, 3.0, SILENT, ROOM)
        assert timeline.speaker(0, 3000) is None

    def test_frames_without_levels_advance_the_clock_but_label_nobody(self):
        timeline = SpeakerTimeline()
        for _ in range(50):
            timeline.add(FRAME_MS, None)
        assert timeline.position_ms == 1000
        assert timeline.speaker(0, 1000) is None

    def test_a_window_before_any_audio_is_unknown(self):
        assert SpeakerTimeline().speaker(0, 1000) is None


class TestNoiseFloor:
    def test_a_noisy_microphone_does_not_count_as_the_user_talking(self):
        """The reason the gate is adaptive: mic hiss well above a fixed threshold."""
        timeline = SpeakerTimeline()
        noisy_room = 0.02
        feed(timeline, 2.0, SILENT, noisy_room)
        feed(timeline, 4.0, SPEECH, noisy_room)
        assert timeline.speaker(2000, 6000) == THEM

    def test_pauses_between_words_keep_the_floor_on_the_room(self):
        gate = LevelGate()
        for _ in range(60):          # a minute of speech with a short pause each second
            assert all(gate.active(SPEECH) for _ in range(45))
            assert not any(gate.active(ROOM) for _ in range(5))
        assert gate.noise == ROOM

    def test_digital_silence_is_never_speech_and_teaches_nothing(self):
        gate = LevelGate()
        gate.active(ROOM)
        floor = gate.noise
        assert gate.active(0.0) is False
        assert gate.noise == floor

    def test_a_source_first_heard_mid_speech_is_not_mistaken_for_noise(self):
        """The far end idles at digital zero, so the first thing heard is a voice."""
        gate = LevelGate()
        for _ in range(100):
            gate.active(0.0)
        assert all(gate.active(SPEECH) for _ in range(500))  # ten seconds, no pause at all

    def test_the_floor_follows_the_room_when_the_room_gets_louder(self):
        gate = LevelGate()
        for _ in range(100):
            gate.active(ROOM)
        fan = 0.02
        results = [gate.active(fan) for _ in range(400)]
        assert results[0] is True          # at first the fan clears the old floor
        assert not any(results[-100:])     # a few seconds on, it is the floor
        assert gate.active(SPEECH) is True


class TestClock:
    def test_reset_restarts_the_clock_for_a_new_socket(self):
        timeline = SpeakerTimeline()
        feed(timeline, 1.0, SILENT, ROOM)
        feed(timeline, 2.0, SPEECH, ROOM)
        timeline.reset()
        assert timeline.position_ms == 0
        assert timeline.speaker(0, 3000) is None
        feed(timeline, 2.0, SILENT, SPEECH)
        assert timeline.speaker(0, 2000) == ME

    def test_old_history_is_dropped(self):
        timeline = SpeakerTimeline()
        feed(timeline, 2.0, SPEECH, ROOM)
        feed(timeline, 11 * 60, SILENT, ROOM)
        assert timeline.speaker(0, 2000) is None
        assert len(timeline._frames) <= 10 * 60 * 50 + 1
