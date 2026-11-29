"""「记忆」页补上的读能力：工作区选项、统计、实体与关系列表、详情加料、按事件时间排序、追溯全文

这些接口租户都能调，所以每一项都从三种看法各看一遍——平台方全量、租户按实例、租户按工作区——
并把租户应当看到的行**逐个写死**。行的布局沿用 `test_memory_admin_workspace_scope` 的那一套：
里面有租户看不见的工作区里的行、没有适配器标识的行、混用工作区里的行、域记忆。

另一半是「顺带带出的别的行」：关系指着的实体、事件记着的参与实体与成员段落，可以和主行分属
两个租户。主行看得见不等于它们看得见，这里造出这种行并断言租户拿不到名字 / 看不到那一条。
"""

from __future__ import annotations

import inspect
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, AsyncIterator, Optional

import pytest

from nekro_agent.models.db_chat_message import DBChatMessage
from nekro_agent.models.db_mem_entity import DBMemEntity, EntityType
from nekro_agent.models.db_mem_episode import DBMemEpisode
from nekro_agent.models.db_mem_paragraph import CognitiveType, DBMemParagraph, KnowledgeType, OriginKind
from nekro_agent.models.db_mem_reinforcement_log import DBMemReinforcementLog, TargetType, TriggerSource
from nekro_agent.models.db_mem_relation import DBMemRelation
from nekro_agent.models.db_user import DBUser
from nekro_agent.routers import memory_admin
from nekro_agent.schemas.errors import NotFoundError, ValidationError
from nekro_agent.services.memory.instance_scope import MemoryScope
from nekro_agent.services.memory.query_service import MemoryObjectType, trace_workspace_memory_origin
from tests import test_memory_admin_workspace_scope as base
from tests.test_memory_admin_workspace_scope import (
    ACME,
    ADAPTER,
    MISSING_ITEM,
    MISSING_WORKSPACE,
    RIVAL,
    ROW_LAYOUT,
    World,
    _platform,
    _tenant,
)

# 夹具按名字注入：把那边的 `world` 挂到本模块的名字上，行的布局与那边完全一样
world = base.world

BASE_TIME = datetime(2026, 1, 1, tzinfo=timezone.utc)

# 三种看法下，按 `ROW_LAYOUT` 的每种位置各造一行时，列表应当给出哪些位置的行
ALL_PLACES = frozenset(ROW_LAYOUT)
ACME_BY_INSTANCE = frozenset({"acme_ws_own", "shared_acme", "domain_acme"})
ACME_BY_WORKSPACE = frozenset({"acme_ws_own", "acme_ws_cc", "acme_ws_foreign"})

LONG_TEXT = "abcdefghij" * 50


def _place(world: World, name: str) -> dict[str, Any]:
    """`ROW_LAYOUT` 里某个位置的三列归属"""
    workspace_name, adapter_key, instance_key = ROW_LAYOUT[name]
    return {
        "workspace_id": world.workspaces[workspace_name] if workspace_name else 0,
        "adapter_key": adapter_key,
        "instance_key": instance_key,
    }


async def _entity(world: World, place: str, name: str, **extra: Any) -> DBMemEntity:
    return await DBMemEntity.create(
        **_place(world, place),
        preset_id=0,
        entity_type=EntityType.PERSON,
        name=name,
        canonical_name=name.lower(),
        **extra,
    )


async def _relation(
    world: World,
    place: str,
    subject: int,
    obj: int,
    predicate: str = "knows",
    **extra: Any,
) -> DBMemRelation:
    return await DBMemRelation.create(
        **_place(world, place),
        preset_id=0,
        subject_entity_id=subject,
        predicate=predicate,
        object_entity_id=obj,
        memory_source="na",
        cognitive_type="semantic",
        **extra,
    )


async def _episode(world: World, place: str, title: str, **extra: Any) -> DBMemEpisode:
    return await DBMemEpisode.create(
        **_place(world, place),
        preset_id=0,
        title=title,
        narrative_summary=f"{title} 的经过",
        **extra,
    )


async def _paragraph(world: World, place: str, summary: str, **extra: Any) -> DBMemParagraph:
    fields: dict[str, Any] = {
        "preset_id": 0,
        "origin_chat_key": None,
        "origin_chat_type": "group",
        "memory_source": "na",
        "cognitive_type": CognitiveType.SEMANTIC,
        "knowledge_type": KnowledgeType.FACT,
        "content": f"{summary} 的正文",
        "summary": summary,
        "origin_kind": OriginKind.CONSOLIDATION,
        "event_time": BASE_TIME,
    }
    fields.update(extra)
    return await DBMemParagraph.create(**_place(world, place), **fields)


