"""视频发送段（`PlatformSendSegmentType.VIDEO`）在各适配器上的行为

1. OneBot：物化到上传目录后发 `video` 消息段（`file://` 协议端可见路径，不用 base64）；
2. OneBot 发视频段失败（协议端不认、看不到路径）时退回按文件上传；
3. 没声明支持视频的适配器在通用消息服务那一处被换成 FILE 段，不会收到不认识的段类型；
4. `send_video_message`：视频 + 配文走同一套发送链路，聊天记录里视频记成文件段。
"""

from __future__ import annotations

import shutil
from pathlib import Path
from typing import Any, Iterator, List

import pytest

from nekro_agent.adapters.interface.schemas.platform import (
    PlatformSendRequest,
    PlatformSendResponse,
    PlatformSendSegment,
    PlatformSendSegmentType,
    video_segments_as_files,
)
from nekro_agent.core.os_env import OsEnv
from nekro_agent.schemas.agent_message import AgentMessageSegment, AgentMessageSegmentType
from nekro_agent.services.chat import universal_chat_service as ucs_module
from nekro_agent.services.chat.universal_chat_service import universal_chat_service

CHAT = "onebot_v11-inst1-group_123456"


@pytest.fixture
def video_file(tmp_path: Path) -> Path:
    path = tmp_path / "clip.mp4"
    path.write_bytes(b"\x00\x00\x00\x18ftypisom" + b"\0" * 64)
    return path


class TestOneBot:
    @pytest.fixture
    def adapter(self) -> Any:
        from nekro_agent.adapters.onebot_v11.adapter import OnebotV11Adapter

        return OnebotV11Adapter()

    @pytest.fixture
    def wire(self, monkeypatch: pytest.MonkeyPatch, adapter: Any, tmp_path: Path) -> Iterator[dict]:
        """协议端那一层换成记录器：发出去的消息、上传的文件、物化到的路径

        物化目标放在数据目录下（与真的 `copy_to_upload_dir` 一样），协议端挂载目录的换算才算得出来。
        """
        state: dict = {"messages": [], "files": [], "copied": [], "fail_video": False}
        uploads = Path(OsEnv.DATA_DIR) / "uploads" / f"media-fetch-test-{tmp_path.name}"
        uploads.mkdir(parents=True, exist_ok=True)

        async def fake_copy(file_path: str, file_name: str = "", use_suffix: str = "", from_chat_key: str = "") -> Any:
            target = uploads / file_name
            target.write_bytes(Path(file_path).read_bytes())
            state["copied"].append(str(target))
            return str(target), file_name

        async def fake_send_to_chat(chat_key: str, message: Any) -> str:
            if state["fail_video"] and any(seg.type == "video" for seg in message):
                if state["fail_video"] == "timeout":
                    from nonebot.exception import NetworkError

                    raise NetworkError("WebSocket call api timeout")
                from nonebot.adapters.onebot.v11.exception import ActionFailed

                raise ActionFailed(status="failed", retcode=1200, msg="protocol does not know video")
            state["messages"].append(message)
            return "4242"

        async def fake_send_files(chat_key: str, segments: List[PlatformSendSegment]) -> None:
            state["files"].extend(segment.file_path for segment in segments)

        async def fake_get_channel(*args: Any, **kwargs: Any) -> Any:
            from nekro_agent.models.db_chat_channel import DBChatChannel

            return DBChatChannel(chat_key=CHAT, channel_id="group_123456")

        async def fake_parse_at(text: str, db_chat_channel: Any) -> List[str]:
            return [text]

        monkeypatch.setattr("nekro_agent.models.db_chat_channel.DBChatChannel.get_channel", fake_get_channel)
        monkeypatch.setattr("nekro_agent.adapters.onebot_v11.adapter.parse_at_from_text", fake_parse_at)
        monkeypatch.setattr("nekro_agent.tools.common_util.copy_to_upload_dir", fake_copy)
        monkeypatch.setattr(adapter, "_send_to_chat", fake_send_to_chat)
        monkeypatch.setattr(adapter, "_send_files", fake_send_files)
        yield state
        shutil.rmtree(uploads, ignore_errors=True)

    async def test_declares_video_support(self, adapter: Any) -> None:
        assert adapter.supports_video_segments() is True

    async def test_a_video_segment_is_sent_as_a_playable_video(
        self, adapter: Any, wire: dict, video_file: Path
    ) -> None:
        response = await adapter.forward_message(
            PlatformSendRequest(
                chat_key=CHAT,
                segments=[PlatformSendSegment(type=PlatformSendSegmentType.VIDEO, file_path=str(video_file))],
            )
        )

        assert response.success and response.message_id == "4242"
        assert wire["files"] == [], "发视频成功就不再上传文件"
        (message,) = wire["messages"]
        (segment,) = list(message)
        assert segment.type == "video"
        expected = adapter._onebot_visible_path(Path(wire["copied"][0]))  # noqa: SLF001
        assert segment.data["file"] == f"file://{expected}", "物化到上传目录后给协议端可见的路径，不是 base64"
        assert not str(segment.data["file"]).startswith("base64://")

    async def test_a_failed_video_falls_back_to_a_file_upload(self, adapter: Any, wire: dict, video_file: Path) -> None:
        wire["fail_video"] = True

        response = await adapter.forward_message(
            PlatformSendRequest(
                chat_key=CHAT,
                segments=[
                    PlatformSendSegment(type=PlatformSendSegmentType.VIDEO, file_path=str(video_file)),
                    PlatformSendSegment(type=PlatformSendSegmentType.TEXT, content="配文"),
                ],
            )
        )

        assert response.success
        assert wire["files"] == wire["copied"], "退回按文件上传，传的是物化后的那份"
        # 配文照常作为文字发出
        assert [[seg.type for seg in message] for message in wire["messages"]] == [["text"]]

    async def test_a_timed_out_video_is_not_sent_again_as_a_file(
        self, adapter: Any, wire: dict, video_file: Path
    ) -> None:
        """调用超时时视频可能已经发出去了：不退回按文件再发一遍，免得群里出现两份"""
        from nonebot.exception import NetworkError

        wire["fail_video"] = "timeout"

        with pytest.raises(NetworkError):
            await adapter.forward_message(
                PlatformSendRequest(
                    chat_key=CHAT,
                    segments=[PlatformSendSegment(type=PlatformSendSegmentType.VIDEO, file_path=str(video_file))],
                )
            )

        assert wire["files"] == []


