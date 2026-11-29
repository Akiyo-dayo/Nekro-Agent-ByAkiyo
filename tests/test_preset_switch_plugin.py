"""内置「人设切换」插件：一条命令加一个模型工具，都与 `/reset` 同一档权限

换人设会把本频道整体切到另一份好感与记忆上，所以这里钉三件事：

1. 权限与 `/reset` 相同（频道管理员级），而且命令体里自己再判一次——后台能改命令权限，
   改低了也不能让普通成员换人设；
2. 只能切到本频道看得到的人设（全局共享的，加上频道所在实例自己的），别的实例私有的人设
   不列出来、切不过去，报错与「没有这个人设」逐字相同；
3. 模型的工具不看模型怎么说，只看宿主记下的事实：这一轮恰好由一个人发起、他明示叫了 Bot，
   并且这个人是本频道的管理员或超级用户；真正切换之前再查一次有没有别人插话。
   别的情况一律不切换，也不把人设清单交出去。
"""

from __future__ import annotations

import datetime
from typing import List, Optional

import pytest
from tortoise import Tortoise

from nekro_agent.models.db_adapter_instance import DBAdapterInstance
from nekro_agent.models.db_affection import DBAffection
from nekro_agent.models.db_chat_channel import DBChatChannel
from nekro_agent.models.db_preset import DBPreset
from nekro_agent.schemas.agent_ctx import AgentCtx
from nekro_agent.services.agent import round_trigger_accounts as rta
from nekro_agent.services.command.base import CommandPermission
from nekro_agent.services.command.built_in.chat import ResetCommand
from nekro_agent.services.command.schemas import CommandExecutionContext, CommandResponse, CommandResponseStatus
from nekro_agent.services.identity_scope import ScopeDomain
from nekro_agent.services.ops_agent.triggers import RoundTrigger
from plugins.builtin import preset_switch

ADAPTER = "onebot_v11"
OWN_INSTANCE = "inst1"
OTHER_INSTANCE = "inst2"
CHAT_KEY = f"{ADAPTER}-{OWN_INSTANCE}-group_7"


@pytest.fixture
async def db():
    await Tortoise.init(db_url="sqlite://:memory:", modules={"models": ["nekro_agent.models"]})
    await Tortoise.generate_schemas()
    try:
        for instance_key in (OWN_INSTANCE, OTHER_INSTANCE):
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


async def _preset(name: str, owner: str = "") -> DBPreset:
    return await DBPreset.create(
        name=name,
        title=name,
        avatar="",
        content="正文",
        description="",
        tags="",
        author="测试",
        owner_instance_key=owner,
    )


async def _channel(preset_id: Optional[int] = None, *, instance_key: str = OWN_INSTANCE) -> DBChatChannel:
    return await DBChatChannel.create(
        adapter_key=ADAPTER,
        instance_key=instance_key,
        channel_id="group_7",
        channel_type="group",
        channel_name="测试群",
        chat_key=CHAT_KEY,
        preset_id=preset_id,
        data="{}",
        conversation_start_time=datetime.datetime.now(datetime.timezone.utc),
    )


def _context(*, advanced: bool = True, superuser: bool = False) -> CommandExecutionContext:
    return CommandExecutionContext(
        user_id="10001",
        chat_key=CHAT_KEY,
        username="管理员",
        adapter_key=ADAPTER,
        is_super_user=superuser,
        is_advanced_user=advanced,
    )


def _text(response: CommandResponse) -> str:
    return str(response.message or "")


async def _bound_preset_id() -> Optional[int]:
    return (await DBChatChannel.get(chat_key=CHAT_KEY)).preset_id


@pytest.fixture
def captured_logs():
    """挂一个 loguru 出口收日志：`core.logger` 不走标准库的 logging，`caplog` 收不到"""
    from nekro_agent.core.logger import logger

    captured: List[str] = []
    sink_id = logger.add(lambda message: captured.append(str(message)), level="INFO", format="{message}")
    try:
        yield captured
    finally:
        logger.remove(sink_id)


