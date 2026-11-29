"""酒馆对话补全预设的解析：顺序、开关、上限与报告"""

from __future__ import annotations

import copy
from dataclasses import replace

import pytest

from nekro_agent.services.tavern.limits import MAX_CLEANUP_RULES
from nekro_agent.services.tavern.rp_preset import (
    MAX_SEGMENTS,
    RpPresetRejected,
    notes_for,
    parse_preset,
)
from tests.rp_preset_fixtures import custom, standard_preset, with_prompts


class TestOrderAndSwitches:
    def test_uses_the_longest_order_and_keeps_switches(self) -> None:
        segments, _rules, _notes = parse_preset(standard_preset())

        identifiers = [segment.identifier for segment in segments]
        assert identifiers[:12] == [
            "main",
            "worldInfoBefore",
            "personaDescription",
            "charDescription",
            "charPersonality",
            "scenario",
            "enhanceDefinitions",
            "nsfw",
            "worldInfoAfter",
            "dialogueExamples",
            "chatHistory",
            "jailbreak",
        ]
        assert identifiers[-1] == "orphanNote"
        by_id = {segment.identifier: segment for segment in segments}
        assert by_id["main"].enabled is True
        assert by_id["enhanceDefinitions"].enabled is False
        assert by_id["nsfw"].enabled is False
        # prompts 里有、顺序表里没有：排最后且关闭
        assert by_id["orphanNote"].enabled is False

    def test_placeholder_content_is_not_saved(self) -> None:
        raw = standard_preset()
        for prompt in raw["prompts"]:
            if prompt["identifier"] == "chatHistory":
                prompt["content"] = "SHOULD_NOT_BE_SAVED"
        segments, _rules, _notes = parse_preset(raw)

        chat_history = next(segment for segment in segments if segment.identifier == "chatHistory")
        assert chat_history.marker is True
        assert chat_history.content == ""

    def test_role_and_depth_are_normalized(self) -> None:
        prompts = [
            custom("main", "MAIN"),
            {
                "identifier": "chatHistory",
                "name": "Chat History",
                "role": 0,
                "content": "",
                "marker": True,
                "injection_position": 0,
                "injection_depth": 0,
                "injection_order": 100,
            },
            {
                "identifier": "depth",
                "name": "Depth",
                "role": 2,
                "content": "DEPTH",
                "marker": False,
                "injection_position": 1,
                "injection_depth": 3,
                "injection_order": 20,
            },
        ]
        order = [
            {"identifier": "main", "enabled": True},
            {"identifier": "chatHistory", "enabled": True},
            {"identifier": "depth", "enabled": True},
        ]
        segments, _rules, _notes = parse_preset(with_prompts(prompts, order))

        by_id = {segment.identifier: segment for segment in segments}
        assert by_id["depth"].role == "assistant"
        assert by_id["depth"].position == "in_chat"
        assert by_id["depth"].depth == 3
        assert by_id["main"].position == "relative"


_ST_DEFAULT_IDS = [
    "main",
    "worldInfoBefore",
    "personaDescription",
    "charDescription",
    "charPersonality",
    "scenario",
    "enhanceDefinitions",
    "nsfw",
    "worldInfoAfter",
    "dialogueExamples",
    "chatHistory",
    "jailbreak",
]


def _two_orders(factory: list[dict[str, object]], user: list[dict[str, object]], *, user_id: object = 100001) -> dict:
    prompts = [custom(identifier, f"BODY_{identifier}") for identifier in _ST_DEFAULT_IDS]
    prompts += [custom("myStyle", "MY_STYLE"), custom("myTail", "MY_TAIL")]
    return {
        "prompts": prompts,
        "prompt_order": [
            {"character_id": 100000, "order": factory},
            {"character_id": user_id, "order": user},
        ],
    }


def _factory_order() -> list[dict[str, object]]:
    return [{"identifier": identifier, "enabled": identifier != "enhanceDefinitions"} for identifier in _ST_DEFAULT_IDS]


