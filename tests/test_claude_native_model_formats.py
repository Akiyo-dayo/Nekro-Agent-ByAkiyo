"""Claude 原生格式的几处请求形态与用量入账

- 图片：`media_type` 以文件头为准。`ContentSegment.image_content_from_path` 会把 GIF 标成
  `image/png`（OpenAI 兼容层的写法、字节不动），而 Messages 接口会核对真实格式，对不上整轮 400；
- `max_tokens`：主聊天链路不传，老模型（Claude 3 / 3.5）的输出上限低于默认的 16000，
  按模型名给保守默认值；
- 预填：最后一条 assistant 不能以空白结尾，否则 400，还会被现有修复记成「不支持预填」；
- 流式用量：`message_delta` 里的 usage 是累计值，也可能带输入三项。

全部是纯函数与打桩，不连网。
"""

from __future__ import annotations

import base64
from pathlib import Path
from typing import Any, Dict, List

import pytest

from nekro_agent.services.agent.claude_native import (
    DEFAULT_MAX_TOKENS,
    ClaudeStreamAccumulator,
    claude_messages,
    claude_request_body,
    default_max_tokens,
    prefill_text_as_sent,
)

MODEL = "claude-sonnet-4-5"

# 1x1 的 GIF89a 与 PNG
GIF_1PX = base64.b64decode("R0lGODlhAQABAIAAAP///wAAACH5BAEAAAAALAAAAAABAAEAAAICRAEAOw==")
PNG_1PX = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg=="
)
BMP_HEAD = b"BM" + b"\x00" * 30


def _data_url(mime: str, raw: bytes) -> str:
    return f"data:{mime};base64,{base64.b64encode(raw).decode()}"


def _image_message(url: str) -> Dict[str, Any]:
    return {
        "role": "user",
        "content": [{"type": "text", "text": "看图"}, {"type": "image_url", "image_url": {"url": url}}],
    }


def _body(messages: List[Dict[str, Any]], *, model: str = MODEL, extra_body: Any = None) -> Dict[str, Any]:
    return claude_request_body(
        messages,
        model=model,
        max_tokens=None,
        stop_words=None,
        extra_body=extra_body,
        stream=False,
    )


# ---------------------------------------------------------------------------
# 1. 图片 media_type
# ---------------------------------------------------------------------------


class TestImageMediaType:
    def test_a_local_gif_reaches_claude_as_image_gif(self, tmp_path: Path) -> None:
        """真实链路：本地 GIF 经 `image_content_from_path` 被标成 image/png，发出去时要改回 image/gif"""
        from nekro_agent.services.agent.creator import ContentSegment

        path = tmp_path / "sticker.gif"
        path.write_bytes(GIF_1PX)
        segment = ContentSegment.image_content_from_path(str(path))

        body = _body([{"role": "user", "content": [{"type": "text", "text": "看图"}, segment]}])

        image_block = body["messages"][0]["content"][1]
        assert base64.b64decode(image_block["source"]["data"])[:6] == b"GIF89a"
        assert image_block["source"]["media_type"] == "image/gif"

    def test_the_file_header_wins_over_the_declared_type(self) -> None:
        _system, converted = claude_messages([_image_message(_data_url("image/jpeg", PNG_1PX))])

        assert converted[0]["content"][1]["source"]["media_type"] == "image/png"

    def test_a_matching_declared_type_is_kept(self) -> None:
        _system, converted = claude_messages([_image_message(_data_url("image/gif", GIF_1PX))])

        assert converted[0]["content"][1]["source"]["media_type"] == "image/gif"

    def test_an_unsupported_format_is_not_sent(self) -> None:
        """bmp 不在接口认的四种里：原样发出去只会整轮 400，跳过这张图"""
        _system, converted = claude_messages([_image_message(_data_url("image/bmp", BMP_HEAD))])

        assert converted[0]["content"] == [{"type": "text", "text": "看图"}]

    def test_a_declared_bmp_that_is_really_a_png_is_sent_as_png(self) -> None:
        _system, converted = claude_messages([_image_message(_data_url("image/bmp", PNG_1PX))])

        assert converted[0]["content"][1]["source"]["media_type"] == "image/png"


# ---------------------------------------------------------------------------
# 2. max_tokens 默认值
# ---------------------------------------------------------------------------


