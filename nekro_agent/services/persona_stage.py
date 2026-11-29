"""多角色同台（客串）的舞台：谁在场、这一轮谁说话

## 一个频道一个主演，若干客串

主演就是频道今天的生效人设（`DBChatChannel.get_preset` 那条回退链），一字不改；`/preset` 换的仍是主演。
客串是频道配置 `PERSONA_CAMEO_PRESET_IDS` 里的其他人设，临时上来说几句。客串**从不**改
`channel.preset_id`，所以主演的好感、记忆、摘要不会因为客串出场而切走。

## 唯一判据

「这一轮谁说话」只在这里判一次：`begin_round` 在一轮开始时定下说话人，按本轮令牌 `one_time_code`
存，`end_round` 在收尾时删。之后提示词、好感块、记忆召回、世界书、酒馆卡、发出去的消息、各个工具
都经本模块的公开函数按令牌取说话人。

这不是隔离键的第二份判据：主演 ID 仍然只来自 `get_effective_preset_id`（调用方不传人设时各解析器照旧
自己解析），客串 ID 只来自这里的舞台状态，二者都只经本模块给出。别的模块只调这里的公开函数，不读
`_stages` / `_round_speakers`（`tests/test_persona_stage.py` 有静态守卫）。

后台任务（好感评估、记忆沉淀）拿不到令牌，也就不可能在客串那一轮恰好跑起来、读到客串 ID、写错分区；
它们按每条消息落库时记下的 `speaker_preset_id` 判「这句是不是你说的」（`is_other_persona`），
不读舞台状态。

## 状态只在进程内

在场客串、冷却、每小时计数都在内存里，进程重启 = 所有客串退场、回到主演，这是安全的一侧。

## 回滚闸与零配置

全局 `PERSONA_CAMEO_ENABLED` 关着时，入口函数第一行就返回，一次查询都不做；频道没配客串名单时同样
不登记说话人、不改任何提示词。两种情况下提示词与行为都与没有这个模块时逐字相同（除了 Bot 消息多写
一列说话人）。

## 推荐值（K1~K18 各项的推荐取值）

能让频道覆盖的放在 `core/config.py` 的 `PERSONA_CAMEO_*`；不值得做成配置的常量集中在下面，
要换推荐值时只改这一处。
"""

from __future__ import annotations

import contextvars
import random
import re
import time
from collections import deque
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from typing import Any, Deque, Dict, Optional, Sequence, Tuple

from nekro_agent.core.config import config as global_config
from nekro_agent.core.logger import get_sub_logger

logger = get_sub_logger("persona_stage")

# ---------------------------------------------------------------------------
# 推荐值（常量部分）。配置项部分见 `core/config.py` 的 `PERSONA_CAMEO_*`。
# ---------------------------------------------------------------------------

# K17：一个频道最多几个客串（舞台说明的预算按它算）
MAX_CAST = 5
# K5：被点名时的冷却是 `PERSONA_CAMEO_COOLDOWN_SECONDS` 的几分之一
NAMED_COOLDOWN_DIVISOR = 10
# 消息到达时登记的出场请求多久内有效：防抖与排队一般只有几秒，被额度、频道停用挡下的请求不能拖到很久以后才生效
PENDING_TTL_SECONDS = 300.0
# `/cameo 名字` 登记的请求多久内有效：管理员说「下一轮请她出场」，下一轮可能要等一会儿
COMMAND_PENDING_TTL_SECONDS = 600.0
# K18：舞台说明正文的字数上限（不含首尾标签）
CAMEO_NOTE_MAX_CHARS = 300
LEAD_NOTE_MAX_CHARS = 120
# 舞台说明里一个名字最多几个字
NOTE_NAME_MAX_CHARS = 16
# 别名短于这个长度不拿来匹配：一个字的名字会在几乎每条消息里命中
MIN_ALIAS_CHARS = 2
# K11：客串退场时给她单独跑一次好感评估；窗口从进场前最近这么多条消息开始
CAMEO_EVALUATION_ENABLED = True
CAMEO_EVALUATION_LOOKBACK_MESSAGES = 10
# K6：名字前缀的样子
NAME_PREFIX_TEMPLATE = "【{name}】"
# 消息到达时的文本预筛用的名字缓存多久：名单配置、主演或实例变了立刻失效，改名、改昵称最多这么久后生效
CAST_ALIAS_CACHE_SECONDS = 300.0
# 每小时上限的窗口
HOUR_SECONDS = 3600.0
# 点名却被冷却、上限挡下时记 INFO：同一频道、同一客串、同一原因多久最多记一行（其余记 DEBUG）
GATE_LOG_INTERVAL_SECONDS = 60.0

# 配置项取不到（测试替身、旧配置对象）时用的默认值，与 `core/config.py` 的默认值一致
_DEFAULT_MENTION_PROBABILITY = 0.3
_DEFAULT_COOLDOWN_SECONDS = 600
_DEFAULT_MAX_STAY_ROUNDS = 3
_DEFAULT_MAX_STAY_SECONDS = 600
_DEFAULT_HOURLY_LIMIT = 6
_DEFAULT_PER_USER_HOURLY_LIMIT = 2

# 角色与出场原因
ROLE_LEAD = "lead"
ROLE_CAMEO = "cameo"
REASON_NAMED = "named"
REASON_MENTIONED = "mentioned"
REASON_COMMAND = "command"
REASON_STAYING = "staying"
REASON_LEAD = "lead"

# 同一批触发里几个请求同时在，取优先级高的：
# 管理员命令 > 点名客串 > 点名主演 > 被提到的客串；没有请求时在场客串继续，否则主演
_PRIORITY = {REASON_COMMAND: 5, REASON_NAMED: 4, REASON_LEAD: 3, REASON_MENTIONED: 2}

# 句首点名时允许出现在名字前面的字符：空白、@、常见标点
_LEADING_NOISE = re.compile(r"^[\s@＠,，.。:：!！~～、…\-]*")
# 句首叫名字时名字后面紧跟的字符：标点或空白
_VOCATIVE_FOLLOW = re.compile(r"[\s,，.。:：!！?？~～、…]")
# 适配器渲染出来的 at 标记 `[@id:<号>;nickname:<名字>@]`（见 `_strip_at_markup`）
_AT_MARK = re.compile(r"\[@id:[^\]\n;@]*(?:;nickname:[^\n]*?)?@\]")

# 供测试注入的时钟与随机数
_clock: Callable[[], float] = time.monotonic
_random: Callable[[], float] = random.random


# ---------------------------------------------------------------------------
# 数据
# ---------------------------------------------------------------------------


@dataclass
class CastMember:
    """名单上的一个客串（已过可见性检查）"""

    preset_id: int
    name: str
    aliases: Tuple[str, ...]
    preset: Any


