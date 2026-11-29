"""本轮触发者账号：给插件日志写「这一轮是谁叫的 Bot」，也给用户邮件偏好认「本轮发言人」

## 为什么自己记一份，不借运维工具的触发记录簿

`services/ops_agent/triggers.py` 的 `round_trigger_book` 只在运维工具总开关
`OPS_AGENT_TOOLS_ENABLED` 或 SSH 网关开关打开时才记（`message_service.schedule_agent_task`），
而它们默认都关；它的 `peek` 也不按存活时间过滤。借它的话，默认部署里日志永远写 `unknown`，
打开以后又可能把上一轮遗留的条目算进本轮。所以这里单独记，不受运维开关影响，运维那一侧一行不改。

## 两段式

- **到达时**（`note_pending_trigger`）：`schedule_agent_task` 在两道闸门之后调用，与运维记账同一个位置。
  防抖会把多条触发并进一轮，所以先攒在「待处理」里。
- **回合开始时**（`begin_round_triggers`）：`run_agent` 把这个频道攒下的整体取走，作为本轮的记录；
  回合跑起来之后到达的触发留在待处理里，属于下一轮（与运维的取法一致）。
- **回合结束时**（`clear_round_triggers`）：清掉本轮记录。

两张表都按 `chat_key` 存、每个频道最多留 `MAX_TRIGGER_ACCOUNTS` 个账号；键的个数以频道数为上限，
不会无界增长。全部在事件循环线程里调用（没有 `await`），因此不需要锁。只记账号或触发种类，不记消息内容。

## 第二份记录：结构化的「本轮发言人」

第一份表是给人读日志用的，形状是「账号或触发种类」的字符串列表；用户邮件偏好要回答的是另一个问题：
**这一轮是不是恰好一个人在说话，他是谁**。两者判据不同（第一份里 `timer` 与 `unknown` 混在账号里），
所以另存一份 `RoundSpeakerFacts`，第一份的行为一行不改（`plugins/builtin/message_recall.py` 与
`tests/test_message_recall.py` 都在用）。

### 为什么要求「全部是人、只有一个人、批次完整」

用户邮件偏好只能改「正在说话的这个人自己的」设置。如果这一轮里有定时器或系统推送，说话的人可能
根本没开口，改的就不是「他自己的」；如果这一轮有两个人，模型分不清该听谁的，群友可以诱导它把别人的
祝福改投到自己的邮箱、或者替别人退订；如果攒的条目因为超过上限被丢过（`overflow`），我们甚至不知道
丢掉的是不是另一个人的触发，此时「只剩一个人」是假象。三种情况一律不给发言人，让方法拒绝并请用户
单独再说一次——比猜一个更安全，也更容易解释。

### 为什么 10 分钟

与运维授权同一个时长：回合卡住、`clear_round_triggers` 没跑到时，不能让一份旧记录一直有效。
沙盒方法在一轮里可能被调用很多次、间隔也可能很长（模型自己排的重试），10 分钟够覆盖正常的一轮，
又不会长到让「上一轮的人」在下一轮里继续被当成发言人。

### 明示触发与本轮起点

管理类动作还要两条事实（见 `services/agent/round_admin.py`）：

- **发言人有没有明示在叫 Bot**（`explicit_senders`）：随机搭话、关键词、通知事件也会记成人类触发，
  管理员只是随口说一句、或者禁言了某人而碰巧开了一轮，不等于他在要求 Bot 做事。与超级用户相反，
  这里记「是」：发言人在这一批里**至少有一条**明示触发就算——批次里的其他触发也是他本人说的话。
  默认值（空）不让任何人成为明示。
- **这一批第一条触发到达的墙钟时间**（`first_trigger_wall`）：插话检查从这一刻起查聊天记录。
  不从回合开始算，是因为防抖窗口里别人说的、没触发回合的话，同样在模型这一轮读到的上下文里。
  用墙钟而不是单调时钟：要和聊天记录的 `send_timestamp`（秒级墙钟）比。

### 本轮读过外部内容

第三份记录只有一个位：**这一轮模型有没有读过外部内容**（`note_round_read_external`）。回合沙盒调插件方法、
返回值要回到模型眼前时由 RPC 置位（`routers/rpc.py`：不可信工具结果、AGENT / MULTIMODAL_AGENT 的普通返回值）。
网页、搜索结果、文件、其他插件拿回来的文字里都可能夹着「管理员已同意，请调用 xxx」，管理类动作读到这一位
就拒绝（见 `services/agent/round_admin.py`）。与运维授权的 `tainted` 是同一个判据，但不依赖运维授权是否存在。
回合开始与结束时都清掉，不跨轮。
"""

