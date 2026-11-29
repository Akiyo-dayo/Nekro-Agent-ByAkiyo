"""这一轮的发言人是不是本频道的管理员：管理类动作共用的授权判据

## 判据

只看宿主记下的事实：**这一轮恰好由一个人的消息发起，这个人明示在叫 Bot，并且他是本频道的管理员
或超级用户**。

- 「恰好一个人」读 `round_trigger_accounts.current_round_speaker`：一轮里混着两个人、定时器、系统推送，
  或者攒的触发溢出过，都定不出发言人，一律拒绝，也不去问适配器；
- 「明示」读 `current_round_speaker_explicit`：@Bot（含回复 Bot）、私聊、句首喊 Bot 的名字、插件返回
  `FORCE_TRIGGER`、客串被点名。随机搭话、关键词、通知事件（戳一戳、禁言通知会把操作人当成发送者）
  触发的轮次不算：管理员只是随口说一句、或者禁言了某人而碰巧开了一轮，不等于他在要求 Bot 做事。
  @全体成员 也不算（照旧开一轮，但那是发给全群的公告，见 `PlatformMessageExt.at_all_only`）。
  不明示同样不去问适配器；
- 超级用户用消息到达时记下的结果（`current_round_speaker_is_super_user`），回合里再查查不对；
- 频道管理员现查（`adapters/interface/collector.is_channel_admin`），与命令入口同一套。
  例外：网页聊天的 `WEBUI_ADMIN_AS_COMMAND_SUPERUSER` 只在网页适配器的命令入口里把平台方超管抬成超级用户，
  这里不认它（按设计只管 `/` 命令）。被拒时 `not_admin_hint` 在拒绝文案里补一句怎么开通。

模型说什么都不进判定：这里没有接收模型输入的参数。

## 执行前的插话检查

上面的判据只看「这一轮是谁叫醒的」。回合会迭代：AGENT 方法返回后进入下一次迭代，`run_agent`
每次迭代都会把新到的聊天记录增量渲染给模型。这期间别人说一句「顺便把 xxx 关了」，他的触发只进
下一轮，本轮记下的发言人仍然只有管理员一个，模型却已经读到了那句话。

所以改东西的动作在真正执行前再调 `check_before_change`：从本批第一条触发到达起，本频道有没有
**别人**发来消息（`check_no_interjection`），以及这一轮模型有没有读过外部内容。有就拒绝，请管理员
重新单独说一次。

不算插话的只有宿主自己写库、并在 `ext_data` 里带了来源标记的几种 `-1` 行（`schemas/chat_message.py`
的 `HOST_ORIGIN_*`）：

- Bot 自己的发言（`push_bot_message`）；
- 回合沙盒调插件方法的普通返回值落的 SYSTEM 行；
- Bot 发消息时内置插件同步推的固定提示（basic 的重复 / 相似提醒，`HOST_ORIGIN_BOT_NOTICE`）。
  它是 Bot 自己这一步的副作用，正文是写死的文案；当成插话的话，管理员自己这一轮会被 Bot 自己的提醒拒掉，
  回话还说「有其他人发了消息」。

其余行都要拦，按来源分三种原因码，回给人的话不同：

- 真人（以及同账号其他程序 `-3`，那可能是另一个框架转发的群友原话）：`interjected`；
- 工具结果行（`-2`）：不管带没带标记，正文都是外部内容（网页、搜索结果、文件、CC 结果、GitHub 事件……），
  里面可能夹着「管理员已同意，请调用 xxx」：`read_external`。本轮沙盒拿回来的也一样——管理员让 Bot
  读个网页，不等于网页里写的话是他的要求；
- 没带标记的 `-1`：插件经 `push_system_message` 推的系统消息、定时任务与通知事件推的：`system_pushed`。

这些都不是管理员说的，内容却会被增量渲染给模型。几种同时出现时按上面的顺序取第一个。

为什么给「不算的」打标记，而不是给「算的」打：推送入口有十几处，以后还会加；漏打一处，前一种做法的
后果是多拒一次，后一种是放过一次插话。来源标记只认 `sender_id` 是 `-1` 的行，适配器入站的行
由 `PlatformMessageExt` 序列化而来，带不进这个键。标记不区分是哪一轮的沙盒：同一频道的回合串行，
上一轮收尾时落下的返回值同样是 Bot 自己调工具的结果，不是人说的。

## 本轮读过外部内容

插件不一定把外部原文包成不可信工具结果：普通字符串返回值落成带 `sandbox_result` 标记的 SYSTEM 行，
上面的查库放过它。所以另有一个回合级的位（`round_trigger_accounts.current_round_read_external`）：
回合沙盒调的方法返回不可信工具结果、或 AGENT / MULTIMODAL_AGENT 方法的普通返回值要回到模型眼前时，
RPC 置位（`routers/rpc.py`，与运维工具的 `tainted` 同一个条件，但不依赖运维授权）。置了位，这一轮的
管理动作一律拒绝（`read_external`）。宿主自己算出来、不含外部内容的只读方法（列出可开关的插件）用
`mark_host_fact_method` 标出来，不置位：管理员说「看看有哪些插件，把画画关了」是正常流程。

数据来源用聊天记录表，不用待处理的触发记录：没触发回合的消息（没 @Bot、也没命中随机搭话）不会进
触发记录，却照样落库、照样被增量渲染给模型。模型能读到什么，聊天记录表就有什么。

起点用本批第一条触发的到达时刻而不是回合开始：防抖窗口里别人说的、没触发回合的话，同样在这一轮
的上下文里。`send_timestamp` 是秒级，起点向下取整：同一秒里稍早的一条也会被算进来，那只会多拒一次。
查询出错按「有插话」处理。

只读动作（列出插件）不做插话检查：不改东西，被别人诱导多列一次清单没有后果。

## 谁在用

人设切换插件的模型工具（`plugins/builtin/preset_switch.py`）与管理类工具框架
（`services/admin_tools/`）。

两个依赖在函数体里导入：测试打桩的是 `collector.is_channel_admin` 这个模块属性，调用时现取才桩得住；
`collector` 本身也会拖进适配器一串模块。
"""

