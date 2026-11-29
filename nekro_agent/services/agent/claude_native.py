"""Claude 原生 Messages 接口适配

模型组上的「接口格式」选 Claude 原生时，聊天请求不再走 OpenAI 兼容层，而是直接调用
`{root}/messages`。这一层只负责：

- 把接口地址归一到「版本号为止」的根，拼出消息与模型列表端点；Key 只放请求头，绝不进 URL；
- 把 `to_dict()` 之后的 OpenAI 形态消息转成 Anthropic 的 `system` / `messages` 块列表；
- 组装请求体（`max_tokens` 必填、system 打缓存断点、额外参数顶层合并）；
- 解析响应与 SSE 事件、把错误翻译成带状态码的 `ClaudeAPIError`。

网络客户端一律由 `openai.py` 的 `_get_http_client` / `_create_http_client` 提供：这里不建
`httpx.AsyncClient`。租户建的组出站必须走那套固定解析、逐条校验的客户端，官方 SDK 自己建连接，
绕不过这道校验，因此这里直接发 `httpx` 请求、不引入 SDK。
"""

from __future__ import annotations

import base64
import binascii
import copy
import json
import math
import re
from typing import Any, AsyncGenerator, Dict, List, NamedTuple, Optional, Tuple, Union
from urllib.parse import urlsplit, urlunsplit

import httpx

from nekro_agent.core.logger import get_sub_logger

logger = get_sub_logger("claude_native")

# Anthropic 的 `max_tokens` 是必填项；模型组上没填时用这个默认值
DEFAULT_MAX_TOKENS = 16000

# 输出上限低于 `DEFAULT_MAX_TOKENS` 的老模型：超过上限上游直接 400（`max_tokens: 16000 > 8192`），
# 主聊天链路又不传 `max_tokens`，所以按模型名给一个保守默认值。按顺序匹配，先中先用；
# 3.5 系列 8192，3 系列（haiku / opus / sonnet）4096。3.7 与 4.x 的上限都在 32k 以上，仍用默认值。
# 匹配的是小写模型名里的子串，带厂商前缀（`anthropic.` / `anthropic/`）或点号写法（`claude-3.5-…`）也认得出。
# 额外参数里写了 `max_tokens` 时以它为准（顶层合并会覆盖这里的值）。
_LEGACY_MAX_TOKENS: Tuple[Tuple["re.Pattern[str]", int], ...] = (
    (re.compile(r"claude-3[-.]5(?![0-9])"), 8192),
    (re.compile(r"claude-3-(?:haiku|opus|sonnet)"), 4096),
)

# Messages 接口认的四种 base64 图片类型
_CLAUDE_IMAGE_TYPES = frozenset({"image/jpeg", "image/png", "image/gif", "image/webp"})

# Messages 接口的版本头；官方要求每个请求都带
ANTHROPIC_VERSION = "2023-06-01"

# `data:<mime>;base64,<data>`：内联图片
_DATA_URL_RE = re.compile(r"data:(?P<mime>[^;]+);base64,(?P<data>.+)", re.DOTALL)

# 请求头取值里 Key 只会是可见 ASCII；别的字符一律当填错
_HEADER_SAFE_KEY_RE = re.compile(r"[\x21-\x7e]+")

# 这四个键由本模块按模型组配置生成，额外参数里出现时一律丢弃
_MANAGED_BODY_KEYS = ("model", "messages", "system", "stream")


def claude_api_root(base_url: Optional[str]) -> str:
    """把模型组上的接口地址归一成 Anthropic API 根

    去掉末尾斜杠；末尾是 `/messages` 就去掉；末尾不是 `/v1` 就补 `/v1`。
    空地址、非 http(s)、带查询串或片段的地址一律拒绝：查询串正是把 `?key=` 写进地址的形态，
    而地址里的 Key 会随请求 URL 一起进日志。错误文案不带地址本身。
    """
    raw = (base_url or "").strip().rstrip("/")
    if not raw:
        raise ValueError("Claude 原生接口地址不能为空")
    parts = urlsplit(raw)
    if parts.scheme not in ("http", "https"):
        raise ValueError("Claude 原生接口地址必须以 http:// 或 https:// 开头")
    if not parts.netloc:
        raise ValueError("Claude 原生接口地址缺少主机名")
    if parts.query or parts.fragment:
        raise ValueError("Claude 原生接口地址不能带查询参数或片段")

    path = parts.path.rstrip("/")
    if path.endswith("/messages"):
        path = path[: -len("/messages")].rstrip("/")
    if not path.endswith("/v1"):
        path = f"{path}/v1"
    return urlunsplit((parts.scheme, parts.netloc, path, "", ""))


