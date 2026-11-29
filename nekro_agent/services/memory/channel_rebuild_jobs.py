"""后台发起的单频道记忆重建：进程内的任务登记

`rebuild.rebuild_domain_channel` 是一个要跑很久的协程（一批一次模型调用）。后台接口不能等它
跑完才返回，所以在这里起成后台任务，并记下进度供轮询。

## 为什么只放内存

单频道重建没有续跑：旧域行在第一步就删了，回放到哪算哪。把任务写进文件、重启后续跑，需要
另外记「删过了没有、回放到哪条」——工作区重建有那一整套，这里先不搬。代价是进程重启后记录
丢失、只重建了一半的频道要人再跑一次；发起前的确认框里写明了这一点。

## 上限

每一批都是一次模型调用，同时跑的任务数就是并发的沉淀调用数。全平台同一时间最多
`MAX_RUNNING_CHANNEL_REBUILDS` 个，超过的直接拒绝，不排队（排队意味着关掉页面以后还会有
任务在不知道的时候开始花额度）。同一个频道同一时间只有一个，再点一次拿到的是正在跑的那个。

名额另按租户计：发起方传了 `tenant_key`（平台方是 "platform"）时，同一租户同时最多
`MAX_RUNNING_CHANNEL_REBUILDS_PER_TENANT` 个。两个上限默认相等，即仍是全平台共用名额，行为
与改造前相同；要让租户之间互不挡，调大全平台上限即可（会增加并发的沉淀调用）。全平台名额满时
的拒绝文案不说是谁占着。
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Dict, Optional

from nekro_agent.core.logger import get_sub_logger
from nekro_agent.schemas.errors import ValidationError
from nekro_agent.services.memory import rebuild
from nekro_agent.services.memory.rebuild_state_store import MemoryRebuildChannelState

logger = get_sub_logger("memory.rebuild")

MAX_RUNNING_CHANNEL_REBUILDS = 2
MAX_RUNNING_CHANNEL_REBUILDS_PER_TENANT = 2
# 结束了的任务留多少条供查看；超出时丢最早结束的
MAX_FINISHED_CHANNEL_REBUILDS = 50
ERROR_TEXT_LIMIT = 500

STATUS_IDLE = "idle"
STATUS_RUNNING = "running"
STATUS_COMPLETED = "completed"
STATUS_FAILED = "failed"
STATUS_CANCELLED = "cancelled"


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


@dataclass
class ChannelRebuildJob:
    """一次单频道重建的进度；`task` 只为留住后台任务的引用，不随状态出去"""

    chat_key: str
    requested_by: str
    status: str = STATUS_RUNNING
    started_at: str = field(default_factory=_now)
    finished_at: Optional[str] = None
    message_count_total: int = 0
    messages_processed: int = 0
    paragraphs_deleted: int = 0
    paragraphs_created: int = 0
    last_error: Optional[str] = None
    cancel_requested: bool = False
    # 发起方所属租户（平台方 "platform"）；没传为 None，只占全平台名额
    tenant_key: Optional[str] = None
    # 回放中被沉淀判为跳过的批次数与最近一次原因（全部被跳过时任务记为失败）
    skipped_batches: int = 0
    last_skip_reason: Optional[str] = None
    # 删旧记忆之前试调沉淀模型就失败了：任务失败，但旧记忆原样保留
    probe_failed: bool = False
    task: Optional[asyncio.Task] = field(default=None, repr=False, compare=False)

    @property
    def is_running(self) -> bool:
        return self.status == STATUS_RUNNING

    @property
    def progress_percent(self) -> float:
        if self.status == STATUS_COMPLETED:
            return 100.0
        if self.message_count_total <= 0:
            return 0.0
        return round(min(100.0, max(0.0, self.messages_processed * 100.0 / self.message_count_total)), 1)


_jobs: Dict[str, ChannelRebuildJob] = {}


def get_channel_rebuild(chat_key: str) -> Optional[ChannelRebuildJob]:
    """这个频道最近一次由后台发起的重建；没有记录返回 None"""
    return _jobs.get(chat_key)


def running_channel_rebuilds(tenant_key: Optional[str] = None) -> int:
    """正在跑的任务数；传了 `tenant_key` 只数这个租户发起的"""
    return sum(
        1 for job in _jobs.values() if job.is_running and (tenant_key is None or job.tenant_key == tenant_key)
    )


def _drop_old_finished() -> None:
    finished = sorted(
        (job for job in _jobs.values() if not job.is_running),
        key=lambda job: job.finished_at or "",
    )
    for job in finished[: max(0, len(finished) - MAX_FINISHED_CHANNEL_REBUILDS)]:
        _jobs.pop(job.chat_key, None)


def start_channel_rebuild(
    chat_key: str,
    *,
    requested_by: str,
    tenant_key: Optional[str] = None,
) -> tuple[ChannelRebuildJob, bool]:
    """发起一个频道的重建；返回（任务, 是否复用了正在跑的那个）

    不 `await`：从判断到登记之间没有让出点，两个同时到达的请求不会各起一个任务。

    Args:
        tenant_key: 发起方所属租户的名额键（平台方 "platform"）；None 只占全平台名额

    Raises:
        ValidationError: 这个频道正随别的重建在跑，或同时在跑的任务已到上限
    """
    existing = _jobs.get(chat_key)
    if existing is not None and existing.is_running:
        return existing, True
    if rebuild.is_domain_channel_rebuild_running(chat_key):
        # 不是后台发起的那一种：工作区重建正处理到这个频道，或运维命令在跑
        raise ValidationError(reason="这个频道正在重建记忆（随工作区重建或运维命令），等它结束后再试")
    if tenant_key is not None and running_channel_rebuilds(tenant_key) >= MAX_RUNNING_CHANNEL_REBUILDS_PER_TENANT:
        raise ValidationError(
            reason=f"你这边同时在重建的频道已经有 {MAX_RUNNING_CHANNEL_REBUILDS_PER_TENANT} 个，等其中一个结束后再试",
        )
    if running_channel_rebuilds() >= MAX_RUNNING_CHANNEL_REBUILDS:
        _log_slots_full(chat_key, requested_by)
        raise ValidationError(
            reason=(
                f"同时在重建的频道已经有 {MAX_RUNNING_CHANNEL_REBUILDS} 个（全平台共用这些名额，"
                "不一定是你这边发起的），等其中一个结束后再试"
            ),
        )

    job = ChannelRebuildJob(chat_key=chat_key, requested_by=requested_by, tenant_key=tenant_key)
    _jobs[chat_key] = job
    job.task = asyncio.create_task(_run(job), name=f"memory-channel-rebuild:{chat_key}")
    logger.info(f"单频道记忆重建已开始: chat_key={chat_key}, requested_by={requested_by}, tenant={tenant_key}")
    return job, False


def _log_slots_full(chat_key: str, requested_by: str) -> None:
    """全平台名额满时把占着的是谁写进日志：拒绝文案不说（不向租户透露别家），平台方查日志能看到"""
    holders = ", ".join(
        f"{job.chat_key}(by={job.requested_by}, tenant={job.tenant_key}, since={job.started_at})"
        for job in _jobs.values()
        if job.is_running
    )
    logger.info(f"单频道记忆重建名额已满，拒绝: chat_key={chat_key}, requested_by={requested_by}, running=[{holders}]")


def cancel_channel_rebuild(chat_key: str) -> Optional[ChannelRebuildJob]:
    """请求取消；当前这一批跑完后在批次之间停下。没有在跑的任务时原样返回记录（可能是 None）"""
    job = _jobs.get(chat_key)
    if job is not None and job.is_running and not job.cancel_requested:
        job.cancel_requested = True
        logger.info(f"单频道记忆重建已请求取消: chat_key={chat_key}")
    return job


async def _run(job: ChannelRebuildJob) -> None:
    def on_progress(state: MemoryRebuildChannelState, paragraphs_deleted: int) -> None:
        job.message_count_total = int(state.message_count_total)
        job.messages_processed = int(state.message_count_processed)
        job.paragraphs_deleted = int(paragraphs_deleted)
        # 跳过计数是后加的字段，按可选读（与按实例重建的进度回调同一写法）
        job.skipped_batches = int(getattr(state, "skipped_batches", 0) or 0)
        job.last_skip_reason = getattr(state, "last_skip_reason", None)
        if state.last_error:
            job.last_error = str(state.last_error)[:ERROR_TEXT_LIMIT]

    try:
        result = await rebuild.rebuild_domain_channel(
            job.chat_key,
            is_cancelled=lambda: job.cancel_requested,
            on_progress=on_progress,
        )
    except asyncio.CancelledError:
        job.status = STATUS_CANCELLED
        job.finished_at = _now()
        raise
    except Exception as exc:  # noqa: BLE001 - 后台任务：失败要落在记录上，而不是变成没人接的异常
        job.status = STATUS_FAILED
        job.last_error = str(exc)[:ERROR_TEXT_LIMIT]
        job.finished_at = _now()
        logger.warning(f"单频道记忆重建失败: chat_key={job.chat_key}, error={exc}")
        _drop_old_finished()
        return

    job.paragraphs_deleted = int(result.paragraphs_deleted)
    job.messages_processed = int(result.messages_processed)
    job.paragraphs_created = int(result.episodic_paragraphs_created)
    job.skipped_batches = int(result.skipped_batches)
    job.last_skip_reason = result.last_skip_reason
    job.probe_failed = bool(result.probe_failed)
    if result.cancelled:
        job.status = STATUS_CANCELLED
    elif result.channels_failed:
        job.status = STATUS_FAILED
        job.last_error = str(result.last_error or "未知原因")[:ERROR_TEXT_LIMIT]
    else:
        job.status = STATUS_COMPLETED
        # 部分批次被沉淀跳过仍算完成，但要让人看得到：这几批的消息没有沉淀出记忆
        job.last_error = (
            f"有 {job.skipped_batches} 批被沉淀跳过（{rebuild.describe_skip_reason(job.last_skip_reason)}），"
            "这几批的消息没有写出记忆"
            if job.skipped_batches > 0
            else None
        )
    job.finished_at = _now()
    logger.info(
        f"单频道记忆重建结束: chat_key={job.chat_key}, status={job.status}, "
        f"deleted={job.paragraphs_deleted}, processed={job.messages_processed}, created={job.paragraphs_created}, "
        f"skipped_batches={job.skipped_batches}",
    )
    _drop_old_finished()


def reset_channel_rebuilds() -> None:
    """清空全部记录（测试用；不取消在跑的任务）"""
    _jobs.clear()


__all__ = [
    "MAX_FINISHED_CHANNEL_REBUILDS",
    "MAX_RUNNING_CHANNEL_REBUILDS",
    "MAX_RUNNING_CHANNEL_REBUILDS_PER_TENANT",
    "STATUS_CANCELLED",
    "STATUS_COMPLETED",
    "STATUS_FAILED",
    "STATUS_IDLE",
    "STATUS_RUNNING",
    "ChannelRebuildJob",
    "cancel_channel_rebuild",
    "get_channel_rebuild",
    "reset_channel_rebuilds",
    "running_channel_rebuilds",
    "start_channel_rebuild",
]
