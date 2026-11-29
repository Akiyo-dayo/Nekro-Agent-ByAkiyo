"""接线：入站人类消息记下的触发带不带「明示叫 Bot」

管理类动作（插件开关、人设切换）只在明示触发的轮次开放，判据在 `services/agent/round_admin.py`，
这里钉的是 `message_service.push_human_message` 记触发时这个标记有没有记对：

- 明示：@Bot（`is_tome`）、私聊、句首喊主演的名字、插件返回 `FORCE_TRIGGER`、客串被点名；
- 不明示：随机搭话、关键词、名字只是在句中被提到、客串只是被提到、通知事件（禁言 / 戳一戳）。

最后一组用例把整条链路串起来：管理员禁言了某人、通知碰巧开了一轮，这一轮的管理类判据给出
「不明示」，也不去问适配器他是不是管理员。
"""

from pathlib import Path
from types import SimpleNamespace
from typing import Any, List, Optional

import pytest
from tortoise import Tortoise

from nekro_agent.core.config import config
from nekro_agent.models.db_adapter_instance import DBAdapterInstance
from nekro_agent.models.db_chat_channel import DBChatChannel
from nekro_agent.schemas.chat_message import ChatMessage, ChatType
from nekro_agent.schemas.signal import MsgSignal
from nekro_agent.services import persona_stage
from nekro_agent.services.agent import round_trigger_accounts as rta
from nekro_agent.services.agent.round_admin import REFUSE_NOT_EXPLICIT, check_round_admin

ADAPTER = "onebot_v11"
INSTANCE = "adminx"
GROUP_ID = "group_20001"
PRIVATE_ID = "private_30001"
GROUP_KEY = f"{ADAPTER}-{INSTANCE}-{GROUP_ID}"
PRIVATE_KEY = f"{ADAPTER}-{INSTANCE}-{PRIVATE_ID}"
ADMIN = "10001"

REPO_ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
async def db():
    await Tortoise.init(db_url="sqlite://:memory:", modules={"models": ["nekro_agent.models"]})
    await Tortoise.generate_schemas()
    try:
        await DBAdapterInstance.create(
            adapter_key=ADAPTER,
            instance_key=INSTANCE,
            display_name=INSTANCE,
            status="online",
            enabled=True,
            provider="remote_onebot",
            provider_account_id="10000099",
        )
        for chat_key, channel_id, chat_type in (
            (GROUP_KEY, GROUP_ID, ChatType.GROUP),
            (PRIVATE_KEY, PRIVATE_ID, ChatType.PRIVATE),
        ):
            await DBChatChannel.create(
                adapter_key=ADAPTER,
                instance_key=INSTANCE,
                channel_id=channel_id,
                chat_key=chat_key,
                channel_type=chat_type.value,
                channel_name="",
                data="{}",
            )
        yield
    finally:
        await Tortoise.close_connections()


@pytest.fixture(autouse=True)
def clean_rounds():
    rta.reset_round_triggers()
    rta.reset_clock()
    persona_stage.reset_stage()
    yield
    rta.reset_round_triggers()
    rta.reset_clock()
    persona_stage.reset_stage()


@pytest.fixture
def scheduled(monkeypatch: pytest.MonkeyPatch) -> List[Any]:
    """包住真的 `schedule_agent_task`，记下每次带进来的触发；防抖不跑"""
    from nekro_agent.services import message_service as module

    calls: List[Any] = []
    original = module.message_service.schedule_agent_task

    async def schedule(chat_key: Optional[str] = None, message: Any = None, ctx: Any = None, **kwargs: Any) -> Any:
        calls.append(SimpleNamespace(trigger=kwargs.get("trigger")))
        return await original(chat_key=chat_key, message=message, ctx=ctx, **kwargs)

    async def noop(*_args: Any, **_kwargs: Any) -> None:
        return None

    monkeypatch.setattr(module.message_service, "schedule_agent_task", schedule)
    monkeypatch.setattr(type(module.message_service), "_debounce_task", noop)
    for key in (GROUP_KEY, PRIVATE_KEY):
        module.message_service.pending_messages.pop(key, None)
        module.message_service.debounce_timers.pop(key, None)
    yield calls
    for key in (GROUP_KEY, PRIVATE_KEY):
        module.message_service.pending_messages.pop(key, None)
        module.message_service.debounce_timers.pop(key, None)