def claude_messages_endpoint(base_url: Optional[str]) -> str:
    """消息接口：`{root}/messages`"""
    return f"{claude_api_root(base_url)}/messages"


def claude_models_endpoint(base_url: Optional[str]) -> str:
    """模型列表接口：`{root}/models`"""
    return f"{claude_api_root(base_url)}/models"


def claude_headers(api_key: Optional[str]) -> Dict[str, str]:
    """原生请求头：非空 Key 同时发 `x-api-key` 与 `authorization: Bearer`

    官方只认前者，但不少中转站只认后者，两边都发才能都接通。
    Key 中间夹着换行、空格或控制字符（几个 Key 换行粘进一格是常见的粘法）时直接拒绝，错误里不带取值：
    交给 HTTP 库的话，它抛的异常文本里是转义过的整串 Key，按字面值脱敏对不上，
    就会原样进日志和租户看得到的错误摘要。
    """
    headers = {
        "content-type": "application/json",
        "anthropic-version": ANTHROPIC_VERSION,
    }
    key = (api_key or "").strip()
    if key:
        if not _HEADER_SAFE_KEY_RE.fullmatch(key):
            raise ValueError(
                "模型组的 API Key 含有换行、空格或控制字符，放不进请求头；请检查这个组的 Key（一格只填一个）"
            )
        headers["x-api-key"] = key
        headers["authorization"] = f"Bearer {key}"
    return headers


def _text_segments(content: Any) -> List[str]:
    """取一条消息里的全部文本片段（原样，不 strip、不合并空白）"""
    if isinstance(content, str):
        return [content] if content else []
    if not isinstance(content, list):
        return []
    texts: List[str] = []
    for segment in content:
        if not isinstance(segment, dict) or segment.get("type") != "text":
            continue
        text = segment.get("text")
        if isinstance(text, str) and text:
            texts.append(text)
    return texts


def _system_text(content: Any) -> str:
    """一条 system 消息的正文：段内直接接上（与 Gemini 原生一致），消息之间才补分隔符"""
    return "".join(_text_segments(content))


def _image_url(segment: Dict[str, Any]) -> str:
    image = segment.get("image_url")
    if isinstance(image, dict):
        url = image.get("url")
        return url if isinstance(url, str) else ""
    if isinstance(image, str):
        return image
    return ""


def _sniff_image_type(data: str) -> str:
    """按 base64 解码后的文件头认图片类型；认不出返回空串

    只解开头 32 个字符（24 字节）就够认四种魔数，不用解整张图。
    """
    head = re.sub(r"\s+", "", data[:64])[:32]
    head = head[: len(head) - len(head) % 4]
    if not head:
        return ""
    try:
        raw = base64.b64decode(head, validate=False)
    except (binascii.Error, ValueError):
        return ""
    if raw.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if raw.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if raw.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":
        return "image/webp"
    return ""


def _claude_media_type(declared: str, data: str) -> str:
    """Claude 原生要发的 `media_type`；这张图不该发时返回空串

    Messages 接口会核对 base64 的真实格式，声明的类型对不上就整轮 400。而 data URL 上的类型
    不一定是真的：`ContentSegment.image_content_from_path` 为了兼容 OpenAI 兼容层，会把 GIF
    标成 `image/png`、字节不动（QQ 的动图表情大多是 GIF）。所以以文件头为准：

    - 认得出是四种之一 -> 用认出来的类型；
    - 认不出、但声明的是四种之一 -> 照声明发（无从判断，交给上游）；
    - 认不出、声明的也不在四种里（bmp / heic / 视频等）-> 不发。
    """
    sniffed = _sniff_image_type(data)
    if sniffed:
        return sniffed
    normalized = declared.strip().lower()
    return normalized if normalized in _CLAUDE_IMAGE_TYPES else ""


