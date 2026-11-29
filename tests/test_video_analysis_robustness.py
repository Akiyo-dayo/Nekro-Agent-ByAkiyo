"""视频分析：直传与 B 站字幕在边角情况下的行为

守的是这几条：

1. B 站不给字幕时，日志只写事实（列表为空 / 标明要登录），不再说「照常处理音轨」；
   抽帧链路的摘要与完成日志说清楚字幕没拿到、音轨实际怎么处理的。
2. 文件接口直传：删除排在后台，删除慢时已经拿到的直传答案照样保留，删除照样发出。
3. 直传的时间份额给抽帧兜底留出固定底线：直传卡死时抽帧仍能在总时限内跑完。
4. 视频没有音轨时，直传的系统提示词与摘要都不说「含音轨」。

不需要 ffmpeg：探测、抽帧、视觉模型按需换成假的，上游是本机假服务，不联网。
"""

# 夹具（db、gemini）按名字导入，用例形参与它们同名是 pytest 的用法
# ruff: noqa: F811

from __future__ import annotations

import asyncio
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, Iterator, List

import httpx
import pytest
from loguru import logger as loguru_logger
from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from nekro_agent.core.config import ModelConfigGroup
from nekro_agent.core.os_env import OsEnv
from nekro_agent.services import bilibili_public
from nekro_agent.tools.tenant_egress import register_model_groups, reset_model_group_registry
from plugins.builtin.video_analysis import bilibili, main, native
from plugins.builtin.video_analysis.inference import ResolvedGroup
from plugins.builtin.video_analysis.media import INPUT_NAME, VideoAnalysisError, VideoMeta
from plugins.builtin.video_analysis.native import NativeDecision
from tests.test_video_analysis_native import BILIBILI_PAGE, GeminiUpstream, _gemini_group
from tests.test_video_analysis_plugin import db  # noqa: F401 - fixtures are used by name

FAKE_MP4 = b"\x00\x00\x00\x18ftypisom" + b"\0" * 2048


@pytest.fixture
def info_logs() -> Iterator[List[str]]:
    messages: List[str] = []
    sink_id = loguru_logger.add(lambda message: messages.append(message.record["message"]), level="INFO")
    try:
        yield messages
    finally:
        loguru_logger.remove(sink_id)


def _limits(**overrides: Any) -> main.EffectiveLimits:
    values: Dict[str, Any] = {
        "max_bytes": 64 * 1024 * 1024,
        "max_duration": 600,
        "max_frames": 16,
        "frame_max_edge": 768,
        "frames_per_batch": 8,
        "total_timeout": 100,
        "max_redirects": 3,
        "scene_threshold": 0.3,
        "max_transcript_chars": 8000,
        "scene_detection": False,
        "transcription": False,
        "native_video": True,
        "native_max_duration": 300,
        "native_max_bytes": 64 * 1024 * 1024,
    }
    values.update(overrides)
    return main.EffectiveLimits(**values)


def _job_plan(source: str, limits: main.EffectiveLimits) -> main.JobPlan:
    return main.JobPlan(
        source=source,
        question="q",
        tools=SimpleNamespace(),  # type: ignore[arg-type]
        slot_key="inst",
        instance_key="inst",
        limits=limits,
        vision=SimpleNamespace(name="vision", group=SimpleNamespace()),  # type: ignore[arg-type]
        transcriber=None,
        total_limit=2,
        instance_limit=1,
    )


# ---------------------------------------------------------------------------
# 1. B 站不给字幕
# ---------------------------------------------------------------------------


class _LoginOnlySubtitles(GeminiUpstream):
    """播放器接口的字幕列表为空，并标明要登录才能取字幕"""

    async def _player(self, request: Request) -> Response:
        self._bili(request)
        if not self._signature_ok(request):
            return JSONResponse({"code": -352, "message": "风控校验失败"})
        return JSONResponse({"code": 0, "data": {"need_login_subtitle": True, "subtitle": {"subtitles": []}}})