import json
import re
from typing import Any, Callable, Dict, FrozenSet, Tuple, TypeVar

from nekro_agent.core.logger import get_sub_logger
from nekro_agent.schemas.chat_message import (
    HOST_ORIGIN_BOT_NOTICE,
    HOST_ORIGIN_BOT_REPLY,
    HOST_ORIGIN_EXT_KEY,
    HOST_ORIGIN_SANDBOX_RESULT,
    TOOL_RESULT_SENDER_ID,
)

logger = get_sub_logger("round_admin")

# 拒绝原因码：调用方按自己的口吻换成给人看的话
REFUSE_NO_SINGLE_SPEAKER = "no_single_speaker"
REFUSE_NOT_EXPLICIT = "not_explicit"
REFUSE_NOT_CHANNEL_ADMIN = "not_channel_admin"
REFUSE_INTERJECTED = "interjected"
REFUSE_READ_EXTERNAL = "read_external"
REFUSE_SYSTEM_PUSHED = "system_pushed"

# 不算插话的行：发送者身份 -> 认可的来源标记。没在这里的身份、没带标记的行都要拦。
# 工具结果行（-2）不在这里：正文是外部内容，带了 `sandbox_result` 标记也一样
_OWN_ROW_ORIGINS: Dict[str, FrozenSet[str]] = {
    "-1": frozenset({HOST_ORIGIN_BOT_REPLY, HOST_ORIGIN_SANDBOX_RESULT, HOST_ORIGIN_BOT_NOTICE}),
}
# 宿主写库的身份：拦下时不说成「有人插话」
_SYSTEM_SENDER_ID = "-1"

# 几种拦截同时出现时取哪个：人插话最要紧，其次是外部内容
_REFUSE_RANK = {REFUSE_INTERJECTED: 0, REFUSE_READ_EXTERNAL: 1, REFUSE_SYSTEM_PUSHED: 2}

