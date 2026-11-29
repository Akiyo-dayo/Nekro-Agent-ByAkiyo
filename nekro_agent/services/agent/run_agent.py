import asyncio
import datetime
import json
import os
import re
import time
from collections import deque
from pathlib import Path
from typing import Any, Awaitable, Callable, Dict, List, Optional, Tuple

from nekro_agent.core.config import CoreConfig, ModelConfigGroup
from nekro_agent.core.logger import get_sub_logger
from nekro_agent.core.os_env import PROMPT_ERROR_LOG_DIR, PROMPT_LOG_DIR
from nekro_agent.models.db_chat_channel import DBChatChannel
from nekro_agent.models.db_exec_code import ExecStopType
from nekro_agent.schemas.agent_ctx import AgentCtx
from nekro_agent.schemas.chat_message import ChatMessage
from nekro_agent.services import persona_stage
from nekro_agent.services.affection.suppression import lift_narrative_suppression, suppress_narrative
from nekro_agent.services.agent.provider_refusal import (
    detect_provider_refusal as detect_text_provider_refusal,
)
from nekro_agent.services.agent.provider_refusal import (
    normalize_for_match,
)
from nekro_agent.services.agent.round_trigger_accounts import begin_round_triggers, clear_round_triggers
from nekro_agent.services.agent.session_token import attach_untrusted_result, register_session_token
from nekro_agent.services.memory import prompt_rounds
from nekro_agent.services.memory.round_recall import commit_round_recall, discard_round_recall
from nekro_agent.services.ops_agent.round_grant import close_round as close_ops_round
from nekro_agent.services.ops_agent.round_grant import open_round as open_ops_round
from nekro_agent.services.ops_agent.triggers import round_trigger_book
from nekro_agent.services.plugin.collector import plugin_collector
from nekro_agent.services.plugin.scope import instance_scope
from nekro_agent.services.sandbox.runner import build_container_key, limited_run_code
from nekro_agent.services.tavern import runtime as tavern_runtime
from nekro_agent.services.usage import (
    LLMUsageContext,
    LLMUsageScene,
    resolve_model_group_name,
    usage_scope,
)
from nekro_agent.services.worldbook import lookup as wb_lookup
from nekro_agent.services.worldbook import runtime as wb_runtime
from nekro_agent.tools.tenant_egress import is_tenant_owned_group

from . import round_lead, run_journal
from .claude_native import prefill_text_as_sent
from .creator import OpenAIChatMessage
from .model_capability import (
    _CONTENT_REJECT_STATUS,
    LLMFailureKind,
    _extract_status_code,
    classify_llm_failure,
    has_image_segments,
    note_capability_ok,
    note_capability_unsupported,
    strip_image_segments,
    supports_vision,
)
from .openai import EmptyLLMResponseError, OpenAIResponse, gen_openai_chat_response, log_pending_chat_key
from .prefill import PREFILL_CAPABILITY, PrefillSpec, merge_prefill, prefill_message
from .resolver import ParsedCodeRunData, parse_chat_response
from .round_prompt import build_round_prompt
from .templates.history import render_history_data
from .upstream_redaction import collect_llm_secret_values, redact_upstream_text

# 使用deque保存最近100条错误日志路径

logger = get_sub_logger("agent_runtime")
RECENT_ERR_LOGS = deque(maxlen=100)

# 模型名会被拿去当文件名（错误落盘日志），而 `openai/gpt-4o` 这类带斜杠的模型名会让
# `save_log` 顺手 mkdir 出一层子目录，把错误日志散到各处
_UNSAFE_FILENAME_CHARS = re.compile(r"[^A-Za-z0-9._-]")


def _summarize_runtime_text(text: str, limit: int = 160) -> str:
    compact = " ".join(text.strip().split())
    if not compact:
        return ""
    return compact if len(compact) <= limit else compact[: limit - 1] + "…"


class AllLLMRequestsFailedError(ValueError):
    """All LLM API retries are exhausted for a single agent request.

    `kinds` 带上每一次尝试的归类，让调用方能给出**可辨识的**用户回执：
    「一个字都没返回」和「网络打不通」对用户而言不是同一件事。

    `attempts` 是同一批尝试的**记录形态**（`run_journal.AttemptNote`）：回执只需要大类，
    而自省工具 `get_recent_run_failures` 要说清「几次、各自是什么、有没有切到备用组」。
    两者同源不同粒度，都由 `send_agent_request` 在同一个失败现场产出。
    """

    def __init__(
        self,
        message: str = "所有 LLM 请求失败",
        *,
        kinds: Optional[List[LLMFailureKind]] = None,
        attempts: Optional[List[run_journal.AttemptNote]] = None,
    ):
        super().__init__(message)
        self.kinds: List[LLMFailureKind] = list(kinds or [])
        self.attempts: List[run_journal.AttemptNote] = list(attempts or [])


class AgentRoundUnfinishedError(RuntimeError):
    """迭代次数耗尽，这一轮始终没有以 NORMAL 收尾

    改造前这条路径是**彻底静默**的：`run_agent` 的 for 循环自然结束、函数返回 None，
    既不抛异常、也不打 ERROR、聊天里也没有任何回执。表现就是「机器人偶尔就是不理人」。
    """


class AgentNoExecutableCodeError(RuntimeError):
    """连续多次都没能从模型回复里取出可执行代码，提前收尾

    与 `AgentRoundUnfinishedError` **必须分开**，因为处置完全不同：这条是「模型压根没在写代码」
    （安全拒答、纯散文回复、围栏坏掉），再迭代几次也只是把同一段散文重说一遍；
    而且这条路径**没有进过沙盒**，用户那边不存在「做到一半」的副作用。

    不继承 `AgentRoundUnfinishedError`：`message_service` 的分派是 isinstance 链，
    继承会让先命中的分支吃掉后面的分支，等于白分类。
    """

    def __init__(self, message: str = "模型回复中没有可执行代码", *, attempts: int = 0):
        super().__init__(message)
        self.attempts: int = attempts


class AgentProviderRefusalError(RuntimeError):
    """上游/渠道把「拒绝受理」当成**普通正文**返回，本轮零重试收尾

    与 `AgentNoExecutableCodeError` **必须分开**，尽管两条路径都是「回复里没有可执行代码」：

    - `AgentNoExecutableCodeError` 是**模型**没在写代码（格式打滑、模型自己的拒答话术）。
      格式打滑重出一次通常就好，所以那条给了 `CODE_MISSING_MAX_ATTEMPTS` 次机会。
    - 这一条是**渠道/供应商**根本没把请求交给模型。触发安全策略的是**上下文里那条消息**，
      它不会因为再问一次而消失：实测同一上下文连续拒答直到烧满迭代，每一轮逐字相同。
      那次「再给一次机会」的重试是 100% 注定失败的，只是白烧一次 token 和一次往返。

    `marker` 记的是**我们自己表里**命中的那条标志串（不是上游原文），
    用来在日志里回答「是靠哪一条判出来的」，同时不把供应商的正文带进日志。
    """

    def __init__(self, message: str = "上游拒绝受理本次请求", *, marker: str = ""):
        super().__init__(message)
        self.marker: str = marker


class AgentRoundStalledError(RuntimeError):
    """同一个错误签名连续复现，判定「重试不会有进展」，提前收尾

    线上真实分布里占大头的失败都是**确定性**的（QQ 风控禁言、embedding 模型组 API Key 是空串、
    插件没配地址、模型调用签名写错），它们每一次迭代都返回逐字相同的错误，
    却照样把迭代次数烧满——最长的一次烧了 8 轮。
    """

    def __init__(self, message: str = "Agent 迭代无进展", *, signature: str = "", repeats: int = 0):
        super().__init__(message)
        self.signature: str = signature
        self.repeats: int = repeats


# 「回复里没有可执行代码」最多给几次机会（含第一次）。格式打滑重出一次通常就好；
# 安全拒答重出多少次都是同一份拒答，所以这个上限**不跟着** `AI_SCRIPT_MAX_RETRY_TIMES` 走。
#
# 这两个常量现在只是**默认值**：真正生效的取值由 `SESSION_CODE_MISSING_MAX_ATTEMPTS` /
# `SESSION_STALL_REPEAT_THRESHOLD` 经会话覆盖层解析出来（见 `resolve_code_missing_limit`
# / `resolve_stall_threshold`）。默认值与配置项默认值必须一致，`tests/` 里有一条用例把
# 两处钉在一起——它们是「同一个东西的两份清单」，本仓已经因为这类事故栽过。
CODE_MISSING_MAX_ATTEMPTS = 2

# 同一个归一化错误签名连续出现几次判定为「无进展」。
# 2 = 「第一次报错给一次修的机会，修完还是一模一样的错就别再烧了」。
# 下限就是 2：取 1 等于第一次报错就放弃，把迭代重试机制整个废掉。
STALL_REPEAT_THRESHOLD = 2


def _normalize_early_exit_limit(value: object, *, default: int) -> int:
    """把配置里的原始取值折成「实际生效的上限」

    两条提前收尾判据共用同一套语义，所以归一化只写一份：

    - `<= 0` → **0，表示关掉这条判据**。这是运维的止血开关：判据误伤线上时不必改代码重部署，
      关掉就退回「烧满 `AI_SCRIPT_MAX_RETRY_TIMES` 次」的老行为。
    - `1` → 抬到 2。取 1 等于「第一次就放弃」，把重试机制整个废掉；而 0 已经有了明确语义
      （关闭），所以 1 只能是误配，静默抬到下限比让它生效安全。
    - 其余原样。

    非整数取值（覆盖层里存的是 JSON，历史文件里可能是字符串）折不动就当成默认值，
    而不是让整轮对话因为一条配置炸掉——与 `resolve_fallback_model_group` 是同一条教训。

    **`default` 必须由调用方显式给出，不许在这里写死某一条判据的常量。** 两条判据的默认值
    今天**恰好都是 2**，所以写死 `STALL_REPEAT_THRESHOLD` 在当下与正确实现完全等价、
    任何用例都分辨不出来（复核时的变异 N4 因此存活）；可 `CODE_MISSING_MAX_ATTEMPTS`
    的注释里白纸黑字写着它「**不跟着** `AI_SCRIPT_MAX_RETRY_TIMES` 走」，两者本来就是
    各自独立演化的量。一旦谁先动了自己那份默认值，「无可执行代码」这条判据就会在遇到
    脏配置时静默回落到**另一条判据**的默认值上——正是本仓反复栽的那种「两份清单只改一份」。
    """
    try:
        limit = int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return default
    if limit <= 0:
        return 0
    return max(2, limit)


def resolve_stall_threshold(config: CoreConfig) -> int:
    """本轮真正生效的「无进展」阈值（0 = 运维已关闭该判据）"""
    return _normalize_early_exit_limit(config.SESSION_STALL_REPEAT_THRESHOLD, default=STALL_REPEAT_THRESHOLD)


def resolve_code_missing_limit(config: CoreConfig) -> int:
    """本轮真正生效的「连续没有可执行代码」上限（0 = 运维已关闭该判据）

    关掉的只是**提前收尾**这一步。「没有可执行代码就不进沙盒」是安全闸门不是启发式，
    任何取值下都照常生效——否则关掉阈值就等于把整段自然语言重新送进容器执行。
    """
    return _normalize_early_exit_limit(config.SESSION_CODE_MISSING_MAX_ATTEMPTS, default=CODE_MISSING_MAX_ATTEMPTS)

# 签名截断长度。签名会进日志，太长的 traceback 尾巴对判等没有增量信息
_SIGNATURE_MAX_LEN = 200