async def _log(target_type: TargetType, target: Any, *, days_ago: int = 0) -> None:
    log = await DBMemReinforcementLog.log_reinforcement(
        workspace_id=target.workspace_id,
        target_type=target_type,
        target_id=target.id,
        trigger_source=TriggerSource.MANUAL,
    )
    if days_ago:
        await DBMemReinforcementLog.filter(id=log.id).update(
            create_time=datetime.now(timezone.utc) - timedelta(days=days_ago),
        )


@dataclass
class Graph:
    world: World
    entities: dict[str, DBMemEntity]
    relations: dict[str, DBMemRelation]
    episodes: dict[str, DBMemEpisode]
    extra: dict[str, Any]

    def entity_ids(self, names: frozenset[str]) -> set[int]:
        return {self.entities[name].id for name in names}

    def relation_ids(self, names: frozenset[str]) -> set[int]:
        return {self.relations[name].id for name in names}


@pytest.fixture
async def graph(world: World) -> AsyncIterator[Graph]:
    """在 `world` 的段落之外，按同一套位置再造实体、关系、事件与强化记录

    每个位置各一个实体、一条自指的关系、一个事件；另有几条专门的行：

    - `cross`：关系在租户一的工作区里，主语实体也在，宾语实体在租户二的工作区；
    - `dangling`：宾语实体根本不存在；
    - 失活的实体、关系、事件、段落各一条（统计不该数它们）；
    - 一段情景类的段落（统计里情景 / 语义要分开数）。

    每个位置的关系按**倒序**建：这样关系与段落的主键是错开的，强化记录若只比编号、不比
    目标类型，统计就会数错。
    """
    entities = {name: await _entity(world, name, f"Ent {name}") for name in ROW_LAYOUT}
    relations: dict[str, DBMemRelation] = {}
    for name in reversed(list(ROW_LAYOUT)):
        relations[name] = await _relation(world, name, entities[name].id, entities[name].id)
    episodes = {name: await _episode(world, name, f"事件 {name}") for name in ROW_LAYOUT}

    extra: dict[str, Any] = {
        "cross": await _relation(
            world,
            "acme_ws_own",
            entities["acme_ws_own"].id,
            entities["rival_ws_own"].id,
            predicate="mentions",
        ),
        "dangling": await _relation(world, "acme_ws_own", entities["acme_ws_own"].id, MISSING_ITEM, predicate="lost"),
        "inactive_entity": await _entity(world, "acme_ws_own", "Ent gone", is_inactive=True),
        "inactive_relation": await _relation(
            world,
            "acme_ws_own",
            entities["acme_ws_own"].id,
            entities["acme_ws_own"].id,
            is_inactive=True,
        ),
        "inactive_episode": await _episode(world, "acme_ws_own", "事件 gone", is_inactive=True),
        "inactive_paragraph": await _paragraph(world, "acme_ws_own", "gone", is_inactive=True),
        "episodic_paragraph": await _paragraph(
            world,
            "acme_ws_own",
            "episodic",
            cognitive_type=CognitiveType.EPISODIC,
        ),
    }

    # 强化记录：近 7 天内的六条 + 八天前的一条 + 指着实体的一条
    await _log(TargetType.PARAGRAPH, world.rows["acme_ws_own"])
    await _log(TargetType.PARAGRAPH, world.rows["acme_ws_own"])
    await _log(TargetType.PARAGRAPH, world.rows["rival_ws_own"])
    await _log(TargetType.PARAGRAPH, extra["inactive_paragraph"])
    await _log(TargetType.RELATION, relations["domain_acme"])
    await _log(TargetType.RELATION, relations["domain_rival"])
    await _log(TargetType.PARAGRAPH, world.rows["acme_ws_own"], days_ago=8)
    await _log(TargetType.ENTITY, entities["acme_ws_own"])

    yield Graph(world=world, entities=entities, relations=relations, episodes=episodes, extra=extra)


