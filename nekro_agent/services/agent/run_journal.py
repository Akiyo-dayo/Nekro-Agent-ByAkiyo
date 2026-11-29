"""回合失败自省：进程内、按频道、24 小时

## 为什么要有

上一轮失败了（全部 LLM 请求失败、上游拒答、模型没写代码、没有进展、迭代耗尽、兜底超时……），
用户什么都没收到。宿主其实**知道**出了什么事，但那份知识只落在日志里：模型读不到日志，
用户问「刚才怎么了」时也没有任何依据，只能由模型自己编一个理由。

所以这里在进程内记一份**脱敏后的结构化事实**：哪一步失败、几次尝试、各自归类、有没有发出去回执。
读的出口只有一个：内置插件 `run_self_check` 的 `get_recent_run_failures()` 工具，
用户问起时由模型主动来查。不做任何提示词注入。

## 边界（都是刻意的）

- **只记宿主自己产出的枚举与计数**。工具输出里总是给固定文案和数字；上游原文、模型组名字
  只在插件配置打开（或这个组属于租户自己）时才给，而且只出现在工具结果里。
  上游报错摘要（`AttemptNote.detail`）只存在记录里，要不要给模型看由插件配置决定。
- 写入之前统一走 `redact_upstream_text` -> `redact_text` -> `redact_sandbox_text` 三道脱敏，
  任何一道出问题就整条丢掉 detail，宁可少一条线索也不留一段没脱敏的原文。
- **只在进程内**：重启即失。为一个最长 24 小时的临时状态加表、加清理、加迁移不值；
  多进程部署下各进程各记各的，与 `services/affection/suppression.py` 同一个取舍。
- **按 chat_key 隔离**：没有跨频道的读接口，插件的工具也只认自己那一轮的 chat_key。

## 谁写、谁读

写：`run_agent.send_agent_request`（逐次尝试）、`run_agent` 的少带内容重发成功分支（降级）、
`message_service._run_chat_agent_task`（每条异常路径）。
读：内置插件 `run_self_check` 的 `get_recent_run_failures` 工具。
"""

from __future__ import annotations

import re
import time
from collections import Counter, deque
from dataclasses import dataclass, field
from typing import Deque, Dict, List, Optional, Sequence, Tuple

import httpx
import openai

from nekro_agent.services.agent.model_capability import (
    LLMFailureKind,
    _extract_status_code,
    classify_llm_failure,
)
from nekro_agent.services.agent.upstream_redaction import redact_upstream_text
from nekro_agent.services.sandbox.credential_guard import redact_sandbox_text
from nekro_agent.tools.redaction import redact_text

# 记录有效期。24 小时是「用户还记着刚才那次」的窗口，再长的失败对当前对话没有指导意义。
RETENTION_SECONDS = 24 * 3600

# 每个频道最多留几条。用户连发几条时，最近十条足够回答「刚才怎么了」。
_MAX_ENTRIES_PER_CHAT = 10

# 频道数上限：正常部署远到不了，这个上限只防异常配置把字典撑爆。
# 超出时扔掉最早记下的一半（有效期在读的时候才算得出来，写的时候判断不了谁过期）。
_MAX_CHATS = 4096

# detail 的长度上限。上游报错的第一句通常已经把状态码和原因说完了，
# 再长的那部分多半是整段 HTML 错误页，对回答「怎么了」没有帮助。
_DETAIL_LIMIT = 200

_RECENT_HEADER = "Recent run records in this chat (last 24 hours, host-recorded facts, kept in process memory only):"

_STAGE_LLM_FAILED = "llm_failed"
_STAGE_PROVIDER_REFUSAL = "provider_refusal"
_STAGE_NO_CODE = "no_code"
_STAGE_STALLED = "stalled"
_STAGE_UNFINISHED = "unfinished"
_STAGE_ROUND_TIMEOUT = "round_timeout"
_STAGE_CONCURRENCY_REJECTED = "concurrency_rejected"
_STAGE_UNDELIVERABLE = "undeliverable"
_STAGE_ERROR = "error"
_STAGE_DEGRADED = "degraded"