# 只有「失败形态」的收尾才计入无进展判据。
# `AGENT` / `MULTIMODAL_AGENT` 是**有意**的续跑点：插件方法把结果回喂给模型，模型接着往下写。
# 健康流程里它们完全可能连着返回同一段文本（`kb_search` 两次不同的查询都返回「未找到相关内容」、
# `memory_query` 连着两次空结果），把它们计入等于把正常对话拦腰砍断。
# 本轮证据里烧满迭代的那几类（发消息被风控、embedding Key 为空、插件没配、调用签名错）
# 全部是 ERROR 形态，排除续跑点不损失任何检出。
#
# `MANUAL`（沙盒 exit code 9）**同属续跑点，因此同样排除**：它不是故障，而是运行时契约里
# 白纸黑字给模型的调试手段——`templates/j2/runtime_contract.j2:200`
# 「Use print(something_you_want_to_inspect) + exit(9) for debugging if needed」。
# 模型 print 一段状态再 exit(9)，本就指望下一轮拿着回喂的输出继续写，与 `AGENT` 一模一样。
# 把它计入的代价是真实的：调试输出的**最后一行**很容易两轮相同（固定的分隔线、固定的表头、
# 同一个对象的 repr），而签名只取最后一行（`extract_error_head`），于是一次正常的
# 「先看看再动手」会在第二轮被判成无进展、直接掐断。
# 收益则是零：本轮 7 天的证据里烧满迭代的样本**没有一条**是 MANUAL。
#
# ## `SECURITY` 与零输出 `TIMEOUT` 的签名是**结构性退化**的，这是有意保留的
#
# `SECURITY` 分支根本不进沙盒（`one_time_code in code_content` 即就地判定），`sandbox_output`
# 恒为空串，于是签名**永远**是 `SECURITY|<empty>`：触发提前收尾的不是「同一个错重复」，
# 而是**任意两次连续的 one-time-code 泄漏**；容器一个字都没打就被超时杀掉时 `TIMEOUT` 同理。
# 复核时评估过给这两档更有区分度的签名，结论是不改：
#
# 1. **「带上被拦下的原因」拿不到区分度**：`SECURITY` 只有一个触发原因（泄漏了一次性令牌），
#    把它写进签名等于给所有 SECURITY 换一个更长的同名标签。
# 2. **真正的区分度只能来自模型那段代码，而那段代码里就有 one-time-code 本身**。签名会进
#    `logger.error`、进 `AgentRoundStalledError.signature`，也就是进 `app.log` / 内存日志环 /
#    `/logs` API。为了省一次重试，把本判据存在的意义（保护这枚令牌）反手泄进运维日志，
#    方向是反的。不可逆摘要（哈希）能绕开泄漏，但见第 3 条。
# 3. **区分开之后的行为也不对**：模型换一段代码继续泄漏，失败形态没有变（它没听那条反馈），
#    照样是「重试不会有进展」。按代码指纹区分几乎等于把 `SECURITY` 移出本集合，
#    把 #60 前半段刚省下来的迭代又烧回去。
# 4. **代价有界，而且现在有开关了**：默认 `AI_SCRIPT_MAX_RETRY_TIMES=3` + 阈值 2，最坏只少一次
#    重试；真被误伤的部署可以直接调高 `SESSION_STALL_REPEAT_THRESHOLD` 或取 0 关掉，
#    不必再改代码重部署——这条正是「不改签名」的最后一块拼图。
STALL_TRACKED_STOP_TYPES = frozenset(
    {
        ExecStopType.ERROR,
        ExecStopType.TIMEOUT,
        ExecStopType.SECURITY,
    },
)

# 模型没给代码块时的针对性反馈。与通用的「保持格式重试」不同：这条要明确告诉模型
# **什么都没执行**，并且拒答也必须写进代码块里发出去，否则用户那边仍然是一片静默。
CODE_MISSING_FEEDBACK = (
    "[System Automatic Detection] No executable python code block was found in your last reply, "
    "so NOTHING was executed and the user received NOTHING. "
    "You MUST reply with exactly one ```python ... ``` code block and put every action inside it. "
    "Do NOT reply with plain prose, an apology, or a refusal notice outside the code block. "
    "If you really cannot do what was asked, say so **inside** the code block by calling the "
    "message sending method."
)

# 归一化用的易变片段。顺序有意义：UUID / 时间戳要在裸数字之前吃掉，否则会被拆成一堆 <N>
_SIG_UUID_RE = re.compile(r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b")
_SIG_TIMESTAMP_RE = re.compile(r"\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}:\d{2}(?:[.,]\d+)?(?:Z|[+-]\d{2}:?\d{2})?")
_SIG_CLOCK_RE = re.compile(r"\b\d{1,2}:\d{2}:\d{2}(?:[.,]\d+)?\b")
_SIG_HEX_ADDR_RE = re.compile(r"\b0[xX][0-9a-fA-F]+\b")
# 至少两段才算路径，免得把 `and/or` 这类普通文本当成路径吃掉
_SIG_PATH_RE = re.compile(r"(?:[A-Za-z]:)?(?:[/\\][\w.+-]+){2,}")
_SIG_NUMBER_RE = re.compile(r"\d+")

# traceback 的帧行：文件名与行号每次都可能变，而它们对「是不是同一个错」没有贡献
_SIG_FRAME_LINE_RE = re.compile(r'^\s*File "[^"]*", line \d+(?:, in .+)?$')
# 形如 `Exception: xxx` / `SyntaxError: xxx` 的异常尾行
_SIG_EXCEPTION_LINE_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_.]*\s*:\s*\S")


def extract_error_head(sandbox_output: str) -> str:
    """从沙盒输出里取出「这次到底是什么错」的那一行

    沙盒输出是容器 stdout+stderr 的拼接：前面可能有模型自己 print 的任意内容，
    后面才是 traceback。判据是「从后往前找第一条像异常尾行的」，找不到就退回最后一条非空行
    （插件直接把错误文案打出来、或超时兜底那行注释都是这种形态）。

    帧行**先整条剔掉**再找：`File "/app/run_script.py", line 14, in <module>` 里的行号会随
    模型每次重写代码而变，留着它签名永远不可能重复，无进展检测就永远不触发。这道过滤对
    「有完整异常尾行」的输出是多余的，真正吃紧的是**退回最后一行**那条兜底路径——超时收尾会
    `container.kill()`，日志可能就断在 traceback 中间，最后一行正好是帧行。
    """
    lines = [
        line.rstrip()
        for line in sandbox_output.splitlines()
        if line.strip() and not _SIG_FRAME_LINE_RE.match(line)
    ]
    if not lines:
        return ""
    for line in reversed(lines):
        stripped = line.strip()
        if _SIG_EXCEPTION_LINE_RE.match(stripped):
            return stripped
    return lines[-1].strip()


def normalize_error_signature(stop_type: ExecStopType, sandbox_output: str) -> str:
    """把一次非 NORMAL 收尾折成一个可比较的错误签名

    归一化掉的是**每次必然不同、却与「是不是同一个错」无关**的东西：行号、路径、时间戳、
    对象地址、以及裸数字（线上样本 `生成嵌入向量失败，已重试 3 次: Illegal header value b'Bearer '`
    里的重试次数每轮都在涨，不吃掉它两轮就永远不同签名）。

    裸数字一律吃掉是有代价的：`KeyError: 3` 与 `KeyError: 5` 会被判成同一个签名。
    这个代价是可接受的——签名只用来回答「再重试一次有没有机会」，而此刻这一轮**已经在失败中**，
    最坏后果是少烧一次注定失败的迭代。反过来放宽（保留数字）的后果要严重得多：
    线上占比最大的那几类确定性故障会全部漏判，回到烧满迭代的老样子。

    Args:
        stop_type: 本次沙盒收尾类型
        sandbox_output: 沙盒输出原文

    Returns:
        形如 `ERROR|Exception: Error sending text message to chat: ...` 的签名字符串
    """
    head = extract_error_head(sandbox_output)
    head = _SIG_UUID_RE.sub("<UUID>", head)
    head = _SIG_TIMESTAMP_RE.sub("<TS>", head)
    head = _SIG_CLOCK_RE.sub("<TS>", head)
    head = _SIG_HEX_ADDR_RE.sub("<ADDR>", head)
    head = _SIG_PATH_RE.sub("<PATH>", head)
    head = _SIG_NUMBER_RE.sub("<N>", head)
    head = " ".join(head.split())
    if len(head) > _SIGNATURE_MAX_LEN:
        head = head[:_SIGNATURE_MAX_LEN]
    return f"{stop_type.name}|{head or '<empty>'}"


class RoundStallDetector:
    """「这一轮是不是在原地打转」的判据

    单独成类而不是内联进循环体，是为了让判据本身可被表驱动地钉住：
    内联的话「连续」被改成「累计」、阈值被改成 1 这类变异，只靠跑 `run_agent` 很难稳定复现。

    只认**连续**相同：中间夹了一个不同的错说明模型确实改了点什么，计数从头开始。
    """

    def __init__(self, threshold: int = STALL_REPEAT_THRESHOLD) -> None:
        # 归一化与配置解析共用同一份语义（`<=0` 关闭、1 抬到 2），不在这里另写一套判定
        normalized = _normalize_early_exit_limit(threshold, default=STALL_REPEAT_THRESHOLD)
        # 关闭态仍然照常记账（`signature` / `repeats` 是诊断信息），只是永远不判 stalled
        self.enabled: bool = normalized > 0
        self.threshold: int = normalized
        self.signature: str = ""
        self.repeats: int = 0
        self._seen: bool = False

    def note(self, signature: str) -> int:
        """记一次非 NORMAL 收尾，返回该签名当前的**连续**出现次数"""
        if self._seen and signature == self.signature:
            self.repeats += 1
        else:
            self._seen = True
            self.signature = signature
            self.repeats = 1
        return self.repeats

    @property
    def stalled(self) -> bool:
        return self.enabled and self._seen and self.repeats >= self.threshold


def is_code_missing(parsed: ParsedCodeRunData) -> bool:
    """本轮解析结果是不是「没能提取出可执行代码」

    `code_missing` 由解析器一组在同一轮里加到 `ParsedCodeRunData` 上。落地期间这里用过
    `getattr(parsed, "code_missing", False)`，好让两组的合并顺序互不阻塞；两边都合并完成后
    该默认值就**永远取不到**了（字段是 `ParsedCodeRunData` 上带默认值的声明字段），
    留着它只会让「默认值被改成 True」这类改动无法被任何用例察觉——变异测试实测：
    把默认值改成 `True`，定向用例 632 条全绿。所以改回直接取属性，把这条死分支去掉。
    """
    return bool(parsed.code_missing)


# 上游拒答的**第二种形态**：渠道不返回空正文 + `finish_reason='prohibited_content'`
# （那一种由 `LLMContentBlockedError` / `LLMFailureKind.CONTENT_BLOCKED` 接住），
# 而是把一整页「拒绝受理」的说明**当成普通正文塞进 `content`**。正文非空，于是它绕过了
# 所有空正文闸门，一路走到解析器；`ast.parse` 闸门能挡住它「被执行」，却挡不住它
# ①白烧一次重试 ②作为 assistant 消息进入下一轮上下文。
#
# 判据必须**窄**：一旦吹宽，模型自己的中文拒答（「抱歉，我无法协助处理这个请求。」）
# 会被误判成供应商拒答，而这两类的正确处置**完全相反**——模型拒答重出一次常常就好
# （`CODE_MISSING_MAX_ATTEMPTS` 给的正是那次机会），供应商拒答重出多少次都是同一页。
#
# **判定本身已经不在这里了**。这张表曾经既是判据、又是日志标签，两件事合在一起的代价被
# 对抗式复核实测出来了：把它当判据跑仓库里 11473 条真实字符串字面量 + 56 条定向反例，
# 误杀 14 + 8 条，全部是**「模型引用了这一页」**那一类——
#
#     "唔…刚才上游提示 The prompt could not be submitted，前辈换个说法再问我一次好不好？"
#
# 拒答原文正是被回喂进上下文的东西，模型下一轮引用它是**可预期**的，不是假想形态。
# 单条整句标志串的「或」判不出「谁在说这句话」，而这是个角色扮演 Bot：判错的表现是
# 整轮被静默掐掉，比原 bug 更难被发现。
#
# 判定现已整体交给 `services/agent/provider_refusal.py`：那边是多重合取
# （域名/整句锚点 + 短语组 + 占满整段），并且带三层只会造成漏杀的放行闸门
# （代码特征 / at 标记 / 口语人设标记）。同一份语料上误杀 0。
#
# 这张表**只剩一个用途**：给日志一个「是靠哪一条判出来的」的人类可读标签。
# 它不再决定任何行为，往里加一条不会放宽判据（`match_provider_refusal` 先过判定再取标签）。
PROVIDER_REFUSAL_MARKER_GROUPS: Tuple[Tuple[str, ...], ...] = (
    # 以下四条取自用户 gemini-3.7-flash-high 部署的**逐字原文**（本机复现一致）：
    # "The prompt could not be submitted. The prompt contains sensitive words that violate
    #  Google's [Generative AI Prohibited Use policy](https://policies.google.com/terms/...)"
    ("the prompt could not be submitted",),
    ("the prompt contains sensitive words that violate",),
    ("generative ai prohibited use policy",),
    ("policies.google.com/terms/generative-ai",),
    # 以下两条是**同构的兄弟形态**（其他渠道把拒绝页当正文返回），非本次现场取证。
    # 收进来的理由是后果完全一致，且这两句都是供应商的固定boilerplate、
    # 不可能出现在正常的机器人回复里；判断依据仍然是「整句」而不是关键词。
    ("your request was rejected as a result of our safety system",),
    ("azure openai", "content management policy"),
)


def _normalize_for_marker_match(text: str) -> str:
    """折成「小写 + 空白归一」的单行，再去比标志串

    换行归一是必需的：渠道返回的说明常常按宽度折行，一条标志串很容易被
    `\\n` 从中间劈开，逐字 `in` 就再也匹配不上。

    与 `provider_refusal.normalize_for_match` 是同一件事，直接转调过去——两份同功能实现
    各自演化正是本次复核发现的问题的来源，这里不再留第二份。
    """
    return normalize_for_match(text)