class TestDefaultMaxTokens:
    @pytest.mark.parametrize(
        ("model", "expected"),
        [
            ("claude-3-5-haiku-20241022", 8192),
            ("claude-3-5-sonnet-latest", 8192),
            ("anthropic/claude-3.5-sonnet", 8192),
            ("claude-3-haiku-20240307", 4096),
            ("anthropic.claude-3-opus-20240229-v1:0", 4096),
            ("claude-3-sonnet-20240229", 4096),
            ("claude-3-7-sonnet-20250219", DEFAULT_MAX_TOKENS),
            ("claude-sonnet-4-5", DEFAULT_MAX_TOKENS),
            ("claude-opus-4-1", DEFAULT_MAX_TOKENS),
            ("", DEFAULT_MAX_TOKENS),
        ],
    )
    def test_the_default_follows_the_model_output_limit(self, model: str, expected: int) -> None:
        assert default_max_tokens(model) == expected
        assert _body([{"role": "user", "content": "hi"}], model=model)["max_tokens"] == expected

    def test_extra_body_still_overrides_the_default(self) -> None:
        body = _body(
            [{"role": "user", "content": "hi"}], model="claude-3-haiku-20240307", extra_body={"max_tokens": 1000}
        )

        assert body["max_tokens"] == 1000


# ---------------------------------------------------------------------------
# 3. 预填末尾空白
# ---------------------------------------------------------------------------


class TestPrefillTrailingWhitespace:
    def test_the_final_assistant_text_is_right_stripped(self) -> None:
        body = _body(
            [
                {"role": "system", "content": "sys"},
                {"role": "user", "content": "hi"},
                {"role": "assistant", "content": "<thinking>\n"},
            ],
        )

        last = body["messages"][-1]
        assert last["role"] == "assistant"
        assert last["content"][-1]["text"] == "<thinking>"

    def test_a_whitespace_only_prefill_is_dropped(self) -> None:
        _system, converted = claude_messages(
            [{"role": "user", "content": "hi"}, {"role": "assistant", "content": " \n"}]
        )

        assert [message["role"] for message in converted] == ["user"]

    def test_earlier_assistant_text_is_untouched(self) -> None:
        _system, converted = claude_messages(
            [
                {"role": "user", "content": "hi"},
                {"role": "assistant", "content": "上一轮\n"},
                {"role": "user", "content": "继续"},
            ],
        )

        assert converted[1]["content"] == [{"type": "text", "text": "上一轮\n"}]
        assert converted[-1]["content"] == [{"type": "text", "text": "继续"}]

    def test_the_text_used_to_merge_is_what_was_sent(self) -> None:
        assert prefill_text_as_sent("anthropic", "<thinking>\n") == "<thinking>"
        assert prefill_text_as_sent("openai", "<thinking>\n") == "<thinking>\n"
        assert prefill_text_as_sent(None, "开头 ") == "开头 "


# ---------------------------------------------------------------------------
# 4. 流式用量
# ---------------------------------------------------------------------------


def _start(usage: Dict[str, Any]) -> Dict[str, Any]:
    return {"type": "message_start", "message": {"usage": usage}}


def _delta(usage: Dict[str, Any]) -> Dict[str, Any]:
    return {"type": "message_delta", "delta": {"stop_reason": "end_turn"}, "usage": usage}


class TestStreamUsage:
    def test_input_counts_in_message_delta_are_read(self) -> None:
        """转格式的中转站常在 message_start 里报 0，到 message_delta 才给真实数"""
        acc = ClaudeStreamAccumulator()
        acc.update(_start({"input_tokens": 0, "output_tokens": 1}))
        acc.update(_delta({"input_tokens": 1200, "cache_read_input_tokens": 800, "output_tokens": 50}))

        assert (acc.token_input, acc.token_input_cached, acc.token_output) == (2000, 800, 50)
        assert acc.token_total == 2050

    def test_a_delta_overwrites_an_estimate_and_keeps_unreported_parts(self) -> None:
        acc = ClaudeStreamAccumulator()
        acc.update(_start({"input_tokens": 900, "cache_creation_input_tokens": 100, "cache_read_input_tokens": 300}))
        acc.update(_delta({"input_tokens": 700, "output_tokens": 20}))

        assert (acc.token_input, acc.token_input_cached, acc.token_output) == (1100, 300, 20)

    def test_output_only_delta_keeps_the_input_count(self) -> None:
        acc = ClaudeStreamAccumulator()
        acc.update(_start({"input_tokens": 30, "cache_read_input_tokens": 10}))
        acc.update(_delta({"output_tokens": 9}))

        assert (acc.token_input, acc.token_input_cached, acc.token_output, acc.token_total) == (40, 10, 9, 49)

    def test_zero_input_in_delta_does_not_wipe_the_count(self) -> None:
        """累计值不会比开头还少：message_delta 里报 0 是中转站没统计，不能把账记成 0"""
        acc = ClaudeStreamAccumulator()
        acc.update(_start({"input_tokens": 500, "cache_read_input_tokens": 200}))
        acc.update(_delta({"input_tokens": 0, "cache_read_input_tokens": 0, "output_tokens": 5}))

        assert (acc.token_input, acc.token_input_cached, acc.token_output) == (700, 200, 5)