def _content_blocks(content: Any) -> Tuple[List[Dict[str, Any]], int]:
    """把一条消息的 content 转成 Anthropic 内容块；返回 (块列表, 跳过的块数)"""
    if isinstance(content, str):
        return ([{"type": "text", "text": content}] if content else []), 0
    if not isinstance(content, list):
        return [], 0

    blocks: List[Dict[str, Any]] = []
    skipped = 0
    for segment in content:
        if not isinstance(segment, dict):
            skipped += 1
            continue
        segment_type = segment.get("type")
        if segment_type == "text":
            text = segment.get("text")
            if isinstance(text, str) and text:
                blocks.append({"type": "text", "text": text})
            else:
                skipped += 1
            continue
        if segment_type != "image_url":
            skipped += 1
            continue

        url = _image_url(segment)
        if not url:
            skipped += 1
            continue
        if url.startswith("http://") or url.startswith("https://"):
            # Messages 接口支持直接给公网图片地址，不需要下载转码
            blocks.append({"type": "image", "source": {"type": "url", "url": url}})
            continue
        match = _DATA_URL_RE.fullmatch(url)
        if match is None:
            skipped += 1
            continue
        declared = match.group("mime").strip()
        data = match.group("data")
        if not declared or not data:
            skipped += 1
            continue
        media_type = _claude_media_type(declared, data)
        if not media_type:
            # 不在接口认的四种里：原样发出去只会让整轮 400
            skipped += 1
            continue
        blocks.append({"type": "image", "source": {"type": "base64", "media_type": media_type, "data": data}})
    return blocks, skipped


def prefill_text_as_sent(api_format: Optional[str], text: str) -> str:
    """预填在这个接口格式下真正发出去的文字

    Claude 原生去掉末尾空白（见 `_strip_final_assistant_whitespace`），其余格式原样。
    把续写接回预填时要用这一份：上游是接着它写的，接原文会多出或判不中那段空白。
    """
    if (api_format or "").strip().lower() == "anthropic":
        return text.rstrip()
    return text


def _strip_final_assistant_whitespace(converted: List[Dict[str, Any]]) -> None:
    """最后一条是 assistant（预填）时去掉它末尾的空白，**原地**修改

    Messages 接口不接受以空白结尾的最后一条 assistant（`final assistant content cannot end with
    trailing whitespace`，400）。酒馆预设与手写预填常以换行结尾（`<thinking>\\n`），原样发出去
    就是一次 400，现有的预填修复还会把这个组记成「不支持预填」——管理员看到的是预填一直不生效、
    找不到原因。所以只在这里、只对最后一条 assistant 的末尾文本动手；去空之后没有字了就去掉
    这个块，块都没了就去掉整条（空 assistant 同样会 400）。末尾是图片块时不用管。
    """
    if not converted or converted[-1].get("role") != "assistant":
        return
    blocks = converted[-1]["content"]
    while blocks and blocks[-1].get("type") == "text":
        stripped = blocks[-1]["text"].rstrip()
        if stripped:
            blocks[-1] = {**blocks[-1], "text": stripped}
            break
        blocks.pop()
    if not blocks:
        converted.pop()


