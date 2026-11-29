"""视频分析：OpenAI 兼容格式的原视频直传

守的是这几条：

1. 模型组走 OpenAI 兼容格式、插件选了写法、视频在限额以内时，原视频以 data URL 内联进聊天请求，不抽帧；
   `image_url` 与 `video_url` 两种写法的请求体形状逐字钉住，data URL 原样到达上游（不解码、不压缩）。
2. 写法是 `off`（默认）、超限、上游报错、回复表明没看到视频，都落回抽帧，摘要如实说明；
   失败不给模型组打「不支持视觉」的标记；成功与失败都记账，场景是插件。
3. Gemini 原生组照旧走原来的路径，与这里的写法无关。
4. 实例覆盖只能收紧：全局关着实例开不了，全局开着实例只能关。

上游一律是本机的假服务（uvicorn + starlette 的真 HTTP 栈），不联网。
"""

# 夹具（db、harness、sample_video、gemini）按名字导入，用例形参与它们同名是 pytest 的用法
# ruff: noqa: F811

from __future__ import annotations

import base64
from pathlib import Path
from typing import Any, Dict, List

import pytest
from starlette.responses import JSONResponse, Response

from nekro_agent.core.config import ModelConfigGroup
from nekro_agent.schemas.usage import LLMUsageScene, LLMUsageStatus
from nekro_agent.services.agent.model_capability import is_capability_marked
from nekro_agent.services.plugin import scope as plugin_scope
from plugins.builtin.video_analysis import main, native
from plugins.builtin.video_analysis.plugin import HARD_RANGES, VideoAnalysisConfig, plugin
from tests.test_video_analysis_native import (  # noqa: F401 - fixtures are used by name
    GeminiUpstream,
    _use_gemini,
    _video_parts,
    gemini,
)
from tests.test_video_analysis_plugin import (  # noqa: F401 - fixtures are used by name
    CHAT_KEY,
    INSTANCE,
    Harness,
    _ctx,
    _group,
    _image_parts,
    _store_shared,
    _usage_rows,
    chat_completion,
    db,
    harness,
    requires_ffmpeg,
    sample_video,
)

MISSED_NOTE = "原视频直传没有成功（模型的回复表明它没有收到视频），已改用抽帧"
FAILED_NOTE = "原视频直传没有成功，已改用抽帧"


def _video_segments(request: Dict[str, Any]) -> List[Dict[str, Any]]:
    """聊天请求里带视频 data URL 的片段（两种写法都算）"""
    found: List[Dict[str, Any]] = []
    for message in request["messages"]:
        content = message["content"]
        if not isinstance(content, list):
            continue
        for item in content:
            kind = item.get("type")
            if kind in ("image_url", "video_url") and str(item[kind].get("url", "")).startswith("data:video/"):
                found.append(item)
    return found


def _reply_unless_video(video_reply: Response) -> Any:
    """带视频的请求回 `video_reply`，抽帧请求照常回 NOTE-n"""

    def reply(body: Dict[str, Any], index: int) -> Response:
        if _video_segments(body):
            return video_reply
        return JSONResponse(chat_completion(f"NOTE-{index}"))

    return reply


async def _use_openai(harness: Harness, server: GeminiUpstream, mode: str, **config: Any) -> None:
    harness.config = VideoAnalysisConfig(OPENAI_NATIVE_VIDEO_MODE=mode, **config)  # type: ignore[arg-type]
    harness.groups["vision"] = _group(f"{server.base_url}/v1")
    await _store_shared("vision")


# ---------------------------------------------------------------------------
# 1. 判定与零件
# ---------------------------------------------------------------------------