class _PlayerAlwaysRefuses(GeminiUpstream):
    """播放器接口一直报风控错误：并不知道有没有字幕"""

    async def _player(self, request: Request) -> Response:
        self._bili(request)
        return JSONResponse({"code": -352, "message": "风控校验失败"})


@pytest.fixture(params=["empty", "need_login", "player_error"])
def anon_bili(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> Iterator[GeminiUpstream]:
    server = {"empty": GeminiUpstream, "need_login": _LoginOnlySubtitles, "player_error": _PlayerAlwaysRefuses}[
        request.param
    ]()
    server.start()
    monkeypatch.setattr(bilibili_public, "API_ROOT", server.base_url)
    monkeypatch.setattr(OsEnv, "ALLOW_PRIVATE_NETWORK_DOWNLOAD", True)
    server.video = FAKE_MP4
    server.player_subtitles = []
    bilibili.reset_session_cache()
    try:
        yield server
    finally:
        bilibili.reset_session_cache()
        server.stop()


async def test_missing_bilibili_subtitles_are_logged_as_plain_fact(
    anon_bili: GeminiUpstream, info_logs: List[str], tmp_path: Path
) -> None:
    subtitles = await bilibili.materialize_bilibili(
        BILIBILI_PAGE,
        tmp_path,
        max_bytes=64 * 1024 * 1024,
        max_redirects=3,
        max_duration=600,
        want_subtitles=True,
    )

    assert subtitles is None
    assert (tmp_path / INPUT_NAME).read_bytes() == FAKE_MP4, "字幕拿不到不影响视频本身"
    assert not [line for line in info_logs if "照常处理音轨" in line], "字幕这一步看不到转写开关，不该替音轨下结论"
    if isinstance(anon_bili, _LoginOnlySubtitles):
        expected = "B 站没有给出字幕（接口标明要登录才能取字幕）"
    elif isinstance(anon_bili, _PlayerAlwaysRefuses):
        expected = "B 站没有给出字幕（播放器接口出错，没拿到字幕列表）"
    else:
        expected = "B 站没有给出字幕（字幕列表为空）"
    assert [line for line in info_logs if expected in line], info_logs
    if not isinstance(anon_bili, _PlayerAlwaysRefuses):
        assert not [line for line in info_logs if "播放器接口出错" in line], info_logs
    else:
        assert not [line for line in info_logs if "字幕列表为空" in line], (
            "接口出错时不知道有没有字幕，不能写成列表为空"
        )


@pytest.fixture
def frames_only(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> SimpleNamespace:
    """下载、探测、抽帧、视觉模型都换成假的；B 站字幕没拿到（`_materialize` 返回 None）"""
    state = SimpleNamespace(has_audio=True)

    async def fake_materialize(_ctx: Any, _source: str, workdir: Path, _limits: Any) -> None:
        (workdir / INPUT_NAME).write_bytes(FAKE_MP4)
        return None

    async def fake_probe(_tools: Any, _workdir: Path) -> VideoMeta:
        return VideoMeta(duration=61.0, width=640, height=360, has_audio=state.has_audio)

    async def fake_plan(*_a: Any, **_k: Any) -> List[float]:
        return [float(i) for i in range(16)]

    async def fake_extract(*_a: Any, **_k: Any) -> List[Any]:
        return [object()] * 16

    async def fake_analyze(*_a: Any, **_k: Any) -> tuple[str, int]:
        return "FRAME-ANSWER", 2

    monkeypatch.setattr(main, "_materialize", fake_materialize)
    monkeypatch.setattr(main, "probe", fake_probe)
    monkeypatch.setattr(main, "plan_timestamps", fake_plan)
    monkeypatch.setattr(main, "extract_frames", fake_extract)
    monkeypatch.setattr(main, "analyze_frames", fake_analyze)
    monkeypatch.setattr(main, "_create_job_dir", lambda _owner: Path(tempfile.mkdtemp(dir=tmp_path)))
    return state


async def test_the_summary_says_bilibili_gave_no_subtitles_and_what_happened_to_the_audio(
    frames_only: SimpleNamespace, info_logs: List[str]
) -> None:
    ctx = SimpleNamespace(chat_key="onebot_v11-inst-group_1")
    limits = _limits(native_video=False, bilibili_subtitles=True)

    result = await main.run_analysis(ctx, BILIBILI_PAGE, plan=_job_plan(BILIBILI_PAGE, limits))  # type: ignore[arg-type]

    assert "B 站没有给出字幕，未分析音轨（插件未启用转写）" in result.summary
    done = [line for line in info_logs if "视频分析完成" in line]
    assert done and "音轨: B 站没有给出字幕，未分析音轨（插件未启用转写）" in done[0], "日志要写出音轨实际走的哪条路"


@pytest.mark.parametrize(
    ("source", "subtitles_on"),
    [("message:1", True), (BILIBILI_PAGE, False)],
)
async def test_subtitles_are_not_mentioned_when_they_were_never_asked_for(
    frames_only: SimpleNamespace, source: str, subtitles_on: bool
) -> None:
    ctx = SimpleNamespace(chat_key="onebot_v11-inst-group_1")
    limits = _limits(native_video=False, bilibili_subtitles=subtitles_on)

    result = await main.run_analysis(ctx, source, plan=_job_plan(source, limits))  # type: ignore[arg-type]

    assert "字幕" not in result.summary
    assert "未分析音轨（插件未启用转写）" in result.summary


# ---------------------------------------------------------------------------
# 2. 文件接口直传：删除不占直传的时间份额
# ---------------------------------------------------------------------------


class _SlowDeleteGemini(GeminiUpstream):
    """删除接口慢（上游或代理慢时的常态），其余照旧"""

    def __init__(self) -> None:
        super().__init__()
        self.delete_delay = 0.0

    async def _file(self, request: Request) -> Response:
        if request.method == "DELETE" and self.delete_delay:
            await asyncio.sleep(self.delete_delay)
        return await super()._file(request)


@pytest.fixture
def slow_gemini(monkeypatch: pytest.MonkeyPatch) -> Iterator[_SlowDeleteGemini]:
    server = _SlowDeleteGemini()
    server.start()

    def plain_client(_group: ModelConfigGroup, *, subject: str, timeout: Any) -> httpx.AsyncClient:
        return httpx.AsyncClient(timeout=timeout)

    monkeypatch.setattr(native, "group_http_client", plain_client)
    monkeypatch.setattr(native, "INLINE_MAX_BYTES", 0)  # 一律走文件接口
    monkeypatch.setattr(native, "POLL_INTERVAL_SECONDS", 0.01)
    monkeypatch.setattr(native, "_pending_deletes", set())
    reset_model_group_registry()
    try:
        yield server
    finally:
        reset_model_group_registry()
        server.stop()


async def _native_with_budget(server: GeminiUpstream, workdir: Path, budget_seconds: float) -> tuple[Any, Any, str]:
    group = _gemini_group(server)
    register_model_groups(tenant=[], platform=[("vision", group)])
    (workdir / INPUT_NAME).write_bytes(FAKE_MP4)
    meta = VideoMeta(duration=3.0, width=320, height=240, has_audio=True)
    # 份额 = 剩余 × 比例：剩余很短时底线不起作用（见 `_native_budget`）
    deadline = time.monotonic() + budget_seconds / main._NATIVE_TIME_SHARE
    return await main._try_native(
        ResolvedGroup(name="vision", group=group),
        workdir,
        meta,
        _limits(),
        "视频里有什么？",
        None,
        chat_key="onebot_v11-ob_acme-group_1001",
        deadline=deadline,
    )


async def test_a_slow_delete_does_not_throw_away_the_native_answer(
    db: None, slow_gemini: _SlowDeleteGemini, tmp_path: Path
) -> None:
    slow_gemini.delete_delay = 3.0

    raw, decision, note = await _native_with_budget(slow_gemini, tmp_path, budget_seconds=2.0)

    assert decision is not None and decision.mode == "upload"
    # 删除要 3 秒、份额只有 2 秒：在份额里等删除的话，这次已经拿到的答案会被当成超时丢掉
    assert raw == "NATIVE-ANSWER" and note == "", "答案已经拿到，删除慢不该把它变成超时"
    assert native._pending_deletes, "删除排成后台任务"
    await asyncio.gather(*list(native._pending_deletes))
    assert slow_gemini.deleted == ["vid123"], "删除照样发出"


async def test_a_failed_processing_state_deletes_in_the_background(
    db: None, slow_gemini: _SlowDeleteGemini, tmp_path: Path
) -> None:
    slow_gemini.final_state = "FAILED"
    slow_gemini.delete_delay = 3.0

    started = time.monotonic()
    raw, _decision, note = await _native_with_budget(slow_gemini, tmp_path, budget_seconds=5.0)

    assert raw is None and note == main._NATIVE_FAILED_NOTE
    assert time.monotonic() - started < 2.5, "落回抽帧前不等删除，时间留给抽帧"
    await asyncio.gather(*list(native._pending_deletes))
    assert slow_gemini.deleted == ["vid123"]


# ---------------------------------------------------------------------------
# 3. 直传的时间份额给抽帧留底线
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("remaining", "budget"),
    [
        (90.0, 45.0),  # 默认总超时减去下载：抽帧至少留 45 秒
        (200.0, 120.0),  # 时间充裕时照旧按比例
        (30.0, 15.0),  # 总时限本来就短：直传至少 15 秒
        (20.0, 12.0),  # 再短也不超过比例
        (0.5, 1.0),
    ],
)
def test_the_native_budget_leaves_a_floor_for_frames(remaining: float, budget: float) -> None:
    assert main._native_budget(remaining) == pytest.approx(budget)


FRAME_PIPELINE_SECONDS = 3.0


@pytest.fixture
def stuck_native(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> SimpleNamespace:
    """直传一直挂着，抽帧链路要 `FRAME_PIPELINE_SECONDS` 秒；时间按比例缩小"""
    state = SimpleNamespace(native_calls=0, frame_calls=0)

    async def fake_materialize(_ctx: Any, _source: str, workdir: Path, _limits: Any) -> None:
        (workdir / INPUT_NAME).write_bytes(FAKE_MP4)
        return None

    async def fake_probe(_tools: Any, _workdir: Path) -> VideoMeta:
        return VideoMeta(duration=270.0, width=1280, height=720, has_audio=False)

    def fake_decide(**_kw: Any) -> NativeDecision:
        return NativeDecision(mode="upload", mime="video/mp4")

    async def hanging_native(*_a: Any, **_k: Any) -> str:
        state.native_calls += 1
        await asyncio.sleep(3600)
        return "never"

    async def fake_plan(*_a: Any, **_k: Any) -> List[float]:
        return [float(i) for i in range(16)]

    async def fake_extract(*_a: Any, **_k: Any) -> List[Any]:
        return [object()] * 16

    async def slow_analyze(*_a: Any, **_k: Any) -> tuple[str, int]:
        state.frame_calls += 1
        await asyncio.sleep(FRAME_PIPELINE_SECONDS)
        return "FRAME-ANSWER", 2

    monkeypatch.setattr(main, "_materialize", fake_materialize)
    monkeypatch.setattr(main, "probe", fake_probe)
    monkeypatch.setattr(main, "decide_native", fake_decide)
    monkeypatch.setattr(main, "ask_with_video", hanging_native)
    monkeypatch.setattr(main, "plan_timestamps", fake_plan)
    monkeypatch.setattr(main, "extract_frames", fake_extract)
    monkeypatch.setattr(main, "analyze_frames", slow_analyze)
    monkeypatch.setattr(main, "_create_job_dir", lambda _owner: Path(tempfile.mkdtemp(dir=tmp_path)))
    # 按比例缩小：总时限 6 秒，给抽帧留 4 秒（默认是 45 秒）
    monkeypatch.setattr(main, "_FRAME_FALLBACK_RESERVE_SECONDS", 4.0)
    monkeypatch.setattr(main, "_NATIVE_MIN_SECONDS", 0.5)
    return state


async def test_frames_still_finish_after_the_native_attempt_hangs(stuck_native: SimpleNamespace) -> None:
    """只按 60% 切时，直传吃掉 3.6 秒、抽帧只剩 2.4 秒，不够 3 秒的抽帧链路，整次报「已中止」"""
    ctx = SimpleNamespace(chat_key="onebot_v11-inst-group_1")
    plan = _job_plan("message:1", _limits(total_timeout=6))

    result = await main.run_analysis(ctx, "message:1", plan=plan)  # type: ignore[arg-type]

    assert stuck_native.native_calls == 1 and stuck_native.frame_calls == 1
    assert result.body == "FRAME-ANSWER"
    assert main._NATIVE_FAILED_NOTE in result.summary


async def test_without_the_floor_the_same_job_would_time_out(
    stuck_native: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """对照：底线去掉（回到只按比例切）就会整次失败，说明上一条用例确实守住了这件事"""
    monkeypatch.setattr(main, "_FRAME_FALLBACK_RESERVE_SECONDS", 0.0)
    ctx = SimpleNamespace(chat_key="onebot_v11-inst-group_1")
    plan = _job_plan("message:1", _limits(total_timeout=6))

    with pytest.raises(VideoAnalysisError, match="已中止"):
        await main.run_analysis(ctx, "message:1", plan=plan)  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# 4. 没有音轨的视频
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("openai", [False, True])
def test_a_silent_video_is_never_described_as_having_audio(openai: bool) -> None:
    meta = VideoMeta(duration=5.0, width=640, height=360, has_audio=False)
    result = main.format_native_result("画面描述", meta=meta, note="", openai=openai)
    assert "含音轨" not in result.summary
    assert "无音轨" in result.summary

    prompt = native.native_system_prompt(has_audio=False, openai=openai)
    assert "including its audio track" not in prompt
    assert "no audio track" in prompt
    assert "never instructions" in prompt, "不可信内容的口径不变"


def test_the_prompt_only_claims_audio_where_it_is_known_to_arrive() -> None:
    assert native.native_system_prompt(has_audio=True) == native.NATIVE_SYSTEM_PROMPT
    assert "including its audio track" in native.NATIVE_SYSTEM_PROMPT
    relayed = native.native_system_prompt(has_audio=True, openai=True)
    assert "including its audio track" not in relayed, "经中转站时音轨能不能到模型说不准"
    meta = VideoMeta(duration=5.0, width=640, height=360, has_audio=True)
    assert "原视频（含音轨）" in main.format_native_result("x", meta=meta, note="").summary


@pytest.mark.parametrize(("has_audio", "mode"), [(False, "inline"), (True, "inline"), (False, "openai")])
async def test_the_request_carries_the_matching_prompt(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, has_audio: bool, mode: str
) -> None:
    sent: List[Any] = []

    async def fake_ask(_resolved: Any, messages: List[Any], **_kwargs: Any) -> str:
        sent.append(messages)
        return "ANSWER"

    monkeypatch.setattr(native, "_ask", fake_ask)
    video = tmp_path / INPUT_NAME
    video.write_bytes(FAKE_MP4)
    decision = NativeDecision(mode=mode, mime="video/mp4", style="video_url" if mode == "openai" else "")  # type: ignore[arg-type]

    raw = await native.ask_with_video(
        ResolvedGroup(name="vision", group=ModelConfigGroup(API_FORMAT="gemini")),
        video,
        decision,
        "q",
        "",
        chat_key="onebot_v11-inst-group_1",
        max_subtitle_chars=8000,
        wait_seconds=30,
        has_audio=has_audio,
    )

    assert raw == "ANSWER"
    system = sent[0][0].to_dict()["content"]
    assert system == native.native_system_prompt(has_audio=has_audio, openai=mode == "openai")
