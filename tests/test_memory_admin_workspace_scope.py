"""记忆管理接口的工作区范围：合并后租户看得到的，正好是合并前两个页面之一看得到的

合并前有两套判据：

- 工作区记忆页按「整个工作区归谁」判（`assert_workspace_accessible`）；
- 「记忆」页按「这一行的实例对归谁」判（`admin_row_visible`）。

合并后的规则是两者的并集。这里造出两种判据会给出相反结论的每一种行，对每个身份逐行断言：
能不能看到 = 两个旧判据之一放行。除了用旧判据当参照，还把租户应当看到的那几行**逐个写死**——
只拿旧函数当参照的话，实现与参照一起错了也看不出来。
"""

from __future__ import annotations

import inspect
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, AsyncIterator, Optional

import pytest
from tortoise import Tortoise

from nekro_agent.core.config import config
from nekro_agent.models.db_adapter_instance import DBAdapterInstance
from nekro_agent.models.db_chat_channel import DBChatChannel
from nekro_agent.models.db_mem_paragraph import CognitiveType, DBMemParagraph, KnowledgeType, OriginKind
from nekro_agent.models.db_user import DBUser
from nekro_agent.models.db_workspace import DBWorkspace
from nekro_agent.routers import memory_admin
from nekro_agent.schemas.errors import NotFoundError, ValidationError
from nekro_agent.schemas.memory_admin import (
    BulkParagraphsRequest,
    BulkSelection,
    MemoryItemActionRequest,
    ParagraphFilterSelection,
)
from nekro_agent.schemas.tenant import TenantRole
from nekro_agent.services.memory.instance_scope import (
    AdminFilter,
    AdminMemoryScope,
    admin_row_visible,
)
from nekro_agent.services.memory.scope_condition import MemTable
from nekro_agent.services.user.role import Role
from nekro_agent.services.workspace.tenant_scope import assert_workspace_accessible

ADAPTER = "onebot_v11"
ACME = 1
RIVAL = 2
MISSING_WORKSPACE = 9999
MISSING_ITEM = 999_999


def _platform() -> DBUser:
    return DBUser(
        id=1,
        username="platform",
        password="",
        adapter_key="webui",
        platform_userid="0",
        perm_level=Role.Super,
        tenant_id=None,
        tenant_role=TenantRole.PLATFORM_OWNER.value,
    )


def _tenant(tenant_id: int) -> DBUser:
    return DBUser(
        id=20 + tenant_id,
        username=f"tenant-{tenant_id}",
        password="",
        adapter_key="webui",
        platform_userid="0",
        perm_level=Role.Admin,
        tenant_id=tenant_id,
        tenant_role=TenantRole.TENANT_ADMIN.value,
    )


@dataclass
class World:
    workspaces: dict[str, int]
    rows: dict[str, DBMemParagraph]

    def ids(self, *names: str) -> set[int]:
        return {self.rows[name].id for name in names}


# 行名 → (工作区名或空串表示域记忆, 行上的适配器标识, 行上的实例标识)
ROW_LAYOUT: dict[str, tuple[str, str, str]] = {
    # 租户一自己的工作区
    "acme_ws_own": ("acme", ADAPTER, "acme1"),
    "acme_ws_cc": ("acme", "", "acme1"),  # 委托结论：没有适配器标识
    "acme_ws_foreign": ("acme", ADAPTER, "rival1"),  # 工作区换绑前留下的、行上实例是别人的存量行
    # 租户二自己的工作区
    "rival_ws_own": ("rival", ADAPTER, "rival1"),
    "rival_ws_cc": ("rival", "", "rival1"),
    # 两个租户的频道绑在同一个工作区
    "shared_acme": ("shared", ADAPTER, "acme1"),
    "shared_rival": ("shared", ADAPTER, "rival1"),
    "shared_cc": ("shared", "", ""),
    # 没绑任何频道的工作区：只属于平台方
    "platform_ws": ("platform", ADAPTER, "plat1"),
    # 域记忆：不属于任何工作区
    "domain_acme": ("", ADAPTER, "acme1"),
    "domain_rival": ("", ADAPTER, "rival1"),
}