@dataclass
class _Stint:
    """在场的客串"""

    preset_id: int
    name: str
    reason: str
    entered_at: float
    lead_preset_id: int
    window_start_id: int
    rounds: int = 0
    stay_requested: bool = False
    # 这次在场的封顶，`begin_round` 每轮按频道配置刷新；消息到达时、`/cameo` 判「她还算不算在场」用
    max_rounds: int = _DEFAULT_MAX_STAY_ROUNDS
    max_seconds: int = _DEFAULT_MAX_STAY_SECONDS


def _past_time_cap(stint: _Stint, now: float) -> bool:
    """留场时长已到：这次在场已经结束，只是还没等到下一轮开始把她请下去"""
    return now - stint.entered_at >= stint.max_seconds


def _can_continue(stint: _Stint, now: float) -> bool:
    """下一轮她还能接着说：时长没到、这一轮也不是最后一轮

    不满足时她只是还挂在 `on_stage` 上（正在说最后一轮，或留场超时后还没人说话），这一轮收尾或下一轮
    开始时一定会退场。这时叫到她不能再按「她在场」免检，要和别的客串一样过冷却、上限与概率。
    """
    return stint.rounds < stint.max_rounds and not _past_time_cap(stint, now)


@dataclass
class _Request:
    """一次出场 / 让位请求：消息到达时登记，回合开始时取走"""

    kind: str  # ROLE_CAMEO / ROLE_LEAD
    preset_id: int
    reason: str
    at: float
    ttl: float
    # 谁的消息引出的、真正进场时要不要记进这个人的每小时次数；`register_pending` 时从 `CameoMatch` 抄过来
    sender: str = ""
    counts_entry: bool = False
    # 她在场时叫到她、免检登记的：只对「她还在场」成立，取用时她已经退场就作废（不能当成一次新的出场）
    on_stage_hit: bool = False

    @property
    def priority(self) -> int:
        return _PRIORITY.get(self.reason, 0)


@dataclass
class _ChannelStage:
    on_stage: Optional[_Stint] = None
    pending: Optional[_Request] = None
    left_at: Dict[int, float] = field(default_factory=dict)
    entries: Deque[float] = field(default_factory=deque)
    user_entries: Dict[str, Deque[float]] = field(default_factory=dict)
    # 最近一次退场：(人设, 名字, 时刻)，给主演的舞台说明用
    last_exit: Optional[Tuple[int, str, float]] = None


@dataclass
class StageSpeaker:
    """本轮说话人（只读快照）"""

    chat_key: str
    role: str
    preset_id: int
    name: str
    preset: Any
    reason: str
    lead_preset_id: int
    lead_name: str
    cast: Tuple[CastMember, ...]
    max_rounds: int
    max_seconds: int
    round_index: int = 0
    name_prefix: bool = True
    # 主演轮：窗口里有没有别的人设说过的话、谁刚退场
    others_in_window: bool = False
    recently_left: str = ""

    @property
    def is_cameo(self) -> bool:
        return self.role == ROLE_CAMEO


@dataclass(frozen=True)
class CameoMatch:
    """一条消息命中的出场 / 让位请求；`register_pending` 之前什么都没记"""

    request: _Request
    sender: str
    counts_entry: bool


@dataclass(frozen=True)
class SendSpeaker:
    """发送时的说话人：落库记它的 ID 与名字"""

    preset_id: int
    name: str


@dataclass(frozen=True)
class _AliasCache:
    """一个频道名单上的名字与别名（`match_cameo` 的文本预筛用）；`key` 对不上或过期就重查"""

    key: Tuple[Any, ...]
    aliases: Tuple[str, ...]
    expires_at: float


_stages: Dict[str, _ChannelStage] = {}
_round_speakers: Dict[str, StageSpeaker] = {}
_alias_cache: Dict[str, _AliasCache] = {}
_sending: contextvars.ContextVar[Optional[SendSpeaker]] = contextvars.ContextVar("persona_stage_sending", default=None)
_warned_invalid: set[Tuple[str, int]] = set()
# 点名被挡下的 INFO 日志上次记在什么时候：(频道, 人设, 原因) → 时刻
_gate_logged: Dict[Tuple[str, int, str], float] = {}


def _cameo_evaluation(chat_key: str, preset_id: int, window_start_id: int) -> None:
    """客串退场时登记一次她的好感评估（K11）；后台任务，失败只记日志"""
    from nekro_agent.services.affection.evaluator import schedule_cameo_evaluation

    schedule_cameo_evaluation(chat_key, preset_id, window_start_id)


# 退场时调用的评估登记；测试替换它
evaluation_scheduler: Callable[[str, int, int], None] = _cameo_evaluation


# ---------------------------------------------------------------------------
# 配置读取（纯函数，不碰舞台状态）
# ---------------------------------------------------------------------------


def is_enabled() -> bool:
    """全局回滚闸；关着时本模块的入口函数第一行就返回"""
    return bool(getattr(global_config, "PERSONA_CAMEO_ENABLED", False))


def configured_cast_ids(channel_config: Any) -> Tuple[int, ...]:
    """频道生效配置里的客串名单（去重、去掉非正数，不查库）"""
    raw = getattr(channel_config, "PERSONA_CAMEO_PRESET_IDS", None) or []
    ids: list[int] = []
    for value in raw:
        try:
            preset_id = int(value)
        except (TypeError, ValueError):
            continue
        if preset_id > 0 and preset_id not in ids:
            ids.append(preset_id)
    return tuple(ids)


def speaker_marks_enabled(channel_config: Any) -> bool:
    """这个频道要不要把「别的人设说的 Bot 发言」标出来

    闸开且频道配了客串名单时标；没配名单的频道要另开 `PERSONA_SPEAKER_MARK_ALL_CHANNELS`（K13）。
    闸关时一律不标：回滚闸关着，提示词与评估、沉淀文稿都与今天逐字相同。
    """
    if not is_enabled():
        return False
    if configured_cast_ids(channel_config):
        return True
    return bool(getattr(channel_config, "PERSONA_SPEAKER_MARK_ALL_CHANNELS", False))


def is_other_persona(
    speaker_preset_id: Optional[int], persona_id: Optional[int], *, unknown_is_self: bool = True
) -> bool:
    """一条 Bot 消息是不是「别的人设」说的

    Args:
        speaker_preset_id: 消息落库时记下的说话人设；None 表示不知道（老数据）
        persona_id: 当前在看这段对话的那个人设
        unknown_is_self: 不知道是谁说的时算不算自己。主演那边照今天的口径算自己；
            给客串评估时不算（老消息一定不是她说的）
    """
    if speaker_preset_id is None:
        return not unknown_is_self
    return int(speaker_preset_id) != int(persona_id or 0)


def _int_setting(channel_config: Any, name: str, default: int, *, minimum: int = 0) -> int:
    try:
        return max(minimum, int(getattr(channel_config, name, default)))
    except (TypeError, ValueError):
        return default


def _probability(channel_config: Any) -> float:
    try:
        value = float(getattr(channel_config, "PERSONA_CAMEO_MENTION_PROBABILITY", _DEFAULT_MENTION_PROBABILITY))
    except (TypeError, ValueError):
        return _DEFAULT_MENTION_PROBABILITY
    return min(1.0, max(0.0, value))