_STAGES = frozenset(
    {
        _STAGE_LLM_FAILED,
        _STAGE_PROVIDER_REFUSAL,
        _STAGE_NO_CODE,
        _STAGE_STALLED,
        _STAGE_UNFINISHED,
        _STAGE_ROUND_TIMEOUT,
        _STAGE_CONCURRENCY_REJECTED,
        _STAGE_UNDELIVERABLE,
        _STAGE_ERROR,
        _STAGE_DEGRADED,
    },
)

# 超时与连接类异常要先于状态码判：`openai.APITimeoutError` 是 `APIConnectionError` 的子类，
# 顺序反了所有超时都会被记成 connection。`httpx.TimeoutException` 也不带状态码。
_TIMEOUT_TYPES = (TimeoutError, httpx.TimeoutException, openai.APITimeoutError)
_CONNECTION_TYPES = (httpx.NetworkError, openai.APIConnectionError, ConnectionError)

# 额度 / 余额耗尽的原文线索。与「凭据被拒」一样是**确定性**失败：同一个 Key
# 换个时间原样重发，上游还是同一个拒绝，只有换 Key（或充值）才有用。
# 只收「明确说余额 / 额度用完」的说法。单独一个 billing 不算：Gemini 的每分钟 / 每日限流
# 与 OpenAI 的额度耗尽共用「please check your plan and billing details」这一句，
# 拿它当线索会把一次普通限流判成永久失败；OpenAI 真正的额度耗尽原文里本来就带 insufficient_quota。
_QUOTA_HINTS: Tuple[str, ...] = (
    "insufficient_quota",
    "insufficient balance",
    "insufficient_balance",
    "balance is not enough",
    "credit balance",
    "quota has been exhausted",
    "余额不足",
    "额度不足",
    "额度已用尽",
    "余额已用尽",
)

# 「按时间窗计」的限流词，在去掉空白、下划线与连字符之后的小写原文里找。必须**排除**它们：
# Gemini 那类「每分钟 / 每天请求数、token 数」的 429 只是被限流——配额按模型计、到点就恢复，
# 等一会儿或换个模型确实能成，属于可重试的限流而不是额度耗尽。不排除的话，一次普通限流会被判成
# 永久失败，白白跳过后面还能用的尝试。去掉分隔符再比，才能同时认出「per minute」「per_minute」
# 与配额名里的驼峰写法 `GenerateRequestsPerMinutePerProjectPerModel`；「please retry in」
# 「try again in」「retryDelay」是上游在告诉你多久之后能重试，`RESOURCE_EXHAUSTED` 是 Gemini
# 限流的状态名。误判的方向只会是「多重试一次」，不会把还能用的尝试跳掉。
_RATE_LIMIT_COMPACT_HINTS: Tuple[str, ...] = (
    "perminute",
    "persecond",
    "perday",
    "requestsper",
    "tokensper",
    "pleaseretryin",
    "tryagainin",
    "retrydelay",
    "resourceexhausted",
    "每分钟",
    "每秒",
    "每天",
    "每日",
)
# 缩写只在原文里按原样找（压掉分隔符之后容易和别的词粘出假命中）
_RATE_LIMIT_ABBREVIATIONS: Tuple[str, ...] = ("rpm", "tpm")
_COMPACT_SEPARATORS_RE = re.compile(r"[\s_\-]+")

# 400 里的「Key 无效」线索。Gemini 的 Key 无效 / 过期回的是 400 INVALID_ARGUMENT，
# 不是 401：只看状态码的话它会被当成普通的参数错误，用同一个 Key 原样重发到用完次数。
_INVALID_KEY_HINTS: Tuple[str, ...] = (
    "api_key_invalid",
    "api key not valid",
    "api_key_expired",
    "api key expired",
    "invalid x-api-key",
    "invalid api key",
)
# Gemini 错误 `details[].reason` 里表示 Key 无效的取值（`GeminiAPIError.reasons`）
_INVALID_KEY_REASONS = frozenset({"API_KEY_INVALID", "API_KEY_EXPIRED"})

