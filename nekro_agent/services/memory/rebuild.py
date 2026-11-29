"""记忆重建服务。"""

from __future__ import annotations

import asyncio
import math
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta

from pydantic import BaseModel, Field
from tortoise.expressions import Subquery

from nekro_agent.core.config import config
from nekro_agent.core.logger import get_sub_logger
from nekro_agent.models.db_chat_channel import DBChatChannel
from nekro_agent.models.db_chat_message import DBChatMessage
from nekro_agent.models.db_mem_entity import DBMemEntity
from nekro_agent.models.db_mem_episode import DBMemEpisode
from nekro_agent.models.db_mem_paragraph import DBMemParagraph, OriginKind
from nekro_agent.models.db_mem_paragraph_person import DBMemParagraphPerson
from nekro_agent.models.db_mem_reinforcement_log import DBMemReinforcementLog, TargetType
from nekro_agent.models.db_mem_relation import DBMemRelation
from nekro_agent.models.db_workspace_comm_log import DBWorkspaceCommLog
from nekro_agent.schemas.errors import ValidationError
from nekro_agent.services.identity_scope import resolve_preset_id
from nekro_agent.services.memory.consolidator import (
    ConsolidationBatchFailed,
    ConsolidationBatchSkipped,
    ConsolidationResult,
    EpisodicConsolidator,
    advance_consolidation_cursor,
    consolidate_workspace,
)
from nekro_agent.services.memory.feature_flags import (
    MemoryOperation,
    ensure_memory_system_enabled,
    is_domain_scope_enabled,
    is_memory_enabled_for_channel,
    is_memory_system_enabled,
)
from nekro_agent.services.memory.instance_scope import CONSOLE_ONLY_PRESET_ID, CONSOLE_USER_CHAT_KEY, NO_PRESET_ID
from nekro_agent.services.memory.qdrant_manager import memory_qdrant_manager
from nekro_agent.services.memory.rebuild_state_store import (
    MemoryRebuildChannelsFile,
    MemoryRebuildChannelState,
    MemoryRebuildJobState,
    RebuildChannelStatus,
    RebuildFailureCode,
    RebuildJobPhase,
    RebuildJobStatus,
    RebuildSnapshot,
    WorkspaceRebuildIndex,
    append_job_event,
    clear_workspace_active_job,
    create_job_state,
    exclusive_lock,
    get_job_lock_path,
    get_workspace_lock_path,
    instance_owner,
    lease_expiry_iso,
    list_workspace_index_files,
    read_job_channels,
    read_job_state,
    read_workspace_index,
    update_workspace_active_job,
    utcnow,
    utcnow_iso,
    write_job_channels,
    write_job_snapshot,
    write_job_state,
    write_workspace_index,
)
from nekro_agent.services.memory.semantic_writer import persist_cc_task_memory

logger = get_sub_logger("memory.rebuild")
_scheduled_jobs: set[str] = set()

# 临时故障的原地重试间隔（秒）。写成模块级常量是为了让用例能把它换小，
# 不必真的等一两分钟。
REBUILD_TRANSIENT_RETRY_DELAYS = (30.0, 60.0, 120.0)
# 重试等待期间查取消的间隔。取消请求通常来自后台按钮，半秒的响应足够快。
REBUILD_CANCEL_POLL_SECONDS = 0.5
# 删旧域行之前，等这个频道在途的那一批实时沉淀结束的上限（秒）。一批实时沉淀通常几十秒；
# 等不到就什么都不删、这次不重建，免得那一批回来后写出与重建重复的段落、把游标拉回去。
REBUILD_LIVE_BATCH_WAIT_SECONDS = 300.0
# 删旧域行之前先拿回放的头一批试调沉淀模型（只调模型、不写库）。对话文本太短的批次不会真的
# 调模型，最多往后看这么多批找一批能试的；都试不了就照常开始（这几批回放时同样不调模型）。
REBUILD_PROBE_MAX_BATCHES = 3

# 正在做域行重建的频道。工作区重建的频道阶段与单频道重建都要登记，
# 调度器据此暂停这个频道的实时沉淀（两边会写同一份域行，撞上就是重复）。
_domain_channel_rebuilds: set[str] = set()

# 进程内的工作区重建取消登记表。取消接口写状态文件之外在这里登记 job_id：正在跑的任务手里
# 拿的是开始时读进内存的那份状态，只看它永远看不到取消，下一次落盘还会把文件里的取消冲掉。
_cancel_requested_jobs: set[str] = set()

# 沉淀跳过原因 → 给人看的说法。认不出的原样显示。
_SKIP_REASON_TEXT = {
    "parse_failed": "模型回复解析不出记忆 JSON",
    "content_blocked": "请求被内容策略拦截",
    "provider_refusal": "供应商返回了拒答页",
    "memory_disabled": "这个频道的聊天记忆已关闭",
    "channel_missing": "找不到这个频道",
    "domain_scope_disabled": "记忆域分区已关闭",
}


def describe_skip_reason(reason: str | None) -> str:
    return _SKIP_REASON_TEXT.get(reason or "", reason or "未知原因")


def is_domain_channel_rebuild_running(chat_key: str) -> bool:
    """这个频道是否正在做域行重建。"""
    return chat_key in _domain_channel_rebuilds


class MemoryRebuildStartResult(BaseModel):
    job_id: str
    reused: bool
    status: str
    message: str


class RebuildEstimate(BaseModel):
    """单频道重建要回放多少消息、大约几次沉淀调用。"""

    chat_key: str
    message_count: int
    # 含删旧记忆之前那一次试调；没有消息可回放时为 0
    estimated_calls: int
    cutoff: str | None = None
    # 这个频道的聊天记忆开着没有。关着时重建会被拒绝（只删不写），界面可据此禁用按钮或提示
    chat_memory_enabled: bool = True


class MemoryRebuildResult(BaseModel):
    job_id: str = ""
    paragraphs_deleted: int = 0
    channels_total: int = 0
    channels_completed: int = 0
    channels_failed: int = 0
    failed_channels: list[str] = Field(default_factory=list)
    last_error: str | None = None
    messages_processed: int = 0
    episodic_paragraphs_created: int = 0
    semantic_tasks_replayed: int = 0
    episodes_created: int = 0
    # 单频道重建被请求取消：在批次之间停下了（旧域行已经删掉，只回放了一部分），
    # 或者在删除旧域行之前就停下了（此时 `paragraphs_deleted` 为 0，旧域行原样保留）
    cancelled: bool = False
    # 单频道重建在删旧域行之前试调沉淀模型就失败了：频道记为失败，但旧域行原样保留
    probe_failed: bool = False
    # 回放中被沉淀判为跳过的批次数与最近一次原因（全部被跳过时频道记为失败）
    skipped_batches: int = 0
    last_skip_reason: str | None = None


class MemoryRebuildChannelStatusView(BaseModel):
    chat_key: str
    status: str
    upper_bound_message_db_id: int
    initial_cursor_db_id: int
    last_cursor_db_id: int
    message_count_total: int
    messages_processed: int
    completed: bool
    progress_ratio: float
    last_error: str | None = None


class MemoryRebuildStatus(BaseModel):
    workspace_id: int
    job_id: str | None = None
    is_running: bool
    status: str
    phase: str | None = None
    started_at: str | None = None
    finished_at: str | None = None
    cutoff: str | None = None
    semantic_replayed: bool = False
    cancel_requested: bool = False
    current_chat_key: str | None = None
    last_heartbeat_at: str | None = None
    failure_code: str | None = None
    failure_reason: str | None = None
    overall_progress_percent: float = 0.0
    total_channels: int = 0
    completed_channels: int = 0
    total_messages_processed: int = 0
    # 这次任务要不要回放绑定频道。旧任务的状态文件没有这个键，读成 True（照旧回放）。
    include_channels: bool = True
    channels: list[MemoryRebuildChannelStatusView] = []


def _get_rebuild_cutoff() -> datetime | None:
    lookback_days = max(0, int(config.MEMORY_REBUILD_LOOKBACK_DAYS))
    if lookback_days == 0:
        return None
    return utcnow() - timedelta(days=lookback_days)


def _progress_percent(value: float) -> float:
    return round(max(0.0, min(1.0, value)) * 100, 2)


async def _find_last_message_db_id_before_cutoff(chat_key: str, cutoff: datetime | None) -> int:
    if cutoff is None:
        return 0
    message = (
        await DBChatMessage.filter(chat_key=chat_key, send_timestamp__lt=int(cutoff.timestamp()))
        .order_by("-send_timestamp", "-id")
        .first()
    )
    return message.id if message else 0


async def _find_latest_message_db_id(chat_key: str) -> int:
    message = await DBChatMessage.filter(chat_key=chat_key).order_by("-id").first()
    return message.id if message else 0


