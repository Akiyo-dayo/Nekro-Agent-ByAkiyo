"""LLM 请求遇到「凭据 / 额度 / 模型不存在」时不再原样重试

## 为什么要有这份用例

现场那次 29 小时的故障：模型组的 Key 失效、额度用完，而 `FALLBACK_MODEL_GROUP` 配的就是
主模型组自己。于是每一条消息都把同一个必然 401 的请求原样发了三遍——发多少次结果都一样，
只是把一次故障摊成了持续一天的噪声与账单。

所以这里钉三件事：

1. **归类**：`categorize_attempt` 能把 402、以及带额度线索的 403 / 429 判成 `quota`，
   而「每分钟配额」那类 429 仍然只是限流（等一会儿能成，必须照旧重试）；
2. **跳过**：`drop_doomed_attempts` 只删「同一个 Key / 同一个模型」的后续尝试，
   计划里真正不同的备用组要留着；限流、5xx、超时、连接错误、空响应一项都不删；
3. **接线**：整条 `send_agent_request` 真的只发一次、真的改用不同的备用组、
   回调里的总数是删过之后的，日志里不出现 Key 与 BASE_URL。

全部确定性：不起真网络、不睡眠、时间戳与凭据全部是假值。
"""

from __future__ import annotations

from typing import Any, List, Optional, cast

import httpx
import pytest

# 复用兄弟用例已经搭好的替身：同样的「状态码挂在异常属性上」的假异常、
# 记录每次请求体的上游替身、以及成功响应与配置工厂。
from test_llm_capability_and_failure import (
    _FakeStatusError,
    _make_config,
    _ok_response,
    _Recorder,
    _text_message,
)

from nekro_agent.core.config import ModelConfigGroup
from nekro_agent.core.logger import logger as loguru_logger
from nekro_agent.services.agent import run_agent as run_agent_module
from nekro_agent.services.agent import run_journal
from nekro_agent.services.agent.claude_native import ClaudeAPIError
from nekro_agent.services.agent.gemini_native import GeminiAPIError, raise_gemini_http_error
from nekro_agent.services.agent.run_agent import (
    AllLLMRequestsFailedError,
    drop_doomed_attempts,
    send_agent_request,
)

# 用例自己编的凭据与地址，绝不取自任何真实部署
# 拼接出来而不是写成字面量：公开导出的扫描器按「像凭据」的形态找泄露，字面量会被它当成真 Key
API_KEY_A = "sk-" + "test-fastfail-a-0123456789"
API_KEY_B = "sk-" + "test-fastfail-b-9876543210"
LEAK_SENTINEL = "sk-" + "live-should-never-log"
BASE_URL_A = "https://fastfail-a.example/v1"
BASE_URL_B = "https://fastfail-b.example/v1"


GEMINI_KEY = "AIza" + "TestFastFailKey0123456789"
GEMINI_NATIVE_BASE = "https://generativelanguage.googleapis.com/v1beta"
GEMINI_OPENAI_BASE = "https://generativelanguage.googleapis.com/v1beta/openai"

# Gemini 每分钟限流 429 的 error.message：有 billing，没有任何「每分钟」的说法；
# 配额名（GenerateRequestsPerMinute…）只在 error.details 里
GEMINI_PER_MINUTE_MESSAGE = (
    "You exceeded your current quota, please check your plan and billing details. "
    "For more information on this error, head to: https://ai.google.dev/gemini-api/docs/rate-limits. \n"
    "* Quota exceeded for metric: generativelanguage.googleapis.com/generate_content_free_tier_requests, "
    "limit: 10, model: gemini-2.5-pro\nPlease retry in 41.6s."
)

# 同一次限流走 OpenAI 兼容端点时 SDK 给出的文本（details 一起带出来）
GEMINI_OPENAI_COMPATIBLE_429 = (
    "Error code: 429 - [{'error': {'code': 429, 'message': 'You exceeded your current quota, please check "
    "your plan and billing details.', 'status': 'RESOURCE_EXHAUSTED', 'details': "
    "[{'@type': 'type.googleapis.com/google.rpc.QuotaFailure', 'violations': [{'quotaMetric': "
    "'generativelanguage.googleapis.com/generate_content_free_tier_requests', 'quotaId': "
    "'GenerateRequestsPerMinutePerProjectPerModel-FreeTier', 'quotaDimensions': {'location': 'global', "
    "'model': 'gemini-2.5-pro'}, 'quotaValue': '5'}]}, {'@type': 'type.googleapis.com/google.rpc.RetryInfo', "
    "'retryDelay': '41s'}]}}]"
)