def _views(world: World) -> list[tuple[str, DBUser, dict[str, Any], frozenset[str]]]:
    """(看法, 身份, 范围参数, 这种看法下看得到哪些位置的行)"""
    return [
        ("平台方全量", _platform(), {}, ALL_PLACES),
        ("租户按实例", _tenant(ACME), {"instance_key": "acme1"}, ACME_BY_INSTANCE),
        ("租户按工作区", _tenant(ACME), {"workspace_id": world.workspaces["acme"]}, ACME_BY_WORKSPACE),
    ]


NEW_SCOPED_ENDPOINTS = (
    memory_admin.get_memory_stats,
    memory_admin.list_entities,
    memory_admin.list_relations,
)


class TestNewEndpointsUseTheSameScopeAsTheRest:
    @pytest.mark.parametrize("endpoint", NEW_SCOPED_ENDPOINTS)
    def test_they_take_the_whole_scope_parameter_group(self, endpoint: Any) -> None:
        reference = inspect.signature(memory_admin.list_paragraphs).parameters
        parameters = inspect.signature(endpoint).parameters
        for name in ("instance_key", "adapter_key", "domain", "group_id", "workspace_id"):
            assert name in parameters, f"{endpoint.__name__} 缺 {name}"
            assert parameters[name].default == reference[name].default, name

    @pytest.mark.parametrize("endpoint", NEW_SCOPED_ENDPOINTS)
    @pytest.mark.parametrize("workspace_name", ["rival", "shared", "platform"])
    async def test_tenant_gets_the_same_404_as_the_paragraph_list(
        self,
        world: World,
        endpoint: Any,
        workspace_name: str,
    ) -> None:
        user = _tenant(ACME)
        workspace_id = world.workspaces[workspace_name]
        with pytest.raises(NotFoundError) as existing:
            await memory_admin.list_paragraphs(workspace_id=workspace_id, _current_user=user)
        with pytest.raises(NotFoundError) as hidden:
            await endpoint(workspace_id=workspace_id, _current_user=user)
        with pytest.raises(NotFoundError) as missing:
            await endpoint(workspace_id=MISSING_WORKSPACE, _current_user=user)

        assert str(hidden.value) == str(existing.value)
        assert hidden.value.__dict__ == existing.value.__dict__
        assert str(hidden.value).replace(str(workspace_id), "N") == str(missing.value).replace(
            str(MISSING_WORKSPACE),
            "N",
        )

    @pytest.mark.parametrize("endpoint", NEW_SCOPED_ENDPOINTS)
    async def test_tenant_without_instance_or_workspace_is_refused(
        self,
        world: World,
        endpoint: Any,
    ) -> None:
        with pytest.raises(ValidationError):
            await endpoint(_current_user=_tenant(ACME))

    @pytest.mark.parametrize("endpoint", NEW_SCOPED_ENDPOINTS)
    async def test_tenant_cannot_use_another_tenants_instance(
        self,
        world: World,
        endpoint: Any,
    ) -> None:
        with pytest.raises(NotFoundError):
            await endpoint(instance_key="rival1", _current_user=_tenant(ACME))


class TestWorkspaceOptions:
    async def _workspaces(self, user: DBUser, **params: Any) -> list[tuple[int, str]]:
        options = await memory_admin.get_scope_options(_current_user=user, **params)
        return [(item.workspace_id, item.name) for item in options.workspaces]

    async def test_platform_gets_every_workspace_in_id_order(self, world: World) -> None:
        expected = sorted((workspace_id, f"ws-{name}") for name, workspace_id in world.workspaces.items())

        assert await self._workspaces(_platform()) == expected
        # 选了实例、或在实例范围里再按工作区筛，都不是「按工作区授权」：照给全部
        assert await self._workspaces(_platform(), instance_key="acme1") == expected
        assert (
            await self._workspaces(_platform(), instance_key="acme1", workspace_id=world.workspaces["shared"])
            == expected
        )

    async def test_tenant_gets_only_the_workspaces_it_may_open(self, world: World) -> None:
        # 混用的工作区、平台方的工作区、别人的工作区都不在里面
        assert await self._workspaces(_tenant(ACME), instance_key="acme1") == [(world.workspaces["acme"], "ws-acme")]
        assert await self._workspaces(_tenant(RIVAL), instance_key="rival1") == [
            (world.workspaces["rival"], "ws-rival"),
        ]

    async def test_picking_a_workspace_does_not_narrow_the_list(self, world: World) -> None:
        """选了一个工作区之后下拉里还得有别的：这张单子只看身份能开哪些，不看当前选的是哪个"""
        acme = world.workspaces["acme"]
        shared = world.workspaces["shared"]
        everything = sorted((workspace_id, f"ws-{name}") for name, workspace_id in world.workspaces.items())

        assert await self._workspaces(_tenant(ACME), workspace_id=acme) == [(acme, "ws-acme")]
        assert await self._workspaces(_platform(), workspace_id=shared) == everything

    @pytest.mark.parametrize("workspace_name", ["rival", "shared", "platform"])
    async def test_tenant_cannot_ask_for_a_workspace_it_may_not_see(
        self,
        world: World,
        workspace_name: str,
    ) -> None:
        with pytest.raises(NotFoundError):
            await self._workspaces(_tenant(ACME), workspace_id=world.workspaces[workspace_name])