async def _count_channel_messages(chat_key: str, start_cursor: int, upper_bound: int) -> int:
    if upper_bound <= start_cursor:
        return 0
    return await DBChatMessage.filter(
        chat_key=chat_key,
        id__gt=start_cursor,
        id__lte=upper_bound,
    ).count()


async def _reset_workspace_structured_memory(workspace_id: int) -> int:
    from nekro_agent.services.memory.maintenance import clear_workspace_memory

    return await clear_workspace_memory(workspace_id)


async def _count_semantic_logs(workspace_id: int, cutoff: datetime | None) -> int:
    logs_qs = DBWorkspaceCommLog.filter(workspace_id=workspace_id, direction="CC_TO_NA")
    if cutoff is not None:
        logs_qs = logs_qs.filter(create_time__gte=cutoff)
    return await logs_qs.count()


def _compute_overall_progress(state: MemoryRebuildJobState, channels_file: MemoryRebuildChannelsFile) -> float:
    semantic_total = state.snapshot.semantic_log_count_total
    semantic_ratio = (
        1.0
        if semantic_total <= 0
        else state.progress.processed_semantic_logs / max(1, semantic_total)
    )
    channel_total = sum(channel.message_count_total for channel in channels_file.channels.values())
    channel_processed = sum(channel.message_count_processed for channel in channels_file.channels.values())
    channel_ratio = 1.0 if channel_total <= 0 else channel_processed / max(1, channel_total)
    phase_boost = state.progress.phase_percent
    return min(1.0, 0.05 + 0.15 * semantic_ratio + 0.7 * channel_ratio + 0.1 * phase_boost)


def _refresh_progress(state: MemoryRebuildJobState, channels_file: MemoryRebuildChannelsFile) -> None:
    state.progress.total_channels = len(channels_file.channels)
    state.progress.completed_channels = sum(
        1 for channel in channels_file.channels.values() if channel.status == RebuildChannelStatus.COMPLETED
    )
    state.progress.processed_messages = sum(channel.message_count_processed for channel in channels_file.channels.values())
    state.progress.overall_percent = _compute_overall_progress(state, channels_file)


def _mark_heartbeat(state: MemoryRebuildJobState) -> None:
    now_iso = utcnow_iso()
    state.last_heartbeat_at = now_iso
    state.lease_owner = instance_owner()
    state.lease_expires_at = lease_expiry_iso()


def _job_cancel_requested(state: MemoryRebuildJobState) -> bool:
    """这个工作区重建任务有没有被请求取消

    除了内存里这份状态，还要看进程内的取消登记表：取消接口改的是状态文件，正在跑的任务
    不会重读文件。命中时顺手把内存里的标记也置上，后面的落盘就带着它。
    """
    if state.cancel_requested:
        return True
    if state.job_id in _cancel_requested_jobs:
        state.cancel_requested = True
        return True
    return False


def _absorb_cancel_request(state: MemoryRebuildJobState) -> None:
    """落盘前把别处写进状态文件的取消请求并进内存这一份，只许「未取消 → 已取消」

    `write_job_state` 是整份覆盖。不先合并的话，取消接口刚写进文件的 `cancel_requested`
    会被下一次进度落盘冲回 False，任务照常跑完并标成 completed。登记表只在本进程有效，
    文件这一路兜住别的进程发来的取消。终态不再合并。
    """
    if state.is_terminal():
        return
    if not _job_cancel_requested(state):
        on_disk = read_job_state(state.job_id)
        if on_disk is None or not on_disk.cancel_requested:
            return
        state.cancel_requested = True
    state.status = RebuildJobStatus.CANCEL_REQUESTED


def _persist_state(state: MemoryRebuildJobState, channels_file: MemoryRebuildChannelsFile | None = None) -> None:
    _absorb_cancel_request(state)
    _mark_heartbeat(state)
    write_job_state(state)
    if channels_file is not None:
        write_job_channels(state.job_id, channels_file)


def _mark_failed(
    state: MemoryRebuildJobState,
    *,
    code: RebuildFailureCode,
    reason: str,
    channels_file: MemoryRebuildChannelsFile | None = None,
) -> None:
    state.status = RebuildJobStatus.FAILED
    state.failure_code = code
    state.failure_reason = reason
    state.finished_at = utcnow_iso()
    state.phase = RebuildJobPhase.FINALIZE
    _persist_state(state, channels_file)
    clear_workspace_active_job(state.workspace_id, state.job_id)
    append_job_event(state.job_id, "failed", code=code.value, reason=reason)


def _mark_cancelled(state: MemoryRebuildJobState, channels_file: MemoryRebuildChannelsFile | None = None) -> None:
    state.status = RebuildJobStatus.CANCELLED
    state.failure_code = RebuildFailureCode.CANCELLED_BY_USER
    state.failure_reason = "cancelled by user"
    state.finished_at = utcnow_iso()
    state.phase = RebuildJobPhase.FINALIZE
    _persist_state(state, channels_file)
    clear_workspace_active_job(state.workspace_id, state.job_id)
    append_job_event(state.job_id, "cancelled")


def _mark_completed(state: MemoryRebuildJobState, channels_file: MemoryRebuildChannelsFile) -> None:
    state.status = RebuildJobStatus.COMPLETED
    state.phase = RebuildJobPhase.FINALIZE
    state.progress.phase_percent = 1.0
    _refresh_progress(state, channels_file)
    state.progress.overall_percent = 1.0
    state.finished_at = utcnow_iso()
    _persist_state(state, channels_file)
    clear_workspace_active_job(state.workspace_id, state.job_id)
    append_job_event(state.job_id, "completed")


async def _ensure_initialized(
    state: MemoryRebuildJobState,
    channels_file: MemoryRebuildChannelsFile,
) -> int:
    deleted_paragraphs = 0
    cutoff = datetime.fromisoformat(state.snapshot.cutoff) if state.snapshot.cutoff else None
    if not state.checkpoints.snapshot_built or not state.checkpoints.channels_initialized:
        # 建快照时按当时的闸定下这次重建要不要回放绑定频道，落盘后不再变：闸开时聊天记忆
        # 在域分区里，由「记忆」页按频道 / 实例重建，工作区重建只管工作区自己那一份。
        # 闸开时不查频道表，快照里的频道数与消息数都是 0。
        state.include_channels = not is_domain_scope_enabled()
        state.status = RebuildJobStatus.INITIALIZING
        state.phase = RebuildJobPhase.SNAPSHOT
        state.started_at = state.started_at or utcnow_iso()
        channels: dict[str, MemoryRebuildChannelState] = {}
        total_messages = 0
        if state.include_channels:
            workspace_channels = await DBChatChannel.filter(workspace_id=state.workspace_id).order_by("id")
            for channel in workspace_channels:
                start_cursor = await _find_last_message_db_id_before_cutoff(channel.chat_key, cutoff)
                upper_bound = await _find_latest_message_db_id(channel.chat_key)
                total = await _count_channel_messages(channel.chat_key, start_cursor, upper_bound)
                channels[channel.chat_key] = MemoryRebuildChannelState(
                    status=RebuildChannelStatus.COMPLETED if total == 0 else RebuildChannelStatus.PENDING,
                    message_count_total=total,
                    message_count_processed=0 if total > 0 else total,
                    cursor_start_db_id=start_cursor,
                    cursor_current_db_id=start_cursor,
                    cursor_upper_bound_db_id=upper_bound,
                )
                total_messages += total
        channels_file.channels = channels
        state.snapshot = RebuildSnapshot(
            cutoff=state.snapshot.cutoff,
            channel_count=len(channels),
            message_count_total=total_messages,
            semantic_log_count_total=await _count_semantic_logs(state.workspace_id, cutoff),
        )
        state.checkpoints.snapshot_built = True
        state.checkpoints.channels_initialized = True
        state.progress.total_channels = len(channels)
        _refresh_progress(state, channels_file)
        write_job_snapshot(state.job_id, state.snapshot)
        _persist_state(state, channels_file)
        append_job_event(state.job_id, "snapshot_built", channels=len(channels), messages=total_messages)

    if _job_cancel_requested(state):
        _mark_cancelled(state, channels_file)
        return deleted_paragraphs

    if not state.checkpoints.memory_cleared:
        state.phase = RebuildJobPhase.CLEAR_MEMORY
        state.progress.phase_percent = 0.3
        _persist_state(state, channels_file)
        deleted_paragraphs = await _reset_workspace_structured_memory(state.workspace_id)
        state.checkpoints.memory_cleared = True
        state.progress.phase_percent = 1.0
        _persist_state(state, channels_file)
        append_job_event(state.job_id, "memory_cleared", paragraphs_deleted=deleted_paragraphs)
    return deleted_paragraphs