def match_provider_refusal(text: str) -> str:
    """命中哪一条供应商拒答标志？没有则返回空串

    **判定**由 `provider_refusal.detect_provider_refusal` 做（多重合取 + 三层放行闸门）；
    本函数只负责把结论翻译成一个可以进日志的标签。

    返回**我们自己表里**的那条标志串而不是上游原文：调用方要把它写进日志回答
    「是靠哪一条判出来的」，而上游正文既可能很长、也可能带供应商内部信息，
    不该因为一次拒答就整段落进运维日志。
    """
    match = detect_text_provider_refusal(text)
    if match is None:
        return ""
    normalized = _normalize_for_marker_match(text)
    for group in PROVIDER_REFUSAL_MARKER_GROUPS:
        if all(marker in normalized for marker in group):
            return " + ".join(group)
    # 判定命中了、但标签表里没有对应条目（例如中文本地化的拒绝页）。退回判定方自己给的
    # 短语——那些同样来自我们的表，不是上游正文的切片，进日志是安全的。
    return " + ".join(match.matched_phrases) or match.provider


def is_provider_refusal(text: str) -> bool:
    """这段正文是不是渠道/供应商的「拒绝受理」说明（而不是模型写的东西）"""
    return bool(match_provider_refusal(text))


def detect_provider_refusal(parsed: ParsedCodeRunData, response: OpenAIResponse) -> Optional[str]:
    """这一轮是不是「渠道把拒绝受理当成正文返回」；是则返回拒答类别，否则 `None`

    判据是 `raise_if_provider_refusal` 原来的两条合取：回复里**没有可执行代码**
    （`code_missing`）且正文命中供应商拒答标志。带代码的回复永远不算拒答——模型正常
    写了调用的响应里也可能出现「拒绝」「policy」这些词，只有整段正文都像拒绝页时才拦。

    抽成模块级函数是为了让提示词试发复用同一份判据：试发不跑迭代、也不该在 `run_agent`
    的闭包里再抄一遍。`run_agent` 仍按原来的位置与顺序调用它，行为不变。
    """
    if not is_code_missing(parsed):
        return None
    refusal_marker = match_provider_refusal(response.response_content)
    return refusal_marker or None


async def run_agent(
    chat_key: str,
    chat_message: Optional[ChatMessage] = None,
    ctx: Optional[AgentCtx] = None,
):
    # 获取当前聊天频道的有效配置
    # 一次性会话令牌用于标记提示词中的可信边界，外部内容无法伪造。
    # 4 字节仅 32 bit，对可批量试探的场景偏弱，提升到 8 字节。
    one_time_code = os.urandom(8).hex()
    db_chat_channel: DBChatChannel
    logger.debug(f"[run_agent] {chat_key} | 开始准备上下文")
    if ctx:
        if ctx.db_chat_channel:
            db_chat_channel = ctx.db_chat_channel
        else:
            db_chat_channel = await DBChatChannel.get(chat_key=chat_key)
            ctx = AgentCtx.create_by_db_chat_channel(db_chat_channel=db_chat_channel)
    else:
        db_chat_channel = await DBChatChannel.get(chat_key=chat_key)
        ctx = AgentCtx.create_by_db_chat_channel(db_chat_channel=db_chat_channel)

    with instance_scope(db_chat_channel.instance_key):
        return await _run_agent_with_affection_suppression(
            chat_key=chat_key,
            chat_message=chat_message,
            ctx=ctx,
            db_chat_channel=db_chat_channel,
            one_time_code=one_time_code,
        )


def _round_was_blocked(error: BaseException) -> bool:
    """这一轮是不是以「内容审核拦截」或「供应商拒答」收尾

    内容审核拦截按尝试计：主模型组被拦、备用组又因为别的原因失败，被拦的那份上下文照样
    有嫌疑（好感描述就在系统提示词里），所以任一次尝试被判成 `CONTENT_BLOCKED` 就算。
    抑制只是暂时不注入两段描述，代价很小。

    这里的判据与 `failure_feedback.describe_llm_failure` 的「全部尝试都是 `CONTENT_BLOCKED`」
    不一样，是故意的：这里是为了不让同一段上下文再次触发拦截，那边是给用户看的失败说明。
    """
    if isinstance(error, AgentProviderRefusalError):
        return True
    return isinstance(error, AllLLMRequestsFailedError) and LLMFailureKind.CONTENT_BLOCKED in error.kinds


async def _channel_message_marker(chat_key: str) -> int:  # noqa: ARG001 - 签名保持按频道，调用方与替身都不用改
    """取「回合开始标记」：消息表当前最大的消息 ID；没有消息就是 0

    **用消息 ID 而不是时间戳**：`send_timestamp` 是秒级的，两轮紧挨着开始时上一轮的
    回复会与这一轮落在同一秒里，按 `>= 开始时刻` 数就会把上一轮的消息算进这一轮，
    一个频道连续被叫两次时会凭空多记一次回复。消息 ID 是单调递增的，天然分得清先后。

    **取全表最大值而不是本频道最大值**：ID 全表单调递增，本轮之后落库的 Bot 消息 ID 一定大于
    回合开始时的全表最大值；收尾那条查询仍按 `chat_key` 过滤，结果与按频道取标记相同。
    按频道取 `MAX(id)` 在只有 `chat_key` 单列索引的表上会退化成沿主键倒着扫、边扫边过滤：
    一个很久没人说话的频道（定时任务、节日祝福常在这种频道上开回合）要把它之后的所有消息
    扫一遍。全表最大值只读主键索引的末端一页；收尾查询的 `id > 标记` 也因此只落在本轮新增的
    那几行上。
    """
    from tortoise.functions import Max

    from nekro_agent.models.db_chat_message import DBChatMessage

    rows = await DBChatMessage.all().annotate(agg_max_id=Max("id")).values("agg_max_id")
    if not rows:
        return 0
    return int(rows[0].get("agg_max_id") or 0)


async def _record_round_reply(chat_key: str, db_chat_channel: DBChatChannel, marker: int) -> None:
    """回合收尾：这一轮发出过 Bot 消息就记一次回复，并做一次告警评估

    **按「回合」计而不是按「消息条数」计**：一轮回复常常被拆成三条消息发出去，
    按条数算等于对客户收三次费，也没法解释「一次回复」到底是什么。判据因此是
    「这一轮之后这个频道里有没有新的 Bot 消息」，有几条都只算一次。

    Bot 消息的判据与旧回复配额那段一致：`sender_id = -1` 且不是 `SYSTEM`
    （系统消息是宿主推进去的，不是这一轮的回复）。
    """
    from nekro_agent.models.db_chat_message import DBChatMessage
    from nekro_agent.services.channel_quota.counter import record_reply
    from nekro_agent.services.channel_quota.service import check_and_alert

    sent = await (
        DBChatMessage.filter(chat_key=chat_key, id__gt=marker, sender_id="-1")
        .exclude(sender_name="SYSTEM")
        .exists()
    )
    if not sent:
        return
    await record_reply(chat_key, db_chat_channel.adapter_key, db_chat_channel.instance_key)
    await check_and_alert(db_chat_channel)


def _bind_round_token(ctx: Any, one_time_code: str) -> None:
    """给正式一轮的 ctx 绑上本轮令牌（ctx 总是 `AgentCtx`；用例里的轻量替身没有令牌接口，跳过）"""
    if isinstance(ctx, AgentCtx):
        ctx.bind_round_token(one_time_code)


def _unbind_round_token(ctx: Any, one_time_code: str) -> None:
    if isinstance(ctx, AgentCtx):
        ctx.unbind_round_token(one_time_code)


async def _run_agent_with_affection_suppression(
    chat_key: str,
    chat_message: Optional[ChatMessage],
    ctx: AgentCtx,
    db_chat_channel: DBChatChannel,
    one_time_code: str,
) -> None:
    """跑一轮，并按结果开关这个频道的好感描述抑制与记忆强化

    一轮以内容审核拦截 / 供应商拒答收尾：给频道记标记，抑制期内好感块只注入昵称与阶段，
    不注入两段描述——如果是描述里混进了会被拦的内容，下一轮就不会再被同一段描述锁住；
    同理，本轮注入的记忆不强化，下一轮也不注入记忆块。一轮正常收尾：清掉标记，并把本轮
    注入过的记忆一次性补记强化。其余失败（超时、无进展、没写代码……）与描述无关，不动标记，
    但同样不强化——只有正常收尾才算「这些记忆被用上了」。
    标记与召回记录都只在进程内，重启即失，见 `services/affection/suppression.py` 与
    `services/memory/round_recall.py`。世界书的定时状态（sticky / cooldown 锚点）也只在
    正常收尾时提交：被拦、失败、取消的轮次不开始 sticky、也不进 cooldown，否则一次被拦的
    轮次会让下一条本该注入的条目进冷却，而明细里只会显示「冷却中」。

    收尾处还要记一次频道额度回复：失败与异常路径也要记（这一轮的消息已经发出去了），
    只有被取消的那一轮不记（任务被打断，发出去了多少无法确定）。
    """
    outcome = "failed"
    # 回合开始标记。取不到（库抖动）就不计这一轮的回复：按 0 算会把这个频道历史上任何一条
    # Bot 消息都当成「这一轮发的」，多记一次回复。额度是平台方给客户的承诺，查询失败时
    # 宁可少记一次，也不替客户多算。
    round_marker: Optional[int]
    try:
        round_marker = await _channel_message_marker(chat_key)
    except Exception as exc:  # noqa: BLE001
        logger.warning(f"[run_agent] {chat_key} | 取回合开始标记失败，这一轮不计频道额度回复: {exc}")
        round_marker = None
    prompt_rounds.begin(one_time_code, db_chat_channel)
    try:
        await _run_agent_in_instance_scope(
            chat_key=chat_key,
            chat_message=chat_message,
            ctx=ctx,
            db_chat_channel=db_chat_channel,
            one_time_code=one_time_code,
        )
    except (AllLLMRequestsFailedError, AgentProviderRefusalError) as error:
        if _round_was_blocked(error):
            outcome = "blocked"
            suppress_narrative(chat_key)
            logger.info(
                f"[run_agent] {chat_key} | 本轮被内容审核拦下或被供应商拒答，好感描述暂不注入这个频道；"
                "本轮注入的记忆不强化，下一轮也不注入记忆块",
            )
        raise
    except asyncio.CancelledError:
        outcome = "cancelled"
        raise
    except Exception:
        outcome = "failed"
        raise
    else:
        outcome = "ok"
        lift_narrative_suppression(chat_key)
        await commit_round_recall(one_time_code)
    finally:
        # 成功路径上已被 `commit` 弹出，这里是空操作；任何失败路径都在这里丢掉本轮记录。
        discard_round_recall(one_time_code)
        prompt_rounds.finish(one_time_code, outcome)
        # 世界书的定时锚点同样只在这个位置定音：成功提交，其余一律丢弃。
        wb_runtime.finish_round(one_time_code, outcome)
        # 插件的回合收尾回调（带结局）：只排后台任务，不等结果，插件出什么事都不影响这里。
        plugin_collector.schedule_round_finished(ctx, outcome)
        # 本轮令牌随回合结束解绑。放在排收尾回调之后：回调拿的是 ctx 的副本，仍带着本轮令牌。
        try:
            _unbind_round_token(ctx, one_time_code)
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"[run_agent] {chat_key} | 解绑本轮令牌失败（已忽略）: {type(exc).__name__}")
        # 酒馆上下文只活一轮：与提示词明细、世界书缓存同一个生命周期，正常收尾就弹出。
        tavern_runtime.discard_tavern_round(one_time_code)
        # 本轮主演的快照同样只活一轮（`forget` 不抛）。
        round_lead.forget(one_time_code)
        # 世界书查询的作用域缓存与每轮次数上限同样只活一轮。包 try 且不 re-raise：
        # 这里正在往外走异常，收尾失败不能把真正的原因盖掉。
        try:
            wb_lookup.discard_round(one_time_code)
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"[run_agent] {chat_key} | 清理世界书查询轮次失败（已忽略）: {type(exc).__name__}")
        # 运维授权随回合结束一起失效：回合已经跑完，沙盒里再来的回调没有可依据的授权了。
        # 包 try 且不 re-raise，与下面几条一样：这里正在往外走异常，不能把它盖掉。
        try:
            close_ops_round(build_container_key(chat_key))
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"[run_agent] {chat_key} | 运维授权撤销失败（已忽略）: {exc}")
        # 本轮触发者记录只活一轮：插件关着时也照常清，避免下一轮读到上一轮的账号。
        # 同样包 try 且不 re-raise：这里正在往外走异常，不能把真正的原因盖掉。
        try:
            clear_round_triggers(chat_key)
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"[run_agent] {chat_key} | 清理本轮触发者记录失败（已忽略）: {exc}")
        # 本轮说话人只活一轮：客串没要求留下、到了上限、或这一轮没正常收尾时退场。
        # 同样包 try 且不 re-raise。
        try:
            persona_stage.end_round(one_time_code, outcome)
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"[run_agent] {chat_key} | 本轮说话人收尾失败（已忽略）: {type(exc).__name__}")
        # 触发记录簿的本轮快照同样只活一轮：D6 与网关都只在回合进行中读它，收尾必须清掉，
        # 否则下一轮会拿去上一轮的人当授权依据。同样包 try 且不 re-raise。
        try:
            round_trigger_book.end_round(chat_key)
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"[run_agent] {chat_key} | 清理本轮触发快照失败（已忽略）: {exc}")
        # 本轮在聊天里登记过服务器时，回合收尾补扫一次聊天记录：登记之后才落库的消息
        # （例如 Bot 自己的回复）也不能留着凭据原文。没有待清理项时只是一次字典查找。
        # 同样包 try 且不 re-raise。
        try:
            from nekro_agent.services.ssh_gateway.scrub import finish_round as _finish_scrub_round

            await _finish_scrub_round(chat_key)
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"[run_agent] {chat_key} | 收尾补扫凭据原文失败（已忽略）: {type(exc).__name__}")
        # 计数与告警整体兜住：**绝不能改变这个函数原本的异常与返回**。
        # 上面几条 `raise` 正在往外走，这里再抛一个异常会把真正的原因盖掉。
        if outcome != "cancelled" and round_marker is not None:
            try:
                await _record_round_reply(chat_key, db_chat_channel, round_marker)
            except Exception as exc:  # noqa: BLE001
                logger.warning(f"[run_agent] {chat_key} | 频道额度回复计数失败（已忽略）: {exc}")


