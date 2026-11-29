"""多角色同台（客串）第一阶段

钉这几件事：

1. 进场：被点名必定出场，被提到按概率；冷却、频道每小时上限、每人每小时上限都生效；点名主演让客串退场；
2. 留场：客串调用 `stay_on_stage` 才留下，宿主按轮数与时长封顶；这一轮没正常收尾时一律退场；
3. 客串那一轮的提示词：人设卡、人设书、好感块、记忆分区都是客串的，频道摘要仍是主演的，有舞台说明；
4. 发送与落库：落库记说话人设与她的名字，发出去的文字带「【名字】」前缀、聊天记录不带；
5. 好感评估与记忆沉淀的文稿不把别的人设说的话算成「你」；客串评估写进她自己的好感键，主演的好感不动；
6. 记忆预取按主演分区算好的结果在客串那一轮签名对不上、被丢弃；
7. `/cameo` 命令的权限；
8. 闸关或名单为空时一次查询都不做、提示词与文稿逐字不变；
9. 静态守卫：除了 `persona_stage` 自己，没人读舞台状态。
"""

from __future__ import annotations

import datetime as dt
import json
import re
from collections import deque
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List, Optional

import pytest
from tortoise import Tortoise

from nekro_agent.core.config import config
from nekro_agent.models.db_adapter_instance import DBAdapterInstance
from nekro_agent.models.db_chat_channel import DBChatChannel
from nekro_agent.models.db_chat_message import DBChatMessage
from nekro_agent.models.db_preset import DBPreset
from nekro_agent.services import persona_stage
from nekro_agent.services.command.base import CommandPermission
from nekro_agent.services.command.built_in.cameo_cmd import CameoCommand
from nekro_agent.services.command.schemas import CommandExecutionContext, CommandResponseStatus

ADAPTER = "onebot_v11"
INSTANCE = "inst1"
OTHER_INSTANCE = "inst2"
CHAT_KEY = f"{ADAPTER}-{INSTANCE}-group_7"
CODE = "c0ffee0011223344"
REPO = Path(__file__).resolve().parent.parent


