"""The after-the-call debrief: one request out, one validated structure back."""

from __future__ import annotations

import json
import time

import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

from mnemosyne import debrief
from mnemosyne.debrief import DebriefError
from mnemosyne.store import KINDS

NOW = time.mktime((2026, 12, 22, 15, 30, 0, 0, 0, -1))

GOOD = {
    "headline": "Acme discovery call",
    "rundown": "Acme loses two days a month to manual reconciliation. A quote is due Friday.",
    "key_points": ["Two days a month lost", "Budget approved for Q1"],
    "follow_ups": [
        {"action": "Send the revised quote", "owner": "You", "importance": "high",
         "deadline": 'Fri 25 Dec ("by Friday")', "why": "Their budget meeting is Monday"},
        {"action": "Share the security questionnaire", "owner": "Dana", "importance": "medium",
         "deadline": None, "why": None},
    ],
}


def item(kind, text, *, detail=None, severity=None, data=None, at=NOW):
    return {"id": 1, "kind": kind, "created_at": at, "text": text, "detail": detail,
            "severity": severity, "emoji": None, "data": data}


def captured():
    items = {kind: [] for kind in KINDS}
    items["utterance"] = [
        item("utterance", "We lose two days a month reconciling by hand.", data={"speaker": "them"}),
        item("utterance", "I can get you a quote by Friday.", data={"speaker": "me"}, at=NOW + 5),
        item("utterance", "crosstalk", data={"speaker": "both"}, at=NOW + 9),
        item("utterance", "unlabelled", data={"speaker": None}, at=NOW + 12),
    ]
    items["topic"] = [item("topic", "Reconciliation pain", detail="manual, two days", severity="high")]
    items["task"] = [
        item("task", "Send the quote", detail="for budget meeting", severity="high",
             data={"owner": "me", "deadline": "by Friday"}),
        item("task", "A task from an older build", severity="low", data=None),
    ]
    items["advice"] = [item("advice", "We take that off your plate.", detail="two days a month",
                            data={"signal": "pain_point", "key_points": ["a", "b"]})]
    return items


def api_reply(debrief_json, *, status="completed", extra_output=()):
    return {
        "id": "resp_1",
        "status": status,
        "output": [
            *extra_output,
            {"type": "message", "role": "assistant", "status": "completed",
             "content": [{"type": "output_text", "text": json.dumps(debrief_json)}]},
        ],
    }


class TestRequest:
    def _body(self, items=None, context="Discovery call with Acme."):
        return debrief.build_request("gpt-test", items or captured(), session_context=context, now=NOW)

    def test_it_asks_for_strict_structured_output(self):
        fmt = self._body()["text"]["format"]
        assert fmt["type"] == "json_schema" and fmt["strict"] is True
        assert fmt["schema"] is debrief.SCHEMA

    def test_the_schema_meets_strict_mode_rules(self):
        """Every object: all properties required, no extras. Optional means nullable."""
        def check(node):
            if node.get("type") == "object":
                assert node["additionalProperties"] is False
                assert set(node["required"]) == set(node["properties"])
                for child in node["properties"].values():
                    check(child)
            if node.get("type") == "array":
                check(node["items"])
        check(debrief.SCHEMA)
        follow_up = debrief.SCHEMA["properties"]["follow_ups"]["items"]["properties"]
        assert follow_up["deadline"]["type"] == ["string", "null"]
        assert follow_up["importance"]["enum"] == ["high", "medium", "low"]

    def test_the_transcript_goes_in_with_speakers_in_spoken_order(self):
        user_message = self._body()["input"][1]["content"]
        lines = [line for line in user_message.splitlines() if line.startswith("[")]
        assert [line.split("] ")[1].split(":")[0] for line in lines] == \
            ["OTHER PARTY", "USER", "BOTH", "UNKNOWN"]
        assert "We lose two days a month reconciling by hand." in user_message

    def test_captured_notes_go_in_with_owner_and_deadline(self):
        user_message = self._body()["input"][1]["content"]
        assert "TASK [high]: Send the quote | owner: me | deadline: by Friday | context: for budget meeting" in user_message
        assert "TASK [low]: A task from an older build" in user_message
        assert "TOPIC [high]: Reconciliation pain — manual, two days" in user_message
        assert "SALES NOTE [pain_point]" in user_message

    def test_today_and_the_users_context_are_given(self):
        user_message = self._body()["input"][1]["content"]
        assert "TODAY: Tuesday 22 December 2026" in user_message
        assert "Discovery call with Acme." in user_message
        assert "(none given)" in self._body(context="  ")["input"][1]["content"]

    def test_no_transcript_is_said_plainly_not_hidden(self):
        items = captured()
        items["utterance"] = []
        assert "(no transcript was kept" in self._body(items)["input"][1]["content"]

    def test_the_instructions_forbid_inventing_deadlines(self):
        system = self._body()["input"][0]
        assert system["role"] == "system"
        assert "Never invent a deadline" in system["content"]


