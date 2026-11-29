"""整库维护（`/memory/maintenance/*`）：清空、清理低价值、重建、手动聚合

这一组从工作区路由搬到了记忆管理路由，行为不变。这里钉四件事：

1. 清空只删这一个工作区的东西：别的工作区、域记忆（`workspace_id = 0`）一行不动；
2. 「清空一个工作区的记忆」只有一份实现（清空接口、删除工作区、重建前清空都走它），并且
   这一份绝不接受 0 或负数——0 是域记忆，所有实例聊天里沉淀的那一大片；
3. 每个端点先过工作区归属，租户够不到别人的、混用的、平台方的工作区，响应与不存在相同；
4. 清理、重建按原来的参数调用服务层（手动清理记手动的动作名，重建记是谁发起的）。
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from nekro_agent.core.config import config
from nekro_agent.models.db_mem_entity import DBMemEntity
from nekro_agent.models.db_mem_episode import DBMemEpisode
from nekro_agent.models.db_mem_paragraph import DBMemParagraph
from nekro_agent.models.db_mem_paragraph_person import DBMemParagraphPerson
from nekro_agent.models.db_mem_reinforcement_log import DBMemReinforcementLog
from nekro_agent.models.db_mem_relation import DBMemRelation
from nekro_agent.routers import memory_admin
from nekro_agent.schemas.errors import NotFoundError, ValidationError
from nekro_agent.services.memory import maintenance as maintenance_module
from nekro_agent.services.memory import rebuild as rebuild_module
from nekro_agent.services.memory.retention import MANUAL_PRUNE_ACTION
from tests.test_memory_admin_workspace_scope import (  # noqa: F401 - `world` 是固件，按名字注入
    ACME,
    ADAPTER,
    MISSING_WORKSPACE,
    World,
    _platform,
    _tenant,
    world,
)

MAINTENANCE_ENDPOINTS = (
    memory_admin.reset_workspace_memory,
    memory_admin.prune_workspace_memory,
    memory_admin.rebuild_workspace_memory,
    memory_admin.cancel_workspace_memory_rebuild_request,
    memory_admin.get_workspace_memory_rebuild_progress,
    memory_admin.aggregate_workspace_episodes_now,
)


class _VectorRecorder:
    def __init__(self) -> None:
        self.cleared: list[int] = []

    async def delete_by_workspace(self, workspace_id: int) -> bool:
        self.cleared.append(workspace_id)
        return True


@pytest.fixture
def vectors(monkeypatch: pytest.MonkeyPatch) -> _VectorRecorder:
    recorder = _VectorRecorder()
    monkeypatch.setattr(maintenance_module, "memory_qdrant_manager", recorder)
    return recorder


async def _furnish(workspace_id: int, paragraph: DBMemParagraph) -> None:
    """给一个工作区补上另外四张表的行，以及段落上的人"""
    entity = await DBMemEntity.create(
        workspace_id=workspace_id,
        adapter_key=ADAPTER,
        instance_key="acme1",
        entity_type="person",
        name=f"实体-{workspace_id}",
        canonical_name=f"实体-{workspace_id}",
    )
    await DBMemRelation.create(
        workspace_id=workspace_id,
        adapter_key=ADAPTER,
        instance_key="acme1",
        subject_entity_id=entity.id,
        predicate="认识",
        object_entity_id=entity.id,
        memory_source="na",
        cognitive_type="semantic",
        paragraph_id=paragraph.id,
    )
    await DBMemEpisode.create(
        workspace_id=workspace_id,
        adapter_key=ADAPTER,
        instance_key="acme1",
        origin_chat_key="",
        title=f"事件-{workspace_id}",
        narrative_summary="经过",
    )
    await DBMemReinforcementLog.create(
        workspace_id=workspace_id,
        target_type="paragraph",
        target_id=paragraph.id,
        trigger_source="manual",
    )
    await DBMemParagraphPerson.create(paragraph_id=paragraph.id, account=f"u_{workspace_id}")


async def _counts(workspace_id: int) -> tuple[int, int, int, int, int]:
    return (
        await DBMemParagraph.filter(workspace_id=workspace_id).count(),
        await DBMemEntity.filter(workspace_id=workspace_id).count(),
        await DBMemRelation.filter(workspace_id=workspace_id).count(),
        await DBMemEpisode.filter(workspace_id=workspace_id).count(),
        await DBMemReinforcementLog.filter(workspace_id=workspace_id).count(),
    )


class TestReset:
    async def test_only_this_workspace_is_cleared(self, world: World, vectors: _VectorRecorder) -> None:  # noqa: F811
        acme = world.workspaces["acme"]
        rival = world.workspaces["rival"]
        await _furnish(acme, world.rows["acme_ws_own"])
        await _furnish(rival, world.rows["rival_ws_own"])
        await _furnish(0, world.rows["domain_acme"])
        acme_people = [world.rows[name].id for name in ("acme_ws_own", "acme_ws_cc", "acme_ws_foreign")]

        response = await memory_admin.reset_workspace_memory(workspace_id=acme, _current_user=_tenant(ACME))

        assert response.ok is True
        assert "3 条" in response.message
        assert await _counts(acme) == (0, 0, 0, 0, 0)
        assert await DBMemParagraphPerson.filter(paragraph_id__in=acme_people).count() == 0
        assert vectors.cleared == [acme]
        # 别的工作区与域记忆一行不动
        assert await _counts(rival) == (2, 1, 1, 1, 1)
        assert await _counts(0) == (2, 1, 1, 1, 1)
        assert await DBMemParagraphPerson.filter(paragraph_id=world.rows["rival_ws_own"].id).count() == 1
        assert await DBMemParagraphPerson.filter(paragraph_id=world.rows["domain_acme"].id).count() == 1

    @pytest.mark.parametrize("workspace_id", [0, -1])
    async def test_the_endpoint_refuses_anything_but_a_positive_workspace(
        self,
        world: World,  # noqa: F811
        vectors: _VectorRecorder,
        workspace_id: int,
    ) -> None:
        with pytest.raises(ValidationError):
            await memory_admin.reset_workspace_memory(workspace_id=workspace_id, _current_user=_platform())

        assert vectors.cleared == []
        assert await DBMemParagraph.all().count() == len(world.rows)

    @pytest.mark.parametrize("workspace_id", [0, -1, True, "1"])
    async def test_the_one_implementation_never_touches_domain_memory(
        self,
        world: World,  # noqa: F811
        vectors: _VectorRecorder,
        workspace_id: Any,
    ) -> None:
        """路由之外还有两个调用方（删除工作区、重建前清空）：守卫必须在这一份实现自己身上"""
        with pytest.raises(ValueError):
            await maintenance_module.clear_workspace_memory(workspace_id)

        assert vectors.cleared == []
        assert await DBMemParagraph.all().count() == len(world.rows)

    async def test_rebuild_clears_through_the_same_function(
        self,
        world: World,  # noqa: F811
        vectors: _VectorRecorder,
    ) -> None:
        rival = world.workspaces["rival"]

        removed = await rebuild_module._reset_workspace_structured_memory(rival)  # noqa: SLF001

        assert removed == 2
        assert vectors.cleared == [rival]
        assert await DBMemParagraph.filter(workspace_id=rival).count() == 0

    def test_deleting_a_workspace_clears_through_the_same_function(self) -> None:
        """删除工作区那条路曾经自己写了一份、漏删事件表；现在不许再有第二份"""
        import inspect

        from nekro_agent.routers import workspaces

        source = inspect.getsource(inspect.unwrap(workspaces.delete_workspace))
        assert "clear_workspace_memory(workspace_id)" in source
        assert "DBMemParagraph" not in source


class TestOwnership:
    @pytest.mark.parametrize("endpoint", MAINTENANCE_ENDPOINTS, ids=lambda endpoint: endpoint.__name__)
    @pytest.mark.parametrize("workspace_name", ["rival", "shared", "platform"])
    async def test_a_tenant_cannot_reach_a_workspace_it_may_not_open(
        self,
        world: World,  # noqa: F811
        vectors: _VectorRecorder,
        endpoint: Any,
        workspace_name: str,
    ) -> None:
        workspace_id = world.workspaces[workspace_name]
        with pytest.raises(NotFoundError) as denied:
            await endpoint(workspace_id=workspace_id, _current_user=_tenant(ACME))
        with pytest.raises(NotFoundError) as absent:
            await endpoint(workspace_id=MISSING_WORKSPACE, _current_user=_tenant(ACME))

        # 不是自己的与不存在除了编号逐字相同：不能借差别探出哪些编号有工作区
        assert str(denied.value).replace(str(workspace_id), "#") == str(absent.value).replace(str(MISSING_WORKSPACE), "#")
        assert vectors.cleared == []
        assert await DBMemParagraph.all().count() == len(world.rows)

    @pytest.mark.parametrize("endpoint", MAINTENANCE_ENDPOINTS, ids=lambda endpoint: endpoint.__name__)
    async def test_ownership_is_checked_before_the_memory_switch(
        self,
        world: World,  # noqa: F811
        monkeypatch: pytest.MonkeyPatch,
        endpoint: Any,
    ) -> None:
        """记忆系统关着时也先判归属：否则「功能未开启」与「不存在」的差别又成了探测口"""
        monkeypatch.setattr(config, "MEMORY_ENABLE_SYSTEM", False)

        with pytest.raises(NotFoundError):
            await endpoint(workspace_id=world.workspaces["rival"], _current_user=_tenant(ACME))


class TestDelegation:
    async def test_manual_prune_is_recorded_as_manual(self, world: World, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: F811
        calls: list[tuple[int, str]] = []

        async def fake_prune(workspace_id: int, *, action: str) -> Any:
            calls.append((workspace_id, action))
            return SimpleNamespace(paragraphs_pruned=3, relations_pruned=2, entities_pruned=1)

        monkeypatch.setattr(maintenance_module, "prune_workspace_memories", fake_prune)
        acme = world.workspaces["acme"]

        response = await memory_admin.prune_workspace_memory(workspace_id=acme, _current_user=_tenant(ACME))

        assert calls == [(acme, MANUAL_PRUNE_ACTION)]
        assert (response.paragraphs_pruned, response.relations_pruned, response.entities_pruned) == (3, 2, 1)

    async def test_rebuild_start_and_cancel_go_to_the_rebuild_service(
        self,
        world: World,  # noqa: F811
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        started: list[dict[str, Any]] = []
        cancelled: list[int] = []

        def fake_start(workspace_id: int, *, requested_by: str, request_id: str) -> Any:
            started.append({"workspace_id": workspace_id, "requested_by": requested_by, "request_id": request_id})
            return SimpleNamespace(job_id="job-1", reused=False, status="running", message="已开始")

        def fake_cancel(workspace_id: int) -> Any:
            cancelled.append(workspace_id)
            return SimpleNamespace(job_id="job-1", reused=True, status="cancel_requested", message="已请求取消")

        monkeypatch.setattr(rebuild_module, "start_workspace_memory_rebuild", fake_start)
        monkeypatch.setattr(rebuild_module, "cancel_workspace_memory_rebuild", fake_cancel)
        acme = world.workspaces["acme"]
        user = _tenant(ACME)

        begun = await memory_admin.rebuild_workspace_memory(workspace_id=acme, _current_user=user)
        stopped = await memory_admin.cancel_workspace_memory_rebuild_request(workspace_id=acme, _current_user=user)

        assert started == [
            {
                "workspace_id": acme,
                "requested_by": user.username,
                "request_id": f"workspace:{acme}:user:{user.id}",
            },
        ]
        assert (begun.job_id, begun.reused, begun.status) == ("job-1", False, "running")
        assert cancelled == [acme]
        assert stopped.status == "cancel_requested"

    async def test_rebuild_status_of_an_idle_workspace(self, world: World) -> None:  # noqa: F811
        acme = world.workspaces["acme"]

        status = await memory_admin.get_workspace_memory_rebuild_progress(workspace_id=acme, _current_user=_tenant(ACME))

        assert status.workspace_id == acme
        assert status.is_running is False
        assert status.channels == [] or all(channel.chat_key for channel in status.channels)

    @pytest.mark.parametrize(
        "endpoint",
        [
            memory_admin.prune_workspace_memory,
            memory_admin.rebuild_workspace_memory,
            memory_admin.cancel_workspace_memory_rebuild_request,
            memory_admin.aggregate_workspace_episodes_now,
        ],
        ids=lambda endpoint: endpoint.__name__,
    )
    async def test_the_memory_switch_still_gates_the_operations_that_need_it(
        self,
        world: World,  # noqa: F811
        monkeypatch: pytest.MonkeyPatch,
        endpoint: Any,
    ) -> None:
        monkeypatch.setattr(config, "MEMORY_ENABLE_SYSTEM", False)

        with pytest.raises(Exception) as refused:  # noqa: PT011 - 具体类型由功能开关那一层决定
            await endpoint(workspace_id=world.workspaces["acme"], _current_user=_tenant(ACME))

        assert not isinstance(refused.value, NotFoundError)
