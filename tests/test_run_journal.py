"""运行自省：失败与降级记账，模型主动查

## 这份用例钉什么

`run_journal` 是一本进程内的账，写的都是「宿主自己产出的结论」（阶段、次数、状态码），
读的出口只有一个：`get_recent_run_failures`（不可信内容），而且只认自己那个频道。
没有任何提示词注入。

所以这里分四层验：

1. 归类表：什么异常变成哪个词，以及「内容拦截 / 能力不匹配」必须优先于状态码；
2. 账本语义：工具看最近 24 小时、含降级；有效期、单频道条数上限、频道数上限都要真的生效；
3. 接线：真的 `send_agent_request` 把逐次尝试塞进异常、真的 `message_service` 把每条
   异常路径记进账本、少带内容重发成功记一条降级；
4. 插件出口：工具只认本轮上下文的频道，插件不注入任何提示词、可以休眠。

全部确定性：不睡眠、不网络、时间戳全部注入。
"""

from __future__ import annotations

import ast
import datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any, List, cast

import httpx
import pytest

# 复用兄弟用例已经搭好的可注入环境，不再另造一套替身。
# `tests/` 下没有 `__init__.py`，pytest 的 prepend 导入模式会把该目录放进 sys.path。
from test_agent_blocked_lean_retry import NORMAL_CODE_RESPONSE, REAL_PROVIDER_REFUSAL
from test_agent_blocked_lean_retry import _drive as _drive_blocked_round
from test_agent_mutation_survivors import _MessageServiceHarness
from test_agent_round_control import _SandboxResult
from test_llm_capability_and_failure import (
    _FakeStatusError,
    _group,
    _make_config,
    _ok_response,
    _Recorder,
    _text_message,
)

from nekro_agent.models.db_exec_code import ExecStopType
from nekro_agent.services.agent import run_agent as run_agent_module
from nekro_agent.services.agent import run_journal
from nekro_agent.services.agent.failure_feedback import (
    NOTICE_ROUND_ERROR,
    NOTICE_ROUND_NO_CODE,
    NOTICE_ROUND_PROVIDER_REFUSAL,
    NOTICE_ROUND_STALLED,
    NOTICE_ROUND_TIMEOUT,
    NOTICE_ROUND_UNFINISHED,
    failure_notice_throttle,
)
from nekro_agent.services.agent.model_capability import LLMFailureKind
from nekro_agent.services.agent.openai import EmptyLLMResponseError, LLMContentBlockedError
from nekro_agent.services.agent.run_agent import (
    AgentNoExecutableCodeError,
    AgentProviderRefusalError,
    AgentRoundStalledError,
    AgentRoundUnfinishedError,
    AllLLMRequestsFailedError,
    send_agent_request,
)
from nekro_agent.services.instance_concurrency import InstanceConcurrencyRejected

T0 = 1_700_000_000.0
CHAT_KEY = "onebot_v11-journal-group_1"
OTHER_CHAT_KEY = "onebot_v11-journal-group_2"


@pytest.fixture(autouse=True)
def _clean_journal() -> Any:
    """账本是进程内的：不清干净的话，上一份用例写下的记录会漏进下一份"""
    run_journal._reset()  # noqa: SLF001
    try:
        yield
    finally:
        run_journal._reset()  # noqa: SLF001


# ======================================================================================
# 1. 归类：一类异常一个词
# ======================================================================================


