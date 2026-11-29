"""记忆召回预取：在正式一轮之前就把贵的那几步跑起来

## 为什么

记忆注入要先规划（可能是一次模型调用）、再检索（远程 embedding）、再让筛选模型看一遍，
三步都在主请求之前串行执行，其中筛选一项的中位数就有好几秒。它们需要的输入——频道、
最近的消息、频道配置——在消息一进来时就已经确定，不必等防抖、读配置、插件、世界书这些
步骤做完再开始。

## 怎么做

这里只管任务的生死：每个频道最多一个预取任务，登记在进程内的表里。

- 防抖开始后过一段宽限（`DEBOUNCE_GRACE_RATIO`，见 `message_service._debounce_task`）投机开跑；
  宽限内再来消息只重置计时，宽限过后再来消息就取消旧的、等新的宽限过完再开跑。
- 正式一轮组装提示词时（`round_prompt.build_round_prompt`）再开一个，它先读一遍最近消息：
  与防抖时那个的消息指纹一致、且那个没有失败，就直接等它的结果；否则取消它，自己从头算。
- 历史渲染走到记忆那一步时取走（`take`）登记的任务，比对这一轮实际读到的消息指纹与设置签名，
  一致才用。两样都在规划之前就发布，对不上立刻丢弃，不必等规划、检索、筛选跑完。
- 用上与没用上都写进这一轮的分段计时（INFO）：用上时写明结果出自防抖还是组装时开跑、预取一共
  跑了多久；没用上时写明原因与白等的时间，后面「记忆准备」等分段只剩当场计算的部分。

真正的计算与比对在 `services/agent/templates/history.py`（`load_prefetch_inputs` 与
`compute_prefetch`）里，与不预取时走的是同一批函数。预取只做不依赖本轮令牌的纯计算：
规划、检索、按「下一轮」预估冷却后的候选池去问筛选模型。冷却过滤、本轮筛选结论缓存、
本轮记录与编译都留在正式一轮里用本轮令牌做；正式一轮的候选池与预估的不一致时当场重问。

## 不泄漏

- 任务在调用方上下文的拷贝里跑（正式一轮本身也是从同一处拷出来的），只清掉计时器；
  规划、检索、筛选三处各自声明的用量归属与不预取时相同。
- 频道重置、一轮结束（无论成败）、进程关闭时取消；没用上的结果随之丢弃。
- 任务里的任何异常都只让这一次预取作废，取用方按「没有预取」处理。
"""

from __future__ import annotations

import asyncio
import contextvars
import time
from dataclasses import dataclass, field
from typing import Any, Dict, Optional

from nekro_agent.core.config import config
from nekro_agent.core.logger import get_sub_logger

logger = get_sub_logger("memory.recall_prefetch")

# 结果超过这么久就不再使用：正常情况下防抖加组装只有几秒，等这么久说明中间发生了别的事。
MAX_AGE_SECONDS = 120.0

# 防抖开跑点的宽限：防抖开始后先等防抖时长的这么一段再开跑。宽限内来了新消息只重置计时、不发任何
# 请求；连着来几条消息时只在最后一条的宽限过完才开跑一次，不会每条都开一次规划、检索、筛选再被取消。
DEBOUNCE_GRACE_RATIO = 0.5

# 来源：防抖开始时投机开跑 / 正式一轮开始时兜底
ORIGIN_DEBOUNCE = "debounce"
ORIGIN_ROUND = "round"

# 预取没被用上的原因（写进 `PrefetchHandle.discard_reason`，也写进分段计时日志）
DISCARD_STALE = "过期"
DISCARD_MESSAGES = "消息与本轮不一致"
DISCARD_SETTINGS = "设置与本轮不一致"
DISCARD_FAILED = "预取失败"
DISCARD_EMPTY = "预取没有结果"


def _new_future() -> "asyncio.Future[Any]":
    return asyncio.get_running_loop().create_future()