class TestStats:
    async def test_counts_match_the_rows_counted_by_hand(self, graph: Graph) -> None:
        world = graph.world
        # 关系按倒序建，所以这条关系的编号正好撞上租户一的一段段落：只比编号的实现会多数一条
        assert graph.relations["domain_rival"].id == world.rows["acme_ws_own"].id

        platform = await memory_admin.get_memory_stats(_current_user=_platform())
        assert platform.model_dump() == {
            # 11 个位置各一段 + 一段情景类；失活的那段不计
            "paragraph_count": 12,
            "episodic_count": 1,
            "semantic_count": 11,
            # 11 个位置各一个；失活的不计
            "episode_count": 11,
            "entity_count": 11,
            # 11 条自指 + cross + dangling；失活的不计
            "relation_count": 13,
            # 段落 2 + 1 + 1，关系 1 + 1；八天前的与指着实体的不计
            "reinforcement_count_7d": 6,
        }

        by_instance = await memory_admin.get_memory_stats(instance_key="acme1", _current_user=_tenant(ACME))
        assert by_instance.model_dump() == {
            "paragraph_count": 4,
            "episodic_count": 1,
            "semantic_count": 3,
            "episode_count": 3,
            "entity_count": 3,
            "relation_count": 5,
            # 自己那段 2 条 + 失活那段 1 条 + 域里那条关系 1 条
            "reinforcement_count_7d": 4,
        }

        by_workspace = await memory_admin.get_memory_stats(
            workspace_id=world.workspaces["acme"],
            _current_user=_tenant(ACME),
        )
        assert by_workspace.model_dump() == {
            "paragraph_count": 4,
            "episodic_count": 1,
            "semantic_count": 3,
            "episode_count": 3,
            "entity_count": 3,
            "relation_count": 5,
            # 域里那条关系不在工作区里
            "reinforcement_count_7d": 3,
        }

    async def test_other_tenant_counts_only_its_own_rows(self, graph: Graph) -> None:
        stats = await memory_admin.get_memory_stats(instance_key="rival1", _current_user=_tenant(RIVAL))

        # 行上实例是 rival1 且带适配器标识的位置：自己的工作区、对方工作区里的存量行、混用工作区、域
        assert stats.paragraph_count == 4
        assert stats.entity_count == 4
        assert stats.relation_count == 4
        assert stats.episode_count == 4
        assert stats.reinforcement_count_7d == 2

    async def test_partition_filter_narrows_the_counts(self, graph: Graph) -> None:
        domain_only = await memory_admin.get_memory_stats(partition="domain", _current_user=_platform())

        assert domain_only.paragraph_count == 2
        assert domain_only.entity_count == 2
        assert domain_only.relation_count == 2
        assert domain_only.reinforcement_count_7d == 2

        # 按工作区授权的范围里没有域记忆：再筛域分区就是空的
        nothing = await memory_admin.get_memory_stats(
            partition="domain",
            workspace_id=graph.world.workspaces["acme"],
            _current_user=_tenant(ACME),
        )
        assert set(nothing.model_dump().values()) == {0}

    async def test_unknown_partition_is_a_parameter_error(self, graph: Graph) -> None:
        with pytest.raises(ValidationError):
            await memory_admin.get_memory_stats(partition="everything", _current_user=_platform())