# 这三类换个时间原样重发也不会好：凭据被拒、额度/余额耗尽、接口或模型不存在。
# 只有换 Key 或换模型才有用，所以 `send_agent_request` 会据此跳过后面注定同样失败的尝试。
PERMANENT_ATTEMPT_CATEGORIES = frozenset({"auth", "quota", "not_found"})

# 归类 -> 工具输出里给人看的说法。只描述下一步动作，不复述上游措辞。
_ATTEMPT_LABELS: Dict[str, str] = {
    "content_blocked": "content blocked by upstream policy",
    "vision_unsupported": "model rejected image input",
    "timeout": "timeout",
    "connection": "connection error",
    "rate_limited": "rate limited",
    "quota": "quota or balance exhausted",
    "auth": "authentication rejected",
    "not_found": "endpoint or model not found",
    "bad_request": "request rejected",
    "upstream_error": "upstream error",
    "empty_response": "empty response",
    "other": "request error",
}

# 这些归类的原因已经在状态码里，拼上去才说得清「为什么被拒」。
_STATUS_LABELS = frozenset({"rate_limited", "quota", "auth", "not_found", "bad_request", "upstream_error"})


@dataclass(frozen=True)
class AttemptNote:
    """一次 LLM 尝试的宿主结论

    Attributes:
        category: 归类，见 `_ATTEMPT_LABELS`。只描述下一步动作，不照抄上游措辞
        status: 从异常里读到的 HTTP 状态码（没有就是 None）
        model_group: 这次尝试用的模型组名（只在工具里按配置决定要不要显示）
        tenant_owned: 这个组是不是租户自己的（租户自己的组，租户本来就看得见报错）
        detail: 已脱敏的上游报错摘要，只在工具里按配置决定要不要显示
        is_fallback: 这次是不是用的备用模型组。不能拿前后两次的组名比出来：视觉修复与
            预填修复也会换组或重试同一组，比组名会把它们说成「切到了备用组」
    """

    category: str
    status: Optional[int] = None
    model_group: str = ""
    tenant_owned: bool = False
    detail: str = ""
    is_fallback: bool = False


@dataclass(frozen=True)
class RunNote:
    """一轮失败（或降级）的宿主记录

    Attributes:
        chat_key: 哪个频道。所有读接口都按它取，不跨频道
        stage: 失败发生在哪一步，见 `_STAGES`
        at: 记录时刻（epoch 秒）
        attempts: `llm_failed` 时逐次尝试的结论；其余阶段为空
        notice_sent: 有没有真的发出去一条用户回执；不适用时是 None
        extra: 该阶段的一点点补充（例如「2 attempts」、被拦原因、错误类型名），写入时已脱敏
    """

    chat_key: str
    stage: str
    at: float
    attempts: Tuple[AttemptNote, ...] = ()
    notice_sent: Optional[bool] = None
    extra: str = field(default="")


_notes: Dict[str, Deque[RunNote]] = {}


def _exception_text(exc: Exception) -> str:
    """异常原文转小写；取不到就当空串"""
    try:
        return str(exc).lower()
    except Exception:  # noqa: BLE001 - 判不出来就当没有线索，交给后面的状态码分支
        return ""


def _structured_strings(exc: Exception, name: str) -> Tuple[str, ...]:
    """异常上挂的结构化字段（如 `GeminiAPIError.quota_ids`）；没有或形状不对返回空元组"""
    value = getattr(exc, name, None)
    if not isinstance(value, (tuple, list)):
        return ()
    return tuple(item for item in value if isinstance(item, str))


def _looks_like_rate_limit_window(exc: Exception, text: str) -> bool:
    """原文或结构化配额名里有没有「按时间窗计」的限流信号"""
    if any(hint in text for hint in _RATE_LIMIT_ABBREVIATIONS):
        return True
    candidates = [text, *(quota_id.lower() for quota_id in _structured_strings(exc, "quota_ids"))]
    for candidate in candidates:
        compact = _COMPACT_SEPARATORS_RE.sub("", candidate)
        if any(hint in compact for hint in _RATE_LIMIT_COMPACT_HINTS):
            return True
    return False