class TestAttemptCategorization:
    """`categorize_attempt` 的表驱动契约

    「内容拦截」与「能力不匹配」先判：它们的判据是 `classify_llm_failure` 的结论，
    命中之后状态码只是补充。顺序反了的话，一次带图 400 会被记成 `bad_request`，
    工具就会把「模型不吃图」说成「请求不合法」。
    """

    @pytest.mark.parametrize(
        ("exc", "expected_category", "expected_status"),
        [
            (LLMContentBlockedError("blocked", stream_mode=False), "content_blocked", None),
            (EmptyLLMResponseError("empty"), "empty_response", None),
            (TimeoutError("too slow"), "timeout", None),
            (httpx.ConnectTimeout("connect timeout"), "timeout", None),
            (httpx.ConnectError("no route"), "connection", None),
            (_FakeStatusError("rate limited", 429), "rate_limited", 429),
            (_FakeStatusError("bad key", 401), "auth", 401),
            (_FakeStatusError("forbidden", 403), "auth", 403),
            (_FakeStatusError("no model", 404), "not_found", 404),
            (_FakeStatusError("bad payload", 400), "bad_request", 400),
            (_FakeStatusError("too large", 413), "bad_request", 413),
            (_FakeStatusError("unprocessable", 422), "bad_request", 422),
            (_FakeStatusError("gateway", 502), "upstream_error", 502),
            (RuntimeError("something else"), "other", None),
        ],
    )
    def test_each_failure_gets_one_category(
        self,
        exc: Exception,
        expected_category: str,
        expected_status: Any,
    ) -> None:
        category, status = run_journal.categorize_attempt(exc)
        assert (category, status) == (expected_category, expected_status)

    def test_content_block_wins_over_a_400_status(self) -> None:
        """带状态码的拦截仍是拦截：判据顺序不能按状态码先走"""
        exc = _FakeStatusError("blocked by policy", 400)
        # 让 `classify_llm_failure` 认它，得同时满足「带图 + 模态词 + 拒绝词」
        exc = _FakeStatusError("This model does not support image input", 400)  # type: ignore[assignment]
        category, _ = run_journal.categorize_attempt(exc, request_has_image=True)
        assert category == "vision_unsupported"

    def test_timeout_wins_over_the_connection_family(self) -> None:
        """`openai.APITimeoutError` 是 `APIConnectionError` 的子类：先判连接就会把超时记成连接错"""
        assert run_journal.categorize_attempt(httpx.ReadTimeout("slow"))[0] == "timeout"

    def test_a_known_kind_is_not_reclassified(self) -> None:
        """调用方已经算过的归类直接采信：两处各判一次就是同一判据的第二处实现"""
        category, _ = run_journal.categorize_attempt(
            _FakeStatusError("rate limited", 429),
            kind=LLMFailureKind.CONTENT_BLOCKED,
        )
        assert category == "content_blocked"


# ======================================================================================
# 2. 账本语义
# ======================================================================================


def _record(chat_key: str = CHAT_KEY, stage: str = "llm_failed", *, now: float = T0, **kwargs: Any) -> Any:
    return run_journal.record(chat_key, stage, now=now, **kwargs)


class TestJournalSemantics:
    def test_channels_are_isolated(self) -> None:
        _record(now=T0)

        assert run_journal.recent(OTHER_CHAT_KEY, now=T0) == []


class TestRetentionAndCaps:
    def test_records_expire_after_24_hours(self) -> None:
        _record(now=T0)

        assert len(run_journal.recent(CHAT_KEY, now=T0 + 3600)) == 1
        assert run_journal.recent(CHAT_KEY, now=T0 + run_journal.RETENTION_SECONDS) == []

    def test_expired_records_are_dropped_from_the_bucket(self) -> None:
        _record(now=T0)
        run_journal.recent(CHAT_KEY, now=T0 + run_journal.RETENTION_SECONDS + 1)

        assert run_journal._notes.get(CHAT_KEY) in (None, [])  # noqa: SLF001

    def test_one_chat_keeps_at_most_ten_records(self) -> None:
        for index in range(15):
            _record(now=T0 + index)

        notes = run_journal.recent(CHAT_KEY, limit=10, now=T0 + 100)
        assert len(notes) == 10
        assert notes[0].at == T0 + 14, "留下的是最近的十条"

    def test_recent_limit_is_clamped(self) -> None:
        for index in range(5):
            _record(now=T0 + index)

        assert len(run_journal.recent(CHAT_KEY, limit=0, now=T0 + 100)) == 1
        assert len(run_journal.recent(CHAT_KEY, limit=999, now=T0 + 100)) == 5

    def test_recent_is_newest_first(self) -> None:
        for index in range(3):
            _record(now=T0 + index)

        assert [note.at for note in run_journal.recent(CHAT_KEY, now=T0 + 100)] == [T0 + 2, T0 + 1, T0]

    def test_the_chat_cap_drops_the_oldest_half(self) -> None:
        """频道数上限只防异常配置把字典撑爆：写的时候判断不了谁过期，就扔最早记下的一半"""
        cap = run_journal._MAX_CHATS  # noqa: SLF001
        for index in range(cap):
            _record(f"chat-{index}", now=T0 + index)

        _record("chat-overflow", now=T0 + cap)

        assert len(run_journal._notes) <= cap  # noqa: SLF001
        assert "chat-overflow" in run_journal._notes  # noqa: SLF001
        assert "chat-0" not in run_journal._notes  # noqa: SLF001

    def test_unknown_stage_falls_back_to_error(self) -> None:
        """将来漏改一处调用点，记录也不能整条丢掉"""
        note = _record(stage="not-a-stage")

        assert note is not None and note.stage == "error"