def _group(
    name: str,
    model: str,
    *,
    api_key: str = API_KEY_A,
    base_url: str = BASE_URL_A,
    vision: bool = False,
) -> ModelConfigGroup:
    return ModelConfigGroup(
        GROUP_NAME=name,
        CHAT_MODEL=model,
        BASE_URL=base_url,
        API_KEY=api_key,
        ENABLE_VISION=vision,
    )


def _gemini_group(
    name: str,
    model: str,
    *,
    base_url: str = GEMINI_NATIVE_BASE,
    api_format: str = "gemini",
) -> ModelConfigGroup:
    return ModelConfigGroup(
        GROUP_NAME=name,
        CHAT_MODEL=model,
        BASE_URL=base_url,
        API_KEY=GEMINI_KEY,
        API_FORMAT=cast(Any, api_format),
    )


# ======================================================================================
# 1. 纯函数：哪些后续尝试注定同样失败
# ======================================================================================


class TestDropDoomedAttempts:
    """只删「同一个 Key / 同一个模型」的后续尝试，其余一项都不许删

    这三类失败只跟「用哪把 Key、哪个模型」有关，换个时间原样重发不会变。
    删多删少都算错：删多了会跳过本来还能用的备用组，删少了等于回到「发三遍」。
    """

    def test_the_same_group_object_repeated_is_skipped(self) -> None:
        a = _group("a", "model-a")
        plan = [a, a, a]

        assert drop_doomed_attempts(plan, 0, a, "auth") == 2
        assert plan == [a]

    def test_a_fallback_with_another_key_is_kept(self) -> None:
        a = _group("a", "model-a", api_key=API_KEY_A)
        b = _group("b", "model-b", api_key=API_KEY_B)
        plan = [a, a, b]

        assert drop_doomed_attempts(plan, 0, a, "auth") == 1
        assert plan == [a, b], "备用组是另一把 Key，换过去确实可能成，必须留住"

    def test_same_key_other_model_is_skipped_on_auth_but_kept_on_not_found(self) -> None:
        """同一个 Key 下的另一个模型：凭据被拒时它一样会拒（同一把 Key）；
        模型不存在时它是另一个模型，可能真的存在，不能跟着删"""
        a = _group("a", "model-a")
        b = _group("b", "model-b")

        auth_plan = [a, a, b]
        assert drop_doomed_attempts(auth_plan, 0, a, "auth") == 2
        assert auth_plan == [a]

        not_found_plan = [a, a, b]
        assert drop_doomed_attempts(not_found_plan, 0, a, "not_found") == 1
        assert not_found_plan == [a, b]

    def test_quota_follows_the_key(self) -> None:
        """额度是挂在 Key 上的：同一个 Key 下的另一个模型同样没额度"""
        a = _group("a", "model-a", api_key=API_KEY_A)
        b = _group("b", "model-b", api_key=API_KEY_B)
        plan = [a, a, b]

        assert drop_doomed_attempts(plan, 0, a, "quota") == 1
        assert plan == [a, b]

    def test_base_url_trailing_slash_is_the_same_endpoint(self) -> None:
        a = _group("a", "model-a", base_url=BASE_URL_A)
        b = _group("b", "model-b", base_url=BASE_URL_A + "/")
        plan = [a, a, b]

        assert drop_doomed_attempts(plan, 0, a, "auth") == 2
        assert plan == [a], "只差一个结尾斜杠是同一个上游，不是「另一把 Key」"

    def test_quota_on_an_ordinary_upstream_takes_same_key_other_models_too(self) -> None:
        a = _group("a", "model-a")
        b = _group("b", "model-b")
        plan = [a, a, b]

        assert drop_doomed_attempts(plan, 0, a, "quota") == 2
        assert plan == [a]

    @pytest.mark.parametrize(
        ("base_url", "api_format"),
        [
            (GEMINI_NATIVE_BASE, "gemini"),
            (GEMINI_OPENAI_BASE, "openai"),
        ],
    )
    def test_gemini_quota_keeps_another_model_on_the_same_key(self, base_url: str, api_format: str) -> None:
        """Gemini 的配额按「项目 × 模型」计：pro 用完了，同一个 Key 的 flash 照样有额度"""
        pro = _gemini_group("pro", "gemini-2.5-pro", base_url=base_url, api_format=api_format)
        flash = _gemini_group("flash", "gemini-2.5-flash", base_url=base_url, api_format=api_format)
        plan = [pro, pro, flash]

        assert drop_doomed_attempts(plan, 0, pro, "quota") == 1
        assert plan == [pro, flash]

    def test_gemini_auth_still_follows_the_key(self) -> None:
        pro = _gemini_group("pro", "gemini-2.5-pro")
        flash = _gemini_group("flash", "gemini-2.5-flash")
        plan = [pro, pro, flash]

        assert drop_doomed_attempts(plan, 0, pro, "auth") == 2
        assert plan == [pro]

    @pytest.mark.parametrize("category", ["rate_limited", "upstream_error", "timeout", "other"])
    def test_retryable_categories_drop_nothing(self, category: str) -> None:
        a = _group("a", "model-a")
        b = _group("b", "model-b", api_key=API_KEY_B)
        plan = [a, a, b]

        assert drop_doomed_attempts(plan, 0, a, category) == 0
        assert plan == [a, a, b]