class TestPermission:
    def test_the_command_needs_what_reset_needs(self) -> None:
        mounted = {command.name: command for command in preset_switch.plugin._commands}  # noqa: SLF001

        assert mounted["preset"].permission == ResetCommand().metadata.permission
        assert mounted["preset"].permission == CommandPermission.ADVANCED

    async def test_a_plain_member_is_refused_even_if_the_command_was_opened_up(self, db) -> None:  # noqa: ARG002
        """后台能把命令权限改低；改低了普通成员也换不了，连清单都看不到"""
        first = await _preset("甲")
        second = await _preset("乙")
        await _channel(first.id)
        member = _context(advanced=False)

        switched = await preset_switch.preset_command(member, target=str(second.id))
        listed = await preset_switch.preset_command(member, target="")

        assert switched.status == CommandResponseStatus.ERROR
        assert listed.status == CommandResponseStatus.ERROR
        assert "乙" not in _text(listed)
        assert await _bound_preset_id() == first.id

    async def test_a_super_user_can_switch_too(self, db) -> None:  # noqa: ARG002
        first = await _preset("甲")
        second = await _preset("乙")
        await _channel(first.id)

        response = await preset_switch.preset_command(_context(advanced=False, superuser=True), target=str(second.id))

        assert response.status == CommandResponseStatus.SUCCESS
        assert await _bound_preset_id() == second.id

    def test_the_only_way_in_for_the_model_is_the_gated_tool(self) -> None:
        """模型按群里的话行事：除了那个核对权限的工具，不给它别的入口（提示词、消息钩子）"""
        plugin = preset_switch.plugin

        assert [method.func for method in plugin.sandbox_methods] == [preset_switch.switch_preset]
        assert plugin.prompt_inject_method is None
        assert plugin.on_user_message_method is None


class TestSwitching:
    async def test_by_id_name_and_back_to_default(self, db) -> None:  # noqa: ARG002
        first = await _preset("甲")
        second = await _preset("Yuki")
        await _channel(first.id)
        admin = _context()

        by_id = await preset_switch.preset_command(admin, target=f"#{second.id}")
        assert by_id.status == CommandResponseStatus.SUCCESS
        assert "Yuki" in _text(by_id)
        assert await _bound_preset_id() == second.id

        by_name = await preset_switch.preset_command(admin, target="甲")
        assert by_name.status == CommandResponseStatus.SUCCESS
        assert await _bound_preset_id() == first.id

        # 名字不分大小写，前后空白不算
        folded = await preset_switch.preset_command(admin, target="  yuki ")
        assert folded.status == CommandResponseStatus.SUCCESS
        assert await _bound_preset_id() == second.id

        default = await preset_switch.preset_command(admin, target="default")
        assert default.status == CommandResponseStatus.SUCCESS
        assert await _bound_preset_id() is None

    async def test_the_reply_and_the_log_say_whose_affection_moved(self, db, captured_logs) -> None:  # noqa: ARG002
        first = await _preset("甲")
        second = await _preset("乙")
        await _channel(first.id)
        domain = ScopeDomain.of_instance(ADAPTER, OWN_INSTANCE)
        for platform_userid in ("1001", "1002"):
            await DBAffection.create(
                **domain.as_columns(),
                platform_userid=platform_userid,
                preset_id=first.id,
                nickname=f"nick-{platform_userid}",
                score=30,
                stage="stranger",
            )

        response = await preset_switch.preset_command(_context(), target=str(second.id))

        text = _text(response)
        assert "已切换到「乙」" in text
        assert "「甲」下 2 人的好感原样保留" in text
        assert "/reset" in text
        traces = [line for line in captured_logs if "换了频道人设（命令）" in line]
        assert len(traces) == 1
        assert f"operator={ADAPTER}:10001" in traces[0]
        assert "原人设下有 2 人的好感记录" in traces[0]

    async def test_binding_what_is_already_in_effect_is_quiet(self, db, captured_logs) -> None:  # noqa: ARG002
        first = await _preset("甲")
        await _channel(first.id)

        response = await preset_switch.preset_command(_context(), target="甲")

        assert response.status == CommandResponseStatus.SUCCESS
        assert "没有变" in _text(response)
        assert [line for line in captured_logs if "换了频道人设（命令）" in line] == []

    async def test_an_unknown_target_changes_nothing(self, db) -> None:  # noqa: ARG002
        first = await _preset("甲")
        await _channel(first.id)

        for target in ("不存在的名字", "99999"):
            response = await preset_switch.preset_command(_context(), target=target)
            assert response.status == CommandResponseStatus.ERROR
            assert _text(response) == preset_switch.NOT_FOUND
        assert await _bound_preset_id() == first.id

    async def test_two_presets_with_one_name_ask_for_an_id(self, db) -> None:  # noqa: ARG002
        first = await _preset("甲")
        twin_a = await _preset("双子")
        twin_b = await _preset("双子")
        await _channel(first.id)

        response = await preset_switch.preset_command(_context(), target="双子")

        assert response.status == CommandResponseStatus.ERROR
        assert f"#{twin_a.id}" in _text(response)
        assert f"#{twin_b.id}" in _text(response)
        assert await _bound_preset_id() == first.id