class _RecordingAdapter:
    """不声明视频支持的适配器替身（不继承 BaseAdapter：老的第三方适配器也没有这个方法）"""

    def __init__(self) -> None:
        self.requests: List[PlatformSendRequest] = []

    def supports_forward_segments(self) -> bool:
        return False

    async def forward_message(self, request: PlatformSendRequest) -> PlatformSendResponse:
        self.requests.append(request)
        return PlatformSendResponse(success=True, message_id="1")


class _VideoAdapter(_RecordingAdapter):
    def supports_video_segments(self) -> bool:
        return True


def test_other_builtin_adapters_do_not_claim_video_support() -> None:
    from nekro_agent.adapters.sse.adapter import SSEAdapter
    from nekro_agent.adapters.web.adapter import WebAdapter

    assert WebAdapter().supports_video_segments() is False
    assert SSEAdapter().supports_video_segments() is False


def test_video_segments_as_files_only_touches_video_segments(video_file: Path) -> None:
    text = PlatformSendSegment(type=PlatformSendSegmentType.TEXT, content="hi")
    plain = PlatformSendRequest(chat_key=CHAT, segments=[text])
    assert video_segments_as_files(plain) is plain, "没有视频段时原样返回"

    mixed = PlatformSendRequest(
        chat_key=CHAT,
        segments=[text, PlatformSendSegment(type=PlatformSendSegmentType.VIDEO, file_path=str(video_file))],
    )
    converted = video_segments_as_files(mixed)
    assert [segment.type for segment in converted.segments] == [
        PlatformSendSegmentType.TEXT,
        PlatformSendSegmentType.FILE,
    ]
    assert converted.segments[1].file_path == str(video_file)
    assert mixed.segments[1].type == PlatformSendSegmentType.VIDEO, "不改原请求"