def _looks_like_quota_exhausted(exc: Exception) -> bool:
    """异常原文是不是在说「额度 / 余额用完了」

    只对 400 / 403 / 429 调用。命中任一额度线索、且没有「按时间窗计」的限流信号才算。
    """
    text = _exception_text(exc)
    if not text or _looks_like_rate_limit_window(exc, text):
        return False
    return any(hint in text for hint in _QUOTA_HINTS)


def _looks_like_invalid_key(exc: Exception) -> bool:
    """400 是不是在说「Key 无效 / 过期」：先看结构化的 reason，再退回看原文"""
    if any(reason.upper() in _INVALID_KEY_REASONS for reason in _structured_strings(exc, "reasons")):
        return True
    text = _exception_text(exc)
    return any(hint in text for hint in _INVALID_KEY_HINTS)


def categorize_attempt(
    exc: Exception,
    *,
    request_has_image: bool = False,
    kind: Optional[LLMFailureKind] = None,
) -> Tuple[str, Optional[int]]:
    """把一次 LLM 尝试的异常归类，返回 (归类, HTTP 状态码)

    「内容拦截」与「能力不匹配」先判：它们是 `classify_llm_failure` 的结论，
    命中之后状态码只是补充。其余按状态码判——那才是运维与用户都听得懂的说法。
    额度（`quota`）要先于限流与凭据判：402 全是额度；400 / 403 / 429 的原文里带明确的余额 /
    额度线索、又没有「按时间窗计」那类限流信号的，同样是额度耗尽而不是限流或凭据问题
    （Anthropic 余额不足回的是 400）。400 里明确说 Key 无效 / 过期的算 `auth`
    （Gemini 的 Key 无效回的是 400 INVALID_ARGUMENT）。

    Args:
        exc: `gen_openai_chat_response` 抛出的异常
        request_has_image: 这次真正发出去的请求体里是否含图片（剥过图的恒为 False）
        kind: 调用方已经算过的归类。传进来就不重复判一次，也保证记录与回执同源
    """
    resolved = classify_llm_failure(exc, request_has_image=request_has_image) if kind is None else kind
    status = _extract_status_code(exc)
    if resolved is LLMFailureKind.CONTENT_BLOCKED:
        return "content_blocked", status
    if resolved is LLMFailureKind.VISION_UNSUPPORTED:
        return "vision_unsupported", status
    if isinstance(exc, _TIMEOUT_TYPES):
        return "timeout", status
    if isinstance(exc, _CONNECTION_TYPES):
        return "connection", status
    # 额度必须先于限流与凭据判：402 全是额度；400 / 403 / 429 里带明确额度线索的同样是永久失败。
    # 原文里同时带「按时间窗计」的限流信号时不算额度——那是限流，等一会儿或换个模型能成。
    if status == 402 or (status in (400, 403, 429) and _looks_like_quota_exhausted(exc)):
        return "quota", status
    if status == 429:
        return "rate_limited", status
    if status in (401, 403) or (status == 400 and _looks_like_invalid_key(exc)):
        return "auth", status
    if status == 404:
        return "not_found", status
    if status in (400, 413, 422):
        return "bad_request", status
    if status is not None and 500 <= status <= 599:
        return "upstream_error", status
    if resolved is LLMFailureKind.EMPTY_RESPONSE:
        return "empty_response", status
    return "other", status