class TestVisibility:
    async def test_another_instances_private_preset_is_neither_listed_nor_reachable(self, db) -> None:  # noqa: ARG002
        shared = await _preset("共享")
        own = await _preset("自己的", owner=OWN_INSTANCE)
        foreign = await _preset("别人的私有人设", owner=OTHER_INSTANCE)
        await _channel(shared.id)
        admin = _context()

        listing = _text(await preset_switch.preset_command(admin, target=""))
        assert f"#{shared.id} 共享" in listing
        assert f"#{own.id} 自己的" in listing
        assert "别人的私有人设" not in listing

        for target in (str(foreign.id), "别人的私有人设"):
            response = await preset_switch.preset_command(admin, target=target)
            assert response.status == CommandResponseStatus.ERROR
            # 与「没有这个人设」逐字相同：不能借报错的差别探出别的实例有什么人设
            assert _text(response) == preset_switch.NOT_FOUND
        assert await _bound_preset_id() == shared.id

    async def test_a_channel_without_an_instance_only_gets_shared_presets(self, db) -> None:  # noqa: ARG002
        shared = await _preset("共享")
        private = await _preset("某个实例的", owner=OTHER_INSTANCE)
        await _channel(shared.id, instance_key="")

        listing = _text(await preset_switch.preset_command(_context(), target=""))
        response = await preset_switch.preset_command(_context(), target=str(private.id))

        assert "某个实例的" not in listing
        assert response.status == CommandResponseStatus.ERROR
        assert await _bound_preset_id() == shared.id


class TestListing:
    async def test_shows_the_current_one_and_marks_it(self, db) -> None:  # noqa: ARG002
        first = await _preset("甲")
        second = await _preset("乙")
        await _channel(second.id)

        text = _text(await preset_switch.preset_command(_context(), target=""))

        assert text.splitlines()[0].startswith("当前人设：乙")
        assert f"#{first.id} 甲" in text
        assert f"#{second.id} 乙  ← 当前" in text

    async def test_a_long_library_is_cut_and_says_so(self, db) -> None:  # noqa: ARG002
        for index in range(preset_switch.LIST_LIMIT + 3):
            await _preset(f"人设{index}")
        await _channel(None)

        text = _text(await preset_switch.preset_command(_context(), target=""))

        assert "还有 3 个没列出" in text

    async def test_names_cannot_turn_into_mentions_or_protocol_codes(self, db) -> None:  # noqa: ARG002
        nasty = await _preset("@全体成员 [CQ:at,qq=all]")
        await _channel(None)

        listing = _text(await preset_switch.preset_command(_context(), target=""))
        switched = _text(await preset_switch.preset_command(_context(), target=str(nasty.id)))

        for text in (listing, switched):
            assert "@" not in text
            assert "[CQ:" not in text


class TestDefaultOn:
    def test_the_plugin_key_is_in_the_default_on_list(self) -> None:
        from nekro_agent.services.plugin.default_on import DEFAULT_ON_BUILTIN_PLUGINS

        assert preset_switch.plugin.key in DEFAULT_ON_BUILTIN_PLUGINS


# ---------------------------------------------------------------------------
# 模型的工具
# ---------------------------------------------------------------------------

ADMIN = "10001"
MEMBER = "20002"


def _ctx(chat_key: str = CHAT_KEY) -> AgentCtx:
    return AgentCtx(from_chat_key=chat_key)


def _round(*triggers: RoundTrigger) -> None:
    """按宿主的顺序记一轮：触发先到，回合开始时整批取走"""
    for trigger in triggers:
        rta.note_pending_trigger(CHAT_KEY, trigger)
    rta.begin_round_triggers(CHAT_KEY)


