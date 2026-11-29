"""按实例重建聊天记忆：进程内的任务登记

「记忆」页原本只能按频道重建。一个实例下开着聊天记忆的频道可能有几十个，逐个点一遍
既慢又容易漏，所以这里补一个「按实例重建」：取这个实例的全部频道，逐个串行地走单频道
重建那一条路。

## 为什么只放内存

与按频道重建一样：没有续跑。每个频道的旧域行在它自己的第一步就删了，回放到哪算哪。
把任务写进文件、重启后续跑，需要另外记「每个频道删过没有、回放到哪条」——工作区重建有
那一整套，这里先不搬。代价是进程重启后记录丢失、已重建的频道不受影响、没轮到的保持原样；
发起前的确认框里写明了这一点。

## 上限与复用

每一批都是一次模型调用，同时跑几个实例的重建就是并发的沉淀调用数。全局同时最多
`MAX_RUNNING_INSTANCE_REBUILDS` 个，超过的直接拒绝，不排队（排队意味着关掉页面以后还会
有任务在不知道的时候开始花额度）。同一个实例重复发起时拿回正在跑的那个，不会再起一个。

名额另按租户计：发起方传了 `tenant_key`（平台方 "platform"）时，同一租户同时最多
`MAX_RUNNING_INSTANCE_REBUILDS_PER_TENANT` 个。两个上限默认相等，即仍是全平台共用一个名额，
行为与改造前相同；要让租户之间互不挡，调大全平台上限即可（会增加并发的沉淀调用）。全平台
名额满时的拒绝文案不说是谁占着，占用者写进日志供平台方查。

## 模型不可用就停

每个频道删旧域行之前都会先试调一次沉淀模型（见 `rebuild.probe_rebuild_model`），试调失败
这个频道原样保留。试调失败说明模型整体不可用（Key 失效、额度耗尽、中转站挂掉），后面的
频道也一样会失败，所以整个任务就此停下，没轮到的频道保持原样，不再一个个白等重试。

## 跳过而不是删掉

聊天记忆关着的频道不能回放：回放会把整段对话当新消息重新沉淀，而它本来就不该有记忆。
回看窗口里没有消息的频道更不能重建：单频道重建的第一步就是删旧域行，删完没有消息可回放，
等于把还没过期的旧记忆清空了。正在被别处重建的频道会互相写同一份域行，也要让开。
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Dict, Optional, Tuple

from nekro_agent.core.logger import get_sub_logger
from nekro_agent.models.db_chat_channel import DBChatChannel
from nekro_agent.schemas.errors import ValidationError
from nekro_agent.services.memory import channel_rebuild_jobs, rebuild
from nekro_agent.services.memory.feature_flags import is_memory_enabled_for_channel

logger = get_sub_logger("memory.rebuild")

MAX_RUNNING_INSTANCE_REBUILDS = 1
MAX_RUNNING_INSTANCE_REBUILDS_PER_TENANT = 1
# 跳过明细最多留多少条：一个实例几十个频道，全列出来对话框会很长；计数仍是全量。
MAX_SKIPPED_DETAIL = 20
ERROR_TEXT_LIMIT = 500

STATUS_IDLE = "idle"
STATUS_RUNNING = "running"
STATUS_COMPLETED = "completed"
STATUS_FAILED = "failed"
STATUS_CANCELLED = "cancelled"

# 跳过原因代码。界面按代码翻成人话，认不出的原样显示。
SKIP_MEMORY_DISABLED = "memory_disabled"
SKIP_REBUILD_RUNNING = "rebuild_running"
SKIP_CHANNEL_REBUILD_RUNNING = "channel_rebuild_running"
SKIP_NO_MESSAGES = "no_messages"


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


@dataclass(frozen=True)
class InstanceRebuildSkip:
    """跳过的一个频道与原因"""

    chat_key: str
    reason: str


@dataclass(frozen=True)
class InstanceRebuildEstimate:
    """按实例重建之前的估计：只数，不调模型"""

    channels_total: int
    channels_to_rebuild: int
    channels_to_skip: int
    message_count: int
    estimated_calls: int


@dataclass
class InstanceRebuildJob:
    """一次按实例重建的进度；`task` 只为留住后台任务的引用，不随状态出去"""

    adapter_key: str
    instance_key: str
    requested_by: str
    status: str = STATUS_RUNNING
    started_at: str = field(default_factory=_now)
    finished_at: Optional[str] = None
    channels_total: int = 0
    channels_done: int = 0
    channels_skipped: int = 0
    channels_failed: int = 0
    current_chat_key: Optional[str] = None
    messages_processed: int = 0
    paragraphs_deleted: int = 0
    paragraphs_created: int = 0
    last_error: Optional[str] = None
    skipped_detail: list[InstanceRebuildSkip] = field(default_factory=list)
    cancel_requested: bool = False
    # 发起方所属租户（平台方 "platform"）；没传为 None，只占全平台名额
    tenant_key: Optional[str] = None
    # 某个频道删旧记忆之前试调沉淀模型失败，整个任务就此停下；没轮到的频道数
    aborted_model_unavailable: bool = False
    channels_not_started: int = 0
    task: Optional[asyncio.Task] = field(default=None, repr=False, compare=False)

    @property
    def is_running(self) -> bool:
        return self.status == STATUS_RUNNING

    @property
    def progress_percent(self) -> float:
        """按「已经轮到的频道数」算：比按消息数算稳定（消息数在重建前还在查）"""
        if self.status == STATUS_COMPLETED:
            return 100.0
        if self.channels_total <= 0:
            return 0.0
        processed = self.channels_done + self.channels_skipped + self.channels_failed
        return round(min(100.0, max(0.0, processed * 100.0 / self.channels_total)), 1)


_JobKey = Tuple[str, str]
_jobs: Dict[_JobKey, InstanceRebuildJob] = {}


def get_instance_rebuild(adapter_key: str, instance_key: str) -> Optional[InstanceRebuildJob]:
    """这个实例最近一次由后台发起的重建；没有记录返回 None"""
    return _jobs.get((adapter_key, instance_key))


def running_instance_rebuilds(tenant_key: Optional[str] = None) -> int:
    """正在跑的任务数；传了 `tenant_key` 只数这个租户发起的"""
    return sum(
        1 for job in _jobs.values() if job.is_running and (tenant_key is None or job.tenant_key == tenant_key)
    )


async def _channels(adapter_key: str, instance_key: str) -> list[DBChatChannel]:
    return list(
        await DBChatChannel.filter(adapter_key=adapter_key, instance_key=instance_key).order_by("id"),
    )


async def _channel_skip_reason(channel: DBChatChannel) -> Optional[str]:
    """这个频道这一步不能重建的原因；`None` 表示可以开始

    与真正的重建逐项对应：关着的频道、正在被别处重建的频道都让开；「没有消息」要再查一次
    回看范围，见调用处（估算与执行用的是同一个数法）。
    """
    if not await is_memory_enabled_for_channel(channel):
        return SKIP_MEMORY_DISABLED
    if rebuild.is_domain_channel_rebuild_running(channel.chat_key):
        return SKIP_REBUILD_RUNNING
    running_channel_job = channel_rebuild_jobs.get_channel_rebuild(channel.chat_key)
    if running_channel_job is not None and running_channel_job.is_running:
        return SKIP_CHANNEL_REBUILD_RUNNING
    return None


async def estimate_instance_rebuild(adapter_key: str, instance_key: str) -> InstanceRebuildEstimate:
    """数一数这个实例下有多少频道会重建、会跳过，以及大约几次模型调用

    只读：与真正的重建走同一套跳过规则，但不删任何东西、不调模型。逐频道用
    `estimate_domain_channel_rebuild` 数消息（与单频道重建的预估同一算法）。
    """
    channels = await _channels(adapter_key, instance_key)
    to_rebuild = 0
    to_skip = 0
    message_count = 0
    estimated_calls = 0
    for channel in channels:
        reason = await _channel_skip_reason(channel)
        if reason is None:
            estimate = await rebuild.estimate_domain_channel_rebuild(channel.chat_key)
            if estimate.message_count == 0:
                reason = SKIP_NO_MESSAGES
        if reason is not None:
            to_skip += 1
            continue
        to_rebuild += 1
        message_count += estimate.message_count
        estimated_calls += estimate.estimated_calls
    return InstanceRebuildEstimate(
        channels_total=len(channels),
        channels_to_rebuild=to_rebuild,
        channels_to_skip=to_skip,
        message_count=message_count,
        estimated_calls=estimated_calls,
    )


def start_instance_rebuild(
    adapter_key: str,
    instance_key: str,
    *,
    requested_by: str,
    tenant_key: Optional[str] = None,
) -> tuple[InstanceRebuildJob, bool]:
    """发起一个实例的重建；返回（任务, 是否复用了正在跑的那个）

    不 `await`：从判断到登记之间没有让出点，两个同时到达的请求不会各起一个任务。

    Args:
        tenant_key: 发起方所属租户的名额键（平台方 "platform"）；None 只占全平台名额

    Raises:
        ValidationError: 本租户或全平台同时在重建的实例已到上限
    """
    key: _JobKey = (adapter_key, instance_key)
    existing = _jobs.get(key)
    if existing is not None and existing.is_running:
        return existing, True
    if (
        tenant_key is not None
        and running_instance_rebuilds(tenant_key) >= MAX_RUNNING_INSTANCE_REBUILDS_PER_TENANT
    ):
        raise ValidationError(reason="你这边已经有一个实例在重建记忆，等它结束后再试")
    if running_instance_rebuilds() >= MAX_RUNNING_INSTANCE_REBUILDS:
        _log_slots_full(adapter_key, instance_key, requested_by)
        raise ValidationError(
            reason="已经有一个实例在重建记忆（全平台共用这个名额，不一定是你这边发起的），等它结束后再试",
        )

    job = InstanceRebuildJob(
        adapter_key=adapter_key,
        instance_key=instance_key,
        requested_by=requested_by,
        tenant_key=tenant_key,
    )
    _jobs[key] = job
    job.task = asyncio.create_task(
        _run(job),
        name=f"memory-instance-rebuild:{adapter_key}:{instance_key}",
    )
    logger.info(
        f"实例记忆重建已开始: adapter_key={adapter_key}, instance_key={instance_key}, "
        f"requested_by={requested_by}, tenant={tenant_key}",
    )
    return job, False


def _log_slots_full(adapter_key: str, instance_key: str, requested_by: str) -> None:
    """全平台名额满时把占着的是谁写进日志：拒绝文案不说（不向租户透露别家），平台方查日志能看到"""
    holders = ", ".join(
        f"{job.adapter_key}/{job.instance_key}(by={job.requested_by}, tenant={job.tenant_key}, since={job.started_at})"
        for job in _jobs.values()
        if job.is_running
    )
    logger.info(
        f"实例记忆重建名额已满，拒绝: adapter_key={adapter_key}, instance_key={instance_key}, "
        f"requested_by={requested_by}, running=[{holders}]",
    )


def cancel_instance_rebuild(adapter_key: str, instance_key: str) -> Optional[InstanceRebuildJob]:
    """请求取消；当前频道在批次之间停下，之后的频道不再开始"""
    job = _jobs.get((adapter_key, instance_key))
    if job is not None and job.is_running and not job.cancel_requested:
        job.cancel_requested = True
        logger.info(f"实例记忆重建已请求取消: adapter_key={adapter_key}, instance_key={instance_key}")
    return job


def _record_skip(job: InstanceRebuildJob, chat_key: str, reason: str) -> None:
    job.channels_skipped += 1
    if len(job.skipped_detail) < MAX_SKIPPED_DETAIL:
        job.skipped_detail.append(InstanceRebuildSkip(chat_key=chat_key, reason=reason))


async def _run(job: InstanceRebuildJob) -> None:
    cancelled = False
    try:
        channels = await _channels(job.adapter_key, job.instance_key)
        job.channels_total = len(channels)
        for index, channel in enumerate(channels):
            if job.cancel_requested:
                cancelled = True
                break

            reason = await _channel_skip_reason(channel)
            if reason is None:
                estimate = await rebuild.estimate_domain_channel_rebuild(channel.chat_key)
                if estimate.message_count == 0:
                    # 没有消息可回放：重建会先删掉旧域行，这一删就补不回来了。
                    reason = SKIP_NO_MESSAGES
            if reason is not None:
                _record_skip(job, channel.chat_key, reason)
                continue

            job.current_chat_key = channel.chat_key
            base_messages = job.messages_processed
            base_deleted = job.paragraphs_deleted

            def on_progress(
                state: object,
                paragraphs_deleted: int,
                *,
                _base_messages: int = base_messages,
                _base_deleted: int = base_deleted,
            ) -> None:
                job.messages_processed = _base_messages + int(getattr(state, "message_count_processed", 0) or 0)
                job.paragraphs_deleted = _base_deleted + int(paragraphs_deleted)
                current_error = getattr(state, "last_error", None)
                if current_error:
                    job.last_error = str(current_error)[:ERROR_TEXT_LIMIT]

            try:
                result = await rebuild.rebuild_domain_channel(
                    channel.chat_key,
                    is_cancelled=lambda: job.cancel_requested,
                    on_progress=on_progress,
                )
            except Exception as exc:  # noqa: BLE001 - 后台任务：单个频道失败要记下来，继续下一个
                job.channels_failed += 1
                job.last_error = str(exc)[:ERROR_TEXT_LIMIT]
                logger.warning(
                    f"实例记忆重建中单个频道失败: adapter_key={job.adapter_key}, "
                    f"instance_key={job.instance_key}, chat_key={channel.chat_key}, error={exc}",
                )
                job.current_chat_key = None
                continue

            job.messages_processed = base_messages + int(result.messages_processed)
            job.paragraphs_deleted = base_deleted + int(result.paragraphs_deleted)
            job.paragraphs_created += int(result.episodic_paragraphs_created)
            if result.cancelled:
                # 当前频道停下了：要么停在批次之间（旧域行已经删掉、只回放了一部分），要么取消
                # 在它删旧域行之前就到了（什么都没动）。两种情况后面的频道都不再开始。
                cancelled = True
                job.current_chat_key = None
                break
            if result.channels_failed:
                job.channels_failed += 1
                job.last_error = str(result.last_error or "未知原因")[:ERROR_TEXT_LIMIT]
                if result.probe_failed:
                    # 删旧记忆之前试调沉淀模型就失败了（这个频道没动）：模型整体不可用，后面的频道
                    # 一样会失败，继续只是每个频道白等一轮重试。停下，没轮到的保持原样。
                    job.aborted_model_unavailable = True
                    job.channels_not_started = len(channels) - index - 1
                    job.last_error = (
                        f"沉淀模型不可用，已停止：{result.last_error or '试调失败'}；"
                        f"剩下 {job.channels_not_started} 个频道没有开始，记忆保持原样"
                    )[:ERROR_TEXT_LIMIT]
                    logger.warning(
                        f"实例记忆重建试调沉淀模型失败，停止后续频道: adapter_key={job.adapter_key}, "
                        f"instance_key={job.instance_key}, chat_key={channel.chat_key}, "
                        f"not_started={job.channels_not_started}",
                    )
                    job.current_chat_key = None
                    break
            else:
                job.channels_done += 1
            job.current_chat_key = None
    except asyncio.CancelledError:
        job.status = STATUS_CANCELLED
        job.finished_at = _now()
        raise
    except Exception as exc:  # noqa: BLE001 - 后台任务：失败要落在记录上，而不是变成没人接的异常
        job.status = STATUS_FAILED
        job.last_error = str(exc)[:ERROR_TEXT_LIMIT]
        job.finished_at = _now()
        logger.warning(
            f"实例记忆重建失败: adapter_key={job.adapter_key}, instance_key={job.instance_key}, error={exc}",
        )
        return

    job.finished_at = _now()
    if cancelled:
        job.status = STATUS_CANCELLED
    elif job.aborted_model_unavailable:
        job.status = STATUS_FAILED
    elif job.channels_failed > 0 and job.channels_done == 0:
        # 全部试过的频道都失败才算整体失败；只跳过（没开记忆 / 没有消息）不是失败。
        job.status = STATUS_FAILED
    else:
        job.status = STATUS_COMPLETED
    logger.info(
        f"实例记忆重建结束: adapter_key={job.adapter_key}, instance_key={job.instance_key}, "
        f"status={job.status}, done={job.channels_done}, skipped={job.channels_skipped}, "
        f"failed={job.channels_failed}, processed={job.messages_processed}, "
        f"deleted={job.paragraphs_deleted}, created={job.paragraphs_created}",
    )


def reset_instance_rebuilds() -> None:
    """清空全部记录（测试用；不取消在跑的任务）"""
    _jobs.clear()


__all__ = [
    "MAX_RUNNING_INSTANCE_REBUILDS",
    "MAX_RUNNING_INSTANCE_REBUILDS_PER_TENANT",
    "MAX_SKIPPED_DETAIL",
    "SKIP_CHANNEL_REBUILD_RUNNING",
    "SKIP_MEMORY_DISABLED",
    "SKIP_NO_MESSAGES",
    "SKIP_REBUILD_RUNNING",
    "STATUS_CANCELLED",
    "STATUS_COMPLETED",
    "STATUS_FAILED",
    "STATUS_IDLE",
    "STATUS_RUNNING",
    "InstanceRebuildEstimate",
    "InstanceRebuildJob",
    "InstanceRebuildSkip",
    "cancel_instance_rebuild",
    "estimate_instance_rebuild",
    "get_instance_rebuild",
    "reset_instance_rebuilds",
    "running_instance_rebuilds",
    "start_instance_rebuild",
]