class _Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def _cast_config(cast: List[int], **overrides: Any) -> SimpleNamespace:
    values: Dict[str, Any] = {
        "PERSONA_CAMEO_PRESET_IDS": cast,
        "PERSONA_CAMEO_MENTION_PROBABILITY": 0.5,
        "PERSONA_CAMEO_COOLDOWN_SECONDS": 600,
        "PERSONA_CAMEO_MAX_STAY_ROUNDS": 3,
        "PERSONA_CAMEO_MAX_STAY_SECONDS": 600,
        "PERSONA_CAMEO_HOURLY_LIMIT": 6,
        "PERSONA_CAMEO_PER_USER_HOURLY_LIMIT": 2,
        "PERSONA_CAMEO_NAME_PREFIX": True,
        "PERSONA_SPEAKER_MARK_ALL_CHANNELS": False,
        "AI_CHAT_CONTEXT_EXPIRE_SECONDS": 3600,
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def _message(
    text: str, *, sender: str = "u1", is_tome: int = 0, ref: str = "", at_all_only: bool = False
) -> SimpleNamespace:
    ext_data: Dict[str, Any] = {"ref_msg_id": ref} if ref else {}
    if at_all_only:
        # OneBot 的 @全体成员：`is_tome` 照旧为真，适配器另标 `at_all_only`
        ext_data["at_all_only"] = True
    return SimpleNamespace(
        content_text=text,
        is_tome=is_tome,
        platform_userid=sender,
        sender_id=sender,
        chat_key=CHAT_KEY,
        ext_data=ext_data,
    )


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> _Clock:
    fake = _Clock()
    monkeypatch.setattr(persona_stage, "_clock", fake)
    return fake


@pytest.fixture
def gate_on(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(config, "PERSONA_CAMEO_ENABLED", True)


@pytest.fixture
def evaluations(monkeypatch: pytest.MonkeyPatch) -> List[tuple]:
    calls: List[tuple] = []
    monkeypatch.setattr(persona_stage, "evaluation_scheduler", lambda *args: calls.append(args))
    return calls


@pytest.fixture(autouse=True)
def _fresh_stage() -> Any:
    persona_stage.reset_stage()
    yield
    persona_stage.reset_stage()


@pytest.fixture
async def db() -> Any:
    await Tortoise.init(db_url="sqlite://:memory:", modules={"models": ["nekro_agent.models"]})
    await Tortoise.generate_schemas()
    try:
        for instance_key in (INSTANCE, OTHER_INSTANCE):
            await DBAdapterInstance.create(
                adapter_key=ADAPTER,
                instance_key=instance_key,
                display_name=instance_key,
                status="online",
                provider="remote_onebot",
                tenant_id=None,
                metadata_json="",
            )
        yield
    finally:
        await Tortoise.close_connections()


async def _preset(name: str, *, owner: str = "", preset_id: Optional[int] = None, content: str = "") -> DBPreset:
    extra = {"id": preset_id} if preset_id is not None else {}
    return await DBPreset.create(
        name=name,
        title=name,
        avatar="",
        content=content or f"你是{name}。",
        description="",
        tags="",
        author="测试",
        owner_instance_key=owner,
        **extra,
    )


async def _channel(preset_id: Optional[int], *, channel_type: str = "group") -> DBChatChannel:
    return await DBChatChannel.create(
        adapter_key=ADAPTER,
        instance_key=INSTANCE,
        channel_id="group_7",
        channel_type=channel_type,
        channel_name="测试群",
        chat_key=CHAT_KEY,
        preset_id=preset_id,
        data="{}",
        conversation_start_time=dt.datetime(2000, 1, 1, tzinfo=dt.timezone.utc),
    )


async def _bot_line(
    text: str, speaker: Optional[int], name: str, *, message_id: str = "", ts: int = 0
) -> DBChatMessage:
    return await DBChatMessage.create(
        message_id=message_id,
        sender_id="-1",
        sender_name=name,
        sender_nickname=name,
        adapter_key=ADAPTER,
        instance_key=INSTANCE,
        platform_userid="bot",
        is_tome=0,
        is_recalled=False,
        chat_key=CHAT_KEY,
        chat_type="group",
        content_text=text,
        content_data="[]",
        raw_cq_code="",
        ext_data="{}",
        send_timestamp=ts or int(dt.datetime.now().timestamp()),
        speaker_preset_id=speaker,
    )


@pytest.fixture
async def stage(db: Any, gate_on: Any, clock: _Clock, evaluations: List[tuple]) -> SimpleNamespace:
    """薄荷是主演，名单里有维里奈与今汐；还有一个别的实例私有的人设（不可见）"""
    del db, gate_on
    lead = await _preset("薄荷")
    verina = await _preset("维里奈")
    jinhsi = await _preset("今汐")
    foreign = await _preset("别家", owner=OTHER_INSTANCE)
    channel = await _channel(lead.id)
    cfg = _cast_config([verina.id, jinhsi.id, foreign.id, lead.id])
    return SimpleNamespace(
        lead=lead,
        verina=verina,
        jinhsi=jinhsi,
        foreign=foreign,
        channel=channel,
        cfg=cfg,
        clock=clock,
        evaluations=evaluations,
    )


async def _arrive(s: SimpleNamespace, message: SimpleNamespace) -> Optional[persona_stage.CameoMatch]:
    match = await persona_stage.match_cameo(message, s.channel, s.cfg, lead_preset=s.lead)
    if match is not None:
        persona_stage.register_pending(CHAT_KEY, match)
    return match


async def _round(
    s: SimpleNamespace, code: str = CODE, outcome: str = "ok", stay: bool = False
) -> persona_stage.StageSpeaker:
    speaker = await persona_stage.begin_round(s.channel, code, channel_config=s.cfg)
    assert speaker is not None
    if stay:
        persona_stage.request_stay(code)
    persona_stage.end_round(code, outcome)
    return speaker


# ---------------------------------------------------------------------------
# 1. 进场
# ---------------------------------------------------------------------------


class TestEntry:
    async def test_cast_skips_lead_and_invisible_presets(self, stage: SimpleNamespace) -> None:
        cast = await persona_stage.resolve_cast(stage.channel, stage.cfg, lead_preset_id=stage.lead.id)
        assert [member.preset_id for member in cast] == [stage.verina.id, stage.jinhsi.id]

    async def test_named_at_sentence_start_always_enters(
        self, stage: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(persona_stage, "_random", lambda: 0.99)
        match = await _arrive(stage, _message("维里奈，你出来一下"))
        assert match is not None and match.request.reason == persona_stage.REASON_NAMED

        speaker = await persona_stage.begin_round(stage.channel, CODE, channel_config=stage.cfg)
        assert speaker is not None and speaker.is_cameo
        assert speaker.preset_id == stage.verina.id and speaker.reason == persona_stage.REASON_NAMED
        assert persona_stage.cameo_preset_id(CODE) == stage.verina.id

    async def test_at_bot_with_her_name_is_named(self, stage: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(persona_stage, "_random", lambda: 0.99)
        match = await _arrive(stage, _message("我说维里奈怎么又不见了", is_tome=1))
        assert match is not None and match.request.reason == persona_stage.REASON_NAMED

    async def test_quoting_her_own_message_is_named(
        self, stage: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(persona_stage, "_random", lambda: 0.99)
        await _bot_line("哼。", stage.verina.id, "维里奈", message_id="m-verina")
        match = await _arrive(stage, _message("这句是维里奈说的吧", ref="m-verina"))
        assert match is not None and match.request.reason == persona_stage.REASON_NAMED

    async def test_mention_enters_by_probability(self, stage: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(persona_stage, "_random", lambda: 0.7)
        assert await _arrive(stage, _message("维里奈那家伙上次又迟到了")) is None
        monkeypatch.setattr(persona_stage, "_random", lambda: 0.3)
        match = await _arrive(stage, _message("维里奈那家伙上次又迟到了"))
        assert match is not None and match.request.reason == persona_stage.REASON_MENTIONED

    async def test_channel_hourly_limit(self, stage: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> None:
        stage.cfg.PERSONA_CAMEO_HOURLY_LIMIT = 2
        stage.cfg.PERSONA_CAMEO_COOLDOWN_SECONDS = 0
        for index, sender in enumerate(("a", "b")):
            assert await _arrive(stage, _message("维里奈，在吗", sender=sender)) is not None
            await _round(stage, code=f"code{index}")
        assert await _arrive(stage, _message("维里奈，在吗", sender="c")) is None
        # 一小时之后又能出场
        stage.clock.now += 3600
        assert await _arrive(stage, _message("维里奈，在吗", sender="c")) is not None

    async def test_per_user_hourly_limit(self, stage: SimpleNamespace) -> None:
        stage.cfg.PERSONA_CAMEO_PER_USER_HOURLY_LIMIT = 2
        stage.cfg.PERSONA_CAMEO_COOLDOWN_SECONDS = 0
        for index in range(2):
            assert await _arrive(stage, _message("维里奈，在吗", sender="u1")) is not None
            await _round(stage, code=f"code{index}")
        assert await _arrive(stage, _message("维里奈，在吗", sender="u1")) is None
        assert await _arrive(stage, _message("维里奈，在吗", sender="u2")) is not None

    async def test_cooldown_after_exit(self, stage: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(persona_stage, "_random", lambda: 0.0)
        assert await _arrive(stage, _message("维里奈，在吗")) is not None
        await _round(stage)
        assert persona_stage.on_stage_status(CHAT_KEY) is None
        # 被提到：退场 600 秒内不再出场
        stage.clock.now += 100
        assert await _arrive(stage, _message("维里奈又在偷懒", sender="u2")) is None
        # 被点名：冷却是十分之一（60 秒），已经过了
        assert await _arrive(stage, _message("维里奈，回来", sender="u2")) is not None
        persona_stage.reset_stage()
        assert await _arrive(stage, _message("维里奈，在吗", sender="u3")) is not None
        await _round(stage)
        stage.clock.now += 30
        assert await _arrive(stage, _message("维里奈，回来", sender="u3")) is None

    async def test_naming_the_lead_sends_the_cameo_off(self, stage: SimpleNamespace) -> None:
        await _arrive(stage, _message("维里奈，在吗"))
        await _round(stage, code="first", stay=True)
        assert persona_stage.on_stage_status(CHAT_KEY) is not None
        match = await _arrive(stage, _message("薄荷，管管她"))
        assert match is not None and match.request.kind == persona_stage.ROLE_LEAD
        speaker = await persona_stage.begin_round(stage.channel, "second", channel_config=stage.cfg)
        assert speaker is not None and not speaker.is_cameo
        assert persona_stage.on_stage_status(CHAT_KEY) is None
        assert speaker.recently_left == "维里奈"

    async def test_at_all_announcement_mentioning_her_is_only_a_mention(
        self, stage: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """只 @全体成员 的群公告不是在叫 Bot：提到客串只算「被提到」，按概率出场，不算点名

        与 `message_service` 判「明示叫 Bot」同一口径；算成点名的话这一轮会被记成明示，还会绕过概率闸
        """
        announcement = _message("今晚八点开会，维里奈那边的活动顺延", is_tome=1, at_all_only=True)
        monkeypatch.setattr(persona_stage, "_random", lambda: 0.99)
        assert await _arrive(stage, announcement) is None, "概率没掷中就不出场"
        monkeypatch.setattr(persona_stage, "_random", lambda: 0.3)
        match = await _arrive(stage, announcement)
        assert match is not None and match.request.reason == persona_stage.REASON_MENTIONED
        assert not persona_stage.is_named_match(match)

    async def test_at_all_together_with_at_bot_still_names_her(
        self, stage: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """同时 @Bot（匹配器不标 `at_all_only`）照旧是在叫 Bot，提到她就是点名"""
        monkeypatch.setattr(persona_stage, "_random", lambda: 0.99)
        match = await _arrive(stage, _message("今晚八点开会，维里奈那边的活动顺延", is_tome=1))
        assert match is not None and match.request.reason == persona_stage.REASON_NAMED
        assert persona_stage.is_named_match(match)

    async def test_at_all_announcement_naming_the_lead_does_not_send_the_cameo_off(
        self, stage: SimpleNamespace
    ) -> None:
        """客串在场时，只 @全体成员 的公告里提到主演不算点名主演：不请客串下场，也不记成明示"""
        await _arrive(stage, _message("维里奈，在吗"))
        await _round(stage, code="first", stay=True)
        assert persona_stage.on_stage_status(CHAT_KEY) is not None

        match = await _arrive(stage, _message("今晚八点开会，薄荷记得提醒大家", is_tome=1, at_all_only=True))
        assert not persona_stage.is_named_match(match)
        assert match is None
        speaker = await persona_stage.begin_round(stage.channel, "second", channel_config=stage.cfg)
        assert speaker is not None and speaker.is_cameo and speaker.preset_id == stage.verina.id

    async def test_private_chat_never_matches(self, stage: SimpleNamespace) -> None:
        private = SimpleNamespace(chat_key=CHAT_KEY, instance_key=INSTANCE, chat_type="private")
        assert (
            await persona_stage.match_cameo(_message("维里奈，在吗"), private, stage.cfg, lead_preset=stage.lead)
            is None
        )

    async def test_lead_switch_clears_the_stage(self, stage: SimpleNamespace) -> None:
        await _arrive(stage, _message("维里奈，在吗"))
        await _round(stage, code="first", stay=True)
        await stage.channel.set_preset(stage.jinhsi.id)
        speaker = await persona_stage.begin_round(stage.channel, "second", channel_config=stage.cfg)
        assert speaker is not None and not speaker.is_cameo and speaker.lead_name == "今汐"
        assert persona_stage.on_stage_status(CHAT_KEY) is None


class TestGroupOnly:
    """K12：一期只做群聊。入站之外，`begin_round` 与 `/cameo` 也要卡住"""

    @pytest.fixture
    async def private(self, db: Any, gate_on: Any, clock: _Clock, monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
        del db, gate_on, clock
        lead = await _preset("薄荷")
        verina = await _preset("维里奈")
        channel = await _channel(lead.id, channel_type="private")
        cfg = _cast_config([verina.id])

        async def effective(_self: Any) -> Any:
            return cfg

        monkeypatch.setattr(DBChatChannel, "get_effective_config", effective)
        return SimpleNamespace(channel=channel, cfg=cfg, verina=verina)

    async def test_cameo_command_is_refused_in_a_private_chat(self, private: SimpleNamespace) -> None:
        response = await CameoCommand().execute(_context(), "维里奈")
        assert response.status == CommandResponseStatus.ERROR
        assert "只在群聊里可用" in response.message
        assert persona_stage.pending_status(CHAT_KEY) is None

    async def test_no_cameo_enters_a_private_chat_even_with_a_pending_request(self, private: SimpleNamespace) -> None:
        persona_stage.request_entry(CHAT_KEY, private.verina.id)
        assert await persona_stage.begin_round(private.channel, CODE, channel_config=private.cfg) is None
        assert persona_stage.cameo_preset_id(CODE) is None
        assert persona_stage.pending_status(CHAT_KEY) is None, "私聊里不留舞台状态"


class TestStageHousekeeping:
    async def test_per_user_count_is_taken_only_when_she_enters(self, stage: SimpleNamespace) -> None:
        """登记时不记次数：同一批里被管理员命令顶掉的那次点名，不占这个人每小时的额度"""
        stage.cfg.PERSONA_CAMEO_PER_USER_HOURLY_LIMIT = 1
        stage.cfg.PERSONA_CAMEO_COOLDOWN_SECONDS = 0
        assert await _arrive(stage, _message("维里奈，在吗", sender="u1")) is not None
        persona_stage.request_entry(CHAT_KEY, stage.jinhsi.id)
        speaker = await _round(stage, code="by-command")
        assert speaker.preset_id == stage.jinhsi.id
        assert persona_stage._stages[CHAT_KEY].user_entries == {}  # noqa: SLF001

        assert await _arrive(stage, _message("维里奈，在吗", sender="u1")) is not None
        speaker = await _round(stage, code="by-u1")
        assert speaker.preset_id == stage.verina.id
        assert len(persona_stage._stages[CHAT_KEY].user_entries["u1"]) == 1  # noqa: SLF001
        assert await _arrive(stage, _message("今汐，在吗", sender="u1")) is None, "真正出场过一次，额度用完"

    async def test_expired_per_user_windows_are_dropped(self, stage: SimpleNamespace) -> None:
        await _arrive(stage, _message("维里奈，在吗", sender="u1"))
        await _round(stage)
        assert "u1" in persona_stage._stages[CHAT_KEY].user_entries  # noqa: SLF001

        stage.clock.now += persona_stage.HOUR_SECONDS + 1
        await persona_stage.begin_round(stage.channel, "later", channel_config=stage.cfg)
        assert persona_stage._stages[CHAT_KEY].user_entries == {}, "空了的人整个删掉"  # noqa: SLF001

    async def test_messages_without_a_cast_name_do_not_query(
        self, stage: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """名字缓存命中时，消息里一个名字都没有就不查库；名单配置一变缓存就失效"""
        assert await _arrive(stage, _message("维里奈，在吗")) is not None
        queries: List[int] = []
        real_filter = DBPreset.filter

        def counting(*args: Any, **kwargs: Any) -> Any:
            queries.append(1)
            return real_filter(*args, **kwargs)

        monkeypatch.setattr(DBPreset, "filter", counting)
        for text in ("今天天气不错", "有人在吗", "薄荷今天好安静"):
            assert await _arrive(stage, _message(text, sender="u9")) is None
        assert queries == [], "没有名单上的名字：不查库"

        assert await _arrive(stage, _message("今汐，你来", sender="u9")) is not None
        assert len(queries) == 1, "有名字才查"

        stage.cfg.PERSONA_CAMEO_PRESET_IDS = [stage.verina.id]
        queries.clear()
        assert await _arrive(stage, _message("今汐，你来", sender="u8")) is None
        assert len(queries) == 1, "名单配置变了：缓存失效，重新查一次"
        queries.clear()
        assert await _arrive(stage, _message("今汐，你来", sender="u8")) is None
        assert queries == [], "新名单里没有她：按新缓存直接判掉"

        stage.clock.now += persona_stage.CAST_ALIAS_CACHE_SECONDS + 1
        assert await _arrive(stage, _message("今汐，你来", sender="u8")) is None
        assert len(queries) == 1, "缓存过期后重新查"


class TestOnStageHitDoesNotOutliveHerStint:
    """她在场时被叫到不过闸，只对「她还在场」成立：她退场了，这个请求不能把她当成新的一次出场再拉回来"""

    async def test_mention_during_her_round_does_not_bring_her_back(
        self, stage: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(persona_stage, "_random", lambda: 0.99)
        assert await _arrive(stage, _message("维里奈，在吗", sender="u1")) is not None
        first = await persona_stage.begin_round(stage.channel, "r1", channel_config=stage.cfg)
        assert first is not None and first.is_cameo

        # 她这一轮还在跑：有人提到她，按「她在场」登记
        match = await _arrive(stage, _message("维里奈又出来了哈哈", sender="u2"))
        assert match is not None and match.request.on_stage_hit

        # 她没要求留下：说完退场，这个请求随她作废
        persona_stage.end_round("r1", "ok")
        assert persona_stage.on_stage_status(CHAT_KEY) is None
        assert persona_stage.pending_status(CHAT_KEY) is None
        second = await persona_stage.begin_round(stage.channel, "r2", channel_config=stage.cfg)
        assert second is not None and not second.is_cameo
        assert len(persona_stage._stages[CHAT_KEY].entries) == 1  # noqa: SLF001

    async def test_stay_still_answers_the_call(self, stage: SimpleNamespace) -> None:
        """她要求留下：在场时被叫到的请求照常让她接着说"""
        assert await _arrive(stage, _message("维里奈，在吗", sender="u1")) is not None
        await persona_stage.begin_round(stage.channel, "r1", channel_config=stage.cfg)
        assert await _arrive(stage, _message("维里奈，你接着说", sender="u2")) is not None
        assert persona_stage.request_stay("r1")[0] == persona_stage.STAY_OK
        persona_stage.end_round("r1", "ok")
        second = await persona_stage.begin_round(stage.channel, "r2", channel_config=stage.cfg)
        assert second is not None and second.is_cameo and second.reason == persona_stage.REASON_STAYING
        assert second.round_index == 2

    async def test_round_cap_holds_while_people_keep_mentioning_her(self, stage: SimpleNamespace) -> None:
        assert await _arrive(stage, _message("维里奈，在吗", sender="u1")) is not None
        speakers: List[persona_stage.StageSpeaker] = []
        for index in range(6):
            code = f"r{index}"
            speaker = await persona_stage.begin_round(stage.channel, code, channel_config=stage.cfg)
            assert speaker is not None
            speakers.append(speaker)
            if speaker.is_cameo:
                persona_stage.request_stay(code)
            await _arrive(stage, _message(f"维里奈说得对{index}", sender=f"fan{index}"))
            persona_stage.end_round(code, "ok")
        assert [s.is_cameo for s in speakers] == [True, True, True, False, False, False]
        assert [s.round_index for s in speakers[:3]] == [1, 2, 3]
        assert len(persona_stage._stages[CHAT_KEY].entries) == 1  # noqa: SLF001

    async def test_hourly_limit_holds(self, stage: SimpleNamespace) -> None:
        stage.cfg.PERSONA_CAMEO_HOURLY_LIMIT = 1
        assert await _arrive(stage, _message("维里奈，在吗", sender="u1")) is not None
        await persona_stage.begin_round(stage.channel, "r1", channel_config=stage.cfg)
        assert await _arrive(stage, _message("维里奈，你好", sender="u2")) is not None
        persona_stage.end_round("r1", "ok")
        second = await persona_stage.begin_round(stage.channel, "r2", channel_config=stage.cfg)
        assert second is not None and not second.is_cameo
        assert len(persona_stage._stages[CHAT_KEY].entries) == 1  # noqa: SLF001

    async def test_request_is_dropped_when_begin_round_caps_her(self, stage: SimpleNamespace) -> None:
        """end_round 留下了她，但下一轮开始时按时长封顶请她下去：同一轮里登记的免检请求也作废"""
        assert await _arrive(stage, _message("维里奈，在吗", sender="u1")) is not None
        await persona_stage.begin_round(stage.channel, "r1", channel_config=stage.cfg)
        persona_stage.request_stay("r1")
        assert await _arrive(stage, _message("维里奈，你好", sender="u2")) is not None
        persona_stage.end_round("r1", "ok")
        stage.clock.now += 601
        speaker = await persona_stage.begin_round(stage.channel, "r2", channel_config=stage.cfg)
        assert speaker is not None and not speaker.is_cameo

    async def test_time_capped_stint_is_not_on_stage(
        self, stage: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """留场超时后没人说话：她不再算在场，被提到要过冷却与概率；/cameo 也不再显示她在场"""
        monkeypatch.setattr(persona_stage, "_random", lambda: 0.0)
        assert await _arrive(stage, _message("维里奈，在吗", sender="u1")) is not None
        await persona_stage.begin_round(stage.channel, "r1", channel_config=stage.cfg)
        persona_stage.request_stay("r1")
        persona_stage.end_round("r1", "ok")
        stage.clock.now += 700
        assert persona_stage.on_stage_status(CHAT_KEY) is None
        # 时长在第 600 秒到点，冷却从那时算：被提到还要等 500 秒
        assert await _arrive(stage, _message("维里奈去哪了", sender="u2")) is None
        speaker = await persona_stage.begin_round(stage.channel, "r2", channel_config=stage.cfg)
        assert speaker is not None and not speaker.is_cameo

        # 点名的冷却（60 秒）早过了：按新的一次出场进来，记一次出场
        persona_stage.reset_stage()
        assert await _arrive(stage, _message("维里奈，在吗", sender="u1")) is not None
        await persona_stage.begin_round(stage.channel, "r3", channel_config=stage.cfg)
        persona_stage.request_stay("r3")
        persona_stage.end_round("r3", "ok")
        stage.clock.now += 700
        match = await _arrive(stage, _message("维里奈，你在吗", sender="u2"))
        assert match is not None and match.counts_entry and not match.request.on_stage_hit
        speaker = await persona_stage.begin_round(stage.channel, "r4", channel_config=stage.cfg)
        assert speaker is not None and speaker.is_cameo and speaker.round_index == 1
        assert len(persona_stage._stages[CHAT_KEY].entries) == 2  # noqa: SLF001

    async def test_mention_during_her_last_round_is_gated(self, stage: SimpleNamespace) -> None:
        """她在说最后一轮：被叫到不再免检，冷却从这一轮收尾算"""
        stage.cfg.PERSONA_CAMEO_MAX_STAY_ROUNDS = 1
        assert await _arrive(stage, _message("维里奈，在吗", sender="u1")) is not None
        await persona_stage.begin_round(stage.channel, "r1", channel_config=stage.cfg)
        assert await _arrive(stage, _message("维里奈，你再说一句", sender="u2")) is None
        persona_stage.end_round("r1", "ok")
        speaker = await persona_stage.begin_round(stage.channel, "r2", channel_config=stage.cfg)
        assert speaker is not None and not speaker.is_cameo


class TestAtMarkupIsNotAName:
    """适配器渲染的 at 标记不参与名字判断：OneBot 把句中 @Bot 渲染成带主演名的标记"""

    async def _cameo_staying(self, stage: SimpleNamespace) -> None:
        assert await _arrive(stage, _message("维里奈，在吗", sender="u1")) is not None
        await persona_stage.begin_round(stage.channel, "r1", channel_config=stage.cfg)
        assert persona_stage.request_stay("r1")[0] == persona_stage.STAY_OK
        persona_stage.end_round("r1", "ok")
        assert persona_stage.on_stage_status(CHAT_KEY) is not None

    async def test_mid_message_at_bot_keeps_the_cameo(self, stage: SimpleNamespace) -> None:
        await self._cameo_staying(stage)
        text = "你刚才那句再说一遍 [@id:10001;nickname:薄荷@] 好吗"
        assert await _arrive(stage, _message(text, sender="u2", is_tome=1)) is None
        speaker = await persona_stage.begin_round(stage.channel, "r2", channel_config=stage.cfg)
        assert speaker is not None and speaker.is_cameo and speaker.preset_id == stage.verina.id
        assert speaker.reason == persona_stage.REASON_STAYING

    async def test_typing_the_leads_name_still_calls_the_lead(self, stage: SimpleNamespace) -> None:
        await self._cameo_staying(stage)
        text = "薄荷，你来说 [@id:10001;nickname:薄荷@]"
        match = await _arrive(stage, _message(text, sender="u2", is_tome=1))
        assert match is not None and match.request.kind == persona_stage.ROLE_LEAD
        speaker = await persona_stage.begin_round(stage.channel, "r2", channel_config=stage.cfg)
        assert speaker is not None and not speaker.is_cameo

    async def test_at_a_member_named_like_her_is_not_a_mention(
        self, stage: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(persona_stage, "_random", lambda: 0.0)
        assert await _arrive(stage, _message("[@id:20002;nickname:维里奈@] 晚上开黑吗", sender="u2")) is None
        # 后面真的打了她的名字时照常算
        match = await _arrive(stage, _message("[@id:20002;nickname:阿明@] 维里奈，你也来", sender="u2"))
        assert match is not None and match.request.reason == persona_stage.REASON_NAMED


class TestLeadOutranksMentionedCameo:
    """优先级「点名客串 > 点名主演 > 被提到的客串」"""

    async def test_calling_the_lead_sends_off_a_cameo_who_is_only_mentioned(self, stage: SimpleNamespace) -> None:
        assert await _arrive(stage, _message("维里奈，在吗", sender="u1")) is not None
        await persona_stage.begin_round(stage.channel, "r1", channel_config=stage.cfg)
        persona_stage.request_stay("r1")
        persona_stage.end_round("r1", "ok")

        match = await _arrive(stage, _message("薄荷，管管维里奈", sender="u2"))
        assert match is not None and match.request.kind == persona_stage.ROLE_LEAD
        speaker = await persona_stage.begin_round(stage.channel, "r2", channel_config=stage.cfg)
        assert speaker is not None and not speaker.is_cameo
        assert persona_stage.on_stage_status(CHAT_KEY) is None

    async def test_calling_the_lead_beats_a_mention_in_the_same_message(
        self, stage: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(persona_stage, "_random", lambda: 0.1)
        match = await _arrive(stage, _message("薄荷，维里奈那家伙又迟到了", sender="u1"))
        assert match is not None and match.request.kind == persona_stage.ROLE_LEAD
        speaker = await persona_stage.begin_round(stage.channel, "r1", channel_config=stage.cfg)
        assert speaker is not None and not speaker.is_cameo
        assert persona_stage._stages[CHAT_KEY].entries == deque()  # noqa: SLF001

    async def test_calling_the_lead_beats_an_earlier_mention_in_the_batch(
        self, stage: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(persona_stage, "_random", lambda: 0.1)
        assert await _arrive(stage, _message("维里奈那家伙又迟到了", sender="u1")) is not None
        match = await _arrive(stage, _message("薄荷，别理她", sender="u2"))
        assert match is not None and match.request.kind == persona_stage.ROLE_LEAD
        speaker = await persona_stage.begin_round(stage.channel, "r1", channel_config=stage.cfg)
        assert speaker is not None and not speaker.is_cameo

    async def test_naming_the_cameo_still_beats_the_lead(self, stage: SimpleNamespace) -> None:
        match = await _arrive(stage, _message("维里奈，薄荷说你迟到了", sender="u1"))
        assert match is not None and match.request.reason == persona_stage.REASON_NAMED
        # @Bot 且打了主演名：@ 的是主演，正文里只是提到的客串不算被点名
        persona_stage.reset_stage()
        match = await _arrive(stage, _message("薄荷你看维里奈又迟到了", sender="u1", is_tome=1))
        assert match is not None and match.request.kind == persona_stage.ROLE_LEAD

    async def test_calling_the_lead_with_nothing_to_yield_registers_nothing(self, stage: SimpleNamespace) -> None:
        """没有客串在场、没有待出场的请求、也没提到客串：不登记任何东西，与没有客串时一样"""
        assert await _arrive(stage, _message("维里奈，在吗", sender="u1")) is not None
        await _round(stage)
        assert await _arrive(stage, _message("薄荷，今天吃什么", sender="u2")) is None
        assert persona_stage.pending_status(CHAT_KEY) is None


class TestBlockedEntryIsVisible:
    """被冷却、上限、概率挡下时留一行带原因的日志；/cameo 列表显示本小时次数与冷却"""

    @pytest.fixture
    def captured(self) -> Any:
        from nekro_agent.core.logger import logger

        lines: List[str] = []
        sink_id = logger.add(lambda message: lines.append(str(message)), level="TRACE")
        yield lines
        logger.remove(sink_id)

    @staticmethod
    def _blocked(lines: List[str]) -> List[str]:
        return [line for line in lines if "客串未出场" in line]

    async def test_each_gate_leaves_a_reason(
        self, stage: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, captured: List[str]
    ) -> None:
        monkeypatch.setattr(persona_stage, "_random", lambda: 0.99)
        assert await _arrive(stage, _message("维里奈那家伙又迟到了")) is None
        assert any("reason=probability" in line and "DEBUG" in line for line in self._blocked(captured))
        assert all("又迟到了" not in line for line in self._blocked(captured)), "不记消息原文"

        captured.clear()
        assert await _arrive(stage, _message("维里奈，出来")) is not None
        await _round(stage)
        stage.clock.now += 10
        assert await _arrive(stage, _message("维里奈，再出来")) is None
        assert any("reason=cooldown" in line and "INFO" in line for line in self._blocked(captured))

        captured.clear()
        stage.clock.now += 100
        stage.cfg.PERSONA_CAMEO_PER_USER_HOURLY_LIMIT = 1
        assert await _arrive(stage, _message("维里奈，再出来")) is None
        assert any("reason=per_user" in line and "used=1/1" in line for line in self._blocked(captured))

        captured.clear()
        stage.cfg.PERSONA_CAMEO_HOURLY_LIMIT = 1
        assert await _arrive(stage, _message("维里奈，再出来", sender="u2")) is None
        assert any("reason=hourly" in line and "used=1/1" in line for line in self._blocked(captured))

    async def test_named_block_info_is_rate_limited(self, stage: SimpleNamespace, captured: List[str]) -> None:
        stage.cfg.PERSONA_CAMEO_HOURLY_LIMIT = 0
        for _ in range(3):
            assert await _arrive(stage, _message("维里奈，出来")) is None
        infos = [line for line in self._blocked(captured) if "INFO" in line]
        assert len(infos) == 1 and len(self._blocked(captured)) == 3
        stage.clock.now += persona_stage.GATE_LOG_INTERVAL_SECONDS
        assert await _arrive(stage, _message("维里奈，出来")) is None
        assert len([line for line in self._blocked(captured) if "INFO" in line]) == 2

    async def test_listing_shows_hourly_count_and_cooldown(
        self, stage: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        async def effective(_self: Any) -> Any:
            return stage.cfg

        monkeypatch.setattr(DBChatChannel, "get_effective_config", effective)
        assert await _arrive(stage, _message("维里奈，在吗")) is not None
        await _round(stage)
        stage.clock.now += 30
        listing = await CameoCommand().execute(_context(), "")
        assert "本小时出场：1/6 次" in listing.message
        assert "每人每小时最多引出 2 次" in listing.message
        assert "冷却中：维里奈（点名还要等 30 秒，被提到还要等 570 秒）" in listing.message
        assert "今汐" not in listing.message.split("冷却中")[-1]

        stage.clock.now += 60
        listing = await CameoCommand().execute(_context(), "")
        assert "冷却中：维里奈（点名可以出场，被提到还要等 510 秒）" in listing.message


# ---------------------------------------------------------------------------
# 2. 留场封顶
# ---------------------------------------------------------------------------


class TestStay:
    async def test_leaves_after_one_round_without_staying(self, stage: SimpleNamespace) -> None:
        await _arrive(stage, _message("维里奈，在吗"))
        speaker = await _round(stage)
        assert speaker.is_cameo
        assert persona_stage.on_stage_status(CHAT_KEY) is None
        assert stage.evaluations == [(CHAT_KEY, stage.verina.id, stage.evaluations[0][2])]

    async def test_stay_is_capped_by_rounds(self, stage: SimpleNamespace) -> None:
        await _arrive(stage, _message("维里奈，在吗"))
        speakers = [await _round(stage, code=f"r{index}", stay=True) for index in range(3)]
        assert [speaker.is_cameo for speaker in speakers] == [True, True, True]
        assert [speaker.round_index for speaker in speakers] == [1, 2, 3]
        assert persona_stage.on_stage_status(CHAT_KEY) is None
        assert len(stage.evaluations) == 1
        nxt = await persona_stage.begin_round(stage.channel, "r3", channel_config=stage.cfg)
        assert nxt is not None and not nxt.is_cameo

    async def test_stay_is_capped_by_time(self, stage: SimpleNamespace) -> None:
        await _arrive(stage, _message("维里奈，在吗"))
        await _round(stage, code="r0", stay=True)
        assert persona_stage.on_stage_status(CHAT_KEY) is not None
        stage.clock.now += 601
        speaker = await persona_stage.begin_round(stage.channel, "r1", channel_config=stage.cfg)
        assert speaker is not None and not speaker.is_cameo

    async def test_stay_request_is_refused_at_cap(self, stage: SimpleNamespace) -> None:
        stage.cfg.PERSONA_CAMEO_MAX_STAY_ROUNDS = 1
        await _arrive(stage, _message("维里奈，在吗"))
        await persona_stage.begin_round(stage.channel, CODE, channel_config=stage.cfg)
        code, _speaker = persona_stage.request_stay(CODE)
        assert code == persona_stage.STAY_AT_CAP

    async def test_failed_round_always_exits(self, stage: SimpleNamespace) -> None:
        await _arrive(stage, _message("维里奈，在吗"))
        await _round(stage, outcome="blocked", stay=True)
        assert persona_stage.on_stage_status(CHAT_KEY) is None

    async def test_stay_tool_only_in_cameo_rounds(self, stage: SimpleNamespace) -> None:
        from plugins.builtin import persona_cameo

        lead_round = await persona_stage.begin_round(stage.channel, "lead", channel_config=stage.cfg)
        assert lead_round is not None and not lead_round.is_cameo
        assert await persona_cameo.collect_cameo_methods(SimpleNamespace(one_time_code="lead")) == []
        with pytest.raises(ValueError):
            await persona_cameo.stay_on_stage(SimpleNamespace(one_time_code="lead"))  # type: ignore[arg-type]

        await _arrive(stage, _message("维里奈，在吗"))
        await persona_stage.begin_round(stage.channel, CODE, channel_config=stage.cfg)
        ctx = SimpleNamespace(one_time_code=CODE)
        assert await persona_cameo.collect_cameo_methods(ctx) == [persona_cameo.stay_on_stage]  # type: ignore[arg-type]
        reply = await persona_cameo.stay_on_stage(ctx)  # type: ignore[arg-type]
        assert "2 轮" in reply
        persona_stage.end_round(CODE, "ok")
        assert persona_stage.on_stage_status(CHAT_KEY) is not None

    async def test_switch_preset_and_rank_are_hidden_in_cameo_rounds(self, stage: SimpleNamespace) -> None:
        from plugins.builtin import affection_rank, preset_switch

        await _arrive(stage, _message("维里奈，在吗"))
        await persona_stage.begin_round(stage.channel, CODE, channel_config=stage.cfg)
        ctx = SimpleNamespace(one_time_code=CODE, channel_type="group")
        assert await preset_switch.collect_preset_methods(ctx) == []  # type: ignore[arg-type]
        assert await affection_rank.collect_available_methods(ctx) == []  # type: ignore[arg-type]
        lead_ctx = SimpleNamespace(one_time_code="", channel_type="group")
        assert await affection_rank.collect_available_methods(lead_ctx) != []  # type: ignore[arg-type]


class TestChannelReset:
    """`/reset` 重开对话：舞台跟着重来，但冷却与每小时计数不能借重置清零"""

    @pytest.fixture(autouse=True)
    def _no_plugin_hooks(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from nekro_agent.services.plugin.collector import plugin_collector

        async def _noop(*_args: Any, **_kwargs: Any) -> None:
            return None

        monkeypatch.setattr(plugin_collector, "chat_channel_on_reset", _noop)

    async def test_staying_cameo_leaves_on_reset(self, stage: SimpleNamespace) -> None:
        persona_stage.request_entry(CHAT_KEY, stage.verina.id)
        first = await _round(stage, code="r1", stay=True)
        assert first.is_cameo and persona_stage.on_stage_status(CHAT_KEY) is not None

        await stage.channel.reset_channel()
        stage.clock.now += 5

        assert persona_stage.on_stage_status(CHAT_KEY) is None
        nxt = await persona_stage.begin_round(stage.channel, "r2", channel_config=stage.cfg)
        assert nxt is not None and not nxt.is_cameo, "重置后的第一轮回到主演"
        assert nxt.recently_left == "", "新对话里没有她的话，主演的舞台说明不说她刚出场过"
        assert "刚才出场过" not in persona_stage.render_stage_note(nxt, "r2")
        # 退场流程照常走：评估登记了一次
        assert [call[1] for call in stage.evaluations] == [stage.verina.id]
        # 冷却与每小时计数保留：重置不能用来绕过出场限流
        gate = persona_stage.gate_status(CHAT_KEY, stage.cfg)
        assert gate.hourly_used == 1
        assert [entry[0] for entry in gate.cooldowns] == [stage.verina.id]

    async def test_pending_requests_do_not_cross_reset(self, stage: SimpleNamespace) -> None:
        persona_stage.request_entry(CHAT_KEY, stage.jinhsi.id)
        assert persona_stage.pending_status(CHAT_KEY) is not None

        await stage.channel.reset_channel()

        assert persona_stage.pending_status(CHAT_KEY) is None
        speaker = await persona_stage.begin_round(stage.channel, "r1", channel_config=stage.cfg)
        assert speaker is not None and not speaker.is_cameo

    async def test_recent_exit_note_is_dropped_on_reset(self, stage: SimpleNamespace) -> None:
        await _arrive(stage, _message("维里奈，在吗"))
        await _round(stage, code="r1")
        before = await persona_stage.begin_round(stage.channel, "r2", channel_config=stage.cfg)
        assert before is not None and before.recently_left == "维里奈", "对照：不重置时主演知道她刚退场"
        persona_stage.end_round("r2", "ok")

        await stage.channel.reset_channel()

        after = await persona_stage.begin_round(stage.channel, "r3", channel_config=stage.cfg)
        assert after is not None and after.recently_left == ""

    async def test_round_in_flight_during_reset_ends_quietly(self, stage: SimpleNamespace) -> None:
        persona_stage.request_entry(CHAT_KEY, stage.verina.id)
        speaker = await persona_stage.begin_round(stage.channel, "r1", channel_config=stage.cfg)
        assert speaker is not None and speaker.is_cameo

        await stage.channel.reset_channel()

        # 这一轮里客串还想留下：她已经不在场
        assert persona_stage.request_stay("r1")[0] == persona_stage.STAY_NOT_CAMEO
        persona_stage.end_round("r1", "ok")
        assert persona_stage.on_stage_status(CHAT_KEY) is None
        assert len(stage.evaluations) == 1, "重置时退场过一次，收尾不再重复退场"

    async def test_stage_failure_does_not_block_reset(
        self, stage: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def _boom(_chat_key: str) -> None:
            raise RuntimeError("stage broken")

        monkeypatch.setattr(persona_stage, "on_channel_reset", _boom)
        old_start = stage.channel.conversation_start_time

        await stage.channel.reset_channel()

        assert stage.channel.conversation_start_time > old_start


# ---------------------------------------------------------------------------
# 3. 客串轮的提示词
# ---------------------------------------------------------------------------


def _speaker(
    *, cameo: bool = True, others_in_window: bool = False, recently_left: str = ""
) -> persona_stage.StageSpeaker:
    verina = persona_stage.CastMember(
        preset_id=2,
        name="维里奈",
        aliases=("维里奈",),
        preset=SimpleNamespace(id=2, name="维里奈", content="你是维里奈。"),
    )
    jinhsi = persona_stage.CastMember(
        preset_id=3,
        name="今汐",
        aliases=("今汐",),
        preset=SimpleNamespace(id=3, name="今汐", content="你是今汐。"),
    )
    lead = SimpleNamespace(id=1, name="薄荷", content="你是薄荷。")
    return persona_stage.StageSpeaker(
        chat_key=CHAT_KEY,
        role=persona_stage.ROLE_CAMEO if cameo else persona_stage.ROLE_LEAD,
        preset_id=2 if cameo else 1,
        name="维里奈" if cameo else "薄荷",
        preset=verina.preset if cameo else lead,
        reason=persona_stage.REASON_MENTIONED if cameo else persona_stage.REASON_LEAD,
        lead_preset_id=1,
        lead_name="薄荷",
        cast=(verina, jinhsi),
        max_rounds=3,
        max_seconds=600,
        round_index=1,
        others_in_window=others_in_window,
        recently_left=recently_left,
    )


class _FakeDbMessage:
    is_system = False

    def __init__(self, message_id: str, calls: List[Dict[str, Any]]) -> None:
        self.message_id = message_id
        self.ext_data_obj = SimpleNamespace(ref_msg_id="")
        self._calls = calls

    def parse_content_data(self) -> List[Any]:
        return []

    def parse_chat_history_prompt(self, *_args: Any, **kwargs: Any) -> str:
        self._calls.append(kwargs)
        return f"[{self.message_id}]"


class _FakeConfig:
    AI_CHAT_CONTEXT_EXPIRE_SECONDS = 0
    AI_CHAT_CONTEXT_MAX_LENGTH = 10
    AI_SYSTEM_NOTIFY_WINDOW_SIZE = 0
    AI_SYSTEM_NOTIFY_LIMIT = 0
    AI_VISION_IMAGE_LIMIT = 10
    AI_VISION_IMAGE_SIZE_LIMIT_KB = 1024 * 1024
    MEMORY_ENABLE_ENHANCED_RETRIEVAL = False
    AI_ALWAYS_INCLUDE_MSG_ID = False
    AI_CONTEXT_LENGTH_PER_SESSION = 100000
    PROMPT_ADVANCED_SLOTS_ENABLED = False
    PERSONA_CAMEO_PRESET_IDS = [2, 3]
    USE_MODEL_GROUP = "default"
    MODEL_GROUPS = {
        "default": SimpleNamespace(
            CHAT_MODEL="fake-model",
            BASE_URL="https://example.invalid/v1",
            ENABLE_VISION=False,
            ENABLE_COT=False,
            PREFILL_MODE="off",
        ),
    }


class _FakeChannel:
    chat_key = CHAT_KEY
    conversation_start_time = dt.datetime(2000, 1, 1)
    workspace_id = None
    adapter_key = ADAPTER
    instance_key = INSTANCE
    channel_name = "测试群"
    channel_type = "group"

    def __init__(self, cfg: Any) -> None:
        self._cfg = cfg
        self.adapter = SimpleNamespace(chat_key_rules=["group_<id>"], config=SimpleNamespace(SESSION_ENABLE_AT=False))

    async def get_preset(self) -> Any:
        return SimpleNamespace(id=1, name="薄荷", content="你是薄荷。")

    async def get_effective_preset_id(self) -> int:
        return 1

    async def get_effective_config(self) -> Any:
        return self._cfg


@pytest.fixture
def prompt_env(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    """真模板、真编译器拼一遍提示词；查库与外部服务换成替身，记下各消费点拿到的人设"""
    from nekro_agent.services.agent import round_prompt as round_prompt_module
    from nekro_agent.services.agent.templates import history as history_module
    from nekro_agent.services.memory import prompt_rounds
    from nekro_agent.services.tavern import runtime as tavern_runtime
    from nekro_agent.services.worldbook import runtime as wb_runtime
    from nekro_agent.services.worldbook import selection

    seen: Dict[str, Any] = {"affection": [], "worldbook": [], "evaluations": 0, "memory": [], "history": []}
    monkeypatch.setattr(config, "TAVERN_COMPAT_ENABLED", False)
    monkeypatch.setattr(config, "MEMORY_RECALL_PREFETCH", False)
    messages = [_FakeDbMessage("m1", seen["history"]), _FakeDbMessage("m2", seen["history"])]

    def fake_filter(*_args: Any, **_kwargs: Any) -> Any:
        class _QS:
            def order_by(self, *_a: Any, **_k: Any) -> "_QS":
                return self

            def limit(self, *_a: Any, **_k: Any) -> "_QS":
                return self

            def __await__(self) -> Any:
                async def _inner() -> List[_FakeDbMessage]:
                    return messages

                return _inner().__await__()

        return _QS()

    async def fake_memory(**kwargs: Any) -> str:
        seen["memory"].append(kwargs)
        return ""

    async def fake_worldbook(*_args: Any, **kwargs: Any) -> Any:
        seen["worldbook"].append(kwargs)
        return SimpleNamespace(state="skipped", dropped=[], groups=selection.RenderGroups(), budget=None, tokens={})

    async def fake_affection(**kwargs: Any) -> str:
        seen["affection"].append(kwargs)
        return ""

    def fake_schedule(*_args: Any, **_kwargs: Any) -> None:
        seen["evaluations"] += 1

    async def empty_plugins(*_args: Any, **_kwargs: Any) -> Any:
        return SimpleNamespace(system_prompt="", runtime_prompt="", depth_blocks=[])

    async def no_plugins(**_kwargs: Any) -> List[Any]:
        return []

    async def no_scope(*_args: Any, **_kwargs: Any) -> None:
        return None

    async def empty_dialog() -> List[Any]:
        return []

    async def none_async() -> None:
        return None

    async def self_info(_chat_key: str) -> Any:
        return SimpleNamespace(platform_name="qq", user_id="10001")

    async def runtime_prompt() -> str:
        return ""

    import nekro_agent.services.ops_agent.context_guard as guard_module

    monkeypatch.setattr(history_module.DBChatMessage, "filter", staticmethod(fake_filter))
    monkeypatch.setattr(history_module, "_inject_memory_context", fake_memory)
    monkeypatch.setattr(history_module, "is_domain_scope_enabled", lambda: False)
    monkeypatch.setattr(history_module, "supports_vision", lambda *_a, **_k: False)
    monkeypatch.setattr(guard_module, "note_rendered_history", lambda *_a, **_k: None)
    monkeypatch.setattr(wb_runtime, "resolve_round", fake_worldbook)
    monkeypatch.setattr(round_prompt_module, "render_affection_prompt", fake_affection)
    monkeypatch.setattr(round_prompt_module, "schedule_affection_evaluation", fake_schedule)
    monkeypatch.setattr(round_prompt_module, "render_plugins_prompt", empty_plugins)
    monkeypatch.setattr(round_prompt_module, "resolve_active_plugins", no_plugins)
    monkeypatch.setattr(round_prompt_module, "enforce_channel_model_group_scope", no_scope)
    monkeypatch.setattr(round_prompt_module, "render_ops_prompt_section", lambda _ctx: "")
    tavern_runtime._rounds.clear()  # noqa: SLF001
    wb_runtime._rounds.clear()  # noqa: SLF001
    prompt_rounds._rounds.clear()  # noqa: SLF001

    adapter = SimpleNamespace(
        set_dialog_example=empty_dialog,
        get_jinja_env=none_async,
        get_self_info=self_info,
        render_runtime_prompt=runtime_prompt,
    )
    channel = _FakeChannel(_FakeConfig())
    ctx = SimpleNamespace(adapter=adapter, from_chat_key=CHAT_KEY, db_chat_channel=channel)

    async def build(speaker: Optional[persona_stage.StageSpeaker] = None) -> Any:
        if speaker is not None:
            persona_stage._round_speakers[CODE] = speaker  # noqa: SLF001
        kwargs = {"speaker": speaker} if speaker is not None else {}
        built = await round_prompt_module.build_round_prompt(
            chat_key=CHAT_KEY,
            db_chat_channel=channel,  # type: ignore[arg-type]
            ctx=ctx,  # type: ignore[arg-type]
            one_time_code=CODE,
            trigger_message=SimpleNamespace(sender_nickname="阿明"),
            **kwargs,
        )
        tavern_runtime._rounds.clear()  # noqa: SLF001
        wb_runtime._rounds.clear()  # noqa: SLF001
        return built

    return SimpleNamespace(build=build, seen=seen, channel=channel)


def _system(built: Any) -> str:
    return str(built.messages[0].to_dict()["content"])


def _stage_body(system: str) -> str:
    match = re.search(rf"<{CODE} \| stage>\n(.*?)\n</{CODE} \| stage>", system, re.S)
    assert match is not None, system
    return match.group(1)


class TestCameoRoundPrompt:
    async def test_everything_follows_the_cameo(self, prompt_env: SimpleNamespace, gate_on: Any) -> None:
        del gate_on
        built = await prompt_env.build(_speaker())
        system = _system(built)

        assert "你是维里奈。" in system
        assert "你是薄荷。" not in system
        assert built.preset.name == "维里奈"
        assert prompt_env.seen["affection"][-1]["preset_id"] == 2
        assert prompt_env.seen["worldbook"][-1]["preset_id_override"] == 2
        assert prompt_env.seen["evaluations"] == 0
        assert prompt_env.seen["memory"][-1]["memory_preset_id"] == 2
        assert {call.get("speaker_preset_id") for call in prompt_env.seen["history"]} == {2}
        assert {call.get("unknown_speaker_is_other") for call in prompt_env.seen["history"]} == {True}

        body = _stage_body(system)
        assert body.startswith("你现在是「维里奈」，在这个频道客串。主演是「薄荷」")
        assert "id:10001" in body
        assert "今汐（客串）" in body
        assert "by:other_persona" in body
        assert "名单上其他角色" not in body, "标记的不一定是名单上的人（可能是换下去的旧主演）"
        assert len(body) <= persona_stage.CAMEO_NOTE_MAX_CHARS
        # 这一轮没有客串插件：不提 stay_on_stage
        assert "stay_on_stage" not in body

    async def test_lead_round_keeps_the_lead_and_only_gets_a_short_note_when_needed(
        self,
        prompt_env: SimpleNamespace,
        gate_on: Any,
    ) -> None:
        del gate_on
        quiet = await prompt_env.build(_speaker(cameo=False))
        assert "| stage>" not in _system(quiet)
        assert "preset_id" not in prompt_env.seen["affection"][-1]
        assert prompt_env.seen["worldbook"][-1]["preset_id_override"] is None
        assert prompt_env.seen["evaluations"] == 1
        assert "memory_preset_id" not in prompt_env.seen["memory"][-1]
        assert all("unknown_speaker_is_other" not in call for call in prompt_env.seen["history"]), "主演轮不变"

        persona_stage.reset_stage()
        noted = await prompt_env.build(_speaker(cameo=False, others_in_window=True, recently_left="维里奈"))
        body = _stage_body(_system(noted))
        assert body.startswith("你是这个频道的主演「薄荷」")
        assert "维里奈刚才出场过" in body
        assert len(body) <= persona_stage.LEAD_NOTE_MAX_CHARS
        assert "你是薄荷。" in _system(noted)

    def test_lead_note_does_not_say_marked_lines_are_the_cameos(self) -> None:
        """换过主演后，窗口里旧主演说的话也带标记：舞台说明只说「不是你说的」，不断言是客串说的"""
        for recently_left in ("", "维里奈"):
            note = persona_stage.render_stage_note(
                _speaker(cameo=False, others_in_window=True, recently_left=recently_left), CODE
            )
            body = _stage_body(note)
            assert "by:other_persona 的 Bot 发言不是你说的" in body
            assert "她们说的" not in body
            assert len(body) <= persona_stage.LEAD_NOTE_MAX_CHARS

    async def test_channel_summary_stays_the_leads(self, monkeypatch: pytest.MonkeyPatch, gate_on: Any) -> None:
        del gate_on
        from nekro_agent.services.agent.templates import history as history_module

        seen: List[tuple] = []

        async def latest(chat_key: str, preset_id: int) -> None:
            seen.append((chat_key, preset_id))

        async def memory_on(_channel: Any) -> bool:
            return True

        monkeypatch.setattr(history_module, "is_domain_scope_enabled", lambda: True)
        monkeypatch.setattr(history_module, "is_memory_enabled_for_channel", memory_on)
        monkeypatch.setattr(history_module, "get_latest_summary", latest)
        persona_stage._round_speakers[CODE] = _speaker()  # noqa: SLF001
        cfg = _FakeConfig()
        cfg.MEMORY_CHANNEL_SUMMARY_ENABLED = True  # type: ignore[attr-defined]

        await history_module._inject_channel_summary(_FakeChannel(cfg), CODE)  # noqa: SLF001

        assert seen == [(CHAT_KEY, 1)]

    async def test_affection_block_reads_the_cameos_key(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from nekro_agent.services.affection import prompt as affection_prompt

        seen: List[Optional[int]] = []

        async def participants(*_args: Any) -> List[tuple]:
            return [("u1", "阿明")]

        async def scopes(_channel: Any, accounts: List[str], *, preset_id: Optional[int] = None) -> Dict[str, Any]:
            seen.append(preset_id)
            raise RuntimeError("stop here")

        monkeypatch.setattr(affection_prompt, "_recent_participants", participants)
        monkeypatch.setattr(affection_prompt, "resolve_identity_scopes", scopes)
        cfg = SimpleNamespace(
            AFFECTION_ENABLE_SYSTEM=True, AFFECTION_ENABLE_PROMPT_INJECTION=True, AFFECTION_PROMPT_MAX_USERS=5
        )
        channel = SimpleNamespace(chat_key=CHAT_KEY)
        await affection_prompt.render_affection_prompt(db_chat_channel=channel, one_time_code=CODE, config=cfg)  # type: ignore[arg-type]
        await affection_prompt.render_affection_prompt(
            db_chat_channel=channel,  # type: ignore[arg-type]
            one_time_code=CODE,
            config=cfg,  # type: ignore[arg-type]
            preset_id=2,
        )
        assert seen == [None, 2]


# ---------------------------------------------------------------------------
# 4. 记忆预取：签名对不上就丢弃
# ---------------------------------------------------------------------------


class TestPrefetchSignature:
    async def test_lead_prefetch_is_dropped_in_a_cameo_round(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from nekro_agent.services.agent.templates import history as history_module
        from nekro_agent.services.memory import instance_scope, recall_prefetch
        from nekro_agent.services.memory.recall_contract import MemoryRecallPlan

        async def fake_scope(channel: Any, *, preset_id: Optional[int] = None) -> tuple:
            return ("scope", channel.chat_key, preset_id if preset_id is not None else 1)

        monkeypatch.setattr(instance_scope, "resolve_memory_scope", fake_scope)
        monkeypatch.setattr(history_module, "is_domain_scope_enabled", lambda: False)
        gate = history_module._MemoryRecallGate(  # noqa: SLF001
            workspace_id=0,
            resolved_max_items=8,
            cooldown_rounds=0,
            max_length=1000,
            chat_key=CHAT_KEY,
        )
        channel = _FakeChannel(_FakeConfig())
        lead_setup = await history_module._memory_recall_setup(gate, channel)  # noqa: SLF001
        cameo_setup = await history_module._memory_recall_setup(gate, channel, preset_id=2)  # noqa: SLF001
        assert history_module._recall_signature(gate, lead_setup) != history_module._recall_signature(gate, cameo_setup)  # noqa: SLF001

        prefetched = history_module.MemoryPrefetch(
            signature=history_module._recall_signature(gate, lead_setup),  # noqa: SLF001
            recall_plan=MemoryRecallPlan(),
            retrieval=None,
            judge=None,
        )

        async def wait_result(_handle: Any, _fingerprint: Any, **_kwargs: Any) -> Any:
            return prefetched

        monkeypatch.setattr(recall_prefetch, "wait_result", wait_result)
        handle = SimpleNamespace(cancel=lambda: None)
        assert await history_module._take_prefetched(handle, [], gate=gate, setup=lead_setup) is prefetched  # noqa: SLF001
        assert await history_module._take_prefetched(handle, [], gate=gate, setup=cameo_setup) is None  # noqa: SLF001

        # 走完整的注入：主演轮直接用预取的规划；客串轮丢掉它、当场重新规划
        plans: List[int] = []

        async def plan(_messages: Any) -> Any:
            plans.append(1)
            return MemoryRecallPlan()

        async def fake_gate(*_args: Any) -> Any:
            return gate

        monkeypatch.setattr(history_module, "_memory_recall_gate", fake_gate)
        monkeypatch.setattr(history_module, "_build_memory_recall_plan", plan)
        await history_module._inject_memory_context(0, [], channel, CODE, prefetch=handle)  # noqa: SLF001
        assert plans == []
        await history_module._inject_memory_context(0, [], channel, CODE, prefetch=handle, memory_preset_id=2)  # noqa: SLF001
        assert plans == [1]


# ---------------------------------------------------------------------------
# 5. 说话人落库与发送前缀
# ---------------------------------------------------------------------------


class TestSpeakerPersisted:
    async def test_push_bot_message_records_the_speaker(
        self, stage: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from nekro_agent.services import message_service as message_service_module

        async def self_info(_chat_key: str) -> Any:
            return SimpleNamespace(user_id="bot")

        monkeypatch.setattr(
            message_service_module.adapter_utils, "get_adapter", lambda _key: SimpleNamespace(get_self_info=self_info)
        )
        service = message_service_module.message_service

        await service.push_bot_message(CHAT_KEY, "主演说的", db_chat_channel=stage.channel)
        with persona_stage.sending_as(persona_stage.SendSpeaker(preset_id=stage.verina.id, name="维里奈")):
            await service.push_bot_message(CHAT_KEY, "客串说的", db_chat_channel=stage.channel)
        assert persona_stage.current_send_speaker() is None

        rows = await DBChatMessage.filter(chat_key=CHAT_KEY).order_by("id")
        assert [(row.content_text.strip(), row.speaker_preset_id, row.sender_nickname) for row in rows] == [
            ("主演说的", stage.lead.id, "薄荷"),
            ("客串说的", stage.verina.id, "维里奈"),
        ]

    async def test_send_adds_prefix_but_history_does_not(
        self,
        monkeypatch: pytest.MonkeyPatch,
        gate_on: Any,
    ) -> None:
        del gate_on
        from nekro_agent.adapters.interface.schemas.platform import PlatformSendRequest, PlatformSendResponse
        from nekro_agent.services import message_service as message_service_module
        from nekro_agent.services.chat import universal_chat_service as ucs_mod

        recorded: List[tuple] = []
        sent: List[PlatformSendRequest] = []

        class _Recorder:
            async def push_bot_message(self, chat_key: str, messages: Any, *_args: Any, **_kwargs: Any) -> None:
                recorded.append((chat_key, [m.content for m in messages], persona_stage.current_send_speaker()))

        class _Adapter:
            async def forward_message(self, request: PlatformSendRequest) -> PlatformSendResponse:
                sent.append(request)
                return PlatformSendResponse(success=True, message_id="m1")

        async def _ok(_chat_key: str) -> None:
            return None

        monkeypatch.setattr(ucs_mod.UniversalChatService, "_assert_instance_active", staticmethod(_ok))
        monkeypatch.setattr(message_service_module, "message_service", _Recorder())
        persona_stage._round_speakers[CODE] = _speaker()  # noqa: SLF001
        ctx = SimpleNamespace(one_time_code=CODE, container_key=None, db_chat_channel=None, from_chat_key=CHAT_KEY)

        await ucs_mod.universal_chat_service.send_agent_message(
            CHAT_KEY, "哼，又在背后说我", _Adapter(), ctx, record=True
        )  # type: ignore[arg-type]

        assert sent[0].segments[0].content == "【维里奈】哼，又在背后说我"
        assert recorded[0][1] == ["哼，又在背后说我"]
        assert recorded[0][2] == persona_stage.SendSpeaker(preset_id=2, name="维里奈")
        assert persona_stage.current_send_speaker() is None

        # 频道关了前缀
        sent.clear()
        speaker = _speaker()
        speaker.name_prefix = False
        persona_stage._round_speakers[CODE] = speaker  # noqa: SLF001
        await ucs_mod.universal_chat_service.send_agent_message(CHAT_KEY, "嗯", _Adapter(), ctx, record=True)  # type: ignore[arg-type]
        assert sent[0].segments[0].content == "嗯"

        # 主演轮：不加前缀，也不记说话人（落库按主演）
        sent.clear()
        recorded.clear()
        persona_stage._round_speakers[CODE] = _speaker(cameo=False)  # noqa: SLF001
        await ucs_mod.universal_chat_service.send_agent_message(CHAT_KEY, "我在", _Adapter(), ctx, record=True)  # type: ignore[arg-type]
        assert sent[0].segments[0].content == "我在"
        assert recorded[0][2] is None

    async def test_sending_to_another_channel_follows_that_channels_lead(
        self,
        monkeypatch: pytest.MonkeyPatch,
        gate_on: Any,
    ) -> None:
        """客串轮里跨频道发送：前缀、清理规则、落库说话人都按目标频道的主演，只有发回本频道才按客串"""
        del gate_on
        from nekro_agent.adapters.interface.schemas.platform import PlatformSendRequest, PlatformSendResponse
        from nekro_agent.services import message_service as message_service_module
        from nekro_agent.services.chat import universal_chat_service as ucs_mod

        recorded: List[tuple] = []
        sent: List[PlatformSendRequest] = []
        cleanups: List[Dict[str, Any]] = []

        class _Recorder:
            async def push_bot_message(self, chat_key: str, messages: Any, *_args: Any, **_kwargs: Any) -> None:
                recorded.append((chat_key, persona_stage.current_send_speaker()))

        class _Adapter:
            async def forward_message(self, request: PlatformSendRequest) -> PlatformSendResponse:
                sent.append(request)
                return PlatformSendResponse(success=True, message_id="m1")

        async def _ok(_chat_key: str) -> None:
            return None

        async def spy_cleanup(_self: Any, chat_key: str, segments: Any, messages: Any, **kwargs: Any) -> Any:
            cleanups.append({"chat_key": chat_key, **kwargs})
            return segments, messages

        monkeypatch.setattr(ucs_mod.UniversalChatService, "_assert_instance_active", staticmethod(_ok))
        monkeypatch.setattr(ucs_mod.UniversalChatService, "_apply_cleanup", spy_cleanup)
        monkeypatch.setattr(message_service_module, "message_service", _Recorder())
        persona_stage._round_speakers[CODE] = _speaker()  # noqa: SLF001
        ctx = SimpleNamespace(one_time_code=CODE, container_key=None, db_chat_channel=None, from_chat_key=CHAT_KEY)
        other_chat_key = f"{ADAPTER}-{INSTANCE}-group_8"

        await ucs_mod.universal_chat_service.send_agent_message(
            other_chat_key, "转告一下", _Adapter(), ctx, record=True
        )  # type: ignore[arg-type]
        await ucs_mod.universal_chat_service.send_agent_message(CHAT_KEY, "哼", _Adapter(), ctx, record=True)  # type: ignore[arg-type]

        assert [request.segments[0].content for request in sent] == ["转告一下", "【维里奈】哼"]
        assert [(item["chat_key"], "speaker_preset" in item) for item in cleanups] == [
            (other_chat_key, False),
            (CHAT_KEY, True),
        ]
        assert recorded == [
            (other_chat_key, None),
            (CHAT_KEY, persona_stage.SendSpeaker(preset_id=2, name="维里奈")),
        ]


# ---------------------------------------------------------------------------
# 6. 好感评估与记忆沉淀的标签
# ---------------------------------------------------------------------------


def _row(
    sender_id: str, text: str, *, speaker: Optional[int] = None, name: str = "薄荷", uid: str = "bot"
) -> DBChatMessage:
    return DBChatMessage(
        sender_id=sender_id,
        sender_name=name,
        sender_nickname=name,
        platform_userid=uid,
        content_text=text,
        send_timestamp=1_700_000_000,
        speaker_preset_id=speaker,
    )


class TestTranscriptLabels:
    def _prompt(self, **kwargs: Any) -> str:
        from nekro_agent.services.affection.evaluator import _build_user_prompt

        messages = [
            _row("u1", "维里奈那家伙又迟到", name="阿明", uid="u1"),
            _row("-1", "我会说她的", speaker=1),
            _row("-1", "哼，背后说我？", speaker=2, name="维里奈"),
            _row("-1", "老消息", speaker=None),
        ]
        return _build_user_prompt(
            persona="你是薄荷。",
            one_time_code=CODE,
            participants={"u1": "阿明"},
            current_states={},
            messages=messages,
            **kwargs,
        )

    def test_without_marking_every_bot_line_is_you(self) -> None:
        text = self._prompt()
        assert text.count("[you]") == 3
        assert "another character" not in text

    def test_lead_evaluation_does_not_count_the_cameo_as_you(self) -> None:
        text = self._prompt(persona_id=1)
        assert "[you] 我会说她的" in text
        assert "[维里奈 — another character on your account, not you] 哼，背后说我？" in text
        assert "[you] 老消息" in text
        assert "# Other characters on your account" in text

    def test_cameo_evaluation_only_counts_her_own_lines(self) -> None:
        text = self._prompt(persona_id=2, unknown_is_self=False)
        assert "[you] 哼，背后说我？" in text
        assert "[薄荷 — another character on your account, not you] 我会说她的" in text
        assert "[薄荷 — another character on your account, not you] 老消息" in text

    @staticmethod
    def _history(row: DBChatMessage, **kwargs: Any) -> str:
        row.chat_type = "group"
        row.message_id = "m1"
        row.content_data = json.dumps([{"type": "text", "text": row.content_text}], ensure_ascii=False)
        row.ext_data = "{}"
        row.is_tome = 0
        cfg = SimpleNamespace(
            AI_CONTEXT_LENGTH_PER_MESSAGE=1000, AI_INCLUDE_TOME_INDICATOR=True, AI_SHOW_REMOTE_URL=False
        )
        return row.parse_chat_history_prompt(CODE, cfg, **kwargs)  # type: ignore[arg-type]

    @pytest.mark.parametrize(
        "name",
        [
            pytest.param("内置默认人设", id="lead-is-the-builtin-default"),
            pytest.param("迁移前的 Bot", id="pre-migration-row"),
        ],
    )
    def test_lines_without_a_speaker_agree_with_the_cameo_evaluation(self, name: str) -> None:
        """说话人为空的 Bot 行：客串轮的历史与客串评估都当成别人；主演轮照旧算自己的"""
        from nekro_agent.services.affection.evaluator import _build_user_prompt

        row = _row("-1", "早先说的", speaker=None, name=name)
        plain = self._history(row)

        assert self._history(row, speaker_preset_id=2, unknown_speaker_is_other=True) == "(by:other_persona)" + plain
        transcript = _build_user_prompt(
            persona="你是维里奈。",
            one_time_code=CODE,
            participants={},
            current_states={},
            messages=[row],
            persona_id=2,
            unknown_is_self=False,
        )
        assert f"[{name} — another character on your account, not you] 早先说的" in transcript

        # 主演轮不变：不传开关时说话人为空的行算主演自己的
        assert self._history(row, speaker_preset_id=1) == plain
        # SYSTEM 消息不是哪个人设说的，客串轮也不标
        system = _row("-1", "系统提示", speaker=None, name="SYSTEM", uid="0")
        assert "by:other_persona" not in self._history(system, speaker_preset_id=2, unknown_speaker_is_other=True)

    async def test_the_builtin_default_lead_writes_no_speaker(
        self, db: Any, gate_on: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """主演是内置默认人设时落库的说话人为空：客串轮的历史因此要按「别人」渲染"""
        del db, gate_on
        from nekro_agent.services import message_service as message_service_module

        async def self_info(_chat_key: str) -> Any:
            return SimpleNamespace(user_id="bot")

        monkeypatch.setattr(
            message_service_module.adapter_utils, "get_adapter", lambda _key: SimpleNamespace(get_self_info=self_info)
        )
        verina = await _preset("维里奈")
        channel = await _channel(None)
        await message_service_module.message_service.push_bot_message(CHAT_KEY, "主演说的", db_chat_channel=channel)
        row = await DBChatMessage.filter(chat_key=CHAT_KEY).first()
        assert row is not None and row.speaker_preset_id is None
        rendered = row.parse_chat_history_prompt(
            CODE,
            SimpleNamespace(
                AI_CONTEXT_LENGTH_PER_MESSAGE=1000, AI_INCLUDE_TOME_INDICATOR=True, AI_SHOW_REMOTE_URL=False
            ),  # type: ignore[arg-type]
            speaker_preset_id=verina.id,
            unknown_speaker_is_other=True,
        )
        assert rendered.startswith("(by:other_persona)")

    def _consolidator(self, *, cfg: Any, domain: bool, monkeypatch: pytest.MonkeyPatch) -> Any:
        from nekro_agent.services.memory.consolidator import EpisodicConsolidator, PersonaContext

        monkeypatch.setattr(config, "MEMORY_DOMAIN_SCOPE_ENABLED", domain)
        consolidator = EpisodicConsolidator(workspace_id=0)
        consolidator.persona_context = PersonaContext(bot_sender_id="-1", persona_name="薄荷", persona_brief="主演")
        consolidator.preset_id = 1
        consolidator.channel_config = cfg
        consolidator.origin_chat_type = "group"
        return consolidator

    @pytest.mark.parametrize("domain", [True, False])
    def test_consolidation_labels_other_personas(
        self, monkeypatch: pytest.MonkeyPatch, gate_on: Any, domain: bool
    ) -> None:
        del gate_on
        consolidator = self._consolidator(cfg=_cast_config([2]), domain=domain, monkeypatch=monkeypatch)
        text = consolidator._build_conversation_text(
            [_row("-1", "我会说她的", speaker=1), _row("-1", "哼", speaker=2, name="维里奈")]
        )  # noqa: SLF001
        assert "维里奈〔Bot·客串〕: 哼" in text
        assert "薄荷〔Bot·客串〕" not in text
        hint = consolidator._domain_persona_hint() if domain else consolidator._other_persona_hint()  # noqa: SLF001
        assert "维里奈" in hint and "不是「薄荷」" in hint

    def test_k13_switch_marks_channels_without_a_cast(self, monkeypatch: pytest.MonkeyPatch, gate_on: Any) -> None:
        del gate_on
        rows = [_row("-1", "旧主演说的", speaker=9, name="旧人设")]
        off = self._consolidator(cfg=_cast_config([]), domain=True, monkeypatch=monkeypatch)
        assert "〔Bot·客串〕" not in off._build_conversation_text(rows)  # noqa: SLF001
        on = self._consolidator(
            cfg=_cast_config([], PERSONA_SPEAKER_MARK_ALL_CHANNELS=True), domain=True, monkeypatch=monkeypatch
        )
        assert "旧人设〔Bot·客串〕" in on._build_conversation_text(rows)  # noqa: SLF001


class TestCameoEvaluationKeepsTheLeadsAffection:
    async def test_cameo_writes_only_her_own_key(self, monkeypatch: pytest.MonkeyPatch, gate_on: Any) -> None:
        del gate_on
        from nekro_agent.services.affection import evaluator
        from nekro_agent.services.affection.stage import AffectionEventSource
        from nekro_agent.services.affection.store import apply_delta, invalidate_cache
        from tests.test_affection_scope_and_merge import (
            GROUP_CHAT_A,
            INSTANCE_A,
            MAIN_ACCOUNT,
            _StubChannel,
            add_message,
            key_of,
            make_config,
            make_instance,
            scores_of,
        )

        await Tortoise.init(db_url="sqlite://:memory:", modules={"models": ["nekro_agent.models"]})
        await Tortoise.generate_schemas()
        invalidate_cache()
        evaluator.reset_evaluation_throttle()
        try:
            await make_instance(INSTANCE_A)
            lead = await _preset("薄荷", preset_id=11)
            verina = await _preset("维里奈", preset_id=22)
            lead_key = await key_of(MAIN_ACCOUNT, preset_id=lead.id)
            cameo_key = await key_of(MAIN_ACCOUNT, preset_id=verina.id)
            await apply_delta(lead_key, delta=50, reason="", source=AffectionEventSource.LLM, state_text="薄荷的印象")
            before = await add_message(GROUP_CHAT_A, MAIN_ACCOUNT, "很早以前的话", timestamp=3_999_999_000)
            await add_message(GROUP_CHAT_A, MAIN_ACCOUNT, "维里奈那家伙又迟到", timestamp=4_000_000_000)
            lead_line = await add_message(GROUP_CHAT_A, "-1", "我会说她的", timestamp=3_999_999_999, nickname="薄荷")
            lead_line.platform_userid = "bot"
            lead_line.speaker_preset_id = lead.id
            await lead_line.save()
            bot = await add_message(GROUP_CHAT_A, "-1", "哼，背后说我？", timestamp=4_000_000_001, nickname="维里奈")
            bot.platform_userid = "bot"
            bot.speaker_preset_id = verina.id
            await bot.save()

            prompts: List[str] = []

            async def verdicts(_cfg: Any, user_prompt: str, _chat_key: str) -> List[Dict[str, Any]]:
                prompts.append(user_prompt)
                return [{"user_id": MAIN_ACCOUNT, "delta": -3, "reason": "背后议论我", "feeling": "有点记仇"}]

            monkeypatch.setattr(evaluator, "_request_verdicts", verdicts)
            channel = _StubChannel(GROUP_CHAT_A, preset_id=lead.id)
            applied = await evaluator.evaluate_channel(
                channel,  # type: ignore[arg-type]
                make_config(),
                preset_id=verina.id,
                min_message_id=before.id + 1,
            )

            assert applied == 1
            assert await scores_of(lead_key) == 50
            assert await scores_of(cameo_key) == -3
            assert "很早以前的话" not in prompts[0]
            assert "[you] 哼，背后说我？" in prompts[0]
            assert "[薄荷 — another character on your account, not you] 我会说她的" in prompts[0]
            assert "你是维里奈。" in prompts[0]

            # 主演之后自己的那次评估：客串的话不算她说的
            evaluator.reset_evaluation_throttle()
            await evaluator.evaluate_channel(channel, make_config(PERSONA_CAMEO_PRESET_IDS=[verina.id]))  # type: ignore[arg-type]
            assert "[you] 我会说她的" in prompts[1]
            assert "[维里奈 — another character on your account, not you] 哼，背后说我？" in prompts[1]
            assert "你是一只话很多的猫。" in prompts[1]
        finally:
            invalidate_cache()
            evaluator.reset_evaluation_throttle()
            await Tortoise.close_connections()


# ---------------------------------------------------------------------------
# 7. /cameo 命令
# ---------------------------------------------------------------------------


def _context(*, advanced: bool = True, superuser: bool = False) -> CommandExecutionContext:
    return CommandExecutionContext(
        user_id="10001",
        chat_key=CHAT_KEY,
        username="管理员",
        adapter_key=ADAPTER,
        is_super_user=superuser,
        is_advanced_user=advanced,
    )


class TestCameoCommand:
    def test_permission_is_the_same_as_preset(self) -> None:
        assert CameoCommand().metadata.permission == CommandPermission.ADVANCED

    async def test_members_are_refused(self, stage: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> None:
        async def effective(_self: Any) -> Any:
            return stage.cfg

        monkeypatch.setattr(DBChatChannel, "get_effective_config", effective)
        response = await CameoCommand().execute(_context(advanced=False), "维里奈")
        assert response.status == CommandResponseStatus.ERROR
        assert persona_stage.pending_status(CHAT_KEY) is None

    async def test_admin_brings_her_on_and_sends_her_off(
        self, stage: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        async def effective(_self: Any) -> Any:
            return stage.cfg

        monkeypatch.setattr(DBChatChannel, "get_effective_config", effective)
        listing = await CameoCommand().execute(_context(), "")
        assert "维里奈" in listing.message and "今汐" in listing.message and "别家" not in listing.message

        response = await CameoCommand().execute(_context(), "维里奈")
        assert response.status == CommandResponseStatus.SUCCESS
        assert persona_stage.pending_status(CHAT_KEY) == (
            persona_stage.ROLE_CAMEO,
            stage.verina.id,
            persona_stage.REASON_COMMAND,
        )
        speaker = await persona_stage.begin_round(stage.channel, CODE, channel_config=stage.cfg)
        assert speaker is not None and speaker.is_cameo and speaker.reason == persona_stage.REASON_COMMAND
        persona_stage.request_stay(CODE)
        persona_stage.end_round(CODE, "ok")

        response = await CameoCommand().execute(_context(superuser=True, advanced=False), "下场")
        assert response.status == CommandResponseStatus.SUCCESS
        assert persona_stage.on_stage_status(CHAT_KEY) is None

    async def test_gate_off_refuses(self, db: Any) -> None:
        del db
        response = await CameoCommand().execute(_context(), "")
        assert response.status == CommandResponseStatus.ERROR


# ---------------------------------------------------------------------------
# 8. 闸关 / 名单为空：一次查询都不做，逐字不变
# ---------------------------------------------------------------------------


class TestGateOffIsByteForByteToday:
    @pytest.fixture
    def no_queries(self, monkeypatch: pytest.MonkeyPatch) -> None:
        def boom(*_args: Any, **_kwargs: Any) -> Any:
            raise AssertionError("闸关 / 名单为空时不该查库")

        monkeypatch.setattr(DBPreset, "filter", boom)
        monkeypatch.setattr(DBChatMessage, "filter", boom)

    @pytest.mark.parametrize(("gate", "cast"), [(False, [2, 3]), (True, [])])
    async def test_entry_points_do_nothing(
        self, monkeypatch: pytest.MonkeyPatch, no_queries: None, gate: bool, cast: List[int]
    ) -> None:
        del no_queries
        monkeypatch.setattr(config, "PERSONA_CAMEO_ENABLED", gate)
        cfg = _cast_config(cast)
        channel = SimpleNamespace(chat_key=CHAT_KEY, instance_key=INSTANCE, chat_type="group")
        lead = SimpleNamespace(id=1, name="薄荷")

        assert (
            await persona_stage.match_cameo(_message("维里奈，在吗", is_tome=1), channel, cfg, lead_preset=lead) is None
        )
        assert await persona_stage.begin_round(channel, CODE, channel_config=cfg) is None
        assert await persona_stage.history_mark_target(channel, cfg, CODE) is None
        assert persona_stage.speaker_marks_enabled(cfg) is False
        assert persona_stage.speaker_for_token(CODE) is None
        assert persona_stage.render_stage_note(None, CODE) == ""

    async def test_history_line_is_unchanged(self) -> None:
        row = _row("-1", "哼", speaker=2, name="维里奈")
        row.chat_type = "group"
        row.message_id = "m1"
        row.content_data = '[{"type": "text", "text": "哼"}]'
        row.ext_data = "{}"
        row.is_tome = 0
        cfg = SimpleNamespace(
            AI_CONTEXT_LENGTH_PER_MESSAGE=1000, AI_INCLUDE_TOME_INDICATOR=True, AI_SHOW_REMOTE_URL=False
        )
        plain = row.parse_chat_history_prompt(CODE, cfg)  # type: ignore[arg-type]
        assert plain.startswith("[")
        assert "by:other_persona" not in plain
        assert row.parse_chat_history_prompt(CODE, cfg, speaker_preset_id=2) == plain  # type: ignore[arg-type]
        marked = row.parse_chat_history_prompt(CODE, cfg, speaker_preset_id=1)  # type: ignore[arg-type]
        assert marked == "(by:other_persona)" + plain

    async def test_prompt_and_transcripts_are_unchanged(
        self, prompt_env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(config, "PERSONA_CAMEO_ENABLED", False)
        built = await prompt_env.build()
        system = _system(built)
        assert "| stage>" not in system
        assert all("speaker_preset_id" not in call for call in prompt_env.seen["history"])
        assert "memory_preset_id" not in prompt_env.seen["memory"][-1]
        assert "preset_id" not in prompt_env.seen["affection"][-1]

        # 编译器不传舞台说明时，与显式传空串逐字相同
        from nekro_agent.services.agent.templates.compiler import PromptCompiler

        common = dict(
            platform_name="qq",
            bot_platform_id="10001",
            chat_preset="你是薄荷。",
            plugins_prompt="",
            plugins_runtime_prompt="",
            plugin_activation_rules="",
            plugin_call_priority_rules="",
            enable_cot=False,
            chat_key_rules="",
            enable_at=False,
        )
        base = str(PromptCompiler(**common).render_system_message().to_dict()["content"])  # type: ignore[arg-type]
        staged = str(
            PromptCompiler(**common, stage_prompt="<x | stage>\nS\n</x | stage>")
            .render_system_message()
            .to_dict()["content"]
        )  # type: ignore[arg-type]
        assert staged.replace("\n\n<x | stage>\nS\n</x | stage>", "") == base

        # 评估文稿与沉淀文稿：闸关时别的人设的行照旧
        from nekro_agent.services.memory.consolidator import EpisodicConsolidator, PersonaContext

        monkeypatch.setattr(config, "MEMORY_DOMAIN_SCOPE_ENABLED", True)
        consolidator = EpisodicConsolidator(workspace_id=0)
        consolidator.persona_context = PersonaContext(bot_sender_id="-1", persona_name="薄荷", persona_brief="主演")
        consolidator.preset_id = 1
        consolidator.channel_config = _cast_config([2])  # type: ignore[assignment]
        text = consolidator._build_conversation_text([_row("-1", "哼", speaker=2, name="维里奈")])  # noqa: SLF001
        assert "薄荷〔Bot〕: 哼" in text
        assert consolidator._other_persona_hint() == ""  # noqa: SLF001


# ---------------------------------------------------------------------------
# 9. 静态守卫
# ---------------------------------------------------------------------------


def test_only_persona_stage_reads_the_stage_state() -> None:
    offenders = []
    for root in ("nekro_agent", "plugins"):
        for path in (REPO / root).rglob("*.py"):
            if path.name == "persona_stage.py":
                continue
            text = path.read_text(encoding="utf-8")
            if re.search(r"persona_stage\._", text):
                offenders.append(path.relative_to(REPO).as_posix())
    assert offenders == []