def _publish(future: "asyncio.Future[Any]", value: Any) -> None:
    if not future.done():
        try:
            future.set_result(value)
        except RuntimeError:
            # 事件循环已经关了（进程收尾）：没有人还能等它
            pass


@dataclass(eq=False)
class PrefetchHandle:
    """一个频道的一次预取

    Attributes:
        chat_key: 频道。
        origin: `debounce` 或 `round`。
        channel: 正式一轮开跑时直接用那一轮的频道对象；防抖时为 `None`，由任务自己读。
        predecessor: 正式一轮开跑时接手的那个防抖预取；消息指纹一致就直接用它的结果。
        fingerprint: 最近消息的指纹，读完消息就发布；失败或被取消时为 `None`。
        signature: 设置签名，规划之前就发布（见 `history.compute_prefetch`）；失败、被取消或
            没走到计算段时为 `None`。
        result_origin: 结果实际出自哪一次预取的来源：沿用了防抖那一份时是 `debounce`。
        result_seconds: 产出结果的那次预取从开跑到算完共多久（秒）。
        discard_reason: `wait_result` 没交出结果时的原因（见 `DISCARD_*`）；交出了结果时为空。
    """

    chat_key: str
    origin: str
    channel: Any = None
    predecessor: Optional["PrefetchHandle"] = None
    started_at: float = field(default_factory=time.monotonic)
    task: Optional["asyncio.Task[Any]"] = None
    fingerprint: "asyncio.Future[Any]" = field(default_factory=_new_future)
    signature: "asyncio.Future[Any]" = field(default_factory=_new_future)
    result_origin: str = ""
    result_seconds: Optional[float] = None
    discard_reason: str = ""

    def publish_fingerprint(self, value: Any) -> None:
        _publish(self.fingerprint, value)

    def publish_signature(self, value: Any) -> None:
        _publish(self.signature, value)

    def cancel(self) -> None:
        """取消任务（连同它接手的那个）；已经结束的不受影响"""
        if self.task is not None and not self.task.done():
            try:
                self.task.cancel()
            except RuntimeError:
                pass
        # 任务还没跑起来就被取消时没人会再写指纹与签名，这里补上，免得等它的人一直等
        self.publish_fingerprint(None)
        self.publish_signature(None)
        predecessor = self.predecessor
        self.predecessor = None
        if predecessor is not None:
            predecessor.cancel()

    def is_stale(self) -> bool:
        return time.monotonic() - self.started_at > MAX_AGE_SECONDS

    def failed(self) -> bool:
        task = self.task
        return task is not None and task.done() and (task.cancelled() or task.exception() is not None)


_handles: Dict[str, PrefetchHandle] = {}


def is_enabled() -> bool:
    """开关开着、记忆系统总开关也开着时才预取

    记忆总开关关着时任何一种模式都不会注入记忆，这里同步判掉，连读库都省了。频道级的
    开关、工作区与「上一轮被拦」由任务里与正式一轮相同的前置判定处理。
    """
    return bool(getattr(config, "MEMORY_RECALL_PREFETCH", False)) and bool(
        getattr(config, "MEMORY_ENABLE_SYSTEM", False)
    )


def start(chat_key: str, *, origin: str, channel: Any = None) -> Optional[PrefetchHandle]:
    """为这个频道开跑一次预取；开关关着或没有运行中的事件循环时返回 `None`

    同一频道已有的预取：防抖来源的直接取消（新消息让它作废）；正式一轮来源的把它记成
    `predecessor`，由新任务比对消息指纹后决定接着等它还是取消它。
    """
    if not chat_key or not is_enabled():
        return None
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return None
    previous = _handles.pop(chat_key, None)
    if previous is not None and (origin != ORIGIN_ROUND or previous.failed() or previous.is_stale()):
        previous.cancel()
        previous = None
    handle = PrefetchHandle(chat_key=chat_key, origin=origin, channel=channel, predecessor=previous)
    # 上下文照常拷一份：正式一轮本来就跑在从这里（防抖）或从组装入口拷出来的上下文里，
    # 两边看到的上下文变量一致（数据库连接、用量归属都一样）。唯一要去掉的是计时器，见 `_run`。
    handle.task = asyncio.get_running_loop().create_task(
        _run(handle),
        name=f"memory-recall-prefetch:{origin}",
        context=contextvars.copy_context(),
    )
    handle.task.add_done_callback(lambda task, h=handle: _on_done(h, task))
    _handles[chat_key] = handle
    return handle


