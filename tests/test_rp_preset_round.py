"""预设接入组装层：没选时逐字不变，选中时替换人设节、后置段与深度段"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from nekro_agent.core.config import config
from nekro_agent.services.agent import round_prompt as round_prompt_module
from nekro_agent.services.tavern import runtime as tavern_runtime
from nekro_agent.services.tavern.rp_layout import CONTINUE_NUDGE
from nekro_agent.services.tavern.rp_preset import parse_preset, segment_as_dict
from nekro_agent.services.tavern.runtime import TavernRound
from nekro_agent.services.tavern.slots import AdvancedSlots, SlotText
from tests.rp_preset_fixtures import wrapped_preset
from tests.test_tavern_golden import (
    CHAT_KEY,
    CODE,
    _baseline,
    _cleanup,
    _install_fakes,
)


def _segments(*, without: tuple[str, ...] = ()) -> list[dict[str, Any]]:
    segments, _rules, _notes = parse_preset(wrapped_preset())
    return [segment_as_dict(segment) for segment in segments if segment.identifier not in without]


def _round(*, enabled: bool = True, slots_enabled: bool = True, without: tuple[str, ...] = ()) -> TavernRound:
    empty = SlotText(text="")
    slots = AdvancedSlots(
        enabled=slots_enabled,
        post_history=SlotText(text="HOST_POST {{original}}"),
        auxiliary=empty,
        prefill=empty,
    )
    return TavernRound(
        enabled=enabled,
        card=SimpleNamespace(
            card_spec="v2",
            source_fields={
                "system": "",
                "description": "CARD_DESCRIPTION",
                "personality": "CARD_PERSONALITY",
                "scenario": "CARD_SCENARIO",
                "mes_example": "CARD_EXAMPLES",
            },
        ),
        macro=None,
        persona_content="默认人设正文",
        depth_prompt="",
        depth=0,
        auxiliary="",
        post_history="HOST_POST {{original}}" if slots_enabled else "",
        prefill=None,
        slots=slots,
        rp_preset=SimpleNamespace(id=7, name="测试预设", segments=_segments(without=without))
        if enabled and slots_enabled
        else None,
        # 导入卡、正文没手改过：预设排布用卡片来源字段
        content_assembled=True,
    )


def _install_round(monkeypatch: pytest.MonkeyPatch, round_: TavernRound) -> None:
    async def fake_resolve(code: str, *_args: Any, **_kwargs: Any) -> TavernRound:
        tavern_runtime._store_round(code, round_)  # noqa: SLF001
        return round_

    monkeypatch.setattr(tavern_runtime, "resolve_tavern_round", fake_resolve)


@pytest.fixture(autouse=True)
def _clean_state() -> Any:
    tavern_runtime._rounds.clear()  # noqa: SLF001
    yield
    tavern_runtime._rounds.clear()  # noqa: SLF001


async def test_without_a_preset_the_round_is_byte_identical_to_the_baseline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(config, "TAVERN_COMPAT_ENABLED", True)
    channel, ctx = _install_fakes(monkeypatch)
    baseline = await _baseline()
    _cleanup()

    # 基准用的是频道当前人设；这里取同一份正文，避免在用例里写死一个人设名。
    no_preset_round = _round(enabled=False, slots_enabled=False)
    no_preset_round.persona_content = (await channel.get_preset()).content
    _install_round(monkeypatch, no_preset_round)
    built = await round_prompt_module.build_round_prompt(
        chat_key=CHAT_KEY,
        db_chat_channel=channel,  # type: ignore[arg-type]
        ctx=ctx,  # type: ignore[arg-type]
        one_time_code=CODE,
        trigger_message=SimpleNamespace(sender_nickname="某人"),
    )

    assert [message.to_dict() for message in built.messages] == baseline
    assert "CARD_DESCRIPTION" not in str(built.messages[0].to_dict()["content"])


async def test_active_preset_replaces_the_persona_section_and_appends_the_tail(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(config, "TAVERN_COMPAT_ENABLED", True)
    channel, ctx = _install_fakes(monkeypatch)
    _install_round(monkeypatch, _round())

    async def no_greeting(**_kwargs: Any) -> dict[str, Any]:
        return {"will_send": False, "text": ""}

    monkeypatch.setattr(round_prompt_module.tavern_greeting, "preview_greeting", no_greeting)

    built = await round_prompt_module.build_round_prompt(
        chat_key=CHAT_KEY,
        db_chat_channel=channel,  # type: ignore[arg-type]
        ctx=ctx,  # type: ignore[arg-type]
        one_time_code=CODE,
        trigger_message=None,
        dry_run=True,
    )

    sources = built.meta["message_sources"]
    system_text = str(built.messages[0].to_dict()["content"])
    history_text = str(built.messages[sources.index("history")].to_dict()["content"])

    # 人设节被整块替换，卡字段、预设段落与世界书都在块里；旧人设正文不再出现。
    assert "CARD_DESCRIPTION" in system_text
    assert "CARD_PERSONALITY" in system_text
    assert "<characters>" in system_text
    assert "人设后世界书" in system_text
    assert "默认人设正文" not in system_text

    # 聊天记录之后：jailbreak 被槽位覆盖，深度段插进历史。
    assert "HOST_POST" in history_text
    assert "WRAPPED_JAIL" in history_text  # 槽位里的 {{original}} 换回了预设原文
    assert "DEPTH_MARKER" in history_text
    assert history_text.index("DEPTH_MARKER") < history_text.index("[m2]")
    assert "PREFILL_MARKER" not in history_text

    # 预填：聊天记录之后单独一条 assistant 消息，原文、不包标签；后面补一条 user 让模型
    # 另起一条回复，所以末尾是 user 而不是 assistant。
    assert sources[-2:] == ["preset", "preset"]
    assert sources.count("history") == 1
    prefill_message, nudge_message = (message.to_dict() for message in built.messages[-2:])
    assert prefill_message == {"role": "assistant", "content": "PREFILL_MARKER"}
    assert nudge_message["role"] == "user"
    assert CONTINUE_NUDGE in str(nudge_message["content"])
    assert f"<{CODE} | PostHistoryInstructions source:host>" in str(nudge_message["content"])
    # 相邻两条的角色不相同：有的接口拒收连续同角色的消息
    roles = [message.to_dict()["role"] for message in built.messages[sources.index("history") :]]
    assert roles == ["user", "assistant", "user"]

    assert built.meta["rp_preset"]["id"] == 7
    assert built.meta["rp_preset"]["name"] == "测试预设"
    assert built.meta["rp_preset"]["prefill_text"] == "PREFILL_MARKER"
    assert built.meta["rp_preset"]["prefill_sent"] is True
    assert built.meta["rp_preset"]["tail_messages"] == [{"role": "assistant", "chars": len("PREFILL_MARKER")}]
    # 没有槽位预填时，发送侧不会再往末尾追加一条 assistant
    assert built.prefill is None
    used = {item["identifier"] for item in built.meta["rp_preset"]["used"]}
    assert {"main", "charDescription", "depthInstruction"} <= used
    assert "rp_preset_inactive_reason" not in built.meta


@pytest.mark.parametrize(
    ("enabled", "slots_enabled", "reason"),
    [
        (False, True, "tavern_off"),
        (True, False, "slots_off"),
    ],
)
async def test_inactive_override_reports_the_reason(
    monkeypatch: pytest.MonkeyPatch,
    enabled: bool,
    slots_enabled: bool,
    reason: str,
) -> None:
    monkeypatch.setattr(config, "TAVERN_COMPAT_ENABLED", True)
    channel, ctx = _install_fakes(monkeypatch)
    _install_round(monkeypatch, _round(enabled=enabled, slots_enabled=slots_enabled))
    override = SimpleNamespace(id=7, name="测试预设", segments=_segments())

    async def no_greeting(**_kwargs: Any) -> dict[str, Any]:
        return {"will_send": False, "text": ""}

    monkeypatch.setattr(round_prompt_module.tavern_greeting, "preview_greeting", no_greeting)

    built = await round_prompt_module.build_round_prompt(
        chat_key=CHAT_KEY,
        db_chat_channel=channel,  # type: ignore[arg-type]
        ctx=ctx,  # type: ignore[arg-type]
        one_time_code=CODE,
        trigger_message=None,
        dry_run=True,
        rp_preset_override=override,
    )

    assert built.meta["rp_preset_inactive_reason"] == reason
    assert "rp_preset" not in built.meta
    assert "CARD_DESCRIPTION" not in str(built.messages[0].to_dict()["content"])


async def test_a_preset_without_tail_assistant_adds_no_message(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """后置段只有 user / system 时全部并进聊天记录那条消息：消息条数与角色序列同没选预设时一样"""
    monkeypatch.setattr(config, "TAVERN_COMPAT_ENABLED", True)
    channel, ctx = _install_fakes(monkeypatch)
    baseline_roles = [message["role"] for message in await _baseline()]
    _cleanup()
    _install_round(monkeypatch, _round(without=("tailAssistant",)))

    async def no_greeting(**_kwargs: Any) -> dict[str, Any]:
        return {"will_send": False, "text": ""}

    monkeypatch.setattr(round_prompt_module.tavern_greeting, "preview_greeting", no_greeting)

    built = await round_prompt_module.build_round_prompt(
        chat_key=CHAT_KEY,
        db_chat_channel=channel,  # type: ignore[arg-type]
        ctx=ctx,  # type: ignore[arg-type]
        one_time_code=CODE,
        trigger_message=None,
        dry_run=True,
    )

    assert [message.to_dict()["role"] for message in built.messages] == baseline_roles
    assert built.meta["message_sources"][-1] == "history"
    assert "preset" not in built.meta["message_sources"]
    assert "WRAPPED_JAIL" in str(built.messages[-1].to_dict()["content"])
    assert built.meta["rp_preset"]["prefill_text"] == ""
    assert built.meta["rp_preset"]["prefill_sent"] is False
    assert built.meta["rp_preset"]["tail_messages"] == []


# ---------------------------------------------------------------------------
# 人设类占位段用卡片字段还是人设正文
# ---------------------------------------------------------------------------


def _persona_round(card: Any, *, persona: str, content_assembled: bool, raw: Any = None, post_history: str = "") -> TavernRound:
    segments, _rules, _notes = parse_preset(raw if raw is not None else wrapped_preset())
    empty = SlotText(text="")
    return TavernRound(
        enabled=True,
        card=card,
        macro=None,
        persona_content=persona,
        depth_prompt="",
        depth=0,
        auxiliary="",
        post_history=post_history,
        prefill=None,
        slots=AdvancedSlots(
            enabled=True,
            post_history=SlotText(text=post_history, layers=["system"] if post_history else []),
            auxiliary=empty,
            prefill=empty,
        ),
        rp_preset=SimpleNamespace(id=9, name="测试预设", segments=[segment_as_dict(s) for s in segments]),
        content_assembled=content_assembled,
    )


async def _build(monkeypatch: pytest.MonkeyPatch, round_: TavernRound) -> Any:
    monkeypatch.setattr(config, "TAVERN_COMPAT_ENABLED", True)
    channel, ctx = _install_fakes(monkeypatch)
    _install_round(monkeypatch, round_)

    async def no_greeting(**_kwargs: Any) -> dict[str, Any]:
        return {"will_send": False, "text": ""}

    monkeypatch.setattr(round_prompt_module.tavern_greeting, "preview_greeting", no_greeting)
    return await round_prompt_module.build_round_prompt(
        chat_key=CHAT_KEY,
        db_chat_channel=channel,  # type: ignore[arg-type]
        ctx=ctx,  # type: ignore[arg-type]
        one_time_code=CODE,
        trigger_message=None,
        dry_run=True,
    )


async def test_native_persona_with_an_empty_extension_row_keeps_its_text(monkeypatch: pytest.MonkeyPatch) -> None:
    """NA 原生人设在扩展页存过一次（只加了预填之类）：扩展行 `card_spec=""`、`source_fields={}`"""
    native_card = SimpleNamespace(card_spec="", source_fields={}, assembled_sha256="", nickname="", macros_enabled=False)
    built = await _build(
        monkeypatch,
        _persona_round(native_card, persona="NATIVE_PERSONA_TEXT 你是薄荷", content_assembled=False),
    )

    system_text = str(built.messages[0].to_dict()["content"])
    assert "WRAPPED_MAIN" in system_text  # 预设确实生效了
    assert "NATIVE_PERSONA_TEXT" in system_text
    assert built.meta["rp_preset"]["persona_source"] == "persona_content"


async def test_hand_edited_card_persona_text_is_what_the_layout_sends(monkeypatch: pytest.MonkeyPatch) -> None:
    """导入卡后在人设页改过正文：与导出同一判据，按正文发，导入时的字段不再进提示词"""
    card = SimpleNamespace(
        card_spec="v2",
        source_fields={"description": "ORIGINAL_CARD_DESCRIPTION", "personality": "ORIGINAL_PERSONALITY"},
        assembled_sha256="0" * 64,
        nickname="",
        macros_enabled=True,
    )
    built = await _build(monkeypatch, _persona_round(card, persona="EDITED_BY_ADMIN 新的设定", content_assembled=False))

    all_text = "\n".join(str(message.to_dict()["content"]) for message in built.messages)
    assert "WRAPPED_MAIN" in all_text
    assert "EDITED_BY_ADMIN" in all_text
    assert "ORIGINAL_CARD_DESCRIPTION" not in all_text
    assert "ORIGINAL_PERSONALITY" not in all_text  # 正文已经包含它们，再填会重复注入
    assert built.meta["rp_preset"]["persona_source"] == "persona_content"


async def test_unedited_card_still_sends_its_source_fields(monkeypatch: pytest.MonkeyPatch) -> None:
    card = SimpleNamespace(
        card_spec="v2",
        source_fields={"description": "ORIGINAL_CARD_DESCRIPTION", "personality": "ORIGINAL_PERSONALITY"},
        assembled_sha256="0" * 64,
        nickname="",
        macros_enabled=True,
    )
    built = await _build(monkeypatch, _persona_round(card, persona="拼出来的正文", content_assembled=True))

    system_text = str(built.messages[0].to_dict()["content"])
    assert "ORIGINAL_CARD_DESCRIPTION" in system_text
    assert "ORIGINAL_PERSONALITY" in system_text
    assert "拼出来的正文" not in system_text
    assert built.meta["rp_preset"]["persona_source"] == "card_fields"


def test_content_is_assembled_is_shared_with_the_exporter() -> None:
    from nekro_agent.services.tavern.assemble import content_is_assembled, content_sha256

    card = SimpleNamespace(assembled_sha256=content_sha256("原文"))
    assert content_is_assembled("原文", card) is True
    assert content_is_assembled("改过的原文", card) is False
    assert content_is_assembled("原文", SimpleNamespace(assembled_sha256="")) is False
    assert content_is_assembled("原文", None) is False


# ---------------------------------------------------------------------------
# 后置指令槽位的明细状态以排布的结论为准
# ---------------------------------------------------------------------------


def _assistant_first_tail_preset() -> dict[str, Any]:
    from tests.rp_preset_fixtures import custom, with_prompts

    prompts = [
        custom("main", "MAIN_BODY"),
        custom("charDescription"),
        custom("chatHistory"),
        custom("ackAssistant", "ACK_FROM_ASSISTANT", role="assistant"),
        custom("tailRule", "TAIL_RULE"),
    ]
    order = [
        {"identifier": identifier, "enabled": True}
        for identifier in ("main", "charDescription", "chatHistory", "ackAssistant", "tailRule")
    ]
    return with_prompts(prompts, order)


def _user_tail_without_jailbreak_preset() -> dict[str, Any]:
    from tests.rp_preset_fixtures import custom, with_prompts

    prompts = [custom("main", "MAIN_BODY"), custom("charDescription"), custom("chatHistory"), custom("tailRule", "TAIL_RULE")]
    order = [
        {"identifier": identifier, "enabled": True} for identifier in ("main", "charDescription", "chatHistory", "tailRule")
    ]
    return with_prompts(prompts, order)


@pytest.mark.parametrize(
    ("preset_kind", "slot_text", "expected"),
    [
        ("user_first_tail", "HOST_SLOT_TEXT", "sent"),
        ("assistant_first_tail", "HOST_SLOT_TEXT", "sent"),
        # 槽位是空的，但预设自己有 user 后置段：聊天记录末尾有文字，不等于槽位发出去了
        ("user_tail_empty_slot", "", "empty"),
    ],
)
async def test_post_history_slot_state_follows_the_layout(
    monkeypatch: pytest.MonkeyPatch,
    preset_kind: str,
    slot_text: str,
    expected: str,
) -> None:
    from nekro_agent.services.memory import prompt_rounds

    raw = {
        "user_first_tail": wrapped_preset,
        "assistant_first_tail": _assistant_first_tail_preset,
        "user_tail_empty_slot": _user_tail_without_jailbreak_preset,
    }[preset_kind]()
    monkeypatch.setattr(config, "TAVERN_COMPAT_ENABLED", True)
    channel, _ctx = _install_fakes(monkeypatch)
    prompt_rounds._rounds.clear()  # noqa: SLF001
    # 真实一轮里解析槽位时记下的形状：开着且非空 → pending，开着但空 → empty
    prompt_rounds.begin(CODE, channel)  # type: ignore[arg-type]
    prompt_rounds.note_tavern(
        CODE,
        post_history={"chars": len(slot_text), "layers": ["system"], "state": "pending" if slot_text else "empty"},
    )
    try:
        built = await _build(
            monkeypatch,
            _persona_round(None, persona="人设正文", content_assembled=False, raw=raw, post_history=slot_text),
        )
        sent_texts = "\n".join(str(message.to_dict()["content"]) for message in built.messages)
        if slot_text:
            assert slot_text in sent_texts
        else:
            assert "TAIL_RULE" in sent_texts  # 预设自己的后置段确实发了
        state = prompt_rounds._rounds[CODE].tavern_items["post_history"]["state"]  # noqa: SLF001
        assert state == expected, f"消息来源 {built.meta['message_sources']}"
    finally:
        prompt_rounds._rounds.clear()  # noqa: SLF001