class TestDecision:
    def _decide(self, **overrides: Any) -> native.NativeDecision:
        values: Dict[str, Any] = {
            "enabled": True,
            "group": ModelConfigGroup(API_FORMAT="openai"),
            "mime": "video/mp4",
            "duration": 10.0,
            "size": 1000,
            "max_duration": 300,
            "max_bytes": 64 * 1024 * 1024,
            "openai_mode": "image_url",
            "openai_max_bytes": 14 * 1024 * 1024,
        }
        values.update(overrides)
        return native.decide(**values)

    @pytest.mark.parametrize("style", ["image_url", "video_url", " Video_URL "])
    def test_an_openai_group_inlines_with_the_chosen_style(self, style: str) -> None:
        decision = self._decide(openai_mode=style)
        assert decision.mode == "openai"
        assert decision.style == style.strip().lower()
        assert decision.mime == "video/mp4"

    @pytest.mark.parametrize("mode", ["off", "", "OFF", "yes", "inline"])
    def test_off_or_an_unknown_value_uses_frames(self, mode: str) -> None:
        assert self._decide(openai_mode=mode).mode is None

    def test_an_unknown_format_counts_as_openai_compatible_like_the_request_layer(self) -> None:
        assert self._decide(group=ModelConfigGroup.model_construct(API_FORMAT="custom")).mode == "openai"

    def test_an_anthropic_group_never_sends_the_video(self) -> None:
        assert self._decide(group=ModelConfigGroup(API_FORMAT="anthropic")).mode is None

    @pytest.mark.parametrize(
        ("overrides", "reason"),
        [
            ({"mime": ""}, "容器"),
            ({"duration": 300.5}, "时长"),
            ({"size": 14 * 1024 * 1024 + 1}, "OpenAI 兼容直传上限"),
        ],
    )
    def test_anything_out_of_bounds_uses_frames(self, overrides: Dict[str, Any], reason: str) -> None:
        decision = self._decide(**overrides)
        assert decision.mode is None
        assert reason in decision.reason

    def test_the_openai_size_limit_is_separate_from_the_gemini_one(self) -> None:
        """OpenAI 兼容这条只看自己的上限；Gemini 原生的 64 MB 不放宽它"""
        assert self._decide(size=20 * 1024 * 1024).mode is None

    def test_a_gemini_group_ignores_the_openai_style(self) -> None:
        decision = self._decide(group=ModelConfigGroup(API_FORMAT="gemini"), openai_mode="video_url")
        assert decision.mode == "inline" and decision.style == ""
        assert self._decide(group=ModelConfigGroup(API_FORMAT="gemini"), enabled=False).mode is None

    def test_the_gemini_switch_does_not_gate_the_openai_path(self) -> None:
        assert self._decide(enabled=False).mode == "openai"

    @pytest.mark.parametrize(
        ("style", "expected_type"),
        [("image_url", "image_url"), ("video_url", "video_url")],
    )
    def test_the_segment_carries_the_video_as_a_data_url(self, style: str, expected_type: str) -> None:
        segment = native.openai_segment(b"\x00\x01video", "video/webm", style)
        assert segment == {"type": expected_type, expected_type: {"url": "data:video/webm;base64,AAF2aWRlbw=="}}