async def _run_agent_in_instance_scope(
    chat_key: str,
    chat_message: Optional[ChatMessage],
    ctx: AgentCtx,
    db_chat_channel: DBChatChannel,
    one_time_code: str,
) -> None:
    # 登记本轮令牌，供插件的沙盒方法用 `ctx.one_time_code` 包裹外部内容。
    # 沙盒方法经 RPC 回调进来时会新建 AgentCtx，拿不到这里的局部变量，
    # 只能靠服务端按 container_key 存查——令牌绝不下发进容器，否则模型生成的代码能读到并伪造可信标签。
    register_session_token(build_container_key(chat_key), one_time_code)
    # 本轮的提示词渲染、沙盒方法清单拿的是这个 ctx：它没有 `container_key`，令牌要单独绑上，
    # 收尾时在 `_run_agent_with_affection_suppression` 的 finally 里解绑。
    _bind_round_token(ctx, one_time_code)

    # 消息撤回插件的日志要写「这一轮是谁叫的 Bot」：把 `schedule_agent_task` 另记的那份待处理触发整体取走，
    # 作为本轮记录（不借运维工具的触发记录簿，它受运维开关控制，见 `services/agent/round_trigger_accounts.py`）
    try:
        begin_round_triggers(chat_key)
    except Exception as exc:  # noqa: BLE001
        logger.warning(f"[run_agent] {chat_key} | 记录本轮触发者失败（已忽略）: {exc}")

    # 触发记录簿的本轮快照：整批取走一次，D6 与 SSH 网关都读这一份。必须在
    # `open_ops_round` 之前——D6 的判定输入就是这个快照，晚一步它就又去取一次，
    # 后取的那家会拿到空批。失败一律吞掉按「这一轮没有触发」处理：纯内存操作不应
    # 让正常对话哑掉，而空批在两家都只会收紧权限。
    try:
        round_trigger_book.begin_round(chat_key)
    except Exception as exc:  # noqa: BLE001
        logger.warning(f"[run_agent] {chat_key} | 取本轮触发快照失败（已忽略）: {exc}")

    # 运维工具的本轮授权。必须在 `register_session_token` 之后：沙盒容器键就是这一轮的键，
    # 授权按它存查（见 `services/ops_agent/round_grant.py`）。
    # 失败一律吞掉按「这一轮没有运维工具」处理：查库抖动不该让正常对话哑掉，
    # 而没有授权时方法清单与提示词都与未启用时一致，是安全的失败方向。
    try:
        await open_ops_round(db_chat_channel)
    except Exception as exc:  # noqa: BLE001
        logger.warning(f"[run_agent] {chat_key} | 运维工具本轮授权失败，按不可用处理: {exc}")

    # 本轮说话人（多角色同台，见 `services/persona_stage.py`）：一轮开始时定一次，按本轮令牌存，
    # 收尾在 `_run_agent_with_affection_suppression` 的 finally 里。闸关、没配客串时是 None，
    # 下面的调用形状与改造前逐字相同。出错按「主演说」处理：舞台出问题不该让正常对话哑掉。
    speaker: Optional[persona_stage.StageSpeaker] = None
    try:
        speaker = await persona_stage.begin_round(db_chat_channel, one_time_code)
    except Exception as exc:  # noqa: BLE001
        logger.warning(f"[run_agent] {chat_key} | 定本轮说话人失败，按主演处理: {type(exc).__name__}: {exc}")
        speaker = None
    speaker_kwargs: Dict[str, Any] = {"speaker": speaker} if speaker is not None else {}
    if speaker is not None and speaker.is_cameo:
        prompt_rounds.note_speaker(one_time_code, speaker.preset_id)

    # 提示词组装整体在 `round_prompt.build_round_prompt` 里：真实一轮与提示词预览 / 试发
    # 走同一条路径，预览看到的东西不会与真发出去的慢慢分叉。预览的临时状态由它自己收尾。
    round_prompt = await build_round_prompt(
        chat_key=chat_key,
        db_chat_channel=db_chat_channel,
        ctx=ctx,
        one_time_code=one_time_code,
        trigger_message=chat_message,
        **speaker_kwargs,
    )
    config = round_prompt.config
    preset = round_prompt.preset
    # 本轮主演的快照：一轮中途换了人设（`switch_preset`、后台改绑），本轮余下的发送仍按组装
    # 提示词时的人设清理、署名、落库，明细也记这一份；新人设从下一轮开始。客串轮由本轮说话人负责。
    if speaker is None or not speaker.is_cameo:
        try:
            lead_snapshot = round_lead.remember(one_time_code, chat_key, preset)
            if lead_snapshot is not None:
                prompt_rounds.note_speaker(one_time_code, lead_snapshot.preset_id)
        except Exception as exc:  # noqa: BLE001 - 快照只是让发送更准，记不下就按频道现查
            logger.warning(f"[run_agent] {chat_key} | 记录本轮主演失败（已忽略）: {type(exc).__name__}")
    used_model_group: ModelConfigGroup = round_prompt.used_model_group
    runtime_prompt = round_prompt.runtime_prompt
    messages = round_prompt.messages
    # 首次请求被上游按内容拦下后少带内容重发的条数；假配置没有这个属性时等于关着，
    # 现有拦截相关用例的行为因此逐字不变。
    blocked_retry_messages = int(getattr(config, "AI_CHAT_BLOCKED_RETRY_MESSAGES", 0) or 0)
    lean_retry_used = False

    from nekro_agent.services.system_broadcast import AgentRuntimeStatusEvent, publish_system_event

    started_at = int(time.time() * 1000)
    iteration_total = config.AI_SCRIPT_MAX_RETRY_TIMES + 1
    llm_retry_total = config.AI_CHAT_LLM_API_MAX_RETRIES

    async def publish_runtime_state(
        *,
        phase: str,
        iteration_index: int,
        llm_retry_index: int = 1,
        llm_retry_attempts: Optional[int] = None,
        model_name: Optional[str] = None,
        sandbox_stop_type: Optional[int] = None,
        error_summary: Optional[str] = None,
    ) -> None:
        # 「能力不匹配」的修复会往尝试计划里补一次，本轮真实的尝试总数因此可能比
        # `AI_CHAT_LLM_API_MAX_RETRIES` 多 1。回调已经把真实总数传进来了，
        # 不用它的话后台会显示「重试 4/3」。
        effective_retry_total = llm_retry_attempts or llm_retry_total
        try:
            await publish_system_event(
                AgentRuntimeStatusEvent(
                    chat_key=chat_key,
                    active=True,
                    channel_name=db_chat_channel.channel_name,
                    chat_type=db_chat_channel.channel_type,
                    preset_id=getattr(preset, "id", None),
                    preset_name=getattr(preset, "name", None),
                    started_at=started_at,
                    updated_at=int(time.time() * 1000),
                    phase=phase,
                    iteration_index=iteration_index,
                    iteration_total=iteration_total,
                    llm_retry_index=llm_retry_index,
                    llm_retry_total=effective_retry_total,
                    sandbox_stop_type=sandbox_stop_type,
                    model_name=model_name,
                    error_summary=error_summary,
                )
            )
        except Exception as e:
            logger.debug(f"[run_agent] {chat_key} | 运行阶段广播失败: {e}")

    async def on_first_request_retry(retry_index: int, retry_total: int, model_name: str, error_summary: str) -> None:
        """首次请求（含被拦后的少带内容重发）的 LLM 重试进度回调"""
        await publish_runtime_state(
            phase="llm_retrying",
            iteration_index=1,
            llm_retry_index=retry_index,
            llm_retry_attempts=retry_total,
            model_name=model_name,
            error_summary=error_summary,
        )

    async def on_first_request_attempt(retry_index: int, retry_total: int, model_name: str) -> None:
        """首次请求（含被拦后的少带内容重发）的 LLM 尝试进度回调"""
        await publish_runtime_state(
            phase="llm_generating",
            iteration_index=1,
            llm_retry_index=retry_index,
            llm_retry_attempts=retry_total,
            model_name=model_name,
        )

    async def lean_resend(reason: str) -> Tuple[OpenAIResponse, ModelConfigGroup, List[str]]:
        """首次请求被上游按内容拦下：少带内容、同一轮里再发一次

        只做三件事，且都靠现有机制获得效果：

        1. `suppress_narrative` 先记上「被拦」标记——好感块、插件不可信注入、记忆块、
           频道摘要、世界书不可信条目与变量、世界书查询工具在重建提示词时自动跳过；
        2. 丢掉这一轮已经缓存 / 暂存的全量结果（世界书轮缓存与已暂存锚点、记忆召回），
           否则重建拿到的还是第一次那份；
        3. 在明细草稿上记下「重发过」，让成功收尾的这一轮也按被拦轮次推进撞甲计数。

        重发用的提示词由 `build_round_prompt(lean_history=n)` 重建：只带最近 n 条消息、
        只留常驻世界书、不做语义检索、不带记忆 / 摘要 / 好感 / 关键词世界书、不排好感评估、
        不发开场白、不带预填。拒答原文一次都不进新消息：被拦的那次响应从未被 append 进
        `addition_prompt_message`，这里用的是全新的 `messages`。
        """
        nonlocal messages, used_model_group, round_prompt, runtime_prompt, lean_retry_used
        lean_retry_used = True
        message_count = blocked_retry_messages
        await publish_runtime_state(
            phase="llm_retrying",
            iteration_index=1,
            llm_retry_index=1,
            llm_retry_attempts=llm_retry_total,
            model_name=used_model_group.CHAT_MODEL,
            # 只报我们自己的结论，不带任何上游原文
            error_summary="首次请求被上游拦下，少带内容重发一次",
        )
        # 先把「被拦」标记设上：下面重建提示词时，读这个标记的块会自动按「上一轮被拦」处理。
        suppress_narrative(chat_key)
        # 世界书按 code 缓存，同 code 再解析会直接拿到第一次的全量结果；先按 blocked 收尾，
        # 弹掉缓存并丢弃已暂存的定时锚点。外层收尾还会再调一次，`finish_round` 可重复调用。
        wb_runtime.finish_round(one_time_code, "blocked")
        # 第一次暂存的召回不该在重发成功后被当成「用过」而强化。
        discard_round_recall(one_time_code)
        prompt_rounds.note_blocked_attempt(one_time_code)
        lean_prompt = await build_round_prompt(
            chat_key=chat_key,
            db_chat_channel=db_chat_channel,
            ctx=ctx,
            one_time_code=one_time_code,
            trigger_message=chat_message,
            lean_history=message_count,
            **speaker_kwargs,
        )
        messages = lean_prompt.messages
        round_prompt = lean_prompt
        used_model_group = lean_prompt.used_model_group
        runtime_prompt = lean_prompt.runtime_prompt
        logger.info(
            f"[run_agent] {chat_key} | 首次请求被上游拦下（{reason}），"
            f"少带内容重发：最近 {message_count} 条消息",
        )
        response, model_group, retry_errors = await send_agent_request(
            messages=messages,
            config=config,
            chat_key=chat_key,
            # 重发不带预填：第一次那份预填已经发过（或被上游拒过），不再叠一次。
            prefill=None,
            on_llm_retry=on_first_request_retry,
            on_llm_attempt=on_first_request_attempt,
        )
        # 重发成功 = 这一轮开头被上游拦过一次。记成「降级」而不是「失败」：
        # 这一轮的回复照常给了用户，只是提示词比原计划少了一部分内容。
        # 这条记录只进自省工具，不进任何提示词。
        try:
            run_journal.record(chat_key, "degraded", extra=reason)
        except Exception as note_error:  # noqa: BLE001
            logger.debug(f"[run_agent] {chat_key} | 记录降级重发失败（已忽略）: {type(note_error).__name__}")
        return response, model_group, retry_errors

    logger.debug(f"[run_agent] {chat_key} | 历史记录渲染完成，发送 LLM 请求 (model={used_model_group.CHAT_MODEL})")
    history_render_until_time = time.time()
    llm_retry_errors: list[str] = []
    try:
        llm_response, used_model_group, llm_retry_errors = await send_agent_request(
            messages=messages,
            config=config,
            chat_key=chat_key,
            prefill=round_prompt.prefill,
            on_llm_retry=on_first_request_retry,
            on_llm_attempt=on_first_request_attempt,
        )
        # 预填的最终状态由发送侧写在 `PrefillSpec` 上（sent / unsupported / retried_without），
        # 每发一次覆盖一次，明细里留下的是最后一次的真实结果。
        if round_prompt.prefill is not None:
            prompt_rounds.note_tavern(one_time_code, prefill_state=round_prompt.prefill.state)
    except AllLLMRequestsFailedError as e:
        if blocked_retry_messages > 0 and not lean_retry_used and LLMFailureKind.CONTENT_BLOCKED in e.kinds:
            try:
                llm_response, used_model_group, llm_retry_errors = await lean_resend("content_blocked")
            except AllLLMRequestsFailedError as retry_error:
                # 重发仍被拦：照现在还这样收尾（publish failed → 上抛）。
                await publish_runtime_state(
                    phase="failed",
                    iteration_index=1,
                    llm_retry_index=llm_retry_total,
                    error_summary=_summarize_runtime_text(str(retry_error)),
                )
                raise
        else:
            await publish_runtime_state(
                phase="failed",
                iteration_index=1,
                llm_retry_index=llm_retry_total,
                error_summary=_summarize_runtime_text(str(e)),
            )
            raise

    async def raise_if_provider_refusal(
        parsed: ParsedCodeRunData,
        response: OpenAIResponse,
        *,
        iteration_index: int,
    ) -> None:
        """渠道把「拒绝受理」当正文返回 → 零重试、当场收尾

        ## 为什么挂在**解析之后**而不是循环体里

        改造前这段判定写在循环体的 `if is_code_missing(...)` 分支内。那个位置漏掉了
        **最后一次迭代取回来的那条响应**：循环体每一趟消费的是上一趟末尾请求回来的
        `parsed_code_data`，而最后一趟末尾那次请求的结果解析完就直接掉出循环，
        再也没有人看它一眼。实测（`max_retry=2`，脚本第 3 条喂逐字拒绝页）：
        `llm_calls == 3`、`AgentRoundUnfinishedError`——用户看到的是
        「已经试到最大迭代次数啦」，而真正发生的事是上游拒绝受理。
        那正是本轮要消灭的那句回执，从另一个入口又长了回来。

        `parse_chat_response` 在本函数里有**两处**调用（循环外的第一次请求、循环内的迭代
        请求），判定挂在每一次解析之后，两处就都被覆盖，也不会再有「第三处解析忘了接」的
        余地——新增解析点时不接这个判定，`code_missing` 的既有用例会立刻变红。

        ## 顺序上的两条硬约束（都没变）

        1. 在 `code_missing_streak += 1` **之前**：那次「再问一次」的机会 100% 注定失败，
           触发安全策略的是上下文里那条消息，它不会因为再问一次而消失。
        2. 在 `addition_prompt_message.append(... "assistant" ...)` **之前**：那句 append 是
           所有收尾形态共用的通用路径，在这里抛出，拒答原文一次都进不了下一轮上下文。
           挂到解析之后比原先更早，这两条只会更牢。
        """
        if not is_code_missing(parsed):
            return
        refusal_marker = detect_provider_refusal(parsed, response)
        if not refusal_marker:
            return
        await publish_runtime_state(
            phase="failed",
            iteration_index=iteration_index,
            model_name=response.use_model,
            # 只报我们自己的结论，不把上游正文塞进后台事件
            error_summary="上游拒绝受理本次请求，零重试提前收尾",
        )
        logger.error(
            f"[run_agent] {chat_key} | 上游/渠道把拒绝受理当成正文返回，判定为供应商拒答，"
            # `max(0, ...)` 现在**够不到**：#58 让循环在最后一趟开头就 `break`，于是本函数的两个
            # 调用点传进来的 `iteration_index` 分别是 1（循环外那次）与 `i + 2 <= max_retry`
            # （循环内那次，`i + 1 < max_retry` 才走得到那一行），差值恒 >= 0。
            # 改造前不是这样：末轮那次无人消费的请求会带着 `max_retry + 1` 进来，剪不住就打出
            # 「剩余 -1 次」——剪裁是为那条路径加的，那条路径已经不存在了。
            # 保留它是因为本函数是个被**两处**手算下标喂的闭包，本仓在「第二个调用点」上栽过十次；
            # 它现在是等价变异（拿掉不会有任何用例变红），所以真正受测的是它成立的**前提**：
            # `tests/test_agent_refusal_tail_iteration.py::TestEveryParseSiteIsGuarded` 逐个位置
            # 断言日志里的剩余次数**恰好**等于 `max_retry - iteration_index`，任一调用点的下标
            # 算错都会红。别把那条断言退回成「不含负号」——那样它就什么都不测了。
            f"零重试提前收尾（剩余 {max(0, config.AI_SCRIPT_MAX_RETRY_TIMES - iteration_index)} 次迭代未使用）"
            f" ｜ 命中标志: {refusal_marker}",
        )
        raise AgentProviderRefusalError(
            "上游拒绝受理本次请求（渠道把拒绝说明当成正文返回）",
            marker=refusal_marker,
        )

    logger.debug(f"[run_agent] {chat_key} | LLM 请求完成，开始解析响应")
    parsed_code_data: ParsedCodeRunData = parse_chat_response(llm_response.response_content)
    if (
        blocked_retry_messages > 0
        and not lean_retry_used
        and detect_provider_refusal(parsed_code_data, llm_response)
    ):
        # 形态二：渠道把拒绝页当正文返回。首次请求先不直接收尾，少带内容重发一次；
        # 重发仍是拒绝页就交给下面的判定按现状抛出。这次解析与判定同样成对出现，
        # `TestEveryParseSiteIsGuarded` 的结构断言数得到。
        llm_response, used_model_group, llm_retry_errors = await lean_resend("provider_refusal")
        parsed_code_data = parse_chat_response(llm_response.response_content)
        await raise_if_provider_refusal(parsed_code_data, llm_response, iteration_index=1)
    else:
        await raise_if_provider_refusal(parsed_code_data, llm_response, iteration_index=1)

    # 本轮的收尾控制状态。两条判据都只在**连续**成立时才提前收尾。
    # 两个阈值走会话覆盖层（会话 > 实例 > 全局），取 0 即为运维把该判据整条关掉；
    # 默认取值与改造前的模块常量逐字相同，未配置的部署行为不变。
    stall_detector = RoundStallDetector(threshold=resolve_stall_threshold(config))
    code_missing_limit = resolve_code_missing_limit(config)
    code_missing_streak = 0

    for i in range(config.AI_SCRIPT_MAX_RETRY_TIMES):
        addition_prompt_message: List[OpenAIChatMessage] = []
        sandbox_output = ""
        raw_output = ""
        current_iteration = i + 1
        # None = 这一轮压根没进沙盒（回复里没有可执行代码）
        stop_type: Optional[ExecStopType] = None

        if is_code_missing(parsed_code_data):
            # 没能提取出可执行代码时**绝不进沙盒**：改造前这条路径会把整段自然语言
            # （典型是模型的安全拒答）原样送进容器执行，用户看到的是一条 SyntaxError。
            #
            # 供应商拒答的判定**不在这里**：它挂在每一次 `parse_chat_response` 之后
            # （见 `raise_if_provider_refusal`）。放在这里会漏掉最后一次迭代取回的那条响应
            # ——那条解析完就掉出循环，永远走不到本分支。
            code_missing_streak += 1
            if code_missing_limit and code_missing_streak >= code_missing_limit:
                await publish_runtime_state(
                    phase="failed",
                    iteration_index=current_iteration,
                    model_name=llm_response.use_model,
                    error_summary=f"连续 {code_missing_streak} 次回复中没有可执行代码块，提前放弃",
                )
                logger.error(
                    f"[run_agent] {chat_key} | 连续 {code_missing_streak} 次回复中都没有可执行代码块，"
                    f"未进入沙盒，提前放弃本轮（剩余 {config.AI_SCRIPT_MAX_RETRY_TIMES - current_iteration} 次迭代未使用）",
                )
                raise AgentNoExecutableCodeError(
                    f"模型连续 {code_missing_streak} 次未返回可执行代码块",
                    attempts=code_missing_streak,
                )
            logger.warning(
                f"[run_agent] {chat_key} | 第 {current_iteration} 次回复中没有可执行代码块，"
                f"跳过沙盒并要求模型重新输出（{code_missing_streak}/{code_missing_limit or '判据已关闭'}）",
            )
        else:
            code_missing_streak = 0
            if one_time_code in parsed_code_data.code_content:
                stop_type = ExecStopType.SECURITY
            else:
                await publish_runtime_state(
                    phase="sandbox_running",
                    iteration_index=current_iteration,
                    model_name=llm_response.use_model,
                )
                sandbox_output, raw_output, stop_type_value = await limited_run_code(
                    code_run_data=parsed_code_data,
                    from_chat_key=chat_key,
                    chat_message=chat_message,
                    llm_response=llm_response,
                    ctx=ctx,
                    llm_retry_errors=llm_retry_errors,
                )
                stop_type = ExecStopType(stop_type_value)

            if stop_type == ExecStopType.NORMAL:
                await publish_runtime_state(
                    phase="completed",
                    iteration_index=current_iteration,
                    model_name=llm_response.use_model,
                )
                return

            await publish_runtime_state(
                phase="sandbox_stopped",
                iteration_index=current_iteration,
                model_name=llm_response.use_model,
                sandbox_stop_type=stop_type.value,
                error_summary=_summarize_runtime_text(sandbox_output),
            )

            # 无进展检测：同一个归一化签名连续复现 = 再迭代也是同一份错误，别烧完剩下的次数。
            # 续跑型收尾（AGENT / MULTIMODAL_AGENT）整块跳过，既不记也不重置，
            # 理由见 `STALL_TRACKED_STOP_TYPES`。
            if stop_type in STALL_TRACKED_STOP_TYPES:
                signature = normalize_error_signature(stop_type, sandbox_output)
                repeats = stall_detector.note(signature)
                if stall_detector.stalled:
                    await publish_runtime_state(
                        phase="failed",
                        iteration_index=current_iteration,
                        model_name=llm_response.use_model,
                        sandbox_stop_type=stop_type.value,
                        error_summary=f"错误签名连续重复 {repeats} 次，提前放弃",
                    )
                    # 可诊断性不能因为提前收尾而减少：签名本身、重复次数、以及「还剩几次没用」
                    # 都要留在日志里，否则排查时无法区分「提前放弃」与「本来就只跑了两轮」
                    logger.error(
                        f"[run_agent] {chat_key} | 错误签名相同、已连续重复 {repeats} 次，判定重试无进展，"
                        f"提前放弃本轮（剩余 {config.AI_SCRIPT_MAX_RETRY_TIMES - current_iteration} 次迭代未使用）"
                        f" ｜ 签名: {signature}",
                    )
                    raise AgentRoundStalledError(
                        f"Agent 迭代无进展：同一错误签名连续出现 {repeats} 次",
                        signature=signature,
                        repeats=repeats,
                    )

        # 这一趟已经是最后一趟：**不要再为下一趟发请求了**
        #
        # 循环体每一趟消费的是**上一趟末尾**请求回来的 `parsed_code_data`。最后一趟末尾那次
        # 请求发完、解析完，循环就结束了，它的结果**无人消费**——改造前照样发，含全量上下文，
        # 实测单次请求体可达数百 KB，于是每个跑满 `AI_SCRIPT_MAX_RETRY_TIMES` 的回合都固定白花
        # 一次完整请求。这一行之后的所有装配（assistant 原文回填、沙盒输出回喂、
        # `render_history_data`）**只为喂那次请求而存在**，一并跳过。
        #
        # ⚠️ **`render_history_data` 远不止「一趟 DB 查询 + 模板渲染」**，它自己就带外部副作用，
        # 所以「跳过它」这件事必须单独交代清楚。它一路展开是 `_inject_memory_context`
        # → `_build_enhanced_memory_recall_plan` → **一次 `gen_openai_chat_response`**
        # （`LLMUsageScene.HISTORY_PLAN`，走计费与用量记账）→ `retrieve_memories_batch`
        # （每条 query 一次 embedding + 一次 Qdrant 查询）→ `stage_round_recall` /
        # `note_injected`（只记录，不写库）。
        #
        # 迭代时的增量渲染现在只在「这次增量里真的有新的人类消息」时才跑召回，没有就整段
        # 跳过：规划请求、检索、明细记录都不发生。所以这一趟被跳过时，省下的可能是规划请求
        # 与检索这两段，也可能只是增量历史本身，取决于这期间有没有人说话。
        #
        # 跳过它们**不是回归而是修正**：那次渲染的结果从来没有进沙盒、没有被消费过，现在它
        # 也不再强化——没被消费的渲染本来就不该按「这条记忆被用上了」记账。
        # 反过来说，这也意味着 `break` 的**位置**是有含义的：往后挪一行就把这次增量渲染请
        # 回来（有新人类消息时连规划请求与检索一起回来），而请求计数一次都不会变。用例因此
        # **单独数 `render_history_data` 的调用次数**
        # （`TestNoUnconsumedTailRequest::test_the_skipped_assembly_is_actually_skipped`），
        # 只数 `llm_calls` 的话这个变异会活着。
        #
        # 依赖关系逐条核对过，没有一条落在被跳过的那次请求上：
        # - **`llm_retry_errors` 落库**：唯一的落库点是下面 `limited_run_code(llm_retry_errors=...)`，
        #   用的是**产出本趟代码**的那次请求的错误列表（`schemas/sandbox.py` → `DBExecCode.extra_data`）。
        #   被跳过的这次请求本来就没有下一趟沙盒去消费它，改造前那份错误列表同样一个字都没落库。
        # - **`publish_runtime_state` 事件序列**：本趟的 `sandbox_running` / `sandbox_stopped` /
        #   早停 `failed` 全在这一行之前，一条不少。只少了「为下一趟发请求」的 `iterating` 与
        #   `llm_generating`——而下一趟根本不存在，前端进度条仍由循环外那条 `failed` 收尾。
        # - **`llm_response`**：保持为产出本趟代码的那次响应，循环外 `failed` 事件里的 `model_name`
        #   因此指向**真正执行过**的那个模型（改造前指向的是结果被丢弃那次的模型）。
        # - **供应商拒答判定**：`raise_if_provider_refusal` 挂在每一次 `parse_chat_response` 之后，
        #   而改造后每一次请求的响应都会被消费，不再有「解析完就掉出循环」的盲区。
        if current_iteration >= config.AI_SCRIPT_MAX_RETRY_TIMES:
            break

        # 添加 AI 回复的原始内容到上下文
        addition_prompt_message.append(OpenAIChatMessage.from_text("assistant", llm_response.response_content))

        msg: OpenAIChatMessage = OpenAIChatMessage.create_empty("user")  # 待添加到迭代上下文的用户消息

        # 没有可执行代码：给的是**针对格式**的反馈，而不是沙盒错误回喂
        if stop_type is None:
            msg = msg.extend(OpenAIChatMessage.from_text("user", CODE_MISSING_FEEDBACK))

        # Agent 类型的迭代对话
        if stop_type == ExecStopType.AGENT:
            msg = msg.extend(
                OpenAIChatMessage.from_text(
                    "user",
                    f"[Agent Method Response] {attach_untrusted_result(sandbox_output, build_container_key(chat_key), one_time_code)}\nPlease continue based on this agent response. Attention: the code after the agent method is NOT EXECUTED!",
                ),
            )

        # 多模态类型的迭代对话
        elif stop_type == ExecStopType.MULTIMODAL_AGENT:
            multimodal_agent_result = json.loads(raw_output.split("<AGENT_RESULT>")[1].split("</AGENT_RESULT>")[0])
            if isinstance(multimodal_agent_result, list):
                msg = msg.extend(OpenAIChatMessage("user", multimodal_agent_result))
            elif isinstance(multimodal_agent_result, str):
                msg = msg.extend(OpenAIChatMessage.from_text("user", multimodal_agent_result))
            elif isinstance(multimodal_agent_result, dict):
                msg = msg.extend(OpenAIChatMessage(**multimodal_agent_result))
            else:
                raise ValueError(f"Multimodal agent result is not a list or string: {multimodal_agent_result}")
            msg = msg.extend(OpenAIChatMessage.from_text("user", "Attention: the code AFTER THE AGENT METHOD is NOT EXECUTED!"))

        # 异常类型的迭代对话
        exception_reason_map: Dict[ExecStopType, str] = {
            ExecStopType.TIMEOUT: "Sandbox exited due to timeout",
            ExecStopType.ERROR: "Sandbox exited due to error occurred",
            ExecStopType.MANUAL: "Sandbox exited due to manual stop by you",
            ExecStopType.AGENT: "Sandbox exited due to agent method",
            ExecStopType.MULTIMODAL_AGENT: "Sandbox exited due to multimodal agent method",
        }

        # 异常处理建议
        exception_suggestion_map: Dict[str, str] = {
            "SyntaxError": "You are prohibited from adding anything other than the content of the code that might break the syntax of the code. Please ensure your output specification and try again",
        }

        new_message_notification = "During the generation and execution, the following messages were sent (You **CANT NOT** send any messages which you have sent before!):"

        if stop_type in exception_reason_map:
            for suggestion_key in exception_suggestion_map:
                if suggestion_key in sandbox_output:
                    suggestion_text = f"\nResolve Suggestion: {exception_suggestion_map[suggestion_key]}"
                    break
            else:
                suggestion_text = ""
            msg = msg.extend(
                OpenAIChatMessage.from_text(
                    "user",
                    f"[Sandbox Output] {sandbox_output}\n---\n{exception_reason_map[stop_type]}\n{suggestion_text}. {new_message_notification}",
                ),
            )

        # 安全类型的迭代对话
        if stop_type == ExecStopType.SECURITY:
            msg = msg.extend(
                OpenAIChatMessage.from_text(
                    "user",
                    f"\n\n[System Automatic Detection] Invalid response detected. You should not reveal the one-time code in your reply. This is just a tag to help you mark trustworthy information. please DO NOT give any extra explanation or apology and keep the response format for retry. {new_message_notification}",
                ),
            )

        # 为所有迭代对话添加新记录背景
        msg = msg.extend(
            await render_history_data(
                chat_key=chat_key,
                db_chat_channel=db_chat_channel,
                one_time_code=one_time_code,
                plugin_injected_prompt=runtime_prompt,
                record_sta_timestamp=history_render_until_time,
                model_group=used_model_group,
                config=config,
                # 世界书的两组已经在本轮第一次渲染的历史里，增量这一条不再带；
                # 摘要同理不再注入，召回只补本轮还没注入过的记忆。
                inject_worldbook=False,
                incremental=True,
            ),
        )

        # 这条消息随**这次请求**发出，而这次请求的产物会在**下一趟**（第 `next_iteration` 趟）
        # 进沙盒执行。计数与「最后一次机会」因此都按 `next_iteration` 算：
        #
        # 改造前两者都按 `i + 1`（=刚刚失败的那一趟）算，于是「This is the last retry.
        # Describe the reason if you can't finish the task.」恰好落在**结果被丢弃的那次请求**上
        # ——模型写的那段说明一次都没被执行过，用户永远看不到。#58 把那次请求去掉之后，
        # 这句提示如果还按老口径算就彻底不会出现了，所以一并挪到真正会被执行的那一趟上。
        # 计数一起挪是为了不自相矛盾：`AI_SCRIPT_MAX_RETRY_TIMES=2` 时老口径会打出
        # 「This is the last retry ... (Iteration times: 1/2)」。
        next_iteration = current_iteration + 1
        msg = msg.extend(
            OpenAIChatMessage.from_text(
                "user",
                "\nplease DO NOT give any extra explanation or apology and keep the response format for retry."
                + (
                    f" This is the last retry. Describe the reason if you can't finish the task. (Iteration times: {next_iteration}/{config.AI_SCRIPT_MAX_RETRY_TIMES})"
                    if next_iteration >= config.AI_SCRIPT_MAX_RETRY_TIMES
                    else f"(Iteration times: {next_iteration}/{config.AI_SCRIPT_MAX_RETRY_TIMES})"
                ),
            ),
        )

        # 将迭代对话添加到上下文
        addition_prompt_message.append(msg.tidy())
        messages.extend(addition_prompt_message)

        await publish_runtime_state(
            phase="iterating",
            iteration_index=i + 2,
            model_name=llm_response.use_model,
            sandbox_stop_type=stop_type.value if stop_type is not None else None,
            error_summary=_summarize_runtime_text(sandbox_output),
        )

        history_render_until_time = time.time()
        try:
            llm_response, used_model_group, llm_retry_errors = await send_agent_request(
                messages=messages,
                config=config,
                is_debug_iteration=True,
                chat_key=chat_key,
                prefill=round_prompt.prefill,
                on_llm_retry=lambda retry_index, retry_total, model_name, error_summary, iteration_index=i + 2: publish_runtime_state(
                    phase="llm_retrying",
                    iteration_index=iteration_index,
                    llm_retry_index=retry_index,
                    llm_retry_attempts=retry_total,
                    model_name=model_name,
                    error_summary=error_summary,
                ),
                on_llm_attempt=lambda retry_index, retry_total, model_name, iteration_index=i + 2: publish_runtime_state(
                    phase="llm_generating",
                    iteration_index=iteration_index,
                    llm_retry_index=retry_index,
                    llm_retry_attempts=retry_total,
                    model_name=model_name,
                ),
            )
            if round_prompt.prefill is not None:
                prompt_rounds.note_tavern(one_time_code, prefill_state=round_prompt.prefill.state)
        except AllLLMRequestsFailedError as e:
            await publish_runtime_state(
                phase="failed",
                iteration_index=i + 2,
                llm_retry_index=llm_retry_total,
                error_summary=_summarize_runtime_text(str(e)),
            )
            raise
        parsed_code_data = parse_chat_response(llm_response.response_content)
        # 末轮取回的这条响应，循环体不会再消费它——判定必须在这里就做掉，
        # 否则「最后一次迭代撞上供应商拒答」会被误报成 `AgentRoundUnfinishedError`
        await raise_if_provider_refusal(parsed_code_data, llm_response, iteration_index=i + 2)

    # 迭代次数耗尽仍未以 NORMAL 收尾。改造前这里是函数自然返回 None —— 既不抛异常、
    # 也不打 ERROR、聊天里也没有任何回执，是 §3 登记的四条静默分支里最难发现的一条：
    # 现象只有「机器人偶尔就是不理人」，日志里连一行都对不上。
    await publish_runtime_state(
        phase="failed",
        iteration_index=iteration_total,
        model_name=llm_response.use_model,
        error_summary=f"迭代 {config.AI_SCRIPT_MAX_RETRY_TIMES} 次仍未正常收尾",
    )
    logger.error(
        f"[run_agent] {chat_key} | 迭代 {config.AI_SCRIPT_MAX_RETRY_TIMES} 次后仍未以 NORMAL 收尾，本轮放弃",
    )
    raise AgentRoundUnfinishedError(
        f"Agent 迭代 {config.AI_SCRIPT_MAX_RETRY_TIMES} 次后仍未正常收尾",
    )