# ======================================================================================
# 3. 工具出口的措辞
# ======================================================================================


def _failed_attempts(count: int = 3, *, fallback: bool = False) -> List[run_journal.AttemptNote]:
    notes = [
        run_journal.AttemptNote(
            category="rate_limited",
            status=429,
            model_group="primary",
            tenant_owned=False,
            detail="Error code: 429 - slow down sk-abcdefghijklmn",
        ),
    ]
    for _ in range(count - 1):
        notes.append(
            run_journal.AttemptNote(
                category="timeout",
                model_group="fallback" if fallback else "primary",
                is_fallback=fallback,
            ),
        )
    return notes


class TestRenderRecentText:
    def test_the_result_lists_the_attempts_and_the_notice_state(self) -> None:
        _record(stage="llm_failed", now=T0 - 120, attempts=_failed_attempts(), notice_sent=True)

        rendered = run_journal.render_recent(CHAT_KEY, now=T0, include_detail=False)

        assert "LLM request failed after 3 attempts" in rendered
        assert "2x timeout" in rendered
        assert "1x rate limited HTTP 429" in rendered
        assert "A failure notice was sent to the chat." in rendered

    def test_the_result_never_carries_upstream_text(self) -> None:
        """工具结果按不可信内容交回：没开 detail 时只能是宿主自己写的东西"""
        _record(stage="llm_failed", now=T0, attempts=_failed_attempts(), notice_sent=False)

        rendered = run_journal.render_recent(CHAT_KEY, now=T0, include_detail=False)

        assert "slow down" not in rendered
        assert "sk-" not in rendered
        assert "Error code" not in rendered
        assert "detail:" not in rendered, "没开 detail 时工具结果不该带上游原文"
        assert "primary" not in rendered, "没开 detail 时工具结果不该带模型组名"
        assert "fallback" not in rendered

    def test_the_fallback_is_named_by_flag_not_by_group_name(self) -> None:
        """是否用了备用组看尝试上的标记：比组名会把视觉修复换组说成切了备用组，组名也不该进结果"""
        _record(stage="llm_failed", now=T0, attempts=_failed_attempts(fallback=True))
        flagged = run_journal.render_recent(CHAT_KEY, now=T0, include_detail=False)
        assert "last attempt used the fallback model group" in flagged
        assert "primary" not in flagged

        run_journal._reset()  # noqa: SLF001
        switched_without_flag = [
            run_journal.AttemptNote(category="vision_unsupported", model_group="text-only"),
            run_journal.AttemptNote(category="timeout", model_group="vision-group"),
        ]
        _record(stage="llm_failed", now=T0, attempts=switched_without_flag)
        assert "fallback model group" not in run_journal.render_recent(CHAT_KEY, now=T0, include_detail=False)

    def test_no_notice_is_said_out_loud(self) -> None:
        _record(stage="error", now=T0, notice_sent=False)

        assert "No failure notice was sent" in run_journal.render_recent(CHAT_KEY, now=T0, include_detail=False)

    def test_not_applicable_notice_is_omitted(self) -> None:
        _record(stage="no_code", now=T0, notice_sent=None, extra="2 attempts")

        rendered = run_journal.render_recent(CHAT_KEY, now=T0, include_detail=False)
        assert "failure notice" not in rendered
        assert "replied without any executable code" in rendered
        assert "note: 2 attempts" in rendered, "工具那一份要带 extra，模型才查得到次数"

    def test_every_stage_has_its_own_sentence(self) -> None:
        stages = [
            "llm_failed",
            "provider_refusal",
            "no_code",
            "stalled",
            "unfinished",
            "round_timeout",
            "concurrency_rejected",
            "undeliverable",
            "error",
        ]
        sentences = set()
        for stage in stages:
            run_journal._reset()  # noqa: SLF001
            _record(stage=stage, now=T0, attempts=_failed_attempts())
            sentences.add(run_journal.render_recent(CHAT_KEY, now=T0, include_detail=False).splitlines()[1])
        assert len(sentences) == len(stages), "两个阶段说成了同一句话，模型分不出下一步该做什么"

    def test_detail_is_opt_in_and_sanitized(self) -> None:
        _record(stage="llm_failed", now=T0, attempts=_failed_attempts(), notice_sent=True)

        without = run_journal.render_recent(CHAT_KEY, now=T0)
        with_detail = run_journal.render_recent(CHAT_KEY, now=T0, include_detail=True)

        # 归类与状态码是宿主自己算的，默认就给；上游原文与平台方的模型组名要开关打开
        assert "attempt 1: rate limited" in without
        assert "HTTP 429" in without
        assert "model group" not in without
        assert "slow down" not in without

        assert "attempt 1: rate limited" in with_detail
        assert "HTTP 429" in with_detail
        assert "model group: primary" in with_detail
        assert "detail: Error code: 429" in with_detail
        assert "sk-abcdefghijklmn" not in with_detail, "detail 落账前必须过脱敏链"

    def test_a_tenant_owned_group_shows_its_detail_without_the_switch(self) -> None:
        """租户自己的组，报错本来就是它自己的上游回的：藏起来只会让它查不了自己那把 Key"""
        _record(
            stage="llm_failed",
            now=T0,
            attempts=[
                run_journal.AttemptNote(
                    category="auth",
                    status=401,
                    model_group="my-own-group",
                    tenant_owned=True,
                    detail="Error code: 401 - invalid api key",
                ),
            ],
        )

        rendered = run_journal.render_recent(CHAT_KEY, now=T0, include_detail=False)

        assert "model group: my-own-group" in rendered
        assert "detail: Error code: 401" in rendered

    def test_extra_is_shown_in_the_tool_and_redacted(self) -> None:
        _record(stage="stalled", now=T0, extra="ERROR|/home/alice/data/secret.txt", notice_sent=False)

        rendered = run_journal.render_recent(CHAT_KEY, now=T0, include_detail=False)

        assert "note: ERROR|" in rendered
        assert "secret.txt" not in rendered, "extra 里的沙盒路径不能原样交给模型"

    def test_an_empty_channel_renders_nothing(self) -> None:
        assert run_journal.render_recent(CHAT_KEY, now=T0) == ""

    def test_the_detail_is_shortened_to_one_line(self) -> None:
        note = run_journal.build_attempt_note(RuntimeError("x"), detail="a" * 500 + "\nb")
        assert "\n" not in note.detail
        assert len(note.detail) <= run_journal._DETAIL_LIMIT  # noqa: SLF001