# ======================================================================================
# 2. 归类：额度优先于限流与凭据
# ======================================================================================


class TestQuotaCategorization:
    """402 全是额度；403 / 429 里带额度线索的也是额度，但「按分钟计」的那类不算

    把每分钟配额判成额度耗尽，会让一次普通限流跳过后面还能用的尝试。
    反过来把额度耗尽判成限流，就是这次要治的那条 29 小时的故障。
    """

    def test_402_is_quota(self) -> None:
        assert run_journal.categorize_attempt(_FakeStatusError("payment required", 402)) == ("quota", 402)

    def test_429_with_insufficient_quota_is_quota(self) -> None:
        exc = _FakeStatusError("Error code: 429 - insufficient_quota", 429)

        assert run_journal.categorize_attempt(exc) == ("quota", 429)

    def test_429_for_a_per_minute_quota_is_still_rate_limited(self) -> None:
        exc = _FakeStatusError(
            "Quota exceeded for metric: generate_content_free_tier_requests, requests per minute", 429
        )

        assert run_journal.categorize_attempt(exc) == ("rate_limited", 429)

    def test_403_with_the_chinese_balance_hint_is_quota(self) -> None:
        exc = _FakeStatusError("Error code: 403 - 余额不足，请充值", 403)

        assert run_journal.categorize_attempt(exc) == ("quota", 403)

    def test_plain_403_is_auth(self) -> None:
        assert run_journal.categorize_attempt(_FakeStatusError("forbidden", 403)) == ("auth", 403)

    def test_plain_429_is_rate_limited(self) -> None:
        assert run_journal.categorize_attempt(_FakeStatusError("slow down", 429)) == ("rate_limited", 429)

    def test_404_is_not_found(self) -> None:
        assert run_journal.categorize_attempt(_FakeStatusError("no such model", 404)) == ("not_found", 404)

    def test_billing_alone_is_not_a_quota_hint(self) -> None:
        """「please check your plan and billing details」是 Gemini 限流与 OpenAI 额度耗尽共用的一句，
        单凭它判不了额度：OpenAI 真正的额度耗尽原文里本来就带 insufficient_quota"""
        exc = _FakeStatusError("You exceeded your current quota, please check your plan and billing details.", 429)

        assert run_journal.categorize_attempt(exc) == ("rate_limited", 429)

    def test_openai_insufficient_quota_is_still_quota(self) -> None:
        exc = _FakeStatusError(
            "Error code: 429 - {'error': {'message': 'You exceeded your current quota, please check your plan and "
            "billing details.', 'type': 'insufficient_quota', 'param': None, 'code': 'insufficient_quota'}}",
            429,
        )

        assert run_journal.categorize_attempt(exc) == ("quota", 429)

    def test_gemini_native_per_minute_429_is_rate_limited(self) -> None:
        """原生格式的异常只带 error.message：里面有 billing，没有任何「每分钟」的说法"""
        exc = GeminiAPIError(429, GEMINI_PER_MINUTE_MESSAGE, status_label="RESOURCE_EXHAUSTED")

        assert run_journal.categorize_attempt(exc) == ("rate_limited", 429)

    def test_gemini_openai_compatible_per_minute_429_is_rate_limited(self) -> None:
        """OpenAI 兼容端点：SDK 文本里带 details，配额名是驼峰写法 `...PerMinutePerProjectPerModel`"""
        exc = _FakeStatusError(GEMINI_OPENAI_COMPATIBLE_429, 429)

        assert run_journal.categorize_attempt(exc) == ("rate_limited", 429)

    def test_structured_per_day_quota_id_means_rate_limited(self) -> None:
        """原文里即使有余额类说法，结构化配额名说明是按天计的限流时仍按限流处理"""
        exc = GeminiAPIError(
            429,
            "余额不足",
            quota_ids=("GenerateRequestsPerDayPerProjectPerModel-FreeTier",),
        )

        assert run_journal.categorize_attempt(exc) == ("rate_limited", 429)

    def test_anthropic_credit_balance_400_is_quota(self) -> None:
        exc = ClaudeAPIError(
            400,
            "Your credit balance is too low to access the Anthropic API. "
            "Please go to Plans & Billing to upgrade or purchase credits.",
            status_label="invalid_request_error",
        )

        assert run_journal.categorize_attempt(exc) == ("quota", 400)

    def test_gemini_invalid_key_400_is_auth(self) -> None:
        exc = GeminiAPIError(400, "API key not valid. Please pass a valid API key.", status_label="INVALID_ARGUMENT")

        assert run_journal.categorize_attempt(exc) == ("auth", 400)

    def test_gemini_invalid_key_reason_alone_is_auth(self) -> None:
        exc = GeminiAPIError(400, "Request rejected.", status_label="INVALID_ARGUMENT", reasons=("API_KEY_INVALID",))

        assert run_journal.categorize_attempt(exc) == ("auth", 400)

    def test_an_ordinary_400_stays_bad_request(self) -> None:
        """普通参数错误不能因为文中提到 billing 就变成永久失败、跳过还能用的备用组"""
        exc = _FakeStatusError("Error code: 400 - invalid value for field 'billing_note'", 400)

        assert run_journal.categorize_attempt(exc) == ("bad_request", 400)

    def test_the_permanent_categories_are_the_three_named_ones(self) -> None:
        """跳过逻辑只认这一个集合：往里加一类就等于多跳一批尝试，必须是有意修改"""
        assert run_journal.PERMANENT_ATTEMPT_CATEGORIES == frozenset({"auth", "quota", "not_found"})