def _preset_id_of(preset: Any) -> int:
    value = getattr(preset, "id", None)
    return value if isinstance(value, int) and value > 0 else 0


def _clip(text: str, limit: int = NOTE_NAME_MAX_CHARS) -> str:
    cleaned = " ".join(str(text or "").split())
    return cleaned if len(cleaned) <= limit else cleaned[: limit - 1] + "…"


def is_group_channel(channel: Any) -> bool:
    """K12：一期只做群聊。频道行的 `chat_type` 是枚举，测试替身可能直接给字符串"""
    chat_type = getattr(channel, "chat_type", None)
    return getattr(chat_type, "value", chat_type) == "group"


# ---------------------------------------------------------------------------
# 名单
# ---------------------------------------------------------------------------


async def resolve_cast(channel: Any, channel_config: Any, *, lead_preset_id: int) -> Tuple[CastMember, ...]:
    """把名单里的 ID 换成可用的客串：只要 /preset 能切到的、不是当前主演的，最多 `MAX_CAST` 个

    不可见或已删除的跳过并记一次 WARNING（同一频道同一 ID 只记一次），不报错。
    """
    ids = configured_cast_ids(channel_config)
    if not ids:
        return ()
    from nekro_agent.models.db_preset import GLOBAL_PRESET_OWNER, DBPreset
    from nekro_agent.models.db_preset_card import DBPresetCard

    chat_key = str(getattr(channel, "chat_key", "") or "")
    instance_key = str(getattr(channel, "instance_key", "") or "")
    rows = {row.id: row for row in await DBPreset.filter(id__in=list(ids))}
    presets: list[Any] = []
    for preset_id in ids:
        if preset_id == lead_preset_id:
            continue
        row = rows.get(preset_id)
        owner = str(getattr(row, "owner_instance_key", "") or "") if row is not None else ""
        visible = row is not None and (owner == GLOBAL_PRESET_OWNER or (bool(instance_key) and owner == instance_key))
        if not visible:
            if (chat_key, preset_id) not in _warned_invalid:
                _warned_invalid.add((chat_key, preset_id))
                logger.warning(
                    f"客串名单里的人设不可用（不存在或本频道看不到），已跳过: chat_key={chat_key}, preset_id={preset_id}"
                )
            continue
        presets.append(row)
        if len(presets) >= MAX_CAST:
            break
    if not presets:
        return ()
    nicknames: Dict[int, str] = {}
    for preset_id, nickname in await DBPresetCard.filter(preset_id__in=[p.id for p in presets]).values_list(
        "preset_id",
        "nickname",
    ):
        nicknames[int(preset_id)] = str(nickname or "")
    members: list[CastMember] = []
    for preset in presets:
        name = str(preset.name or "").strip()
        aliases: list[str] = []
        for alias in (name, nicknames.get(int(preset.id), "").strip()):
            if len(alias) >= MIN_ALIAS_CHARS and alias not in aliases:
                aliases.append(alias)
        members.append(
            CastMember(preset_id=int(preset.id), name=name or f"#{preset.id}", aliases=tuple(aliases), preset=preset)
        )
    return tuple(members)


def _alias_cache_key(channel: Any, channel_config: Any, lead_preset_id: int) -> Tuple[Any, ...]:
    """决定 `resolve_cast` 结果的输入：名单配置、主演、实例。任何一样变了，缓存的名字就不能再用"""
    return (configured_cast_ids(channel_config), int(lead_preset_id), str(getattr(channel, "instance_key", "") or ""))


def _remember_aliases(chat_key: str, key: Tuple[Any, ...], cast: Sequence[CastMember]) -> None:
    aliases: list[str] = []
    for member in cast:
        aliases.extend(alias for alias in member.aliases if alias and alias not in aliases)
    _alias_cache[chat_key] = _AliasCache(
        key=key, aliases=tuple(aliases), expires_at=_clock() + CAST_ALIAS_CACHE_SECONDS
    )


def _cached_aliases(chat_key: str, key: Tuple[Any, ...]) -> Optional[Tuple[str, ...]]:
    cached = _alias_cache.get(chat_key)
    if cached is None or cached.key != key or _clock() >= cached.expires_at:
        return None
    return cached.aliases


# ---------------------------------------------------------------------------
# 进场判断（消息到达时）
# ---------------------------------------------------------------------------


def _stage(chat_key: str) -> _ChannelStage:
    stage = _stages.get(chat_key)
    if stage is None:
        stage = _ChannelStage()
        _stages[chat_key] = stage
    return stage


def _prune(window: Deque[float], now: float) -> None:
    while window and now - window[0] >= HOUR_SECONDS:
        window.popleft()


def _prune_users(stage: _ChannelStage, now: float) -> None:
    """每人每小时的计数：过了一小时的去掉，空了的人整个删掉，不让说过一次话的人一直占着一项"""
    for sender in list(stage.user_entries):
        window = stage.user_entries[sender]
        _prune(window, now)
        if not window:
            del stage.user_entries[sender]


def _addressed_at_start(text: str, aliases: Sequence[str]) -> bool:
    """句首叫她：名字在最前面，后面紧跟标点、空白或就此结束（「维里奈，你……」）

    「维里奈那家伙……」名字也在句首，但那是在说她、不是在叫她，算「被提到」。
    """
    head = _LEADING_NOISE.sub("", text)
    for alias in aliases:
        if alias and head.startswith(alias):
            rest = head[len(alias) :]
            if not rest or _VOCATIVE_FOLLOW.match(rest):
                return True
    return False


def addressed_at_start(text: str, name: str) -> bool:
    """句首在叫这个名字（「名字，……」）；给入站判「明示叫主演」用，规则与客串点名的句首判断相同"""
    name = str(name or "").strip()
    if not name:
        return False
    return _addressed_at_start(str(text or ""), (name,))


def is_named_match(match: Optional[CameoMatch]) -> bool:
    """这次命中是不是点名：点名客串，或在场客串时点名请主演回来。只是「被提到」（按概率出场）的不算"""
    return match is not None and match.request.reason in (REASON_NAMED, REASON_LEAD)


async def _quoted_speaker(message: Any) -> Optional[int]:
    """消息引用的那条 Bot 消息是谁说的；没引用或查不到时返回 None"""
    ext = getattr(message, "ext_data", None)
    ref = ext.get("ref_msg_id") if isinstance(ext, dict) else None
    if not ref:
        return None
    from nekro_agent.models.db_chat_message import DBChatMessage

    row = (
        await DBChatMessage.filter(chat_key=message.chat_key, message_id=str(ref), sender_id="-1")
        .order_by("-id")
        .first()
    )
    return getattr(row, "speaker_preset_id", None) if row is not None else None


