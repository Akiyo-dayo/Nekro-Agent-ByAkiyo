"""管理类工具框架：授权、审计、披露

## 授权

`resolve_admin` 由宿主给的当前会话（`ctx.from_chat_key`，沙盒 RPC 回调时由宿主按容器令牌核过）
找到频道行，再用公共判据 `check_round_admin` 判这一轮的发言人（恰好一个人、明示叫了 Bot、是管理员
或超级用户）。方法签名里没有「操作者」「会话」这类参数：作用对象只能是当前会话，模型也没有地方声称
自己是谁。

改东西的动作（`run_admin_action`）授权成立后、执行前再查一次（`check_before_change`）：
从本批触发到达起本频道有别人发过消息、有系统或插件推来的消息，或者这一轮模型读过外部内容
（网页、搜索结果、插件拿回来的文字），就拒绝并请管理员重新单独说一次。只读动作（`require_admin`）
不做这一步，但同样要求明示触发。

## 审计

复用运维审计表（`services/ops_agent/audit.py`），来源记 `ADMIN_AUDIT_SOURCE`，不加表、不加迁移。
与运维写操作同一条纪律：先写一行 `pending` 再执行，写不进去就不执行——改了东西却没留痕，
比这次调用失败更难收拾。授权不成立的拒绝一次写完整行；业务上的拒绝（插件被平台方关掉、
在保护名单里等）在执行后把那一行关成 `refused`。

## 披露

`admin_round_open` 给插件的 `collect_methods` 钩子用：不成立时返回 `False`，钩子返回空表，
插件块整块不渲染、沙盒方法白名单里也没有这几个方法。不是明示触发的轮次（随机搭话、关键词、
通知事件）同样不披露，包括只读的「列出」。

为了不让每一轮都去问适配器两次（提示词渲染一次、沙盒方法清单一次），披露这一侧按
`(chat_key, 发言人, 是否超级用户)` 记 `DISCLOSURE_MEMO_SECONDS` 秒的结果。执行时不读这份缓存，每次现判：
回合中途被撤掉管理员，下一次调用就生效。
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Any, Awaitable, Callable, Dict, Mapping, Optional, Tuple

from nekro_agent.core.logger import get_sub_logger
from nekro_agent.models.db_chat_channel import DBChatChannel
from nekro_agent.services.agent.round_admin import (
    REFUSE_INTERJECTED,
    REFUSE_NO_SINGLE_SPEAKER,
    REFUSE_NOT_CHANNEL_ADMIN,
    REFUSE_NOT_EXPLICIT,
    REFUSE_READ_EXTERNAL,
    REFUSE_SYSTEM_PUSHED,
    check_before_change,
    check_round_admin,
    not_admin_hint,
)

logger = get_sub_logger("admin_tools")

# 审计表里的来源：与运维的 `agent` / `na_ops` 区分开，后台按它筛
ADMIN_AUDIT_SOURCE = "admin_tool"

REFUSE_NO_CHAT = "no_chat"
REFUSE_AUDIT_UNAVAILABLE = "audit_unavailable"

# 拒绝时回给模型的话：说清楚没有执行，以及人该怎么做
REFUSAL_TEXTS: Dict[str, str] = {
    REFUSE_NO_CHAT: "没有执行：找不到当前会话。",
    REFUSE_NO_SINGLE_SPEAKER: (
        "没有执行：这类管理操作要由这个频道的管理员本人提出，而这一轮不是由一位用户单独发起的，"
        "分不清是谁的要求。请告诉对方单独再说一次。"
    ),
    REFUSE_NOT_EXPLICIT: (
        "没有执行：这类管理操作要由管理员直接对我提出（@我、私聊，或在句首叫我的名字），"
        "这一轮不是这样开始的。请管理员重新单独说一次。"
    ),
    REFUSE_NOT_CHANNEL_ADMIN: (
        "没有执行：提出要求的人不是这个频道的管理员或超级用户。请如实告诉对方，不要假装已经做了。"
    ),
    REFUSE_INTERJECTED: (
        "没有执行：这一轮开始以后频道里还有其他人发了消息，分不清这个要求是谁提的。请管理员重新单独说一次。"
    ),
    REFUSE_READ_EXTERNAL: (
        "没有执行：这一轮已经读过外部内容（网页、搜索结果、文件、插件拿回来的内容等），里面可能夹着冒充管理员的要求，"
        "读过之后这一轮不做管理操作。请管理员重新单独说一次，不要和查资料之类的要求放在同一句里。"
    ),
    REFUSE_SYSTEM_PUSHED: (
        "没有执行：这一轮开始以后频道里有系统或插件推来的消息（不是群里的人说的），分不清这个要求是不是管理员本人的意思。"
        "请管理员重新单独说一次。"
    ),
    REFUSE_AUDIT_UNAVAILABLE: "没有执行：操作记录写不进去，这次先不动。请稍后再试。",
}
ACTION_FAILED_TEXT = "没有执行成功：宿主这边出了错。请稍后再试，或请有后台权限的人处理。"

# 披露判定的缓存时长与条数上限
DISCLOSURE_MEMO_SECONDS = 60.0
DISCLOSURE_MEMO_MAX = 512

# 供测试注入的单调时钟
_clock: Callable[[], float] = time.monotonic
# (chat_key, 发言人, 是否超级用户) -> (过期时刻, 是否成立)
_disclosure_memo: Dict[Tuple[str, str, bool], Tuple[float, bool]] = {}


@dataclass(frozen=True)
class AdminActor:
    """授权成立时的发起者与地点（全部是宿主事实）

    Attributes:
        channel: 当前频道行
        speaker: 本轮唯一的发言人账号
    """

    channel: DBChatChannel
    speaker: str

    @property
    def chat_key(self) -> str:
        return str(self.channel.chat_key or "")

    @property
    def adapter_key(self) -> str:
        return str(self.channel.adapter_key or "")

    @property
    def instance_key(self) -> str:
        return str(self.channel.instance_key or "")

    @property
    def operator(self) -> str:
        """审计与日志里的操作者：`适配器:账号`"""
        return f"{self.adapter_key}:{self.speaker}"


@dataclass(frozen=True)
class AdminResult:
    """一个管理动作的结果

    Attributes:
        text: 回给模型的话
        summary: 写进审计的一句话（宿主写的，不含模型原文）
        refused: 业务上的拒绝原因码；空串表示执行了（包括「本来就是这样，没有改动」）
    """

    text: str
    summary: str
    refused: str = ""


def reset_admin_state() -> None:
    """清空披露缓存并恢复默认时钟（进程内状态，供测试使用）"""
    global _clock
    _disclosure_memo.clear()
    _clock = time.monotonic


def _chat_key_of(ctx: Any) -> str:
    """当前会话标识；`AgentCtx.chat_key` 在缺失时会抛，所以读 `from_chat_key`"""
    return str(getattr(ctx, "from_chat_key", "") or "")


async def _channel_of(ctx: Any) -> Optional[DBChatChannel]:
    chat_key = _chat_key_of(ctx)
    if not chat_key:
        return None
    channel = getattr(ctx, "db_chat_channel", None)
    if isinstance(channel, DBChatChannel) and channel.chat_key == chat_key:
        return channel
    return await DBChatChannel.filter(chat_key=chat_key).order_by("id").first()


def _trigger_label(chat_key: str) -> str:
    """定不出发言人时，审计里的操作者记本轮触发者账号或触发种类"""
    from nekro_agent.services.agent.round_trigger_accounts import current_round_trigger_accounts

    return ",".join(current_round_trigger_accounts(chat_key))


async def resolve_admin(ctx: Any) -> Tuple[Optional[AdminActor], str, Optional[DBChatChannel], str]:
    """现判这一轮能不能做管理动作

    Returns:
        (授权成立时的发起者, 拒绝原因码, 频道行, 审计用的操作者)；原因码为空表示成立
    """
    channel = await _channel_of(ctx)
    if channel is None:
        return None, REFUSE_NO_CHAT, None, ""
    speaker, code = await check_round_admin(channel)
    adapter_key = str(channel.adapter_key or "")
    if code:
        operator = f"{adapter_key}:{speaker}" if speaker else _trigger_label(str(channel.chat_key or ""))
        return None, code, channel, operator
    actor = AdminActor(channel=channel, speaker=speaker)
    return actor, "", channel, actor.operator


def _refusal_text(code: str, channel: Optional[DBChatChannel]) -> str:
    """拒绝原因码换成回给模型的话；「不是本频道管理员」按适配器补一句怎么开通（判据不变）"""
    text = REFUSAL_TEXTS.get(code, REFUSAL_TEXTS[REFUSE_NOT_CHANNEL_ADMIN])
    if code != REFUSE_NOT_CHANNEL_ADMIN or channel is None:
        return text
    from nekro_agent.services.agent.round_trigger_accounts import current_round_speaker

    hint = not_admin_hint(channel, current_round_speaker(str(channel.chat_key or "")))
    return f"{text}{hint}" if hint else text


async def require_admin(ctx: Any) -> AdminActor:
    """只读动作用：授权不成立就抛 `ValueError`（不写审计）"""
    actor, code, channel, _operator = await resolve_admin(ctx)
    if actor is None:
        raise ValueError(_refusal_text(code, channel))
    return actor


async def run_admin_action(
    ctx: Any,
    *,
    tool: str,
    args: Mapping[str, Any],
    action: Callable[[AdminActor], Awaitable[AdminResult]],
) -> str:
    """改东西的管理动作：现判授权、写审计、执行、关审计

    Args:
        ctx: Agent 上下文（只读它的 `from_chat_key`）
        tool: 审计里的工具名，例如 `admin_tools:plugin_off`
        args: 审计里的参数（模型传的东西，入库前由审计层脱敏限长）
        action: 业务本身；授权成立后才调用

    Returns:
        回给模型的话

    Raises:
        ValueError: 授权不成立、审计写不进去、业务上拒绝或执行出错；文案说明没有执行与原因
    """
    from nekro_agent.services.ops_agent.audit import close_ops_event, open_ops_event, record_ops_event

    actor, code, channel, operator = await resolve_admin(ctx)
    adapter_key = str(channel.adapter_key or "") if channel is not None else ""
    instance_key = str(channel.instance_key or "") if channel is not None else ""
    chat_key = str(channel.chat_key or "") if channel is not None else _chat_key_of(ctx)
    if actor is not None:
        # 授权成立之后、执行之前：这一批触发到达以后有没有别人插话、这一轮有没有读过外部内容
        # （模型可能已经读到了别人的要求，或网页里冒充管理员的话）
        code = await check_before_change(actor.channel, actor.speaker)
        if code:
            actor = None
    if actor is None:
        await record_ops_event(
            grant=None,
            tool=tool,
            args=args,
            outcome="refused",
            reason=code,
            operator=operator,
            adapter_key=adapter_key,
            instance_key=instance_key,
            chat_key=chat_key,
            source=ADMIN_AUDIT_SOURCE,
        )
        logger.info(
            f"[admin_tools] 管理动作被拒绝: tool={tool} chat_key={chat_key or '-'} operator={operator or '-'} reason={code}"
        )
        raise ValueError(_refusal_text(code, channel))

    event_id = await open_ops_event(
        grant=None,
        tool=tool,
        args=args,
        source=ADMIN_AUDIT_SOURCE,
        operator=actor.operator,
        adapter_key=actor.adapter_key,
        instance_key=actor.instance_key,
        chat_key=actor.chat_key,
    )
    if event_id is None:
        logger.warning(f"[admin_tools] 审计写不进去，管理动作未执行: tool={tool} chat_key={actor.chat_key}")
        raise ValueError(REFUSAL_TEXTS[REFUSE_AUDIT_UNAVAILABLE])

    try:
        result = await action(actor)
    except Exception as exc:  # noqa: BLE001 - 业务出错要先把审计关成 failed；原文不回给模型（可能带宿主路径）
        await close_ops_event(event_id, outcome="failed", error_type=type(exc).__name__)
        logger.warning(f"[admin_tools] 管理动作执行失败: tool={tool} chat_key={actor.chat_key} | {type(exc).__name__}")
        raise ValueError(ACTION_FAILED_TEXT) from None

    await close_ops_event(
        event_id,
        outcome="refused" if result.refused else "executed",
        reason=result.refused,
        summary=result.summary,
    )
    if result.refused:
        raise ValueError(result.text)
    return result.text


def _remember(key: Tuple[str, str, bool], expires_at: float, allowed: bool, now: float) -> None:
    if len(_disclosure_memo) >= DISCLOSURE_MEMO_MAX:
        for stale in [item for item, (deadline, _ok) in _disclosure_memo.items() if deadline <= now]:
            _disclosure_memo.pop(stale, None)
        if len(_disclosure_memo) >= DISCLOSURE_MEMO_MAX:
            _disclosure_memo.clear()
    _disclosure_memo[key] = (expires_at, allowed)


async def admin_round_open(ctx: Any) -> bool:
    """这一轮要不要把管理类方法交给模型

    与执行时同一个判据（`check_round_admin`）。定不出唯一发言人、或者发言人没有明示叫 Bot 时直接
    `False`，不查库、不问适配器。明示与否必须在读缓存**之前**判：缓存的键里没有它，同一个管理员
    上一轮 @ 过 Bot 记下的「成立」，不能被这一轮的随机搭话借用。
    """
    if ctx is None:
        return False
    chat_key = _chat_key_of(ctx)
    if not chat_key:
        return False

    from nekro_agent.services.agent.round_trigger_accounts import (
        current_round_speaker,
        current_round_speaker_explicit,
        current_round_speaker_is_super_user,
    )

    speaker = current_round_speaker(chat_key)
    if not speaker or not current_round_speaker_explicit(chat_key):
        return False
    key = (chat_key, speaker, current_round_speaker_is_super_user(chat_key))
    now = _clock()
    cached = _disclosure_memo.get(key)
    if cached is not None and cached[0] > now:
        return cached[1]

    channel = await _channel_of(ctx)
    if channel is None:
        return False
    found, code = await check_round_admin(channel)
    allowed = not code and found == speaker
    if code == REFUSE_NOT_CHANNEL_ADMIN:
        # 工具整块不披露时模型连「被拒」都看不到：网页聊天里在日志里说清原因（缓存期内只记一次）
        hint = not_admin_hint(channel, speaker)
        if hint:
            logger.info(
                f"[admin_tools] 网页会话 {chat_key} 的发言人不是本频道管理员或超级用户，管理类工具这一轮不交给模型。{hint}"
            )
    _remember(key, now + DISCLOSURE_MEMO_SECONDS, allowed, now)
    return allowed


__all__ = [
    "ACTION_FAILED_TEXT",
    "ADMIN_AUDIT_SOURCE",
    "DISCLOSURE_MEMO_SECONDS",
    "REFUSAL_TEXTS",
    "REFUSE_AUDIT_UNAVAILABLE",
    "REFUSE_NO_CHAT",
    "AdminActor",
    "AdminResult",
    "admin_round_open",
    "require_admin",
    "reset_admin_state",
    "resolve_admin",
    "run_admin_action",
]
