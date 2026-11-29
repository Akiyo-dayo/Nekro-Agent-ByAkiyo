"""只靠工作区放行的行：只给它自己的内容，只能做工作区记忆页原有的操作

租户的工作区里可能留着「行上的实例是别的租户」的存量行（工作区换绑、实例划转后留下的），
以及没有实例标记的委托结论。这些行的正文，工作区记忆页一直给看；但「记忆」页原先那些顺手
带出来的东西——涉及的人的账号、昵称、称呼，来源频道名，人设名——是按行上的实例去别的表里
取的，行上的实例不是自己的，取到的就是别的租户的数据。这里把每一条带出路径和每一种多出来的
写动作都钉住。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Any, AsyncIterator

import pytest

from nekro_agent.models.db_affection import DBAffection
from nekro_agent.models.db_chat_channel import DBChatChannel
from nekro_agent.models.db_chat_message import DBChatMessage
from nekro_agent.models.db_mem_entity import DBMemEntity
from nekro_agent.models.db_mem_episode import DBMemEpisode
from nekro_agent.models.db_mem_paragraph import DBMemParagraph
from nekro_agent.models.db_mem_paragraph_person import DBMemParagraphPerson
from nekro_agent.models.db_mem_relation import DBMemRelation
from nekro_agent.models.db_preset import DBPreset
from nekro_agent.routers import memory_admin
from nekro_agent.schemas.errors import NotFoundError, ValidationError
from nekro_agent.schemas.memory_admin import (
    BulkParagraphsRequest,
    BulkSelection,
    MemoryItemActionRequest,
    MemoryItemUpdateRequest,
    ParagraphFilterSelection,
)
from nekro_agent.services.affection.key import AffectionKey
from nekro_agent.services.identity_scope import ScopeDomain
from nekro_agent.services.memory.instance_scope import AdminMemoryScope
from nekro_agent.services.worldbook import graph_view as worldbook_graph_view
from tests.test_memory_admin_workspace_scope import (  # noqa: F401 - `world` 是固件，按名字注入
    ACME,
    ADAPTER,
    World,
    _platform,
    _tenant,
    world,
)

RIVAL_CHAT = f"{ADAPTER}-rival1-group_secret"
ACME_CHAT = f"{ADAPTER}-acme1-group_acme_acme1"

# 这些字样都只属于另一个租户：出现在给租户一的任何响应里都算带出去了
RIVAL_SECRETS = (
    "u_rival_1",
    "u_rival_2",
    "对面群里的昵称",
    "对面好感里的昵称",
    "对面给他起的称呼",
    "对面的内部群",
    "对面的私有人设",
)


@dataclass
class Leaky:
    world: World
    foreign: DBMemParagraph
    own: DBMemParagraph
    cc: DBMemParagraph
    rival_preset_id: int


async def _message(chat_key: str, instance_key: str, account: str, nickname: str) -> None:
    await DBChatMessage.create(
        sender_id=account,
        sender_name=account,
        sender_nickname=nickname,
        is_tome=0,
        is_recalled=False,
        adapter_key=ADAPTER,
        instance_key=instance_key,
        message_id=f"m-{account}",
        chat_key=chat_key,
        chat_type="group",
        platform_userid=account,
        content_text="说了一句话",
        content_data="{}",
        raw_cq_code="",
        ext_data="",
        send_timestamp=1_700_000,
    )


async def _affection(instance_key: str, account: str, preset_id: int, *, nickname: str, call_name: str) -> None:
    key = AffectionKey.of_domain(ScopeDomain.of_instance(ADAPTER, instance_key), person_uid=account, preset_id=preset_id)
    await DBAffection.create(**key.as_columns(), nickname=nickname, call_name=call_name, score=0, stage="stranger")


@pytest.fixture
async def leaky(world: World) -> AsyncIterator[Leaky]:  # noqa: F811 - 用的就是导入进来的那个固件
    """给「行上实例是别人的」那一行挂上别的租户的人、频道、人设；给自己的行挂上自己的人作对照"""
    await DBChatChannel.create(
        chat_key=RIVAL_CHAT,
        adapter_key=ADAPTER,
        instance_key="rival1",
        channel_id="group_secret",
        channel_name="对面的内部群",
        channel_type="group",
        data="{}",
        workspace_id=None,
    )
    rival_preset = await DBPreset.create(
        name="对面的私有人设",
        title="对面的私有人设",
        avatar="",
        content="正文",
        description="",
        tags="",
        author="测试",
    )

    foreign = world.rows["acme_ws_foreign"]
    foreign.origin_chat_key = RIVAL_CHAT
    foreign.preset_id = rival_preset.id
    await foreign.save()
    await DBMemParagraphPerson.create(paragraph_id=foreign.id, account="u_rival_1")
    await _message(RIVAL_CHAT, "rival1", "u_rival_1", "对面群里的昵称")
    await _message(RIVAL_CHAT, "rival1", "u_rival_2", "对面群里的另一个人")
    await _affection(
        "rival1",
        "u_rival_1",
        rival_preset.id,
        nickname="对面好感里的昵称",
        call_name="对面给他起的称呼",
    )

    own = world.rows["acme_ws_own"]
    own.origin_chat_key = ACME_CHAT
    await own.save()
    await DBMemParagraphPerson.create(paragraph_id=own.id, account="u_acme_1")
    await _message(ACME_CHAT, "acme1", "u_acme_1", "自己群里的昵称")

    yield Leaky(world=world, foreign=foreign, own=own, cc=world.rows["acme_ws_cc"], rival_preset_id=rival_preset.id)


def _dump(response: Any) -> str:
    return response.model_dump_json()


def _assert_no_rival_data(text: str, where: str) -> None:
    for secret in RIVAL_SECRETS:
        assert secret not in text, f"{where} 带出了别的租户的数据: {secret}"


class TestNothingFromOtherTablesComesAlong:
    """读：这类行只给它自己的内容"""

    async def test_paragraph_list(self, leaky: Leaky) -> None:
        response = await memory_admin.list_paragraphs(
            workspace_id=leaky.world.workspaces["acme"],
            page_size=100,
            _current_user=_tenant(ACME),
        )
        items = {item.id: item for item in response.items}

        foreign = items[leaky.foreign.id]
        assert foreign.limited is True
        assert foreign.person_accounts == []
        assert foreign.persons == []
        # 行自己的正文照旧给：工作区记忆页一直给看
        assert foreign.summary == "acme_ws_foreign"
        _assert_no_rival_data(_dump(response), "段落列表")

        # 自己实例的行不受影响：人照常带出来
        own = items[leaky.own.id]
        assert own.limited is False
        assert own.person_accounts == ["u_acme_1"]
        assert own.persons[0].display_name == "自己群里的昵称"
        # 委托结论没有实例标记，同样只给自己的内容
        assert items[leaky.cc.id].limited is True

    async def test_detail(self, leaky: Leaky) -> None:
        detail = await memory_admin.get_memory_item(
            memory_type="paragraph",
            item_id=leaky.foreign.id,
            _current_user=_tenant(ACME),
        )
        payload = detail.model_dump()

        assert payload["limited"] is True
        assert payload["persons"] == []
        assert payload["origin_channel_name"] == ""
        _assert_no_rival_data(_dump(detail), "段落详情")

        own = await memory_admin.get_memory_item(
            memory_type="paragraph",
            item_id=leaky.own.id,
            _current_user=_tenant(ACME),
        )
        assert own.model_dump()["limited"] is False
        assert own.model_dump()["persons"][0]["account"] == "u_acme_1"

    async def test_quarantine_rows_carry_the_same_mark(self, leaky: Leaky) -> None:
        """隔离区的行菜单要靠这个标记收起放回与彻底删除：这两样对这类行会被拒绝"""
        await DBMemParagraph.filter(id__in=[leaky.foreign.id, leaky.own.id, leaky.cc.id]).update(
            is_inactive=True,
            quarantined_at=datetime.now(timezone.utc),
            quarantine_reason="manual",
        )

        response = await memory_admin.list_quarantine(
            workspace_id=leaky.world.workspaces["acme"],
            page_size=100,
            _current_user=_tenant(ACME),
        )
        marks = {item.id: item.limited for item in response.items}

        assert marks == {leaky.foreign.id: True, leaky.own.id: False, leaky.cc.id: True}
        # 行上的实例只用来判标记，不作为字段随响应出去
        assert "instance_key" not in _dump(response)
        assert "adapter_key" not in _dump(response)

        platform = await memory_admin.list_quarantine(
            workspace_id=leaky.world.workspaces["acme"],
            page_size=100,
            _current_user=_platform(),
        )
        assert [item.limited for item in platform.items] == [False, False, False]

    async def test_persons_listing(self, leaky: Leaky) -> None:
        response = await memory_admin.list_memory_persons(
            workspace_id=leaky.world.workspaces["acme"],
            _current_user=_tenant(ACME),
        )

        assert [item.account for item in response.items] == ["u_acme_1"]
        _assert_no_rival_data(_dump(response), "按人分组")

    async def test_filtering_by_a_person_cannot_probe_foreign_rows(self, leaky: Leaky) -> None:
        """按某个账号筛：别人留下的行里有没有这个人，问不出来"""
        user = _tenant(ACME)
        workspace_id = leaky.world.workspaces["acme"]

        listed = await memory_admin.list_paragraphs(workspace_id=workspace_id, person="u_rival_1", _current_user=user)
        assert listed.total == 0
        topics = await memory_admin.list_memory_topics(workspace_id=workspace_id, person="u_rival_1", _current_user=user)
        assert topics.total == 0
        graph = await memory_admin.get_memory_graph(workspace_id=workspace_id, person="u_rival_1", _current_user=user)
        assert graph.node_count == 0
        dry_run = await memory_admin.bulk_paragraphs(
            body=BulkParagraphsRequest(
                selection=BulkSelection(filter=ParagraphFilterSelection(person="u_rival_1")),
                action="freeze",
                dry_run=True,
            ),
            workspace_id=workspace_id,
            _current_user=user,
        )
        assert dry_run.matched == 0

        # 自己的人照常能筛
        own = await memory_admin.list_paragraphs(workspace_id=workspace_id, person="u_acme_1", _current_user=user)
        assert [item.id for item in own.items] == [leaky.own.id]

    async def test_graph_draws_no_person_from_foreign_rows(self, leaky: Leaky) -> None:
        graph = await memory_admin.get_memory_graph(
            workspace_id=leaky.world.workspaces["acme"],
            _current_user=_tenant(ACME),
        )

        people = [node.label for node in graph.nodes if node.memory_type == "person"]
        assert people == ["自己群里的昵称"]
        # 别人留下的那一段本身仍在图上（它是这个工作区的行），只是不画它涉及的人
        assert leaky.foreign.id in {node.ref_id for node in graph.nodes if node.memory_type == "paragraph"}
        _assert_no_rival_data(_dump(graph), "图谱")

    async def test_scope_options_list_no_foreign_preset(self, leaky: Leaky) -> None:
        options = await memory_admin.get_scope_options(
            workspace_id=leaky.world.workspaces["acme"],
            _current_user=_tenant(ACME),
        )

        assert leaky.rival_preset_id not in {item.preset_id for item in options.presets}
        _assert_no_rival_data(_dump(options), "筛选项")

    async def test_platform_still_gets_everything(self, leaky: Leaky) -> None:
        response = await memory_admin.list_paragraphs(
            workspace_id=leaky.world.workspaces["acme"],
            page_size=100,
            _current_user=_platform(),
        )
        foreign = next(item for item in response.items if item.id == leaky.foreign.id)

        assert foreign.limited is False
        assert foreign.person_accounts == ["u_rival_1"]
        assert foreign.persons[0].display_name == "对面群里的昵称"
        assert foreign.persons[0].call_name == "对面给他起的称呼"
        detail = await memory_admin.get_memory_item(
            memory_type="paragraph",
            item_id=leaky.foreign.id,
            _current_user=_platform(),
        )
        assert detail.model_dump()["origin_channel_name"] == "对面的内部群"


class TestTraceGivesNoOriginalWordsFromOtherTenants:
    """追溯：原话与发言人昵称按来源频道去聊天记录表里取，来源频道不是自己的就不给"""

    async def test_foreign_origin_is_withheld(self, leaky: Leaky) -> None:
        leaky.foreign.anchor_msg_id = "m-u_rival_1"
        await leaky.foreign.save()

        trace = await memory_admin.trace_memory_item(item_id=leaky.foreign.id, _current_user=_tenant(ACME))

        assert trace.messages == []
        # 与跨频道同一个形状：来源频道、锚点都不给，前端据此显示「来自另一个频道」
        assert trace.cross_channel is True
        assert trace.origin_chat_key is None
        assert trace.anchor_msg_id is None
        assert "rival1" not in _dump(trace)
        _assert_no_rival_data(_dump(trace), "追溯")

    async def test_platform_still_sees_the_original_words(self, leaky: Leaky) -> None:
        leaky.foreign.anchor_msg_id = "m-u_rival_1"
        await leaky.foreign.save()

        trace = await memory_admin.trace_memory_item(item_id=leaky.foreign.id, _current_user=_platform())

        assert trace.cross_channel is False
        assert [message.sender_name for message in trace.messages] == ["对面群里的昵称"]

    async def test_limited_row_from_the_tenants_own_channel_keeps_the_original_words(self, leaky: Leaky) -> None:
        """行上没有实例标记、但来源频道是自己的：与工作区记忆页原来一样照给原话"""
        leaky.cc.origin_chat_key = ACME_CHAT
        leaky.cc.anchor_msg_id = "m-u_acme_1"
        await leaky.cc.save()

        detail = await memory_admin.get_memory_item(memory_type="paragraph", item_id=leaky.cc.id, _current_user=_tenant(ACME))
        assert detail.model_dump()["limited"] is True
        trace = await memory_admin.trace_memory_item(item_id=leaky.cc.id, _current_user=_tenant(ACME))

        assert trace.cross_channel is False
        assert trace.origin_chat_key == ACME_CHAT
        assert [message.sender_name for message in trace.messages] == ["自己群里的昵称"]

    async def test_rows_of_the_tenants_own_instance_are_unchanged(self, leaky: Leaky) -> None:
        leaky.own.anchor_msg_id = "m-u_acme_1"
        await leaky.own.save()

        trace = await memory_admin.trace_memory_item(item_id=leaky.own.id, _current_user=_tenant(ACME))

        assert [message.sender_name for message in trace.messages] == ["自己群里的昵称"]


class TestWritesStayWithinTheOldWorkspacePage:
    """写：这类行只能做工作区记忆页原有的那几种"""

    @pytest.mark.parametrize("accounts", [["nobody_at_all"], ["bot_rival1"], ["u_rival_2"], []])
    async def test_people_cannot_be_edited_and_the_refusal_tells_nothing(
        self,
        leaky: Leaky,
        accounts: list[str],
    ) -> None:
        """不管填的是不存在的账号、对面的 Bot、还是对面群里真有的人，拒绝的话都一样"""
        with pytest.raises(ValidationError) as refused:
            await memory_admin.update_memory_item(
                memory_type="paragraph",
                item_id=leaky.foreign.id,
                body=MemoryItemUpdateRequest(person_accounts=accounts),
                _current_user=_tenant(ACME),
            )

        assert memory_admin._LIMITED_REASON in str(refused.value)  # noqa: SLF001
        rows = await DBMemParagraphPerson.filter(paragraph_id=leaky.foreign.id).values_list("account", flat=True)
        assert list(rows) == ["u_rival_1"]

    async def test_content_can_still_be_edited(self, leaky: Leaky, monkeypatch: pytest.MonkeyPatch) -> None:
        from nekro_agent.services.memory import embedding_service, qdrant_manager

        async def fake_embed(_text: str, **_kwargs: object) -> list[float]:
            return [0.1, 0.2, 0.3, 0.4]

        async def fake_upsert(**_kwargs: object) -> None:
            return None

        monkeypatch.setattr(embedding_service, "embed_text", fake_embed)
        monkeypatch.setattr(qdrant_manager.memory_qdrant_manager, "upsert_paragraph", fake_upsert)

        detail = await memory_admin.update_memory_item(
            memory_type="paragraph",
            item_id=leaky.cc.id,
            body=MemoryItemUpdateRequest(content="改过的正文"),
            _current_user=_tenant(ACME),
        )

        assert detail.model_dump()["content"] == "改过的正文"

    @pytest.mark.parametrize("action", ["quarantine", "restore"])
    async def test_quarantine_and_restore_are_refused(self, leaky: Leaky, action: str) -> None:
        with pytest.raises(ValidationError):
            await memory_admin.act_on_memory_item(
                memory_type="paragraph",
                item_id=leaky.cc.id,
                body=MemoryItemActionRequest(action=action),
                _current_user=_tenant(ACME),
            )

        await leaky.cc.refresh_from_db()
        assert leaky.cc.is_inactive is False
        assert leaky.cc.quarantined_at is None

    @pytest.mark.parametrize("action", ["reinforce", "demote", "freeze", "unfreeze", "protect", "unprotect"])
    async def test_the_old_actions_still_work(self, leaky: Leaky, action: str) -> None:
        await memory_admin.act_on_memory_item(
            memory_type="paragraph",
            item_id=leaky.cc.id,
            body=MemoryItemActionRequest(action=action),
            _current_user=_tenant(ACME),
        )

    async def test_hard_delete_is_refused_and_soft_delete_works(self, leaky: Leaky, monkeypatch: pytest.MonkeyPatch) -> None:
        from nekro_agent.services.memory import admin_service

        async def no_vectors(_ids: list[int]) -> None:
            return None

        monkeypatch.setattr(admin_service, "_delete_vectors", no_vectors)
        user = _tenant(ACME)
        with pytest.raises(ValidationError):
            await memory_admin.delete_memory_item(
                memory_type="paragraph",
                item_id=leaky.cc.id,
                hard=True,
                _current_user=user,
            )
        assert await DBMemParagraph.filter(id=leaky.cc.id).exists()

        await memory_admin.delete_memory_item(memory_type="paragraph", item_id=leaky.cc.id, hard=False, _current_user=user)
        await leaky.cc.refresh_from_db()
        assert leaky.cc.is_inactive is True

    async def test_an_episode_without_instance_mark_cannot_be_edited(self, leaky: Leaky) -> None:
        episode = await DBMemEpisode.create(
            workspace_id=leaky.world.workspaces["acme"],
            adapter_key="",
            instance_key="acme1",
            preset_id=0,
            origin_chat_key="",
            origin_chat_type="group",
            title="原标题",
            narrative_summary="经过",
            paragraph_ids=[],
            participant_entity_ids=[],
            phase_mapping={},
        )

        with pytest.raises(ValidationError):
            await memory_admin.update_memory_item(
                memory_type="episode",
                item_id=episode.id,
                body=MemoryItemUpdateRequest(title="被改过的标题"),
                _current_user=_tenant(ACME),
            )

        await episode.refresh_from_db()
        assert episode.title == "原标题"

    async def test_rows_of_the_tenants_own_instance_keep_every_action(
        self,
        leaky: Leaky,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from nekro_agent.services.memory import admin_service

        async def no_vectors(_ids: list[int]) -> None:
            return None

        monkeypatch.setattr(admin_service, "_delete_vectors", no_vectors)

        await memory_admin.act_on_memory_item(
            memory_type="paragraph",
            item_id=leaky.own.id,
            body=MemoryItemActionRequest(action="quarantine"),
            _current_user=_tenant(ACME),
        )

        await leaky.own.refresh_from_db()
        assert leaky.own.quarantined_at is not None

    @pytest.mark.parametrize("action", ["quarantine", "restore", "hard_delete"])
    async def test_bulk_in_a_workspace_scope_only_takes_the_old_actions(self, leaky: Leaky, action: str) -> None:
        with pytest.raises(ValidationError):
            await memory_admin.bulk_paragraphs(
                body=BulkParagraphsRequest(
                    selection=BulkSelection(filter=ParagraphFilterSelection()),
                    action=action,
                    dry_run=True,
                ),
                workspace_id=leaky.world.workspaces["acme"],
                _current_user=_tenant(ACME),
            )

    async def test_bulk_with_an_instance_keeps_every_action(self, leaky: Leaky) -> None:
        """带上实例就是实例范围：范围里只有自己实例的行，批量照旧什么都能做"""
        result = await memory_admin.bulk_paragraphs(
            body=BulkParagraphsRequest(
                selection=BulkSelection(filter=ParagraphFilterSelection()),
                action="quarantine",
                dry_run=True,
            ),
            instance_key="acme1",
            workspace_id=leaky.world.workspaces["acme"],
            _current_user=_tenant(ACME),
        )

        assert result.matched == 1

    async def test_platform_is_not_limited(self, leaky: Leaky) -> None:
        result = await memory_admin.bulk_paragraphs(
            body=BulkParagraphsRequest(
                selection=BulkSelection(filter=ParagraphFilterSelection()),
                action="quarantine",
                dry_run=True,
            ),
            workspace_id=leaky.world.workspaces["acme"],
            _current_user=_platform(),
        )

        assert result.matched == 3


class TestOtherMemoryTypesFollowTheSameRule:
    """按主键取事件、实体、关系：与段落同一条并集规则"""

    async def _rows(self, world: World, workspace_name: str) -> dict[str, Any]:  # noqa: F811
        workspace_id = world.workspaces[workspace_name]
        entity = await DBMemEntity.create(
            workspace_id=workspace_id,
            adapter_key="",
            instance_key="",
            entity_type="person",
            name=f"{workspace_name} 的实体",
            canonical_name=f"{workspace_name} 的实体",
        )
        episode = await DBMemEpisode.create(
            workspace_id=workspace_id,
            adapter_key="",
            instance_key="",
            preset_id=0,
            origin_chat_key="",
            origin_chat_type="group",
            title=f"{workspace_name} 的事件",
            narrative_summary="经过",
            paragraph_ids=[],
            participant_entity_ids=[],
            phase_mapping={},
        )
        relation = await DBMemRelation.create(
            workspace_id=workspace_id,
            adapter_key="",
            instance_key="",
            preset_id=0,
            origin_chat_key="",
            subject_entity_id=entity.id,
            predicate="认识",
            object_entity_id=entity.id,
            paragraph_id=None,
            memory_source="cc",
            cognitive_type="semantic",
        )
        return {"entity": entity, "episode": episode, "relation": relation}

    @pytest.mark.parametrize("memory_type", ["entity", "episode", "relation"])
    async def test_visible_in_an_owned_workspace_hidden_elsewhere(self, world: World, memory_type: str) -> None:  # noqa: F811
        user = _tenant(ACME)
        owned = (await self._rows(world, "acme"))[memory_type]
        detail = await memory_admin.get_memory_item(memory_type=memory_type, item_id=owned.id, _current_user=user)
        assert detail.model_dump()["limited"] is True

        for workspace_name in ("rival", "shared", "platform"):
            hidden = (await self._rows(world, workspace_name))[memory_type]
            with pytest.raises(NotFoundError):
                await memory_admin.get_memory_item(memory_type=memory_type, item_id=hidden.id, _current_user=user)

    async def test_trace_follows_the_same_rule(self, world: World) -> None:  # noqa: F811
        user = _tenant(ACME)
        trace = await memory_admin.trace_memory_item(item_id=world.rows["acme_ws_cc"].id, _current_user=user)
        # 没有来源频道的委托结论本来就没有原话可给，不该被说成「来自另一个频道」
        assert trace.cross_channel is False
        with pytest.raises(NotFoundError):
            await memory_admin.trace_memory_item(item_id=world.rows["rival_ws_cc"].id, _current_user=user)


class TestGuards:
    def test_a_scope_cannot_be_built_on_the_domain_partition(self) -> None:
        """0 是域记忆的分区：直接构造也不行，否则渲染出来就是所有租户的域记忆"""
        for bad in (0, -1):
            with pytest.raises(ValueError):
                AdminMemoryScope(pairs=None, workspace_id=bad)

    async def test_only_memory_rows_pass_through_the_workspace_leg(self, world: World) -> None:  # noqa: F811
        """别的表也可能有 `workspace_id` 列：不是四张记忆表的行，工作区这条腿一律不放"""
        lookalike = SimpleNamespace(
            adapter_key="",
            instance_key="",
            workspace_id=world.workspaces["acme"],
        )

        assert await memory_admin._row_visible(_tenant(ACME), lookalike) is False  # noqa: SLF001
        assert await memory_admin._row_visible(_platform(), lookalike) is True  # noqa: SLF001

    async def test_worldbook_stats_refuse_a_workspace_scope(self, world: World) -> None:  # noqa: F811
        with pytest.raises(ValueError):
            await worldbook_graph_view._load_injection_stats(AdminMemoryScope.for_workspace(world.workspaces["acme"]))  # noqa: SLF001

    async def test_blank_instance_key_counts_as_no_instance(self, world: World) -> None:  # noqa: F811
        response = await memory_admin.list_paragraphs(
            instance_key="   ",
            workspace_id=world.workspaces["acme"],
            page_size=100,
            _current_user=_tenant(ACME),
        )

        assert {item.id for item in response.items} == world.ids("acme_ws_own", "acme_ws_cc", "acme_ws_foreign")

    async def test_domain_partition_inside_a_workspace_scope_is_empty(self, world: World) -> None:  # noqa: F811
        response = await memory_admin.list_paragraphs(
            partition="domain",
            workspace_id=world.workspaces["acme"],
            _current_user=_tenant(ACME),
        )

        assert response.total == 0