# 写死的期望：每个租户看得到哪些行。
EXPECTED_VISIBLE: dict[int, frozenset[str]] = {
    ACME: frozenset({"acme_ws_own", "acme_ws_cc", "acme_ws_foreign", "shared_acme", "domain_acme"}),
    RIVAL: frozenset({"rival_ws_own", "rival_ws_cc", "acme_ws_foreign", "shared_rival", "domain_rival"}),
}


@pytest.fixture
async def world(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[World]:
    monkeypatch.setattr(config, "MEMORY_ENABLE_SYSTEM", True)
    monkeypatch.setattr(config, "MEMORY_DOMAIN_SCOPE_ENABLED", True)
    monkeypatch.setattr(config, "MEMORY_INSTANCE_SHARING_GROUPS", {})

    await Tortoise.init(db_url="sqlite://:memory:", modules={"models": ["nekro_agent.models"]})
    await Tortoise.generate_schemas()
    try:
        for instance_key, tenant_id in (("acme1", ACME), ("rival1", RIVAL), ("plat1", None)):
            await DBAdapterInstance.create(
                adapter_key=ADAPTER,
                instance_key=instance_key,
                display_name=instance_key,
                tenant_id=tenant_id,
                provider_account_id=f"bot_{instance_key}",
            )
        workspaces: dict[str, int] = {}
        bindings = {"acme": ["acme1"], "rival": ["rival1"], "shared": ["acme1", "rival1"], "platform": []}
        for name, instance_keys in bindings.items():
            workspace = await DBWorkspace.create(name=f"ws-{name}", description=name)
            workspaces[name] = workspace.id
            for instance_key in instance_keys:
                channel_id = f"group_{name}_{instance_key}"
                await DBChatChannel.create(
                    adapter_key=ADAPTER,
                    instance_key=instance_key,
                    channel_id=channel_id,
                    chat_key=f"{ADAPTER}-{instance_key}-{channel_id}",
                    channel_name=channel_id,
                    channel_type="group",
                    data="{}",
                    workspace_id=workspace.id,
                )
        rows: dict[str, DBMemParagraph] = {}
        for name, (workspace_name, adapter_key, instance_key) in ROW_LAYOUT.items():
            rows[name] = await DBMemParagraph.create(
                workspace_id=workspaces[workspace_name] if workspace_name else 0,
                adapter_key=adapter_key,
                instance_key=instance_key,
                preset_id=0,
                origin_chat_key=None,
                origin_chat_type="group",
                memory_source="cc" if not adapter_key else "na",
                cognitive_type=CognitiveType.SEMANTIC,
                knowledge_type=KnowledgeType.FACT,
                content=f"{name} 的正文",
                summary=name,
                origin_kind=OriginKind.CONSOLIDATION,
                event_time=datetime(2026, 1, 1, tzinfo=timezone.utc),
            )
        yield World(workspaces=workspaces, rows=rows)
    finally:
        await Tortoise.close_connections()


async def _old_workspace_page_allows(user: DBUser, row: DBMemParagraph) -> bool:
    """合并前工作区记忆页的判据：行属于某个工作区，且那个工作区对当前身份可访问"""
    if row.workspace_id <= 0:
        return False
    try:
        await assert_workspace_accessible(user, row.workspace_id)
    except NotFoundError:
        return False
    return True


async def _old_memory_page_allows(user: DBUser, row: DBMemParagraph) -> bool:
    """合并前「记忆」页的判据：行上的实例对归当前身份"""
    return await admin_row_visible(user, row.adapter_key, row.instance_key)


async def _list_ids(user: DBUser, **params: Any) -> set[int]:
    response = await memory_admin.list_paragraphs(page_size=100, _current_user=user, **params)
    return {item.id for item in response.items}


async def _can_open(user: DBUser, row: DBMemParagraph) -> bool:
    try:
        await memory_admin.get_memory_item(memory_type="paragraph", item_id=row.id, _current_user=user)
    except NotFoundError:
        return False
    return True


class TestSingleItemVisibilityIsTheUnionOfTheTwoOldRules:
    @pytest.mark.parametrize("tenant_id", [ACME, RIVAL])
    async def test_tenant_sees_exactly_the_expected_rows(self, world: World, tenant_id: int) -> None:
        user = _tenant(tenant_id)
        for name, row in world.rows.items():
            expected = name in EXPECTED_VISIBLE[tenant_id]
            old_rules = await _old_workspace_page_allows(user, row) or await _old_memory_page_allows(user, row)
            assert old_rules is expected, f"{name}: 写死的期望与旧判据对不上，先核对用例本身"
            assert await _can_open(user, row) is expected, name

    async def test_platform_sees_every_row(self, world: World) -> None:
        user = _platform()
        for name, row in world.rows.items():
            assert await _can_open(user, row), name

    async def test_invisible_and_missing_are_indistinguishable(self, world: World) -> None:
        user = _tenant(ACME)
        with pytest.raises(NotFoundError) as missing:
            await memory_admin.get_memory_item(memory_type="paragraph", item_id=MISSING_ITEM, _current_user=user)
        for name in ("rival_ws_own", "rival_ws_cc", "shared_rival", "shared_cc", "platform_ws", "domain_rival"):
            with pytest.raises(NotFoundError) as hidden:
                await memory_admin.get_memory_item(
                    memory_type="paragraph",
                    item_id=world.rows[name].id,
                    _current_user=user,
                )
            assert str(hidden.value) == str(missing.value), name
            assert hidden.value.__dict__ == missing.value.__dict__, name

    async def test_writes_follow_the_same_rule(self, world: World) -> None:
        user = _tenant(ACME)
        allowed = world.rows["acme_ws_cc"]
        await memory_admin.act_on_memory_item(
            memory_type="paragraph",
            item_id=allowed.id,
            body=MemoryItemActionRequest(action="freeze"),
            _current_user=user,
        )
        await allowed.refresh_from_db()
        assert allowed.is_frozen is True

        for name in ("rival_ws_cc", "shared_rival", "shared_cc", "platform_ws"):
            denied = world.rows[name]
            with pytest.raises(NotFoundError):
                await memory_admin.act_on_memory_item(
                    memory_type="paragraph",
                    item_id=denied.id,
                    body=MemoryItemActionRequest(action="freeze"),
                    _current_user=user,
                )
            with pytest.raises(NotFoundError):
                await memory_admin.delete_memory_item(
                    memory_type="paragraph",
                    item_id=denied.id,
                    hard=False,
                    _current_user=user,
                )
            await denied.refresh_from_db()
            assert denied.is_frozen is False, name
            assert denied.is_inactive is False, name


class TestWorkspaceScope:
    """不带实例、只带工作区：按工作区授权"""

    async def test_tenant_sees_every_row_of_a_workspace_it_owns(self, world: World) -> None:
        ids = await _list_ids(_tenant(ACME), workspace_id=world.workspaces["acme"])

        assert ids == world.ids("acme_ws_own", "acme_ws_cc", "acme_ws_foreign")

    @pytest.mark.parametrize("workspace_name", ["rival", "shared", "platform"])
    async def test_tenant_gets_the_same_404_for_workspaces_it_may_not_see(
        self,
        world: World,
        workspace_name: str,
    ) -> None:
        user = _tenant(ACME)
        with pytest.raises(NotFoundError) as missing:
            await _list_ids(user, workspace_id=MISSING_WORKSPACE)
        with pytest.raises(NotFoundError) as hidden:
            await _list_ids(user, workspace_id=world.workspaces[workspace_name])

        # 文案里带着工作区编号，所以比较的是「同一种错误、同一句话的形状」
        assert type(hidden.value) is type(missing.value)
        assert str(hidden.value).replace(str(world.workspaces[workspace_name]), "N") == str(missing.value).replace(
            str(MISSING_WORKSPACE),
            "N",
        )

    async def test_platform_sees_every_row_of_any_workspace(self, world: World) -> None:
        user = _platform()
        assert await _list_ids(user, workspace_id=world.workspaces["shared"]) == world.ids(
            "shared_acme",
            "shared_rival",
            "shared_cc",
        )
        assert await _list_ids(user, workspace_id=world.workspaces["platform"]) == world.ids("platform_ws")

    async def test_domain_rows_never_appear_in_a_workspace_scope(self, world: World) -> None:
        for name in ("acme", "rival", "shared", "platform"):
            ids = await _list_ids(_platform(), workspace_id=world.workspaces[name])
            assert not ids & world.ids("domain_acme", "domain_rival"), name

    @pytest.mark.parametrize("workspace_id", [0, -1])
    async def test_non_positive_workspace_is_a_parameter_error(self, world: World, workspace_id: int) -> None:
        for user in (_platform(), _tenant(ACME)):
            with pytest.raises(ValidationError):
                await _list_ids(user, workspace_id=workspace_id)

    async def test_workspace_scope_cannot_be_combined_with_an_instance_group(self, world: World) -> None:
        with pytest.raises(ValidationError):
            await _list_ids(_platform(), workspace_id=world.workspaces["acme"], group_id=1)

    async def test_tenant_without_instance_or_workspace_is_still_refused(self, world: World) -> None:
        with pytest.raises(ValidationError):
            await _list_ids(_tenant(ACME))

    async def test_other_scoped_endpoints_accept_the_workspace_scope(self, world: World) -> None:
        user = _tenant(ACME)
        workspace_id = world.workspaces["acme"]
        expected = world.ids("acme_ws_own", "acme_ws_cc", "acme_ws_foreign")

        graph = await memory_admin.get_memory_graph(workspace_id=workspace_id, _current_user=user)
        paragraph_nodes = {node.ref_id for node in graph.nodes if node.memory_type == "paragraph"}
        assert paragraph_nodes == expected

        options = await memory_admin.get_scope_options(workspace_id=workspace_id, _current_user=user)
        assert [item.chat_key for item in options.channels] == [f"{ADAPTER}-acme1-group_acme_acme1"]

        quarantine = await memory_admin.list_quarantine(workspace_id=workspace_id, _current_user=user)
        assert quarantine.total == 0
        episodes = await memory_admin.list_episodes(workspace_id=workspace_id, _current_user=user)
        assert episodes.total == 0

    async def test_bulk_by_filter_stays_inside_the_workspace(self, world: World) -> None:
        user = _tenant(ACME)
        result = await memory_admin.bulk_paragraphs(
            body=BulkParagraphsRequest(
                selection=BulkSelection(filter=ParagraphFilterSelection()),
                action="freeze",
                dry_run=True,
            ),
            workspace_id=world.workspaces["acme"],
            _current_user=user,
        )

        assert result.matched == 3

    async def test_bulk_by_ids_ignores_ids_outside_the_workspace(self, world: World) -> None:
        user = _tenant(ACME)
        outside = world.rows["rival_ws_own"]
        await memory_admin.bulk_paragraphs(
            body=BulkParagraphsRequest(
                selection=BulkSelection(ids=[world.rows["acme_ws_cc"].id, outside.id, world.rows["domain_acme"].id]),
                action="freeze",
                expected_count=1,
            ),
            workspace_id=world.workspaces["acme"],
            _current_user=user,
        )

        await outside.refresh_from_db()
        assert outside.is_frozen is False
        domain_row = world.rows["domain_acme"]
        await domain_row.refresh_from_db()
        assert domain_row.is_frozen is False
        inside = world.rows["acme_ws_cc"]
        await inside.refresh_from_db()
        assert inside.is_frozen is True


class TestInstanceScopeWithWorkspaceFilter:
    """带实例又带工作区：授权仍只来自实例，工作区只是多一个条件"""

    async def test_only_rows_of_the_instance_inside_that_workspace(self, world: World) -> None:
        user = _tenant(ACME)

        assert await _list_ids(user, instance_key="acme1", workspace_id=world.workspaces["acme"]) == world.ids(
            "acme_ws_own",
        )
        # 混用工作区里属于自己实例的行：实例范围本来就看得到，按工作区筛一下不该变成 404
        assert await _list_ids(user, instance_key="acme1", workspace_id=world.workspaces["shared"]) == world.ids(
            "shared_acme",
        )
        # 别人的工作区：筛出来是空的，不泄露它存不存在
        assert await _list_ids(user, instance_key="acme1", workspace_id=world.workspaces["rival"]) == set()
        assert await _list_ids(user, instance_key="acme1", workspace_id=MISSING_WORKSPACE) == set()

    async def test_without_the_workspace_parameter_nothing_changes(self, world: World) -> None:
        assert await _list_ids(_tenant(ACME), instance_key="acme1") == world.ids(
            "acme_ws_own",
            "shared_acme",
            "domain_acme",
        )
        assert await _list_ids(_platform()) == {row.id for row in world.rows.values()}


class TestScopeTypeGuards:
    def test_workspace_scope_needs_a_positive_id(self) -> None:
        for bad in (0, -3):
            with pytest.raises(ValueError):
                AdminMemoryScope.for_workspace(bad)
            with pytest.raises(ValueError):
                AdminMemoryScope.for_pairs([(ADAPTER, "acme1")]).within_workspace(bad)

    def test_workspace_scope_is_never_the_unrestricted_scope(self) -> None:
        scope = AdminMemoryScope.for_workspace(7)

        assert scope.unrestricted is False
        assert AdminMemoryScope.platform_all().unrestricted is True
        # 它回答不了「这个实例归不归我」：当实例授权用时一律拒绝
        assert scope.contains_pair(ADAPTER, "acme1") is False
        assert AdminMemoryScope.platform_all().contains_pair(ADAPTER, "acme1") is True

    def test_within_workspace_keeps_the_instance_restriction(self) -> None:
        scope = AdminMemoryScope.for_pairs([(ADAPTER, "acme1")]).within_workspace(7)

        assert scope.pairs == ((ADAPTER, "acme1"),)
        assert scope.workspace_id == 7
        assert scope.contains_pair(ADAPTER, "rival1") is False

    @pytest.mark.parametrize("table", [MemTable.SUMMARY, MemTable.SUMMARY_STATE, MemTable.PROMPT_ROUND, MemTable.WB_BOOK])
    def test_tables_without_a_workspace_column_refuse_the_workspace_scope(self, table: MemTable) -> None:
        with pytest.raises(ValueError):
            AdminMemoryScope.for_workspace(7).condition(table, AdminFilter())

    def test_channel_scoped_endpoints_take_no_workspace_parameter(self) -> None:
        """摘要与提示词明细按频道归属，没有工作区这一维：接口上就不该出现这个参数"""
        for endpoint in (memory_admin.list_summaries, memory_admin.list_prompt_rounds):
            assert "workspace_id" not in inspect.signature(endpoint).parameters

    def test_every_other_scoped_endpoint_takes_the_workspace_parameter(self) -> None:
        for endpoint in (
            memory_admin.get_memory_graph,
            memory_admin.get_scope_options,
            memory_admin.list_paragraphs,
            memory_admin.list_memory_persons,
            memory_admin.list_memory_topics,
            memory_admin.list_episodes,
            memory_admin.list_quarantine,
            memory_admin.bulk_paragraphs,
        ):
            parameter: Optional[inspect.Parameter] = inspect.signature(endpoint).parameters.get("workspace_id")
            assert parameter is not None, endpoint.__name__
            assert parameter.default is None, endpoint.__name__