class TestUniversalService:
    @pytest.fixture
    def pipeline(self, monkeypatch: pytest.MonkeyPatch, video_file: Path) -> dict:
        """发送链路里查库、换算路径、过滤的那几步换成直通"""
        state: dict = {"recorded": []}

        async def active(self: Any, chat_key: str) -> None:
            return None

        async def preprocess(
            self: Any, messages: List[AgentMessageSegment], chat_key: str, ctx: Any, file_mode: bool
        ) -> Any:
            segments = []
            for message in messages:
                if message.type == AgentMessageSegmentType.FILE:
                    segments.append(PlatformSendSegment(type=PlatformSendSegmentType.FILE, file_path=message.content))
                else:
                    segments.append(PlatformSendSegment(type=PlatformSendSegmentType.TEXT, content=message.content))
            return segments

        async def no_filter(self: Any, chat_key: str, segments: Any, messages: Any) -> Any:
            return segments, messages

        class _MessageService:
            async def push_bot_message(self, chat_key: str, messages: Any, response: Any, **kwargs: Any) -> None:
                state["recorded"].append(messages)

        monkeypatch.setattr(ucs_module.UniversalChatService, "_assert_instance_active", active)
        monkeypatch.setattr(ucs_module.UniversalChatService, "_preprocess_messages", preprocess)
        monkeypatch.setattr(ucs_module.UniversalChatService, "_apply_output_filter", no_filter)
        monkeypatch.setattr("nekro_agent.services.message_service.message_service", _MessageService())
        return state

    async def test_an_adapter_without_video_support_gets_a_file(self, pipeline: dict, video_file: Path) -> None:
        adapter = _RecordingAdapter()

        await universal_chat_service.send_video_message(CHAT, str(video_file), adapter, None, caption="最新一期")  # type: ignore[arg-type]

        (request,) = adapter.requests
        assert [segment.type for segment in request.segments] == [
            PlatformSendSegmentType.FILE,
            PlatformSendSegmentType.TEXT,
        ]
        assert request.segments[0].file_path == str(video_file)
        assert request.segments[1].content == "最新一期"
        (recorded,) = pipeline["recorded"]
        assert [message.type for message in recorded] == [AgentMessageSegmentType.FILE, AgentMessageSegmentType.TEXT]

    async def test_an_adapter_with_video_support_gets_the_video_segment(self, pipeline: dict, video_file: Path) -> None:
        adapter = _VideoAdapter()

        await universal_chat_service.send_video_message(CHAT, str(video_file), adapter, None)  # type: ignore[arg-type]

        (request,) = adapter.requests
        assert [segment.type for segment in request.segments] == [PlatformSendSegmentType.VIDEO]

    async def test_a_missing_file_is_refused(self, pipeline: dict, monkeypatch: pytest.MonkeyPatch) -> None:
        async def invalid(self: Any, messages: Any, chat_key: str, ctx: Any, file_mode: bool) -> Any:
            return [PlatformSendSegment(type=PlatformSendSegmentType.TEXT, content="Invalid file path: x")]

        monkeypatch.setattr(ucs_module.UniversalChatService, "_preprocess_messages", invalid)
        adapter = _RecordingAdapter()
        with pytest.raises(ValueError, match="视频文件"):
            await universal_chat_service.send_video_message(CHAT, "/nope.mp4", adapter, None)  # type: ignore[arg-type]
        assert adapter.requests == []

    async def test_the_fallback_also_covers_send_agent_message_requests(self, pipeline: dict, video_file: Path) -> None:
        """兜底放在 `_forward_and_record`：任何走通用服务的发送带着视频段，没声明支持的适配器都收到文件"""
        adapter = _RecordingAdapter()
        await universal_chat_service._forward_and_record(  # noqa: SLF001
            chat_key=CHAT,
            adapter=adapter,  # type: ignore[arg-type]
            send_request=PlatformSendRequest(
                chat_key=CHAT,
                segments=[PlatformSendSegment(type=PlatformSendSegmentType.VIDEO, file_path=str(video_file))],
            ),
            as_forward=False,
            ctx=None,
            blocks=None,
            record=False,
            messages=[],
            ref_msg_id=None,
        )
        assert [segment.type for segment in adapter.requests[0].segments] == [PlatformSendSegmentType.FILE]