async def _resolve_log_scope(source_chat_key: str | None, cache: dict[str, tuple[str, int]]) -> tuple[str, int]:
    """把一条 CC 通讯日志的来源频道换算成隔离标签 `(实例标识, 人设标识)`。

    CC 结果有两条来源：控制台里用户直发（`source_chat_key == "__user__"`，不属于任何实例），
    以及 `cc_workspace` 插件从某个频道委托出去的任务（`source_chat_key` 就是该频道的
    `chat_key`，见插件里的 `task_id = chat_key`）。

    后者必须带上实例标识：重建会把这类日志**重新沉淀成语义记忆**，落成空串就等于把实例 A
    频道里 CC 产出的结论变成对该工作区所有实例可见——检索侧的实例过滤永远会放行空串
    （`LEGACY_INSTANCE_KEY`，为存量数据留的口子）。也就是说一次「清空并重建记忆库」会**制造出**
    改造前并不存在的跨实例记忆。

    人设标识是同一件事的另一半，而且它**没有**空串那样的兜底：落成 0（无人设档）时，
    绑了人设的频道从此检索不到这批重建出来的记忆，一次重建就把它们变成孤儿。
    两维一起解析、一起缓存，不给"只改了一半"留位置。

    人设取的是**重建那一刻**频道生效的人设——日志行上没有记录当时的人设，没有第二个来源。

    控制台直发的日志（`__user__`，以及空串/None 这两种"调用处本来就写成 `__user__`"的
    同义输入）落进 `CONSOLE_ONLY_PRESET_ID`：与 `persist_cc_task_memory` 的收口一致，
    重建出来的这批结论同样不进任何群或私聊的召回。频道行找不到时仍然落 `("", 0)`——
    那是"不知道归属"，与控制台身份是两回事，不能混成一档。
    """
    key = (source_chat_key or "").strip()
    if not key or key == CONSOLE_USER_CHAT_KEY:
        return "", CONSOLE_ONLY_PRESET_ID
    if key in cache:
        return cache[key]
    channel = await DBChatChannel.get_or_none(chat_key=key)
    resolved = ((channel.instance_key or ""), await resolve_preset_id(channel)) if channel is not None else ("", 0)
    cache[key] = resolved
    return resolved


async def _find_request_log_for(workspace_id: int, reply_log: DBWorkspaceCommLog) -> DBWorkspaceCommLog | None:
    """给一条 CC 回复找回它对应的请求日志。

    只按 `task_id` 取 `.first()` 是不够的：`task_id` **不是每个任务一个**——
    `cc_workspace` 插件写的是 `f"cc_delegate:{chat_key}"`（每频道恒定），控制台直发路径
    则**根本不写** `task_id`（整个工作区的这批日志全是 NULL）。两种情况下 `.first()` 拿到的
    都是该频道/该工作区**最早**的那条请求，于是重放出来的每一条语义记忆都带着第一个任务的
    正文——摘要与正文对不上，而且不报错。

    所以先在同一 `task_id` 下取「插入顺序上紧挨在这条回复之前」的那条请求；取不到再回落到
    原来的 `.first()`，保证不会比改造前少沉淀任何一条。

    判据用自增主键而不是 `create_time`：`create_time` 是 `auto_now_add`，同一批日志的时间戳
    完全可能落在同一个刻度上，一旦相等，"取最近一条"就退化成"取 id 最大的那条"——也就是
    整批都配到**最后**一个任务上（第一版就是这么写的，实测三条记忆的摘要全是第 3 个任务）。
    """
    for direction in ("USER_TO_CC", "NA_TO_CC"):
        nearest = (
            await DBWorkspaceCommLog.filter(
                workspace_id=workspace_id,
                task_id=reply_log.task_id,
                direction=direction,
                id__lt=reply_log.id,
            )
            .order_by("-id")
            .first()
        )
        if nearest is not None:
            return nearest
    for direction in ("USER_TO_CC", "NA_TO_CC"):
        fallback = await DBWorkspaceCommLog.filter(
            workspace_id=workspace_id,
            task_id=reply_log.task_id,
            direction=direction,
        ).first()
        if fallback is not None:
            return fallback
    return None


async def _replay_cc_semantic_memories(state: MemoryRebuildJobState, channels_file: MemoryRebuildChannelsFile) -> int:
    if state.checkpoints.semantic_replayed:
        return state.progress.processed_semantic_logs
    state.status = RebuildJobStatus.REPLAYING_SEMANTIC
    state.phase = RebuildJobPhase.REPLAY_SEMANTIC
    _persist_state(state, channels_file)
    cutoff = datetime.fromisoformat(state.snapshot.cutoff) if state.snapshot.cutoff else None
    logs_qs = DBWorkspaceCommLog.filter(workspace_id=state.workspace_id, direction="CC_TO_NA")
    if cutoff is not None:
        logs_qs = logs_qs.filter(create_time__gte=cutoff)
    logs = await logs_qs.order_by("create_time")

    replayed = state.progress.processed_semantic_logs
    scope_cache: dict[str, tuple[str, int]] = {}
    for reply_log in logs[replayed:]:
        if _job_cancel_requested(state):
            _mark_cancelled(state, channels_file)
            return replayed
        if not reply_log.content.strip():
            replayed += 1
            state.progress.processed_semantic_logs = replayed
            state.progress.phase_percent = replayed / max(1, state.snapshot.semantic_log_count_total)
            _persist_state(state, channels_file)
            continue
        task_log = await _find_request_log_for(state.workspace_id, reply_log)
        if task_log is not None and task_log.content.strip():
            log_instance_key, log_preset_id = await _resolve_log_scope(reply_log.source_chat_key, scope_cache)
            await persist_cc_task_memory(
                workspace_id=state.workspace_id,
                task_content=task_log.content,
                result_content=reply_log.content,
                source_chat_key=reply_log.source_chat_key or "__user__",
                # `origin_ref` 必须标识**这一条回复**，不能用 `task_id`：`cc_workspace` 插件写的
                # 是 `task_id=f"cc_delegate:{chat_key}"`，**每个频道恒定**，不是每个任务一个。
                # 拿它当 origin_ref 的话，`persist_cc_task_memory` 的去重会把同一频道的第 2..N
                # 条 CC 结果整批判成"已存在"直接丢掉（实测 3 条委托 → 只落 1 条，而进度计数与
                # 日志照样说 3）。控制台直发的日志 `task_id` 为空，本来走的就是 `str(id)` 这一支，
                # 对它逐字不变；实时链路（`workspaces.py`）用的也是 `str(reply_log.id)`。
                origin_ref=str(reply_log.id),
                event_time=reply_log.create_time,
                instance_key=log_instance_key,
                preset_id=log_preset_id,
            )
        replayed += 1
        state.progress.processed_semantic_logs = replayed
        state.progress.phase_percent = replayed / max(1, state.snapshot.semantic_log_count_total)
        _refresh_progress(state, channels_file)
        _persist_state(state, channels_file)
        await asyncio.sleep(0)

    state.checkpoints.semantic_replayed = True
    state.progress.phase_percent = 1.0
    _persist_state(state, channels_file)
    append_job_event(state.job_id, "semantic_replayed", count=replayed)
    return replayed