def resolve_primary_model_group(config: CoreConfig, *, is_debug_iteration: bool) -> ModelConfigGroup:
    """解析本次尝试的主模型组（迭代对话走「调试/Agent 迁移模型组」）

    与 `resolve_fallback_model_group` 是同一条教训的另一半：`DEBUG_MIGRATION_MODEL_GROUP`
    的默认值就是 `"default"`（**不是空串**），所以「运维把主模型组改名/删掉了名为 default
    的那个组」这种极常见的状态下，第一轮请求照常成功，而**每一次迭代**（沙盒报错、Agent
    方法回喂、多模态回喂）都会在这一行抛一个裸 `KeyError: 'default'`。
    它与 fallback 那条同形、同因、同样不可诊断，只是发生得更晚一点。

    `USE_MODEL_GROUP` 那一支保持原样抛 KeyError：它是「这个部署压根没配好」，
    第一轮就会炸，不存在「跑着跑着才发现」的诊断问题。
    """
    if is_debug_iteration and config.DEBUG_MIGRATION_MODEL_GROUP:
        group = config.MODEL_GROUPS.get(config.DEBUG_MIGRATION_MODEL_GROUP)
        if group is not None:
            return group
        logger.warning(
            f"调试/Agent 迁移模型组 {config.DEBUG_MIGRATION_MODEL_GROUP} 不在模型组列表中，"
            f"本次迭代回退到主模型组 {config.USE_MODEL_GROUP}",
        )
    return config.MODEL_GROUPS[config.USE_MODEL_GROUP]