def _calls_bot(message: Any) -> bool:
    """这条消息是不是在叫 Bot（@Bot / 回复 Bot / 以昵称开头）

    只 @全体成员 的不算：适配器照旧把 `is_tome` 置真（照常开一轮），另在 `ext_data.at_all_only` 标明
    这是发给全群的公告。口径与 `message_service` 判「明示叫 Bot」一致，否则公告里提到客串或主演的名字
    会在这里被当成点名，绕过 @全体成员 不算明示的约定。
    """
    if not getattr(message, "is_tome", 0):
        return False
    ext = getattr(message, "ext_data", None)
    return not (isinstance(ext, dict) and ext.get("at_all_only"))


async def _is_named(message: Any, text: str, member: CastMember, *, tome: bool) -> bool:
    """点名：名字出现在消息里，并且 @Bot / 回复 Bot、名字在句首、或者引用的正是她说的话

    `tome` 是「这条 @Bot 算不算点名她」，由调用方按 `_calls_bot` 判：只 @全体成员 的不算；
    「@Bot + 主演名」也不算，@ 的是主演。
    """
    if tome:
        return True
    if _addressed_at_start(text, member.aliases):
        return True
    return await _quoted_speaker(message) == member.preset_id


def _strip_at_markup(text: str) -> str:
    """名字判断只看人打的字：把正文里的 at 标记整段换成空格

    OneBot 把句中的 @Bot 渲染成 `[@id:<Bot 号>;nickname:<主演名>@]`（Bot 自己的名字取频道主演的人设名），
    不去掉的话每个句中 @Bot 都像「@Bot + 主演名」，把在场客串请下场（K4：不带名字的 @Bot 归在场客串）；
    @ 一个群名片恰好是客串名字的群友，也会被当成提到她。只影响这里的判定，不改渲染和落库的正文。
    """
    return _AT_MARK.sub(" ", text)


def _live_cameo_pending(stage: Optional[_ChannelStage], now: float) -> bool:
    """已经登记、还没过期的客串出场请求"""
    if stage is None or stage.pending is None:
        return False
    pending = stage.pending
    return pending.kind == ROLE_CAMEO and now - pending.at <= pending.ttl


def _entry_block(
    stage: Optional[_ChannelStage],
    member: CastMember,
    *,
    named: bool,
    sender: str,
    now: float,
    channel_config: Any,
) -> Optional[Tuple[str, str]]:
    """新的一次出场过不过闸；挡下时返回 (原因, 细节)，放行返回 None

    原因是 cooldown / hourly / per_user / probability 之一。概率放在最后掷，前面挡下了就不掷。
    """
    cooldown = _int_setting(channel_config, "PERSONA_CAMEO_COOLDOWN_SECONDS", _DEFAULT_COOLDOWN_SECONDS)
    hourly = _int_setting(channel_config, "PERSONA_CAMEO_HOURLY_LIMIT", _DEFAULT_HOURLY_LIMIT)
    per_user = _int_setting(channel_config, "PERSONA_CAMEO_PER_USER_HOURLY_LIMIT", _DEFAULT_PER_USER_HOURLY_LIMIT)
    left_at = stage.left_at.get(member.preset_id) if stage is not None else None
    stint = stage.on_stage if stage is not None else None
    if stint is not None and stint.preset_id == member.preset_id:
        # 她还挂在场上但已经不能接着说了：这一轮收尾（最后一轮）或留场时长到点时就算退场，冷却从那时算
        left_at = min(now, stint.entered_at + stint.max_seconds)
    wait = cooldown / NAMED_COOLDOWN_DIVISOR if named else cooldown
    if left_at is not None and now - left_at < wait:
        return "cooldown", f"remaining={wait - (now - left_at):.0f}s"
    if stage is not None:
        _prune(stage.entries, now)
        if len(stage.entries) >= hourly:
            return "hourly", f"used={len(stage.entries)}/{hourly}"
        _prune_users(stage, now)
        user_window = stage.user_entries.get(sender)
        if user_window is not None and len(user_window) >= per_user:
            return "per_user", f"used={len(user_window)}/{per_user}"
    elif hourly <= 0:
        return "hourly", f"used=0/{hourly}"
    elif per_user <= 0:
        return "per_user", f"used=0/{per_user}"
    if not named:
        roll = _random()
        threshold = _probability(channel_config)
        if roll >= threshold:
            return "probability", f"roll={roll:.2f}, threshold={threshold:.2f}"
    return None


def _log_blocked(chat_key: str, preset_id: int, *, named: bool, why: str, detail: str) -> None:
    """客串没过闸：只是被提到的记 DEBUG；点名被挡下记 INFO（按频道、客串、原因限频），其余记 DEBUG

    不记消息原文。运维据此分得清「叫她没反应」是冷却、频道每小时上限、这个人的上限，还是概率没掷中。
    """
    line = f"客串未出场: chat_key={chat_key}, preset_id={preset_id}, named={named}, reason={why}, {detail}"
    if not named:
        logger.debug(line)
        return
    now = _clock()
    key = (chat_key, preset_id, why)
    last = _gate_logged.get(key)
    if last is not None and now - last < GATE_LOG_INTERVAL_SECONDS:
        logger.debug(line)
        return
    if len(_gate_logged) >= 1024:
        for stale in [k for k, at in _gate_logged.items() if now - at >= GATE_LOG_INTERVAL_SECONDS]:
            del _gate_logged[stale]
    _gate_logged[key] = now
    logger.info(line)


