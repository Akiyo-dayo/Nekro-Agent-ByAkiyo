"""工作区重建只管工作区自己那一份记忆。

记忆有两份：工作区记忆（`workspace_id > 0`，CC 委托结论等）与域记忆（`workspace_id = 0`，
开着记忆域分区时群聊 / 私聊里沉淀的聊天记忆）。工作区详情里的「清空并重新沉淀」只在
工作区页做得到工作区那一份：

- 闸开时新建的任务只清空工作区行、回放 CC 通讯日志，不碰任何绑定频道的域记忆、沉淀游标
  与频道状态；聊天记忆去「记忆」页按频道 / 实例重建；
- 闸关时聊天记忆本来就写在工作区行里，行为与改造前逐字相同：照常逐个回放绑定频道。

「这次要不要回放频道」在建快照那一刻定下来并落盘（`include_channels`），之后闸再变也不
改判：任务续跑时必须按当初的口径收尾，不能因为中途改了开关就把另一半记忆也动掉。
"""

from __future__ import annotations

import json
from typing import Any, List

import pytest
from tortoise import Tortoise

from nekro_agent.core.config import config
from nekro_agent.models.db_chat_channel import DBChatChannel
from nekro_agent.models.db_chat_message import DBChatMessage
from nekro_agent.models.db_mem_episode import DBMemEpisode
from nekro_agent.models.db_mem_paragraph import (
    CognitiveType,
    DBMemParagraph,
    KnowledgeType,
    OriginKind,
)
from nekro_agent.models.db_user import DBUser
from nekro_agent.models.db_workspace import DBWorkspace
from nekro_agent.schemas.tenant import TenantRole
from nekro_agent.services.memory import rebuild as rebuild_module
from nekro_agent.services.memory import rebuild_state_store as store
from nekro_agent.services.memory.consolidator import ConsolidationResult
from nekro_agent.services.memory.rebuild import rebuild_workspace_memories
from nekro_agent.services.memory.rebuild_state_store import (
    MemoryRebuildChannelsFile,
    MemoryRebuildJobState,
    RebuildChannelStatus,
    RebuildJobStatus,
    create_job_state,
    read_job_channels,
    read_job_state,
)
from nekro_agent.services.memory.scheduler import MemoryMaintenanceScheduler
from nekro_agent.services.user.role import Role

WS = 9421
CHAT = "onebot_v11-wsscope-group_1"
UPPER = 30
CURSOR_BEFORE = 7


def _platform_user() -> DBUser:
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


@pytest.fixture
async def memory_db() -> Any:
    await Tortoise.init(db_url="sqlite://:memory:", modules={"models": ["nekro_agent.models"]})
    await Tortoise.generate_schemas()
    try:
        yield
    finally:
        await Tortoise.close_connections()