class TestOrderChoice:
    """酒馆对话补全实际用的是全局顺序 character_id 100001；100000 是出厂默认"""

    def test_equal_length_uses_the_global_order(self) -> None:
        # 用户在酒馆里关掉了 nsfw 与 jailbreak，没有增删段：两份等长
        user = [
            {"identifier": identifier, "enabled": identifier not in ("enhanceDefinitions", "nsfw", "jailbreak")}
            for identifier in _ST_DEFAULT_IDS
        ]
        segments, _rules, notes = parse_preset(_two_orders(_factory_order(), user))

        enabled = {segment.identifier for segment in segments if segment.enabled}
        assert "nsfw" not in enabled
        assert "jailbreak" not in enabled
        by_kind = {str(note["kind"]): str(note["text"]) for note in notes}
        assert "100001" in by_kind["prompt_order"]
        assert "全局顺序" in by_kind["prompt_order"]

    def test_shorter_global_order_still_wins(self) -> None:
        user = [
            {"identifier": identifier, "enabled": True}
            for identifier in ("main", "myStyle", "charDescription", "chatHistory", "myTail")
        ]
        segments, _rules, _notes = parse_preset(_two_orders(_factory_order(), user))

        enabled = [segment.identifier for segment in segments if segment.enabled]
        assert enabled == ["main", "myStyle", "charDescription", "chatHistory", "myTail"]

    def test_global_order_id_given_as_a_string_is_recognized(self) -> None:
        user = [{"identifier": identifier, "enabled": identifier != "nsfw"} for identifier in _ST_DEFAULT_IDS[:11]]
        segments, _rules, _notes = parse_preset(_two_orders(_factory_order(), user, user_id="100001"))

        assert "nsfw" not in {segment.identifier for segment in segments if segment.enabled}

    def test_without_a_global_order_the_longest_wins_and_ties_take_the_later_one(self) -> None:
        later = [{"identifier": identifier, "enabled": identifier != "main"} for identifier in _ST_DEFAULT_IDS]
        segments, _rules, notes = parse_preset(_two_orders(_factory_order(), later, user_id=7))

        by_id = {segment.identifier: segment for segment in segments}
        assert by_id["main"].enabled is False
        by_kind = {str(note["kind"]): str(note["text"]) for note in notes}
        assert "没有酒馆的全局顺序" in by_kind["prompt_order"]
        assert "character_id 7" in by_kind["prompt_order"]

        shorter = later[:11]
        segments, _rules, _notes = parse_preset(_two_orders(_factory_order(), shorter, user_id=7))
        assert {segment.identifier: segment for segment in segments}["main"].enabled is True