async def match_cameo(message: Any, channel: Any, channel_config: Any, *, lead_preset: Any) -> Optional[CameoMatch]:
    """一条人类消息要不要请客串出场（或请在场客串让位给主演）

    只判断、不登记：调用方确定这条消息会开回合时再 `register_pending`。命中时调用方按明示触发处理
    （与喊主演名字同一档）。冷却、每小时上限、每人上限与概率都在这里判；不过闸的返回 None，
    消息照常落库，主演照原规则决定回不回。

    名字判断前先去掉 at 标记（`_strip_at_markup`）。优先级是「点名客串 > 点名主演 > 被提到的客串」：
    主演被点名（名字在句首，或 @Bot 且正文里打了主演名）时，只是被提到的客串（在场的也一样）让位给主演。
    """
    if not is_enabled():
        return None
    if not is_group_channel(channel):
        # K12：一期只做群聊
        return None
    if not configured_cast_ids(channel_config):
        return None
    text = _strip_at_markup(str(getattr(message, "content_text", "") or ""))
    if not text.strip():
        return None
    chat_key = str(getattr(channel, "chat_key", "") or getattr(message, "chat_key", "") or "")
    lead_id = _preset_id_of(lead_preset)
    now = _clock()
    stage = _stages.get(chat_key)
    stint = stage.on_stage if stage is not None else None
    # 能接着说的在场客串；正在说最后一轮、留场超时还挂着的不算（见 `_can_continue`）
    on_stage = stint if stint is not None and _can_continue(stint, now) else None
    lead_name = str(getattr(lead_preset, "name", "") or "").strip()
    lead_aliases = (lead_name,) if len(lead_name) >= MIN_ALIAS_CHARS else ()
    # 只 @全体成员 的公告不算叫 Bot：名字在里面只算「被提到」（见 `_calls_bot`）
    tome = _calls_bot(message)
    lead_called = bool(lead_aliases and lead_name in text and (tome or _addressed_at_start(text, lead_aliases)))
    # 点名主演的请求只在有东西要让时才登记：有客串挂在场上、有待出场的客串请求，或这条消息提到了客串
    lead_matters = stint is not None or _live_cameo_pending(stage, now)

    # 文本预筛：消息里一个名单上的名字都没有、也不是有东西要让时的点名主演，就不可能命中，不去查库。
    # 绝大多数群消息在这里就结束；缓存随名单配置、主演、实例失效，见 `_alias_cache_key`。
    cache_key = _alias_cache_key(channel, channel_config, lead_id)
    cached = _cached_aliases(chat_key, cache_key)
    if cached is not None and not any(alias in text for alias in cached):
        if not (lead_called and lead_matters):
            return None
    cast = await resolve_cast(channel, channel_config, lead_preset_id=lead_id)
    _remember_aliases(chat_key, cache_key, cast)
    if not cast:
        return None
    sender = str(getattr(message, "platform_userid", "") or getattr(message, "sender_id", "") or "")

    mentioned_any = False
    candidates: list[Tuple[int, int, CastMember, bool]] = []
    for member in cast:
        positions = [text.find(alias) for alias in member.aliases if alias in text]
        if not positions:
            continue
        mentioned_any = True
        named = await _is_named(message, text, member, tome=tome and not lead_called)
        if lead_called and not named:
            # 点名主演 > 被提到的客串
            logger.debug(
                f"客串未出场: chat_key={chat_key}, preset_id={member.preset_id}, named=False, reason=lead_called"
            )
            continue
        candidates.append((0 if named else 1, min(positions), member, named))
    candidates.sort(key=lambda item: (item[0], item[1]))

    for _rank, _pos, member, named in candidates:
        reason = REASON_NAMED if named else REASON_MENTIONED
        if on_stage is not None and on_stage.preset_id == member.preset_id:
            # 她在场、还能接着说：叫她就是在跟她说话，不算新的一次出场，不过闸。
            # 这个请求只对「她还在场」成立：她这一轮说完就退场的话，`end_round` / `begin_round` 会把它作废
            request = _Request(
                kind=ROLE_CAMEO,
                preset_id=member.preset_id,
                reason=reason,
                at=now,
                ttl=PENDING_TTL_SECONDS,
                on_stage_hit=True,
            )
            return CameoMatch(request=request, sender=sender, counts_entry=False)
        blocked = _entry_block(stage, member, named=named, sender=sender, now=now, channel_config=channel_config)
        if blocked is not None:
            _log_blocked(chat_key, member.preset_id, named=named, why=blocked[0], detail=blocked[1])
            continue
        request = _Request(kind=ROLE_CAMEO, preset_id=member.preset_id, reason=reason, at=now, ttl=PENDING_TTL_SECONDS)
        return CameoMatch(request=request, sender=sender, counts_entry=True)

    if lead_called and (lead_matters or mentioned_any):
        request = _Request(kind=ROLE_LEAD, preset_id=lead_id, reason=REASON_LEAD, at=now, ttl=PENDING_TTL_SECONDS)
        return CameoMatch(request=request, sender=sender, counts_entry=False)
    return None


def register_pending(chat_key: str, match: CameoMatch) -> None:
    """消息确定会开回合时登记请求；同一批里留优先级高的那个

    这里不记每人每小时的次数：登记了不等于出场（被同一批里优先级更高的请求顶掉、过期、频道停用），
    真正进场时由 `begin_round` 记在引出她的那个人头上。
    """
    stage = _stage(chat_key)
    current = stage.pending
    now = _clock()
    if current is None or now - current.at > current.ttl or match.request.priority >= current.priority:
        stage.pending = replace(match.request, sender=match.sender, counts_entry=match.counts_entry)


# ---------------------------------------------------------------------------
# 一轮的开始与收尾
# ---------------------------------------------------------------------------


async def _window_start_id(chat_key: str) -> int:
    """客串评估窗口的下界：进场前最近 `CAMEO_EVALUATION_LOOKBACK_MESSAGES` 条里最早那条的 ID"""
    from nekro_agent.models.db_chat_message import DBChatMessage

    ids = await (
        DBChatMessage.filter(chat_key=chat_key)
        .order_by("-id")
        .limit(CAMEO_EVALUATION_LOOKBACK_MESSAGES)
        .values_list("id", flat=True)
    )
    return int(min(ids)) if ids else 0


async def _others_in_window(channel: Any, channel_config: Any, lead_id: int) -> bool:
    """主演轮：当前对话窗口里有没有别的人设说过的 Bot 发言"""
    from nekro_agent.models.db_chat_message import DBChatMessage

    floor = time.time() - float(getattr(channel_config, "AI_CHAT_CONTEXT_EXPIRE_SECONDS", 0) or 0)
    start = getattr(channel, "conversation_start_time", None)
    if start is not None:
        floor = max(floor, start.timestamp())
    query = DBChatMessage.filter(
        chat_key=channel.chat_key,
        sender_id="-1",
        send_timestamp__gte=int(floor),
        speaker_preset_id__isnull=False,
    )
    return await query.exclude(speaker_preset_id=lead_id).exists()


def _exit(chat_key: str, stage: _ChannelStage, why: str) -> None:
    stint = stage.on_stage
    if stint is None:
        return
    stage.on_stage = None
    now = _clock()
    stage.left_at[stint.preset_id] = now
    stage.last_exit = (stint.preset_id, stint.name, now)
    logger.info(f"客串退场: chat_key={chat_key}, preset_id={stint.preset_id}, rounds={stint.rounds}, why={why}")
    if CAMEO_EVALUATION_ENABLED and stint.rounds > 0:
        try:
            evaluation_scheduler(chat_key, stint.preset_id, stint.window_start_id)
        except Exception as exc:  # noqa: BLE001 - 评估是后台的事，不能拦住回合收尾
            logger.warning(f"登记客串好感评估失败（已忽略）: chat_key={chat_key}, error={type(exc).__name__}")