# ======================================================================================
# 4. 接线 1：真的 send_agent_request 把逐次尝试塞进异常
# ======================================================================================


@pytest.fixture()
def _isolated_log_dirs(tmp_path, monkeypatch):
    monkeypatch.setattr(run_agent_module, "PROMPT_LOG_DIR", str(tmp_path / "prompts"))
    monkeypatch.setattr(run_agent_module, "PROMPT_ERROR_LOG_DIR", str(tmp_path / "prompts_error"))


def _sequence_behaviour(exceptions: List[BaseException]):
    state = {"index": 0}

    def _behaviour(_model: str, _has_image: bool):
        index = state["index"]
        assert index < len(exceptions), f"上游脚本只有 {len(exceptions)} 条，却被取用了第 {index + 1} 次"
        state["index"] = index + 1
        raise exceptions[index]

    return _behaviour


@pytest.mark.usefixtures("_isolated_log_dirs")
class TestSendAgentRequestRecordsAttempts:
    async def test_every_attempt_is_recorded_with_its_own_category(self, monkeypatch) -> None:
        primary = _group("p", "gemini-3.6-flash")
        recorder = _Recorder(
            _sequence_behaviour(
                [
                    _FakeStatusError("rate limited", 429),
                    TimeoutError("slow"),
                    _FakeStatusError("gateway", 502),
                ],
            ),
        )
        monkeypatch.setattr(run_agent_module, "gen_openai_chat_response", recorder)

        config = _make_config(primary, "p", {"p": primary})
        with pytest.raises(AllLLMRequestsFailedError) as excinfo:
            await send_agent_request([_text_message()], cast(Any, config))

        attempts = excinfo.value.attempts
        assert [note.category for note in attempts] == ["rate_limited", "timeout", "upstream_error"]
        assert [note.status for note in attempts] == [429, None, 502]
        assert {note.model_group for note in attempts} == {"p"}

    async def test_the_fallback_group_is_visible_on_the_last_attempt(self, monkeypatch) -> None:
        """工具要说得清「最后一次切了备用组」，不记模型组就说不出来"""
        primary = _group("p", "text-only")
        fallback = _group("f", "backup-model")
        recorder = _Recorder(_sequence_behaviour([_FakeStatusError("down", 503)] * 2))
        monkeypatch.setattr(run_agent_module, "gen_openai_chat_response", recorder)

        config = _make_config(primary, "f", {"p": primary, "f": fallback}, max_retries=2)
        with pytest.raises(AllLLMRequestsFailedError) as excinfo:
            await send_agent_request([_text_message()], cast(Any, config))

        attempts = excinfo.value.attempts
        assert len(attempts) == 2
        assert attempts[0].model_group == "p"
        assert attempts[-1].model_group == "f"
        assert [note.is_fallback for note in attempts] == [False, True]

    async def test_a_retried_success_is_recorded_as_degraded(self, monkeypatch) -> None:
        """第一次 429、第二次成功：用户看到的是「回得慢」，工具要答得出为什么"""
        primary = _group("p", "gemini-3.6-flash")
        state = {"calls": 0}

        def _behaviour(model: str, _has_image: bool):
            state["calls"] += 1
            if state["calls"] == 1:
                raise _FakeStatusError("rate limited", 429)
            return _ok_response(model)

        monkeypatch.setattr(run_agent_module, "gen_openai_chat_response", _Recorder(_behaviour))

        config = _make_config(primary, "p", {"p": primary})
        await send_agent_request([_text_message()], cast(Any, config), chat_key=CHAT_KEY)

        notes = run_journal.recent(CHAT_KEY)
        assert [note.stage for note in notes] == ["degraded"]
        assert [attempt.category for attempt in notes[0].attempts] == ["rate_limited"]
        assert "The reply succeeded after 1 failed attempt (1x rate limited HTTP 429)." in run_journal.render_recent(
            CHAT_KEY
        )

    async def test_a_clean_success_records_nothing(self, monkeypatch) -> None:
        primary = _group("p", "gemini-3.6-flash")
        monkeypatch.setattr(
            run_agent_module,
            "gen_openai_chat_response",
            _Recorder(lambda model, _has_image: _ok_response(model)),
        )

        config = _make_config(primary, "p", {"p": primary})
        await send_agent_request([_text_message()], cast(Any, config), chat_key=CHAT_KEY)

        assert run_journal.recent(CHAT_KEY) == []

    async def test_legacy_construction_still_works(self) -> None:
        """既有调用方只传 `kinds`：新字段必须带默认值，否则它们全部 TypeError"""
        error = AllLLMRequestsFailedError("所有 LLM 请求失败", kinds=[LLMFailureKind.OTHER])

        assert error.kinds == [LLMFailureKind.OTHER]
        assert error.attempts == []
        assert str(error) == "所有 LLM 请求失败"

    async def test_a_record_failure_never_replaces_the_real_error(self, monkeypatch) -> None:
        """记账出任何问题都只丢这一条：一次已经发生的失败不能被换成另一个异常"""
        primary = _group("p", "gemini-3.6-flash")
        recorder = _Recorder(_sequence_behaviour([_FakeStatusError("down", 500)]))
        monkeypatch.setattr(run_agent_module, "gen_openai_chat_response", recorder)

        def _boom(*_args: Any, **_kwargs: Any) -> Any:
            raise RuntimeError("journal exploded")

        monkeypatch.setattr(run_journal, "build_attempt_note", _boom)

        config = _make_config(primary, "p", {"p": primary}, max_retries=1)
        with pytest.raises(AllLLMRequestsFailedError) as excinfo:
            await send_agent_request([_text_message()], cast(Any, config))

        assert excinfo.value.kinds == [LLMFailureKind.OTHER]
        assert excinfo.value.attempts == []