@pytest.fixture(autouse=True)
def rebuild_env(tmp_path: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(store, "REBUILD_JOB_DIR", tmp_path / "jobs")
    monkeypatch.setattr(store, "REBUILD_WORKSPACE_DIR", tmp_path / "workspaces")
    monkeypatch.setattr(config, "MEMORY_ENABLE_SYSTEM", True)
    # 回放 CC 日志不在这里的验证范围：换成空实现，免得牵扯模型与向量服务
    monkeypatch.setattr(rebuild_module, "_replay_cc_semantic_memories", _fake_replay)
    # 清空工作区行时会删这个工作区的向量，这里不需要真的连 Qdrant
    monkeypatch.setattr(rebuild_module.memory_qdrant_manager, "delete_by_workspace", _fake_delete_vectors)


async def _fake_delete_vectors(_workspace_id: int) -> bool:
    return True


async def _fake_replay(_state: MemoryRebuildJobState, _channels: MemoryRebuildChannelsFile) -> int:
    return 0


async def _seed_channel_with_history() -> DBChatChannel:
    """绑定到 WS 的频道、带历史消息，沉淀游标停在中途"""
    channel = await DBChatChannel.create(
        adapter_key="onebot_v11",
        instance_key="wsscope",
        channel_id="group_1",
        channel_name="ws scope",
        channel_type="group",
        chat_key=CHAT,
        is_active=True,
        workspace_id=WS,
        data=json.dumps({"memory_state": {"last_consolidated_message_db_id": CURSOR_BEFORE}}),
    )
    for index in range(1, UPPER + 1):
        await DBChatMessage.create(
            sender_id=f"u{index}",
            sender_name=f"用户{index}",
            sender_nickname=f"用户{index}",
            is_tome=0,
            is_recalled=False,
            adapter_key="onebot_v11",
            instance_key="wsscope",
            message_id=f"m{index}",
            chat_key=CHAT,
            chat_type="group",
            platform_userid=f"u{index}",
            content_text=f"第 {index} 条聊天消息，聊的是周末的安排。",
            content_data="[]",
            raw_cq_code="",
            ext_data="{}",
            send_timestamp=1_700_000_000 + index,
        )
    return channel


async def _seed_domain_rows() -> List[int]:
    ids: List[int] = []
    for index in range(2):
        row = await DBMemParagraph.create(
            workspace_id=0,
            instance_key="wsscope",
            preset_id=0,
            adapter_key="onebot_v11",
            origin_chat_key=CHAT,
            origin_chat_type="group",
            memory_source="na",
            origin_kind=OriginKind.CONSOLIDATION,
            cognitive_type=CognitiveType.EPISODIC,
            knowledge_type=KnowledgeType.CONVERSATION,
            content=f"频道里沉淀出来的第 {index} 条记忆",
            summary=f"域行 {index}",
        )
        ids.append(row.id)
    return ids


async def _seed_workspace_row() -> DBMemParagraph:
    return await DBMemParagraph.create(
        workspace_id=WS,
        instance_key="wsscope",
        preset_id=0,
        memory_source="na",
        origin_kind=OriginKind.CONSOLIDATION,
        cognitive_type=CognitiveType.EPISODIC,
        knowledge_type=KnowledgeType.CONVERSATION,
        content="旧的工作区行",
        summary="工作区行",
    )


async def _cursor() -> int | None:
    channel = await DBChatChannel.get(chat_key=CHAT)
    data = json.loads(channel.data or "{}")
    state = data.get("memory_state", {})
    assert isinstance(state, dict)
    return state.get("last_consolidated_message_db_id")


def _install_consolidation(monkeypatch: pytest.MonkeyPatch, calls: List[tuple[int, str]]) -> None:
    async def fake(
        workspace_id: int,
        chat_key: str,
        *,
        max_message_db_id: int | None = None,
        start_after_db_id: int | None = None,
        persist_progress: bool = True,
    ) -> ConsolidationResult:
        del max_message_db_id, start_after_db_id, persist_progress
        calls.append((workspace_id, chat_key))
        return ConsolidationResult(messages_processed=UPPER, last_processed_message_db_id=UPPER)

    monkeypatch.setattr(rebuild_module, "consolidate_workspace", fake)


class TestGateOpenNewJobSkipsChannels:
    async def test_bound_channel_domain_memory_is_left_alone(
        self,
        memory_db: None,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr(config, "MEMORY_DOMAIN_SCOPE_ENABLED", True)
        await _seed_channel_with_history()
        domain_ids = await _seed_domain_rows()
        workspace_row = await _seed_workspace_row()
        consolidation_calls: List[tuple[int, str]] = []
        rebuilt_channels: List[str] = []

        async def refuse_reset(_chat_key: str) -> int:
            raise AssertionError("闸开时新建的任务不应该碰频道的域行")

        async def refuse_one_channel(*_args: Any, **_kwargs: Any) -> tuple[int, int]:
            rebuilt_channels.append("called")
            raise AssertionError("闸开时新建的任务不应该回放绑定频道")

        _install_consolidation(monkeypatch, consolidation_calls)
        monkeypatch.setattr(rebuild_module, "reset_domain_channel_memory", refuse_reset)
        monkeypatch.setattr(rebuild_module, "_rebuild_one_channel", refuse_one_channel)

        state = create_job_state(WS, requested_by="test", request_id=None, cutoff=None)
        store.update_workspace_active_job(WS, state.job_id)
        result = await rebuild_workspace_memories(state.job_id)

        # 工作区行被清掉；域行一条不少；游标没动；没有调用沉淀
        assert not await DBMemParagraph.filter(id=workspace_row.id).exists()
        assert sorted(await DBMemParagraph.filter(workspace_id=0).values_list("id", flat=True)) == sorted(domain_ids)
        assert await _cursor() == CURSOR_BEFORE
        assert consolidation_calls == []
        assert rebuilt_channels == []
        assert result.episodes_created == 0

        channels = read_job_channels(state.job_id)
        assert channels.channels == {}

        final = read_job_state(state.job_id)
        assert final is not None
        assert final.status == RebuildJobStatus.COMPLETED
        assert final.include_channels is False
        assert final.snapshot.channel_count == 0
        assert final.snapshot.message_count_total == 0
        assert final.progress.total_channels == 0

        status = await rebuild_module.get_workspace_memory_rebuild_status(WS)
        assert status.include_channels is False
        assert status.total_channels == 0
        assert status.overall_progress_percent == 100.0

    async def test_nothing_is_registered_for_scheduler_pause(
        self,
        memory_db: None,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """频道阶段整个跳过：调度器不会因为这次重建而暂停任何频道"""
        monkeypatch.setattr(config, "MEMORY_DOMAIN_SCOPE_ENABLED", True)
        await _seed_channel_with_history()
        state = create_job_state(WS, requested_by="test", request_id=None, cutoff=None)

        await rebuild_workspace_memories(state.job_id)

        assert rebuild_module.is_domain_channel_rebuild_running(CHAT) is False
        scheduler = MemoryMaintenanceScheduler()
        try:
            assert scheduler.pending_retry_due(0, CHAT) is None
        finally:
            await scheduler.stop()

    async def test_episode_stat_counts_workspace_rows(
        self,
        memory_db: None,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """跳过频道时，收尾的 episode 数按工作区行数算（域分区里的行不算）"""
        monkeypatch.setattr(config, "MEMORY_DOMAIN_SCOPE_ENABLED", True)
        await _seed_channel_with_history()
        await DBMemEpisode.create(
            workspace_id=0,
            origin_chat_key=CHAT,
            title="域 episode",
            narrative_summary="",
        )

        async def replay_writing_one_episode(
            _state: MemoryRebuildJobState, _channels: MemoryRebuildChannelsFile
        ) -> int:
            # 模拟回放 CC 日志写出一条工作区行（清空之后才会写）
            await DBMemEpisode.create(
                workspace_id=WS,
                origin_chat_key=CHAT,
                title="工作区自己的 episode",
                narrative_summary="",
            )
            return 1

        monkeypatch.setattr(rebuild_module, "_replay_cc_semantic_memories", replay_writing_one_episode)
        state = create_job_state(WS, requested_by="test", request_id=None, cutoff=None)

        result = await rebuild_workspace_memories(state.job_id)

        assert result.episodes_created == 1


class TestGateOffStillReplaysChannels:
    async def test_channel_phase_runs_as_before(
        self,
        memory_db: None,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr(config, "MEMORY_DOMAIN_SCOPE_ENABLED", False)
        await _seed_channel_with_history()
        consolidation_calls: List[tuple[int, str]] = []
        _install_consolidation(monkeypatch, consolidation_calls)

        async def refuse_reset(_chat_key: str) -> int:
            raise AssertionError("闸关时不应该做域行重置")

        monkeypatch.setattr(rebuild_module, "reset_domain_channel_memory", refuse_reset)

        state = create_job_state(WS, requested_by="test", request_id=None, cutoff=None)
        result = await rebuild_workspace_memories(state.job_id)

        assert consolidation_calls == [(WS, CHAT)]
        assert result.messages_processed == UPPER
        final = read_job_state(state.job_id)
        assert final is not None
        assert final.status == RebuildJobStatus.COMPLETED
        assert final.include_channels is True
        assert final.snapshot.channel_count == 1
        assert final.snapshot.message_count_total == UPPER
        assert read_job_channels(state.job_id).channels[CHAT].status == RebuildChannelStatus.COMPLETED
        # 闸关时频道回放写在工作区行里，实时游标照旧推到重建上界
        assert await _cursor() == UPPER


class TestSnapshotFreezesTheDecision:
    async def test_gate_opened_after_the_snapshot_does_not_flip_the_flag(
        self,
        memory_db: None,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """快照时闸是关的：任务一直是 include_channels=True，快照之后再把闸打开也不改判"""
        monkeypatch.setattr(config, "MEMORY_DOMAIN_SCOPE_ENABLED", False)
        await _seed_channel_with_history()
        state = create_job_state(WS, requested_by="test", request_id=None, cutoff=None)
        channels_file = MemoryRebuildChannelsFile()

        await rebuild_module._ensure_initialized(state, channels_file)  # noqa: SLF001
        assert state.include_channels is True
        assert state.progress.total_channels == 1
        persisted = read_job_state(state.job_id)
        assert persisted is not None
        assert persisted.include_channels is True

        # 再调一次初始化不会再判一遍（续跑走的是已建好的快照）
        monkeypatch.setattr(config, "MEMORY_DOMAIN_SCOPE_ENABLED", True)
        state = read_job_state(state.job_id)
        assert state is not None
        channels_file = read_job_channels(state.job_id)

        await rebuild_module._ensure_initialized(state, channels_file)  # noqa: SLF001

        assert state.include_channels is True
        assert state.progress.total_channels == 1

    async def test_legacy_state_file_without_the_key_reads_as_true(self) -> None:
        state = create_job_state(WS, requested_by="test", request_id=None, cutoff=None)
        payload = json.loads(store.get_job_state_path(state.job_id).read_text(encoding="utf-8"))
        payload.pop("include_channels", None)
        store.get_job_state_path(state.job_id).write_text(
            json.dumps(payload, ensure_ascii=False),
            encoding="utf-8",
        )

        loaded = read_job_state(state.job_id)

        assert loaded is not None
        assert loaded.include_channels is True

    async def test_gate_closed_after_the_snapshot_does_not_flip_the_flag(
        self,
        memory_db: None,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """快照时闸是开的：任务跳过频道，即使之后把闸关掉也不再回头补跑"""
        monkeypatch.setattr(config, "MEMORY_DOMAIN_SCOPE_ENABLED", True)
        await _seed_channel_with_history()
        state = create_job_state(WS, requested_by="test", request_id=None, cutoff=None)
        channels_file = MemoryRebuildChannelsFile()

        await rebuild_module._ensure_initialized(state, channels_file)  # noqa: SLF001
        assert state.include_channels is False

        monkeypatch.setattr(config, "MEMORY_DOMAIN_SCOPE_ENABLED", False)
        processed, created = await rebuild_module._rebuild_channels(state, channels_file)  # noqa: SLF001

        assert (processed, created) == (0, 0)

    async def test_channel_phase_is_skipped_even_if_the_channel_list_is_not_empty(
        self,
        memory_db: None,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """跳过频道看的是任务上的标记，不是频道清单碰巧为空：清单里有待回放的频道也不动"""
        monkeypatch.setattr(config, "MEMORY_DOMAIN_SCOPE_ENABLED", True)
        await _seed_channel_with_history()
        consolidation_calls: List[tuple[int, str]] = []
        _install_consolidation(monkeypatch, consolidation_calls)
        state = create_job_state(WS, requested_by="test", request_id=None, cutoff=None)
        state.include_channels = False
        channels_file = MemoryRebuildChannelsFile(
            channels={
                CHAT: store.MemoryRebuildChannelState(
                    status=RebuildChannelStatus.PENDING,
                    message_count_total=UPPER,
                    cursor_upper_bound_db_id=UPPER,
                )
            }
        )
        status_before = state.status

        processed, created = await rebuild_module._rebuild_channels(state, channels_file)  # noqa: SLF001

        assert (processed, created) == (0, 0)
        assert consolidation_calls == []
        assert state.status == status_before
        assert channels_file.channels[CHAT].status == RebuildChannelStatus.PENDING
        assert await _cursor() == CURSOR_BEFORE


class TestStatusApiExposesTheFlag:
    async def test_status_response_carries_include_channels(
        self,
        memory_db: None,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from nekro_agent.routers import memory_admin

        monkeypatch.setattr(config, "MEMORY_DOMAIN_SCOPE_ENABLED", True)
        workspace = await DBWorkspace.create(name="ws-scope-status")

        state = create_job_state(workspace.id, requested_by="test", request_id=None, cutoff=None)
        state.include_channels = False
        store.write_job_state(state)
        store.update_workspace_active_job(workspace.id, state.job_id)

        response = await memory_admin.get_workspace_memory_rebuild_progress(
            workspace_id=workspace.id,
            _current_user=_platform_user(),
        )

        assert response.include_channels is False
        assert response.total_channels == 0