async def reset_domain_channel_memory(chat_key: str, *, preset_id: int | None = None) -> int:
    """删除一个频道在域分区里、**当前人设看得见**的结构化记忆，返回删掉的段落数。

    域行的归属有两列：`workspace_id = 0` 与 `origin_chat_key`。段落、关系、实体、episode
    都按这两列定位；「涉及的人」与强化日志没有频道列，只能跟着段落走。

    **别的人设那一份不删**：换人设的约定是「切到另一份，旧的留着、换回来就回来」。重建回放
    只会把记忆写进重建那一刻频道生效的人设，删掉别的人设那一份就再也回放不出来了。
    删的是当前人设名下的行，加上「无人设档」（`NO_PRESET_ID`）的行——检索时无人设档对每个
    人设都可见（`PresetVisible`），留着它们，重建写出的新行就和它们重复。当前就是无人设档时
    只删无人设档。`preset_id` 不传时取频道当前生效的人设；频道行找不到时不按人设过滤（与改造前
    一样）。代价是旧人设时期的对话会按当前人设再沉淀一份——消息表上没有当时的人设，分不出来。

    删的顺序有讲究：先清指向这些段落的强化日志与「涉及的人」，再删关系 / 实体 / episode，
    最后删段落与向量。摘要表不在这里删——重建会依次写出新版本，旧版本本来就只保留最近几份。

    **好感里程碑不在删除范围内**：它们不是从消息沉淀出来的，重建回放不出来，删了就永远
    没了。里程碑是「这段关系怎么走到今天的」唯一的一份记录，而重建只该重放对话。
    排除条件写进同一个段落查询，强化日志的子查询、「涉及的人」、段落删除与返回的计数因此
    共用一个判据——分开写迟早有一处漏掉，那处漏掉的就是「删了一半」。人设条件同理，关系 /
    实体 / episode 也用同一份 `row_filter`。
    """
    if preset_id is None:
        channel = await DBChatChannel.filter(chat_key=chat_key).first()
        if channel is not None:
            preset_id = await resolve_preset_id(channel)
    row_filter: dict[str, object] = {"workspace_id": 0, "origin_chat_key": chat_key}
    if preset_id is not None:
        row_filter["preset_id__in"] = sorted({preset_id, NO_PRESET_ID})
    paragraph_query = DBMemParagraph.filter(**row_filter).exclude(origin_kind=OriginKind.AFFECTION)
    paragraph_ids: list[int] = await paragraph_query.values_list("id", flat=True)

    # 强化日志没有 origin_chat_key，只有 target_type + target_id；能按段落定位的只有这一档。
    await DBMemReinforcementLog.filter(
        workspace_id=0,
        target_type=TargetType.PARAGRAPH,
        target_id__in=Subquery(paragraph_query.values("id")),
    ).delete()
    await DBMemRelation.filter(**row_filter).delete()
    await DBMemEntity.filter(**row_filter).delete()
    await DBMemEpisode.filter(**row_filter).delete()
    # 「涉及的人」走子查询而不是把段落 ID 拼成 `IN (...)`：段落一多会超过驱动的参数上限。
    await DBMemParagraphPerson.filter(paragraph_id__in=Subquery(paragraph_query.values("id"))).delete()
    await paragraph_query.delete()
    if paragraph_ids:
        await memory_qdrant_manager.delete_paragraphs(paragraph_ids)
    return len(paragraph_ids)


async def _advance_live_cursor_after_rebuild(chat_key: str, upper_bound: int) -> None:
    """频道重建完成后推进实时游标；失败只告警，不让整个重建任务失败

    推不动的后果是恢复后这段消息被再沉淀一遍（重复记忆），比让一个已经完成的重建任务
    以失败收尾更容易处理：重复的段落可以再重建一次清掉。
    """
    try:
        await advance_consolidation_cursor(chat_key, upper_bound)
    except Exception as e:
        logger.warning(
            f"重建完成后推进实时沉淀游标失败，恢复后这段消息可能被重复沉淀: chat_key={chat_key}, "
            f"upper_bound={upper_bound}, error={e}",
        )


async def _wait_for_retry(is_cancelled: Callable[[], bool], seconds: float) -> bool:
    """等待重试间隔，期间每 `REBUILD_CANCEL_POLL_SECONDS` 秒查一次取消。

    返回 True 表示等待期间收到了取消请求。不用一个长 `asyncio.sleep`：那样取消要等到
    整段间隔结束（最长两分钟）才生效。
    """
    loop = asyncio.get_running_loop()
    deadline = loop.time() + max(0.0, seconds)
    while True:
        if is_cancelled():
            return True
        remaining = deadline - loop.time()
        if remaining <= 0:
            return False
        await asyncio.sleep(min(REBUILD_CANCEL_POLL_SECONDS, remaining))


async def _domain_channel_refusal(chat_key: str) -> str | None:
    """这个频道现在不能做域行重建的原因（给人看的整句）；`None` 表示可以

    与按实例重建跳过聊天记忆关着的频道是同一条规则：关着时沉淀器每一批都直接跳过，重建
    只会删掉旧记忆、一条也写不回来。判在删除之前，运维命令、后台按钮、按实例与随工作区
    重建四条路都走这里。
    """
    channel = await DBChatChannel.filter(chat_key=chat_key).first()
    if channel is None:
        return "找不到这个频道，没有删除任何记忆"
    if not await is_memory_enabled_for_channel(channel):
        return (
            "这个频道的聊天记忆已关闭：重建只会删掉旧记忆、一条也写不回来，所以没有动它。"
            "要重建请先打开这个频道的聊天记忆；只想清掉旧记忆请用删除 / 清理"
        )
    return None


async def domain_channel_rebuild_refusal(chat_key: str) -> str | None:
    """发起前先问一次：这个频道现在不能做域行重建的原因；`None` 表示可以

    后台接口在起后台任务之前调它，关着聊天记忆时直接把原因还给发起方（4xx），不先回一个
    「已开始」再让任务以失败收尾。与 `rebuild_domain_channel` 删除之前的那道判断是同一条规则，
    任务里那道仍在（发起到开跑之间开关可能又变了）。
    """
    return await _domain_channel_refusal(chat_key)


async def _wait_for_live_consolidation(chat_key: str, is_cancelled: Callable[[], bool]) -> str:
    """等这个频道在途的那一批实时沉淀结束；返回 "idle" / "cancelled" / "timeout"

    调用前必须已经把频道登记进 `_domain_channel_rebuilds`：调度器在登记「正在跑」之前会再查
    一次重建标记（中间没有让出点），登记之后就不会再有新的一批开始，这里只需等手上那一批。
    不等的话，那一批在重建删完、回放完之后才返回，会写出一段与重建重复的段落，再把实时游标
    改回它自己那一批的末尾，重建回放过的后几条消息又被沉淀一遍。
    """
    from nekro_agent.services.memory.scheduler import memory_scheduler

    loop = asyncio.get_running_loop()
    deadline = loop.time() + max(0.0, REBUILD_LIVE_BATCH_WAIT_SECONDS)
    logged = False
    while memory_scheduler.is_consolidation_running(chat_key):
        if is_cancelled():
            return "cancelled"
        remaining = deadline - loop.time()
        if remaining <= 0:
            return "timeout"
        if not logged:
            logger.info(f"频道还有一批实时沉淀在跑，等它结束再开始重建: chat_key={chat_key}")
            logged = True
        await asyncio.sleep(min(REBUILD_CANCEL_POLL_SECONDS, remaining))
    return "idle"


def _live_wait_timeout_text() -> str:
    return (
        f"这个频道的实时沉淀等了 {int(REBUILD_LIVE_BATCH_WAIT_SECONDS)} 秒还没结束，这次没有删除任何记忆；"
        "稍后再重建"
    )


@dataclass(frozen=True)
class RebuildProbeOutcome:
    """删旧域行之前试调沉淀模型的结果"""

    ok: bool
    # 失败时的原因代码：临时故障是 `consolidator._classify_llm_failure` 的分类，
    # 其余是沉淀跳过原因（parse_failed / provider_refusal）
    reason: str | None = None
    # 临时故障（鉴权、限流、超时、5xx），值得原地重试
    transient: bool = False


async def probe_rebuild_model(chat_key: str, *, start_after_db_id: int, upper_bound: int) -> RebuildProbeOutcome:
    """拿回放的第一批试调一次沉淀模型：只调模型、解析回复，不写库、不动游标与摘要

    重建的第一步是删旧域行。沉淀模型整体不可用（Key 失效、额度耗尽、中转站挂掉、换成了
    不输出 JSON 的模型）时先删后放，就是把旧记忆删光、一条也写不回来；按实例重建会把整个
    实例逐个频道清空。先试一次，不行就什么都不删。

    取频道、人设、参与者代号的顺序与 `EpisodicConsolidator.consolidate` 一致，这样试调发出的
    提示词与回放第一批时一样。内容被拦（content_blocked）说明模型应答了，算试调通过。
    对话文本太短的批次不会调模型，往后最多看 `REBUILD_PROBE_MAX_BATCHES` 批。
    """
    consolidator = EpisodicConsolidator(0)
    channel = await consolidator._load_channel(chat_key)
    if channel is not None:
        try:
            consolidator.channel_config = await channel.get_effective_config()
        except Exception as e:
            logger.warning(f"重建试调读取频道记忆配置失败，按全局配置试调: chat_key={chat_key}, error={e}")
            consolidator.channel_config = None
    await consolidator.load_persona_context(chat_key)

    cursor = start_after_db_id
    for _ in range(max(1, REBUILD_PROBE_MAX_BATCHES)):
        messages = await consolidator._fetch_messages(
            chat_key,
            max_message_db_id=upper_bound or None,
            start_after_db_id=cursor,
        )
        if not messages:
            break
        await consolidator._prepare_batch_participants(messages)
        try:
            parsed = await consolidator._extract_memories(messages, chat_key=chat_key)
        except ConsolidationBatchSkipped as e:
            if e.reason == "content_blocked":
                return RebuildProbeOutcome(ok=True)
            return RebuildProbeOutcome(ok=False, reason=e.reason)
        except ConsolidationBatchFailed as e:
            return RebuildProbeOutcome(ok=False, reason=e.reason, transient=True)
        except Exception as e:  # noqa: BLE001 - 与 consolidate 兜底一致：认不出的异常按临时故障处理
            logger.warning(f"重建试调沉淀模型出现未分类异常: chat_key={chat_key}, error={e}")
            return RebuildProbeOutcome(ok=False, reason="unhandled_exception", transient=True)
        if parsed.model_replied:
            return RebuildProbeOutcome(ok=True)
        cursor = messages[-1].id
    return RebuildProbeOutcome(ok=True)