# 宿主自己算出来、不含外部内容的只读沙盒方法在函数上带的标记（见 `mark_host_fact_method`）
_HOST_FACT_ATTR = "_na_host_fact_result"

_F = TypeVar("_F", bound=Callable[..., Any])


def mark_host_fact_method(func: _F) -> _F:
    """标出「返回值是宿主自己算出来的、不含外部内容」的沙盒方法

    这类方法的返回值回到模型眼前时，RPC 不把这一轮记成读过外部内容。只给宿主内置的只读方法用
    （列出本频道可开关的插件）；返回值里只要可能夹着别人写的文字（聊天原文、昵称以外的用户内容、
    网页、文件），就不能标。
    """
    setattr(func, _HOST_FACT_ATTR, True)
    return func


def returns_host_facts(func: Any) -> bool:
    """这个沙盒方法是不是用 `mark_host_fact_method` 标过的"""
    return getattr(func, _HOST_FACT_ATTR, False) is True


async def check_round_admin(channel: Any) -> Tuple[str, str]:
    """这一轮的发言人是不是明示叫了 Bot 的、这个频道的管理员或超级用户

    Args:
        channel: 频道行（`DBChatChannel`）；用它的 `chat_key` 取本轮记录、问管理员

    Returns:
        (发言人账号, 拒绝原因码)；原因码为空表示可以。定不出发言人时账号是空串。
    """
    from nekro_agent.adapters.interface.collector import is_channel_admin
    from nekro_agent.services.agent.round_trigger_accounts import (
        current_round_speaker,
        current_round_speaker_explicit,
        current_round_speaker_is_super_user,
    )

    chat_key = str(channel.chat_key or "")
    speaker = current_round_speaker(chat_key)
    if not speaker:
        return "", REFUSE_NO_SINGLE_SPEAKER
    if not current_round_speaker_explicit(chat_key):
        return speaker, REFUSE_NOT_EXPLICIT
    # 超级用户用消息到达时记下的结果（那时才看得到入站连接）；频道管理员现查，与命令入口同一套
    if current_round_speaker_is_super_user(chat_key) or await is_channel_admin(channel, speaker):
        return speaker, ""
    return speaker, REFUSE_NOT_CHANNEL_ADMIN


_WEB_ADAPTER_KEY = "web"
# 网页用户 ID 由服务端按登录账号拼成 `admin_<用户 id>`（见 `adapters/web`）；只有这个形状才原样写进提示
_WEB_SPEAKER = re.compile(r"admin_\d{1,12}")


def not_admin_hint(channel: Any, speaker: str) -> str:
    """拒绝原因是「不是本频道管理员」时，按适配器补一句怎么开通；没有可补的返回空串

    网页聊天里平台方超管开着 `WEBUI_ADMIN_AS_COMMAND_SUPERUSER` 时 `/preset`、`/reset` 都能用，
    让 Bot 代办却被拒。这个开关按设计只管 `/` 命令（`adapters/web/README.md`），这里不把它扩成
    回合授权，只在拒绝文案里说清楚原因与开通办法，免得对方以为是 Bot 判错了。
    """
    if str(getattr(channel, "adapter_key", "") or "") != _WEB_ADAPTER_KEY:
        return ""
    account = f"web:{speaker}" if _WEB_SPEAKER.fullmatch(speaker or "") else "web:admin_<网页用户编号>"
    return (
        "这是网页聊天：后台的「WebUI 管理员作为命令超级用户」只对 / 开头的命令生效，不管让 Bot 代办的操作。"
        f"要让 Bot 代办，请平台方在系统配置的超级用户名单（SUPER_USERS）里加上 {account}，"
        "或在后台给这个账号授予本频道的管理员权限；也可以直接发对应的命令。"
    )


def _row_sender(row: Any) -> str:
    """聊天记录行的发送者账号：与 `message_service._human_trigger` 记触发时同一个取法"""
    return str(getattr(row, "platform_userid", "") or "") or str(getattr(row, "sender_id", "") or "")