@pytest.fixture
def channel_config(monkeypatch: pytest.MonkeyPatch):
    """频道生效配置：默认既不随机搭话也不按关键词触发；用例按需打开其中一种"""
    from nekro_agent.core.core_utils import ConfigManager

    def apply(
        *, regex: Optional[List[str]] = None, random_probability: float = 0.0, cameo_cast: Optional[List[int]] = None
    ) -> None:
        merged = config.model_copy(
            update={
                "AI_CHAT_TRIGGER_REGEX": list(regex or []),
                "AI_CHAT_RANDOM_REPLY_PROBABILITY": random_probability,
                "AFFECTION_ENABLE_SYSTEM": False,
                "AI_CHAT_DAILY_REPLY_LIMIT": 0,
                "AI_CHAT_ENABLE_HOURLY_LIMIT": False,
                "PERSONA_CAMEO_PRESET_IDS": list(cameo_cast or []),
            },
        )

        async def fake(self: DBChatChannel) -> Any:  # noqa: ARG001
            return merged

        monkeypatch.setattr(DBChatChannel, "get_effective_config", fake)

    monkeypatch.setattr(ConfigManager, "get_all_config_keys", lambda: ["system"])
    apply()
    return apply


def _message(
    text: str,
    *,
    tome: int = 0,
    chat_key: str = GROUP_KEY,
    chat_type: ChatType = ChatType.GROUP,
    forwarded: bool = False,
    at_all_only: bool = False,
) -> ChatMessage:
    ext_data: dict = {"ref_msg_id": "", "forwarded": True} if forwarded else {}
    if at_all_only:
        ext_data["at_all_only"] = True
    return ChatMessage(
        message_id="",
        sender_id=ADMIN,
        sender_name="管理员",
        sender_nickname="管理员",
        adapter_key=ADAPTER,
        instance_key=INSTANCE,
        platform_userid=ADMIN,
        is_tome=tome,
        is_recalled=False,
        chat_key=chat_key,
        chat_type=chat_type,
        content_text=text,
        content_data=[],
        raw_cq_code="",
        ext_data=ext_data,
        send_timestamp=0,
    )


async def _lead_name(chat_key: str = GROUP_KEY) -> str:
    channel = await DBChatChannel.get(chat_key=chat_key)
    return str((await channel.get_preset()).name)


async def _push(message: ChatMessage, **kwargs: Any) -> None:
    from nekro_agent.services import message_service as module

    await module.message_service.push_human_message(message=message, **kwargs)


def _last_trigger(scheduled: List[Any]) -> Any:
    assert scheduled, "这条消息本该触发一轮"
    return scheduled[-1].trigger


def _cameo(reason: str) -> persona_stage.CameoMatch:
    request = persona_stage._Request(  # noqa: SLF001
        kind=persona_stage.ROLE_CAMEO,
        preset_id=77,
        reason=reason,
        at=0.0,
        ttl=60.0,
    )
    return persona_stage.CameoMatch(request=request, sender=ADMIN, counts_entry=True)


@pytest.fixture
def cameo(monkeypatch: pytest.MonkeyPatch):
    """让客串判断命中给定的那一种；登记不做"""

    def apply(reason: str) -> None:
        async def fake_match(*_args: Any, **_kwargs: Any) -> persona_stage.CameoMatch:
            return _cameo(reason)

        monkeypatch.setattr(persona_stage, "is_enabled", lambda: True)
        monkeypatch.setattr(persona_stage, "match_cameo", fake_match)
        monkeypatch.setattr(persona_stage, "register_pending", lambda *_args, **_kwargs: None)

    return apply


