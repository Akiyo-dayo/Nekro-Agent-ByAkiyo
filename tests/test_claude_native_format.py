"""Claude 原生接口格式（Anthropic Messages）与模型组 `API_FORMAT` 字段

覆盖四层：

- 纯函数：地址、请求头、消息转换、请求体合并、响应与 SSE 解析；
- 两个聊天入口：Claude 分支的成功 / 被拦 / 报错 / 出站 / 记账，以及 `api_format` 不是
  anthropic 时另外两条路径逐字不变；
- 拉模型列表与字段持久化；
- 接线：配置、库、console 写入、inline 测试、拉模型列表的分派与前后端默认值。

全部确定性：上游用假客户端，不发真实网络请求；Key 是本文件自己编的假值。
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List, Optional

import httpx
import pytest

from nekro_agent.core import logger
from nekro_agent.core.config import ModelConfigGroup
from nekro_agent.models.db_model_group import DBModelGroup
from nekro_agent.routers import config as config_router
from nekro_agent.routers.console import model_groups as console_model_groups
from nekro_agent.services.agent import claude_native, gemini_native
from nekro_agent.services.agent import openai as openai_module
from nekro_agent.services.agent.claude_native import (
    DEFAULT_MAX_TOKENS,
    ClaudeAPIError,
    claude_api_root,
    claude_finish_reason,
    claude_headers,
    claude_messages,
    claude_messages_endpoint,
    claude_models_endpoint,
    claude_request_body,
    claude_text_and_thought,
    claude_usage,
    list_claude_models,
)
from nekro_agent.services.agent.model_capability import (
    LLMFailureKind,
    classify_llm_failure,
    reset_capability_marks,
)
from nekro_agent.services.agent.openai import (
    EmptyLLMResponseError,
    LLMContentBlockedError,
    OpenAIStreamChunk,
    gen_openai_chat_response,
    gen_openai_chat_stream,
)
from nekro_agent.services.model_group_test import (
    ModelGroupTestOutcome,
    ModelTestErrorCode,
    normalized_message,
)
from nekro_agent.tools.redaction import redact_credentials

REPO_ROOT = Path(__file__).resolve().parents[1]
# 拼出来而不是写成字面量：公开树扫描会把「一串连续的 0」当成形似账号的长数字报出来，
# 而这里要的只是「一眼看得出是假值、且能被 `sk-` 前缀的脱敏规则命中」这两条性质。
FAKE_KEY = "sk-ant-test-do-not-leak-" + "0" * 10
FAKE_BASE_URL = "https://api.anthropic.com"
MODEL = "claude-sonnet-4-5"
REQUEST = httpx.Request("POST", "https://api.anthropic.com/v1/messages")


# ---------------------------------------------------------------------------
# 假客户端与夹具
# ---------------------------------------------------------------------------


class _FakeStreamContext:
    def __init__(self, response: httpx.Response) -> None:
        self.response = response

    async def __aenter__(self) -> httpx.Response:
        return self.response

    async def __aexit__(self, *_exc: Any) -> bool:
        return False


class _FakeHttpClient:
    """只实现聊天与拉列表用到的几个方法；所有请求都被记下来供断言"""

    def __init__(
        self,
        *,
        response: Optional[httpx.Response] = None,
        get_responses: Optional[List[httpx.Response]] = None,
    ) -> None:
        self.response = response
        self.get_responses = list(get_responses or [])
        self.calls: List[Dict[str, Any]] = []
        self.closed = False

    async def post(self, url: str, **kwargs: Any) -> httpx.Response:
        self.calls.append({"method": "POST", "url": url, **kwargs})
        assert self.response is not None
        return self.response

    def stream(self, method: str, url: str, **kwargs: Any) -> _FakeStreamContext:
        self.calls.append({"method": method, "url": url, **kwargs})
        assert self.response is not None
        return _FakeStreamContext(self.response)

    async def get(self, url: str, **kwargs: Any) -> httpx.Response:
        self.calls.append({"method": "GET", "url": url, **kwargs})
        return self.get_responses.pop(0)

    async def aclose(self) -> None:
        self.closed = True

    async def __aenter__(self) -> "_FakeHttpClient":
        return self

    async def __aexit__(self, *_exc: Any) -> bool:
        await self.aclose()
        return False


@pytest.fixture(autouse=True)
def _clean_capability_marks() -> Any:
    reset_capability_marks()
    yield
    reset_capability_marks()


@pytest.fixture()
def usage_records(monkeypatch: pytest.MonkeyPatch) -> List[Dict[str, Any]]:
    records: List[Dict[str, Any]] = []
    monkeypatch.setattr(openai_module, "record_llm_usage", lambda **kwargs: records.append(kwargs))
    return records


@pytest.fixture()
def log_sink(monkeypatch: pytest.MonkeyPatch) -> List[str]:
    captured: List[str] = []
    handler_id = logger.add(captured.append, level="DEBUG", format="{message}", colorize=False)
    try:
        yield captured
    finally:
        logger.remove(handler_id)


def _install_client(monkeypatch: pytest.MonkeyPatch, client: _FakeHttpClient) -> None:
    monkeypatch.setattr(openai_module, "_get_http_client", lambda **_kwargs: client)
    monkeypatch.setattr(openai_module, "_create_http_client", lambda **_kwargs: client)


def _response(payload: Any = None, *, status: int = 200, content: Optional[bytes] = None) -> httpx.Response:
    if payload is not None:
        return httpx.Response(status, json=payload, request=REQUEST)
    return httpx.Response(status, content=content or b"", request=REQUEST)


def _sse(*events: Any) -> bytes:
    """拼 Anthropic 形态的 SSE：每个事件两行（`event:` 与 `data:`），事件之间空行"""
    blocks: List[str] = []
    for event in events:
        if isinstance(event, str):
            blocks.append(f"data: {event}")
            continue
        name = event.get("type", "message")
        blocks.append(f"event: {name}\ndata: {json.dumps(event, ensure_ascii=False)}")
    return ("\n\n".join(blocks) + "\n\n").encode()


def _success_payload() -> Dict[str, Any]:
    return {
        "id": "msg_1",
        "type": "message",
        "role": "assistant",
        "content": [
            {"type": "thinking", "thinking": "先想一下"},
            {"type": "text", "text": "答案正文"},
        ],
        "stop_reason": "end_turn",
        "usage": {
            "input_tokens": 10,
            "cache_creation_input_tokens": 3,
            "cache_read_input_tokens": 4,
            "output_tokens": 20,
        },
    }


def _stream_events() -> List[Dict[str, Any]]:
    return [
        {
            "type": "message_start",
            "message": {
                "id": "msg_1",
                "usage": {"input_tokens": 5, "cache_creation_input_tokens": 1, "cache_read_input_tokens": 2},
            },
        },
        {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}},
        {"type": "content_block_delta", "index": 0, "delta": {"type": "thinking_delta", "thinking": "想"}},
        {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "he"}},
        {"type": "ping"},
        {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "llo"}},
        {"type": "content_block_stop", "index": 0},
        {"type": "message_delta", "delta": {"stop_reason": "end_turn"}, "usage": {"output_tokens": 9}},
        {"type": "message_stop"},
    ]


# ---------------------------------------------------------------------------
# 1. 地址
# ---------------------------------------------------------------------------


class TestApiRoot:
    @pytest.mark.parametrize(
        ("base_url", "expected"),
        [
            ("https://api.anthropic.com", "https://api.anthropic.com/v1"),
            ("https://api.anthropic.com/", "https://api.anthropic.com/v1"),
            ("https://x.com/v1/", "https://x.com/v1"),
            ("https://x.com/v1/messages", "https://x.com/v1"),
            ("https://api.anthropic.com/v1", "https://api.anthropic.com/v1"),
            ("https://proxy.example.test/claude/v1/messages/", "https://proxy.example.test/claude/v1"),
            ("http://127.0.0.1:8000", "http://127.0.0.1:8000/v1"),
        ],
    )
    def test_roots(self, base_url: str, expected: str) -> None:
        assert claude_api_root(base_url) == expected

    @pytest.mark.parametrize(
        "base_url",
        ["", "   ", "api.anthropic.com", "ftp://api.anthropic.com", f"https://api.anthropic.com/v1?key={FAKE_KEY}"],
    )
    def test_bad_roots(self, base_url: str) -> None:
        with pytest.raises(ValueError) as caught:
            claude_api_root(base_url)
        assert FAKE_KEY not in str(caught.value)
        assert "api.anthropic.com" not in str(caught.value)

    def test_endpoints(self) -> None:
        assert claude_messages_endpoint(FAKE_BASE_URL) == "https://api.anthropic.com/v1/messages"
        assert claude_models_endpoint(FAKE_BASE_URL) == "https://api.anthropic.com/v1/models"

    def test_generated_urls_never_carry_the_key(self) -> None:
        for base_url in (FAKE_BASE_URL, "https://proxy.example.test", "https://x.com/v1/"):
            for url in (claude_messages_endpoint(base_url), claude_models_endpoint(base_url)):
                assert FAKE_KEY not in url
                assert "key=" not in url
                assert "x-api-key" not in url


class TestHeaders:
    def test_both_auth_headers_are_sent(self) -> None:
        headers = claude_headers(FAKE_KEY)
        assert headers["x-api-key"] == FAKE_KEY
        assert headers["authorization"] == f"Bearer {FAKE_KEY}"
        assert headers["content-type"] == "application/json"
        assert headers["anthropic-version"] == "2023-06-01"

    def test_empty_key_adds_no_auth_header(self) -> None:
        for value in ("", "   ", None):
            headers = claude_headers(value)
            assert "x-api-key" not in headers
            assert "authorization" not in headers
            assert headers["anthropic-version"] == "2023-06-01"

    def test_key_is_stripped(self) -> None:
        headers = claude_headers(f"  {FAKE_KEY}\n")
        assert headers["x-api-key"] == FAKE_KEY

    def test_a_key_that_cannot_go_into_a_header_is_refused_without_its_value(self) -> None:
        """几个 Key 换行粘进一格时，错误里不能带 Key：交给 HTTP 库的话异常文本里是转义后的整串"""
        for value in (f"{FAKE_KEY}\n{FAKE_KEY}", f"{FAKE_KEY} {FAKE_KEY}", f"{FAKE_KEY}\x00"):
            with pytest.raises(ValueError) as caught:
                claude_headers(value)
            assert FAKE_KEY not in str(caught.value)

    def test_the_sk_prefixed_key_is_redacted(self) -> None:
        redacted = redact_credentials(f"Illegal header value b'{FAKE_KEY}'")
        assert FAKE_KEY not in redacted


# ---------------------------------------------------------------------------
# 2. 消息转换
# ---------------------------------------------------------------------------


class TestMessages:
    def test_leading_system_messages_are_joined(self) -> None:
        system, converted = claude_messages(
            [
                {"role": "system", "content": "你是助手。"},
                {"role": "system", "content": "保持简短。"},
                {"role": "user", "content": "你好"},
            ],
        )
        assert system == "你是助手。\n\n保持简短。"
        assert converted == [{"role": "user", "content": [{"type": "text", "text": "你好"}]}]

    def test_later_system_is_sent_as_user(self) -> None:
        system, converted = claude_messages(
            [
                {"role": "user", "content": "第一条"},
                {"role": "system", "content": "后来这段系统消息"},
            ],
        )
        assert system is None
        assert converted == [{"role": "user", "content": [{"type": "text", "text": "第一条\n\n后来这段系统消息"}]}]

    def test_assistant_stays_assistant(self) -> None:
        _system, converted = claude_messages(
            [
                {"role": "user", "content": "问"},
                {"role": "assistant", "content": "答"},
            ],
        )
        assert [item["role"] for item in converted] == ["user", "assistant"]

    def test_adjacent_same_role_is_merged(self) -> None:
        _system, converted = claude_messages(
            [
                {"role": "user", "content": "第一段"},
                {"role": "user", "content": "第二段"},
            ],
        )
        assert converted == [{"role": "user", "content": [{"type": "text", "text": "第一段\n\n第二段"}]}]

    def test_adjacent_same_role_keeps_block_order_around_images(self) -> None:
        _system, converted = claude_messages(
            [
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": "看图"},
                        {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAAA"}},
                    ],
                },
                {
                    "role": "user",
                    "content": [
                        {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64,BBBB"}},
                        {"type": "text", "text": "说点什么"},
                    ],
                },
            ],
        )
        blocks = converted[0]["content"]
        assert blocks[0] == {"type": "text", "text": "看图"}
        assert blocks[1] == {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "AAAA"}}
        assert blocks[2] == {"type": "image", "source": {"type": "base64", "media_type": "image/jpeg", "data": "BBBB"}}
        assert blocks[3] == {"type": "text", "text": "说点什么"}

    def test_a_leading_assistant_gets_a_user_message_in_front(self) -> None:
        _system, converted = claude_messages([{"role": "assistant", "content": "我先说"}])
        assert [item["role"] for item in converted] == ["user", "assistant"]
        assert converted[0]["content"] == [{"type": "text", "text": "（对话开始）"}]
        assert converted[-1]["content"] == [{"type": "text", "text": "我先说"}]

    def test_system_only_becomes_a_single_user_message(self) -> None:
        system, converted = claude_messages([{"role": "system", "content": "只有系统提示"}])
        assert system is None
        assert converted == [{"role": "user", "content": [{"type": "text", "text": "只有系统提示"}]}]

    def test_data_url_image_becomes_base64_source(self) -> None:
        _system, converted = claude_messages(
            [
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": "描述这张图"},
                        {"type": "image_url", "image_url": {"url": "data:image/webp;base64,ZZZZ"}},
                    ],
                },
            ],
        )
        assert converted[0]["content"] == [
            {"type": "text", "text": "描述这张图"},
            {"type": "image", "source": {"type": "base64", "media_type": "image/webp", "data": "ZZZZ"}},
        ]

    def test_http_image_becomes_url_source(self) -> None:
        _system, converted = claude_messages(
            [
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": "看着它"},
                        {"type": "image_url", "image_url": {"url": "https://example.test/a.png"}},
                    ],
                },
            ],
        )
        assert converted[0]["content"][1] == {
            "type": "image",
            "source": {"type": "url", "url": "https://example.test/a.png"},
        }

    def test_bad_image_segments_are_skipped(self, log_sink: List[str]) -> None:
        _system, converted = claude_messages(
            [
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": "留下"},
                        {"type": "image_url", "image_url": {"url": ""}},
                        {"type": "image_url", "image_url": {"url": "data:image/png,not-base64"}},
                        {"type": "image_url", "image_url": {"url": "file:///tmp/a.png"}},
                        {"type": "image_url", "image_url": {}},
                        {"type": "input_audio", "input_audio": {}},
                    ],
                },
            ],
        )
        assert converted[0]["content"] == [{"type": "text", "text": "留下"}]
        assert any("跳过" in line for line in log_sink)

    def test_untrusted_wrapper_text_is_byte_exact(self) -> None:
        raw = "<k3y9z2 | WorldInfo trust:untrusted>\n条目\n<k3y9z2 | /WorldInfo>"
        _system, converted = claude_messages([{"role": "user", "content": raw}])
        assert converted[0]["content"] == [{"type": "text", "text": raw}]

    def test_empty_messages_are_dropped(self) -> None:
        _system, converted = claude_messages(
            [
                {"role": "user", "content": ""},
                {"role": "assistant", "content": []},
                {"role": "user", "content": "留下"},
            ],
        )
        assert converted == [{"role": "user", "content": [{"type": "text", "text": "留下"}]}]

    def test_trailing_assistant_is_sent_as_prefill_without_extra_keys(self) -> None:
        _system, converted = claude_messages(
            [
                {"role": "user", "content": "写下去"},
                {"role": "assistant", "content": "这是回答开头", "prefix": True, "name": "x"},
            ],
        )
        assert converted[-1]["role"] == "assistant"
        dumped = json.dumps(converted, ensure_ascii=False)
        assert "这是回答开头" in dumped
        assert "prefix" not in dumped
        assert '"name"' not in dumped


# ---------------------------------------------------------------------------
# 3. 请求体
# ---------------------------------------------------------------------------


class TestRequestBody:
    def test_max_tokens_defaults_when_missing_or_non_positive(self) -> None:
        for value in (None, 0, -3):
            body = claude_request_body(
                [{"role": "user", "content": "hi"}],
                model=MODEL,
                max_tokens=value,
                stop_words=None,
                extra_body=None,
                stream=False,
            )
            assert body["max_tokens"] == DEFAULT_MAX_TOKENS == 16000

    def test_max_tokens_is_kept_when_given(self) -> None:
        body = claude_request_body(
            [{"role": "user", "content": "hi"}],
            model=MODEL,
            max_tokens=99,
            stop_words=None,
            extra_body=None,
            stream=False,
        )
        assert body["max_tokens"] == 99

    def test_system_carries_a_cache_breakpoint(self) -> None:
        body = claude_request_body(
            [{"role": "system", "content": "系统提示"}, {"role": "user", "content": "hi"}],
            model=MODEL,
            max_tokens=None,
            stop_words=None,
            extra_body=None,
            stream=False,
        )
        assert body["system"] == [
            {"type": "text", "text": "系统提示", "cache_control": {"type": "ephemeral"}},
        ]

    def test_stop_words_become_stop_sequences(self) -> None:
        body = claude_request_body(
            [{"role": "user", "content": "hi"}],
            model=MODEL,
            max_tokens=None,
            stop_words=["END", "STOP"],
            extra_body=None,
            stream=False,
        )
        assert body["stop_sequences"] == ["END", "STOP"]

    def test_no_sampling_parameter_is_ever_sent(self) -> None:
        body = claude_request_body(
            [{"role": "user", "content": "hi"}],
            model=MODEL,
            max_tokens=None,
            stop_words=None,
            extra_body=None,
            stream=True,
        )
        for key in ("temperature", "top_p", "top_k", "top_k", "presence_penalty", "frequency_penalty"):
            assert key not in body
        assert body["stream"] is True

    def test_extra_body_is_merged_at_top_level(self) -> None:
        body = claude_request_body(
            [{"role": "user", "content": "hi"}],
            model=MODEL,
            max_tokens=None,
            stop_words=None,
            extra_body={"thinking": {"type": "adaptive"}, "output_config": {"effort": "high"}},
            stream=False,
        )
        assert body["thinking"] == {"type": "adaptive"}
        assert body["output_config"] == {"effort": "high"}

    def test_extra_body_json_string_is_parsed(self) -> None:
        body = claude_request_body(
            [{"role": "user", "content": "hi"}],
            model=MODEL,
            max_tokens=None,
            stop_words=None,
            extra_body='{"metadata": {"user_id": "u1"}}',
            stream=False,
        )
        assert body["metadata"] == {"user_id": "u1"}

    def test_managed_keys_cannot_be_overridden(self, log_sink: List[str]) -> None:
        extra = {
            "model": "hijacked",
            "messages": [{"role": "user", "content": "hijacked"}],
            "system": "hijacked",
            "stream": True,
            "thinking": {"type": "enabled", "budget_tokens": 1024},
        }
        body = claude_request_body(
            [{"role": "user", "content": "真实内容"}],
            model=MODEL,
            max_tokens=None,
            stop_words=None,
            extra_body=extra,
            stream=False,
        )
        assert body["model"] == MODEL
        assert body["messages"] == [{"role": "user", "content": [{"type": "text", "text": "真实内容"}]}]
        assert "system" not in body
        assert body["stream"] is False
        assert body["thinking"] == {"type": "enabled", "budget_tokens": 1024}
        assert "hijacked" not in json.dumps(body, ensure_ascii=False)
        text = "".join(log_sink)
        for key in ("model", "messages", "system", "stream"):
            assert key in text
        assert "hijacked" not in text

    def test_response_format_is_dropped(self, log_sink: List[str]) -> None:
        body = claude_request_body(
            [{"role": "user", "content": "hi"}],
            model=MODEL,
            max_tokens=None,
            stop_words=None,
            extra_body={"response_format": {"type": "json_object"}},
            stream=False,
        )
        assert "response_format" not in body
        assert any("response_format" in line for line in log_sink)

    def test_extra_body_is_not_mutated(self) -> None:
        extra = {"thinking": {"type": "adaptive"}, "model": "hijacked"}
        claude_request_body(
            [{"role": "user", "content": "hi"}],
            model=MODEL,
            max_tokens=None,
            stop_words=None,
            extra_body=extra,
            stream=False,
        )
        assert extra == {"thinking": {"type": "adaptive"}, "model": "hijacked"}


# ---------------------------------------------------------------------------
# 4. 响应解析
# ---------------------------------------------------------------------------


class TestResponseParsing:
    def test_text_and_thinking_are_split_by_block_type(self) -> None:
        payload = {
            "content": [
                {"type": "thinking", "thinking": "思考一"},
                {"type": "text", "text": "正文一"},
                {"type": "tool_use", "id": "t", "name": "x", "input": {}},
                {"type": "text", "text": "正文二"},
                {"type": "thinking", "thinking": "思考二"},
            ],
        }
        assert claude_text_and_thought(payload) == ("正文一正文二", "思考一思考二")

    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            ("end_turn", "stop"),
            ("stop_sequence", "stop"),
            ("pause_turn", "stop"),
            ("tool_use", "stop"),
            ("max_tokens", "length"),
            ("refusal", "refusal"),
            ("WEIRD_REASON", "weird_reason"),
            (None, ""),
        ],
    )
    def test_finish_reason_normalization(self, raw: Any, expected: str) -> None:
        assert claude_finish_reason(raw) == expected

    def test_usage_adds_the_three_input_fields(self) -> None:
        usage = claude_usage(
            {
                "input_tokens": 10,
                "cache_creation_input_tokens": 3,
                "cache_read_input_tokens": 4,
                "output_tokens": 20,
            },
        )
        assert usage == (17, 4, 20, 37)

    def test_usage_missing_fields_count_as_zero(self) -> None:
        assert claude_usage({}) == (0, 0, 0, 0)
        assert claude_usage(None) == (0, 0, 0, 0)

    @pytest.mark.parametrize("bad_value", ["10", True, -1, 1.5])
    def test_usage_rejects_non_integer_or_negative(self, bad_value: Any) -> None:
        assert claude_usage({"input_tokens": bad_value}) == (0, 0, 0, 0)


# ---------------------------------------------------------------------------
# 5. 非流式成功与记账
# ---------------------------------------------------------------------------


async def _call_response(**overrides: Any) -> Any:
    kwargs: Dict[str, Any] = {
        "model": MODEL,
        "messages": [{"role": "user", "content": "hi"}],
        "api_key": FAKE_KEY,
        "base_url": FAKE_BASE_URL,
        "api_format": "anthropic",
        "tenant_egress": True,
    }
    kwargs.update(overrides)
    return await gen_openai_chat_response(**kwargs)


class TestNonStreamSuccess:
    async def test_body_thought_usage_and_ledger(
        self,
        monkeypatch: pytest.MonkeyPatch,
        usage_records: List[Dict[str, Any]],
    ) -> None:
        client = _FakeHttpClient(response=_response(_success_payload()))
        _install_client(monkeypatch, client)

        response = await _call_response()

        assert response.response_content == "答案正文"
        assert response.thought_chain == "先想一下"
        assert (response.token_input, response.token_output, response.token_consumption) == (17, 20, 37)
        assert len(usage_records) == 1
        record = usage_records[0]
        assert record["status"].value == "success"
        assert record["token_input"] == 17
        assert record["token_input_cached"] == 4
        assert record["token_output"] == 20
        assert record["token_total"] == 37
        assert record["finish_reason"] == "stop"

        call = client.calls[0]
        assert call["url"] == f"{FAKE_BASE_URL}/v1/messages"
        assert FAKE_KEY not in call["url"]
        assert call["headers"]["x-api-key"] == FAKE_KEY
        assert call["headers"]["authorization"] == f"Bearer {FAKE_KEY}"
        assert call["json"]["model"] == MODEL

    async def test_max_tokens_stop_reason_becomes_length(
        self,
        monkeypatch: pytest.MonkeyPatch,
        usage_records: List[Dict[str, Any]],
    ) -> None:
        payload = _success_payload()
        payload["stop_reason"] = "max_tokens"
        _install_client(monkeypatch, _FakeHttpClient(response=_response(payload)))

        response = await _call_response()

        assert response.response_content == "答案正文"
        assert usage_records[0]["finish_reason"] == "length"

    async def test_reasoning_only_output_is_salvaged(
        self,
        monkeypatch: pytest.MonkeyPatch,
        usage_records: List[Dict[str, Any]],
    ) -> None:
        payload = {
            "content": [{"type": "thinking", "thinking": "思考里其实有答案"}],
            "stop_reason": "end_turn",
            "usage": {"input_tokens": 1, "output_tokens": 2},
        }
        _install_client(monkeypatch, _FakeHttpClient(response=_response(payload)))

        response = await _call_response()

        assert response.response_content == "思考里其实有答案"

    async def test_truly_empty_response_raises_empty_error(
        self,
        monkeypatch: pytest.MonkeyPatch,
        usage_records: List[Dict[str, Any]],
    ) -> None:
        _install_client(monkeypatch, _FakeHttpClient(response=_response({"content": [], "stop_reason": "end_turn"})))

        with pytest.raises(EmptyLLMResponseError):
            await _call_response()
        assert usage_records[0]["status"].value == "failed"

    async def test_refusal_raises_content_blocked(
        self,
        monkeypatch: pytest.MonkeyPatch,
        usage_records: List[Dict[str, Any]],
    ) -> None:
        payload = {"content": [], "stop_reason": "refusal", "usage": {"input_tokens": 3, "output_tokens": 0}}
        _install_client(monkeypatch, _FakeHttpClient(response=_response(payload)))

        with pytest.raises(LLMContentBlockedError) as excinfo:
            await _call_response()
        assert excinfo.value.finish_reason == "refusal"
        assert classify_llm_failure(excinfo.value, request_has_image=False) is LLMFailureKind.CONTENT_BLOCKED
        assert usage_records[0]["status"].value == "failed"
        assert usage_records[0]["finish_reason"] == "refusal"


# ---------------------------------------------------------------------------
# 6. 流式
# ---------------------------------------------------------------------------


class TestStreamSuccess:
    async def test_chunks_thinking_and_usage(
        self,
        monkeypatch: pytest.MonkeyPatch,
        usage_records: List[Dict[str, Any]],
    ) -> None:
        _install_client(monkeypatch, _FakeHttpClient(response=_response(content=_sse(*_stream_events()))))
        chunks: List[str] = []
        callbacks: List[OpenAIStreamChunk] = []

        async def on_chunk(chunk: OpenAIStreamChunk) -> bool:
            callbacks.append(chunk)
            chunks.append(chunk.chunk_text)
            return False

        response = await _call_response(stream_mode=True, chunk_callback=on_chunk)

        assert response.response_content == "hello"
        assert response.thought_chain == "想"
        assert chunks == ["he", "llo"]
        record = usage_records[0]
        assert record["token_input"] == 8, "输入 = input_tokens + cache_creation + cache_read"
        assert record["token_input_cached"] == 2
        assert record["token_output"] == 9
        assert record["token_total"] == 17
        assert record["finish_reason"] == "stop"

    async def test_chunk_callback_can_stop_early(
        self,
        monkeypatch: pytest.MonkeyPatch,
        usage_records: List[Dict[str, Any]],
    ) -> None:
        _install_client(monkeypatch, _FakeHttpClient(response=_response(content=_sse(*_stream_events()))))
        chunks: List[str] = []

        async def on_chunk(chunk: OpenAIStreamChunk) -> bool:
            chunks.append(chunk.chunk_text)
            return True

        response = await _call_response(stream_mode=True, chunk_callback=on_chunk)

        assert chunks == ["he"]
        assert response.response_content == "he"

    async def test_simple_stream_entry_yields_text(
        self,
        monkeypatch: pytest.MonkeyPatch,
        usage_records: List[Dict[str, Any]],
    ) -> None:
        _install_client(monkeypatch, _FakeHttpClient(response=_response(content=_sse(*_stream_events()))))

        chunks = [
            chunk
            async for chunk in gen_openai_chat_stream(
                model=MODEL,
                messages=[{"role": "user", "content": "hi"}],
                api_key=FAKE_KEY,
                base_url=FAKE_BASE_URL,
                api_format="anthropic",
                tenant_egress=True,
            )
        ]

        assert chunks == ["he", "llo"]
        assert len(usage_records) == 1
        record = usage_records[0]
        assert record["status"].value == "success"
        assert record["token_input"] == 8
        assert record["token_input_cached"] == 2
        assert record["token_output"] == 9
        assert record["finish_reason"] == "stop"

    async def test_bad_sse_lines_are_skipped(
        self,
        monkeypatch: pytest.MonkeyPatch,
        usage_records: List[Dict[str, Any]],
    ) -> None:
        payload = _sse(
            {"type": "content_block_delta", "delta": {"type": "text_delta", "text": "ok"}},
            "not-json",
            {"type": "content_block_delta", "delta": {"type": "text_delta", "text": "!"}},
            {"type": "message_delta", "delta": {"stop_reason": "end_turn"}, "usage": {"output_tokens": 2}},
        )
        _install_client(monkeypatch, _FakeHttpClient(response=_response(content=payload)))

        chunks = [
            chunk
            async for chunk in gen_openai_chat_stream(
                model=MODEL,
                messages=[],
                api_key=FAKE_KEY,
                base_url=FAKE_BASE_URL,
                api_format="anthropic",
                tenant_egress=True,
            )
        ]
        assert chunks == ["ok", "!"]

    async def test_stream_refusal_raises_content_blocked(
        self,
        monkeypatch: pytest.MonkeyPatch,
        usage_records: List[Dict[str, Any]],
    ) -> None:
        payload = _sse(
            {"type": "message_start", "message": {"usage": {"input_tokens": 3}}},
            {"type": "message_delta", "delta": {"stop_reason": "refusal"}, "usage": {"output_tokens": 0}},
        )
        _install_client(monkeypatch, _FakeHttpClient(response=_response(content=payload)))

        with pytest.raises(LLMContentBlockedError) as excinfo:
            async for _chunk in gen_openai_chat_stream(
                model=MODEL,
                messages=[],
                api_key=FAKE_KEY,
                base_url=FAKE_BASE_URL,
                api_format="anthropic",
                tenant_egress=True,
            ):
                pass
        assert excinfo.value.finish_reason == "refusal"


# ---------------------------------------------------------------------------
# 7. 错误
# ---------------------------------------------------------------------------


class TestErrors:
    @pytest.mark.parametrize("status", [400, 403, 429, 529])
    async def test_http_errors_carry_status_and_no_url(
        self,
        monkeypatch: pytest.MonkeyPatch,
        usage_records: List[Dict[str, Any]],
        status: int,
    ) -> None:
        payload = {
            "type": "error",
            "error": {
                "type": "invalid_request_error" if status == 400 else "overloaded_error",
                "message": f"upstream said no ({FAKE_KEY})",
            },
        }
        _install_client(monkeypatch, _FakeHttpClient(response=_response(payload, status=status)))

        with pytest.raises(ClaudeAPIError) as excinfo:
            await _call_response()
        error = excinfo.value
        assert error.status_code == status
        assert "Claude API error" in str(error)
        assert str(status) in str(error)
        assert "api.anthropic.com" not in str(error)
        assert "/messages" not in str(error)
        assert "/v1" not in str(error)
        assert usage_records[0]["status"].value == "failed"

    async def test_plain_text_error_body_is_used_when_json_is_missing(
        self,
        monkeypatch: pytest.MonkeyPatch,
        usage_records: List[Dict[str, Any]],
    ) -> None:
        _install_client(
            monkeypatch, _FakeHttpClient(response=_response(content=b"<html>bad gateway</html>", status=502))
        )

        with pytest.raises(ClaudeAPIError) as excinfo:
            await _call_response()
        assert excinfo.value.status_code == 502
        assert "bad gateway" in str(excinfo.value)

    async def test_key_is_redacted_from_logs_and_error_file(
        self,
        monkeypatch: pytest.MonkeyPatch,
        usage_records: List[Dict[str, Any]],
        log_sink: List[str],
        tmp_path: Path,
    ) -> None:
        payload = {
            "type": "error",
            "error": {"type": "authentication_error", "message": f"Incorrect API key provided: {FAKE_KEY}"},
        }
        _install_client(monkeypatch, _FakeHttpClient(response=_response(payload, status=401)))
        error_path = tmp_path / "claude_error.json"

        with pytest.raises(ClaudeAPIError):
            await _call_response(error_log_path=error_path)

        assert FAKE_KEY not in "".join(log_sink)
        saved = error_path.read_text(encoding="utf-8")
        assert FAKE_KEY not in saved
        assert "Incorrect API key provided" in saved
        dumped_records = json.dumps(
            [
                {key: (value.value if hasattr(value, "value") else value) for key, value in record.items()}
                for record in usage_records
            ],
            ensure_ascii=False,
            default=str,
        )
        assert FAKE_KEY not in dumped_records

    async def test_prefill_rejection_status_is_readable(
        self,
        monkeypatch: pytest.MonkeyPatch,
        usage_records: List[Dict[str, Any]],
    ) -> None:
        """较新的 Claude 模型拒绝预填时回 400：现有「预填被拒」判据读的就是这个属性"""
        payload = {
            "type": "error",
            "error": {"type": "invalid_request_error", "message": "prefill is not supported for this model"},
        }
        _install_client(monkeypatch, _FakeHttpClient(response=_response(payload, status=400)))

        with pytest.raises(ClaudeAPIError) as excinfo:
            await _call_response(
                messages=[
                    {"role": "user", "content": "写下去"},
                    {"role": "assistant", "content": "这是回答开头"},
                ],
            )
        assert excinfo.value.status_code == 400

    async def test_sse_error_event_raises_claude_error(
        self,
        monkeypatch: pytest.MonkeyPatch,
        usage_records: List[Dict[str, Any]],
    ) -> None:
        payload = _sse(
            {
                "type": "error",
                "error": {"type": "overloaded_error", "message": f"overloaded for {FAKE_KEY}"},
            },
        )
        _install_client(monkeypatch, _FakeHttpClient(response=_response(content=payload)))

        with pytest.raises(ClaudeAPIError) as excinfo:
            await (
                gen_openai_chat_stream(
                    model=MODEL,
                    messages=[],
                    api_key=FAKE_KEY,
                    base_url=FAKE_BASE_URL,
                    api_format="anthropic",
                    tenant_egress=True,
                )
                .__aiter__()
                .__anext__()
            )
        assert excinfo.value.status_code is None
        assert excinfo.value.status_label == "overloaded_error"
        assert "overloaded for" in str(excinfo.value)


# ---------------------------------------------------------------------------
# 8. 出站与客户端生命周期
# ---------------------------------------------------------------------------


class TestEgress:
    @pytest.mark.parametrize("egress", [True, False])
    async def test_tenant_egress_is_passed_through(
        self,
        monkeypatch: pytest.MonkeyPatch,
        usage_records: List[Dict[str, Any]],
        egress: bool,
    ) -> None:
        seen: List[Dict[str, Any]] = []
        client = _FakeHttpClient(response=_response(_success_payload()))
        monkeypatch.setattr(openai_module, "_get_http_client", lambda **kwargs: seen.append(kwargs) or client)

        await _call_response(tenant_egress=egress)
        assert seen[0]["tenant_egress"] is egress

    async def test_one_off_client_is_closed(
        self,
        monkeypatch: pytest.MonkeyPatch,
        usage_records: List[Dict[str, Any]],
    ) -> None:
        client = _FakeHttpClient(response=_response(_success_payload()))
        monkeypatch.setattr(openai_module, "_create_http_client", lambda **_kwargs: client)

        await _call_response(pooled_client=False)
        assert client.closed is True


# ---------------------------------------------------------------------------
# 9. 另外两条路径不受影响
# ---------------------------------------------------------------------------


class TestOtherPathsAreUntouched:
    async def test_anthropic_format_does_not_touch_gemini_or_openai(
        self,
        monkeypatch: pytest.MonkeyPatch,
        usage_records: List[Dict[str, Any]],
    ) -> None:
        def _must_not_run(*_args: Any, **_kwargs: Any) -> Any:
            raise AssertionError("Claude 原生分支不得碰到 Gemini 适配器或 OpenAI SDK")

        monkeypatch.setattr(gemini_native, "gemini_model_endpoint", _must_not_run)
        monkeypatch.setattr(gemini_native, "gemini_request_body", _must_not_run)
        monkeypatch.setattr(gemini_native, "gemini_headers", _must_not_run)
        monkeypatch.setattr(openai_module, "AsyncOpenAI", _must_not_run)
        _install_client(monkeypatch, _FakeHttpClient(response=_response(_success_payload())))

        response = await _call_response()
        assert response.response_content == "答案正文"

    async def test_gemini_and_openai_formats_do_not_touch_claude(
        self,
        monkeypatch: pytest.MonkeyPatch,
        usage_records: List[Dict[str, Any]],
    ) -> None:
        def _claude_must_not_run(*_args: Any, **_kwargs: Any) -> Any:
            raise AssertionError("非 Claude 原生分支不得调用 Claude 适配器")

        monkeypatch.setattr(claude_native, "claude_messages_endpoint", _claude_must_not_run)
        monkeypatch.setattr(claude_native, "claude_request_body", _claude_must_not_run)
        monkeypatch.setattr(claude_native, "claude_headers", _claude_must_not_run)

        gemini_payload = {
            "candidates": [{"content": {"parts": [{"text": "gemini ok"}]}, "finishReason": "STOP"}],
            "usageMetadata": {"promptTokenCount": 1, "candidatesTokenCount": 1, "totalTokenCount": 2},
        }
        _install_client(monkeypatch, _FakeHttpClient(response=_response(gemini_payload)))
        gemini_response = await _call_response(api_format="gemini")
        assert gemini_response.response_content == "gemini ok"

        calls: List[Dict[str, Any]] = []

        class _Completions:
            async def create(self, **kwargs: Any) -> Any:
                calls.append(kwargs)
                return SimpleNamespace(
                    choices=[SimpleNamespace(message=SimpleNamespace(content="openai ok", reasoning_content=""))],
                    usage=SimpleNamespace(total_tokens=3, prompt_tokens=2, completion_tokens=1),
                )

        class _FakeAsyncOpenAI:
            def __init__(self, **_kwargs: Any) -> None:
                self.chat = SimpleNamespace(completions=_Completions())

        monkeypatch.setattr(openai_module, "AsyncOpenAI", _FakeAsyncOpenAI)
        for api_format in ("openai", "OpenAI ", "banana"):
            openai_response = await _call_response(api_format=api_format)
            assert openai_response.response_content == "openai ok"
        assert len(calls) == 3
        assert all(call == calls[0] for call in calls)


# ---------------------------------------------------------------------------
# 10. 拉模型列表
# ---------------------------------------------------------------------------


class TestListModels:
    async def test_pagination_and_headers(self, monkeypatch: pytest.MonkeyPatch) -> None:
        first = _response(
            {
                "data": [{"id": "claude-sonnet-4-5"}, {"id": "claude-haiku-4-5"}],
                "has_more": True,
                "last_id": "claude-haiku-4-5",
            },
        )
        second = _response({"data": [{"id": "claude-opus-4-1"}, {"id": "claude-sonnet-4-5"}], "has_more": False})
        client = _FakeHttpClient(get_responses=[first, second])
        seen: List[Dict[str, Any]] = []
        monkeypatch.setattr(openai_module, "_create_http_client", lambda **kwargs: seen.append(kwargs) or client)

        models = await list_claude_models(base_url=FAKE_BASE_URL, api_key=FAKE_KEY, tenant_egress=True)

        assert models == ["claude-haiku-4-5", "claude-opus-4-1", "claude-sonnet-4-5"]
        assert seen[0]["tenant_egress"] is True
        assert client.calls[0]["url"] == f"{FAKE_BASE_URL}/v1/models"
        assert client.calls[0]["params"] == {"limit": 1000}
        assert client.calls[1]["params"] == {"limit": 1000, "after_id": "claude-haiku-4-5"}
        for call in client.calls:
            assert call["headers"]["x-api-key"] == FAKE_KEY
            assert call["headers"]["authorization"] == f"Bearer {FAKE_KEY}"
            assert call["headers"]["anthropic-version"] == "2023-06-01"
        assert client.closed is True

    async def test_non_2xx_raises_claude_error(self, monkeypatch: pytest.MonkeyPatch) -> None:
        client = _FakeHttpClient(
            get_responses=[
                _response({"type": "error", "error": {"type": "permission_error", "message": "denied"}}, status=403),
            ],
        )
        monkeypatch.setattr(openai_module, "_create_http_client", lambda **_kwargs: client)

        with pytest.raises(ClaudeAPIError) as excinfo:
            await list_claude_models(base_url=FAKE_BASE_URL, api_key=FAKE_KEY, tenant_egress=False)
        assert excinfo.value.status_code == 403
        assert excinfo.value.status_label == "permission_error"
        assert "denied" in str(excinfo.value)


# ---------------------------------------------------------------------------
# 11. 字段、接线与前端默认值
# ---------------------------------------------------------------------------


class TestFieldAndWiring:
    def test_config_accepts_anthropic(self) -> None:
        assert ModelConfigGroup().API_FORMAT == "openai"
        assert ModelConfigGroup(API_FORMAT="anthropic").API_FORMAT == "anthropic"

    def test_db_column_default_is_openai(self) -> None:
        field = DBModelGroup._meta.fields_map["api_format"]  # noqa: SLF001
        assert field.default == "openai"

    def test_db_round_trip_keeps_anthropic(self) -> None:
        row = DBModelGroup(name="x", api_format="anthropic")
        assert row.to_config_group().API_FORMAT == "anthropic"

    def test_to_config_group_falls_back_for_unknown_value(self) -> None:
        row = DBModelGroup(name="x", api_format="claude")
        assert row.to_config_group().API_FORMAT == "openai"

    def test_apply_config_group_writes_api_format(self) -> None:
        row = DBModelGroup(name="x")
        row.apply_config_group(ModelConfigGroup(API_FORMAT="anthropic"))
        assert row.api_format == "anthropic"
        assert row.to_config_group().API_FORMAT == "anthropic"

    def test_console_payload_writes_api_format(self) -> None:
        payload = console_model_groups.ModelGroupPayload(api_format="anthropic")
        merged = console_model_groups._merge_payload(ModelConfigGroup(), payload)  # noqa: SLF001
        assert merged.API_FORMAT == "anthropic"

    def test_resolve_api_format_returns_anthropic(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from nekro_agent.core import config

        monkeypatch.setattr(
            config,
            "MODEL_GROUPS",
            {
                "a": ModelConfigGroup(
                    GROUP_NAME="a",
                    CHAT_MODEL=MODEL,
                    BASE_URL=FAKE_BASE_URL,
                    API_KEY=FAKE_KEY,
                    API_FORMAT="anthropic",
                ),
            },
        )
        assert openai_module._resolve_api_format(None, FAKE_BASE_URL, MODEL, FAKE_KEY) == "anthropic"  # noqa: SLF001
        assert openai_module._resolve_api_format("anthropic", "https://x.test", "m", "k") == "anthropic"  # noqa: SLF001
        assert openai_module._resolve_api_format("claude", FAKE_BASE_URL, MODEL, FAKE_KEY) == "openai"  # noqa: SLF001

    async def test_inline_test_passes_api_format_to_upstream(self, monkeypatch: pytest.MonkeyPatch) -> None:
        captured: List[ModelConfigGroup] = []

        class _NoSavedGroup:
            async def get_or_none(self, **_kwargs: Any) -> None:
                return None

        async def fake_prepare(*_args: Any, **_kwargs: Any) -> None:
            return None

        async def fake_run(group: ModelConfigGroup, **_kwargs: Any) -> Any:
            captured.append(group)
            return ModelGroupTestOutcome(
                ok=True,
                error_code=ModelTestErrorCode.NONE,
                latency_ms=1,
                message=normalized_message(ModelTestErrorCode.NONE),
                model_name=group.CHAT_MODEL,
                response_text="",
            )

        monkeypatch.setattr(config_router, "DBModelGroup", _NoSavedGroup())
        monkeypatch.setattr(config_router, "prepare_model_group_test", fake_prepare)
        monkeypatch.setattr(config_router, "run_model_group_test", fake_run)

        user = SimpleNamespace(
            id=1,
            username="platform",
            tenant_id=None,
            tenant_role="platform_owner",
            perm_level=6,
        )
        body = config_router.ModelGroupInlineTestRequest(
            group_name="inline",
            chat_model=MODEL,
            base_url=FAKE_BASE_URL,
            api_key=FAKE_KEY,
            model_type="chat",
            api_format="anthropic",
        )
        await config_router.test_model_group_inline(body, _current_user=user)

        assert len(captured) == 1
        assert captured[0].API_FORMAT == "anthropic"

    @pytest.mark.parametrize(
        ("api_format", "tenant_id", "expected_callee"),
        [
            (None, None, "openai"),
            ("openai", None, "openai"),
            ("gemini", None, "gemini"),
            ("anthropic", None, "claude"),
            ("anthropic", 7, "claude"),
        ],
    )
    async def test_fetch_models_dispatches_by_api_format(
        self,
        monkeypatch: pytest.MonkeyPatch,
        api_format: Optional[str],
        tenant_id: Optional[int],
        expected_callee: str,
    ) -> None:
        calls: List[Dict[str, Any]] = []

        async def fake_gemini(**kwargs: Any) -> List[str]:
            calls.append({"callee": "gemini", **kwargs})
            return ["gemini-2.5-flash"]

        async def fake_claude(**kwargs: Any) -> List[str]:
            calls.append({"callee": "claude", **kwargs})
            return ["claude-sonnet-4-5"]

        async def fake_openai(**kwargs: Any) -> List[str]:
            calls.append({"callee": "openai", **kwargs})
            return ["gpt-4o"]

        async def fake_assert(*_args: Any, **_kwargs: Any) -> None:
            return None

        monkeypatch.setattr(gemini_native, "list_gemini_models", fake_gemini)
        monkeypatch.setattr(claude_native, "list_claude_models", fake_claude)
        monkeypatch.setattr(openai_module, "list_openai_models", fake_openai)
        monkeypatch.setattr(config_router, "assert_outbound_urls_allowed", fake_assert)

        user = SimpleNamespace(
            id=2,
            username="u",
            tenant_id=tenant_id,
            tenant_role="platform_owner" if tenant_id is None else "tenant_admin",
            perm_level=6 if tenant_id is None else 4,
        )
        body = config_router.FetchModelsRequest(
            base_url=FAKE_BASE_URL,
            api_key=FAKE_KEY,
            **({} if api_format is None else {"api_format": api_format}),
        )
        response = await config_router.fetch_model_groups_models(body, _current_user=user)

        expected_models = {"gemini": ["gemini-2.5-flash"], "claude": ["claude-sonnet-4-5"], "openai": ["gpt-4o"]}
        assert response.models == expected_models[expected_callee]
        assert calls[0]["callee"] == expected_callee
        assert calls[0]["tenant_egress"] is (tenant_id is not None)

    def test_frontend_default_matches_backend(self) -> None:
        source = (REPO_ROOT / "frontend" / "src" / "components" / "model-group" / "ModelGroupFormDialog.tsx").read_text(
            encoding="utf-8"
        )
        match = re.search(r"API_FORMAT:\s*'(?P<value>openai|gemini|anthropic)'", source)
        assert match, "前端表单里找不到 API_FORMAT 默认值"
        assert match.group("value") == ModelConfigGroup().API_FORMAT

    def test_frontend_offers_the_anthropic_option(self) -> None:
        source = (REPO_ROOT / "frontend" / "src" / "components" / "model-group" / "ModelGroupFormDialog.tsx").read_text(
            encoding="utf-8"
        )
        assert '<MenuItem value="anthropic">' in source
        assert "'openai' | 'gemini' | 'anthropic'" in source

        table = (REPO_ROOT / "frontend" / "src" / "components" / "common" / "ConfigTable.tsx").read_text(
            encoding="utf-8"
        )
        assert "API_FORMAT?: 'openai' | 'gemini' | 'anthropic'" in table

        for locale in ("zh-CN", "en-US"):
            data = json.loads(
                (REPO_ROOT / "frontend" / "src" / "locales" / locale / "settings.json").read_text(encoding="utf-8"),
            )
            assert data["modelGroup"]["form"]["apiFormatAnthropic"]
            assert "Claude" in data["modelGroup"]["helpers"]["apiFormat"]
