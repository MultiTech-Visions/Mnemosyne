"""The logic ported from the old .gs files."""

from __future__ import annotations

import pytest

from mnemosyne import enrich


class TestPriority:
    @pytest.mark.parametrize("text,expected", [
        ("Send the invoice urgently", "high"),
        ("This is blocking the release", "high"),
        ("Fix it eventually, no rush", "low"),
        ("Maybe consider a redesign someday", "low"),
        ("Send the invoice", "medium"),
    ])
    def test_inference(self, text, expected):
        assert enrich.infer_priority(text) == expected

    def test_importance_uses_its_own_vocabulary(self):
        assert enrich.infer_importance("Budget decision for the contract") == "high"
        assert enrich.infer_importance("By the way, the weather") == "low"
        assert enrich.infer_importance("The new dashboard") == "medium"


class TestCleanup:
    @pytest.mark.parametrize("raw,expected", [
        ("so um we need to send the invoice", "Send the invoice"),
        ("and like, I think we should book the venue", "Book the venue"),
        ("uh, you know, basically call the client.", "Call the client"),
        ("Ship it", "Ship it"),
    ])
    def test_task_text(self, raw, expected):
        assert enrich.clean_task_text(raw) == expected

    def test_whitespace_is_collapsed(self):
        assert enrich.clean_text("  too   many\n\nspaces  ") == "Too many spaces"

    def test_nothing_but_filler_cleans_to_empty(self):
        assert enrich.clean_task_text("um, uh, so...") == ""

    def test_a_real_sentence_is_left_alone(self):
        text = "Review the Q3 numbers before Friday"
        assert enrich.clean_text(text) == text


class TestDeduplication:
    def test_reordered_wording_is_a_duplicate(self):
        assert enrich.find_duplicate("Send Acme the Q3 invoice", ["Send the Q3 invoice to Acme"]) == 0

    def test_a_different_subject_is_not(self):
        assert enrich.find_duplicate("Book the offsite venue", ["Send the Q3 invoice to Acme"]) is None

    def test_a_shorter_phrase_matches_the_longer_one_it_is_part_of(self):
        assert enrich.similarity("Budget", "Budget for Q3 hiring") == 1.0

    def test_stop_words_alone_do_not_make_a_match(self):
        assert enrich.similarity("the and of it", "the and of that") == 0.0

    def test_empty_text_never_matches(self):
        assert enrich.find_duplicate("", ["anything"]) is None


class TestEmotionMaps:
    def test_known_emotions_map(self):
        assert enrich.emotion_emoji("Frustrated") == "😤"
        assert enrich.emotion_advice("angry").startswith("Do not reply")

    def test_unknown_emotions_fall_back(self):
        assert enrich.emotion_emoji("wistful") == enrich.DEFAULT_EMOJI
        assert enrich.emotion_advice("wistful") == enrich.DEFAULT_ADVICE

    def test_every_emoji_has_matching_advice(self):
        assert set(enrich.EMOTION_EMOJI) == set(enrich.EMOTION_ADVICE)


class TestThoughtEmoji:
    @pytest.mark.parametrize("text,expected", [
        ("The budget for next quarter", "💰"),
        ("The deadline on Friday", "📅"),
        ("That crash in production", "🐛"),
        ("Something with no keywords at all", "💭"),
    ])
    def test_keyword_mapping(self, text, expected):
        assert enrich.thought_emoji(text) == expected