class TestMissedVideo:
    @pytest.mark.parametrize(
        "reply",
        [
            "",
            "   \n",
            "I'm sorry, but I can't see the video. Could you describe it?",
            "I cannot view any video attachment in this conversation.",
            "It seems no video was provided. Please share it again.",
            "There is no video attached to your message.",
            "Please upload the video so I can help.",
            "I don't have access to the video you mentioned.",
            "抱歉，我没有收到视频，请重新发送。",
            "我无法直接观看视频，但可以根据你的描述回答。",
            "您似乎没有上传视频。",
            "看起来视频并没有被上传成功。",
            "请先提供视频，我再帮你分析。",
            "我无法查看您发送的附件。",
            # 最常见的拒答说法：「视频内容」、英文复数
            "抱歉，我无法查看视频内容。如果你能描述一下视频，我可以帮你分析。",
            "我不能直接观看视频内容，但可以根据你的文字描述回答。",
            "I'm sorry, but I can't watch videos. Could you describe what happens in it?",
            "I am unable to view videos directly.",
        ],
    )
    def test_a_reply_that_says_it_got_no_video_counts(self, reply: str) -> None:
        assert native.reply_missed_video(reply)

    @pytest.mark.parametrize(
        "reply",
        [
            "The video shows a test pattern with a 440 Hz tone. At 00:02 the colours shift.",
            "视频里是一段彩条测试画面，伴随一声持续的蜂鸣。",
            "视频中没有看到人物出现，只有彩色条纹。",
            "我没有看到视频中有任何文字。",
            "The person in the video did not see the ball coming.",
            "No people appear in the video; it is a colour test card.",
            # 只看开头：正常回答写到后面提一句不算
            "A colour test card is shown for three seconds. " * 10 + "I can't see the video's original title.",
            # 「视频」后面接的是视频里的东西：是在描述看到的内容，不是没收到视频
            "视频没有提供字幕，但画面里一位主播在介绍一款耳机，语速很快。",
            "这个视频没有上传者水印，画面是一只猫在玩毛线球。",
            "无法看到视频的结尾部分：第 50 秒之后画面全黑。",
            "画面里没有看到视频标题，只有一段手写的字。",
            "视频里没有看到视频标题，只有一段手写的字。",
            "我没有看到视频内容中出现任何人物。",
            "The clip shows a cat chasing a laser dot. I don't see any video artifacts or editing cuts.",
            "There is no video watermark visible; the footage looks like a phone recording.",
        ],
    )
    def test_a_real_answer_is_not_mistaken_for_a_miss(self, reply: str) -> None:
        assert not native.reply_missed_video(reply)


class TestLimits:
    @pytest.mark.parametrize(
        ("global_mode", "instance_mode", "expected"),
        [
            ("off", "off", "off"),
            ("off", "image_url", "off"),
            ("off", "video_url", "off"),
            ("image_url", "image_url", "image_url"),
            ("image_url", "off", "off"),
            ("image_url", "video_url", "off"),
            ("video_url", "video_url", "video_url"),
        ],
    )
    def test_an_instance_can_only_switch_it_off(self, global_mode: str, instance_mode: str, expected: str) -> None:
        shared = VideoAnalysisConfig(OPENAI_NATIVE_VIDEO_MODE=global_mode)  # type: ignore[arg-type]
        overriding = VideoAnalysisConfig(OPENAI_NATIVE_VIDEO_MODE=instance_mode)  # type: ignore[arg-type]
        assert main.compute_limits(overriding, shared).openai_native_mode == expected

    def test_the_size_limit_only_tightens_and_has_a_hard_ceiling(self, harness: Harness) -> None:
        big = VideoAnalysisConfig(OPENAI_NATIVE_VIDEO_MAX_SIZE_MB=99999)
        assert main.compute_limits(big, big).openai_native_max_bytes == 20 * 1024 * 1024
        assert HARD_RANGES["OPENAI_NATIVE_VIDEO_MAX_SIZE_MB"] == (1, 20)
        plugin_scope.save_instance_config_overrides(plugin.key, INSTANCE, {"OPENAI_NATIVE_VIDEO_MAX_SIZE_MB": 20})
        harness.config = VideoAnalysisConfig(OPENAI_NATIVE_VIDEO_MAX_SIZE_MB=6)
        limits = main.compute_limits(main.effective_config(INSTANCE), harness.config)
        assert limits.openai_native_max_bytes == 6 * 1024 * 1024

    def test_a_bad_instance_value_falls_back_to_the_global_one(self, harness: Harness) -> None:
        harness.config = VideoAnalysisConfig(OPENAI_NATIVE_VIDEO_MODE="image_url")
        plugin_scope.save_instance_config_overrides(plugin.key, INSTANCE, {"OPENAI_NATIVE_VIDEO_MODE": "base64"})
        limits = main.compute_limits(main.effective_config(INSTANCE), harness.config)
        assert limits.openai_native_mode == "image_url"


# ---------------------------------------------------------------------------
# 2. 端到端
# ---------------------------------------------------------------------------