async def begin_round(channel: Any, one_time_code: str, *, channel_config: Any = None) -> Optional[StageSpeaker]:
    """一轮开始时定下这一轮谁说话

    Returns:
        本轮说话人；闸关、频道没配名单、名单里没有可用的人设时返回 None（调用方按今天的路径走）
    """
    if not is_enabled() or not one_time_code:
        return None
    chat_key = str(getattr(channel, "chat_key", "") or "")
    if not chat_key:
        return None
    if not is_group_channel(channel):
        # K12：一期只做群聊。入站的 `match_cameo` 已经不在私聊里登记请求，这里再卡一道：
        # `/cameo` 登记的、频道类型后来变了的，都不能让客串在私聊里出场
        _stages.pop(chat_key, None)
        return None
    effective = channel_config if channel_config is not None else await channel.get_effective_config()
    if not configured_cast_ids(effective):
        _stages.pop(chat_key, None)
        return None
    lead = await channel.get_preset()
    lead_id = _preset_id_of(lead)
    lead_name = str(getattr(lead, "name", "") or "")
    cast = await resolve_cast(channel, effective, lead_preset_id=lead_id)
    _remember_aliases(chat_key, _alias_cache_key(channel, effective, lead_id), cast)
    if not cast:
        _stages.pop(chat_key, None)
        return None
    by_id = {member.preset_id: member for member in cast}
    max_rounds = _int_setting(effective, "PERSONA_CAMEO_MAX_STAY_ROUNDS", _DEFAULT_MAX_STAY_ROUNDS, minimum=1)
    max_seconds = _int_setting(effective, "PERSONA_CAMEO_MAX_STAY_SECONDS", _DEFAULT_MAX_STAY_SECONDS, minimum=1)
    name_prefix = bool(getattr(effective, "PERSONA_CAMEO_NAME_PREFIX", True))

    stage = _stage(chat_key)
    now = _clock()
    _prune_users(stage, now)
    stint = stage.on_stage
    if stint is not None:
        if stint.lead_preset_id != lead_id:
            _exit(chat_key, stage, "lead_changed")
        elif stint.preset_id not in by_id:
            _exit(chat_key, stage, "removed_from_cast")
        elif now - stint.entered_at >= max_seconds or stint.rounds >= max_rounds:
            _exit(chat_key, stage, "stay_cap")

    pending = stage.pending
    stage.pending = None
    if pending is not None and now - pending.at > pending.ttl:
        pending = None
    if pending is not None and pending.on_stage_hit:
        current = stage.on_stage
        if current is None or current.preset_id != pending.preset_id:
            # 她在场时被叫到、免检登记的请求，取用时她已经退场（上一轮说完就走、刚才按封顶或换主演请下去）：
            # 作废，这一轮回到主演。不能把它当成一次新的出场，否则冷却、留场封顶和每小时上限都形同虚设
            logger.debug(f"在场时登记的客串请求已作废（她已退场）: chat_key={chat_key}, preset_id={pending.preset_id}")
            pending = None

    member: Optional[CastMember] = None
    reason = REASON_LEAD
    if pending is not None and pending.kind == ROLE_CAMEO and pending.preset_id in by_id:
        member = by_id[pending.preset_id]
        reason = pending.reason
    elif pending is not None and pending.kind == ROLE_LEAD:
        _exit(chat_key, stage, "lead_named")
    elif stage.on_stage is not None:
        member = by_id.get(stage.on_stage.preset_id)
        reason = REASON_STAYING

    if member is not None:
        current = stage.on_stage
        if current is not None and current.preset_id == member.preset_id:
            # 在场的她又被叫到：还是同一次在场，按「继续」算
            reason = REASON_STAYING
        else:
            if current is not None:
                _exit(chat_key, stage, "replaced")
            window_start = await _window_start_id(chat_key)
            stage.on_stage = _Stint(
                preset_id=member.preset_id,
                name=member.name,
                reason=reason,
                entered_at=now,
                lead_preset_id=lead_id,
                window_start_id=window_start,
            )
            _prune(stage.entries, now)
            stage.entries.append(now)
            if (
                pending is not None
                and pending.preset_id == member.preset_id
                and pending.counts_entry
                and pending.sender
            ):
                # 每人每小时的次数在真正进场时才记，记在引出她的那个人头上（管理员命令不记）
                stage.user_entries.setdefault(pending.sender, deque()).append(now)
            logger.info(f"客串出场: chat_key={chat_key}, preset_id={member.preset_id}, reason={reason}")
        stint = stage.on_stage
        assert stint is not None
        stint.rounds += 1
        stint.stay_requested = False
        stint.max_rounds = max_rounds
        stint.max_seconds = max_seconds
        speaker = StageSpeaker(
            chat_key=chat_key,
            role=ROLE_CAMEO,
            preset_id=member.preset_id,
            name=member.name,
            preset=member.preset,
            reason=reason,
            lead_preset_id=lead_id,
            lead_name=lead_name,
            cast=cast,
            max_rounds=max_rounds,
            max_seconds=max_seconds,
            round_index=stint.rounds,
            name_prefix=name_prefix,
        )
    else:
        recently_left = ""
        expire = float(getattr(effective, "AI_CHAT_CONTEXT_EXPIRE_SECONDS", 0) or 0)
        if stage.last_exit is not None and now - stage.last_exit[2] <= max(expire, float(max_seconds)):
            recently_left = stage.last_exit[1]
        speaker = StageSpeaker(
            chat_key=chat_key,
            role=ROLE_LEAD,
            preset_id=lead_id,
            name=lead_name,
            preset=lead,
            reason=REASON_LEAD,
            lead_preset_id=lead_id,
            lead_name=lead_name,
            cast=cast,
            max_rounds=max_rounds,
            max_seconds=max_seconds,
            name_prefix=name_prefix,
            others_in_window=await _others_in_window(channel, effective, lead_id),
            recently_left=recently_left,
        )
    _round_speakers[one_time_code] = speaker
    return speaker


def end_round(one_time_code: str, outcome: str) -> None:
    """一轮收尾：客串没要求留下、到了上限、或这一轮没正常收尾时退场"""
    speaker = _round_speakers.pop(one_time_code, None)
    if speaker is None or not speaker.is_cameo:
        return
    stage = _stages.get(speaker.chat_key)
    if stage is None or stage.on_stage is None or stage.on_stage.preset_id != speaker.preset_id:
        return
    stint = stage.on_stage
    if (
        outcome == "ok"
        and stint.stay_requested
        and stint.rounds < speaker.max_rounds
        and _clock() - stint.entered_at < speaker.max_seconds
    ):
        stint.stay_requested = False
        return
    why = "finished" if outcome == "ok" else f"round_{outcome}"
    pending = stage.pending
    if pending is not None and pending.on_stage_hit and pending.preset_id == stint.preset_id:
        # 她这一轮里被叫到、免检登记的请求随她退场作废（`begin_round` 也会再查一遍）
        stage.pending = None
    _exit(speaker.chat_key, stage, why)


# ---------------------------------------------------------------------------
# 按令牌取说话人（提示词组装、历史渲染、发送、工具）
# ---------------------------------------------------------------------------


def speaker_for_token(one_time_code: str) -> Optional[StageSpeaker]:
    """本轮说话人；没有登记（闸关、没配名单、预览、后台任务）时返回 None"""
    if not one_time_code:
        return None
    return _round_speakers.get(one_time_code)


def cameo_for_token(one_time_code: str) -> Optional[StageSpeaker]:
    """本轮是客串在说话时返回说话人，否则 None"""
    speaker = speaker_for_token(one_time_code)
    return speaker if speaker is not None and speaker.is_cameo else None