def claude_messages(messages: List[Dict[str, Any]]) -> Tuple[Optional[str], List[Dict[str, Any]]]:
    """把 OpenAI 形态消息转成 (system 文本, messages)

    - 开头连续的 system 合成一条 system 正文；之后再出现的 system 按 user 发；
    - assistant -> assistant，user / tool / 后续 system -> user；
    - 相邻同角色合并：前后两个文本块之间补 `"\\n\\n"`，其他块直接接上；
    - 文本一个字节都不改：不可信块的包裹与一次性令牌标签都要原样到上游；唯一的例外是
      最后一条 assistant 末尾的空白（接口不接受，见 `_strip_final_assistant_whitespace`）；
    - 第一条不是 user 时补一条 `（对话开始）`：Messages 接口要求首条是 user。

    末尾的 assistant 消息作为最后一条发出，这就是 Anthropic 的预填；DeepSeek 的 `prefix`
    等额外键一律不带。较新的 Claude 模型不接受预填会回 400，现有「预填被拒 → 标记不支持 →
    去掉预填重发」那套靠异常上的 `status_code` 接住，这里不用特殊处理。
    """
    system_texts: List[str] = []
    converted: List[Dict[str, Any]] = []
    skipped = 0
    seen_non_system = False

    for message in messages or []:
        if not isinstance(message, dict):
            continue
        role = message.get("role")
        content = message.get("content")

        if role == "system" and not seen_non_system:
            text = _system_text(content)
            if text:
                system_texts.append(text)
            continue
        seen_non_system = True

        blocks, skipped_count = _content_blocks(content)
        skipped += skipped_count
        if not blocks:
            continue

        claude_role = "assistant" if role == "assistant" else "user"
        if converted and converted[-1]["role"] == claude_role:
            previous_blocks = converted[-1]["content"]
            next_blocks = blocks
            if (
                previous_blocks
                and next_blocks
                and previous_blocks[-1].get("type") == "text"
                and next_blocks[0].get("type") == "text"
            ):
                previous_blocks[-1] = {
                    "type": "text",
                    "text": previous_blocks[-1]["text"] + "\n\n" + next_blocks[0]["text"],
                }
                next_blocks = next_blocks[1:]
            previous_blocks.extend(next_blocks)
        else:
            converted.append({"role": claude_role, "content": blocks})

    if skipped:
        logger.debug(f"Claude 原生请求跳过了 {skipped} 个无法转换的内容块")

    _strip_final_assistant_whitespace(converted)

    system = "\n\n".join(system_texts)
    if not converted and system:
        # 只有系统提示时降级成唯一一条 user：Messages 接口不接受空 messages
        converted = [{"role": "user", "content": [{"type": "text", "text": system}]}]
        system = ""

    if converted and converted[0]["role"] != "user":
        converted.insert(0, {"role": "user", "content": [{"type": "text", "text": "（对话开始）"}]})

    return (system or None), converted


def _parse_extra_body(extra_body: Optional[Union[Dict[str, Any], str]]) -> Dict[str, Any]:
    """额外参数：dict 直接深拷贝，JSON 字符串按 `openai.parse_extra_body` 的规则解析"""
    if isinstance(extra_body, dict):
        return copy.deepcopy(extra_body)
    if isinstance(extra_body, str):
        from .openai import parse_extra_body

        parsed = parse_extra_body(extra_body, source_hint="Claude 原生请求体")
        return copy.deepcopy(parsed) if isinstance(parsed, dict) else {}
    return {}


def default_max_tokens(model: Optional[str]) -> int:
    """调用方没给 `max_tokens` 时的默认值：老模型按输出上限取，其余用 `DEFAULT_MAX_TOKENS`"""
    name = (model or "").strip().lower()
    for pattern, limit in _LEGACY_MAX_TOKENS:
        if pattern.search(name):
            return limit
    return DEFAULT_MAX_TOKENS


def claude_request_body(
    messages: List[Dict[str, Any]],
    *,
    model: str,
    max_tokens: Optional[int],
    stop_words: Optional[List[str]],
    extra_body: Optional[Union[Dict[str, Any], str]],
    stream: bool,
) -> Dict[str, Any]:
    """组装 Messages 请求体

    - `max_tokens` 缺失或非正数时按模型名取默认值（`default_max_tokens`，Anthropic 必填）；
    - system 发成块列表并打一个缓存断点：配合「提示词稳定前缀顺序」开关，连续几轮的前缀就完全一致，
      上游能命中它自己的前缀缓存；前缀不够长时上游只是静默不缓存，不会报错；
    - `stop_words` 映射成 `stop_sequences`；
    - 温度、top_p、top_k、presence / frequency penalty **一律不发**（函数签名里也不收）：当前的
      Claude 模型收到采样参数会直接 400，确实要用的人可以写进「额外参数」；
    - 额外参数顶层合并，用来放 `thinking`、`output_config`、`metadata`、`temperature` 这类原生键；
      `model` / `messages` / `system` / `stream` 由本模块管理，额外参数里出现时丢掉并 WARNING 一次。
      `response_format` 也丢掉（Anthropic 没有这个参数），只留一条 debug。
    """
    system, converted = claude_messages(messages)

    effective_max_tokens = (
        max_tokens
        if isinstance(max_tokens, int) and not isinstance(max_tokens, bool) and max_tokens > 0
        else default_max_tokens(model)
    )
    body: Dict[str, Any] = {
        "model": model,
        "messages": converted,
        "max_tokens": effective_max_tokens,
        "stream": stream,
    }
    if system:
        body["system"] = [{"type": "text", "text": system, "cache_control": {"type": "ephemeral"}}]
    if stop_words:
        body["stop_sequences"] = list(stop_words)

    extra = _parse_extra_body(extra_body)
    managed = [key for key in _MANAGED_BODY_KEYS if key in extra]
    if managed:
        logger.warning(f"Claude 原生请求体丢弃由模型组管理的键: {', '.join(managed)}")
    for key in managed:
        extra.pop(key)
    if "response_format" in extra:
        logger.debug("Claude 原生请求体丢弃 response_format（Anthropic 没有这个参数）")
        extra.pop("response_format")
    body.update(extra)
    return body


