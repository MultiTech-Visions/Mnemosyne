"""The one summary renderer, and escaping of model-supplied text."""

from __future__ import annotations

import time

import pytest

from mnemosyne import summary


def item(text, *, detail=None, severity=None, emoji=None):
    return {"id": 1, "created_at": time.time(), "text": text,
            "detail": detail, "severity": severity, "emoji": emoji}


class TestOneRendererManySections:
    def test_sections_are_built_from_kinds(self):
        sections = summary.build_sections(["task", "topic"], {"task": [item("A")], "topic": []})
        assert [section.title for section in sections] == ["Tasks", "Topics"]
        assert sections[0].severity_label == "Priority"
        assert sections[1].severity_label == "Importance"

    def test_thoughts_have_no_severity_column(self):
        section, = summary.build_sections(["thought"], {"thought": [item("A thought")]})
        assert section.severity_label is None

    def test_an_unknown_kind_is_refused(self):
        with pytest.raises(ValueError):
            summary.build_sections(["sandwich"], {})

    def test_the_same_renderer_covers_single_and_combined(self):
        items = {"task": [item("A task", severity="high")],
                 "topic": [item("A topic", severity="low")],
                 "thought": [item("A thought", emoji="💭")]}
        single = summary.render_html(summary.build_sections(["task"], items), title="Tasks")
        combined = summary.render_html(summary.build_sections(["task", "topic", "thought"], items),
                                       title="All")
        assert "A task" in single and "A topic" not in single
        assert all(text in combined for text in ("A task", "A topic", "A thought"))

    def test_empty_sections_say_so(self):
        html = summary.render_html(summary.build_sections(["task"], {"task": []}), title="Tasks")
        assert "No tasks captured." in html

    def test_the_emotion_header_is_included_when_given(self):
        html = summary.render_html(
            summary.build_sections(["task"], {"task": []}),
            title="All",
            emotion={"primary_emotion": "focused", "intensity": 0.62, "emoji": "🧐", "advice": "carry on"},
        )
        assert "Focused" in html and "62% intensity" in html and "carry on" in html


class TestEscaping:
    """Everything in a summary came from a model listening to a room."""

    def test_markup_in_item_text_is_escaped(self):
        html = summary.render_html(
            summary.build_sections(["task"], {"task": [item("<script>alert(1)</script>")]}),
            title="Tasks",
        )
        assert "<script>alert(1)</script>" not in html
        assert "&lt;script&gt;" in html

    def test_markup_in_details_and_title_is_escaped(self):
        html = summary.render_html(
            summary.build_sections(["task"], {"task": [item("ok", detail="<img onerror=x>")]}),
            title="<b>title</b>",
        )
        assert "<img onerror=x>" not in html
        assert "<b>title</b>" not in html

    def test_markup_in_the_emotion_block_is_escaped(self):
        html = summary.render_html(
            summary.build_sections(["task"], {"task": []}),
            title="All",
            emotion={"primary_emotion": "<i>calm</i>", "intensity": 0.1,
                     "emoji": "😌", "advice": "<script>x</script>"},
        )
        assert "<i>calm</i>" not in html and "<script>x</script>" not in html


class TestWriting:
    def test_a_file_is_written_and_named_after_its_sections(self, tmp_path):
        path = summary.write_summary(
            tmp_path / "exports",
            summary.build_sections(["task", "topic"], {"task": [item("A")], "topic": []}),
            title="Summary",
        )
        assert path.exists()
        assert "task-topic" in path.name
        assert path.read_text(encoding="utf-8").startswith("<!doctype html>")


class TestSmtp:
    def test_sending_without_configuration_raises_a_useful_error(self, monkeypatch):
        for key in ("SMTP_HOST", "SMTP_USER", "SMTP_PASSWORD", "SUMMARY_EMAIL_TO"):
            monkeypatch.delenv(key, raising=False)
        assert summary.smtp_configured() is False
        with pytest.raises(RuntimeError, match="SMTP is not configured"):
            summary.send_summary("subject", "<p>body</p>")