class TestEntityList:
    async def test_each_view_lists_exactly_its_rows(self, graph: Graph) -> None:
        for label, user, params, places in _views(graph.world):
            response = await memory_admin.list_entities(page_size=100, _current_user=user, **params)

            assert {item.id for item in response.items} == graph.entity_ids(places), label
            assert response.total == len(places), label
            assert {item.status for item in response.items} == {"active"}, label

    async def test_rows_carry_the_model_columns(self, graph: Graph) -> None:
        response = await memory_admin.list_entities(
            workspace_id=graph.world.workspaces["acme"],
            q="acme_ws_cc",
            _current_user=_tenant(ACME),
        )

        assert response.total == 1
        item = response.items[0]
        row = graph.entities["acme_ws_cc"]
        assert (item.id, item.workspace_id, item.adapter_key, item.instance_key) == (
            row.id,
            row.workspace_id,
            "",
            "acme1",
        )
        assert (item.name, item.canonical_name, item.entity_type) == ("Ent acme_ws_cc", "ent acme_ws_cc", "person")
        assert item.appearance_count == 1

    async def test_status_filter(self, graph: Graph) -> None:
        user = _tenant(ACME)
        workspace_id = graph.world.workspaces["acme"]
        gone = graph.extra["inactive_entity"].id

        inactive = await memory_admin.list_entities(status="inactive", workspace_id=workspace_id, _current_user=user)
        assert [(item.id, item.status) for item in inactive.items] == [(gone, "inactive")]

        everything = await memory_admin.list_entities(status="all", workspace_id=workspace_id, _current_user=user)
        assert {item.id for item in everything.items} == graph.entity_ids(ACME_BY_WORKSPACE) | {gone}

    async def test_keyword_matches_either_name_inside_the_scope_only(self, graph: Graph) -> None:
        # 关键词只是筛选：别人的实体名字写得再准，也筛不出范围外的行
        response = await memory_admin.list_entities(q="rival_ws_own", instance_key="acme1", _current_user=_tenant(ACME))
        assert response.total == 0

        platform = await memory_admin.list_entities(q="ENT RIVAL_WS", _current_user=_platform())
        assert {item.id for item in platform.items} == graph.entity_ids(frozenset({"rival_ws_own", "rival_ws_cc"}))

    async def test_paging_and_sorting(self, graph: Graph) -> None:
        response = await memory_admin.list_entities(
            sort="update_time",
            order="asc",
            page=2,
            page_size=4,
            _current_user=_platform(),
        )

        assert response.total == len(ALL_PLACES)
        assert len(response.items) == 4

    @pytest.mark.parametrize(
        "params",
        [{"status": "quarantined"}, {"sort": "blocked_round_hits"}, {"sort": "event_time"}, {"order": "sideways"}],
    )
    async def test_invalid_parameters_are_rejected(self, graph: Graph, params: dict[str, str]) -> None:
        with pytest.raises(ValidationError):
            await memory_admin.list_entities(_current_user=_platform(), **params)