def _count(value: Any) -> int:
    """非整数 / 负数 / bool 一律当 0"""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return 0
    if isinstance(value, float):
        if not math.isfinite(value) or not value.is_integer():
            return 0
    number = int(value)
    return number if number > 0 else 0


class ClaudeUsage(NamedTuple):
    """一份 usage 映射后的四项计数；缺的项按 0 记"""

    token_input: int
    token_input_cached: int
    token_output: int
    token_total: int


def claude_usage(usage: Any) -> ClaudeUsage:
    """`usage` 映射成四项计数

    Anthropic 的 `input_tokens` **不含**缓存部分，缓存命中与写入分别记在
    `cache_read_input_tokens` / `cache_creation_input_tokens` 里，所以输入总数要把三项加起来；
    `cached` 只取读取部分（写入缓存的那部分不是命中）。总数按输入 + 输出算。
    """
    if not isinstance(usage, dict):
        return ClaudeUsage(0, 0, 0, 0)
    cached = _count(usage.get("cache_read_input_tokens"))
    token_input = _count(usage.get("input_tokens")) + _count(usage.get("cache_creation_input_tokens")) + cached
    token_output = _count(usage.get("output_tokens"))
    return ClaudeUsage(token_input, cached, token_output, token_input + token_output)


def claude_text_and_thought(payload: Dict[str, Any]) -> Tuple[str, str]:
    """从 `content` 里取 (正文, 思考)：`text` 块拼正文，`thinking` 块拼思考，其他块忽略"""
    content = payload.get("content")
    if not isinstance(content, list):
        return "", ""
    text_chunks: List[str] = []
    thought_chunks: List[str] = []
    for block in content:
        if not isinstance(block, dict):
            continue
        block_type = block.get("type")
        if block_type == "text":
            text = block.get("text")
            if isinstance(text, str):
                text_chunks.append(text)
        elif block_type == "thinking":
            thinking = block.get("thinking")
            if isinstance(thinking, str):
                thought_chunks.append(thinking)
    return "".join(text_chunks), "".join(thought_chunks)


def claude_finish_reason(stop_reason: Any) -> str:
    """`stop_reason` 归一化：被拦/截断/工具调用都翻成现有判据认得的取值

    `end_turn` / `stop_sequence` / `pause_turn` / `tool_use` 与 OpenAI 的 `stop` 同义；
    `max_tokens` 在 OpenAI 兼容层写作 `length`，两条格式的收尾原因必须可比较，否则
    「被截断」在一条分支上永远匹配不到现有判据；`refusal` 原样保留，它是被拦的判据。
    """
    normalized = stop_reason.strip().lower() if isinstance(stop_reason, str) else ""
    if normalized in ("end_turn", "stop_sequence", "pause_turn", "tool_use"):
        return "stop"
    if normalized == "max_tokens":
        return "length"
    return normalized


class ClaudeAPIError(Exception):
    """Claude 原生上游错误

    `status_code` 是 HTTP 状态码（事件里取不到时为 None）；上级
    `model_capability._extract_status_code` 会读这个属性，视觉能力、预填被拒的分类因此照常生效。
    `str()` 里不含请求地址——地址与 Key 都不应该出现在任何异常文案里。
    """

    def __init__(self, status_code: Optional[int], message: str, *, status_label: str = "") -> None:
        self.status_code = status_code
        self.message = (message or "")[:2000]
        self.status_label = status_label or ""
        super().__init__(self._compose())

    def _compose(self) -> str:
        head = f"Claude API error {self.status_code}" if self.status_code is not None else "Claude API error"
        if self.status_label:
            head += f" ({self.status_label})"
        return f"{head}: {self.message}"