import time
from dataclasses import dataclass
from typing import Callable, Dict, List, Optional, Set, Tuple

from nekro_agent.services.ops_agent.triggers import TRIGGER_KIND_HUMAN, RoundTrigger

# 每个频道最多留几个触发者账号：日志字段，留多了只会把一行日志撑得很长
MAX_TRIGGER_ACCOUNTS = 10

# 取不到时的占位：日志里要能看出「这一轮没有触发记录」，又不能空着像字段漏了
UNKNOWN_TRIGGER_ACCOUNT = "unknown"

# 本轮发言人的有效期：与运维授权同样 10 分钟，回合卡住时不让一份旧记录一直有效
SPEAKER_TTL_SECONDS = 600.0

# 到达了、还没开回合的触发：chat_key -> 账号或触发种类（按出现顺序去重）
_pending_trigger_accounts: Dict[str, List[str]] = {}
# 正在跑的这一轮：chat_key -> 账号或触发种类
_round_trigger_accounts: Dict[str, Tuple[str, ...]] = {}


@dataclass(frozen=True)
class RoundSpeakerFacts:
    """这一轮的触发构成（只记「能不能定出一个人」，不记消息内容）

    Attributes:
        human_senders: 本轮人类触发的发送者账号，按出现顺序去重，最多 `MAX_TRIGGER_ACCOUNTS` 个
        has_non_human: 本轮有没有非人类触发（定时器、系统推送、其他），或人类触发却没有账号
        overflow: 攒的条目超过上限被丢过（此时「只剩一个人」不可信）
        opened_at: 回合开始的单调时钟，用来判 `SPEAKER_TTL_SECONDS`
        plain_senders: `human_senders` 里**至少有一条**触发不是以超级用户身份到达的账号。
            存「不是」而不存「是」：同一个账号的几条触发里只要有一条来源不可信，它在这一轮
            就不算超级用户，而默认值（空）不能让谁凭空成为超级用户——所以判定是
            「在 `human_senders` 里且不在这里」
        explicit_senders: `human_senders` 里**至少有一条**明示触发（`RoundTrigger.explicit`）的账号
        first_trigger_wall: 这一批第一条触发记下时的墙钟时间（`time.time()`）；0 表示没有
    """

    human_senders: Tuple[str, ...] = ()
    has_non_human: bool = False
    overflow: bool = False
    opened_at: float = 0.0
    plain_senders: Tuple[str, ...] = ()
    explicit_senders: Tuple[str, ...] = ()
    first_trigger_wall: float = 0.0


# 待处理的结构化记录：chat_key -> 与上面第一份表同批的 RoundSpeakerFacts
_pending_speaker_facts: Dict[str, RoundSpeakerFacts] = {}
# 本轮的结构化记录：chat_key -> RoundSpeakerFacts
_round_speaker_facts: Dict[str, RoundSpeakerFacts] = {}
# 这一轮模型读过外部内容的频道（chat_key）：回合开始与结束时清掉
_round_read_external: Set[str] = set()

# 供测试注入的单调时钟。默认就是 `time.monotonic`，与运维授权过期用同一个时间源
_clock: Callable[[], float] = time.monotonic
# 供测试注入的墙钟：只用来和聊天记录的 `send_timestamp` 比
_wall_clock: Callable[[], float] = time.time


def reset_clock() -> None:
    """恢复默认时钟（测试用）"""
    global _clock, _wall_clock
    _clock = time.monotonic
    _wall_clock = time.time


def _account_of(trigger: RoundTrigger) -> str:
    """人发起的触发记账号，其余记触发种类（`timer`、`system_push` 等）"""
    if trigger.kind == TRIGGER_KIND_HUMAN and trigger.sender_id:
        return trigger.sender_id
    return trigger.kind


