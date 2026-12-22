"""The one summary renderer, and escaping of model-supplied text."""

from __future__ import annotations

import time

import pytest

from mnemosyne import summary


def item(text, *, detail=None, severity=None, emoji=None, data=None):
    return {"id": 1, "created_at": time.time(), "text": text,
            "detail": detail, "severity": severity, "emoji": emoji, "data": data}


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


class TestItemData:
    """Whatever a kind keeps in `data` is drawn by the one renderer, per its spec."""

    def test_a_task_shows_who_and_when(self):
        html = summary.render_html(
            summary.build_sections(["task"], {"task": [
                item("Send the quote", severity="high", data={"owner": "me", "deadline": "by Friday"}),
            ]}),
            title="Tasks",
        )
        assert "<b>Who</b> me" in html and "<b>Due</b> by Friday" in html

    def test_an_unowned_task_shows_no_meta_line(self):
        html = summary.render_html(
            summary.build_sections(["task"], {"task": [
                item("Think about it", data={"owner": None, "deadline": None}),
            ]}),
            title="Tasks",
        )
        assert "<div class='meta'>" not in html

    def test_a_task_from_before_data_existed_still_renders(self):
        html = summary.render_html(
            summary.build_sections(["task"], {"task": [item("Old task", data=None)]}), title="Tasks",
        )
        assert "Old task" in html

    def test_a_sales_note_shows_what_they_said_and_the_points(self):
        html = summary.render_html(
            summary.build_sections(["advice"], {"advice": [
                item("We take that off your plate.", detail="two days a month reconciling",
                     data={"signal": "pain_point", "key_points": ["Two days back", "No migration"]}),
            ]}),
            title="Sales",
        )
        assert "They said: two days a month reconciling" in html
        assert "<li>Two days back</li>" in html and "<li>No migration</li>" in html
        assert "pain point" in html

    def test_transcript_lines_name_the_speaker_and_fold_away(self):
        html = summary.render_html(
            summary.build_sections(["utterance"], {"utterance": [
                item("What does it cost?", data={"speaker": "them"}),
                item("Forty a seat.", data={"speaker": "me"}),
                item("mumble", data={"speaker": None}),
            ]}),
            title="Transcript",
        )
        assert "<details>" in html
        assert "Them</b> What does it cost?" in html
        assert "You</b> Forty a seat." in html
        assert "Unknown</b> mumble" in html

    def test_markup_in_data_is_escaped(self):
        html = summary.render_html(
            summary.build_sections(["task", "advice"], {
                "task": [item("ok", data={"owner": "<b>x</b>", "deadline": "<i>y</i>"})],
                "advice": [item("ok", detail="d", data={"signal": "goal", "key_points": ["<script>z</script>"]})],
            }),
            title="t",
        )
        assert "<b>x</b>" not in html and "<i>y</i>" not in html and "<script>z</script>" not in html


class TestDebriefRendering:
    DEBRIEF = {
        "headline": "Acme discovery call",
        "rundown": "Acme wants to cut reconciliation time. Pricing was sent.",
        "key_points": ["Two days a month lost", "Budget approved for Q1"],
        "follow_ups": [
            {"action": "Send the revised quote", "owner": "You", "importance": "high",
             "deadline": 'Fri 25 Dec ("by Friday")', "why": "Needed for their budget meeting"},
            {"action": "Loop in the finance lead", "owner": "Dana", "importance": "low",
             "deadline": None, "why": None},
        ],
    }
    ITEMS = {"topic": [], "advice": [], "utterance": [], "task": [], "thought": []}

    def _html(self):
        sections = summary.debrief_sections(self.DEBRIEF, self.ITEMS)
        return summary.render_html(sections, title="Debrief", overview=self.DEBRIEF)

    def test_follow_ups_come_first_and_reuse_the_task_row(self):
        sections = summary.debrief_sections(self.DEBRIEF, self.ITEMS)
        assert sections[0].kind == "follow_up"
        html = self._html()
        assert "Send the revised quote" in html and ">HIGH<" in html
        assert "<b>Who</b> You" in html
        assert "<b>Due</b> Fri 25 Dec (&quot;by Friday&quot;)" in html
        assert "Needed for their budget meeting" in html

    def test_a_follow_up_without_a_deadline_does_not_invent_one(self):
        html = self._html()
        dana = html[html.index("Loop in the finance lead"):]
        dana = dana[:dana.index("</li>")]
        assert "<b>Who</b> Dana" in dana and "Due" not in dana

    def test_the_rundown_and_key_points_lead_the_page(self):
        html = self._html()
        assert html.index("Acme wants to cut") < html.index("Follow-ups and action items")
        assert "<li>Budget approved for Q1</li>" in html

    def test_follow_ups_have_no_timestamp(self):
        html = self._html()
        follow = html[html.index("Follow-ups and action items"):html.index("Topics")]
        assert "class='time'" not in follow


class TestWriting:
    def test_a_file_is_written_and_named_after_its_sections(self, tmp_path):
        sections = summary.build_sections(["task", "topic"], {"task": [item("A")], "topic": []})
        path = summary.write_summary(
            tmp_path / "exports",
            summary.render_html(sections, title="Summary"),
            slug="-".join(section.kind for section in sections),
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