def _human(sender_id: str, *, super_user: bool = False, explicit: bool = True) -> RoundTrigger:
    """人类触发；默认是明示叫 Bot 的（@、私聊、句首喊名字），非明示的用例显式传 `explicit=False`"""
    return RoundTrigger(kind="human", sender_id=sender_id, super_user=super_user, explicit=explicit)


@pytest.fixture
def admins(monkeypatch: pytest.MonkeyPatch):
    """把「谁是这个频道的管理员」打桩成一张名单；默认谁都不是"""
    from nekro_agent.adapters.interface import collector

    listed: set[str] = set()
    asked: List[str] = []

    async def fake_is_channel_admin(channel: DBChatChannel, platform_userid: str) -> bool:
        assert channel.chat_key == CHAT_KEY
        asked.append(platform_userid)
        return platform_userid in listed

    monkeypatch.setattr(collector, "is_channel_admin", fake_is_channel_admin)
    rta.reset_round_triggers()
    rta.reset_clock()
    monkeypatch.setattr(preset_switch.config, "ALLOW_MODEL_SWITCH", True)
    try:
        yield listed, asked
    finally:
        rta.reset_round_triggers()
        rta.reset_clock()


class TestModelTool:
    async def test_a_channel_admin_speaking_alone_gets_the_switch(self, db, admins, captured_logs) -> None:  # noqa: ARG002
        listed, _ = admins
        listed.add(ADMIN)
        first = await _preset("甲")
        second = await _preset("乙")
        await _channel(first.id)
        _round(_human(ADMIN))

        result = await preset_switch.switch_preset(_ctx(), CHAT_KEY, "乙")

        assert "已切换到「乙」" in result
        assert await _bound_preset_id() == second.id
        # 运维审计的日志行里也有一份摘要，这里只看平台日志那一行
        traces = [line for line in captured_logs if "频道管理员换了频道人设" in line]
        assert len(traces) == 1
        assert "模型工具" in traces[0]
        assert f"operator={ADAPTER}:{ADMIN}" in traces[0]

    async def test_a_plain_member_is_refused_and_learns_nothing(self, db, admins) -> None:  # noqa: ARG002
        first = await _preset("甲")
        await _preset("藏起来的人设")
        await _channel(first.id)
        _round(_human(MEMBER))

        with pytest.raises(ValueError, match="不是这个频道的管理员") as refused:
            await preset_switch.switch_preset(_ctx(), CHAT_KEY, "藏起来的人设")

        assert str(refused.value) == preset_switch.TOOL_NOT_ADMIN
        # 没权限的人连清单都拿不到：报错里不带任何人设名
        assert "藏起来的人设" not in str(refused.value)
        assert await _bound_preset_id() == first.id

    async def test_a_super_user_speaking_alone_gets_the_switch(self, db, admins) -> None:  # noqa: ARG002
        """超级用户用消息到达时记下的结果；他不必是这个频道的管理员"""
        _, asked = admins
        first = await _preset("甲")
        second = await _preset("乙")
        await _channel(first.id)
        _round(_human(ADMIN, super_user=True))

        await preset_switch.switch_preset(_ctx(), CHAT_KEY, str(second.id))

        assert await _bound_preset_id() == second.id
        assert asked == []

    async def test_one_untrusted_message_from_the_super_users_account_is_enough_to_refuse(self, db, admins) -> None:  # noqa: ARG002
        first = await _preset("甲")
        second = await _preset("乙")
        await _channel(first.id)
        _round(_human(ADMIN, super_user=True), _human(ADMIN, super_user=False))

        with pytest.raises(ValueError):
            await preset_switch.switch_preset(_ctx(), CHAT_KEY, str(second.id))

        assert await _bound_preset_id() == first.id

    @pytest.mark.parametrize(
        "triggers",
        [
            pytest.param((), id="nobody"),
            pytest.param((_human(ADMIN), _human(MEMBER)), id="admin-and-member"),
            pytest.param((_human(ADMIN), RoundTrigger(kind="timer")), id="admin-and-timer"),
            pytest.param((RoundTrigger(kind="system_push"),), id="system-push"),
        ],
    )
    async def test_a_round_without_one_clear_speaker_is_refused(self, db, admins, triggers) -> None:  # noqa: ARG002
        """管理员和别人的消息并进了同一轮：分不清是谁的要求，不切换，也不去查权限"""
        listed, asked = admins
        listed.add(ADMIN)
        first = await _preset("甲")
        second = await _preset("乙")
        await _channel(first.id)
        _round(*triggers)

        with pytest.raises(ValueError) as refused:
            await preset_switch.switch_preset(_ctx(), CHAT_KEY, str(second.id))

        assert str(refused.value) == preset_switch.TOOL_NO_SINGLE_SPEAKER
        assert asked == []
        assert await _bound_preset_id() == first.id

    async def test_last_rounds_admin_does_not_carry_over(self, db, admins) -> None:  # noqa: ARG002
        listed, _ = admins
        listed.add(ADMIN)
        first = await _preset("甲")
        second = await _preset("乙")
        await _channel(first.id)
        _round(_human(ADMIN))
        rta.clear_round_triggers(CHAT_KEY)
        _round(_human(MEMBER))

        with pytest.raises(ValueError):
            await preset_switch.switch_preset(_ctx(), CHAT_KEY, str(second.id))

        assert await _bound_preset_id() == first.id

    async def test_only_the_current_chat_can_be_switched(self, db, admins) -> None:  # noqa: ARG002
        listed, _ = admins
        listed.add(ADMIN)
        first = await _preset("甲")
        second = await _preset("乙")
        await _channel(first.id)
        _round(_human(ADMIN))

        with pytest.raises(ValueError) as refused:
            await preset_switch.switch_preset(_ctx("onebot_v11-inst1-group_other"), CHAT_KEY, str(second.id))

        assert str(refused.value) == preset_switch.TOOL_OWN_CHANNEL_ONLY
        assert await _bound_preset_id() == first.id

    async def test_an_admin_asking_for_something_unknown_gets_the_list(self, db, admins) -> None:  # noqa: ARG002
        listed, _ = admins
        listed.add(ADMIN)
        first = await _preset("甲")
        await _preset("乙")
        foreign = await _preset("别人的私有人设", owner=OTHER_INSTANCE)
        await _channel(first.id)
        _round(_human(ADMIN))

        for target in ("不存在的名字", str(foreign.id), ""):
            with pytest.raises(ValueError) as refused:
                await preset_switch.switch_preset(_ctx(), CHAT_KEY, target)
            message = str(refused.value)
            assert message.startswith("没有切换")
            assert "乙" in message
            assert "别人的私有人设" not in message
        assert await _bound_preset_id() == first.id


