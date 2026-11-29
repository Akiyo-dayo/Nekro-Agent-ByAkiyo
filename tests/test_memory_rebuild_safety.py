"""频道 / 实例 / 工作区记忆重建在删旧记忆前后的保护

- 频道聊天记忆关着时拒绝重建，一行都不删（运维命令、后台按钮、按实例、随工作区四条路共用这道判断）；
- 删旧域行之前先试调沉淀模型，模型不可用就什么都不删；按实例重建遇到这种情况整个停下；
- 回放的每一批都被沉淀判为跳过时，频道按失败收尾并写明原因，不报「完成」；
- 删旧域行之前等这个频道在途的那一批实时沉淀结束，不留下重复段落、不让实时游标倒退；
- 续跑的旧工作区任务碰到正在单频道重建的频道时让开，不删第二遍、不摘对方的暂停标记；
- 后台取消正在跑的工作区重建能生效，下一次落盘不会把取消冲掉；
- 频道重建只删当前人设名下的域行，换回旧人设时那一份还在；
- 重建名额可以按租户计，全平台名额满时的拒绝文案不说是谁占着。
"""

from __future__ import annotations

import asyncio
import json
import time
from types import SimpleNamespace
from typing import Any, List

import pytest
from qdrant_client import AsyncQdrantClient

from nekro_agent.core.config import config
from nekro_agent.models.db_chat_channel import DBChatChannel
from nekro_agent.models.db_chat_message import DBChatMessage
from nekro_agent.models.db_mem_paragraph import CognitiveType, DBMemParagraph, KnowledgeType, OriginKind
from nekro_agent.models.db_preset import DBPreset
from nekro_agent.models.db_workspace import DBWorkspace
from nekro_agent.schemas.errors import ValidationError
from nekro_agent.services.memory import channel_rebuild_jobs, instance_rebuild_jobs
from nekro_agent.services.memory import rebuild as rebuild_module
from nekro_agent.services.memory.consolidator import EpisodicConsolidator, consolidate_workspace
from nekro_agent.services.memory.rebuild import (
    _persist_state,
    _rebuild_channels,
    cancel_workspace_memory_rebuild,
    estimate_domain_channel_rebuild,
    rebuild_domain_channel,
    start_workspace_memory_rebuild,
)
from nekro_agent.services.memory.rebuild_state_store import (
    MemoryRebuildChannelsFile,
    MemoryRebuildChannelState,
    RebuildChannelStatus,
    RebuildJobStatus,
    create_job_state,
    read_job_state,
    write_job_channels,
    write_job_state,
)
from nekro_agent.services.memory.scheduler import memory_scheduler
from tests.test_memory_rebuild_domain import (  # noqa: F401 - 固件按名字注入
    ADAPTER,
    CHAT_A,
    CHAT_B,
    INSTANCE,
    _create_channel,
    _response,
    _seed_old_domain_rows,
    isolated_rebuild_dirs,
    memory_env,
)

GARBAGE = "<html><body>502 Bad Gateway</body></html>"
_MSG_SEQ = 0


async def _messages(chat_key: str, count: int) -> List[DBChatMessage]:
    """造消息；消息编号全文件递增，多个频道、多次调用不撞"""
    global _MSG_SEQ
    rows: List[DBChatMessage] = []
    now = int(time.time())
    for _ in range(count):
        _MSG_SEQ += 1
        index = _MSG_SEQ
        rows.append(
            await DBChatMessage.create(
                sender_id=f"u{index}",
                sender_name=f"用户{index}",
                sender_nickname=f"用户{index}",
                is_tome=0,
                is_recalled=False,
                adapter_key=ADAPTER,
                instance_key=INSTANCE,
                message_id=f"safety-m{index}",
                chat_key=chat_key,
                chat_type="group",
                platform_userid=f"u{index}",
                content_text=f"第 {index} 条消息，聊的是周末看展的安排。",
                content_data="[]",
                raw_cq_code="",
                ext_data="{}",
                send_timestamp=now - 100 + index,
            ),
        )
    return rows