# ======================================================================================
# 3. 整条链路：真的 send_agent_request
# ======================================================================================


@pytest.fixture()
def _isolated_log_dirs(tmp_path, monkeypatch):
    monkeypatch.setattr(run_agent_module, "PROMPT_LOG_DIR", str(tmp_path / "prompts"))
    monkeypatch.setattr(run_agent_module, "PROMPT_ERROR_LOG_DIR", str(tmp_path / "prompts_error"))


@pytest.fixture()
def log_sink():
    """抓 loguru 真正写出去的内容，断言日志里没有凭据与上游地址"""
    captured: List[str] = []
    handler_id = loguru_logger.add(captured.append, level="DEBUG", format="{message}", colorize=False)
    try:
        yield captured
    finally:
        loguru_logger.remove(handler_id)


def _sequence_behaviour(outcomes: List[Optional[BaseException]]):
    """按调用次序抛出异常；`None` 表示这一次成功。多调一次立刻报错，防止静默重试"""
    state = {"index": 0}

    def _behaviour(model: str, _has_image: bool):
        index = state["index"]
        assert index < len(outcomes), f"上游脚本只有 {len(outcomes)} 条，却被取用了第 {index + 1} 次"
        state["index"] = index + 1
        outcome = outcomes[index]
        if outcome is None:
            return _ok_response(model)
        raise outcome

    return _behaviour