async def _probe_with_retries(
    chat_key: str,
    *,
    start_after_db_id: int,
    upper_bound: int,
    is_cancelled: Callable[[], bool],
    on_retry: Callable[[str], None],
) -> RebuildProbeOutcome | None:
    """试调，临时故障按回放批次的同一套间隔原地重试；等待期间被取消返回 None"""
    attempt = 0
    while True:
        outcome = await probe_rebuild_model(chat_key, start_after_db_id=start_after_db_id, upper_bound=upper_bound)
        if outcome.ok or not outcome.transient or attempt >= len(REBUILD_TRANSIENT_RETRY_DELAYS):
            return outcome
        delay = REBUILD_TRANSIENT_RETRY_DELAYS[attempt]
        attempt += 1
        on_retry(f"试调沉淀模型失败，{delay:.0f} 秒后重试（{outcome.reason}）")
        logger.warning(
            f"记忆重建试调沉淀模型失败，原地重试: chat_key={chat_key}, attempt={attempt}, "
            f"delay={delay:.1f}s, reason={outcome.reason}",
        )
        if await _wait_for_retry(is_cancelled, delay):
            return None


def _probe_failure_text(outcome: RebuildProbeOutcome) -> str:
    if outcome.transient:
        return (
            f"删旧记忆之前试调沉淀模型失败（{outcome.reason}，重试后仍不行），旧记忆没有动；"
            "检查沉淀模型组的 Key、额度或中转站后再重建"
        )
    return (
        f"删旧记忆之前试调沉淀模型：{describe_skip_reason(outcome.reason)}，旧记忆没有动；"
        "检查沉淀模型组的配置与输出后再重建"
    )


async def _consolidate_batch_with_retries(
    workspace_id: int,
    chat_key: str,
    *,
    before_cursor: int,
    upper_bound: int,
    channel_state: MemoryRebuildChannelState,
    is_cancelled: Callable[[], bool],
    on_state_change: Callable[[], None],
) -> ConsolidationResult | None:
    """回放一批，临时故障原地重试。

    重试用尽时返回最后一次结果（`failed_reason` 非空），由调用方把这个频道标成失败；
    等待期间被取消时返回 None。
    """
    attempt = 0
    while True:
        consolidation = await consolidate_workspace(
            workspace_id,
            chat_key,
            max_message_db_id=upper_bound or None,
            start_after_db_id=before_cursor,
            persist_progress=False,
        )
        if not consolidation.failed_reason:
            return consolidation
        if attempt >= len(REBUILD_TRANSIENT_RETRY_DELAYS):
            return consolidation

        delay = REBUILD_TRANSIENT_RETRY_DELAYS[attempt]
        attempt += 1
        channel_state.last_error = consolidation.failed_reason
        on_state_change()
        logger.warning(
            f"记忆重建批次临时失败，原地重试: chat_key={chat_key}, attempt={attempt}, "
            f"delay={delay:.1f}s, reason={consolidation.failed_reason}",
        )
        if await _wait_for_retry(is_cancelled, delay):
            return None


async def _run_channel_batches(
    chat_key: str,
    channel_state: MemoryRebuildChannelState,
    *,
    workspace_id_for_rows: int,
    is_cancelled: Callable[[], bool],
    on_state_change: Callable[[], None],
) -> tuple[int, int, bool]:
    """按批回放一个频道，返回（已处理消息数, 新建段落数, 是否被取消）。

    三种失败都在这里收口：

    - 临时故障（`failed_reason` 非空）原地重试，仍失败就把频道标 `FAILED`；
    - 单条记忆写库失败（`errors` 非空但 `failed_reason` 为空）只记 warning 与 `last_error`，
      游标已推进，照常前进；
    - 没有前进（没取到消息或游标没动）把频道标 `FAILED`；沉淀给了跳过原因的（比如回放中途
      频道记忆被关掉）把原因写进 `last_error`。

    后两种与第一种一样只影响这个频道：调用方接着处理下一个频道。

    被沉淀判为跳过的批次（解析失败、内容被拦、供应商拒答）游标照样前进，但要计数：全部批次
    都被跳过时一条新记忆都没写出来，频道按失败收尾并写明原因，不能报成「重建完成」。
    """
    total_messages_processed = 0
    total_paragraphs_created = 0

    while True:
        if is_cancelled():
            return total_messages_processed, total_paragraphs_created, True

        before_cursor = channel_state.cursor_current_db_id
        upper_bound = channel_state.cursor_upper_bound_db_id
        if upper_bound <= before_cursor or channel_state.message_count_total <= channel_state.message_count_processed:
            _finish_channel(channel_state)
            on_state_change()
            break

        channel_state.status = RebuildChannelStatus.RUNNING
        channel_state.last_batch_started_at = utcnow_iso()
        on_state_change()

        consolidation = await _consolidate_batch_with_retries(
            workspace_id_for_rows,
            chat_key,
            before_cursor=before_cursor,
            upper_bound=upper_bound,
            channel_state=channel_state,
            is_cancelled=is_cancelled,
            on_state_change=on_state_change,
        )
        if consolidation is None:
            return total_messages_processed, total_paragraphs_created, True

        if consolidation.failed_reason:
            channel_state.status = RebuildChannelStatus.FAILED
            channel_state.last_error = consolidation.failed_reason
            channel_state.retry_count += 1
            on_state_change()
            break

        next_cursor = max(before_cursor, consolidation.last_processed_message_db_id)
        if consolidation.errors:
            channel_state.last_error = "; ".join(consolidation.errors)
            logger.warning(
                f"记忆重建批次有单条写库失败，照常前进: chat_key={chat_key}, errors={channel_state.last_error}",
            )

        if consolidation.messages_processed <= 0 or next_cursor <= before_cursor:
            channel_state.status = RebuildChannelStatus.FAILED
            channel_state.last_error = (
                f"回放停下了：{describe_skip_reason(consolidation.skipped_reason)}"
                if consolidation.skipped_reason
                else "rebuild batch finished without forward progress"
            )
            channel_state.retry_count += 1
            on_state_change()
            break

        channel_state.cursor_current_db_id = next_cursor
        channel_state.message_count_processed = min(
            channel_state.message_count_total,
            channel_state.message_count_processed + consolidation.messages_processed,
        )
        channel_state.last_batch_finished_at = utcnow_iso()
        channel_state.replayed_batches += 1
        if consolidation.skipped_reason:
            channel_state.skipped_batches += 1
            channel_state.last_skip_reason = consolidation.skipped_reason
            logger.warning(
                f"记忆重建有一批被沉淀跳过: chat_key={chat_key}, reason={consolidation.skipped_reason}, "
                f"skipped={channel_state.skipped_batches}/{channel_state.replayed_batches}",
            )
        if not consolidation.errors:
            channel_state.last_error = None
        total_messages_processed += consolidation.messages_processed
        total_paragraphs_created += consolidation.paragraphs_created
        on_state_change()

        if (
            channel_state.cursor_current_db_id >= upper_bound
            or channel_state.message_count_processed >= channel_state.message_count_total
        ):
            _finish_channel(channel_state)
            channel_state.last_batch_finished_at = utcnow_iso()
            on_state_change()
            break
        await asyncio.sleep(0.05)

    return total_messages_processed, total_paragraphs_created, False


def _finish_channel(channel_state: MemoryRebuildChannelState) -> None:
    """回放走到上界时给频道定终态：全部批次都被跳过算失败，否则算完成"""
    replayed = channel_state.replayed_batches
    if replayed > 0 and channel_state.skipped_batches >= replayed:
        channel_state.status = RebuildChannelStatus.FAILED
        channel_state.last_error = (
            f"回放的 {replayed} 批全部被沉淀跳过（{describe_skip_reason(channel_state.last_skip_reason)}），"
            "没有写出任何新记忆；检查沉淀模型组的配置与输出后再重建"
        )
        return
    channel_state.status = RebuildChannelStatus.COMPLETED