async def _cursor(chat_key: str) -> Any:
    channel = await DBChatChannel.get(chat_key=chat_key)
    return json.loads(channel.data or "{}").get("memory_state", {}).get("last_consolidated_message_db_id")


def _llm_sequence(monkeypatch: pytest.MonkeyPatch, replies: List[str]) -> List[int]:
    """沉淀模型按顺序回这些内容，用完后一直回最后一个；返回调用计数（单元素列表）"""
    calls = [0]

    async def fake_call(_self: EpisodicConsolidator, _prompt: str, *, use_fallback_model: bool = False) -> str:
        del use_fallback_model
        reply = replies[min(calls[0], len(replies) - 1)]
        calls[0] += 1
        return reply

    monkeypatch.setattr(EpisodicConsolidator, "_call_llm", fake_call)
    return calls


def _probe_ok(monkeypatch: pytest.MonkeyPatch) -> None:
    async def probe_ok(*_args: Any, **_kwargs: Any) -> rebuild_module.RebuildProbeOutcome:
        return rebuild_module.RebuildProbeOutcome(ok=True)

    monkeypatch.setattr(rebuild_module, "probe_rebuild_model", probe_ok)


@pytest.fixture(autouse=True)
def _reset_registries(monkeypatch: pytest.MonkeyPatch) -> Any:
    monkeypatch.setattr(rebuild_module, "REBUILD_TRANSIENT_RETRY_DELAYS", (0.0, 0.0, 0.0))
    monkeypatch.setattr(rebuild_module, "REBUILD_CANCEL_POLL_SECONDS", 0.01)
    channel_rebuild_jobs.reset_channel_rebuilds()
    instance_rebuild_jobs.reset_instance_rebuilds()
    yield
    channel_rebuild_jobs.reset_channel_rebuilds()
    instance_rebuild_jobs.reset_instance_rebuilds()
    rebuild_module._domain_channel_rebuilds.clear()  # noqa: SLF001
    rebuild_module._cancel_requested_jobs.clear()  # noqa: SLF001
    memory_scheduler._running_chat_keys.discard(CHAT_B)  # noqa: SLF001


