"""Tool dispatch, and the no-silent-defaults rule at the model boundary."""

from __future__ import annotations

import pytest

from mnemosyne import enrich, tools
from mnemosyne.tools import ToolContext, ToolPayloadError


@pytest.fixture
def ctx(store, broadcasts):
    return ToolContext(store=store, broadcast=broadcasts, session_id="sess_test")


class TestDispatchMap:
    def test_every_tool_is_reachable_by_name(self):
        assert set(tools.DISPATCH) == {tool.name for tool in tools.TOOLS}

    def test_schemas_are_the_flat_ga_function_shape(self):
        for schema in tools.schemas():
            assert schema["type"] == "function"
            assert isinstance(schema["name"], str) and schema["name"]
            assert schema["parameters"]["type"] == "object"
            # Required fields must actually exist in properties.
            for name in schema["parameters"].get("required", []):
                assert name in schema["parameters"]["properties"]

    async def test_unknown_tool_is_reported_not_raised(self, ctx):
        result = await tools.dispatch("no_such_tool", {}, ctx)
        assert result["ok"] is False and "unknown tool" in result["error"]


class TestRequiredFields:
    async def test_missing_required_field_is_rejected(self, ctx):
        result = await tools.dispatch("add_task", {"priority": "high"}, ctx)
        assert result["ok"] is False
        assert "task_text" in result["error"]
        assert await ctx.store.list_items("task") == []

    async def test_empty_required_field_is_rejected(self, ctx):
        result = await tools.dispatch("add_task", {"task_text": "   "}, ctx)
        assert result["ok"] is False
        assert await ctx.store.list_items("task") == []

    async def test_out_of_range_intensity_is_rejected(self, ctx):
        result = await tools.dispatch(
            "update_emotion_analysis", {"primary_emotion": "calm", "emotion_intensity": 4.2}, ctx
        )
        assert result["ok"] is False
        assert await ctx.store.get_emotion() is None

    async def test_bad_enum_is_rejected_rather_than_defaulted(self, ctx):
        result = await tools.dispatch(
            "add_task", {"task_text": "Ship the thing", "priority": "URGENT!!"}, ctx
        )
        assert result["ok"] is False
        assert "priority" in result["error"]
        assert await ctx.store.list_items("task") == []

    async def test_wrong_type_is_rejected(self, ctx):
        result = await tools.dispatch("add_task", {"task_text": 42}, ctx)
        assert result["ok"] is False and "string" in result["error"]

    def test_require_raises_on_missing(self):
        with pytest.raises(ToolPayloadError):
            tools.require({}, "x", "t")


class TestOptionalFieldsUseExplicitFallbacks:
    async def test_absent_priority_is_inferred(self, ctx):
        await tools.dispatch("add_task", {"task_text": "Send the contract urgently"}, ctx)
        item, = await ctx.store.list_items("task")
        assert item["severity"] == "high"

    async def test_given_priority_wins_over_inference(self, ctx):
        await tools.dispatch("add_task", {"task_text": "Send the contract urgently",
                                          "priority": "low"}, ctx)
        item, = await ctx.store.list_items("task")
        assert item["severity"] == "low"

    async def test_absent_emoji_and_advice_come_from_the_maps(self, ctx):
        await tools.dispatch(
            "update_emotion_analysis", {"primary_emotion": "frustrated", "emotion_intensity": 0.8}, ctx
        )
        emotion = await ctx.store.get_emotion()
        assert emotion["emoji"] == enrich.EMOTION_EMOJI["frustrated"]
        assert emotion["advice"] == enrich.EMOTION_ADVICE["frustrated"]

    async def test_unknown_emotion_still_lands_with_neutral_fallbacks(self, ctx):
        await tools.dispatch(
            "update_emotion_analysis", {"primary_emotion": "wistful", "emotion_intensity": 0.3}, ctx
        )
        emotion = await ctx.store.get_emotion()
        assert emotion["primary_emotion"] == "wistful"
        assert emotion["emoji"] == enrich.DEFAULT_EMOJI


class TestBehaviour:
    async def test_task_text_is_cleaned(self, ctx):
        await tools.dispatch("add_task", {"task_text": "so um we need to send the invoice"}, ctx)
        item, = await ctx.store.list_items("task")
        assert item["text"] == "Send the invoice"

    async def test_duplicate_tasks_are_suppressed(self, ctx):
        await tools.dispatch("add_task", {"task_text": "Send the Q3 invoice to Acme"}, ctx)
        result = await tools.dispatch("add_task", {"task_text": "Send Acme the Q3 invoice"}, ctx)
        assert result["skipped"] == "duplicate"
        assert len(await ctx.store.list_items("task")) == 1

    async def test_distinct_tasks_both_land(self, ctx):
        await tools.dispatch("add_task", {"task_text": "Send the Q3 invoice to Acme"}, ctx)
        await tools.dispatch("add_task", {"task_text": "Book the venue for the offsite"}, ctx)
        assert len(await ctx.store.list_items("task")) == 2

    async def test_thought_gets_a_keyword_emoji_and_recent_history(self, ctx, broadcasts):
        for i in range(7):
            await tools.dispatch(
                "what_was_i_talking_about",
                {"point": f"The budget for quarter {i}", "context": "before the tangent"},
                ctx,
            )
        item, = (await ctx.store.list_items("thought", limit=1))
        assert item["emoji"] == "💰"
        last = broadcasts.sent[-1]
        assert len(last["recent"]) == tools.THOUGHT_HISTORY

    async def test_continue_waiting_is_a_no_op(self, ctx, broadcasts):
        result = await tools.dispatch("continue_waiting", {"keep_waiting": True}, ctx)
        assert result["ok"] is True
        assert broadcasts.sent[-1] == {"type": "waiting"}
        assert await ctx.store.all_items() == {"task": [], "topic": [], "thought": []}

    async def test_continue_waiting_rejects_a_non_boolean(self, ctx):
        result = await tools.dispatch("continue_waiting", {"keep_waiting": "yes"}, ctx)
        assert result["ok"] is False

    async def test_adding_an_item_broadcasts_it(self, ctx, broadcasts):
        await tools.dispatch("add_topic", {"topic_text": "Q3 hiring plan",
                                           "importance": "high"}, ctx)
        message = broadcasts.sent[-1]
        assert message["type"] == "item_added"
        assert message["kind"] == "topic"
        assert message["item"]["severity"] == "high"