async def _rebuild_one_channel(
    state: MemoryRebuildJobState,
    channels_file: MemoryRebuildChannelsFile,
    chat_key: str,
    channel_state: MemoryRebuildChannelState,
    *,
    workspace_id_for_rows: int,
) -> tuple[int, int]:
    """回放一个频道并落下频道级结果；失败只影响这个频道。"""

    def is_cancelled() -> bool:
        return _job_cancel_requested(state)

    def on_state_change() -> None:
        _refresh_progress(state, channels_file)
        _persist_state(state, channels_file)

    processed, created, cancelled = await _run_channel_batches(
        chat_key,
        channel_state,
        workspace_id_for_rows=workspace_id_for_rows,
        is_cancelled=is_cancelled,
        on_state_change=on_state_change,
    )
    if cancelled:
        _mark_cancelled(state, channels_file)
        return processed, created

    if channel_state.status == RebuildChannelStatus.FAILED:
        if chat_key not in state.failed_channels:
            state.failed_channels.append(chat_key)
        _persist_state(state, channels_file)
        append_job_event(
            state.job_id,
            "channel_failed",
            chat_key=chat_key,
            reason=channel_state.last_error or "",
        )
        logger.warning(
            f"记忆重建的某个频道失败，继续下一个频道: job={state.job_id}, chat_key={chat_key}, "
            f"reason={channel_state.last_error}",
        )
    else:
        # 实时游标推到重建覆盖到的最后一条：否则调度器恢复后会把这段消息再沉淀一遍。
        await _advance_live_cursor_after_rebuild(chat_key, channel_state.cursor_upper_bound_db_id)
        # 续跑时上一个进程可能已经把这个频道记进失败列表，这一轮成功了就要撤掉，
        # 否则任务统计里会留下一个其实已经完成的频道。
        if chat_key in state.failed_channels:
            state.failed_channels = [item for item in state.failed_channels if item != chat_key]
            _persist_state(state, channels_file)
        append_job_event(
            state.job_id,
            "channel_completed",
            chat_key=chat_key,
            processed=channel_state.message_count_processed,
            total=channel_state.message_count_total,
        )
    return processed, created


async def _rebuild_channels(
    state: MemoryRebuildJobState,
    channels_file: MemoryRebuildChannelsFile,
) -> tuple[int, int]:
    # 快照时闸是开的（聊天记忆在域分区里）：这个任务不回放频道，频道状态、沉淀游标与
    # 域行都不动。没频道可回放时连 status / phase 都不改，收尾统计也不受影响。
    if not state.include_channels:
        return 0, 0

    state.status = RebuildJobStatus.REBUILDING_CHANNELS
    state.phase = RebuildJobPhase.CHANNEL_BATCH
    _persist_state(state, channels_file)

    gate_open = is_domain_scope_enabled()
    total_messages_processed = 0
    total_paragraphs_created = 0

    for chat_key, channel_state in channels_file.channels.items():
        needs_domain_reset = (
            gate_open
            and not channel_state.domain_reset_done
            and channel_state.message_count_processed == 0
        )
        if channel_state.status == RebuildChannelStatus.COMPLETED and not needs_domain_reset:
            continue
        if _job_cancel_requested(state):
            _mark_cancelled(state, channels_file)
            return total_messages_processed, total_paragraphs_created

        state.current_chat_key = chat_key
        _persist_state(state, channels_file)

        # 闸开时频道记忆写域分区（分区 0），闸关时仍写频道绑定的工作区。
        workspace_id_for_rows = 0 if gate_open else state.workspace_id
        processed = 0
        created = 0
        registered = False
        if gate_open:
            if chat_key in _domain_channel_rebuilds:
                # 「记忆」页 / 按实例 / 运维命令正在重建这个频道（升级前开始、升级后续跑的旧任务，
                # 或跑到一半闸被打开的任务才会走到这里）。不删也不回放：两边交错写同一份域行就是
                # 重复段落，后删的一方还会删掉先跑的刚写出的行。登记也不能动，那是对方的。
                _skip_workspace_channel(
                    state,
                    channels_file,
                    chat_key,
                    channel_state,
                    "这个频道正由别的重建任务处理（记忆页、按实例重建或运维命令），本次工作区重建跳过它，"
                    "没有删除也没有回放",
                )
                continue
            # 判完立刻登记，中间不能有让出点；只摘自己登记的那一个。
            _domain_channel_rebuilds.add(chat_key)
            registered = True
        try:
            if gate_open:
                skip_text, cancelled = await _precheck_workspace_domain_channel(
                    state,
                    channels_file,
                    chat_key,
                    channel_state,
                    needs_domain_reset=needs_domain_reset,
                )
                if cancelled:
                    _mark_cancelled(state, channels_file)
                    return total_messages_processed, total_paragraphs_created
                if skip_text is not None:
                    _skip_workspace_channel(state, channels_file, chat_key, channel_state, skip_text)
                    continue

            if needs_domain_reset:
                # 每个绑定频道只删一次旧域行，删完立刻落盘标记：续跑时不会再删一次已经写出的
                # 新行。回看窗口里一条消息都没有的频道（快照时已标 COMPLETED）也要删——
                # 重放 0 条是对的，但留着旧域行就等于这次重建没有清掉它的记忆。
                # `message_count_processed == 0` 挡住升级前就开始、已经回放过一部分的任务。
                deleted = await reset_domain_channel_memory(chat_key)
                channel_state.domain_reset_done = True
                _persist_state(state, channels_file)
                append_job_event(
                    state.job_id,
                    "channel_domain_reset",
                    chat_key=chat_key,
                    paragraphs_deleted=deleted,
                )
                logger.info(
                    f"记忆重建已重置频道的域行: job={state.job_id}, chat_key={chat_key}, "
                    f"paragraphs={deleted}",
                )

            if channel_state.status != RebuildChannelStatus.COMPLETED:
                processed, created = await _rebuild_one_channel(
                    state,
                    channels_file,
                    chat_key,
                    channel_state,
                    workspace_id_for_rows=workspace_id_for_rows,
                )
        finally:
            if registered:
                _domain_channel_rebuilds.discard(chat_key)

        total_messages_processed += processed
        total_paragraphs_created += created
        if state.is_terminal():
            return total_messages_processed, total_paragraphs_created

    return total_messages_processed, total_paragraphs_created


async def _precheck_workspace_domain_channel(
    state: MemoryRebuildJobState,
    channels_file: MemoryRebuildChannelsFile,
    chat_key: str,
    channel_state: MemoryRebuildChannelState,
    *,
    needs_domain_reset: bool,
) -> tuple[str | None, bool]:
    """随工作区重建、闸开时处理一个频道之前的检查；返回（跳过原因, 是否被取消）

    与单频道重建删旧域行之前做的是同一套：聊天记忆关着的不动、等在途的实时沉淀结束、
    要删旧域行的先试调沉淀模型。
    """
    refusal = await _domain_channel_refusal(chat_key)
    if refusal is not None:
        return refusal, False

    def is_cancelled() -> bool:
        return _job_cancel_requested(state)

    waited = await _wait_for_live_consolidation(chat_key, is_cancelled)
    if waited == "cancelled":
        return None, True
    if waited == "timeout":
        return _live_wait_timeout_text(), False

    if needs_domain_reset and channel_state.status != RebuildChannelStatus.COMPLETED:

        def on_retry(text: str) -> None:
            channel_state.last_error = text
            _persist_state(state, channels_file)

        outcome = await _probe_with_retries(
            chat_key,
            start_after_db_id=channel_state.cursor_current_db_id,
            upper_bound=channel_state.cursor_upper_bound_db_id,
            is_cancelled=is_cancelled,
            on_retry=on_retry,
        )
        if outcome is None:
            return None, True
        if not outcome.ok:
            return _probe_failure_text(outcome), False
    return None, False


def _skip_workspace_channel(
    state: MemoryRebuildJobState,
    channels_file: MemoryRebuildChannelsFile,
    chat_key: str,
    channel_state: MemoryRebuildChannelState,
    reason: str,
) -> None:
    """随工作区重建跳过一个频道：不删不回放，记成这个频道失败并写明原因，接着下一个"""
    channel_state.status = RebuildChannelStatus.FAILED
    channel_state.last_error = reason
    if chat_key not in state.failed_channels:
        state.failed_channels.append(chat_key)
    _refresh_progress(state, channels_file)
    _persist_state(state, channels_file)
    append_job_event(state.job_id, "channel_skipped", chat_key=chat_key, reason=reason)
    logger.warning(f"记忆重建跳过一个频道: job={state.job_id}, chat_key={chat_key}, reason={reason}")


async def estimate_domain_channel_rebuild(chat_key: str) -> RebuildEstimate:
    """按回看天数估算一个频道要回放多少消息、大约调几次沉淀模型。"""
    cutoff = _get_rebuild_cutoff()
    start_cursor = await _find_last_message_db_id_before_cutoff(chat_key, cutoff)
    upper_bound = await _find_latest_message_db_id(chat_key)
    message_count = await _count_channel_messages(chat_key, start_cursor, upper_bound)
    batch_size = max(1, int(config.MEMORY_CONSOLIDATION_BATCH_SIZE))
    channel = await DBChatChannel.filter(chat_key=chat_key).first()
    chat_memory_enabled = channel is not None and await is_memory_enabled_for_channel(channel)
    # 有消息可回放时，删旧记忆之前还有一次试调（见 `probe_rebuild_model`）
    estimated_calls = math.ceil(message_count / batch_size) + 1 if message_count > 0 else 0
    return RebuildEstimate(
        chat_key=chat_key,
        message_count=message_count,
        estimated_calls=estimated_calls,
        cutoff=cutoff.isoformat() if cutoff else None,
        chat_memory_enabled=chat_memory_enabled,
    )