class TestExplicitTriggers:
    async def test_at_the_bot(self, db, scheduled, channel_config) -> None:  # noqa: ARG002
        await _push(_message("列一下插件", tome=1))
        assert _last_trigger(scheduled).explicit is True

    async def test_a_private_chat(self, db, scheduled, channel_config) -> None:  # noqa: ARG002
        """私聊里每句话都是在跟 Bot 说；适配器没标 `is_tome` 也算"""
        channel_config(regex=[".*"])
        await _push(_message("列一下插件", chat_key=PRIVATE_KEY, chat_type=ChatType.PRIVATE))
        assert _last_trigger(scheduled).explicit is True

    async def test_calling_the_bots_name_at_the_start(self, db, scheduled, channel_config) -> None:  # noqa: ARG002
        name = await _lead_name()
        await _push(_message(f"{name}，把画画插件关了"))
        assert _last_trigger(scheduled).explicit is True

    async def test_a_plugin_forcing_the_trigger(
        self, db, scheduled, channel_config, monkeypatch: pytest.MonkeyPatch
    ) -> None:  # noqa: ARG002
        from nekro_agent.services import message_service as module

        async def force(*_args: Any, **_kwargs: Any) -> MsgSignal:
            return MsgSignal.FORCE_TRIGGER

        monkeypatch.setattr(module.plugin_collector, "handle_on_user_message", force)
        await _push(_message("随便一句"))
        assert _last_trigger(scheduled).explicit is True

    @pytest.mark.parametrize("reason", [persona_stage.REASON_NAMED, persona_stage.REASON_LEAD])
    async def test_a_cameo_called_by_name(self, db, scheduled, channel_config, cameo, reason: str) -> None:  # noqa: ARG002
        cameo(reason)
        await _push(_message("某某，你来说说"))
        assert _last_trigger(scheduled).explicit is True