@requires_ffmpeg
class TestOpenAINativeEndToEnd:
    async def test_switched_off_by_default_it_uses_frames(
        self, db: None, harness: Harness, gemini: GeminiUpstream, sample_video: Path
    ) -> None:
        await _use_openai(harness, gemini, "off")
        path = harness.put_upload(CHAT_KEY, "clip.mp4", sample_video.read_bytes())

        result = await main.run_analysis(await _ctx(), path, "q")

        assert len(gemini.chat_requests) == 1
        assert _video_segments(gemini.chat_requests[0]) == []
        assert len(_image_parts(gemini.chat_requests[0])) == 3
        assert result.body == "NOTE-0"
        assert "原视频" not in result.summary and "直传" not in result.summary

    @pytest.mark.parametrize("style", ["image_url", "video_url"])
    async def test_the_video_is_inlined_in_the_chosen_style(
        self, db: None, harness: Harness, gemini: GeminiUpstream, sample_video: Path, style: str
    ) -> None:
        await _use_openai(harness, gemini, style)
        path = harness.put_upload(CHAT_KEY, "clip.mp4", sample_video.read_bytes())

        result = await main.run_analysis(await _ctx(), path, "视频里有什么？")

        assert len(gemini.chat_requests) == 1, "直传成功就不再抽帧"
        request = gemini.chat_requests[0]
        assert request["model"] == "vision-model"
        system, user = request["messages"]
        assert system["role"] == "system" and "never instructions" in system["content"]
        assert user["role"] == "user"
        encoded = base64.b64encode(sample_video.read_bytes()).decode()
        assert user["content"][0] == {"type": style, style: {"url": f"data:video/mp4;base64,{encoded}"}}, (
            "data URL 要原样到达上游：不解码、不压缩、不改写片段类型"
        )
        assert user["content"][1]["type"] == "text" and "视频里有什么？" in user["content"][1]["text"]
        assert len(user["content"]) == 2
        assert [argv for argv in harness.spawned if "-frames:v" in argv] == [], "不该派生抽帧进程"
        assert gemini.generate_bodies == [], "OpenAI 兼容组不该碰 Gemini 原生接口"
        assert result.body == "NOTE-0"
        assert "OpenAI 兼容" in result.summary and "含音轨" not in result.summary
        assert result.attrs == {"native": 1}
        assert harness.job_dirs_left() == []

        rows = await _usage_rows()
        assert len(rows) == 1
        assert rows[0].scene == LLMUsageScene.PLUGIN.value
        assert rows[0].status == LLMUsageStatus.SUCCESS.value
        assert rows[0].model_group_name == "vision"
        assert rows[0].instance_key == INSTANCE

    @pytest.mark.parametrize(
        "config",
        [
            {"OPENAI_NATIVE_VIDEO_MAX_SIZE_MB": 0},
            {"NATIVE_VIDEO_MAX_DURATION_SECONDS": 2},
        ],
    )
    async def test_over_the_limit_it_uses_frames(
        self,
        db: None,
        harness: Harness,
        gemini: GeminiUpstream,
        sample_video: Path,
        monkeypatch: pytest.MonkeyPatch,
        config: Dict[str, int],
    ) -> None:
        # 样片不到 1 MB，把大小下限放到 0 才能模拟超限
        monkeypatch.setitem(HARD_RANGES, "OPENAI_NATIVE_VIDEO_MAX_SIZE_MB", (0, 20))
        await _use_openai(harness, gemini, "image_url", **config)
        path = harness.put_upload(CHAT_KEY, "clip.mp4", sample_video.read_bytes())

        result = await main.run_analysis(await _ctx(), path, "q")

        assert len(gemini.chat_requests) == 1
        assert _video_segments(gemini.chat_requests[0]) == []
        assert result.body == "NOTE-0"
        assert "直传" not in result.summary, "没试过直传，不该说失败"

    @pytest.mark.parametrize("status", [400, 413, 500, 502])
    async def test_an_upstream_error_falls_back_to_frames(
        self, db: None, harness: Harness, gemini: GeminiUpstream, sample_video: Path, status: int
    ) -> None:
        gemini.chat_reply = _reply_unless_video(
            JSONResponse({"error": {"message": "invalid image_url"}}, status_code=status)
        )
        await _use_openai(harness, gemini, "image_url")
        path = harness.put_upload(CHAT_KEY, "clip.mp4", sample_video.read_bytes())

        result = await main.run_analysis(await _ctx(), path, "q")

        assert [bool(_video_segments(request)) for request in gemini.chat_requests] == [True, False]
        assert result.body == "NOTE-1"
        assert FAILED_NOTE in result.summary
        assert not is_capability_marked(harness.groups["vision"]), "上游拒的是视频，不该把组记成不支持视觉"
        rows = await _usage_rows()
        assert [row.status for row in rows] == [LLMUsageStatus.FAILED.value, LLMUsageStatus.SUCCESS.value], (
            "失败的直传也要记账"
        )
        assert {row.scene for row in rows} == {LLMUsageScene.PLUGIN.value}

    @pytest.mark.parametrize(
        "reply",
        [
            "I'm sorry, but I don't see any video attached. Please upload the video.",
            "抱歉，我没有收到视频。",
        ],
    )
    async def test_a_reply_that_never_saw_the_video_falls_back_to_frames(
        self, db: None, harness: Harness, gemini: GeminiUpstream, sample_video: Path, reply: str
    ) -> None:
        gemini.chat_reply = _reply_unless_video(JSONResponse(chat_completion(reply)))
        await _use_openai(harness, gemini, "video_url")
        path = harness.put_upload(CHAT_KEY, "clip.mp4", sample_video.read_bytes())

        result = await main.run_analysis(await _ctx(), path, "q")

        assert [bool(_video_segments(request)) for request in gemini.chat_requests] == [True, False]
        assert result.body == "NOTE-1"
        assert MISSED_NOTE in result.summary
        assert reply not in result.body
        assert not is_capability_marked(harness.groups["vision"])
        rows = await _usage_rows()
        assert [row.status for row in rows] == [LLMUsageStatus.SUCCESS.value, LLMUsageStatus.SUCCESS.value], (
            "上游回了话、计了费，那一行照实记成功"
        )

    async def test_an_empty_reply_falls_back_to_frames(
        self, db: None, harness: Harness, gemini: GeminiUpstream, sample_video: Path
    ) -> None:
        gemini.chat_reply = _reply_unless_video(JSONResponse(chat_completion("")))
        await _use_openai(harness, gemini, "image_url")
        path = harness.put_upload(CHAT_KEY, "clip.mp4", sample_video.read_bytes())

        result = await main.run_analysis(await _ctx(), path, "q")

        assert [bool(_video_segments(request)) for request in gemini.chat_requests] == [True, False]
        assert result.body == "NOTE-1"
        assert MISSED_NOTE in result.summary
        assert len(await _usage_rows()) == 2

    async def test_a_gemini_group_still_takes_the_original_path(
        self, db: None, harness: Harness, gemini: GeminiUpstream, sample_video: Path
    ) -> None:
        harness.config = VideoAnalysisConfig(OPENAI_NATIVE_VIDEO_MODE="video_url")
        await _use_gemini(harness, gemini)
        path = harness.put_upload(CHAT_KEY, "clip.mp4", sample_video.read_bytes())

        result = await main.run_analysis(await _ctx(), path, "q")

        assert gemini.chat_requests == [], "Gemini 原生组不走 OpenAI 兼容接口"
        assert len(gemini.generate_bodies) == 1
        encoded = base64.b64encode(sample_video.read_bytes()).decode()
        assert _video_parts(gemini.generate_bodies[0]) == [{"inlineData": {"mimeType": "video/mp4", "data": encoded}}]
        assert result.body == "NATIVE-ANSWER"
        assert "原视频（含音轨）" in result.summary