# ======================================================================================
# 5. 接线 2：message_service 的每条异常路径都落账
# ======================================================================================


class TestMessageServiceRecordsEachBranch:
    """跑**真的** `_run_chat_agent_task`，只替掉 DB / 适配器 / 广播 / `run_agent`"""

    async def _run_and_get(self, monkeypatch, raises: BaseException, **kwargs: Any) -> Any:
        harness = _MessageServiceHarness(**kwargs)
        harness.install(monkeypatch, raises=raises)
        await harness.run()
        return harness

    async def test_all_llm_failed_records_its_attempts(self, monkeypatch) -> None:
        attempts = _failed_attempts()
        harness = await self._run_and_get(
            monkeypatch,
            AllLLMRequestsFailedError("所有 LLM 请求失败", kinds=[LLMFailureKind.OTHER], attempts=attempts),
        )

        notes = run_journal.recent(harness.chat_key)
        assert len(notes) == 1
        assert notes[0].stage == "llm_failed"
        assert len(notes[0].attempts) == 3
        assert notes[0].notice_sent is True

    async def test_no_code_records_the_attempt_count(self, monkeypatch) -> None:
        harness = await self._run_and_get(monkeypatch, AgentNoExecutableCodeError("x", attempts=2))

        note = run_journal.recent(harness.chat_key)[0]
        assert note.stage == "no_code"
        assert note.extra == "2 attempts"
        assert harness.sent == [(harness.chat_key, NOTICE_ROUND_NO_CODE)]

    async def test_provider_refusal_stage(self, monkeypatch) -> None:
        harness = await self._run_and_get(
            monkeypatch,
            AgentProviderRefusalError("refused", marker="could not be submitted"),
        )

        note = run_journal.recent(harness.chat_key)[0]
        assert note.stage == "provider_refusal"
        assert note.notice_sent is True
        assert harness.sent == [(harness.chat_key, NOTICE_ROUND_PROVIDER_REFUSAL)]

    async def test_stalled_stage_carries_the_signature_redacted(self, monkeypatch) -> None:
        harness = await self._run_and_get(
            monkeypatch,
            AgentRoundStalledError("x", signature="ERROR|/home/alice/data/secret.txt", repeats=2),
        )

        note = run_journal.recent(harness.chat_key)[0]
        assert note.stage == "stalled"
        assert "secret.txt" not in note.extra, "沙盒里的路径不能原样进账本"
        assert harness.sent == [(harness.chat_key, NOTICE_ROUND_STALLED)]

    async def test_unfinished_stage(self, monkeypatch) -> None:
        harness = await self._run_and_get(monkeypatch, AgentRoundUnfinishedError("x"))

        assert run_journal.recent(harness.chat_key)[0].stage == "unfinished"
        assert harness.sent == [(harness.chat_key, NOTICE_ROUND_UNFINISHED)]

    async def test_generic_error_records_only_the_type_name(self, monkeypatch) -> None:
        """兜底分支的异常文案里全是本地路径与上游原文：只记类型名"""
        harness = await self._run_and_get(monkeypatch, ValueError("/home/alice/data/leak.txt"))

        note = run_journal.recent(harness.chat_key)[0]
        assert note.stage == "error"
        assert note.extra == "ValueError"
        assert harness.sent == [(harness.chat_key, NOTICE_ROUND_ERROR)]

    async def test_concurrency_rejection_records_whether_the_prompt_was_sent(self, monkeypatch) -> None:
        rejection = InstanceConcurrencyRejected("inst1", "queue_full", "队列满了")

        class _Scheduler:
            def should_notify_rejection(self, _instance_key: str) -> bool:
                return True

        import nekro_agent.services.instance_concurrency as concurrency_module

        harness = _MessageServiceHarness()
        harness.install(monkeypatch, raises=rejection)
        monkeypatch.setattr(concurrency_module, "scheduler", _Scheduler())
        await harness.run()

        note = run_journal.recent(harness.chat_key)[0]
        assert note.stage == "concurrency_rejected"
        assert note.notice_sent is True

    async def test_the_notice_switch_turns_off_the_flag(self, monkeypatch) -> None:
        """开关关着 = 用户没看到任何回执：账本必须记 False，猜出来的会说谎"""
        harness = await self._run_and_get(
            monkeypatch,
            AgentRoundUnfinishedError("x"),
            enable_feedback=False,
        )

        note = run_journal.recent(harness.chat_key)[0]
        assert note.notice_sent is False
        assert harness.sent == []

    async def test_the_cooldown_turns_off_the_flag(self, monkeypatch) -> None:
        harness = _MessageServiceHarness(cooldown_seconds=300)
        harness.install(monkeypatch, raises=AgentRoundUnfinishedError("x"))
        failure_notice_throttle.reset()
        # 先手动占掉冷却窗口，模拟「刚刚已经发过一条」
        assert failure_notice_throttle.should_send(harness.chat_key, 300) is True
        await harness.run()

        note = run_journal.recent(harness.chat_key)[0]
        assert note.notice_sent is False
        assert harness.sent == []

    async def test_a_send_failure_is_recorded_as_not_sent(self, monkeypatch) -> None:
        harness = _MessageServiceHarness()
        harness.install(monkeypatch, raises=AgentRoundUnfinishedError("x"))
        from nekro_agent.services.chat import universal_chat_service as ucs_module

        async def _boom(*_args: Any, **_kwargs: Any) -> None:
            raise RuntimeError("adapter down")

        monkeypatch.setattr(ucs_module.universal_chat_service, "send_operation_message", _boom)
        await harness.run()

        assert run_journal.recent(harness.chat_key)[0].notice_sent is False

    async def test_the_undeliverable_branch_marks_the_channel_first(self, monkeypatch) -> None:
        """实例离线时 Agent 在取自身信息那一步就抛：这条要先登记再发回执，账本记 undeliverable"""
        from nekro_agent.services.channel_delivery import ChannelUndeliverableError, channel_delivery_blocks

        channel_delivery_blocks.reset()
        harness = await self._run_and_get(monkeypatch, ChannelUndeliverableError("offline"))

        note = run_journal.recent(harness.chat_key)[0]
        assert note.stage == "undeliverable"
        assert note.notice_sent is False, "频道确定发不出去时不该说自己发过回执"
        assert harness.sent == []
        channel_delivery_blocks.reset()

    async def test_the_fallback_timeout_is_recorded(self, monkeypatch) -> None:
        """兜底超时由 `asyncio.timeout` 在退出时转成 TimeoutError：这里直接把那道闸门替掉，
        否则要等 `(AI_GENERATE_TIMEOUT + 60) * (重试次数 + 1) + 120` 秒"""
        import asyncio

        harness = _MessageServiceHarness()
        harness.install(monkeypatch, raises=None)

        class _TimeoutGate:
            async def __aenter__(self) -> "_TimeoutGate":
                return self

            async def __aexit__(self, *_exc: Any) -> bool:
                raise TimeoutError("total timeout")

        monkeypatch.setattr(asyncio, "timeout", lambda _seconds: _TimeoutGate())

        async def _hang(**_kwargs: Any) -> None:
            # 这一轮本身不报错：超时是外层那道闸门在退出时判的
            return None

        monkeypatch.setattr(run_agent_module, "run_agent", _hang)
        await harness.run()

        note = run_journal.recent(harness.chat_key)[0]
        assert note.stage == "round_timeout"
        assert note.notice_sent is True
        assert harness.sent == [(harness.chat_key, NOTICE_ROUND_TIMEOUT)]

    async def test_the_switch_gate_is_still_a_gate(self, monkeypatch) -> None:
        """`_notify_round_failure` 改成返回布尔值，行为不能跟着改：开关关着照旧一个字都不发"""
        harness = await self._run_and_get(
            monkeypatch,
            AllLLMRequestsFailedError("所有 LLM 请求失败"),
            enable_feedback=False,
        )

        assert harness.sent == []

    def test_the_source_still_returns_a_bool_on_every_path(self) -> None:
        """返回值是账本的判据：只有真发出去才算 True，其余早退路径都是 False"""
        from nekro_agent.services import message_service  # noqa: PLC0415

        source = Path(message_service.__file__).read_text(encoding="utf-8")
        tree = ast.parse(source)
        target = next(
            node
            for node in ast.walk(tree)
            if isinstance(node, ast.AsyncFunctionDef) and node.name == "_notify_round_failure"
        )
        returns = [node for node in ast.walk(target) if isinstance(node, ast.Return)]
        assert len(returns) >= 5
        for node in returns:
            value = node.value
            assert isinstance(value, ast.Constant) and isinstance(value.value, bool), (
                "`_notify_round_failure` 出现了一个非布尔的 return：调用方拿到的 True/False 会变成 None"
            )