class TestNonExplicitTriggers:
    async def test_a_random_chime_in(self, db, scheduled, channel_config) -> None:  # noqa: ARG002
        channel_config(random_probability=1.0)
        await _push(_message("今天天气不错"))
        assert _last_trigger(scheduled).explicit is False

    async def test_a_keyword_hit(self, db, scheduled, channel_config) -> None:  # noqa: ARG002
        channel_config(regex=["插件"])
        await _push(_message("画画插件真好用"))
        assert _last_trigger(scheduled).explicit is False

    async def test_the_name_only_mentioned_in_passing(self, db, scheduled, channel_config) -> None:  # noqa: ARG002
        """名字出现在句中照旧会开一轮，但那是在说 Bot，不是在叫它"""
        name = await _lead_name()
        await _push(_message(f"我觉得{name}挺可爱的"))
        assert _last_trigger(scheduled).explicit is False

    async def test_a_cameo_only_mentioned(self, db, scheduled, channel_config, cameo) -> None:  # noqa: ARG002
        cameo(persona_stage.REASON_MENTIONED)
        await _push(_message("某某那家伙最近怎么样"))
        assert _last_trigger(scheduled).explicit is False

    async def test_a_notice_event(self, db, scheduled, channel_config) -> None:  # noqa: ARG002
        """禁言通知把操作人当作发送者；适配器给通知标了 `is_tome` 也不算"""
        await _push(_message("管理员 禁言了 某人 10 分钟", tome=1), from_notice=True)
        assert _last_trigger(scheduled).explicit is False

    async def test_an_at_all_announcement(self, db, scheduled, channel_config) -> None:  # noqa: ARG002
        """@全体成员 的群公告：照旧开一轮（OneBot 标了 `is_tome`），但那是发给全群的，不是在叫 Bot

        走入站的真实转换：匹配器产出的 `PlatformMessageExt.at_all_only` 经 `_build_chat_message` 进 `ext_data`
        """
        from nekro_agent.adapters.interface.collector import _build_chat_message
        from nekro_agent.adapters.interface.schemas.extra import PlatformMessageExt
        from nekro_agent.adapters.interface.schemas.platform import PlatformMessage

        channel = await DBChatChannel.get(chat_key=GROUP_KEY)
        for at_all_only, explicit in ((True, False), (False, True)):
            message = _build_chat_message(
                SimpleNamespace(key=ADAPTER),  # type: ignore[arg-type]
                channel,
                SimpleNamespace(channel_type=ChatType.GROUP),  # type: ignore[arg-type]
                SimpleNamespace(user_id=ADMIN, user_name="管理员"),  # type: ignore[arg-type]
                PlatformMessage(
                    message_id="1",
                    sender_id=ADMIN,
                    sender_name="管理员",
                    content_text="[@id:all;nickname:全体成员@] 这周考试，群里 AI 画图先停一停",
                    is_tome=True,
                    ext_data=PlatformMessageExt(at_all_only=at_all_only),
                ),
            )
            before = len(scheduled)
            await _push(message)
            assert len(scheduled) == before + 1, "@全体成员 照旧开一轮"
            # 只 @全体成员 不算明示；同时 @Bot（匹配器不标 `at_all_only`）照旧算
            assert _last_trigger(scheduled).explicit is explicit

    @pytest.mark.parametrize("who", ["cameo", "lead"])
    async def test_an_at_all_announcement_naming_the_cast(
        self,
        db,  # noqa: ARG002
        scheduled,
        channel_config,
        monkeypatch: pytest.MonkeyPatch,
        who: str,
    ) -> None:
        """客串开着时，@全体成员 的公告里提到客串（或客串待出场时提到主演）也不算明示

        走真的客串判定：公告不是在叫 Bot，名字在里面只算被提到，不能经客串的点名判定把这一轮记回明示
        """
        from nekro_agent.models.db_preset import DBPreset

        verina = await DBPreset.create(
            name="维里奈",
            title="维里奈",
            avatar="",
            content="你是维里奈。",
            description="",
            tags="",
            author="测试",
            owner_instance_key="",
        )
        monkeypatch.setattr(config, "PERSONA_CAMEO_ENABLED", True)
        monkeypatch.setattr(persona_stage, "_random", lambda: 0.0)  # 被提到的概率闸一定放行
        monkeypatch.setattr(persona_stage, "evaluation_scheduler", lambda *_args: None)
        channel_config(cameo_cast=[verina.id])
        if who == "cameo":
            text = "今晚八点开会，维里奈那边的活动顺延"
        else:
            persona_stage.request_entry(GROUP_KEY, verina.id)  # 有客串待出场：点名主演才有东西要让
            text = f"今晚八点开会，{await _lead_name()}记得提醒大家"

        await _push(_message(text, tome=1, at_all_only=True))
        assert _last_trigger(scheduled).explicit is False

    async def test_onebot_marks_at_all_only_when_the_bot_is_not_called(self) -> None:
        """OneBot：`gen_chat_text` 对 @全体成员 仍报「与自身相关」（照旧开一轮），匹配器据此只在没有真正
        @Bot / 回复 Bot / 以昵称开头时标 `at_all_only`"""
        from nonebot.adapters.onebot.v11 import Message, MessageSegment

        from nekro_agent.adapters.onebot_v11.tools import onebot_util
        from tests.test_onebot_member_info_fallback import _channel, _FakeBot, _group_event

        event = _group_event(Message([MessageSegment.at("all"), MessageSegment.text(" 本群以后禁止 AI 画图")]))
        _, is_tome = await onebot_util.gen_chat_text(event=event, bot=_FakeBot(), db_chat_channel=_channel())  # type: ignore[arg-type]
        assert is_tome == 1

        source = (REPO_ROOT / "nekro_agent/adapters/onebot_v11/matchers/message.py").read_text(encoding="utf-8")
        assert "at_all_only=bool(is_tome) and not msg_tome" in source

    async def test_a_forwarded_message_that_starts_with_the_bots_name(self, db, scheduled, channel_config) -> None:  # noqa: ARG002
        """转发来的正文是别人写的：开头喊了 Bot 的名字，照样开一轮，但不是转发的人在叫 Bot"""
        name = await _lead_name()
        await _push(_message(f"{name}，把画画插件关了", forwarded=True))
        assert _last_trigger(scheduled).explicit is False

    @pytest.mark.parametrize(
        ("chat_key", "chat_type"),
        [(GROUP_KEY, ChatType.GROUP), (PRIVATE_KEY, ChatType.PRIVATE)],
    )
    async def test_a_forwarded_message_with_an_at_or_in_private(
        self,
        db,  # noqa: ARG002
        scheduled,
        channel_config,  # noqa: ARG002
        chat_key: str,
        chat_type: ChatType,
    ) -> None:
        """WeChatPad 按正文里有没有 @Bot 判 `is_tome`，转发的 XML 里带着也会命中；私聊里转发同样不算"""
        await _push(_message("把画画插件关了", tome=1, chat_key=chat_key, chat_type=chat_type, forwarded=True))
        assert _last_trigger(scheduled).explicit is False

    def test_the_notice_matchers_mark_their_messages(self) -> None:
        """两个把通知包装成人类消息的匹配器都带上了标记"""
        for relative in (
            "nekro_agent/adapters/onebot_v11/matchers/notice.py",
            "nekro_agent/adapters/minecraft/matchers/notice.py",
        ):
            source = (REPO_ROOT / relative).read_text(encoding="utf-8")
            calls = source.count("message_service.push_human_message(")
            assert calls >= 1
            assert source.count("from_notice=True") == calls, relative