def take(chat_key: str) -> Optional[PrefetchHandle]:
    """取走这个频道登记的预取；取走之后由取用方负责收尾（用完或丢弃都要 `cancel()`）"""
    handle = _handles.pop(chat_key, None)
    if handle is None:
        return None
    if not is_enabled():
        handle.cancel()
        return None
    return handle


def cancel(chat_key: str) -> None:
    """取消并丢弃这个频道登记的预取（频道重置、一轮收尾时用）"""
    handle = _handles.pop(chat_key, None)
    if handle is not None:
        handle.cancel()


def discard(chat_key: str, handle: Optional[PrefetchHandle]) -> None:
    """一轮组装收尾：这一轮开的预取没被取走时取消它；别人后来登记的不动"""
    if handle is None:
        return
    if _handles.get(chat_key) is handle:
        _handles.pop(chat_key, None)
    handle.cancel()


def cancel_all() -> None:
    """进程关闭时取消全部预取"""
    handles = list(_handles.values())
    _handles.clear()
    for handle in handles:
        handle.cancel()


def pending_count() -> int:
    """登记着的预取数（测试与排查用）"""
    return len(_handles)


_ANY_SIGNATURE: Any = object()


def _discard(handle: PrefetchHandle, reason: str) -> None:
    handle.discard_reason = reason
    logger.debug(f"记忆预取没用上，本轮当场计算: chat_key={handle.chat_key}, origin={handle.origin}, reason={reason}")


async def wait_result(handle: PrefetchHandle, fingerprint: Any, *, signature: Any = _ANY_SIGNATURE) -> Any:
    """等这个预取的结果；没交出结果时返回 `None`，原因写进 `handle.discard_reason`

    先只等指纹（读完最近消息就有），对不上就立刻取消；传了 `signature` 时接着等设置签名（规划
    之前就有），对不上同样立刻取消。两项都不必等规划、检索、筛选跑完。过期、失败、被取消时也
    返回 `None`。
    """
    handle.discard_reason = ""
    if handle.is_stale():
        handle.cancel()
        _discard(handle, DISCARD_STALE)
        return None
    task = handle.task
    await asyncio.wait({handle.fingerprint})
    prefetched_fingerprint = handle.fingerprint.result()
    if prefetched_fingerprint is None:
        # 读输入时就失败了、被取消了，或者前置判定没过：任务马上就会结束，等它一下以便分清原因
        if task is not None:
            await asyncio.wait({task})
        handle.cancel()
        _discard(handle, DISCARD_FAILED if handle.failed() else DISCARD_EMPTY)
        return None
    if prefetched_fingerprint != fingerprint:
        handle.cancel()
        _discard(handle, DISCARD_MESSAGES)
        return None
    if signature is not _ANY_SIGNATURE:
        await asyncio.wait({handle.signature})
        prefetched_signature = handle.signature.result()
        # `None`：任务没走到计算段（失败或被取消），下面等任务时按失败处理
        if prefetched_signature is not None and prefetched_signature != signature:
            handle.cancel()
            _discard(handle, DISCARD_SETTINGS)
            return None
    if task is None:
        _discard(handle, DISCARD_EMPTY)
        return None
    await asyncio.wait({task})
    if task.cancelled() or task.exception() is not None:
        _discard(handle, DISCARD_FAILED)
        return None
    return task.result()