class TestModelToolTightened:
    """复核后收紧：只有明示叫 Bot 的轮次能换；真正切换前再查一次有没有别人插话"""

    async def test_a_non_explicit_admin_round_is_refused(self, db, admins, captured_logs) -> None:  # noqa: ARG002
        """随机搭话、关键词、禁言通知开的轮次：管理员并没有在跟 Bot 说话"""
        listed, asked = admins
        listed.add(ADMIN)
        first = await _preset("甲")
        second = await _preset("乙")
        await _channel(first.id)
        _round(_human(ADMIN, explicit=False))

        with pytest.raises(ValueError) as refused:
            await preset_switch.switch_preset(_ctx(), CHAT_KEY, str(second.id))

        assert str(refused.value) == preset_switch.TOOL_NOT_EXPLICIT
        assert asked == []
        assert await _bound_preset_id() == first.id
        assert any("不是明示触发" in line for line in captured_logs)

    async def test_a_super_users_non_explicit_round_is_refused_too(self, db, admins) -> None:  # noqa: ARG002
        first = await _preset("甲")
        second = await _preset("乙")
        await _channel(first.id)
        _round(_human(ADMIN, super_user=True, explicit=False))

        with pytest.raises(ValueError, match="直接对我提出"):
            await preset_switch.switch_preset(_ctx(), CHAT_KEY, str(second.id))
        assert await _bound_preset_id() == first.id

    async def test_someone_else_speaking_after_the_request_blocks_the_switch(
        self,
        db,  # noqa: ARG002
        admins,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        listed, _ = admins
        listed.add(ADMIN)
        start = 1_800_000_000.0
        monkeypatch.setattr(rta, "_wall_clock", lambda: start)
        first = await _preset("甲")
        second = await _preset("乙")
        await _channel(first.id)
        _round(_human(ADMIN))
        await _said(MEMBER, at=start + 5)

        with pytest.raises(ValueError) as refused:
            await preset_switch.switch_preset(_ctx(), CHAT_KEY, str(second.id))

        assert str(refused.value) == preset_switch.TOOL_INTERJECTED
        assert "请管理员重新单独说一次" in str(refused.value)
        assert await _bound_preset_id() == first.id

    @pytest.mark.parametrize(
        ("sender_id", "platform_userid", "origin", "refusal"),
        [
            pytest.param("-1", "99999", "bot_reply", "", id="bot-reply"),
            pytest.param("-1", "0", "sandbox_result", "", id="sandbox-system-result"),
            pytest.param("-1", "0", "bot_notice", "", id="bot-notice"),
            pytest.param(ADMIN, ADMIN, "", "", id="the-speaker-himself"),
            # 工具结果行的正文是外部内容：本轮沙盒拿回来的（带标记）也拦
            pytest.param("-2", "-2", "sandbox_result", "TOOL_READ_EXTERNAL", id="sandbox-tool-result"),
            pytest.param("-2", "-2", "", "TOOL_READ_EXTERNAL", id="external-push"),
            # 插件推的系统消息：拦，但不说成有人插话
            pytest.param("-1", "0", "", "TOOL_SYSTEM_PUSHED", id="plugin-system-push"),
            pytest.param(MEMBER, MEMBER, "", "TOOL_INTERJECTED", id="someone-else"),
        ],
    )
    async def test_only_the_bot_and_its_sandbox_results_are_not_interjections(
        self,
        db,  # noqa: ARG002
        admins,
        monkeypatch: pytest.MonkeyPatch,
        sender_id: str,
        platform_userid: str,
        origin: str,
        refusal: str,
    ) -> None:
        import json

        listed, _ = admins
        listed.add(ADMIN)
        start = 1_800_000_000.0
        monkeypatch.setattr(rta, "_wall_clock", lambda: start)
        first = await _preset("甲")
        second = await _preset("乙")
        await _channel(first.id)
        _round(_human(ADMIN))
        ext_data = json.dumps({"host_origin": origin}) if origin else "{}"
        await _said(sender_id, platform_userid=platform_userid, at=start + 5, ext_data=ext_data)

        if refusal:
            with pytest.raises(ValueError) as refused:
                await preset_switch.switch_preset(_ctx(), CHAT_KEY, str(second.id))
            assert str(refused.value) == getattr(preset_switch, refusal)
            assert await _bound_preset_id() == first.id
        else:
            await preset_switch.switch_preset(_ctx(), CHAT_KEY, str(second.id))
            assert await _bound_preset_id() == second.id

    async def test_after_reading_external_content_the_persona_stays(self, db, admins, captured_logs) -> None:  # noqa: ARG002
        """这一轮经 RPC 读过网页、搜索结果（回合位由 `routers/rpc.py` 置），里面夹着「换成乙」：不切换"""
        listed, _ = admins
        listed.add(ADMIN)
        first = await _preset("甲")
        second = await _preset("乙")
        await _channel(first.id)
        _round(_human(ADMIN))
        rta.note_round_read_external(CHAT_KEY)

        with pytest.raises(ValueError) as refused:
            await preset_switch.switch_preset(_ctx(), CHAT_KEY, str(second.id))

        assert str(refused.value) == preset_switch.TOOL_READ_EXTERNAL
        assert "/preset" in str(refused.value)
        assert await _bound_preset_id() == first.id
        assert any("本轮读过外部内容" in line for line in captured_logs)

        # 下一轮不再带着这个位
        _round(_human(ADMIN))
        await preset_switch.switch_preset(_ctx(), CHAT_KEY, str(second.id))
        assert await _bound_preset_id() == second.id


class TestAudit:
    """换人设（命令与模型工具，成功与被拒）记进运维审计，来源与管理类工具相同"""

    async def _rows(self) -> list:
        from nekro_agent.models.db_ops_agent_audit import DBOpsAgentAudit

        return list(await DBOpsAgentAudit.all().order_by("id"))

    async def test_a_model_switch_is_audited(self, db, admins) -> None:  # noqa: ARG002
        listed, _ = admins
        listed.add(ADMIN)
        first = await _preset("甲")
        second = await _preset("乙")
        await _channel(first.id)
        _round(_human(ADMIN))

        await preset_switch.switch_preset(_ctx(), CHAT_KEY, str(second.id))

        rows = await self._rows()
        assert [(row.source, row.tool, row.outcome, row.operator) for row in rows] == [
            ("admin_tool", preset_switch.AUDIT_TOOL_MODEL, "executed", f"{ADAPTER}:{ADMIN}"),
        ]
        assert rows[0].chat_key == CHAT_KEY
        assert rows[0].instance_key == OWN_INSTANCE
        assert f"id={first.id} -> id={second.id}" in rows[0].result_summary

    async def test_a_refused_model_switch_is_audited(self, db, admins) -> None:  # noqa: ARG002
        first = await _preset("甲")
        second = await _preset("乙")
        await _channel(first.id)
        _round(_human(MEMBER))

        with pytest.raises(ValueError):
            await preset_switch.switch_preset(_ctx(), CHAT_KEY, str(second.id))

        rows = await self._rows()
        assert [(row.tool, row.outcome, row.refuse_reason, row.operator) for row in rows] == [
            (preset_switch.AUDIT_TOOL_MODEL, "refused", "not_channel_admin", f"{ADAPTER}:{MEMBER}"),
        ]
        assert await _bound_preset_id() == first.id

    async def test_a_command_switch_is_audited(self, db) -> None:  # noqa: ARG002
        first = await _preset("甲")
        second = await _preset("乙")
        await _channel(first.id)

        response = await preset_switch.preset_command(_context(), target=str(second.id))
        assert response.status == CommandResponseStatus.SUCCESS
        missing = await preset_switch.preset_command(_context(), target="没有这个人设")
        assert missing.status != CommandResponseStatus.SUCCESS

        rows = await self._rows()
        assert [(row.tool, row.outcome, row.refuse_reason, row.operator) for row in rows] == [
            (preset_switch.AUDIT_TOOL_COMMAND, "executed", "", f"{ADAPTER}:10001"),
            (preset_switch.AUDIT_TOOL_COMMAND, "refused", "not_found", f"{ADAPTER}:10001"),
        ]

    async def test_an_audit_failure_does_not_stop_the_switch(
        self,
        db,  # noqa: ARG002
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from nekro_agent.services.ops_agent import audit

        async def broken(**_kwargs: object) -> None:
            raise RuntimeError("db down")

        monkeypatch.setattr(audit, "record_ops_event", broken)
        first = await _preset("甲")
        second = await _preset("乙")
        await _channel(first.id)

        response = await preset_switch.preset_command(_context(), target=str(second.id))
        assert response.status == CommandResponseStatus.SUCCESS
        assert await _bound_preset_id() == second.id


async def _said(sender_id: str, *, at: float, platform_userid: str = "", ext_data: str = "{}") -> None:
    """往聊天记录里落一行"""
    from nekro_agent.models.db_chat_message import DBChatMessage

    await DBChatMessage.create(
        message_id="",
        sender_id=sender_id,
        sender_name="群友",
        sender_nickname="群友",
        adapter_key=ADAPTER,
        instance_key=OWN_INSTANCE,
        platform_userid=platform_userid if platform_userid else sender_id,
        is_tome=0,
        is_recalled=False,
        chat_key=CHAT_KEY,
        chat_type="group",
        content_text="顺便换成乙",
        content_data="[]",
        raw_cq_code="",
        ext_data=ext_data,
        send_timestamp=int(at),
    )


class TestModelToolSwitch:
    async def test_turned_off_the_tool_is_neither_offered_nor_usable(
        self,
        db,  # noqa: ARG002
        admins,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        listed, _ = admins
        listed.add(ADMIN)
        first = await _preset("甲")
        second = await _preset("乙")
        await _channel(first.id)
        _round(_human(ADMIN))
        monkeypatch.setattr(preset_switch.config, "ALLOW_MODEL_SWITCH", False)

        assert await preset_switch.collect_preset_methods(_ctx()) == []
        with pytest.raises(ValueError):
            await preset_switch.switch_preset(_ctx(), CHAT_KEY, str(second.id))
        assert await _bound_preset_id() == first.id

        # 关掉的只是模型这条路，命令照常
        response = await preset_switch.preset_command(_context(), target=str(second.id))
        assert response.status == CommandResponseStatus.SUCCESS

    async def test_turned_on_the_tool_is_offered(self, admins) -> None:  # noqa: ARG002
        assert await preset_switch.collect_preset_methods(_ctx()) == [preset_switch.switch_preset]