def build_attempt_note(
    exc: Exception,
    *,
    request_has_image: bool = False,
    kind: Optional[LLMFailureKind] = None,
    category: Optional[str] = None,
    status: Optional[int] = None,
    model_group: str = "",
    tenant_owned: bool = False,
    detail: str = "",
    is_fallback: bool = False,
) -> AttemptNote:
    """把一次失败尝试压成记录（调用方已经在异常现场，分类必须吃原文）

    Args:
        category / status: 调用方已经算好的归类与状态码。传了 `category` 就直接用，
            不再调 `categorize_attempt`——记录与「跳过注定失败尝试」的决策必须同源。
            `status` 缺省表示这次没有状态码（超时、连接错误）。`category` 没传时
            行为与改造前完全一致（自己判一次）。
    """
    if category is not None:
        resolved_category, resolved_status = category, status
    else:
        resolved_category, resolved_status = categorize_attempt(exc, request_has_image=request_has_image, kind=kind)
    return AttemptNote(
        category=resolved_category,
        status=resolved_status,
        model_group=str(model_group or ""),
        tenant_owned=bool(tenant_owned),
        detail=_clean_detail(detail),
        is_fallback=bool(is_fallback),
    )


def record(
    chat_key: str,
    stage: str,
    *,
    attempts: Sequence[AttemptNote] = (),
    notice_sent: Optional[bool] = None,
    extra: str = "",
    now: Optional[float] = None,
) -> Optional[RunNote]:
    """记一条本轮失败（或降级）

    写入绝不影响调用方：这个函数自己吞掉所有异常并返回 None——它服务的是一条**已经失败**的
    路径，回执与清理比记录重要得多。

    Args:
        chat_key: 频道
        stage: 见 `_STAGES`；不认识的值按 `error` 记，免得将来漏改一处就整条丢失
        attempts: 逐次尝试的结论（只有 `llm_failed` 用得上）
        notice_sent: 有没有真的发出回执；不适用就留 None
        extra: 该阶段的补充说明，会走脱敏与长度裁剪
        now: 仅供测试注入
    """
    try:
        moment = time.time() if now is None else now
        normalized = stage if stage in _STAGES else _STAGE_ERROR
        note = RunNote(
            chat_key=str(chat_key),
            stage=normalized,
            at=moment,
            # 写入处再脱一次敏：调用方可能直接构造 `AttemptNote`（例如把异常现场的记录原样转交），
            # 而「落账之前一定过了脱敏链」是这里对外承诺过的事，不能只靠上游那一个构造函数。
            attempts=tuple(_cleaned_attempt(attempt) for attempt in attempts),
            notice_sent=notice_sent,
            extra=_clean_detail(extra),
        )
        if chat_key not in _notes and len(_notes) >= _MAX_CHATS:
            _drop_oldest_half_of_notes()
        bucket = _notes.get(chat_key)
        if bucket is None:
            bucket = deque(maxlen=_MAX_ENTRIES_PER_CHAT)
            _notes[chat_key] = bucket
        bucket.append(note)
        return note
    except Exception:  # noqa: BLE001 - 记录失败绝不能反过来打断已经失败的回合
        return None


def recent(chat_key: str, *, limit: int = 5, now: Optional[float] = None) -> List[RunNote]:
    """最近 24 小时的失败与降级记录，时间倒序（最新的在前）"""
    moment = time.time() if now is None else now
    clamped = max(1, min(int(limit), _MAX_ENTRIES_PER_CHAT))
    return list(reversed(_live_notes(chat_key, moment)))[:clamped]


def render_recent(chat_key: str, *, limit: int = 5, include_detail: bool = False, now: Optional[float] = None) -> str:
    """工具输出：最近 24 小时的失败与降级；空记录返回空串

    Args:
        chat_key: 频道
        limit: 最多几条（1..10）
        include_detail: 是否带上每次尝试的上游报错摘要与模型组名。摘要已脱敏，
            但它是上游写的文字，默认不交给模型——见插件配置 `SHOW_UPSTREAM_DETAIL`
    """
    notes = recent(chat_key, limit=limit, now=now)
    if not notes:
        return ""
    moment = time.time() if now is None else now
    lines = [_RECENT_HEADER]
    for note in notes:
        lines.extend(_tool_lines(note, now=moment, include_detail=include_detail))
    return "\n".join(lines)


def _note_line(note: RunNote, *, now: float) -> List[str]:
    """一条记录的第一行：时间 + 结论，必要时再跟一句「有没有告诉用户」

    只给结论与回执：`extra` 由 `_tool_lines` 在下一行补上，这一行不掺阶段补充。
    """
    lines = [f"- {_clock(note.at)} ({_ago(note.at, now)}): {_stage_sentence(note)}"]
    notice = _notice_sentence(note)
    if notice:
        lines.append(notice)
    return lines