class TestRelationList:
    async def test_each_view_lists_exactly_its_rows(self, graph: Graph) -> None:
        own_extras = {graph.extra["cross"].id, graph.extra["dangling"].id}
        for label, user, params, places in _views(graph.world):
            response = await memory_admin.list_relations(page_size=100, _current_user=user, **params)

            # cross 与 dangling 两条关系的行就在租户一自己的工作区、自己的实例上，三种看法都看得到
            assert {item.id for item in response.items} == graph.relation_ids(places) | own_extras, label
            assert response.total == len(places) + 2, label
            for item in response.items:
                assert item.status == "active", label
                assert 0 < item.effective_weight <= item.base_weight + 1e-9, label

    async def test_names_of_entities_the_tenant_cannot_see_are_blank(self, graph: Graph) -> None:
        cross = graph.extra["cross"]
        rival_entity = graph.entities["rival_ws_own"]

        async def cross_row(user: DBUser, **params: Any) -> Any:
            response = await memory_admin.list_relations(q="mentions", _current_user=user, **params)
            assert [item.id for item in response.items] == [cross.id]
            return response.items[0]

        for params in ({"instance_key": "acme1"}, {"workspace_id": graph.world.workspaces["acme"]}):
            item = await cross_row(_tenant(ACME), **params)
            # 编号是关系行自己的列，照给；名字是别的行上的，看不见就是空串
            assert (item.subject_entity_id, item.subject_name) == (cross.subject_entity_id, "ent acme_ws_own")
            assert (item.object_entity_id, item.object_name) == (rival_entity.id, "")

        platform = await cross_row(_platform())
        assert (platform.subject_name, platform.object_name) == ("ent acme_ws_own", "ent rival_ws_own")

    async def test_a_missing_entity_gives_a_blank_name_for_everyone(self, graph: Graph) -> None:
        response = await memory_admin.list_relations(q="lost", _current_user=_platform())

        assert [(item.subject_name, item.object_entity_id, item.object_name) for item in response.items] == [
            ("ent acme_ws_own", MISSING_ITEM, ""),
        ]

    async def test_every_name_in_a_tenant_page_belongs_to_a_row_the_tenant_may_open(self, graph: Graph) -> None:
        """整页兜一遍：租户拿到的每个非空名字，都能对上一个它按编号打得开的实体"""
        user = _tenant(ACME)
        for params in ({"instance_key": "acme1"}, {"workspace_id": graph.world.workspaces["acme"]}):
            response = await memory_admin.list_relations(page_size=100, _current_user=user, **params)
            for item in response.items:
                for entity_id, name in (
                    (item.subject_entity_id, item.subject_name),
                    (item.object_entity_id, item.object_name),
                ):
                    if not name:
                        continue
                    detail = await memory_admin.get_memory_item(
                        memory_type="entity",
                        item_id=entity_id,
                        _current_user=user,
                    )
                    assert detail.model_dump()["canonical_name"] == name

    async def test_status_filter(self, graph: Graph) -> None:
        gone = graph.extra["inactive_relation"].id
        response = await memory_admin.list_relations(
            status="inactive",
            instance_key="acme1",
            _current_user=_tenant(ACME),
        )

        assert [(item.id, item.status) for item in response.items] == [(gone, "inactive")]

    async def test_a_zero_half_life_does_not_break_the_page(self, graph: Graph) -> None:
        broken = await _relation(
            graph.world,
            "acme_ws_own",
            graph.entities["acme_ws_own"].id,
            graph.entities["acme_ws_own"].id,
            predicate="broken",
            half_life_seconds=0,
        )

        response = await memory_admin.list_relations(q="broken", _current_user=_platform())
        assert [(item.id, item.effective_weight) for item in response.items] == [(broken.id, 0.0)]

        detail = await memory_admin.get_memory_item(memory_type="relation", item_id=broken.id, _current_user=_platform())
        assert "effective_weight" not in detail.model_dump()

    @pytest.mark.parametrize(
        "params",
        [{"status": "deleted"}, {"sort": "blocked_round_hits"}, {"sort": "event_time"}, {"order": "sideways"}],
    )
    async def test_invalid_parameters_are_rejected(self, graph: Graph, params: dict[str, str]) -> None:
        with pytest.raises(ValidationError):
            await memory_admin.list_relations(_current_user=_platform(), **params)