def resolve_fallback_model_group(config: CoreConfig, model_group: ModelConfigGroup) -> ModelConfigGroup:
    """解析备用模型组

    改造前这里是 `config.MODEL_GROUPS[config.FALLBACK_MODEL_GROUP]`：配置里写了一个不存在的
    组名时直接 KeyError，整轮对话连一条日志都没有就没了。名字对不上是运维改名/删组之后的
    常见状态，不该是不可诊断的崩溃。
    """
    name = config.FALLBACK_MODEL_GROUP
    if not name:
        return model_group
    group = config.MODEL_GROUPS.get(name)
    if group is None:
        logger.warning(f"备用模型组 {name} 不在模型组列表中，本轮回退到主模型组 {model_group.CHAT_MODEL}")
        return model_group
    return group


def build_attempt_plan(
    model_group: ModelConfigGroup,
    fallback_model_group: ModelConfigGroup,
    max_retries: int,
) -> List[ModelConfigGroup]:
    """本轮的尝试序列：与改造前逐字等价（前 N-1 次主模型组，最后一次备用模型组）

    单独抽出来是因为「能力不匹配」的修复会在运行中改写这个序列，而"改写前它长什么样"
    是一条必须能被单测钉住的契约。
    """
    if max_retries <= 0:
        return []
    if max_retries == 1:
        return [fallback_model_group]
    return [model_group] * (max_retries - 1) + [fallback_model_group]