class TestChatMemoryOff:
    async def test_rebuild_is_refused_and_nothing_is_deleted(
        self,
        memory_env: AsyncQdrantClient,  # noqa: F811
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        await _create_channel(CHAT_B, workspace_id=None)
        await _messages(CHAT_B, 4)
        old = await _seed_old_domain_rows(memory_env, CHAT_B)
        monkeypatch.setattr(config, "MEMORY_ENABLE_FOR_CHAT", False)
        calls = _llm_sequence(monkeypatch, [_response()])

        estimate = await estimate_domain_channel_rebuild(CHAT_B)
        assert estimate.chat_memory_enabled is False

        with pytest.raises(ValidationError, match="聊天记忆已关闭"):
            await rebuild_domain_channel(CHAT_B)

        assert await DBMemParagraph.filter(id=old["paragraph"]).exists()
        assert calls[0] == 0
        assert not rebuild_module.is_domain_channel_rebuild_running(CHAT_B)

    async def test_background_job_fails_with_the_reason_and_keeps_old_memory(
        self,
        memory_env: AsyncQdrantClient,  # noqa: F811
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        await _create_channel(CHAT_B, workspace_id=None)
        await _messages(CHAT_B, 4)
        old = await _seed_old_domain_rows(memory_env, CHAT_B)
        monkeypatch.setattr(config, "MEMORY_ENABLE_FOR_CHAT", False)
        _llm_sequence(monkeypatch, [_response()])

        job, _reused = channel_rebuild_jobs.start_channel_rebuild(CHAT_B, requested_by="test")
        assert job.task is not None
        await asyncio.wait_for(job.task, timeout=30)

        assert job.status == channel_rebuild_jobs.STATUS_FAILED
        assert "聊天记忆已关闭" in (job.last_error or "")
        assert job.paragraphs_deleted == 0
        assert await DBMemParagraph.filter(id=old["paragraph"]).exists()


class TestModelUnavailable:
    async def test_single_channel_keeps_old_memory_when_the_probe_fails(
        self,
        memory_env: AsyncQdrantClient,  # noqa: F811
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        await _create_channel(CHAT_B, workspace_id=None)
        await _messages(CHAT_B, 4)
        old = await _seed_old_domain_rows(memory_env, CHAT_B)

        async def model_down(_self: EpisodicConsolidator, _prompt: str, *, use_fallback_model: bool = False) -> str:
            del use_fallback_model
            raise RuntimeError("Error code: 401 - invalid api key")

        monkeypatch.setattr(EpisodicConsolidator, "_call_llm", model_down)

        result = await rebuild_domain_channel(CHAT_B)

        assert result.probe_failed is True
        assert result.channels_failed == 1
        assert result.paragraphs_deleted == 0
        assert "旧记忆没有动" in (result.last_error or "")
        assert await DBMemParagraph.filter(id=old["paragraph"]).exists()
        assert not rebuild_module.is_domain_channel_rebuild_running(CHAT_B)

    async def test_unparseable_replies_fail_the_probe_before_anything_is_deleted(
        self,
        memory_env: AsyncQdrantClient,  # noqa: F811
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        await _create_channel(CHAT_B, workspace_id=None)
        await _messages(CHAT_B, 4)
        old = await _seed_old_domain_rows(memory_env, CHAT_B)
        _llm_sequence(monkeypatch, [GARBAGE])

        job, _reused = channel_rebuild_jobs.start_channel_rebuild(CHAT_B, requested_by="test")
        assert job.task is not None
        await asyncio.wait_for(job.task, timeout=30)

        assert job.status == channel_rebuild_jobs.STATUS_FAILED
        assert job.probe_failed is True
        assert job.paragraphs_deleted == 0
        assert await DBMemParagraph.filter(id=old["paragraph"]).exists()

    async def test_instance_rebuild_stops_after_the_first_failed_probe(
        self,
        memory_env: AsyncQdrantClient,  # noqa: F811
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        chat_keys = [f"{ADAPTER}-{INSTANCE}-group_{index}" for index in range(11, 14)]
        old_ids = []
        for chat_key in chat_keys:
            await _create_channel(chat_key, workspace_id=None)
            await _messages(chat_key, 2)
            old_ids.append((await _seed_old_domain_rows(memory_env, chat_key))["paragraph"])

        calls = [0]

        async def model_down(_self: EpisodicConsolidator, _prompt: str, *, use_fallback_model: bool = False) -> str:
            del use_fallback_model
            calls[0] += 1
            raise RuntimeError("Error code: 401 - invalid api key")

        monkeypatch.setattr(EpisodicConsolidator, "_call_llm", model_down)

        job, _reused = instance_rebuild_jobs.start_instance_rebuild(ADAPTER, INSTANCE, requested_by="test")
        assert job.task is not None
        await asyncio.wait_for(job.task, timeout=60)

        assert job.status == instance_rebuild_jobs.STATUS_FAILED
        assert job.aborted_model_unavailable is True
        assert (job.channels_failed, job.channels_done, job.channels_not_started) == (1, 0, 2)
        assert job.paragraphs_deleted == 0
        assert "沉淀模型不可用" in (job.last_error or "")
        assert await DBMemParagraph.filter(id__in=old_ids).count() == len(old_ids)
        # 只在第一个频道上试调（含原地重试），后面两个频道连试都没试
        first_channel_calls = calls[0]
        assert first_channel_calls >= 1
        assert not any(rebuild_module.is_domain_channel_rebuild_running(chat_key) for chat_key in chat_keys)


class TestSkippedBatches:
    async def test_every_replayed_batch_skipped_fails_with_a_reason(
        self,
        memory_env: AsyncQdrantClient,  # noqa: F811
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        await _create_channel(CHAT_B, workspace_id=None)
        await _messages(CHAT_B, 4)
        await _seed_old_domain_rows(memory_env, CHAT_B)
        # 试调那一次模型正常，之后每一批都回解析不出的内容
        _llm_sequence(monkeypatch, [_response(), GARBAGE])

        job, _reused = channel_rebuild_jobs.start_channel_rebuild(CHAT_B, requested_by="test")
        assert job.task is not None
        await asyncio.wait_for(job.task, timeout=30)

        assert job.status == channel_rebuild_jobs.STATUS_FAILED
        assert "全部被沉淀跳过" in (job.last_error or "")
        assert (job.skipped_batches, job.last_skip_reason) == (2, "parse_failed")
        assert job.paragraphs_created == 0

    async def test_some_skipped_batches_complete_with_a_warning(
        self,
        memory_env: AsyncQdrantClient,  # noqa: F811
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        del memory_env
        await _create_channel(CHAT_B, workspace_id=None)
        await _messages(CHAT_B, 4)
        # 试调、第一批正常，第二批解析不出
        _llm_sequence(monkeypatch, [_response(), _response(), GARBAGE])

        job, _reused = channel_rebuild_jobs.start_channel_rebuild(CHAT_B, requested_by="test")
        assert job.task is not None
        await asyncio.wait_for(job.task, timeout=30)

        assert job.status == channel_rebuild_jobs.STATUS_COMPLETED
        assert job.skipped_batches == 1
        assert "有 1 批被沉淀跳过" in (job.last_error or "")


class TestLiveBatchInFlight:
    async def test_rebuild_waits_for_the_live_batch_before_deleting(
        self,
        memory_env: AsyncQdrantClient,  # noqa: F811
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        del memory_env
        await _create_channel(CHAT_B, workspace_id=None)
        first = await _messages(CHAT_B, 4)
        channel = await DBChatChannel.get(chat_key=CHAT_B)
        channel.data = json.dumps({"memory_state": {"last_consolidated_message_db_id": first[1].id}})
        await channel.save()

        live_entered = asyncio.Event()
        release_live = asyncio.Event()
        calls = 0

        async def fake_call(_self: EpisodicConsolidator, _prompt: str, *, use_fallback_model: bool = False) -> str:
            nonlocal calls
            del use_fallback_model
            calls += 1
            if calls == 1:
                live_entered.set()
                await release_live.wait()
                return json.dumps(
                    {
                        "memories": [
                            {
                                "content": "（实时这一批）小满和阿青定下周末一起去看展，票由小满来订。",
                                "summary": "小满阿青周末看展",
                                "knowledge_type": "decision",
                                "persons": [],
                                "entities": [],
                                "relations": [],
                            },
                        ],
                    },
                    ensure_ascii=False,
                )
            return _response()

        monkeypatch.setattr(EpisodicConsolidator, "_call_llm", fake_call)

        async def live_batch() -> Any:
            # 与调度器一样：登记「正在跑」之后才开始这一批，结束时摘掉
            memory_scheduler._running_chat_keys.add(CHAT_B)  # noqa: SLF001
            try:
                return await consolidate_workspace(0, CHAT_B)
            finally:
                memory_scheduler._running_chat_keys.discard(CHAT_B)  # noqa: SLF001

        live = asyncio.create_task(live_batch())
        await asyncio.wait_for(live_entered.wait(), timeout=10)
        later = await _messages(CHAT_B, 2)

        rebuild_task = asyncio.create_task(rebuild_domain_channel(CHAT_B))
        await asyncio.sleep(0.1)
        # 实时那一批还没回来：重建在等，还没开始删、也没调模型
        assert not rebuild_task.done()
        assert calls == 1
        assert rebuild_module.is_domain_channel_rebuild_running(CHAT_B)

        release_live.set()
        await asyncio.wait_for(live, timeout=10)
        result = await asyncio.wait_for(rebuild_task, timeout=30)

        assert result.channels_completed == 1
        assert await _cursor(CHAT_B) == later[-1].id
        contents = await DBMemParagraph.filter(workspace_id=0, origin_chat_key=CHAT_B, is_inactive=False).values_list(
            "content",
            flat=True,
        )
        assert len(contents) == result.episodic_paragraphs_created
        assert not any("实时这一批" in str(content) for content in contents)

    async def test_live_batch_that_never_finishes_refuses_without_deleting(
        self,
        memory_env: AsyncQdrantClient,  # noqa: F811
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        await _create_channel(CHAT_B, workspace_id=None)
        await _messages(CHAT_B, 2)
        old = await _seed_old_domain_rows(memory_env, CHAT_B)
        _llm_sequence(monkeypatch, [_response()])
        monkeypatch.setattr(rebuild_module, "REBUILD_LIVE_BATCH_WAIT_SECONDS", 0.05)
        memory_scheduler._running_chat_keys.add(CHAT_B)  # noqa: SLF001

        with pytest.raises(ValidationError, match="实时沉淀等了"):
            await rebuild_domain_channel(CHAT_B)

        assert await DBMemParagraph.filter(id=old["paragraph"]).exists()
        assert not rebuild_module.is_domain_channel_rebuild_running(CHAT_B)


class TestWorkspaceJobMeetsRunningChannelRebuild:
    async def test_resumed_workspace_job_steps_aside(
        self,
        memory_env: AsyncQdrantClient,  # noqa: F811
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        del memory_env
        workspace = await DBWorkspace.create(name="safety-ws")
        await _create_channel(CHAT_A, workspace_id=workspace.id)
        messages = await _messages(CHAT_A, 2)
        _probe_ok(monkeypatch)

        entered = asyncio.Event()
        release = asyncio.Event()
        calls: List[tuple[int, str]] = []
        resets: List[str] = []

        async def fake_consolidate(
            workspace_id_for_rows: int,
            chat_key: str,
            *,
            max_message_db_id: int | None = None,
            start_after_db_id: int | None = None,
            persist_progress: bool = True,
        ) -> Any:
            del max_message_db_id, start_after_db_id, persist_progress
            calls.append((workspace_id_for_rows, chat_key))
            if len(calls) == 1:
                entered.set()
                await release.wait()
            return SimpleNamespace(
                failed_reason=None,
                skipped_reason=None,
                errors=None,
                messages_processed=2,
                paragraphs_created=1,
                last_processed_message_db_id=messages[-1].id,
            )

        async def fake_reset(chat_key: str) -> int:
            resets.append(chat_key)
            return 0

        monkeypatch.setattr(rebuild_module, "consolidate_workspace", fake_consolidate)
        monkeypatch.setattr(rebuild_module, "reset_domain_channel_memory", fake_reset)

        channel_task = asyncio.create_task(rebuild_domain_channel(CHAT_A))
        await asyncio.wait_for(entered.wait(), timeout=10)

        # 升级前开始、升级后续跑的旧任务：状态文件没有 include_channels，读成 True
        state = create_job_state(workspace.id, requested_by="test", request_id=None, cutoff=None)
        assert state.include_channels is True
        channels = MemoryRebuildChannelsFile(
            channels={
                CHAT_A: MemoryRebuildChannelState(
                    status=RebuildChannelStatus.PENDING,
                    message_count_total=2,
                    cursor_upper_bound_db_id=messages[-1].id,
                ),
            },
        )
        write_job_channels(state.job_id, channels)
        await _rebuild_channels(state, channels)
        flag_while_channel_job_runs = rebuild_module.is_domain_channel_rebuild_running(CHAT_A)

        release.set()
        await asyncio.wait_for(channel_task, timeout=10)

        assert resets == [CHAT_A]
        assert calls == [(0, CHAT_A)]
        assert flag_while_channel_job_runs is True
        assert channels.channels[CHAT_A].status == RebuildChannelStatus.FAILED
        assert "别的重建任务" in (channels.channels[CHAT_A].last_error or "")
        assert CHAT_A in state.failed_channels


class TestWorkspaceRebuildCancel:
    async def test_cancelling_a_running_workspace_rebuild_takes_effect(
        self,
        memory_env: AsyncQdrantClient,  # noqa: F811
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        del memory_env
        monkeypatch.setattr(config, "MEMORY_DOMAIN_SCOPE_ENABLED", False)
        workspace = await DBWorkspace.create(name="cancel-ws")
        await _create_channel(CHAT_A, workspace_id=workspace.id)
        messages = await _messages(CHAT_A, 4)

        entered = asyncio.Event()
        release = asyncio.Event()
        calls: List[int] = []

        async def fake_consolidate(
            workspace_id_for_rows: int,
            chat_key: str,
            *,
            max_message_db_id: int | None = None,
            start_after_db_id: int | None = None,
            persist_progress: bool = True,
        ) -> Any:
            del workspace_id_for_rows, chat_key, max_message_db_id, persist_progress
            calls.append(int(start_after_db_id or 0))
            if len(calls) == 1:
                entered.set()
                await release.wait()
            last = messages[1].id if len(calls) == 1 else messages[3].id
            return SimpleNamespace(
                failed_reason=None,
                skipped_reason=None,
                errors=None,
                messages_processed=2,
                paragraphs_created=1,
                last_processed_message_db_id=last,
            )

        monkeypatch.setattr(rebuild_module, "consolidate_workspace", fake_consolidate)

        started = start_workspace_memory_rebuild(workspace.id, requested_by="test")
        await asyncio.wait_for(entered.wait(), timeout=10)
        cancel = cancel_workspace_memory_rebuild(workspace.id)
        release.set()
        for _ in range(500):
            if started.job_id not in rebuild_module._scheduled_jobs:  # noqa: SLF001
                break
            await asyncio.sleep(0.02)
        final: Any = read_job_state(started.job_id)

        assert cancel.status == RebuildJobStatus.CANCEL_REQUESTED.value
        assert final.status == RebuildJobStatus.CANCELLED
        assert final.cancel_requested is True
        assert len(calls) == 1
        assert started.job_id not in rebuild_module._cancel_requested_jobs  # noqa: SLF001

    async def test_cancel_written_by_another_process_survives_the_next_persist(self) -> None:
        state = create_job_state(9431, requested_by="test", request_id=None, cutoff=None)
        state.status = RebuildJobStatus.REBUILDING_CHANNELS
        write_job_state(state)
        # 别的进程（或取消接口）只改了状态文件，本进程的登记表里没有它
        on_disk: Any = read_job_state(state.job_id)
        on_disk.cancel_requested = True
        on_disk.status = RebuildJobStatus.CANCEL_REQUESTED
        write_job_state(on_disk)

        _persist_state(state)

        persisted: Any = read_job_state(state.job_id)
        assert state.cancel_requested is True
        assert persisted.cancel_requested is True
        assert persisted.status == RebuildJobStatus.CANCEL_REQUESTED


class TestPresetSwitch:
    async def test_rebuild_keeps_the_other_presets_memory(
        self,
        memory_env: AsyncQdrantClient,  # noqa: F811
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        del memory_env

        async def preset(name: str) -> DBPreset:
            return await DBPreset.create(
                name=name,
                title=name,
                avatar="",
                content=name,
                description=name,
                tags="",
                author="test",
            )

        async def row(preset_id: int, content: str) -> DBMemParagraph:
            return await DBMemParagraph.create(
                workspace_id=0,
                instance_key=INSTANCE,
                adapter_key=ADAPTER,
                preset_id=preset_id,
                origin_chat_key=CHAT_B,
                origin_chat_type="group",
                memory_source="na",
                origin_kind=OriginKind.CONSOLIDATION,
                cognitive_type=CognitiveType.EPISODIC,
                knowledge_type=KnowledgeType.FACT,
                content=content,
                summary=content[:20],
            )

        preset_a = await preset("旧人设A")
        preset_b = await preset("新人设B")
        await _create_channel(CHAT_B, workspace_id=None)
        await _messages(CHAT_B, 2)
        channel = await DBChatChannel.get(chat_key=CHAT_B)
        channel.preset_id = preset_b.id
        await channel.save()
        row_a = await row(preset_a.id, "（人设A时期）小满说她下个月要搬家")
        row_b = await row(preset_b.id, "（人设B时期）阿青喜欢猫")
        # 无人设档对每个人设都可见：留着它，重建写出的新行就和它重复，所以随当前人设一起删
        row_none = await row(0, "（无人设时期）小满在学吉他")
        _llm_sequence(monkeypatch, [_response()])

        result = await rebuild_domain_channel(CHAT_B)

        assert result.paragraphs_deleted == 2
        assert await DBMemParagraph.filter(id=row_a.id).exists()
        assert not await DBMemParagraph.filter(id=row_b.id).exists()
        assert not await DBMemParagraph.filter(id=row_none.id).exists()
        new_presets = set(
            await DBMemParagraph.filter(workspace_id=0, origin_chat_key=CHAT_B)
            .exclude(id=row_a.id)
            .values_list("preset_id", flat=True),
        )
        assert new_presets == {preset_b.id}


class TestRebuildSlots:
    @pytest.fixture
    def hold_jobs(self, monkeypatch: pytest.MonkeyPatch) -> Any:
        """把后台任务换成一直等着的协程：只测名额，不真的重建"""
        release = asyncio.Event()

        async def hold(_job: Any) -> None:
            await release.wait()

        monkeypatch.setattr(instance_rebuild_jobs, "_run", hold)
        monkeypatch.setattr(channel_rebuild_jobs, "_run", hold)
        return release

    async def test_global_instance_slot_message_does_not_name_the_holder(self, hold_jobs: asyncio.Event) -> None:
        instance_rebuild_jobs.start_instance_rebuild(ADAPTER, "tenant-a-inst", requested_by="a", tenant_key="1")

        with pytest.raises(ValidationError) as error:
            instance_rebuild_jobs.start_instance_rebuild(ADAPTER, "tenant-b-inst", requested_by="b", tenant_key="2")

        text = str(error.value)
        assert "已经有一个实例在重建记忆" in text
        assert "全平台共用" in text
        assert "tenant-a-inst" not in text
        hold_jobs.set()

    async def test_instance_slots_can_be_counted_per_tenant(
        self,
        hold_jobs: asyncio.Event,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr(instance_rebuild_jobs, "MAX_RUNNING_INSTANCE_REBUILDS", 2)
        instance_rebuild_jobs.start_instance_rebuild(ADAPTER, "tenant-a-inst", requested_by="a", tenant_key="1")

        # 别家租户不受 A 占用的影响
        _job, reused = instance_rebuild_jobs.start_instance_rebuild(
            ADAPTER,
            "tenant-b-inst",
            requested_by="b",
            tenant_key="2",
        )
        assert reused is False
        # 同一租户的第二个实例按租户名额拒绝
        with pytest.raises(ValidationError, match="你这边已经有一个实例在重建记忆"):
            instance_rebuild_jobs.start_instance_rebuild(ADAPTER, "tenant-a-inst-2", requested_by="a", tenant_key="1")
        assert instance_rebuild_jobs.running_instance_rebuilds("1") == 1
        assert instance_rebuild_jobs.running_instance_rebuilds() == 2
        hold_jobs.set()

    async def test_channel_slots_can_be_counted_per_tenant(
        self,
        hold_jobs: asyncio.Event,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr(channel_rebuild_jobs, "MAX_RUNNING_CHANNEL_REBUILDS", 4)
        for index in range(2):
            channel_rebuild_jobs.start_channel_rebuild(f"{ADAPTER}-a-group_{index}", requested_by="a", tenant_key="1")

        with pytest.raises(ValidationError, match="你这边同时在重建的频道"):
            channel_rebuild_jobs.start_channel_rebuild(f"{ADAPTER}-a-group_9", requested_by="a", tenant_key="1")
        _job, reused = channel_rebuild_jobs.start_channel_rebuild(
            f"{ADAPTER}-b-group_0",
            requested_by="b",
            tenant_key="2",
        )
        assert reused is False
        hold_jobs.set()

    async def test_default_channel_slots_stay_platform_wide(self, hold_jobs: asyncio.Event) -> None:
        for index in range(2):
            channel_rebuild_jobs.start_channel_rebuild(f"{ADAPTER}-a-group_{index}", requested_by="a", tenant_key="1")

        with pytest.raises(ValidationError) as error:
            channel_rebuild_jobs.start_channel_rebuild(f"{ADAPTER}-b-group_0", requested_by="b", tenant_key="2")

        assert "全平台共用" in str(error.value)
        assert "a-group" not in str(error.value)
        hold_jobs.set()