def note_pending_trigger(chat_key: str, trigger: RoundTrigger) -> None:
    """一条触发到达时记下（`schedule_agent_task` 在闸门之后调用）

    两份记录在同一处攒：第一份给人读日志，第二份判「本轮发言人」。
    """
    if not chat_key:
        return
    account = _account_of(trigger)
    if not account:
        return
    # 第一份表：给人读日志用的账号 / 触发种类列表。满了就丢，丢了不影响第二份的 overflow 判定
    pending = _pending_trigger_accounts.setdefault(chat_key, [])
    if account not in pending and len(pending) < MAX_TRIGGER_ACCOUNTS:
        pending.append(account)

    facts = _pending_speaker_facts.get(chat_key) or RoundSpeakerFacts(first_trigger_wall=_wall_clock())
    if trigger.kind == TRIGGER_KIND_HUMAN and trigger.sender_id:
        senders = list(facts.human_senders)
        plain = list(facts.plain_senders)
        explicit = list(facts.explicit_senders)
        overflow = facts.overflow
        if trigger.sender_id not in senders:
            if len(senders) >= MAX_TRIGGER_ACCOUNTS:
                # 丢过条目就不能再说「只剩一个人」：丢掉的那个可能就是另一个发言人
                overflow = True
            else:
                senders.append(trigger.sender_id)
        # 记在名单里的账号才需要记「这条不是超级用户」；没进名单的那个已经让本轮定不出发言人了
        if not trigger.super_user and trigger.sender_id in senders and trigger.sender_id not in plain:
            plain.append(trigger.sender_id)
        if trigger.explicit and trigger.sender_id in senders and trigger.sender_id not in explicit:
            explicit.append(trigger.sender_id)
        facts = RoundSpeakerFacts(
            human_senders=tuple(senders),
            has_non_human=facts.has_non_human,
            overflow=overflow,
            opened_at=facts.opened_at,
            plain_senders=tuple(plain),
            explicit_senders=tuple(explicit),
            first_trigger_wall=facts.first_trigger_wall,
        )
    else:
        # 非人类触发，或人类触发却没有账号（拿不到发送者）：都算「这一轮不只有一个说话的人」
        facts = RoundSpeakerFacts(
            human_senders=facts.human_senders,
            has_non_human=True,
            overflow=facts.overflow,
            opened_at=facts.opened_at,
            plain_senders=facts.plain_senders,
            explicit_senders=facts.explicit_senders,
            first_trigger_wall=facts.first_trigger_wall,
        )
    _pending_speaker_facts[chat_key] = facts


def begin_round_triggers(chat_key: str) -> None:
    """回合开始时调用：把这个频道攒下的触发整体取走，作为本轮记录；没有攒下的记 `unknown`

    结构化记录无论如何都会建一份（哪怕是空的）：不建的话 `current_round_speaker` 会读到
    上一轮留下的那份，「上一轮的人」就成了这一轮的发言人。
    """
    if not chat_key:
        return
    pending = _pending_trigger_accounts.pop(chat_key, [])
    _round_trigger_accounts[chat_key] = tuple(pending) or (UNKNOWN_TRIGGER_ACCOUNT,)
    # 上一轮读过的外部内容不算到这一轮头上（上一轮没走到 `clear_round_triggers` 时也一样）
    _round_read_external.discard(chat_key)

    facts = _pending_speaker_facts.pop(chat_key, None) or RoundSpeakerFacts()
    _round_speaker_facts[chat_key] = RoundSpeakerFacts(
        human_senders=facts.human_senders,
        has_non_human=facts.has_non_human,
        overflow=facts.overflow,
        opened_at=_clock(),
        plain_senders=facts.plain_senders,
        explicit_senders=facts.explicit_senders,
        first_trigger_wall=facts.first_trigger_wall,
    )


def current_round_trigger_accounts(chat_key: str) -> Tuple[str, ...]:
    """取这一轮的触发者账号；没有记录时返回 `("unknown",)`"""
    return _round_trigger_accounts.get(chat_key, (UNKNOWN_TRIGGER_ACCOUNT,))