def _error_status(error: Dict[str, Any]) -> Optional[int]:
    """事件里的状态码：`code` / `status` 是整数时才认，取不到回 None"""
    for name in ("code", "status"):
        value = error.get(name)
        if isinstance(value, int) and not isinstance(value, bool):
            return value
    return None


async def _read_response_body(response: httpx.Response, limit: int = 65536) -> bytes:
    """读错误响应体；流式响应最多读 64 KiB"""
    try:
        content = response.content
    except httpx.ResponseNotRead:
        content = None
    if content:
        return content[:limit]

    chunks = bytearray()
    async for chunk in response.aiter_bytes():
        remaining = limit - len(chunks)
        if remaining <= 0:
            break
        chunks.extend(chunk[:remaining])
    return bytes(chunks)


async def raise_claude_http_error(response: httpx.Response) -> None:
    """非 2xx：优先取 JSON 里的 `error.message` / `error.type`，否则回正文前 2000 字

    **不用 `response.raise_for_status()`**：httpx 的异常文案会带上请求 URL，
    而地址可能带租户参数、也可能被上游回显到正文里。529（overloaded）照常带状态码抛出，
    要不要重试交给现有业务层判断。
    """
    body = await _read_response_body(response)
    text = body.decode("utf-8", errors="replace")
    message = ""
    label = ""
    try:
        payload = json.loads(text)
    except Exception:  # noqa: BLE001 - 非 JSON 的错误体按纯文本处理
        payload = None
    if isinstance(payload, dict):
        error = payload.get("error")
        if isinstance(error, dict):
            raw_message = error.get("message")
            if isinstance(raw_message, str):
                message = raw_message
            raw_type = error.get("type")
            if isinstance(raw_type, str):
                label = raw_type
    if not message:
        message = text
    if not message:
        message = f"HTTP {response.status_code}"
    raise ClaudeAPIError(response.status_code, message, status_label=label)


def raise_claude_event_error(event: Dict[str, Any]) -> None:
    """SSE 事件里带 `error` 对象时按同样的规则抛错：`error.type` 进 `status_label`"""
    error = event.get("error")
    if not isinstance(error, dict):
        return
    raw_message = error.get("message")
    message = raw_message if isinstance(raw_message, str) else ""
    raw_type = error.get("type")
    label = raw_type if isinstance(raw_type, str) else ""
    raise ClaudeAPIError(_error_status(error), message, status_label=label)


async def iter_claude_sse_events(response: httpx.Response) -> AsyncGenerator[Dict[str, Any], None]:
    """逐行读 SSE：`event:` 行记事件名，`data:` 行解析成对象；坏行跳过

    事件体里通常自带 `type`；不带时用 `event:` 行的名字补上，后面的分发只看对象里的 `type`。
    `[DONE]` 与空行跳过。
    """
    event_name = ""
    async for line in response.aiter_lines():
        if not line.strip():
            event_name = ""
            continue
        if line.startswith("event:"):
            event_name = line[len("event:") :].strip()
            continue
        if not line.startswith("data:"):
            continue
        data = line[len("data:") :]
        if data.startswith(" "):
            data = data[1:]
        if data.strip() == "[DONE]":
            event_name = ""
            continue
        try:
            event = json.loads(data)
        except Exception as exc:  # noqa: BLE001 - 单行坏掉不影响后面的增量
            logger.debug(f"Claude 流式响应里有一行无法解析，已跳过: {exc}")
            event_name = ""
            continue
        if isinstance(event, dict):
            if event_name and "type" not in event:
                event = {**event, "type": event_name}
            event_name = ""
            yield event
        else:
            event_name = ""