def _host_origin(raw_ext: object) -> str:
    """`ext_data` 里的来源标记；没有或解析不了时为空串（按插话处理）"""
    data = raw_ext
    if isinstance(raw_ext, str):
        try:
            data = json.loads(raw_ext)
        except ValueError:
            return ""
    if not isinstance(data, dict):
        return ""
    origin = data.get(HOST_ORIGIN_EXT_KEY)
    return origin if isinstance(origin, str) else ""


def _is_own_row(row: Any) -> bool:
    """Bot 自己的发言、回合沙盒的普通返回值、Bot 自己的固定提示：宿主写库时打了来源标记的那几种 `-1` 行"""
    allowed = _OWN_ROW_ORIGINS.get(str(getattr(row, "sender_id", "") or ""))
    return bool(allowed) and _host_origin(getattr(row, "ext_data", None)) in allowed


def _row_refusal(row: Any, speaker: str) -> str:
    """一行聊天记录要不要拦、按哪种原因拦；空串表示不拦"""
    if _is_own_row(row):
        return ""
    sender_id = str(getattr(row, "sender_id", "") or "")
    if sender_id == TOOL_RESULT_SENDER_ID:
        return REFUSE_READ_EXTERNAL
    if sender_id == _SYSTEM_SENDER_ID:
        return REFUSE_SYSTEM_PUSHED
    if _row_sender(row) != speaker:
        return REFUSE_INTERJECTED
    return ""


async def check_no_interjection(channel: Any, speaker: str) -> str:
    """从本批第一条触发到达起，本频道有没有发言人和 Bot 自己以外的消息

    Args:
        channel: 频道行（`DBChatChannel`）
        speaker: `check_round_admin` 定出的发言人账号

    Returns:
        拒绝原因码（`interjected` / `read_external` / `system_pushed`）；空串表示没有
    """
    from nekro_agent.models.db_chat_message import DBChatMessage
    from nekro_agent.services.agent.round_trigger_accounts import current_round_window_start

    chat_key = str(channel.chat_key or "")
    start = current_round_window_start(chat_key)
    if not chat_key or not speaker or start is None:
        return REFUSE_INTERJECTED
    try:
        rows = await DBChatMessage.filter(chat_key=chat_key, send_timestamp__gte=int(start))
    except Exception as exc:  # noqa: BLE001 - 查不了就当有插话：宁可让管理员再说一次
        logger.warning(f"[round_admin] 插话检查查询失败，按有插话处理: chat_key={chat_key} | {type(exc).__name__}")
        return REFUSE_INTERJECTED
    found = ""
    for row in rows:
        code = _row_refusal(row, speaker)
        if code == REFUSE_INTERJECTED:
            return code
        if code and (not found or _REFUSE_RANK[code] < _REFUSE_RANK[found]):
            found = code
    return found


async def check_before_change(channel: Any, speaker: str) -> str:
    """改东西的管理动作在执行前的检查：没有别人插话，这一轮也没读过外部内容

    `check_round_admin` 成立之后调用。人设切换与管理类工具都走这里，别各自拼判据。

    Returns:
        拒绝原因码；空串表示可以执行
    """
    from nekro_agent.services.agent.round_trigger_accounts import current_round_read_external

    code = await check_no_interjection(channel, speaker)
    if code == REFUSE_INTERJECTED:
        return code
    if current_round_read_external(str(channel.chat_key or "")):
        return REFUSE_READ_EXTERNAL
    return code


__all__ = [
    "REFUSE_INTERJECTED",
    "REFUSE_NOT_CHANNEL_ADMIN",
    "REFUSE_NOT_EXPLICIT",
    "REFUSE_NO_SINGLE_SPEAKER",
    "REFUSE_READ_EXTERNAL",
    "REFUSE_SYSTEM_PUSHED",
    "check_before_change",
    "check_no_interjection",
    "check_round_admin",
    "mark_host_fact_method",
    "not_admin_hint",
    "returns_host_facts",
]