def cameo_preset_id(one_time_code: str) -> Optional[int]:
    """本轮客串的人设 ID；主演轮或没有登记时返回 None（调用方据此不传人设，各解析器照旧取频道人设）"""
    speaker = cameo_for_token(one_time_code)
    return speaker.preset_id if speaker is not None else None


def cameo_preset_id_for_ctx(ctx: Any) -> Optional[int]:
    """工具用：从 `ctx.one_time_code` 取本轮客串的人设 ID"""
    try:
        code = str(getattr(ctx, "one_time_code", "") or "")
    except Exception:  # noqa: BLE001 - 取不到令牌就当不是客串轮
        return None
    return cameo_preset_id(code)


def is_cameo_round(ctx: Any) -> bool:
    """这一轮是不是客串在说话（工具按它决定给不给）"""
    return cameo_preset_id_for_ctx(ctx) is not None


async def history_mark_target(channel: Any, channel_config: Any, one_time_code: str) -> Optional[int]:
    """渲染历史时「本轮说话人」的人设 ID；返回 None 表示不加 `by:other_persona` 标记

    闸关时第一行就返回，不查任何东西。登记了本轮说话人就用它；没登记（预览、没配名单的频道）时，
    只有 `speaker_marks_enabled` 成立才按主演标。
    """
    if not is_enabled():
        return None
    speaker = speaker_for_token(one_time_code)
    if speaker is not None:
        return speaker.preset_id
    if not speaker_marks_enabled(channel_config):
        return None
    from nekro_agent.services.identity_scope import resolve_preset_id

    return await resolve_preset_id(channel)


def send_speaker_for(ctx: Any) -> Optional[SendSpeaker]:
    """发送路径：这次带 `ctx` 的发送是不是客串在说；是就返回要落库的说话人"""
    preset_id = cameo_preset_id_for_ctx(ctx)
    if preset_id is None:
        return None
    speaker = cameo_for_token(str(getattr(ctx, "one_time_code", "") or ""))
    if speaker is None:
        return None
    return SendSpeaker(preset_id=speaker.preset_id, name=speaker.name)


def name_prefix_for(ctx: Any) -> str:
    """K6：客串发言发出去时加的名字前缀；不是客串轮或频道关了前缀时为空串"""
    speaker = cameo_for_token(str(getattr(ctx, "one_time_code", "") or ""))
    if speaker is None or not speaker.name_prefix:
        return ""
    return NAME_PREFIX_TEMPLATE.format(name=_clip(speaker.name))


@contextmanager
def sending_as(speaker: Optional[SendSpeaker]) -> Iterator[None]:
    """在这次发送（含适配器自己落库）期间记住说话人；`push_bot_message` 落库时读它"""
    if speaker is None:
        yield
        return
    token = _sending.set(speaker)
    try:
        yield
    finally:
        _sending.reset(token)


def current_send_speaker() -> Optional[SendSpeaker]:
    """正在发送的这条消息的说话人；不在客串的发送里时为 None（落库按主演）"""
    return _sending.get()


# ---------------------------------------------------------------------------
# 舞台说明（K18：宿主写进系统提示词的一小段）
# ---------------------------------------------------------------------------

_REASON_LINES = {
    REASON_NAMED: "你是因为群友叫你而出场的。",
    REASON_MENTIONED: "你是因为群友提到你而出场的。",
    REASON_COMMAND: "你是管理员请上来的。",
}


def _fit(lines: list[str], limit: int) -> str:
    body = "\n".join(line for line in lines if line)
    return body if len(body) <= limit else body[: limit - 1] + "…"


def render_stage_note(
    speaker: Optional[StageSpeaker], one_time_code: str, *, bot_id: str = "", stay_tool: bool = False
) -> str:
    """本轮的舞台说明；不需要时返回空串

    只写事实（谁、为什么出场、哪些话不是你说的、怎么留下），不写剧情措辞：怎么演交给人设卡。
    客串轮不超过 `CAMEO_NOTE_MAX_CHARS` 字，主演轮不超过 `LEAD_NOTE_MAX_CHARS` 字（都不含标签）；
    主演轮只在窗口里有别的人设说过话、或客串刚退场时出现。
    """
    if speaker is None:
        return ""
    lead = _clip(speaker.lead_name) or "主演"
    if speaker.is_cameo:
        me = _clip(speaker.name)
        others = [_clip(member.name) for member in speaker.cast if member.preset_id != speaker.preset_id]
        account = f"（id:{_clip(bot_id, 32)}）" if bot_id else ""
        if speaker.reason == REASON_STAYING:
            reason_line = f"你上一轮留了下来，这是你这次在场的第 {speaker.round_index} 轮。"
        else:
            reason_line = _REASON_LINES.get(speaker.reason, "")
        exit_line = (
            f"说完你会自动退场；想留下来，调用 stay_on_stage（最多连续 {speaker.max_rounds} 轮）。"
            if stay_tool
            else "说完你会自动退场。"
        )

        def build(names: list[str]) -> list[str]:
            roster = "、".join([f"{lead}（主演）", f"{me}（你）", *[f"{name}（客串）" for name in names]])
            return [
                f"你现在是「{me}」，在这个频道客串。主演是「{lead}」，你们共用同一个账号{account}。",
                f"在场名单：{roster}。",
                reason_line,
                "历史里标着 by:other_persona 的 Bot 发言不是你说的，是借这个账号说话的其他角色，名字在引号里。",
                exit_line,
            ]

        names = list(others)
        lines = build(names)
        while names and len("\n".join(line for line in lines if line)) > CAMEO_NOTE_MAX_CHARS:
            names.pop()
            lines = build(names)
        body = _fit(lines, CAMEO_NOTE_MAX_CHARS)
    else:
        if not speaker.others_in_window and not speaker.recently_left:
            return ""
        names = [_clip(member.name) for member in speaker.cast]

        def build_lead(shown: list[str]) -> list[str]:
            # 标记只说明「不是你说的」：窗口里也可能有换主演之前的旧主演说的话，不能断言都是客串说的
            left = f"；{_clip(speaker.recently_left)}刚才出场过，已经退场。" if speaker.recently_left else "。"
            return [
                f"你是这个频道的主演「{lead}」。这个账号上还有客串：{'、'.join(shown) or '其他角色'}。",
                f"历史里标着 by:other_persona 的 Bot 发言不是你说的{left}",
            ]

        lines = build_lead(names)
        while len(names) > 1 and len("\n".join(lines)) > LEAD_NOTE_MAX_CHARS:
            names.pop()
            lines = build_lead(names)
        body = _fit(lines, LEAD_NOTE_MAX_CHARS)
    return f"<{one_time_code} | stage>\n{body}\n</{one_time_code} | stage>"


# ---------------------------------------------------------------------------
# 客串自己调的工具与管理员命令
# ---------------------------------------------------------------------------

STAY_OK = "ok"
STAY_NOT_CAMEO = "not_cameo"
STAY_AT_CAP = "at_cap"