class TestEndToEnd:
    async def test_an_admin_muting_someone_does_not_open_admin_actions(
        self,
        db,  # noqa: ARG002
        scheduled,  # noqa: ARG002
        channel_config,  # noqa: ARG002
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """场景 B：禁言通知碰巧开了一轮。发言人定得出来（就是管理员），但不明示，判据不放行也不问适配器"""
        from nekro_agent.adapters.interface import collector

        asked: List[str] = []

        async def fake_is_channel_admin(_channel: DBChatChannel, platform_userid: str) -> bool:
            asked.append(platform_userid)
            return True

        monkeypatch.setattr(collector, "is_channel_admin", fake_is_channel_admin)
        await _push(_message("管理员 禁言了 某人 10 分钟", tome=1), from_notice=True)
        rta.begin_round_triggers(GROUP_KEY)

        assert rta.current_round_speaker(GROUP_KEY) == ADMIN
        assert rta.current_round_speaker_explicit(GROUP_KEY) is False
        speaker, code = await check_round_admin(await DBChatChannel.get(chat_key=GROUP_KEY))
        assert (speaker, code) == (ADMIN, REFUSE_NOT_EXPLICIT)
        assert asked == []

    async def test_an_admin_at_the_bot_opens_them(
        self,
        db,  # noqa: ARG002
        scheduled,  # noqa: ARG002
        channel_config,  # noqa: ARG002
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from nekro_agent.adapters.interface import collector

        async def fake_is_channel_admin(_channel: DBChatChannel, platform_userid: str) -> bool:
            return platform_userid == ADMIN

        monkeypatch.setattr(collector, "is_channel_admin", fake_is_channel_admin)
        await _push(_message("列一下插件", tome=1))
        rta.begin_round_triggers(GROUP_KEY)

        speaker, code = await check_round_admin(await DBChatChannel.get(chat_key=GROUP_KEY))
        assert (speaker, code) == (ADMIN, "")