def _tool_lines(note: RunNote, *, now: float, include_detail: bool) -> List[str]:
    """工具输出里的一条记录：先是一行结论，再是 `extra`，最后是逐次尝试

    逐次尝试的**归类与状态码**总是给：它们是宿主自己算出来的。上游原文与模型组名则按
    `include_detail` 或「这个组属于租户自己」放行，见 `_attempt_lines`。
    """
    lines = _note_line(note, now=now)
    if note.extra:
        # 降级那条的 extra 是「为什么重发」，标成 note 会让人以为是一句诊断
        label = "reason" if note.stage == _STAGE_DEGRADED else "note"
        lines.append(f"    {label}: {note.extra}")
    if note.attempts:
        lines.extend(_attempt_lines(note, include_detail=include_detail))
    return lines


def _stage_sentence(note: RunNote) -> str:
    """失败发生在哪一步，说成一句人话

    只使用宿主自己产出的判据（次数、枚举、状态码），不复述任何上游或沙盒里的文字。
    """
    if note.stage == _STAGE_LLM_FAILED:
        return _llm_failed_sentence(note)
    if note.stage == _STAGE_PROVIDER_REFUSAL:
        return "The upstream provider refused the request, and the run was stopped without retrying."
    if note.stage == _STAGE_NO_CODE:
        return "The model replied without any executable code, so the run was stopped early."
    if note.stage == _STAGE_STALLED:
        return "The same error repeated on every iteration, so the run was stopped early."
    if note.stage == _STAGE_UNFINISHED:
        return "The run used up all iterations without finishing."
    if note.stage == _STAGE_ROUND_TIMEOUT:
        return "The run exceeded the host's overall time limit and was stopped."
    if note.stage == _STAGE_CONCURRENCY_REJECTED:
        return "The instance was too busy and this message was skipped."
    if note.stage == _STAGE_UNDELIVERABLE:
        return "This chat could not be reached, so the run stopped."
    if note.stage == _STAGE_DEGRADED:
        if note.attempts:
            return _retried_sentence(note)
        return "The first request was blocked upstream and was resent with less context, which then worked."
    return "The run failed with an internal error."


def _llm_failed_sentence(note: RunNote) -> str:
    attempts = len(note.attempts)
    head = f"LLM request failed after {attempts} attempt" + ("" if attempts == 1 else "s")
    breakdown = _attempt_breakdown(note.attempts)
    fallback = any(attempt.is_fallback for attempt in note.attempts)
    if breakdown:
        head += f" ({breakdown}"
        if fallback:
            head += "; last attempt used the fallback model group"
        head += ")"
    elif fallback:
        head += " (last attempt used the fallback model group)"
    return head + "."


def _retried_sentence(note: RunNote) -> str:
    """降级的另一种：前几次请求失败、后面重试或换备用组成功了（回复慢的常见原因）"""
    failed = len(note.attempts)
    sentence = f"The reply succeeded after {failed} failed attempt" + ("" if failed == 1 else "s")
    details = [_attempt_breakdown(note.attempts)]
    if any(attempt.is_fallback for attempt in note.attempts):
        details.append("a fallback model group was involved")
    joined = "; ".join(part for part in details if part)
    return sentence + (f" ({joined})." if joined else ".")


def _attempt_breakdown(attempts: Sequence[AttemptNote]) -> str:
    """`2x rate limited HTTP 429, 1x timeout` —— 按首次出现的顺序，不按字典序"""
    counts: Counter[str] = Counter(note.category for note in attempts)
    labels: Dict[str, str] = {}
    for attempt in attempts:
        labels.setdefault(attempt.category, _label_with_status(attempt))
    return ", ".join(f"{counts[category]}x {labels[category]}" for category in labels)