@pytest.mark.usefixtures("_isolated_log_dirs")
class TestSendAgentRequestFastFail:
    async def test_the_same_group_as_fallback_fails_once(self, monkeypatch) -> None:
        """主组 = 备用组，首次 401：只发一次就抛「全部失败」，不再原样发三遍"""
        primary = _group("p", "model-a")
        recorder = _Recorder(_sequence_behaviour([_FakeStatusError("Error code: 401 - invalid api key", 401)]))
        monkeypatch.setattr(run_agent_module, "gen_openai_chat_response", recorder)

        config = _make_config(primary, "p", {"p": primary})
        with pytest.raises(AllLLMRequestsFailedError) as excinfo:
            await send_agent_request([_text_message()], cast(Any, config))

        assert len(recorder.calls) == 1
        assert len(excinfo.value.kinds) == 1
        assert len(excinfo.value.attempts) == 1

    async def test_a_fallback_with_another_key_is_used(self, monkeypatch) -> None:
        """主组 401、备用组是另一把 Key：跳掉同 Key 的重试，直接换过去"""
        primary = _group("p", "model-a", api_key=API_KEY_A)
        fallback = _group("f", "model-b", api_key=API_KEY_B, base_url=BASE_URL_B)
        recorder = _Recorder(_sequence_behaviour([_FakeStatusError("Error code: 401 - invalid api key", 401), None]))
        monkeypatch.setattr(run_agent_module, "gen_openai_chat_response", recorder)

        config = _make_config(primary, "f", {"p": primary, "f": fallback})
        _response, used, _errors = await send_agent_request([_text_message()], cast(Any, config))

        assert recorder.models == ["model-a", "model-b"]
        assert used is fallback

    async def test_rate_limiting_is_still_retried(self, monkeypatch) -> None:
        """429 限流照旧重试：等一会儿或换一组确实能成，不属于永久失败"""
        primary = _group("p", "model-a")
        recorder = _Recorder(
            _sequence_behaviour(
                [
                    _FakeStatusError("Error code: 429 - slow down", 429),
                    _FakeStatusError("Error code: 429 - slow down", 429),
                    None,
                ],
            ),
        )
        monkeypatch.setattr(run_agent_module, "gen_openai_chat_response", recorder)

        config = _make_config(primary, "p", {"p": primary})
        _response, used, _errors = await send_agent_request([_text_message()], cast(Any, config))

        assert len(recorder.calls) == 3
        assert used is primary

    async def test_a_503_is_still_retried_three_times(self, monkeypatch) -> None:
        primary = _group("p", "model-a")
        recorder = _Recorder(_sequence_behaviour([_FakeStatusError("upstream down", 503)] * 3))
        monkeypatch.setattr(run_agent_module, "gen_openai_chat_response", recorder)

        config = _make_config(primary, "p", {"p": primary})
        with pytest.raises(AllLLMRequestsFailedError):
            await send_agent_request([_text_message()], cast(Any, config))

        assert len(recorder.calls) == 3

    async def test_a_404_keeps_the_fallback_with_another_model(self, monkeypatch) -> None:
        """404 按「上游 + 模型」判：同一个 Key 下的另一个模型不是同一个模型，要留着"""
        primary = _group("p", "missing-model")
        fallback = _group("f", "working-model")
        recorder = _Recorder(_sequence_behaviour([_FakeStatusError("no such model", 404), None]))
        monkeypatch.setattr(run_agent_module, "gen_openai_chat_response", recorder)

        config = _make_config(primary, "f", {"p": primary, "f": fallback})
        _response, used, _errors = await send_agent_request([_text_message()], cast(Any, config))

        assert recorder.models == ["missing-model", "working-model"]
        assert used is fallback

    async def test_the_retry_callback_total_is_the_pruned_length(self, monkeypatch) -> None:
        """先删再报进度：后台显示的「第几次 / 共几次」必须是删过之后的总数"""
        primary = _group("p", "model-a")
        recorder = _Recorder(_sequence_behaviour([_FakeStatusError("Error code: 401 - invalid api key", 401)]))
        monkeypatch.setattr(run_agent_module, "gen_openai_chat_response", recorder)
        seen: List[tuple] = []

        async def _on_retry(index: int, total: int, _model: str, _summary: str) -> None:
            seen.append((index, total))

        config = _make_config(primary, "p", {"p": primary})
        with pytest.raises(AllLLMRequestsFailedError):
            await send_agent_request([_text_message()], cast(Any, config), on_llm_retry=_on_retry)

        assert seen == [(1, 1)], "删光了后面两项之后，总数必须是 1 而不是 3"

    async def test_the_skip_warning_has_no_credentials_or_base_url(self, monkeypatch, log_sink) -> None:
        """跳过那一条日志只能说「哪个模型组、什么归类、跳了几次」，
        Key、BASE_URL 与上游原文一个字都不能出现"""
        primary = _group("p", "model-a", api_key=API_KEY_A, base_url=BASE_URL_A)
        recorder = _Recorder(
            _sequence_behaviour(
                [_FakeStatusError(f"Error code: 401 - Incorrect API key provided: {LEAK_SENTINEL}", 401)]
            ),
        )
        monkeypatch.setattr(run_agent_module, "gen_openai_chat_response", recorder)

        config = _make_config(primary, "p", {"p": primary})
        with pytest.raises(AllLLMRequestsFailedError):
            await send_agent_request([_text_message()], cast(Any, config), chat_key="onebot_v11-fastfail-group_1")

        warnings = [str(message) for message in log_sink if "跳过后面" in str(message)]
        assert len(warnings) == 1, "没抓到那条告警，这条用例本身失效了"
        warning = warnings[0]
        assert API_KEY_A not in warning
        assert BASE_URL_A not in warning
        assert LEAK_SENTINEL not in warning
        assert "Incorrect API key" not in warning
        assert "跳过后面 2 次注定同样失败的尝试" in warning
        assert "本轮到此结束" in warning
        assert "凭据被拒" in warning and "HTTP 401" in warning
        assert "模型组 p" in warning, "日志要指出是哪一个模型组，否则运维不知道该去改哪个"

    async def test_the_warning_says_it_switches_to_a_later_group(self, monkeypatch, log_sink) -> None:
        """计划里还有真正不同的组时，结尾要写「改用后面的模型组」而不是「本轮到此结束」"""
        primary = _group("p", "model-a", api_key=API_KEY_A, base_url=BASE_URL_A)
        fallback = _group("f", "model-b", api_key=API_KEY_B, base_url=BASE_URL_B)
        recorder = _Recorder(
            _sequence_behaviour(
                [_FakeStatusError("Error code: 401 - invalid api key", 401), _FakeStatusError("forbidden", 403)]
            ),
        )
        monkeypatch.setattr(run_agent_module, "gen_openai_chat_response", recorder)

        config = _make_config(primary, "f", {"p": primary, "f": fallback})
        with pytest.raises(AllLLMRequestsFailedError) as excinfo:
            await send_agent_request([_text_message()], cast(Any, config))

        text = "".join(str(message) for message in log_sink)
        assert "改用后面的模型组" in text
        assert len(recorder.calls) == 2
        # 两次失败都在记录里：备用组是另一把 Key，它自己的 403 照样要记账
        assert [note.category for note in excinfo.value.attempts] == ["auth", "auth"]