class TestParsing:
    def test_a_completed_reply_yields_the_debrief(self):
        assert debrief.parse_response(api_reply(GOOD)) == GOOD

    def test_reasoning_items_before_the_message_are_skipped(self):
        reply = api_reply(GOOD, extra_output=[{"type": "reasoning", "summary": []}])
        assert debrief.parse_response(reply)["headline"] == "Acme discovery call"

    def test_a_truncated_reply_is_an_error_not_half_a_debrief(self):
        reply = {"status": "incomplete", "incomplete_details": {"reason": "max_output_tokens"}, "output": []}
        with pytest.raises(DebriefError, match="max_output_tokens"):
            debrief.parse_response(reply)

    def test_a_refusal_is_reported_as_one(self):
        reply = {"status": "completed", "output": [{"type": "message", "content": [
            {"type": "refusal", "refusal": "I cannot help with that."}]}]}
        with pytest.raises(DebriefError, match="I cannot help with that"):
            debrief.parse_response(reply)

    def test_a_failed_reply_carries_the_api_message(self):
        reply = {"status": "failed", "error": {"message": "server exploded"}, "output": []}
        with pytest.raises(DebriefError, match="server exploded"):
            debrief.parse_response(reply)

    def test_a_reply_with_no_text_is_an_error(self):
        with pytest.raises(DebriefError, match="no text"):
            debrief.parse_response({"status": "completed", "output": []})

    @pytest.mark.parametrize("broken", [
        {**GOOD, "follow_ups": [{**GOOD["follow_ups"][0], "importance": "urgent"}]},
        {**GOOD, "follow_ups": [{k: v for k, v in GOOD["follow_ups"][0].items() if k != "deadline"}]},
        {**GOOD, "follow_ups": [{**GOOD["follow_ups"][0], "owner": ""}]},
        {**GOOD, "key_points": "not a list"},
        {k: v for k, v in GOOD.items() if k != "rundown"},
    ])
    def test_a_reply_off_the_schema_is_rejected_not_patched_up(self, broken):
        with pytest.raises(DebriefError):
            debrief.parse_response(api_reply(broken))


@pytest.fixture
async def fake_openai(monkeypatch):
    """Stands in for POST https://api.openai.com/v1/responses."""
    calls: list[dict] = []
    reply: dict = {"status": 200, "body": api_reply(GOOD)}

    async def handler(request: web.Request) -> web.Response:
        calls.append({"auth": request.headers.get("Authorization"), "body": await request.json()})
        return web.json_response(reply["body"], status=reply["status"])

    app = web.Application()
    app.router.add_post("/v1/responses", handler)
    server = TestServer(app)
    await server.start_server()
    monkeypatch.setattr(debrief, "RESPONSES_URL", str(server.make_url("/v1/responses")))
    try:
        yield calls, reply
    finally:
        await server.close()


class TestGenerate:
    async def test_one_request_with_the_key_on_the_header(self, fake_openai):
        calls, _ = fake_openai
        result = await debrief.generate("sk-test", "gpt-test", captured(), session_context="")
        assert result == GOOD
        assert len(calls) == 1
        assert calls[0]["auth"] == "Bearer sk-test"
        assert calls[0]["body"]["model"] == "gpt-test"

    async def test_an_http_error_surfaces_the_apis_own_message(self, fake_openai):
        _, reply = fake_openai
        reply["status"] = 404
        reply["body"] = {"error": {"message": "The model `gpt-test` does not exist"}}
        with pytest.raises(DebriefError, match="HTTP 404.*does not exist"):
            await debrief.generate("sk-test", "gpt-test", captured(), session_context="")

    async def test_no_key_is_refused_before_any_request(self, fake_openai):
        calls, _ = fake_openai
        with pytest.raises(DebriefError, match="OPENAI_API_KEY"):
            await debrief.generate(None, "gpt-test", captured(), session_context="")
        assert calls == []

    async def test_nothing_captured_is_refused_before_any_request(self, fake_openai):
        calls, _ = fake_openai
        with pytest.raises(DebriefError, match="Nothing has been captured"):
            await debrief.generate("sk-test", "gpt-test", {kind: [] for kind in KINDS}, session_context="")
        assert calls == []