class ClaudeStreamAccumulator:
    """流式事件的累加器：文本增量原样给出，用量与收尾原因逐项覆盖

    `message_start` 带输入三项，`message_delta` 带 `stop_reason` 与输出 token 数；
    两者之间只覆盖自己真的带了的项，没带的保留前面读到的值。

    `message_delta` 里的 usage 是**累计值**，也可能带输入三项：服务端工具会让输入数在流里变大，
    把别家上游转成 Messages 格式的中转站常在 `message_start` 里先报 0、到 `message_delta` 才给真实数。
    所以输入三项按分量分别记，`message_delta` 带了哪项就覆盖哪项再重算。`message_delta` 里报 0
    的输入项当作「没报」：累计值不会比开头还少，0 只可能是中转站没统计，覆盖上去只会把账记少。
    """

    def __init__(self) -> None:
        self.token_input = 0
        self.token_input_cached = 0
        self.token_output = 0
        self.token_total = 0
        self.finish_reason = ""
        # 输入三项的原始分量：重算总数时要分别保留没被覆盖的那几项
        self._input_uncached = 0
        self._input_cache_creation = 0
        self._input_cache_read = 0

    def _recompute_input(self) -> None:
        self.token_input_cached = self._input_cache_read
        self.token_input = self._input_uncached + self._input_cache_creation + self._input_cache_read
        self.token_total = self.token_input + self.token_output

    def update(self, event: Dict[str, Any]) -> Tuple[str, str]:
        """吃一个事件，返回 (正文增量, 思考增量)；`error` 事件直接抛 `ClaudeAPIError`"""
        event_type = event.get("type") if isinstance(event, dict) else None
        if event_type == "error":
            raise_claude_event_error(event)

        if event_type == "message_start":
            message = event.get("message")
            usage = message.get("usage") if isinstance(message, dict) else None
            if isinstance(usage, dict):
                self._input_uncached = _count(usage.get("input_tokens"))
                self._input_cache_creation = _count(usage.get("cache_creation_input_tokens"))
                self._input_cache_read = _count(usage.get("cache_read_input_tokens"))
                self._recompute_input()
            return "", ""

        if event_type == "content_block_delta":
            delta = event.get("delta")
            if not isinstance(delta, dict):
                return "", ""
            if delta.get("type") == "text_delta":
                piece = delta.get("text")
                if isinstance(piece, str) and piece:
                    return piece, ""
                return "", ""
            if delta.get("type") == "thinking_delta":
                piece = delta.get("thinking")
                if isinstance(piece, str) and piece:
                    return "", piece
            return "", ""

        if event_type == "message_delta":
            delta = event.get("delta")
            if isinstance(delta, dict):
                reason = claude_finish_reason(delta.get("stop_reason"))
                if reason:
                    self.finish_reason = reason
            usage = event.get("usage")
            if isinstance(usage, dict):
                input_updated = False
                for field_name, attr in (
                    ("input_tokens", "_input_uncached"),
                    ("cache_creation_input_tokens", "_input_cache_creation"),
                    ("cache_read_input_tokens", "_input_cache_read"),
                ):
                    value = _count(usage.get(field_name))
                    if value > 0:
                        setattr(self, attr, value)
                        input_updated = True
                if "output_tokens" in usage:
                    self.token_output = _count(usage.get("output_tokens"))
                if input_updated or "output_tokens" in usage:
                    self._recompute_input()
            return "", ""

        # ping / message_stop / content_block_start / content_block_stop 等一律忽略
        return "", ""


async def list_claude_models(
    *,
    base_url: Optional[str],
    api_key: Optional[str],
    proxy_url: Optional[str] = None,
    tenant_egress: bool,
) -> List[str]:
    """拉取原生模型列表

    `GET {root}/models`（`limit` 走 httpx 的 params，不手拼查询串）；响应带 `has_more` 与
    `last_id` 时用 `after_id` 续页，最多翻 10 页。一次性客户端、用完就关，不进按地址缓存的
    连接池（地址可能直接来自请求体）。
    """
    from .openai import _create_http_client

    root = claude_api_root(base_url)
    headers = claude_headers(api_key)
    names: List[str] = []
    after_id = ""

    async with _create_http_client(
        proxy_url=proxy_url,
        read_timeout=60,
        write_timeout=60,
        connect_timeout=10,
        pool_timeout=10,
        tenant_egress=tenant_egress,
    ) as client:
        for _page in range(10):
            params: Dict[str, Any] = {"limit": 1000}
            if after_id:
                params["after_id"] = after_id
            response = await client.get(f"{root}/models", params=params, headers=headers)
            if response.is_error:
                await raise_claude_http_error(response)
            payload = response.json()
            if not isinstance(payload, dict):
                raise ValueError("模型列表响应格式无效")
            for item in payload.get("data") or []:
                if not isinstance(item, dict):
                    continue
                name = item.get("id")
                if isinstance(name, str) and name:
                    names.append(name)
            last_id = payload.get("last_id")
            if not payload.get("has_more") or not isinstance(last_id, str) or not last_id:
                break
            after_id = last_id

    return sorted(set(names))