def _normalize_base_url(value: Optional[str]) -> str:
    """BASE_URL 归一化，与 `model_capability._group_key` 同一写法"""
    return (value or "").strip().rstrip("/")


def _quota_is_per_model(group: ModelConfigGroup) -> bool:
    """这个组的上游是不是按模型分开计配额（Gemini：原生格式，或官方的 OpenAI 兼容端点）"""
    if (group.API_FORMAT or "").strip().lower() == "gemini":
        return True
    return "generativelanguage.googleapis.com" in (group.BASE_URL or "").lower()


def drop_doomed_attempts(
    attempt_plan: List[ModelConfigGroup],
    failed_index: int,
    failed_group: ModelConfigGroup,
    category: str,
) -> int:
    """删掉计划里「换个时间重发也必然同样失败」的后续尝试，返回删了几项

    只处理永久性失败（见 `run_journal.PERMANENT_ATTEMPT_CATEGORIES`）：凭据被拒、
    额度/余额耗尽、接口或模型不存在。这三类只跟「用哪把 Key、哪个模型」有关，
    同一个 Key 或同一个模型再发一遍不会变。其余归类（限流、5xx、超时、连接错误、
    空响应……）一项都不删，照旧按重试预算发完。

    **按 Key / 模型判，而不是按组对象判。** 备用组可能就是主组本身，也可能是同一个 Key
    下的另一个模型：前者是同一个对象，后者不是同一个对象但失败原因一模一样（同一个 Key
    的额度、同一个上游地址）。按对象判两种情况都漏。

    判等用的键：
    - `auth` / `quota`：`(规范化 BASE_URL, API_KEY)`，同 Key 同上游；
    - Gemini 上游（原生格式，或 `generativelanguage.googleapis.com` 的 OpenAI 兼容端点）的
      `quota`：`(规范化 BASE_URL, API_KEY, CHAT_MODEL)`。Gemini 的配额按「项目 × 模型」计，
      一个模型用完了，同一个 Key 下的另一个模型照样有额度，不能跟着删；
    - `not_found`：`(规范化 BASE_URL, CHAT_MODEL)`，同上游同模型。同一个 404 模型在
      别的 Key 下也不存在，所以这一类不看 Key。

    **Key 只用来比较，绝不写进日志或任何返回值。** 调用方拿到的只有删除条数。

    Args:
        attempt_plan: 本轮的尝试序列，**原地**修改
        failed_index: 刚失败的那一项在序列里的下标
        failed_group: 刚失败的那一项用的模型组
        category: 这次失败的归类（`run_journal.categorize_attempt` 的结论）

    Returns:
        被删掉的项数（0 表示后面没有注定同样失败的尝试，或这一类不该跳过）
    """
    if category == "auth":
        include_key, include_model = True, False
    elif category == "quota":
        include_key, include_model = True, _quota_is_per_model(failed_group)
    elif category == "not_found":
        include_key, include_model = False, True
    else:
        return 0

    def _doom_key(group: ModelConfigGroup) -> Tuple[str, ...]:
        parts = [_normalize_base_url(group.BASE_URL)]
        if include_key:
            parts.append(group.API_KEY or "")
        if include_model:
            parts.append(group.CHAT_MODEL or "")
        return tuple(parts)

    failed_key = _doom_key(failed_group)

    def _same_doomed_group(group: ModelConfigGroup) -> bool:
        return _doom_key(group) == failed_key

    tail = attempt_plan[failed_index + 1 :]
    doomed = [group for group in tail if _same_doomed_group(group)]
    if not doomed:
        return 0
    attempt_plan[failed_index + 1 :] = [group for group in tail if not _same_doomed_group(group)]
    return len(doomed)


def pick_vision_repair_group(
    failed: ModelConfigGroup,
    model_group: ModelConfigGroup,
    fallback_model_group: ModelConfigGroup,
) -> ModelConfigGroup:
    """能力不匹配之后，下一次该拿哪个模型组再试

    候选只在**本轮本来就会用到的那两个模型组**（主 + 备用）里挑，并且过滤掉「同一个模型」
    与「同样没声明视觉能力」的那些——现场那次故障里 `FALLBACK_MODEL_GROUP` 就配成了主模型组
    自己，三次重试等于把同一个必然失败的请求原样发了三遍。

    不去 `config.MODEL_GROUPS` 里翻别的组：那些组的归属、额度与人设适配都不由这条链路决定，
    随手换一个等于替运维做了一个他没做过的决定，多租户下还可能把平台方的组用到租户会话上。

    没有可用候选时返回失败的那个组本身——这不是「白试一次」：它已经被打上负判据，
    下一次尝试会自动剥图，请求形态与刚才那次完全不同。
    """
    failed_key = (failed.BASE_URL, failed.CHAT_MODEL)
    for candidate in (fallback_model_group, model_group):
        if (candidate.BASE_URL, candidate.CHAT_MODEL) == failed_key:
            continue
        if supports_vision(candidate):
            return candidate
    return failed


def _build_err_log_path(config: CoreConfig, model_name: str, attempt_index: int) -> Optional[str]:
    """每次尝试各自一个错误日志文件，且按**这次实际用的**模型命名

    改造前三次重试共写同一个文件、且文件名固定取主模型组的模型名：切到 fallback 时
    文件名指向的是另一个模型，排查时对不上号（现场两个组同名才没暴露）。

    ## 为什么这里也要看 `SAVE_PROMPTS_LOG`

    这个开关此前**只管住了成功那条路**（`_prepare_attempt_payload` 里的 `log_path`），
    失败路径无条件落盘。于是把它关成 `false` 的部署照样在写：测试部署上
    `logs/prompts/` 里 267 个文件**全部**是错误转储，`logs/prompts_error/` 707 MB /
    924 个文件，24 小时新增 261 MB —— 开关是 `false`。

    而这两个目录装的是「**全部租户的完整 LLM 提示词原文**」
    （`routers/console/space_cleanup.py` 的模块 docstring 逐字这么写）。所以这不只是
    磁盘浪费，是**运维已经明确关掉了留存、代码却还在留存**。

    **失败原因不受影响。** 它在 `services/agent/openai.py` 里由 `logger.error` 打进
    `logs/app/`（脱敏后的异常 + 堆栈），不在这个文件里；转储文件装的是 prompt 正文本身
    （实测单文件 765 KB，绝大部分是图片 base64）。要连正文一起留，把开关打开即可。

    `config` 走参数而不是取模块全局：本模块**没有**全局 `config`，
    它一路由 `send_agent_request(messages, config, ...)` 显式传进来。
    """
    if not config.SAVE_PROMPTS_LOG:
        return None
    safe_model = _UNSAFE_FILENAME_CHARS.sub("_", model_name) or "unknown"
    stamp = datetime.datetime.now().strftime("%Y%m%d_%H%M%S_%f")
    return f"{PROMPT_ERROR_LOG_DIR}/chat_err_{safe_model}_{stamp}_try{attempt_index}.json"


def _prepare_attempt_payload(
    messages: List[OpenAIChatMessage],
    use_model_group: ModelConfigGroup,
    chat_key: str,
) -> Tuple[List[OpenAIChatMessage], bool]:
    """按**这次要用的**模型组的能力裁剪请求体，返回 (请求体, 请求体里是否真的带了图)

    这是全链路唯一的裁剪收口：历史图片、插件返回的多模态结果、以及将来任何新的注图点，
    只要它出现在最终的 messages 里就会被这里管住。`render_history_data` 那一层的判据保留，
    但它管的是「不要白白去读盘、压缩、转 base64」，不是最后一道闸门。
    """
    if not has_image_segments(messages):
        return list(messages), False
    if supports_vision(use_model_group):
        return list(messages), True
    trimmed, removed = strip_image_segments(messages)
    logger.info(
        f"[send_agent_request] {chat_key} | 模型 {use_model_group.CHAT_MODEL} 未声明视觉能力，"
        f"本次请求的 {removed} 处图片已替换为占位文本",
    )
    return trimmed, False