def _label_with_status(attempt: AttemptNote) -> str:
    label = _ATTEMPT_LABELS.get(attempt.category, _ATTEMPT_LABELS["other"])
    if attempt.category in _STATUS_LABELS and attempt.status is not None:
        return f"{label} HTTP {attempt.status}"
    return label


def _notice_sentence(note: RunNote) -> str:
    if note.notice_sent is None:
        return ""
    return "A failure notice was sent to the chat." if note.notice_sent else "No failure notice was sent to the chat."


def _attempt_lines(note: RunNote, *, include_detail: bool) -> List[str]:
    lines: List[str] = []
    for index, attempt in enumerate(note.attempts, start=1):
        parts = [f"  attempt {index}: {_ATTEMPT_LABELS.get(attempt.category, _ATTEMPT_LABELS['other'])}"]
        if attempt.status is not None:
            parts.append(f"HTTP {attempt.status}")
        # 租户自己的模型组，报错本来就是租户自己的上游回的：这段文字对它不算额外泄露，
        # 而少了它就没法排查自己那把 Key 的问题。平台方的组则一律受开关约束。
        if attempt.model_group and (include_detail or attempt.tenant_owned):
            parts.append(f"model group: {attempt.model_group}")
        lines.append(" | ".join(parts))
        if attempt.detail and (include_detail or attempt.tenant_owned):
            lines.append(f"    detail: {attempt.detail}")
    return lines


def _cleaned_attempt(attempt: AttemptNote) -> AttemptNote:
    """写入处再脱一次敏：调用方直接构造 `AttemptNote` 时也不能把未脱敏的原文带进账本"""
    if not attempt.detail:
        return attempt
    cleaned = _clean_detail(attempt.detail)
    if cleaned == attempt.detail:
        return attempt
    return AttemptNote(
        category=attempt.category,
        status=attempt.status,
        model_group=attempt.model_group,
        tenant_owned=attempt.tenant_owned,
        detail=cleaned,
        is_fallback=attempt.is_fallback,
    )


def _clean_detail(text: str) -> str:
    """压成一行、裁剪长度，并按三道脱敏链清一遍；任何一道出问题就整条丢掉"""
    compact = " ".join(str(text or "").split())
    if not compact:
        return ""
    try:
        cleaned = redact_upstream_text(compact)
        cleaned = redact_text(cleaned)
        cleaned = redact_sandbox_text(cleaned)
    except Exception:  # noqa: BLE001 - 宁可没有 detail，也不能留一段没脱敏的原文
        return ""
    if len(cleaned) > _DETAIL_LIMIT:
        cleaned = cleaned[: _DETAIL_LIMIT - 1] + "…"
    return cleaned


def _live_notes(chat_key: str, now: float) -> List[RunNote]:
    bucket = _notes.get(chat_key)
    if not bucket:
        return []
    live = [note for note in bucket if now - note.at < RETENTION_SECONDS]
    if len(live) != len(bucket):
        if live:
            _notes[chat_key] = deque(live, maxlen=_MAX_ENTRIES_PER_CHAT)
        else:
            _notes.pop(chat_key, None)
    return live


def _clock(at: float) -> str:
    return time.strftime("%H:%M", time.localtime(at))


def _ago(at: float, now: float) -> str:
    seconds = max(0.0, now - at)
    if seconds < 60:
        return "just now"
    if seconds < 3600:
        return f"about {int(seconds // 60)} min ago"
    return f"about {int(seconds // 3600)} h ago"


def _drop_oldest_half_of_notes() -> None:
    ordered = sorted(_notes.items(), key=lambda item: item[1][-1].at if item[1] else 0.0)
    for chat_key, _ in ordered[: max(1, len(ordered) // 2)]:
        _notes.pop(chat_key, None)


def _reset() -> None:
    """清空全部进程内状态，仅供测试使用"""
    _notes.clear()


__all__ = [
    "PERMANENT_ATTEMPT_CATEGORIES",
    "RETENTION_SECONDS",
    "AttemptNote",
    "RunNote",
    "build_attempt_note",
    "categorize_attempt",
    "recent",
    "record",
    "render_recent",
]