class TestDetailExtras:
    async def test_paragraph_and_relation_carry_the_effective_weight(self, graph: Graph) -> None:
        paragraph = await memory_admin.get_memory_item(
            memory_type="paragraph",
            item_id=graph.world.rows["acme_ws_own"].id,
            _current_user=_tenant(ACME),
        )
        relation = await memory_admin.get_memory_item(
            memory_type="relation",
            item_id=graph.relations["acme_ws_own"].id,
            _current_user=_tenant(ACME),
        )

        # 段落的事件时间在很久以前，衰减到 0 也是正常结果；刚建的关系几乎没有衰减
        for detail, lowest in ((paragraph, 0.0), (relation, 0.9)):
            data = detail.model_dump()
            assert isinstance(data["effective_weight"], float)
            assert lowest <= data["effective_weight"] <= data["base_weight"] + 1e-9

    async def test_relation_names_follow_the_viewer(self, graph: Graph) -> None:
        cross = graph.extra["cross"]

        tenant = (
            await memory_admin.get_memory_item(memory_type="relation", item_id=cross.id, _current_user=_tenant(ACME))
        ).model_dump()
        assert (tenant["subject_name"], tenant["object_name"]) == ("ent acme_ws_own", "")
        assert tenant["object_entity_id"] == graph.entities["rival_ws_own"].id

        platform = (
            await memory_admin.get_memory_item(memory_type="relation", item_id=cross.id, _current_user=_platform())
        ).model_dump()
        assert (platform["subject_name"], platform["object_name"]) == ("ent acme_ws_own", "ent rival_ws_own")

        dangling = (
            await memory_admin.get_memory_item(
                memory_type="relation",
                item_id=graph.extra["dangling"].id,
                _current_user=_platform(),
            )
        ).model_dump()
        assert (dangling["subject_name"], dangling["object_name"]) == ("ent acme_ws_own", "")

    async def test_episode_lists_only_members_the_viewer_may_see(self, graph: Graph) -> None:
        world = graph.world
        own, own_cc, foreign = (world.rows[name] for name in ("acme_ws_own", "acme_ws_cc", "rival_ws_own"))
        await DBMemParagraph.filter(id=own_cc.id).update(event_time=BASE_TIME - timedelta(days=1))
        episode = await _episode(
            world,
            "acme_ws_own",
            "成员混在一起的事件",
            paragraph_ids=[own.id, foreign.id, own_cc.id, MISSING_ITEM, "x", None],
            participant_entity_ids=[
                graph.entities["acme_ws_own"].id,
                graph.entities["rival_ws_own"].id,
                MISSING_ITEM,
            ],
        )

        tenant = (
            await memory_admin.get_memory_item(memory_type="episode", item_id=episode.id, _current_user=_tenant(ACME))
        ).model_dump()
        assert tenant["participant_entities"] == [
            {"id": graph.entities["acme_ws_own"].id, "name": "ent acme_ws_own", "entity_type": "person"},
        ]
        # 按事件时间排；没有适配器标识的那段在租户自己的工作区里，看得见
        assert [
            (item["id"], item["summary"], item["cognitive_type"], item["event_time"][:10])
            for item in tenant["paragraphs"]
        ] == [
            (own_cc.id, "acme_ws_cc", "semantic", "2025-12-31"),
            (own.id, "acme_ws_own", "semantic", "2026-01-01"),
        ]
        assert {key for item in tenant["paragraphs"] for key in item} == {
            "id",
            "summary",
            "cognitive_type",
            "event_time",
        }

        platform = (
            await memory_admin.get_memory_item(memory_type="episode", item_id=episode.id, _current_user=_platform())
        ).model_dump()
        assert [item["id"] for item in platform["participant_entities"]] == [
            graph.entities["acme_ws_own"].id,
            graph.entities["rival_ws_own"].id,
        ]
        assert [item["id"] for item in platform["paragraphs"]] == [own_cc.id, own.id, foreign.id]

    async def test_episode_without_members_gets_two_empty_lists(self, graph: Graph) -> None:
        detail = (
            await memory_admin.get_memory_item(
                memory_type="episode",
                item_id=graph.episodes["acme_ws_own"].id,
                _current_user=_tenant(ACME),
            )
        ).model_dump()

        assert detail["participant_entities"] == []
        assert detail["paragraphs"] == []

    async def test_member_limit_counts_visible_rows(self, graph: Graph) -> None:
        world = graph.world
        hidden = [
            await _paragraph(world, "rival_ws_own", f"hidden {index}", event_time=BASE_TIME + timedelta(minutes=index))
            for index in range(10)
        ]
        visible = [
            await _paragraph(
                world,
                "acme_ws_own",
                f"visible {index}",
                event_time=BASE_TIME + timedelta(hours=1, minutes=index),
            )
            for index in range(55)
        ]
        episode = await _episode(
            world,
            "acme_ws_own",
            "成员很多的事件",
            paragraph_ids=[row.id for row in visible + hidden],
        )

        tenant = (
            await memory_admin.get_memory_item(memory_type="episode", item_id=episode.id, _current_user=_tenant(ACME))
        ).model_dump()
        # 排在最前面的十段租户看不见：它们不占名额
        assert [item["id"] for item in tenant["paragraphs"]] == [row.id for row in visible[:50]]

        platform = (
            await memory_admin.get_memory_item(memory_type="episode", item_id=episode.id, _current_user=_platform())
        ).model_dump()
        assert [item["id"] for item in platform["paragraphs"]] == [row.id for row in hidden + visible[:40]]

    async def test_tenant_still_cannot_open_rows_outside_its_scope(self, graph: Graph) -> None:
        user = _tenant(ACME)
        for memory_type, row in (
            ("entity", graph.entities["rival_ws_own"]),
            ("relation", graph.relations["rival_ws_cc"]),
            ("episode", graph.episodes["shared_cc"]),
        ):
            with pytest.raises(NotFoundError):
                await memory_admin.get_memory_item(memory_type=memory_type, item_id=row.id, _current_user=user)