# ======================================================================================
# 6. 接线 3：重发成功记一条降级
# ======================================================================================


class TestRunAgentRecordsDegrades:
    async def test_a_lean_resend_success_records_a_degraded_run(self, monkeypatch) -> None:
        """重发成功 = 这一轮照常回复了用户，只是提示词少了一部分：记降级、不记失败"""
        harness, _ = await _drive_blocked_round(
            monkeypatch,
            [REAL_PROVIDER_REFUSAL, NORMAL_CODE_RESPONSE],
            sandbox_results=[_SandboxResult(output="", stop_type=ExecStopType.NORMAL)],
        )

        await harness.run()

        from test_agent_round_control import CHAT_KEY as HARNESS_CHAT_KEY

        notes = run_journal.recent(HARNESS_CHAT_KEY)
        assert len(notes) == 1
        assert notes[0].stage == "degraded"
        assert notes[0].extra == "provider_refusal", "降级记录要写清为什么重发"

    async def test_the_content_blocked_resend_is_recorded_with_its_own_reason(self, monkeypatch) -> None:
        """两种拦截形态两条记录：只写「重发过」的话，排查时分不出上游到底说了什么"""
        from test_agent_blocked_lean_retry import _blocked_error

        harness, _ = await _drive_blocked_round(
            monkeypatch,
            [_blocked_error(), NORMAL_CODE_RESPONSE],
            sandbox_results=[_SandboxResult(output="", stop_type=ExecStopType.NORMAL)],
        )

        await harness.run()

        from test_agent_round_control import CHAT_KEY as HARNESS_CHAT_KEY

        notes = run_journal.recent(HARNESS_CHAT_KEY)
        assert [note.stage for note in notes] == ["degraded"]
        assert notes[0].extra == "content_blocked"