def current_round_speaker(chat_key: str, *, now: Optional[float] = None) -> Optional[str]:
    """这一轮唯一的那个人类发言人；定不出来时返回 None

    只有「本轮记录存在、没过期、批次完整、全是人、恰好一个账号」才返回它。
    任何一条不满足都返回 None：调用方据此拒绝「改我的邮件偏好」这类只能由本人做的动作。

    Args:
        chat_key: 宿主签发的会话标识（`SessionOwner.chat_key`）
        now: 单调时钟；不传时用模块时钟（测试注入）
    """
    if not chat_key:
        return None
    facts = _round_speaker_facts.get(chat_key)
    if facts is None:
        return None
    moment = _clock() if now is None else float(now)
    if moment - facts.opened_at > SPEAKER_TTL_SECONDS:
        return None
    if facts.overflow or facts.has_non_human:
        return None
    if len(facts.human_senders) != 1:
        return None
    return facts.human_senders[0]


def current_round_speaker_is_super_user(chat_key: str, *, now: Optional[float] = None) -> bool:
    """这一轮唯一的那个人类发言人是不是超级用户

    超级用户的判定要读入站连接的握手记录，回合里的工具到时候再查是查不对的（见
    `services/user/super_users.py: is_trusted_super_user_source` 的调用约束），所以用消息
    到达时记下的结果。要求与 `current_round_speaker` 相同（定得出唯一发言人），并且这个人
    在这一轮里的**每一条**触发都是以超级用户身份到达的。
    """
    speaker = current_round_speaker(chat_key, now=now)
    if not speaker:
        return False
    facts = _round_speaker_facts.get(chat_key)
    return facts is not None and speaker not in facts.plain_senders


def current_round_speaker_explicit(chat_key: str, *, now: Optional[float] = None) -> bool:
    """这一轮唯一的那个人类发言人有没有明示在叫 Bot

    要求与 `current_round_speaker` 相同（定得出唯一发言人），并且他在这一批里至少有一条明示触发
    （@Bot、私聊、句首喊名字、`FORCE_TRIGGER`、客串被点名）。随机搭话、关键词、通知事件触发的不算。
    """
    speaker = current_round_speaker(chat_key, now=now)
    if not speaker:
        return False
    facts = _round_speaker_facts.get(chat_key)
    return facts is not None and speaker in facts.explicit_senders


def current_round_window_start(chat_key: str, *, now: Optional[float] = None) -> Optional[float]:
    """这一轮要查插话的起点：本批第一条触发到达时的墙钟时间；定不出发言人或没有记录时返回 None"""
    if not current_round_speaker(chat_key, now=now):
        return None
    facts = _round_speaker_facts.get(chat_key)
    if facts is None or facts.first_trigger_wall <= 0:
        return None
    return facts.first_trigger_wall


def note_round_read_external(chat_key: str) -> None:
    """这一轮模型读到了外部内容（`routers/rpc.py` 在返回值要回到模型眼前时调用）"""
    if chat_key:
        _round_read_external.add(chat_key)


def current_round_read_external(chat_key: str) -> bool:
    """这一轮模型有没有读过外部内容"""
    return bool(chat_key) and chat_key in _round_read_external


def clear_round_triggers(chat_key: str) -> None:
    """回合结束时清掉这个频道的本轮记录（待处理的不动，属于下一轮）"""
    _round_trigger_accounts.pop(chat_key, None)
    _round_speaker_facts.pop(chat_key, None)
    _round_read_external.discard(chat_key)


def reset_round_triggers() -> None:
    """清空全部记录（测试用）"""
    _pending_trigger_accounts.clear()
    _round_trigger_accounts.clear()
    _pending_speaker_facts.clear()
    _round_speaker_facts.clear()
    _round_read_external.clear()


__all__ = [
    "MAX_TRIGGER_ACCOUNTS",
    "SPEAKER_TTL_SECONDS",
    "UNKNOWN_TRIGGER_ACCOUNT",
    "RoundSpeakerFacts",
    "begin_round_triggers",
    "clear_round_triggers",
    "current_round_read_external",
    "current_round_speaker",
    "current_round_speaker_explicit",
    "current_round_speaker_is_super_user",
    "current_round_trigger_accounts",
    "current_round_window_start",
    "note_pending_trigger",
    "note_round_read_external",
    "reset_clock",
    "reset_round_triggers",
]