class TestSortByEventTime:
    async def test_paragraphs_can_be_sorted_by_event_time(self, world: World) -> None:
        order = ["acme_ws_foreign", "acme_ws_own", "acme_ws_cc"]
        for offset, name in enumerate(order):
            await DBMemParagraph.filter(id=world.rows[name].id).update(event_time=BASE_TIME + timedelta(days=offset))
        expected = [world.rows[name].id for name in order]

        async def listed(direction: str) -> list[int]:
            response = await memory_admin.list_paragraphs(
                sort="event_time",
                order=direction,
                workspace_id=world.workspaces["acme"],
                _current_user=_tenant(ACME),
            )
            return [item.id for item in response.items]

        assert await listed("asc") == expected
        assert await listed("desc") == expected[::-1]

    async def test_episodes_have_no_event_time_to_sort_by(self, world: World) -> None:
        with pytest.raises(ValidationError):
            await memory_admin.list_episodes(sort="event_time", _current_user=_platform())

    async def test_unknown_sort_is_still_rejected(self, world: World) -> None:
        with pytest.raises(ValidationError):
            await memory_admin.list_paragraphs(sort="content", _current_user=_platform())


async def _traced_paragraph(world: World) -> DBMemParagraph:
    """一段带来源锚点的段落，锚点消息的正文超过 200 字"""
    chat_key = f"{ADAPTER}-acme1-group_acme_acme1"
    await DBChatMessage.create(
        sender_id="1001",
        sender_name="someone",
        sender_nickname="someone",
        is_tome=0,
        is_recalled=False,
        adapter_key=ADAPTER,
        instance_key="acme1",
        message_id="anchor-1",
        chat_key=chat_key,
        chat_type="group",
        platform_userid="1001",
        content_text=LONG_TEXT,
        content_data="{}",
        raw_cq_code="",
        ext_data="",
        send_timestamp=1_700_000,
    )
    return await _paragraph(world, "acme_ws_own", "traced", origin_chat_key=chat_key, anchor_msg_id="anchor-1")


class TestTraceGivesTheWholeMessage:
    async def test_admin_trace_is_not_cut_at_200(self, world: World) -> None:
        paragraph = await _traced_paragraph(world)
        assert len(LONG_TEXT) > 200

        for user in (_platform(), _tenant(ACME)):
            trace = await memory_admin.trace_memory_item(item_id=paragraph.id, _current_user=user)
            assert [message.content_preview for message in trace.messages] == [LONG_TEXT]

        with pytest.raises(NotFoundError):
            await memory_admin.trace_memory_item(item_id=paragraph.id, _current_user=_tenant(RIVAL))

    async def test_the_shared_function_still_defaults_to_200(self, world: World) -> None:
        paragraph = await _traced_paragraph(world)
        scope = MemoryScope.unrestricted()

        default = await trace_workspace_memory_origin(
            paragraph.workspace_id,
            MemoryObjectType.PARAGRAPH,
            paragraph.id,
            scope=scope,
        )
        assert [message.content_preview for message in default.messages] == [LONG_TEXT[:200]]

        parameter: Optional[inspect.Parameter] = inspect.signature(trace_workspace_memory_origin).parameters.get(
            "preview_chars",
        )
        assert parameter is not None
        assert parameter.default == 200
        assert parameter.kind is inspect.Parameter.KEYWORD_ONLY

        shorter = await trace_workspace_memory_origin(
            paragraph.workspace_id,
            MemoryObjectType.PARAGRAPH,
            paragraph.id,
            scope=scope,
            preview_chars=30,
        )
        assert [message.content_preview for message in shorter.messages] == [LONG_TEXT[:30]]

    async def test_the_length_follows_a_relation_to_its_paragraph(self, world: World) -> None:
        paragraph = await _traced_paragraph(world)
        relation = await _relation(world, "acme_ws_own", 1, 1, paragraph_id=paragraph.id)
        scope = MemoryScope.unrestricted()

        default = await trace_workspace_memory_origin(
            relation.workspace_id,
            MemoryObjectType.RELATION,
            relation.id,
            scope=scope,
        )
        whole = await trace_workspace_memory_origin(
            relation.workspace_id,
            MemoryObjectType.RELATION,
            relation.id,
            scope=scope,
            preview_chars=None,
        )

        assert [message.content_preview for message in default.messages] == [LONG_TEXT[:200]]
        assert [message.content_preview for message in whole.messages] == [LONG_TEXT]
