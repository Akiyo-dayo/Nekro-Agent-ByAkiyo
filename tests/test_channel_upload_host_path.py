"""命令输出、插件 API 给的宿主绝对路径：本频道上传目录里的能发，别处照旧拒绝

现场：市场插件把排行榜图片写到 `<上传目录>/<频道>/<插件名>/rank.png`，命令返回
`CommandOutputSegment(type=IMAGE, file_path=<宿主绝对路径>)`。发送链路把它当沙盒路径换算，
拼成 `<上传目录>/<频道>/<频道>/...`，用户收到「Invalid file path」，图片发不出去。

契约：
1. 宿主绝对路径解析后落在**这个频道自己的**上传目录里：原样发送（命令输出物化前后都行）；
2. 别的频道的上传目录、上传目录之外、带 `..` 的、经符号链接逃到外面的：照旧拒绝；
3. 沙盒方法（`send_msg_file` / 图文混发）给宿主绝对路径照旧被拒——它们自己先按沙盒路径严格换算；
4. 沙盒路径（`/app/uploads/...`）照旧按原来的规则换算。
"""

import functools
import os
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any, List

import pytest

import plugins.builtin.basic as basic
from nekro_agent.adapters.interface.schemas.platform import PlatformSendSegment, PlatformSendSegmentType
from nekro_agent.schemas.agent_message import AgentMessageSegment, AgentMessageSegmentType
from nekro_agent.services.chat import universal_chat_service as universal_chat_module
from nekro_agent.services.chat.universal_chat_service import universal_chat_service
from nekro_agent.services.command.ctl import CmdCtl
from nekro_agent.services.command.output import build_command_output_messages, materialize_command_response
from nekro_agent.services.command.schemas import CommandOutputSegment, CommandOutputSegmentType
from nekro_agent.tools.path_convertor import convert_to_host_path, resolve_channel_upload_host_path

# 1x1 透明 PNG，让 libmagic 真的识别出 image/png
_PNG_BYTES = bytes.fromhex(
    "89504e470d0a1a0a0000000d49484452000000010000000108060000001f15c4"
    "890000000a49444154789c6360000002000100ffff03000006000557bfabd400"
    "00000049454e44ae426082",
)

CHAT_KEY = "onebot_v11-inst1-group_10001"
OTHER_CHAT_KEY = "onebot_v11-inst1-group_20002"


def _link(link: Path, target: Path) -> None:
    """建符号链接；Windows 没有建链接的权限时目录退回 junction，再不行就跳过"""
    try:
        os.symlink(target, link, target_is_directory=target.is_dir())
    except OSError:
        if sys.platform == "win32" and target.is_dir():
            import _winapi

            _winapi.CreateJunction(str(target), str(link))  # type: ignore[attr-defined]
            return
        pytest.skip("当前环境不能建符号链接")