async def rebuild_domain_channel(
    chat_key: str,
    *,
    is_cancelled: Callable[[], bool] | None = None,
    on_progress: Callable[[MemoryRebuildChannelState, int], None] | None = None,
) -> MemoryRebuildResult:
    """按频道重建域行：删除旧域行后从回看起点回放到最新消息。

    运维命令与后台「重建频道记忆」共用，不建持久化的任务文件；统计与失败信息随返回值带走。
    重建期间这个频道登记进暂停集合，调度器会挂起它的实时沉淀。闸关时域分区不存在，直接拒绝。

    同一个频道同一时间只跑一个：正在重建（不管是单频道的还是随工作区的）就拒绝。两个回放
    交错写同一份域行，结果是重复段落，而且后跑的那个会把先跑的刚写出的行删掉。

    删旧域行之前依次做三件事，任何一件不过都什么都不删：

    1. 频道聊天记忆关着（或频道不存在）就拒绝，抛 `ValidationError`：关着时沉淀器每一批都
       直接跳过，重建只删不写；
    2. 等这个频道在途的那一批实时沉淀结束（登记暂停之后不会再有新的一批开始），等不到就拒绝；
    3. 有消息可回放时先拿第一批试调沉淀模型（`probe_rebuild_model`，不写库）；模型不可用时
       频道记为失败（`probe_failed`），旧域行原样保留。

    删的只是频道**当前人设**名下的域行（见 `reset_domain_channel_memory`）。

    Args:
        chat_key: 要重建的频道
        is_cancelled: 删除旧域行之前（等实时沉淀、试调重试的间隙里也在问）与每一批之前各问一次。
            删除之前就返回真，则什么都不动；之后返回真，就在批次之间停下（旧域行已经删了，只回放
            了一部分）。两种情况返回值的 `cancelled` 都为真，实时游标都不动
        on_progress: 进度每变一次调一次，参数是频道的回放状态与开始时删掉的旧段落数

    Raises:
        ValidationError: 闸关、频道正在别处重建、频道不存在或聊天记忆关着、等不到实时沉淀结束
    """
    ensure_memory_system_enabled(MemoryOperation.REBUILD)
    if not is_domain_scope_enabled():
        raise ValidationError(reason="记忆域分区未开启")
    if chat_key in _domain_channel_rebuilds:
        raise ValidationError(reason="这个频道正在重建记忆，等它结束后再试")

    # 判完立刻登记，中间不能有让出点：否则两个请求都能通过上面那一条
    _domain_channel_rebuilds.add(chat_key)
    result = MemoryRebuildResult(job_id=f"channel:{chat_key}", channels_total=1)
    cancelled = False
    check_cancelled: Callable[[], bool] = is_cancelled or (lambda: False)
    try:
        refusal = await _domain_channel_refusal(chat_key)
        if refusal is not None:
            raise ValidationError(reason=refusal)

        cutoff = _get_rebuild_cutoff()
        start_cursor = await _find_last_message_db_id_before_cutoff(chat_key, cutoff)
        upper_bound = await _find_latest_message_db_id(chat_key)
        total = await _count_channel_messages(chat_key, start_cursor, upper_bound)
        channel_state = MemoryRebuildChannelState(
            status=RebuildChannelStatus.PENDING,
            message_count_total=total,
            message_count_processed=0,
            cursor_start_db_id=start_cursor,
            cursor_current_db_id=start_cursor,
            cursor_upper_bound_db_id=upper_bound,
        )

        def on_state_change() -> None:
            if on_progress is not None:
                on_progress(channel_state, result.paragraphs_deleted)

        waited = await _wait_for_live_consolidation(chat_key, check_cancelled)
        if waited == "timeout":
            raise ValidationError(reason=_live_wait_timeout_text())

        # 删之前再问一次：上面几次查库都是让出点，取消可能恰好在这里到达。此时停下，旧域行原样
        # 保留；否则会先删光、再在第一批之前停下，这个频道的记忆就空了。
        if waited == "cancelled" or check_cancelled():
            result.cancelled = True
            return result

        if total > 0:

            def on_probe_retry(text: str) -> None:
                channel_state.last_error = text
                on_state_change()

            outcome = await _probe_with_retries(
                chat_key,
                start_after_db_id=start_cursor,
                upper_bound=upper_bound,
                is_cancelled=check_cancelled,
                on_retry=on_probe_retry,
            )
            if outcome is None or check_cancelled():
                result.cancelled = True
                return result
            if not outcome.ok:
                channel_state.status = RebuildChannelStatus.FAILED
                channel_state.last_error = _probe_failure_text(outcome)
                on_state_change()
                logger.warning(
                    f"频道记忆重建试调沉淀模型失败，旧域行未动: chat_key={chat_key}, reason={outcome.reason}",
                )
                result.probe_failed = True
                result.channels_failed = 1
                result.failed_channels = [chat_key]
                result.last_error = channel_state.last_error
                return result

        result.paragraphs_deleted = await reset_domain_channel_memory(chat_key)
        on_state_change()
        processed, created, cancelled = await _run_channel_batches(
            chat_key,
            channel_state,
            workspace_id_for_rows=0,
            is_cancelled=check_cancelled,
            on_state_change=on_state_change,
        )
        if channel_state.status == RebuildChannelStatus.COMPLETED:
            # 同工作区重建：实时游标推到重建覆盖到的最后一条，避免恢复后重复沉淀这段消息。
            # 放在摘掉暂停标记之前：摘掉以后实时沉淀就可能开跑，那时游标必须已经推好。
            await _advance_live_cursor_after_rebuild(chat_key, channel_state.cursor_upper_bound_db_id)
    finally:
        _domain_channel_rebuilds.discard(chat_key)

    result.cancelled = cancelled
    result.messages_processed = processed
    result.episodic_paragraphs_created = created
    result.skipped_batches = channel_state.skipped_batches
    result.last_skip_reason = channel_state.last_skip_reason
    result.channels_completed = 1 if channel_state.status == RebuildChannelStatus.COMPLETED else 0
    if channel_state.status == RebuildChannelStatus.FAILED:
        result.channels_failed = 1
        result.failed_channels = [chat_key]
        result.last_error = channel_state.last_error
    return result


async def rebuild_workspace_memories(job_id: str) -> MemoryRebuildResult:
    state = read_job_state(job_id)
    if state is None:
        raise RuntimeError(f"memory rebuild job not found: {job_id}")
    channels_file = read_job_channels(job_id)
    result = MemoryRebuildResult(job_id=job_id)

    deleted_paragraphs = await _ensure_initialized(state, channels_file)
    result.paragraphs_deleted = deleted_paragraphs
    if state.is_terminal():
        return result

    result.semantic_tasks_replayed = await _replay_cc_semantic_memories(state, channels_file)
    if state.is_terminal():
        return result

    result.messages_processed, result.episodic_paragraphs_created = await _rebuild_channels(state, channels_file)
    if state.is_terminal():
        return result

    state.status = RebuildJobStatus.FINALIZING
    state.phase = RebuildJobPhase.FINALIZE
    state.progress.phase_percent = 0.5
    _persist_state(state, channels_file)
    result.channels_total = len(channels_file.channels)
    result.channels_completed = sum(
        1 for channel in channels_file.channels.values() if channel.status == RebuildChannelStatus.COMPLETED
    )
    result.channels_failed = sum(
        1 for channel in channels_file.channels.values() if channel.status == RebuildChannelStatus.FAILED
    )
    result.failed_channels = list(state.failed_channels)
    # 统计要按这次实际写入的分区算：只有「回放频道」且闸开时，频道回放才写域分区 0、
    # 按频道归属，此时按工作区数会是 0（工作区行刚被清空）。其余情况写完的都是工作区行。
    if state.include_channels and is_domain_scope_enabled():
        bound_chat_keys = list(channels_file.channels)
        result.episodes_created = (
            await DBMemEpisode.filter(workspace_id=0, origin_chat_key__in=bound_chat_keys).count()
            if bound_chat_keys
            else 0
        )
    else:
        result.episodes_created = await DBMemEpisode.filter(workspace_id=state.workspace_id).count()
    _mark_completed(state, channels_file)
    return result