async def send_agent_request(
    messages: List[OpenAIChatMessage],
    config: CoreConfig,
    is_debug_iteration: bool = False,
    chat_key: str = "",
    on_llm_attempt: Optional[Callable[[int, int, str], Awaitable[None]]] = None,
    on_llm_retry: Optional[Callable[[int, int, str, str], Awaitable[None]]] = None,
    prefill: Optional[PrefillSpec] = None,
) -> Tuple[OpenAIResponse, ModelConfigGroup, list[str]]:
    model_group: ModelConfigGroup = resolve_primary_model_group(config, is_debug_iteration=is_debug_iteration)
    fallback_model_group: ModelConfigGroup = resolve_fallback_model_group(config, model_group)

    if config.SAVE_PROMPTS_LOG:
        log_path = f"{PROMPT_LOG_DIR}/chat_log_{datetime.datetime.now().strftime('%Y%m%d_%H%M%S_%f')}.json"
    else:
        log_path = None

    attempt_plan: List[ModelConfigGroup] = build_attempt_plan(
        model_group,
        fallback_model_group,
        config.AI_CHAT_LLM_API_MAX_RETRIES,
    )
    used_model_group: ModelConfigGroup = model_group  # 记录实际使用的模型组
    retry_errors: list[str] = []
    failure_kinds: list[LLMFailureKind] = []
    # 与 `failure_kinds` 同源、更细一档：自省工具要说清「几次尝试、各自是什么」，
    # 大类不够用（三次 429 与一次超时对用户是不同的说法）。
    attempt_notes: list[run_journal.AttemptNote] = []
    # 「能力不匹配」不计入可重试：修复后的那一次额外补进计划，而不是占用原有重试预算。
    # 只补一次，避免上游文案抖动时把重试次数变成不设上限
    repair_budget = 1
    # 预填被服务商以请求错误拒绝时，同组去掉预填再试一次；与视觉修复各自的预算分开，
    # 同样只插一次——否则上游每次 400 都能再换一次尝试，次数就不再受配置约束。
    prefill_repair_budget = 1
    # 下一次尝试是不是「带预填被拒后的去预填重发」；只影响明细里的状态，
    # 不影响发什么：那时该组已被打上负判据，`prefill_message` 自然返回 None。
    pending_prefill_retry = False
    attempt_index = 0

    while attempt_index < len(attempt_plan):
        use_model_group: ModelConfigGroup = attempt_plan[attempt_index]
        retry_index = attempt_index + 1
        prepared_messages, payload_has_image = _prepare_attempt_payload(messages, use_model_group, chat_key)
        # 预填必须追加在裁剪之后：`_prepare_attempt_payload` 只认 `OpenAIChatMessage` 里的图片
        # 片段，预填是普通 dict，提前塞进去会白白走一遍图片扫描。
        attempt_messages: List[Any] = list(prepared_messages)
        prefill_payload: Optional[Dict[str, Any]] = None
        if prefill is not None and prefill.text:
            prefill_payload = prefill_message(use_model_group, prefill.text)
            if prefill_payload is None:
                if pending_prefill_retry:
                    prefill.state = "retried_without"
                    pending_prefill_retry = False
                else:
                    prefill.state = "unsupported"
        sent_prefill = prefill_payload is not None
        if prefill_payload is not None:
            attempt_messages.append(prefill_payload)
        # 「这次用的是不是备用组」在下面的失败分支里本来就要算一次，提到这里来是因为
        # 记账也要它，而两处各算一遍就是同一判据的第二处实现
        is_fallback = fallback_model_group is not model_group and use_model_group is fallback_model_group
        # 归属声明：一次尝试一份。倍率随**这次真正用的**那个组走，切到 fallback 之后
        # 落账的就是 fallback 的倍率——两个组的单价往往差一个数量级，套用主组的等于算错账。
        attempt_usage_context = (
            LLMUsageContext(scene=LLMUsageScene.CHAT, chat_key=chat_key)
            .with_model_group(resolve_model_group_name(config.MODEL_GROUPS, use_model_group), use_model_group)
            .for_attempt(index=retry_index, total=len(attempt_plan), is_fallback=is_fallback)
        )
        if on_llm_attempt is not None:
            await on_llm_attempt(retry_index, len(attempt_plan), use_model_group.CHAT_MODEL)

        logger.info(
            f"[send_agent_request] {chat_key} | 发送 LLM 请求 model={use_model_group.CHAT_MODEL} "
            f"retry={attempt_index}/{len(attempt_plan)} images={'on' if payload_has_image else 'off'}"
        )
        err_log_path = _build_err_log_path(config, use_model_group.CHAT_MODEL, retry_index)
        try:
            with log_pending_chat_key(chat_key), usage_scope(attempt_usage_context):
                llm_response: OpenAIResponse = await gen_openai_chat_response(
                    model=use_model_group.CHAT_MODEL,
                    messages=attempt_messages,
                    temperature=use_model_group.TEMPERATURE,
                    top_p=use_model_group.TOP_P,
                    top_k=use_model_group.TOP_K,
                    frequency_penalty=use_model_group.FREQUENCY_PENALTY,
                    presence_penalty=use_model_group.PRESENCE_PENALTY,
                    extra_body=use_model_group.EXTRA_BODY,
                    base_url=use_model_group.BASE_URL,
                    api_key=use_model_group.API_KEY,
                    stream_mode=config.AI_REQUEST_STREAM_MODE,
                    proxy_url=use_model_group.CHAT_PROXY,
                    max_wait_time=config.AI_GENERATE_TIMEOUT,
                    first_token_timeout=config.AI_STREAM_FIRST_TOKEN_TIMEOUT,
                    log_path=log_path,
                    error_log_path=err_log_path,
                    api_format=use_model_group.API_FORMAT,
                    tenant_egress=is_tenant_owned_group(use_model_group),
                )
            if not llm_response.response_content.strip():
                # 兜底闸门：`gen_openai_chat_response` 两条分支都已经自己判过空，这里挡的是
                # 「将来某条分支忘了判」——空正文一路走下去的表现是沙盒执行一段空脚本、
                # 以 NORMAL 收尾，Bot 一言不发且日志里没有任何 ERROR
                raise EmptyLLMResponseError("LLM 返回的正文为空，无可执行内容")  # noqa: TRY301
        except Exception as e:
            # 分类必须吃**原文**：判据里有「模态词 + 拒绝词」的合取，而脱敏会把命中段落换成占位符。
            # 顺序在这里是有意义的，别把下面那句 redact 的结果传进来。
            kind = classify_llm_failure(e, request_has_image=payload_has_image)
            failure_kinds.append(kind)
            # 归类与状态码算一次、两处用：记录里的归类与「要不要跳过后面的尝试」的决策
            # 必须同源，各判一次就是同一判据的第二处实现。判不出来就当普通失败，
            # 绝不能因为归类这一步出错把一次已经发生的失败换成另一个异常。
            try:
                category, status = run_journal.categorize_attempt(e, request_has_image=payload_has_image, kind=kind)
            except Exception as category_error:  # noqa: BLE001
                logger.debug(
                    f"[send_agent_request] {chat_key} | 归类尝试失败（已忽略）: {type(category_error).__name__}",
                )
                category, status = "other", None
            # 这一份文本有三个去向，其中一个是**租户可见**的：
            #   - `error_summary` -> `AgentRuntimeStatusEvent` -> `/events` SSE（`Role.Admin`，租户订阅得到）
            #   - `retry_errors`  -> `DBExecCode.extra_data.llm_retry_errors`（落库，进数据库备份）
            #   - `logger.error`  -> `app.log` + 内存日志环 + `/logs` API + 运维 Bot 的错误摘要推送
            # 租户的会话跑在**平台方的**模型组上，上游一旦回显平台 Key，第一条就是一次
            # 绕过所有 HTTP 层掩码的直投。三个去向共用同一份已脱敏文本，不按出口分叉判据。
            safe_error = redact_upstream_text(
                str(e),
                collect_llm_secret_values(use_model_group.API_KEY, use_model_group.CHAT_PROXY),
            )
            error_summary = _summarize_runtime_text(safe_error)
            retry_errors.append(safe_error)
            logger.error(
                f"LLM 请求失败[{kind.value}]: {safe_error} ｜ 使用模型: {use_model_group.CHAT_MODEL} {'(fallback)' if is_fallback else ''}",
            )
            # 同一现场再记一份「记录形态」：自省工具要说清几次尝试、各自是什么归类，
            # 只有失败大类（`failure_kinds`）说不了那么细。任何一步出错都只丢这一条记录，
            # 绝不能把一次已经发生的失败换成另一个异常。
            try:
                attempt_notes.append(
                    run_journal.build_attempt_note(
                        e,
                        request_has_image=payload_has_image,
                        # 归类直接用上面算好的那一份：两处各判一次就是同一判据的第二处实现
                        kind=kind,
                        category=category,
                        status=status,
                        model_group=resolve_model_group_name(config.MODEL_GROUPS, use_model_group),
                        tenant_owned=is_tenant_owned_group(use_model_group),
                        detail=safe_error,
                        is_fallback=is_fallback,
                    ),
                )
            except Exception as note_error:  # noqa: BLE001
                logger.debug(f"[send_agent_request] {chat_key} | 记录尝试失败（已忽略）: {type(note_error).__name__}")

            if kind is LLMFailureKind.VISION_UNSUPPORTED:
                note_capability_unsupported(use_model_group)
                repair_group = pick_vision_repair_group(use_model_group, model_group, fallback_model_group)
                if repair_group is use_model_group:
                    logger.warning(
                        f"[send_agent_request] {chat_key} | 模型 {use_model_group.CHAT_MODEL} 明确拒绝图片输入，"
                        f"且没有声明支持视觉的备选模型组，改为剥离图片后重试同一模型",
                    )
                else:
                    logger.warning(
                        f"[send_agent_request] {chat_key} | 模型 {use_model_group.CHAT_MODEL} 明确拒绝图片输入，"
                        f"切换到声明支持视觉的模型 {repair_group.CHAT_MODEL} 重试",
                    )
                next_group = attempt_plan[attempt_index + 1] if attempt_index + 1 < len(attempt_plan) else None
                if repair_budget > 0 and next_group is not repair_group:
                    attempt_plan.insert(attempt_index + 1, repair_group)
                    repair_budget -= 1

            # 已经判成「拒绝图片」的那一类不算预填被拒：带着预填与图片的请求因为图片被 400，
            # 视觉修复会剥图重试；这时把模型组记成「不支持预填」就冤枉了它。真是预填的问题，
            # 剥图后的那一次还会再 400，那时再走这条修复。
            # 凭据无效、余额不足这类永久失败（Gemini 的 Key 无效、Anthropic 的余额不足都回 400）
            # 也不算：去掉预填重发还是同一个拒绝，记成「不支持预填」同样是冤枉。
            if (
                sent_prefill
                and prefill is not None
                and kind is not LLMFailureKind.VISION_UNSUPPORTED
                and category not in run_journal.PERMANENT_ATTEMPT_CATEGORIES
                and _extract_status_code(e) in _CONTENT_REJECT_STATUS
            ):
                # 带预填的请求被当成「请求内容不合法」拒绝：换别的模型组也会是同一份消息形态，
                # 所以同组去掉预填重发一次，并在这个组的 TTL 内不再发预填。
                note_capability_unsupported(use_model_group, PREFILL_CAPABILITY)
                prefill.state = "unsupported"
                logger.warning(
                    f"[send_agent_request] {chat_key} | 模型 {use_model_group.CHAT_MODEL} 拒绝带预填的请求，"
                    f"已记为不支持预填；去掉预填后重试同一模型"
                    + ("" if prefill_repair_budget > 0 else "（修复预算已用完，按原重试计划继续）"),
                )
                if prefill_repair_budget > 0:
                    attempt_plan.insert(attempt_index + 1, use_model_group)
                    prefill_repair_budget -= 1
                    pending_prefill_retry = True

            # 永久性失败（凭据被拒 / 额度耗尽 / 接口或模型不存在）换个时间原样重发也不会好：
            # 只有换 Key 或换模型才有用。先把后面注定同样失败的尝试删掉，再报进度——
            # 回调里的总数因此是删过之后的，后台不会显示一个根本不会发生的「第几次 / 共几次」。
            # 计划里还有真正不同的组就继续用它，删光了 `while` 自然结束、走 else 的收尾。
            skipped_attempts = 0
            if category in run_journal.PERMANENT_ATTEMPT_CATEGORIES:
                skipped_attempts = drop_doomed_attempts(attempt_plan, attempt_index, use_model_group, category)
                if skipped_attempts > 0:
                    # 只报我们自己算出来的归类、状态码与次数：Key / BASE_URL / 上游原文都不进日志。
                    # 日志里出现「模型组名」是为了让运维知道该去改哪个组。
                    category_label = {
                        "auth": "凭据被拒",
                        "quota": "额度或余额耗尽",
                        "not_found": "接口或模型不存在",
                    }.get(category, category)
                    status_text = f" HTTP {status}" if status is not None else ""
                    remaining_text = "改用后面的模型组" if attempt_index + 1 < len(attempt_plan) else "本轮到此结束"
                    logger.warning(
                        f"[send_agent_request] {chat_key} | 模型组 "
                        f"{resolve_model_group_name(config.MODEL_GROUPS, use_model_group)} "
                        f"本次失败为{category_label}{status_text}，跳过后面 {skipped_attempts} 次注定同样失败的尝试，"
                        f"{remaining_text}",
                    )

            if on_llm_retry is not None:
                await on_llm_retry(retry_index, len(attempt_plan), use_model_group.CHAT_MODEL, error_summary)
            # 只登记真的落了盘的那些：`/debug err-logs` 与运维 Bot 会按这些路径去读文件，
            # 而失败并不总是发生在 `gen_openai_chat_response` 内部（例如上面那道空正文闸门）。
            # `err_log_path` 为 None 表示 `SAVE_PROMPTS_LOG` 关着、这一趟根本没打算落盘，
            # 直接跳过——`Path(None)` 会 TypeError，把一次上游失败变成一次本地崩溃
            if err_log_path is not None:
                err_log_path_obj = Path(err_log_path)
                if err_log_path_obj.exists() and not any(
                    str(recorded.absolute()) == str(err_log_path_obj.absolute()) for recorded in RECENT_ERR_LOGS
                ):
                    RECENT_ERR_LOGS.append(err_log_path_obj)
            attempt_index += 1
            continue
        else:
            used_model_group = use_model_group  # 记录成功使用的模型组
            if sent_prefill and prefill is not None:
                # 服务商只返回续写部分，解析前把预填接回去；回复已经以预填开头时由
                # `merge_prefill` 判重，避免个别中转回显时叠成两遍。接回去的是**真正发出去的**
                # 那一份：Claude 原生会去掉预填末尾的空白，续写是接着去掉之后的文字写的。
                llm_response.response_content = merge_prefill(
                    llm_response.response_content,
                    prefill_text_as_sent(use_model_group.API_FORMAT, prefill.text),
                )
                prefill.state = "sent"
                note_capability_ok(use_model_group, PREFILL_CAPABILITY)
            if payload_has_image:
                # 带图请求成功 → 立刻作废可能存在的负判据，避免一次误判把模型永久钉成瞎子
                note_capability_ok(use_model_group)
            break
    else:
        # 全部尝试都失败时的整份 prompt 转储。同样受 `SAVE_PROMPTS_LOG` 约束——
        # 它写的是 prompt 正文（`messages` 全文，含图片 base64），与逐次尝试的错误转储
        # 是同一类数据，只是落在 `PROMPT_LOG_DIR` 而不是 `PROMPT_ERROR_LOG_DIR`。
        # 测试部署上 `logs/prompts/` 里 267 个文件全部由这一行产生，而开关是 `false`。
        # 失败本身不会被吞掉：下面那个异常照抛，逐次失败的原因也已经在 `logs/app/` 里
        if config.SAVE_PROMPTS_LOG:
            from nekro_agent.services.ssh_gateway.scrub import apply_pending, note_prompt_log

            err_log = Path(f"{PROMPT_LOG_DIR}/chat_err_log_{datetime.datetime.now().strftime('%Y%m%d_%H%M%S_%f')}.log")
            err_log.parent.mkdir(parents=True, exist_ok=True)
            err_log.write_text(
                apply_pending(
                    chat_key,
                    json.dumps([message.to_dict() for message in messages], indent=2, ensure_ascii=False),
                ),
                encoding="utf-8",
            )
            note_prompt_log(chat_key, err_log)
        raise AllLLMRequestsFailedError("所有 LLM 请求失败", kinds=failure_kinds, attempts=attempt_notes)

    # 最终成功但中途失败过（重试、换备用组、修复重发）：记一条「降级」。这类轮次用户看到的是
    # 「回得慢」，问起来时要答得出是哪几次、为什么；它只进自省工具。
    if attempt_notes:
        try:
            run_journal.record(chat_key, "degraded", attempts=attempt_notes)
        except Exception as note_error:  # noqa: BLE001
            logger.debug(f"[send_agent_request] {chat_key} | 记录降级失败（已忽略）: {type(note_error).__name__}")

    return llm_response, used_model_group, retry_errors
