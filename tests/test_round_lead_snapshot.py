"""一轮中途换人设：本轮余下的发送仍按本轮开头的主演清理、署名、落库

提示词只在一轮开头按主演组装一次。模型在这一轮里调 `switch_preset`（或后台改绑）之后，
同一轮接着发的话仍是旧人设说的：旧人设卡片的清理规则要继续生效，聊天记录与提示词明细
也要记成旧人设。新人设从下一轮开始。见 `services/agent/round_lead.py`。
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, List

import pytest

from nekro_agent.core.config import config
from nekro_agent.models.db_chat_channel import DBChatChannel
from nekro_agent.models.db_chat_message import DBChatMessage
from nekro_agent.models.db_preset_card import DBPresetCard
from nekro_agent.services.agent import round_lead
from tests.test_persona_stage import (  # noqa: F401 - 复用夹具
    CHAT_KEY,
    _channel,
    _fresh_stage,
    _preset,
)


@pytest.fixture
async def db() -> Any:
    from tortoise import Tortoise

    await Tortoise.init(db_url="sqlite://:memory:", modules={"models": ["nekro_agent.models"]})
    await Tortoise.generate_schemas()
    try:
        yield
    finally:
        await Tortoise.close_connections()


STATUS_RULE = {"enabled": True, "find": "/<状态>[\\s\\S]*?<\\/状态>/g", "replace": ""}
REPLY = "好的，这就换。<状态>好感:12 心情:开心</状态>"


async def _noop(*_args: Any, **_kwargs: Any) -> None:
    return None


@pytest.fixture(autouse=True)
def _fresh_leads() -> Any:
    round_lead.reset_round_leads()
    yield
    round_lead.reset_round_leads()


@pytest.fixture
async def switched(db: Any, monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    """甲是带状态栏清理规则的酒馆卡、乙没有规则；频道已经在这一轮里被换成了乙"""
    del db
    from nekro_agent.services import message_service as message_service_module
    from nekro_agent.services.chat import universal_chat_service as ucs_mod

    monkeypatch.setattr(config, "TAVERN_COMPAT_ENABLED", True)
    monkeypatch.setattr(config, "PERSONA_CAMEO_ENABLED", False)

    async def self_info(_chat_key: str) -> Any:
        return SimpleNamespace(user_id="bot")

    monkeypatch.setattr(
        message_service_module.adapter_utils, "get_adapter", lambda _key: SimpleNamespace(get_self_info=self_info)
    )
    monkeypatch.setattr(ucs_mod.UniversalChatService, "_assert_instance_active", staticmethod(_noop))

    lead_a = await _preset("甲")
    target_b = await _preset("乙")
    await DBPresetCard.create(preset=lead_a, card_spec="v2", cleanup_rules=[STATUS_RULE])
    channel = await _channel(lead_a.id)
    # 这一轮开头按甲组装提示词，`run_agent` 记下本轮主演
    round_lead.remember("round-of-A", CHAT_KEY, await channel.get_preset())
    # 模型在这一轮里调了 switch_preset：工具另取一份频道行再 set_preset
    tool_view = await DBChatChannel.get_channel(CHAT_KEY)
    await tool_view.set_preset(target_b.id)

    sent: List[Any] = []

    class _Adapter:
        async def forward_message(self, request: Any) -> Any:
            from nekro_agent.adapters.interface.schemas.platform import PlatformSendResponse

            sent.append(request)
            return PlatformSendResponse(success=True, message_id=f"m-{len(sent)}")

    async def send(code: str) -> None:
        ctx = SimpleNamespace(one_time_code=code, container_key=None, db_chat_channel=None, from_chat_key=CHAT_KEY)
        await ucs_mod.universal_chat_service.send_agent_message(CHAT_KEY, REPLY, _Adapter(), ctx, record=True)  # type: ignore[arg-type]

    return SimpleNamespace(lead_a=lead_a, target_b=target_b, sent=sent, send=send)


async def test_reply_after_mid_round_switch_keeps_the_round_lead(switched: SimpleNamespace) -> None:
    await switched.send("round-of-A")

    # 甲卡片的清理规则照样生效：状态栏不进群
    assert "<状态>" not in switched.sent[0].segments[0].content
    assert "好的，这就换。" in switched.sent[0].segments[0].content
    row = await DBChatMessage.filter(chat_key=CHAT_KEY, sender_id="-1").order_by("-id").first()
    assert row is not None
    # 甲说的话记成甲说的
    assert row.speaker_preset_id == switched.lead_a.id
    assert row.sender_nickname == "甲"
    assert "<状态>" not in row.content_text


async def test_without_a_round_snapshot_the_channel_preset_is_used(switched: SimpleNamespace) -> None:
    """不带本轮令牌（下一轮、后台手发等）时按频道现在的人设：新人设从下一轮开始"""
    await switched.send("next-round")

    assert "<状态>" in switched.sent[0].segments[0].content
    row = await DBChatMessage.filter(chat_key=CHAT_KEY, sender_id="-1").order_by("-id").first()
    assert row is not None
    assert row.speaker_preset_id == switched.target_b.id
    assert row.sender_nickname == "乙"


async def test_forget_ends_the_snapshot(switched: SimpleNamespace) -> None:
    round_lead.forget("round-of-A")
    await switched.send("round-of-A")

    row = await DBChatMessage.filter(chat_key=CHAT_KEY, sender_id="-1").order_by("-id").first()
    assert row is not None
    assert row.speaker_preset_id == switched.target_b.id


def test_snapshot_is_only_used_for_the_rounds_own_channel() -> None:
    preset = SimpleNamespace(id=3, name="甲")
    round_lead.remember("code-1", CHAT_KEY, preset)
    ctx = SimpleNamespace(one_time_code="code-1")

    lead = round_lead.lead_for_send(ctx, CHAT_KEY)
    assert lead is not None and lead.preset is preset and lead.preset_id == 3 and lead.name == "甲"
    # 跨频道发送按那个频道自己的人设
    assert round_lead.lead_for_send(ctx, "onebot_v11-other-group_1") is None
    assert round_lead.lead_for_send(None, CHAT_KEY) is None


def test_builtin_default_preset_is_recorded_without_row_id() -> None:
    lead = round_lead.remember("code-2", CHAT_KEY, SimpleNamespace(name="内置"))
    assert lead is not None and lead.preset_id == 0 and lead.name == "内置"


async def test_prompt_round_detail_records_the_round_lead(db: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """明细在收尾时才写：一轮开头记下的主演不被中途换上的新人设覆盖"""
    del db
    from nekro_agent.models.db_mem_prompt_round import DBMemPromptRound
    from nekro_agent.services.memory import prompt_rounds

    monkeypatch.setattr(config, "MEMORY_PROMPT_ROUNDS_KEEP", 5)
    lead_a = await _preset("甲")
    target_b = await _preset("乙")
    channel = await _channel(lead_a.id)
    prompt_rounds.begin("round-of-A", channel)
    try:
        prompt_rounds.note_speaker("round-of-A", lead_a.id)
        await channel.set_preset(target_b.id)
        draft = prompt_rounds._rounds["round-of-A"]  # noqa: SLF001
        await prompt_rounds._write_round(draft, "ok")  # noqa: SLF001
    finally:
        prompt_rounds._rounds.pop("round-of-A", None)  # noqa: SLF001

    row = await DBMemPromptRound.filter(chat_key=CHAT_KEY).first()
    assert row is not None and row.preset_id == lead_a.id