def _schedule_job_runner(job_id: str) -> bool:
    if job_id in _scheduled_jobs:
        return False
    _scheduled_jobs.add(job_id)

    async def _runner() -> None:
        try:
            with exclusive_lock(get_job_lock_path(job_id)) as locked:
                if not locked:
                    return
                state = read_job_state(job_id)
                if state is None or state.is_terminal():
                    return
                if state.cancel_requested and state.status == RebuildJobStatus.QUEUED:
                    _mark_cancelled(state, read_job_channels(job_id))
                    return
                result = await rebuild_workspace_memories(job_id)
                logger.info(
                    "记忆重建完成: workspace={}, job={}, messages={}, episodic={}, semantic={}",
                    state.workspace_id,
                    result.job_id,
                    result.messages_processed,
                    result.episodic_paragraphs_created,
                    result.semantic_tasks_replayed,
                )
        except Exception as e:
            logger.exception(f"工作区记忆重建失败: job={job_id}")
            state = read_job_state(job_id)
            if state is not None and not state.is_terminal():
                _mark_failed(state, code=RebuildFailureCode.UNKNOWN, reason=str(e), channels_file=read_job_channels(job_id))
        finally:
            _scheduled_jobs.discard(job_id)
            _cancel_requested_jobs.discard(job_id)

    asyncio.create_task(_runner())
    return True


def start_workspace_memory_rebuild(
    workspace_id: int,
    *,
    requested_by: str | None = None,
    request_id: str | None = None,
) -> MemoryRebuildStartResult:
    ensure_memory_system_enabled(MemoryOperation.REBUILD)

    cutoff = _get_rebuild_cutoff()
    with exclusive_lock(get_workspace_lock_path(workspace_id)) as locked:
        if not locked:
            index = read_workspace_index(workspace_id)
            active_job_id = index.active_job_id or index.latest_job_id
            if active_job_id:
                state = read_job_state(active_job_id)
                if state is not None:
                    return MemoryRebuildStartResult(
                        job_id=active_job_id,
                        reused=True,
                        status=state.status.value,
                        message="当前工作区已有记忆重建任务在运行，已返回现有任务",
                    )
            raise RuntimeError("workspace rebuild lock busy")

        index = read_workspace_index(workspace_id)
        active_job_id = index.active_job_id
        if active_job_id:
            active_state = read_job_state(active_job_id)
            if active_state is not None and active_state.is_active():
                if active_state.lease_expired():
                    active_state.status = RebuildJobStatus.STALLED
                    active_state.recovery_count += 1
                    write_job_state(active_state)
                    append_job_event(active_job_id, "stalled", recovery_count=active_state.recovery_count)
                    _schedule_job_runner(active_job_id)
                return MemoryRebuildStartResult(
                    job_id=active_job_id,
                    reused=True,
                    status=active_state.status.value,
                    message="当前工作区已有记忆重建任务，已复用现有任务",
                )
            if active_state is None or active_state.is_terminal():
                index.active_job_id = None
                write_workspace_index(index)

        state = create_job_state(
            workspace_id,
            requested_by=requested_by,
            request_id=request_id,
            cutoff=cutoff.isoformat() if cutoff else None,
        )
        update_workspace_active_job(workspace_id, state.job_id)
        _schedule_job_runner(state.job_id)
        return MemoryRebuildStartResult(
            job_id=state.job_id,
            reused=False,
            status=state.status.value,
            message="记忆重建任务已创建",
        )


def cancel_workspace_memory_rebuild(workspace_id: int) -> MemoryRebuildStartResult:
    ensure_memory_system_enabled(MemoryOperation.REBUILD)

    with exclusive_lock(get_workspace_lock_path(workspace_id)) as locked:
        if not locked:
            raise RuntimeError("workspace rebuild lock busy")
        index = read_workspace_index(workspace_id)
        job_id = index.active_job_id
        if not job_id:
            return MemoryRebuildStartResult(job_id="", reused=True, status="idle", message="当前没有运行中的记忆重建任务")
        state = read_job_state(job_id)
        if state is None or state.is_terminal():
            clear_workspace_active_job(workspace_id, job_id)
            return MemoryRebuildStartResult(job_id=job_id, reused=True, status="idle", message="当前没有运行中的记忆重建任务")
        state.cancel_requested = True
        state.status = RebuildJobStatus.CANCEL_REQUESTED
        # 先登记再写盘：正在跑的任务只看自己内存里那份状态，靠登记表才能在下一个检查点看到取消
        # （落盘时也会把文件里的取消合并进去，见 `_absorb_cancel_request`）。
        _cancel_requested_jobs.add(job_id)
        write_job_state(state)
        append_job_event(job_id, "cancel_requested")
        _schedule_job_runner(job_id)
        return MemoryRebuildStartResult(
            job_id=job_id,
            reused=True,
            status=state.status.value,
            message="已请求取消记忆重建任务",
        )


def _build_channel_status_view(chat_key: str, state: MemoryRebuildChannelState) -> MemoryRebuildChannelStatusView:
    ratio = 1.0 if state.message_count_total <= 0 else state.message_count_processed / max(1, state.message_count_total)
    return MemoryRebuildChannelStatusView(
        chat_key=chat_key,
        status=state.status.value,
        upper_bound_message_db_id=state.cursor_upper_bound_db_id,
        initial_cursor_db_id=state.cursor_start_db_id,
        last_cursor_db_id=state.cursor_current_db_id,
        message_count_total=state.message_count_total,
        messages_processed=state.message_count_processed,
        completed=state.status == RebuildChannelStatus.COMPLETED,
        progress_ratio=max(0.0, min(1.0, ratio)),
        last_error=state.last_error,
    )


async def get_workspace_memory_rebuild_status(workspace_id: int) -> MemoryRebuildStatus:
    index = read_workspace_index(workspace_id)
    job_id = index.active_job_id or index.latest_job_id
    if not job_id:
        return MemoryRebuildStatus(workspace_id=workspace_id, is_running=False, status="idle")
    state = read_job_state(job_id)
    if state is None:
        return MemoryRebuildStatus(workspace_id=workspace_id, is_running=False, status="idle")
    channels_file = read_job_channels(job_id)
    _refresh_progress(state, channels_file)
    write_job_state(state)
    channels = [
        _build_channel_status_view(chat_key, channel_state)
        for chat_key, channel_state in channels_file.channels.items()
    ]
    is_running = state.is_active() and state.status != RebuildJobStatus.STALLED
    return MemoryRebuildStatus(
        workspace_id=workspace_id,
        job_id=job_id,
        is_running=is_running,
        status=state.status.value,
        phase=state.phase.value,
        started_at=state.started_at,
        finished_at=state.finished_at,
        cutoff=state.snapshot.cutoff,
        semantic_replayed=state.checkpoints.semantic_replayed,
        cancel_requested=state.cancel_requested,
        current_chat_key=state.current_chat_key,
        last_heartbeat_at=state.last_heartbeat_at,
        failure_code=None if state.failure_code == RebuildFailureCode.NONE else state.failure_code.value,
        failure_reason=state.failure_reason,
        overall_progress_percent=_progress_percent(state.progress.overall_percent),
        total_channels=state.progress.total_channels,
        completed_channels=state.progress.completed_channels,
        total_messages_processed=state.progress.processed_messages,
        include_channels=state.include_channels,
        channels=channels,
    )


async def recover_pending_memory_rebuilds() -> int:
    if not is_memory_system_enabled():
        return 0

    recovered = 0
    for index_path in list_workspace_index_files():
        try:
            index = WorkspaceRebuildIndex.model_validate_json(index_path.read_text(encoding="utf-8"))
        except Exception:
            continue
        active_job_id = index.active_job_id
        if not active_job_id:
            continue
        state = read_job_state(active_job_id)
        if state is None:
            clear_workspace_active_job(index.workspace_id, active_job_id)
            continue
        if state.is_terminal():
            clear_workspace_active_job(index.workspace_id, active_job_id)
            continue
        if state.lease_expired():
            state.status = RebuildJobStatus.STALLED
            state.recovery_count += 1
            write_job_state(state)
            append_job_event(active_job_id, "recovery_scheduled", recovery_count=state.recovery_count)
            if _schedule_job_runner(active_job_id):
                recovered += 1
    if recovered > 0:
        logger.info(f"已恢复未完成的记忆重建任务: {recovered} 个工作区")
    return recovered


def is_workspace_memory_rebuild_running(workspace_id: int) -> bool:
    """判断工作区是否存在正在执行中的记忆重建任务。

    该函数用于兼容仍按旧接口调用的调度链路。当前真实状态来源
    为文件状态机中的 active job 与 job state。
    """

    index = read_workspace_index(workspace_id)
    job_id = index.active_job_id
    if not job_id:
        return False
    state = read_job_state(job_id)
    if state is None:
        return False
    return state.is_active() and state.status != RebuildJobStatus.STALLED