async def _run(handle: PrefetchHandle) -> Any:
    """预取任务本体：读输入 → 发布指纹 → 接手前一个或自己算"""
    from nekro_agent.services.agent import stage_clock
    from nekro_agent.services.agent.templates import history

    # 拷来的上下文里可能带着这一轮的计时器：后台任务里的分段不能记进正式一轮的计时。
    # 这一步只改本任务自己那份上下文。
    stage_clock.stop()
    try:
        inputs = await history.load_prefetch_inputs(handle.chat_key, handle.channel)
    except BaseException:
        handle.publish_fingerprint(None)
        raise
    handle.publish_fingerprint(inputs.fingerprint if inputs is not None else None)
    if inputs is None:
        _cancel_predecessor(handle)
        return None

    predecessor = handle.predecessor
    if predecessor is not None:
        adopted = await _adopt(predecessor, inputs.fingerprint, handle)
        if adopted is not None:
            handle.predecessor = None
            handle.result_origin = predecessor.result_origin or predecessor.origin
            handle.result_seconds = predecessor.result_seconds
            logger.debug(f"记忆预取沿用防抖时开跑的结果: chat_key={handle.chat_key}")
            return adopted
        _cancel_predecessor(handle)
    result = await history.compute_prefetch(inputs, on_signature=handle.publish_signature)
    handle.result_origin = handle.origin
    handle.result_seconds = time.monotonic() - handle.started_at
    return result


async def _adopt(predecessor: PrefetchHandle, fingerprint: Any, successor: PrefetchHandle) -> Any:
    """前一个预取的消息指纹与这次一致、且它成功产出了结果时返回那份结果，否则返回 `None`

    指纹一致时把前一个的设置签名转发给 `successor`，等 `successor` 的取用方可以照样提前比签名。
    沿用失败、`successor` 自己算时再发布一次也无妨：先发布的那个生效，最后取用时还会拿结果里的
    签名再核一遍。
    """
    if predecessor.is_stale():
        return None
    await asyncio.wait({predecessor.fingerprint})
    if predecessor.fingerprint.result() != fingerprint:
        return None
    task = predecessor.task
    if task is None:
        return None
    await asyncio.wait({predecessor.signature})
    if predecessor.signature.result() is not None:
        successor.publish_signature(predecessor.signature.result())
    await asyncio.wait({task})
    if task.cancelled() or task.exception() is not None:
        return None
    return task.result()


def _cancel_predecessor(handle: PrefetchHandle) -> None:
    predecessor = handle.predecessor
    handle.predecessor = None
    if predecessor is not None:
        predecessor.cancel()


def _on_done(handle: PrefetchHandle, task: "asyncio.Task[Any]") -> None:
    handle.publish_fingerprint(None)
    handle.publish_signature(None)
    if task.cancelled():
        return
    error = task.exception()
    if error is not None:
        # 取走异常：预取失败只让这一次作废，不让 asyncio 在任务被回收时再报一遍
        # INFO 只记异常类型（正文可能带上游返回的原文），正文留在 DEBUG
        logger.info(
            f"记忆预取失败，本轮按没有预取处理: chat_key={handle.chat_key}, origin={handle.origin}, "
            f"error={type(error).__name__}"
        )
        logger.debug(f"记忆预取失败详情: chat_key={handle.chat_key}, error={type(error).__name__}: {error}")


def reset_prefetches() -> None:
    """清空登记表并取消全部任务，仅供测试使用"""
    cancel_all()


__all__ = [
    "DEBOUNCE_GRACE_RATIO",
    "DISCARD_EMPTY",
    "DISCARD_FAILED",
    "DISCARD_MESSAGES",
    "DISCARD_SETTINGS",
    "DISCARD_STALE",
    "MAX_AGE_SECONDS",
    "ORIGIN_DEBOUNCE",
    "ORIGIN_ROUND",
    "PrefetchHandle",
    "cancel",
    "cancel_all",
    "discard",
    "is_enabled",
    "pending_count",
    "reset_prefetches",
    "start",
    "take",
    "wait_result",
]