class TestRegexCap:
    def _with_scripts(self, count: int) -> dict:
        raw = standard_preset()
        raw["extensions"]["regex_scripts"] = [
            {"scriptName": f"r{index}", "findRegex": f"/x{index}y/g", "replaceString": "", "placement": [2]}
            for index in range(count)
        ]
        return raw

    def test_scripts_are_capped_like_cards_and_the_report_says_so(self) -> None:
        raw = self._with_scripts(MAX_CLEANUP_RULES + 30)
        segments, rules, notes = parse_preset(raw)

        assert len(rules) == MAX_CLEANUP_RULES
        assert [rule["name"] for rule in rules[:2]] == ["r0", "r1"]
        by_kind = {str(note["kind"]): str(note["text"]) for note in notes}
        assert "30 条已丢弃" in by_kind["regex_truncated"]
        # 详情页现算的报告也说明截过
        recomputed = {str(note["kind"]) for note in notes_for(segments, rules, raw)}
        assert "regex_truncated" in recomputed

    def test_a_huge_script_list_does_not_convert_every_script(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from nekro_agent.services.tavern import rp_preset as rp_preset_module

        calls: list[int] = []
        original = rp_preset_module.rule_from_st_script

        def counted(script: dict) -> dict:
            calls.append(1)
            return original(script)

        monkeypatch.setattr(rp_preset_module, "rule_from_st_script", counted)
        _segments, rules, _notes = parse_preset(self._with_scripts(5000))

        assert len(rules) == MAX_CLEANUP_RULES
        assert len(calls) == MAX_CLEANUP_RULES  # 先截再转，导入耗时也有上限

    def test_within_the_cap_nothing_is_dropped(self) -> None:
        _segments, rules, notes = parse_preset(self._with_scripts(3))

        assert len(rules) == 3
        assert "regex_truncated" not in {str(note["kind"]) for note in notes}


class TestRejections:
    def test_missing_prompts(self) -> None:
        raw = standard_preset()
        raw.pop("prompts")
        with pytest.raises(RpPresetRejected, match="prompts"):
            parse_preset(raw)

    def test_missing_prompt_order(self) -> None:
        raw = standard_preset()
        raw["prompt_order"] = []
        with pytest.raises(RpPresetRejected, match="prompt_order"):
            parse_preset(raw)

    def test_missing_chat_history(self) -> None:
        raw = standard_preset()
        raw["prompts"] = [prompt for prompt in raw["prompts"] if prompt["identifier"] != "chatHistory"]
        raw["prompt_order"][1]["order"] = [
            item for item in raw["prompt_order"][1]["order"] if item["identifier"] != "chatHistory"
        ]
        with pytest.raises(RpPresetRejected, match="chatHistory"):
            parse_preset(raw)

    def test_too_many_segments_names_the_limit(self) -> None:
        raw = standard_preset()
        prompts = [custom(f"extra{index}", "X") for index in range(MAX_SEGMENTS + 1)]
        prompts.append(
            {
                "identifier": "chatHistory",
                "name": "Chat History",
                "role": "system",
                "content": "",
                "marker": True,
                "injection_position": 0,
                "injection_depth": 0,
                "injection_order": 100,
            },
        )
        raw["prompts"] = prompts
        raw["prompt_order"] = [
            {
                "character_id": 1,
                "order": [{"identifier": prompt["identifier"], "enabled": True} for prompt in prompts],
            },
        ]
        with pytest.raises(RpPresetRejected, match=str(MAX_SEGMENTS)):
            parse_preset(raw)

    def test_one_segment_too_long(self) -> None:
        raw = standard_preset()
        raw["prompts"][0]["content"] = "X" * 100_001
        with pytest.raises(RpPresetRejected, match="100000"):
            parse_preset(raw)

    def test_enabled_total_too_long(self) -> None:
        raw = standard_preset()
        raw["prompts"][0]["content"] = "X" * 100_000
        raw["prompts"][-1]["content"] = "Y" * 100_000
        # 再补两段启用的长正文，越过 300000
        raw["prompts"].extend(custom(f"extra{index}", "Z" * 100_000) for index in range(2))
        raw["prompt_order"][1]["order"].extend(
            {"identifier": f"extra{index}", "enabled": True} for index in range(2)
        )
        with pytest.raises(RpPresetRejected, match="300000"):
            parse_preset(raw)

    def test_file_too_large(self) -> None:
        raw = standard_preset()
        raw["prompts"][0]["content"] = "X" * (2 * 1024 * 1024)
        with pytest.raises(RpPresetRejected, match="2 MiB"):
            parse_preset(raw)


class TestReport:
    def _notes(self) -> dict[str, str]:
        _segments, _rules, notes = parse_preset(standard_preset())
        return {str(note["kind"]): str(note["text"]) for note in notes}

    def test_counts_and_split(self) -> None:
        notes = self._notes()
        assert notes["summary"] == "共 13 段，启用 10 段"
        # 聊天记录之前：main、两处世界书、人设类四段、示例段
        assert notes["pre_split"].startswith("聊天记录之前 8 段、")
        assert notes["post_split"].startswith("聊天记录之后 1 段、")
        assert notes["in_chat"] == "按深度插入 0 段"

    def test_unknown_macros_are_listed_and_known_ones_are_not(self) -> None:
        notes = self._notes()
        assert "getvar" in notes["unsupported_macros"]
        assert "char" not in notes["unsupported_macros"]
        assert "user" not in notes["unsupported_macros"]
        assert "//" not in notes["unsupported_macros"]

    def test_sampling_and_regex_are_reported(self) -> None:
        notes = self._notes()
        assert "temperature=0.7" in notes["sampling"]
        assert "不导入，模型组说了算" in notes["sampling"]
        assert "1 条正则" in notes["regex"]
        assert "可用 1 条" in notes["regex"]

    def test_regex_is_converted_to_cleanup_rule(self) -> None:
        _segments, rules, _notes = parse_preset(standard_preset())
        assert len(rules) == 1
        rule = rules[0]
        assert rule["name"] == "清理占位"
        assert rule["find"] == "/PLACEHOLDER/g"
        assert rule["enabled"] is True

    def test_pre_roles_and_tail_assistant_notes(self) -> None:
        raw = standard_preset()
        raw["prompts"][1]["role"] = "user"
        raw["prompts"].append(
            {
                "identifier": "tailAssistant",
                "name": "Tail",
                "role": "assistant",
                "content": "TAIL",
                "marker": False,
                "injection_position": 0,
                "injection_depth": 0,
                "injection_order": 100,
            },
        )
        raw["prompt_order"][1]["order"].append({"identifier": "tailAssistant", "enabled": True})
        _segments, _rules, notes = parse_preset(copy.deepcopy(raw))
        by_kind = {str(note["kind"]): str(note["text"]) for note in notes}
        assert "这一版按系统文本合并" in by_kind["pre_roles"]
        assert "按 assistant 消息发出" in by_kind["tail_assistant"]
        assert "最后一段是预填" in by_kind["tail_assistant"]
        assert "不续写" in by_kind["tail_assistant"]

    def test_tail_assistant_that_is_not_last_is_not_called_a_prefill(self) -> None:
        raw = standard_preset()
        for identifier in ("midAssistant", "tailUser"):
            raw["prompts"].append(
                {
                    "identifier": identifier,
                    "name": identifier,
                    "role": "assistant" if identifier == "midAssistant" else "user",
                    "content": identifier.upper(),
                    "marker": False,
                    "injection_position": 0,
                    "injection_depth": 0,
                    "injection_order": 100,
                },
            )
            raw["prompt_order"][1]["order"].append({"identifier": identifier, "enabled": True})
        _segments, _rules, notes = parse_preset(copy.deepcopy(raw))
        by_kind = {str(note["kind"]): str(note["text"]) for note in notes}
        assert "按 assistant 消息发出" in by_kind["tail_assistant"]
        assert "预填" not in by_kind["tail_assistant"]

    def test_placeholders_after_chat_history_are_reported(self) -> None:
        """人设类占位段与世界书占位段挪到聊天记录之后：报告分别写明怎么发"""
        prompts = [
            custom("main", "MAIN"),
            custom("chatHistory"),
            {**custom("charDescription"), "name": "Char Description"},
            custom("dialogueExamples"),
            custom("worldInfoAfter"),
            custom("personaDescription"),
            custom("jailbreak", "JB"),
        ]
        order = [{"identifier": prompt["identifier"], "enabled": True} for prompt in prompts]
        _segments, _rules, notes = parse_preset(with_prompts(prompts, order))
        by_kind = {str(note["kind"]): str(note["text"]) for note in notes}

        assert "Char Description、dialogueExamples" in by_kind["post_placeholders"]
        assert "聊天记录之后发出" in by_kind["post_placeholders"]
        assert "personaDescription" not in by_kind["post_placeholders"]
        assert "worldInfoAfter" in by_kind["post_world_info"]
        assert "这个位置不发" in by_kind["post_world_info"]

    def test_placeholders_before_chat_history_are_not_reported(self) -> None:
        notes = self._notes()
        assert "post_placeholders" not in notes
        assert "post_world_info" not in notes

    def test_disabled_placeholder_after_chat_history_is_not_reported(self) -> None:
        prompts = [custom("main", "MAIN"), custom("chatHistory"), custom("scenario")]
        order = [
            {"identifier": "main", "enabled": True},
            {"identifier": "chatHistory", "enabled": True},
            {"identifier": "scenario", "enabled": False},
        ]
        _segments, _rules, notes = parse_preset(with_prompts(prompts, order))
        assert "post_placeholders" not in {str(note["kind"]) for note in notes}

    def test_regex_note_says_so_when_none_is_usable(self) -> None:
        raw = standard_preset()
        raw["extensions"]["regex_scripts"][0]["placement"] = [1]
        _segments, rules, notes = parse_preset(copy.deepcopy(raw))
        by_kind = {str(note["kind"]): str(note["text"]) for note in notes}
        assert rules[0]["enabled"] is False
        assert "没有可用的" in by_kind["regex"]

    def test_notes_follow_the_current_switches(self) -> None:
        """详情页现算报告：把结尾的 assistant 段关掉以后，报告不再提预填"""
        raw = standard_preset()
        raw["prompts"].append(
            {
                "identifier": "tailAssistant",
                "name": "Tail",
                "role": "assistant",
                "content": "TAIL",
                "marker": False,
                "injection_position": 0,
                "injection_depth": 0,
                "injection_order": 100,
            },
        )
        raw["prompt_order"][1]["order"].append({"identifier": "tailAssistant", "enabled": True})
        segments, rules, _notes = parse_preset(copy.deepcopy(raw))
        switched = [replace(segment, enabled=False) if segment.identifier == "tailAssistant" else segment for segment in segments]
        kinds = {str(note["kind"]) for note in notes_for(switched, rules, raw)}
        assert "tail_assistant" not in kinds