@pytest.mark.usefixtures("_isolated_log_dirs")
class TestGeminiRateLimitKeepsTheFallback:
    """Gemini 每分钟限流：照旧重试，同一个 Key 下另一个模型的备用组必须轮得到"""

    async def test_a_per_minute_429_still_reaches_the_same_key_fallback(self, monkeypatch) -> None:
        primary = _group("pro", "gemini-2.5-pro", api_key=GEMINI_KEY, base_url=GEMINI_OPENAI_BASE)
        fallback = _group("flash", "gemini-2.5-flash", api_key=GEMINI_KEY, base_url=GEMINI_OPENAI_BASE)
        limited = _FakeStatusError(GEMINI_OPENAI_COMPATIBLE_429, 429)
        recorder = _Recorder(_sequence_behaviour([limited, limited, None]))
        monkeypatch.setattr(run_agent_module, "gen_openai_chat_response", recorder)

        config = _make_config(primary, "flash", {"pro": primary, "flash": fallback})
        _response, used, _errors = await send_agent_request([_text_message()], cast(Any, config), chat_key="c")

        assert recorder.models == ["gemini-2.5-pro", "gemini-2.5-pro", "gemini-2.5-flash"]
        assert used is fallback


class TestGeminiErrorDetails:
    """原生格式的错误体：details 里的配额名与 reason 挂在异常上供归类，不进异常文案"""

    @staticmethod
    def _response(status: int, payload: dict) -> httpx.Response:
        return httpx.Response(status, json=payload)

    async def test_quota_ids_are_parsed_but_kept_out_of_the_text(self) -> None:
        payload = {
            "error": {
                "code": 429,
                "message": "You exceeded your current quota, please check your plan and billing details.",
                "status": "RESOURCE_EXHAUSTED",
                "details": [
                    {
                        "@type": "type.googleapis.com/google.rpc.QuotaFailure",
                        "violations": [{"quotaId": "GenerateRequestsPerMinutePerProjectPerModel-FreeTier"}],
                    },
                    {"@type": "type.googleapis.com/google.rpc.RetryInfo", "retryDelay": "41s"},
                ],
            },
        }
        with pytest.raises(GeminiAPIError) as excinfo:
            await raise_gemini_http_error(self._response(429, payload))

        assert excinfo.value.quota_ids == ("GenerateRequestsPerMinutePerProjectPerModel-FreeTier",)
        assert "GenerateRequests" not in str(excinfo.value)
        assert run_journal.categorize_attempt(excinfo.value) == ("rate_limited", 429)

    async def test_invalid_key_reason_is_parsed(self) -> None:
        payload = {
            "error": {
                "code": 400,
                "message": "API key not valid. Please pass a valid API key.",
                "status": "INVALID_ARGUMENT",
                "details": [{"@type": "type.googleapis.com/google.rpc.ErrorInfo", "reason": "API_KEY_INVALID"}],
            },
        }
        with pytest.raises(GeminiAPIError) as excinfo:
            await raise_gemini_http_error(self._response(400, payload))

        assert excinfo.value.reasons == ("API_KEY_INVALID",)
        assert run_journal.categorize_attempt(excinfo.value) == ("auth", 400)

    async def test_malformed_details_are_ignored(self) -> None:
        payload = {"error": {"code": 400, "message": "bad", "details": ["x", {"violations": "nope"}, 3]}}
        with pytest.raises(GeminiAPIError) as excinfo:
            await raise_gemini_http_error(self._response(400, payload))

        assert excinfo.value.quota_ids == ()
        assert excinfo.value.reasons == ()
        assert run_journal.categorize_attempt(excinfo.value) == ("bad_request", 400)


class TestBuildAttemptNoteAcceptsTheConclusion:
    """记录与决策必须同源：调用方算好的归类与状态码传进去就不再重判"""

    def test_the_given_category_and_status_are_used_verbatim(self) -> None:
        # 原文看起来像限流（429），但调用方已经判定这是 quota：记录必须照调用方的结论
        note = run_journal.build_attempt_note(
            _FakeStatusError("slow down", 429),
            category="quota",
            status=402,
        )

        assert (note.category, note.status) == ("quota", 402)

    def test_without_a_category_the_old_behaviour_is_kept(self) -> None:
        note = run_journal.build_attempt_note(_FakeStatusError("bad key", 401))

        assert (note.category, note.status) == ("auth", 401)

    def test_the_new_category_has_its_own_label(self) -> None:
        assert run_journal._ATTEMPT_LABELS["quota"] == "quota or balance exhausted"  # noqa: SLF001
        assert "quota" in run_journal._STATUS_LABELS  # noqa: SLF001
        assert run_journal._label_with_status(run_journal.AttemptNote(category="quota", status=402)) == (  # noqa: SLF001
            "quota or balance exhausted HTTP 402"
        )