def request_stay(one_time_code: str) -> Tuple[str, Optional[StageSpeaker]]:
    """客串要求这一轮结束后留下（`stay_on_stage`）；宿主封顶"""
    speaker = cameo_for_token(one_time_code)
    if speaker is None:
        return STAY_NOT_CAMEO, None
    stage = _stages.get(speaker.chat_key)
    stint = stage.on_stage if stage is not None else None
    if stint is None or stint.preset_id != speaker.preset_id:
        return STAY_NOT_CAMEO, None
    if stint.rounds >= speaker.max_rounds or _clock() - stint.entered_at >= speaker.max_seconds:
        return STAY_AT_CAP, speaker
    stint.stay_requested = True
    return STAY_OK, speaker


def request_entry(chat_key: str, preset_id: int) -> None:
    """管理员 `/cameo 名字`：请她下一轮出场（不过冷却与上限）"""
    stage = _stage(chat_key)
    stage.pending = _Request(
        kind=ROLE_CAMEO,
        preset_id=int(preset_id),
        reason=REASON_COMMAND,
        at=_clock(),
        ttl=COMMAND_PENDING_TTL_SECONDS,
    )


def dismiss(chat_key: str) -> Optional[str]:
    """管理员 `/cameo 下场`：请在场客串退场；返回她的名字，没人在场时返回 None"""
    stage = _stages.get(chat_key)
    if stage is None:
        return None
    stage.pending = None
    if stage.on_stage is None:
        return None
    name = stage.on_stage.name
    _exit(chat_key, stage, "dismissed")
    return name


def on_channel_reset(chat_key: str) -> None:
    """频道 `/reset`：舞台跟着对话一起重来

    在场客串按 `reset` 退场（退场流程照常走，评估也照常登记；评估与主演的一样只读重置后的对话，
    重置前那段不再评），待生效的出场 / 让位请求（含 `/cameo` 登记的）作废，「刚退场」的提示也清掉——
    新对话的历史里没有她的话，主演的舞台说明不能再说她刚出场过。
    冷却（`left_at`）与每小时、每人每小时的计数保留：`/reset` 不能用来绕过出场限流。
    正在跑的那一轮按令牌登记的说话人不动；它收尾时她已经不在场，`end_round` 直接返回。
    """
    stage = _stages.get(chat_key)
    if stage is None:
        return
    _exit(chat_key, stage, "reset")
    stage.pending = None
    stage.last_exit = None


def on_stage_status(chat_key: str) -> Optional[Tuple[int, str, int, float]]:
    """在场客串 (人设, 名字, 已说轮数, 已在场秒数)；没人在场时 None

    留场时长已到、只是还没等到下一轮把她请下去的，按不在场算（与消息到达时的判定同一口径）。
    """
    stage = _stages.get(chat_key)
    if stage is None or stage.on_stage is None:
        return None
    stint = stage.on_stage
    now = _clock()
    if _past_time_cap(stint, now):
        return None
    return stint.preset_id, stint.name, stint.rounds, max(0.0, now - stint.entered_at)


@dataclass(frozen=True)
class GateStatus:
    """`/cameo` 列表用的闸门现状（只读快照，不改舞台状态）"""

    hourly_used: int
    hourly_limit: int
    per_user_limit: int
    # 还在冷却里的客串：(人设, 被点名还要等几秒, 被提到还要等几秒)
    cooldowns: Tuple[Tuple[int, float, float], ...]


def gate_status(chat_key: str, channel_config: Any) -> GateStatus:
    """本频道这一小时出场了几次、哪些客串还在冷却；给管理员排查「叫她怎么没反应」用"""
    hourly = _int_setting(channel_config, "PERSONA_CAMEO_HOURLY_LIMIT", _DEFAULT_HOURLY_LIMIT)
    per_user = _int_setting(channel_config, "PERSONA_CAMEO_PER_USER_HOURLY_LIMIT", _DEFAULT_PER_USER_HOURLY_LIMIT)
    cooldown = _int_setting(channel_config, "PERSONA_CAMEO_COOLDOWN_SECONDS", _DEFAULT_COOLDOWN_SECONDS)
    stage = _stages.get(chat_key)
    if stage is None:
        return GateStatus(hourly_used=0, hourly_limit=hourly, per_user_limit=per_user, cooldowns=())
    now = _clock()
    used = sum(1 for at in stage.entries if now - at < HOUR_SECONDS)
    cooldowns: list[Tuple[int, float, float]] = []
    for preset_id, left_at in stage.left_at.items():
        since = now - left_at
        mentioned_left = max(0.0, cooldown - since)
        if mentioned_left <= 0:
            continue
        named_left = max(0.0, cooldown / NAMED_COOLDOWN_DIVISOR - since)
        cooldowns.append((preset_id, named_left, mentioned_left))
    return GateStatus(hourly_used=used, hourly_limit=hourly, per_user_limit=per_user, cooldowns=tuple(cooldowns))


def pending_status(chat_key: str) -> Optional[Tuple[str, int, str]]:
    """待生效的请求 (类型, 人设, 原因)；没有或已过期时 None"""
    stage = _stages.get(chat_key)
    if stage is None or stage.pending is None:
        return None
    pending = stage.pending
    if _clock() - pending.at > pending.ttl:
        return None
    return pending.kind, pending.preset_id, pending.reason


def reset_stage() -> None:
    """清空全部舞台状态（测试用）"""
    _stages.clear()
    _round_speakers.clear()
    _warned_invalid.clear()
    _alias_cache.clear()
    _gate_logged.clear()


__all__ = [
    "CAMEO_EVALUATION_ENABLED",
    "CAMEO_EVALUATION_LOOKBACK_MESSAGES",
    "CAMEO_NOTE_MAX_CHARS",
    "CAST_ALIAS_CACHE_SECONDS",
    "LEAD_NOTE_MAX_CHARS",
    "MAX_CAST",
    "NAMED_COOLDOWN_DIVISOR",
    "GATE_LOG_INTERVAL_SECONDS",
    "CameoMatch",
    "CastMember",
    "GateStatus",
    "SendSpeaker",
    "StageSpeaker",
    "addressed_at_start",
    "begin_round",
    "cameo_for_token",
    "cameo_preset_id",
    "cameo_preset_id_for_ctx",
    "configured_cast_ids",
    "current_send_speaker",
    "dismiss",
    "end_round",
    "gate_status",
    "history_mark_target",
    "is_cameo_round",
    "is_enabled",
    "is_group_channel",
    "is_named_match",
    "is_other_persona",
    "match_cameo",
    "name_prefix_for",
    "on_channel_reset",
    "on_stage_status",
    "pending_status",
    "register_pending",
    "render_stage_note",
    "request_entry",
    "request_stay",
    "reset_stage",
    "resolve_cast",
    "send_speaker_for",
    "sending_as",
    "speaker_for_token",
    "speaker_marks_enabled",
]