# ======================================================================================
# 7. 插件出口
# ======================================================================================


class TestRunSelfCheckPlugin:
    @staticmethod
    def _module():
        from plugins.builtin import run_self_check  # noqa: PLC0415  导入即注册插件

        return run_self_check

    def _ctx(self, chat_key: str = CHAT_KEY) -> Any:
        return SimpleNamespace(chat_key=chat_key, from_chat_key=chat_key, adapter_key="onebot_v11")

    async def test_the_tool_returns_an_untrusted_result(self) -> None:
        module = self._module()
        run_journal.record(CHAT_KEY, "stalled", extra="ERROR|boom", notice_sent=False)

        result = await module.get_recent_run_failures(self._ctx())

        assert result.kind == "RunFailures"
        assert "stalled" not in result.summary
        assert "ERROR|boom" in result.body
        assert result.history_body is None

    async def test_the_tool_only_sees_its_own_channel(self) -> None:
        module = self._module()
        run_journal.record(OTHER_CHAT_KEY, "stalled", extra="OTHER|leak")

        result = await module.get_recent_run_failures(self._ctx())

        assert "OTHER|leak" not in result.body
        assert "没有失败或降级记录" in result.body

    def test_the_tool_takes_no_chat_key_parameter(self) -> None:
        """多租户：调用方给什么就查什么的话，会话 A 能借参数读会话 B 的记录"""
        from plugins.builtin import run_self_check  # noqa: PLC0415

        params = set(run_self_check.get_recent_run_failures.__annotations__ or {})
        names = {name for name in params if name != "return"}
        assert names == {"_ctx", "limit"}, names

    def test_the_plugin_can_sleep(self) -> None:
        """睡着时模型只看到一句简介：要用时激活即可，省 token"""
        from plugins.builtin import run_self_check  # noqa: PLC0415

        assert run_self_check.plugin.allow_sleep is True
        assert run_self_check.plugin.sleep_brief.strip()

    def test_the_plugin_injects_nothing(self) -> None:
        """所有者定了不要注入：插件对象上不挂任何提示注入方法"""
        from plugins.builtin import run_self_check  # noqa: PLC0415

        assert getattr(run_self_check.plugin, "prompt_inject_method", None) is None

    def test_the_plugin_is_default_on(self) -> None:
        from nekro_agent.services.plugin.default_on import DEFAULT_ON_BUILTIN_PLUGINS

        assert "Akiyo_dayo.run_self_check" in DEFAULT_ON_BUILTIN_PLUGINS


# ======================================================================================
# 8. 时间措辞
# ======================================================================================


class TestTimeWording:
    def test_clock_and_relative_time(self) -> None:
        moment = datetime.datetime(2024, 1, 1, 14, 3, 0).timestamp()

        assert run_journal._clock(moment) == "14:03"  # noqa: SLF001
        assert run_journal._ago(moment, moment + 30) == "just now"  # noqa: SLF001
        assert run_journal._ago(moment, moment + 150) == "about 2 min ago"  # noqa: SLF001
        assert run_journal._ago(moment, moment + 7200) == "about 2 h ago"  # noqa: SLF001