@pytest.fixture
def uploads(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """上传根目录放在 tmp_path 下；本频道目录里有插件写的排行榜图，旁边是别的频道与上传目录之外的文件"""
    root = tmp_path / "data" / "uploads"
    (root / CHAT_KEY / "msg_rank").mkdir(parents=True)
    (root / CHAT_KEY / "msg_rank" / "rank.png").write_bytes(_PNG_BYTES)
    (root / OTHER_CHAT_KEY).mkdir(parents=True)
    (root / OTHER_CHAT_KEY / "secret.png").write_bytes(_PNG_BYTES)
    (tmp_path / "data" / "configs").mkdir(parents=True)
    (tmp_path / "data" / "configs" / "nekro-agent.yaml").write_text("API_KEY: x", encoding="utf-8")
    (tmp_path / "outside.png").write_bytes(_PNG_BYTES)

    monkeypatch.setattr("nekro_agent.core.os_env.USER_UPLOAD_DIR", str(root))
    # 沙盒路径那条老路用真实的换算，只把根目录换到 tmp_path
    real_convert = functools.partial(convert_to_host_path, uploads_dir=root, shared_dir=tmp_path / "data" / "sandboxes")
    monkeypatch.setattr(universal_chat_module, "convert_to_host_path", real_convert)
    return root


def _own_rank(uploads: Path) -> Path:
    return uploads / CHAT_KEY / "msg_rank" / "rank.png"


def _rejected_paths(uploads: Path) -> List[str]:
    data = uploads.parent
    return [
        str(uploads / OTHER_CHAT_KEY / "secret.png"),  # 别的频道的上传目录
        str(data.parent / "outside.png"),  # 上传目录之外
        str(data / "configs" / "nekro-agent.yaml"),  # 数据目录里的配置
        str(uploads / CHAT_KEY / ".." / OTHER_CHAT_KEY / "secret.png"),  # `..` 逃到别的频道
        str(uploads / CHAT_KEY / "msg_rank" / ".." / "msg_rank" / "rank.png"),  # 带 `..` 一律不认
    ]


class TestResolveChannelUploadHostPath:
    def test_own_channel_upload_path_is_accepted(self, uploads: Path) -> None:
        assert resolve_channel_upload_host_path(str(_own_rank(uploads)), CHAT_KEY) == _own_rank(uploads).resolve()

    def test_rejected_paths(self, uploads: Path) -> None:
        for path in _rejected_paths(uploads):
            assert resolve_channel_upload_host_path(path, CHAT_KEY) is None, path

    def test_the_same_path_is_rejected_for_another_channel(self, uploads: Path) -> None:
        assert resolve_channel_upload_host_path(str(_own_rank(uploads)), OTHER_CHAT_KEY) is None

    @pytest.mark.parametrize(
        "path", ["msg_rank/rank.png", "./uploads/msg_rank/rank.png", "/app/uploads/msg_rank/rank.png"]
    )
    def test_sandbox_and_relative_paths_are_left_to_the_sandbox_rules(self, uploads: Path, path: str) -> None:
        assert resolve_channel_upload_host_path(path, CHAT_KEY) is None

    def test_missing_file_and_the_channel_dir_itself_are_rejected(self, uploads: Path) -> None:
        assert resolve_channel_upload_host_path(str(uploads / CHAT_KEY / "missing.png"), CHAT_KEY) is None
        assert resolve_channel_upload_host_path(str(uploads / CHAT_KEY), CHAT_KEY) is None

    def test_file_symlink_escaping_the_channel_dir_is_rejected(self, uploads: Path) -> None:
        link = uploads / CHAT_KEY / "escape.png"
        _link(link, uploads.parent.parent / "outside.png")
        assert resolve_channel_upload_host_path(str(link), CHAT_KEY) is None

    def test_dir_symlink_into_another_channel_is_rejected(self, uploads: Path) -> None:
        link = uploads / CHAT_KEY / "peek"
        _link(link, uploads / OTHER_CHAT_KEY)
        assert resolve_channel_upload_host_path(str(link / "secret.png"), CHAT_KEY) is None

    def test_dir_symlink_out_of_uploads_is_rejected(self, uploads: Path) -> None:
        link = uploads / CHAT_KEY / "cfg"
        _link(link, uploads.parent / "configs")
        assert resolve_channel_upload_host_path(str(link / "nekro-agent.yaml"), CHAT_KEY) is None


async def _preprocess(content: str, segment_type: AgentMessageSegmentType = AgentMessageSegmentType.IMAGE):
    return await universal_chat_service._preprocess_messages(  # noqa: SLF001
        [AgentMessageSegment(type=segment_type, content=content)],
        CHAT_KEY,
        None,
        file_mode=True,
    )


def _assert_not_sent(processed: List[PlatformSendSegment], path: str) -> None:
    assert all(seg.type == PlatformSendSegmentType.TEXT for seg in processed), (path, processed)
    assert all(not seg.file_path for seg in processed), (path, processed)


class TestSendPath:
    """发送链路（插件 API `send_image` / `send_file`、命令输出都走这里）"""

    @pytest.mark.parametrize("segment_type", [AgentMessageSegmentType.IMAGE, AgentMessageSegmentType.FILE])
    async def test_own_channel_host_path_is_sent_as_is(
        self, uploads: Path, segment_type: AgentMessageSegmentType
    ) -> None:
        processed = await _preprocess(str(_own_rank(uploads)), segment_type)

        assert len(processed) == 1
        assert processed[0].type != PlatformSendSegmentType.TEXT
        assert Path(processed[0].file_path or "") == _own_rank(uploads).resolve()

    async def test_host_paths_outside_own_channel_uploads_are_still_refused(self, uploads: Path) -> None:
        for path in _rejected_paths(uploads):
            _assert_not_sent(await _preprocess(path), path)

    async def test_symlink_escape_is_still_refused(self, uploads: Path) -> None:
        link = uploads / CHAT_KEY / "escape.png"
        _link(link, uploads.parent.parent / "outside.png")
        _assert_not_sent(await _preprocess(str(link)), str(link))

    async def test_sandbox_paths_keep_working(self, uploads: Path) -> None:
        processed = await _preprocess("/app/uploads/msg_rank/rank.png")

        assert [seg.type for seg in processed] == [PlatformSendSegmentType.IMAGE]
        assert Path(processed[0].file_path or "").resolve() == _own_rank(uploads).resolve()


class TestCommandOutput:
    """命令返回本频道上传目录下的宿主绝对路径图片（市场插件发言榜的写法）"""

    @pytest.fixture(autouse=True)
    def _command_env(self, uploads: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        from nekro_agent.services.config_resolver import config_resolver

        async def effective_config(_chat_key: str) -> Any:
            return SimpleNamespace(AI_COMMAND_OUTPUT_PREFIX="")

        monkeypatch.setattr(config_resolver, "get_effective_config", effective_config)
        monkeypatch.setattr("nekro_agent.tools.common_util.USER_UPLOAD_DIR", str(uploads))

    @staticmethod
    def _response(image: Path):
        return CmdCtl.success(
            [
                CommandOutputSegment(type=CommandOutputSegmentType.TEXT, text="今日共 3 人发言"),
                CommandOutputSegment(
                    type=CommandOutputSegmentType.IMAGE,
                    file_path=str(image),
                    file_name=image.name,
                    mime_type="image/png",
                ),
            ],
        )

    async def _send_path(self, response) -> List[PlatformSendSegment]:
        messages = await build_command_output_messages(response, CHAT_KEY)
        return await universal_chat_service._preprocess_messages(messages, CHAT_KEY, None, file_mode=True)  # noqa: SLF001

    async def test_materialized_command_image_is_sent(self, uploads: Path) -> None:
        response = await materialize_command_response(CHAT_KEY, self._response(_own_rank(uploads)))

        processed = await self._send_path(response)

        images = [seg for seg in processed if seg.type == PlatformSendSegmentType.IMAGE]
        assert len(images) == 1, processed
        sent = Path(images[0].file_path or "")
        assert sent.is_relative_to((uploads / CHAT_KEY).resolve())
        assert sent.read_bytes() == _PNG_BYTES
        assert not any("Invalid file path" in (seg.content or "") for seg in processed)

    async def test_unmaterialized_command_image_is_sent(self, uploads: Path) -> None:
        processed = await self._send_path(self._response(_own_rank(uploads)))

        images = [seg for seg in processed if seg.type == PlatformSendSegmentType.IMAGE]
        assert [Path(seg.file_path or "") for seg in images] == [_own_rank(uploads).resolve()]

    async def test_command_image_in_another_channel_uploads_is_refused_at_send(self, uploads: Path) -> None:
        """未经物化直接到发送这一步时，别的频道的上传目录照旧拒绝"""
        processed = await self._send_path(self._response(uploads / OTHER_CHAT_KEY / "secret.png"))

        assert not [seg for seg in processed if seg.type == PlatformSendSegmentType.IMAGE]


class _Ctx:
    chat_key = CHAT_KEY
    container_key = "container_test"
    adapter_key = "onebot_v11"


class TestSandboxMethodsStayStrict:
    """沙盒方法不因此获得按宿主路径读文件的能力"""

    @pytest.fixture
    def sent(self, uploads: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> List[Any]:
        records: List[Any] = []

        async def same_chat(_ctx: Any, chat_key: str) -> str:
            return chat_key

        async def fake_send(chat_key: str, path: str, _ctx: Any, ref_msg_id: Any = None) -> bool:
            records.append(path)
            return True

        monkeypatch.setattr(basic, "require_same_tenant_chat_key", same_chat)
        monkeypatch.setattr(
            basic,
            "convert_to_host_path",
            functools.partial(convert_to_host_path, uploads_dir=uploads, shared_dir=tmp_path / "data" / "sandboxes"),
        )
        monkeypatch.setattr(basic.plugin, "send_image", fake_send)
        monkeypatch.setattr(basic.plugin, "send_file", fake_send)
        monkeypatch.setattr(basic, "SEND_FILE_CACHE", {})
        monkeypatch.setattr(
            basic,
            "config",
            SimpleNamespace(SIMILARITY_MESSAGE_FILTER=False, STRICT_MESSAGE_FILTER=False, ALLOW_AT_ALL=False),
        )
        return records

    async def test_send_msg_file_still_refuses_host_absolute_paths(self, uploads: Path, sent: List[Any]) -> None:
        for path in [str(_own_rank(uploads)), *_rejected_paths(uploads)]:
            with pytest.raises((FileNotFoundError, ValueError)):
                await basic.send_msg_file(_Ctx(), CHAT_KEY, path)
        assert sent == []

    async def test_mixed_segments_still_refuse_host_absolute_paths(self, uploads: Path, sent: List[Any]) -> None:
        for path in [str(_own_rank(uploads)), *_rejected_paths(uploads)]:
            with pytest.raises((FileNotFoundError, ValueError)):
                await basic.resolve_mixed_segments(_Ctx(), CHAT_KEY, [{"type": "image", "content": path}])

    async def test_send_msg_file_sandbox_path_still_works(self, uploads: Path, sent: List[Any]) -> None:
        await basic.send_msg_file(_Ctx(), CHAT_KEY, "/app/uploads/msg_rank/rank.png")
        assert sent == ["/app/uploads/msg_rank/rank.png"]
