"""Roles: one registry drives settings, tools, instructions and the UI toggles."""

from __future__ import annotations

import pytest

from mnemosyne import roles, tools
from mnemosyne.prompt import SPEAKER_NOTES, build_instructions
from mnemosyne.store import DEFAULT_SETTINGS

NO_BRIEFINGS = {"sales": ""}


def instructions(enabled, *, context="", briefings=NO_BRIEFINGS):
    return build_instructions(frozenset(enabled), session_context=context, briefings=briefings)


class TestRegistry:
    def test_keys_are_unique(self):
        assert len(roles.BY_KEY) == len(roles.ROLES)

    def test_every_role_with_instructions_has_a_tool_and_names_it(self):
        """A prompt section that describes a tool the model is never given is a bug."""
        for role in roles.ROLES:
            names = [tool.name for tool in tools.TOOLS if tool.role == role.key]
            if role.instructions:
                assert names, f"{role.key} has instructions but no tool"
                for name in names:
                    assert f"`{name}`" in role.instructions
            else:
                assert names == []

    def test_the_ui_description_covers_every_role(self):
        described = roles.describe()
        assert [entry["key"] for entry in described] == [role.key for role in roles.ROLES]
        assert all(entry["setting"] in DEFAULT_SETTINGS for entry in described)

    def test_enabled_roles_come_from_the_settings_flags(self):
        settings = {**DEFAULT_SETTINGS, "role_sales": False, "role_emotion": False}
        assert roles.enabled_from(settings) == roles.ALL_KEYS - {"sales", "emotion"}

    def test_a_settings_dict_missing_a_flag_is_an_error_not_a_default(self):
        partial = {key: value for key, value in DEFAULT_SETTINGS.items() if key != "role_sales"}
        with pytest.raises(KeyError):
            roles.enabled_from(partial)

    def test_a_flag_that_is_not_a_boolean_is_refused(self):
        with pytest.raises(ValueError, match="role_sales"):
            roles.enabled_from({**DEFAULT_SETTINGS, "role_sales": "yes"})


class TestInstructions:
    def test_a_role_that_is_off_contributes_no_words(self):
        text = instructions({"topics"})
        assert "`add_topic`" in text
        for absent in ("`add_task`", "`suggest_sales_point`", "`update_emotion_analysis`",
                       "`what_was_i_talking_about`", "# Sales Advisor"):
            assert absent not in text

    def test_the_no_op_and_the_speaker_notes_are_always_explained(self):
        for enabled in ({"topics"}, roles.ALL_KEYS, set()):
            text = instructions(enabled)
            assert "`continue_waiting`" in text
            for note in SPEAKER_NOTES.values():
                assert note in text

    def test_the_sales_advisor_is_told_to_listen_to_the_other_party_only(self):
        text = instructions({"sales"})
        assert "# Sales Advisor" in text
        assert "Never fire on a turn marked USER" in text
        assert "key_points" in text and "six words" in text

    def test_a_briefing_is_included_only_while_its_role_is_on(self):
        briefings = {"sales": "We sell reconciliation software at 40 a seat."}
        assert "40 a seat" in instructions({"sales"}, briefings=briefings)
        assert "# Sales Briefing" in instructions({"sales"}, briefings=briefings)
        assert "40 a seat" not in instructions({"topics"}, briefings=briefings)

    def test_an_empty_briefing_adds_no_heading(self):
        assert "# Sales Briefing" not in instructions({"sales"})

    def test_session_context_is_its_own_section(self):
        text = instructions({"topics"}, context="Discovery call with Acme.")
        assert "# Session Context\n\nDiscovery call with Acme." in text
        assert "# Session Context" not in instructions({"topics"})

    def test_a_missing_briefing_for_an_enabled_role_is_an_error(self):
        with pytest.raises(KeyError):
            instructions({"sales"}, briefings={})
