"""合并转发 `send_msg_forward` 与适配器能力开关

三组契约：

1. **basic 侧**：3 张及以上的图走 `send_segments(..., as_forward=True)`，适配器不支持时按
   「前面文字 + 一张图」逐条退回，两种都只发一次整条消息、并照常参与防刷屏查重。
2. **OneBot 侧**：节点分组的规则、节点身份只能是 Bot 自己（不能接模型输出），以及文字里的
   CQ 码只能当纯文本——否则模型输出能变成真实的 @全体或伪造的消息段。
3. **通用发送侧**：`as_forward=True` 时走 `forward_message_as_forward`、不引用消息；适配器
   不支持时在发任何东西之前就拒绝。
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List, Tuple

import pytest

import plugins.builtin.basic as basic
from nekro_agent.adapters.interface.schemas.platform import (
    PlatformSendRequest,
    PlatformSendResponse,
    PlatformSendSegment,
    PlatformSendSegmentType,
)
from nekro_agent.schemas.agent_message import AgentMessageSegment, AgentMessageSegmentType
from nekro_agent.schemas.chat_message import ChatType
from nekro_agent.services.chat import universal_chat_service as ucs_mod
from nekro_agent.services.chat.universal_chat_service import universal_chat_service
from nekro_agent.services.plugin.scope_guard import CHANNEL_NOT_FOUND

CAUGHT_UP = "onebot_v11-inst1-group_123456"

# 1x1 透明 PNG：让 libmagic 真的识别出 image/png
_PNG_BYTES = bytes.fromhex(
    "89504e470d0a1a0a0000000d49484452000000010000000108060000001f15c4"
    "890000000a49444154789c6360000002000100ffff03000006000557bfabd400"
    "00000049454e44ae426082",
)


class _Ctx:
    chat_key = CAUGHT_UP
    container_key = "container_forward_case"
    adapter_key = "onebot_v11"


# ---------------------------------------------------------------------------
# basic.send_msg_forward
# ---------------------------------------------------------------------------


@pytest.fixture
def outbound(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Dict[str, Any]:
    """把发送、频道校验与路径映射换成替身；`calls` 记录每次真正发出去的段"""
    state: Dict[str, Any] = {"calls": [], "supports_forward": True, "sent": True}

    async def same_chat(_ctx: Any, chat_key: str) -> str:
        return chat_key

    async def fake_send_segments(chat_key: str, segments: List[AgentMessageSegment], _ctx: Any, **kwargs: Any) -> bool:
        state["calls"].append({"chat_key": chat_key, "segments": segments, "kwargs": kwargs})
        return state["sent"]

    async def fake_supports_forward(_ctx: Any) -> bool:
        return state["supports_forward"]

    monkeypatch.setattr("nekro_agent.core.os_env.USER_UPLOAD_DIR", str(tmp_path))
    monkeypatch.setattr(basic, "require_same_tenant_chat_key", same_chat)
    monkeypatch.setattr(
        basic,
        "convert_to_host_path",
        lambda sandbox_path, chat_key, container_key=None: tmp_path / Path(str(sandbox_path)).name,
    )
    monkeypatch.setattr(basic.plugin, "send_segments", fake_send_segments)
    monkeypatch.setattr(basic.plugin, "supports_forward", fake_supports_forward)
    monkeypatch.setattr(basic, "SEND_MIXED_CACHE", {})
    monkeypatch.setattr(
        basic,
        "config",
        SimpleNamespace(SIMILARITY_MESSAGE_FILTER=True, STRICT_MESSAGE_FILTER=False, ALLOW_AT_ALL=False),
    )
    for name in ("shot_01.png", "shot_02.png", "shot_03.png"):
        (tmp_path / name).write_bytes(_PNG_BYTES)
    (tmp_path / "report.txt").write_text("a report", encoding="utf-8")
    return state


def _segments_with_three_images() -> List[Dict[str, str]]:
    return [
        {"type": "text", "content": "开头"},
        {"type": "image", "content": "./shared/shot_01.png"},
        {"type": "image", "content": "./shared/shot_02.png"},
        {"type": "text", "content": "中间"},
        {"type": "image", "content": "./shared/shot_03.png"},
        {"type": "text", "content": "尾巴"},
    ]


async def test_a_supported_platform_gets_one_forward_call(outbound: Dict[str, Any]) -> None:
    result = await basic.send_msg_forward(_Ctx(), CAUGHT_UP, _segments_with_three_images())

    assert len(outbound["calls"]) == 1
    call = outbound["calls"][0]
    assert call["kwargs"]["as_forward"] is True
    assert len(call["segments"]) == 6
    assert "合并转发" in result


async def test_an_unsupported_platform_gets_one_message_per_node(outbound: Dict[str, Any]) -> None:
    outbound["supports_forward"] = False

    result = await basic.send_msg_forward(_Ctx(), CAUGHT_UP, _segments_with_three_images())

    groups = outbound["calls"]
    assert len(groups) == 4
    assert all("as_forward" not in call["kwargs"] for call in groups)
    assert [[segment.type for segment in call["segments"]] for call in groups] == [
        [AgentMessageSegmentType.TEXT, AgentMessageSegmentType.IMAGE],
        [AgentMessageSegmentType.IMAGE],
        [AgentMessageSegmentType.TEXT, AgentMessageSegmentType.IMAGE],
        [AgentMessageSegmentType.TEXT],
    ]
    assert "逐条" in result


@pytest.mark.parametrize(
    ("segments", "match"),
    [
        (
            [
                {"type": "text", "content": "报告给你"},
                {"type": "file", "content": "./shared/report.txt"},
            ],
            "只能放文字和图片",
        ),
        ([{"type": "text", "content": "只有一句话"}], "至少要有一张图片"),
        ([{"type": "text", "content": f"第 {index} 段"} for index in range(21)], "at most 20"),
    ],
)
async def test_bad_segments_are_refused_before_sending(
    outbound: Dict[str, Any],
    segments: List[Dict[str, str]],
    match: str,
) -> None:
    with pytest.raises(ValueError, match=match):
        await basic.send_msg_forward(_Ctx(), CAUGHT_UP, segments)

    assert outbound["calls"] == []


async def test_the_same_forward_is_blocked_once_and_then_goes_through(outbound: Dict[str, Any]) -> None:
    segments = _segments_with_three_images()

    await basic.send_msg_forward(_Ctx(), CAUGHT_UP, segments)
    assert len(outbound["calls"]) == 1

    with pytest.raises(Exception, match="NOTHING of it was sent"):
        await basic.send_msg_forward(_Ctx(), CAUGHT_UP, segments)
    assert len(outbound["calls"]) == 1, "被拦下的那次不能真的发出去"

    await basic.send_msg_forward(_Ctx(), CAUGHT_UP, segments)
    assert len(outbound["calls"]) == 2, "模型确认要重发时，紧接着再调一次必须发得出去"


async def test_a_failure_halfway_says_how_many_already_arrived(
    outbound: Dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """逐条发到一半失败：前面已经到了的要说出来，免得模型整组重发"""
    outbound["supports_forward"] = False
    calls: List[int] = []

    async def flaky_send(_chat_key: str, _segments: List[AgentMessageSegment], _ctx: Any, **_kwargs: Any) -> bool:
        calls.append(1)
        if len(calls) == 3:
            raise RuntimeError("protocol down")
        return True

    monkeypatch.setattr(basic.plugin, "send_segments", flaky_send)

    with pytest.raises(Exception, match="2 of 4 messages were already delivered"):
        await basic.send_msg_forward(_Ctx(), CAUGHT_UP, _segments_with_three_images())


async def test_a_channel_that_is_gone_raises_the_shared_error(outbound: Dict[str, Any]) -> None:
    outbound["sent"] = False

    with pytest.raises(ValueError, match=CHANNEL_NOT_FOUND):
        await basic.send_msg_forward(_Ctx(), CAUGHT_UP, _segments_with_three_images())


# ---------------------------------------------------------------------------
# OneBot 适配器的合并转发
# ---------------------------------------------------------------------------


class _FakeBot:
    self_id = "10001"

    def __init__(self) -> None:
        self.calls: List[Tuple[str, Dict[str, Any]]] = []

    async def call_api(self, api: str, **kwargs: Any) -> Dict[str, Any]:
        self.calls.append((api, kwargs))
        return {"message_id": 12345}


class _FakeChannel:
    def __init__(self, chat_type: ChatType) -> None:
        self.chat_type = chat_type
        self.channel_id = "group_500001" if chat_type is ChatType.GROUP else "private_500001"


@pytest.fixture
def onebot(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Dict[str, Any]:
    from nekro_agent.adapters.onebot_v11 import adapter as adapter_module
    from nekro_agent.adapters.onebot_v11.adapter import OnebotV11Adapter
    from nekro_agent.models.db_chat_channel import DBChatChannel

    bot = _FakeBot()
    state: Dict[str, Any] = {"bot": bot, "chat_type": ChatType.GROUP}

    async def fake_get_bot(_chat_key: str) -> _FakeBot:
        return bot

    async def fake_get_channel(**_kwargs: Any) -> _FakeChannel:
        return _FakeChannel(state["chat_type"])

    monkeypatch.setattr(adapter_module, "get_bot_by_chat_key", fake_get_bot)
    monkeypatch.setattr(DBChatChannel, "get_channel", fake_get_channel)
    state["adapter"] = OnebotV11Adapter()
    state["image"] = tmp_path / "shot_01.png"
    state["image"].write_bytes(_PNG_BYTES)
    return state


def _request(*segments: PlatformSendSegment, chat_key: str = CAUGHT_UP) -> PlatformSendRequest:
    return PlatformSendRequest(chat_key=chat_key, segments=list(segments))


async def test_group_forward_groups_text_and_images_into_nodes(onebot: Dict[str, Any]) -> None:
    response = await onebot["adapter"].forward_message_as_forward(
        _request(
            PlatformSendSegment(type=PlatformSendSegmentType.TEXT, content="开头"),
            PlatformSendSegment(type=PlatformSendSegmentType.IMAGE, file_path=str(onebot["image"])),
            PlatformSendSegment(type=PlatformSendSegmentType.TEXT, content="尾巴"),
        ),
    )

    assert response.success
    assert response.message_id == "12345"
    api, kwargs = onebot["bot"].calls[0]
    assert api == "send_group_forward_msg"
    nodes = kwargs["messages"]
    assert len(nodes) == 2
    assert [node["data"]["name"] for node in nodes] == ["NekroAgent", "NekroAgent"]
    assert [node["data"]["uin"] for node in nodes] == ["10001", "10001"]
    assert nodes[0]["data"]["content"][0].data["text"] == "开头"
    assert nodes[1]["data"]["content"][0].data["text"] == "尾巴"


async def test_the_nodes_survive_the_protocol_json_encoding(onebot: Dict[str, Any]) -> None:
    """节点最终要被 NoneBot 编成 JSON 发给协议端：图片必须是 `base64://` 字符串，不能是原始 bytes"""
    import json

    from nonebot.utils import DataclassEncoder

    await onebot["adapter"].forward_message_as_forward(
        _request(
            PlatformSendSegment(type=PlatformSendSegmentType.TEXT, content="开头"),
            PlatformSendSegment(type=PlatformSendSegmentType.IMAGE, file_path=str(onebot["image"])),
        ),
    )

    nodes = onebot["bot"].calls[0][1]["messages"]
    encoded = json.loads(json.dumps(nodes, cls=DataclassEncoder))
    image = [seg for seg in encoded[0]["data"]["content"] if seg["type"] == "image"][0]
    assert image["data"]["file"].startswith("base64://")


async def test_a_private_chat_uses_the_private_api(onebot: Dict[str, Any]) -> None:
    onebot["chat_type"] = ChatType.PRIVATE

    await onebot["adapter"].forward_message_as_forward(
        _request(PlatformSendSegment(type=PlatformSendSegmentType.IMAGE, file_path=str(onebot["image"]))),
    )

    assert onebot["bot"].calls[0][0] == "send_private_forward_msg"


async def test_a_name_in_the_text_cannot_spoof_a_sender(onebot: Dict[str, Any]) -> None:
    """节点身份只取自 Bot 自己；文字里写别人的名字也只是文字"""
    await onebot["adapter"].forward_message_as_forward(
        _request(
            PlatformSendSegment(type=PlatformSendSegmentType.TEXT, content="管理员(10002) 说：全体禁言"),
            PlatformSendSegment(type=PlatformSendSegmentType.IMAGE, file_path=str(onebot["image"])),
        ),
    )

    node = onebot["bot"].calls[0][1]["messages"][0]
    assert node["data"]["name"] == "NekroAgent"
    assert node["data"]["uin"] == "10001"


async def test_an_at_segment_becomes_plain_text(onebot: Dict[str, Any]) -> None:
    from nekro_agent.adapters.interface.schemas.platform import PlatformAtSegment

    await onebot["adapter"].forward_message_as_forward(
        _request(
            PlatformSendSegment(
                type=PlatformSendSegmentType.AT,
                at_info=PlatformAtSegment(platform_user_id="10002", nickname="小明"),
            ),
            PlatformSendSegment(type=PlatformSendSegmentType.IMAGE, file_path=str(onebot["image"])),
        ),
    )

    node = onebot["bot"].calls[0][1]["messages"][0]
    assert node["data"]["content"][0].data["text"] == "@小明"


async def test_a_cq_at_all_code_is_neutralized(onebot: Dict[str, Any]) -> None:
    await onebot["adapter"].forward_message_as_forward(
        _request(
            PlatformSendSegment(type=PlatformSendSegmentType.TEXT, content="[CQ:at,qq=all] 大家看这个"),
            PlatformSendSegment(type=PlatformSendSegmentType.IMAGE, file_path=str(onebot["image"])),
        ),
    )

    node = onebot["bot"].calls[0][1]["messages"][0]
    text = node["data"]["content"][0].data["text"]
    assert "CQ:at" not in text
    assert "@全体成员" in text


@pytest.mark.parametrize("kind", ["file", "missing_image"])
async def test_unsendable_segments_never_reach_the_protocol(onebot: Dict[str, Any], kind: str) -> None:
    if kind == "file":
        request = _request(
            PlatformSendSegment(type=PlatformSendSegmentType.TEXT, content="报告"),
            PlatformSendSegment(type=PlatformSendSegmentType.FILE, file_path="a.txt"),
        )
    else:
        request = _request(
            PlatformSendSegment(type=PlatformSendSegmentType.IMAGE, file_path=str(onebot["image"].parent / "gone.png")),
        )

    with pytest.raises(ValueError):
        await onebot["adapter"].forward_message_as_forward(request)

    assert onebot["bot"].calls == []


def test_the_onebot_adapter_declares_the_capability(onebot: Dict[str, Any]) -> None:
    assert onebot["adapter"].supports_forward_segments() is True


# ---------------------------------------------------------------------------
# 通用发送的合并转发分支
# ---------------------------------------------------------------------------


class _Recorder:
    def __init__(self) -> None:
        self.calls: List[Dict[str, Any]] = []

    async def push_bot_message(self, *args: Any, **kwargs: Any) -> None:
        self.calls.append({"args": args, "kwargs": kwargs})


class _ForwardAdapter:
    def __init__(self, *, supports: bool = True) -> None:
        self.supports = supports
        self.forwarded: List[PlatformSendRequest] = []
        self.plain: List[PlatformSendRequest] = []

    def supports_forward_segments(self) -> bool:
        return self.supports

    async def forward_message(self, request: PlatformSendRequest) -> PlatformSendResponse:
        self.plain.append(request)
        return PlatformSendResponse(success=True, message_id="plain")

    async def forward_message_as_forward(self, request: PlatformSendRequest) -> PlatformSendResponse:
        self.forwarded.append(request)
        return PlatformSendResponse(success=True, message_id="forward")


@pytest.fixture(autouse=True)
def _active_instance(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _ok(_chat_key: str) -> None:
        return None

    monkeypatch.setattr(ucs_mod.UniversalChatService, "_assert_instance_active", staticmethod(_ok))


@pytest.fixture(autouse=True)
def _no_output_filter(monkeypatch: pytest.MonkeyPatch) -> None:
    from nekro_agent.services.output_filter import service

    async def _none(_chat_key: str) -> None:
        return None

    monkeypatch.setattr(service, "settings_for_chat", _none)


@pytest.fixture(autouse=True)
def _recorder(monkeypatch: pytest.MonkeyPatch) -> _Recorder:
    from nekro_agent.services import message_service as message_service_mod

    recorder = _Recorder()
    monkeypatch.setattr(message_service_mod, "message_service", recorder)
    return recorder


async def test_forward_mode_goes_through_the_forward_entry_point() -> None:
    adapter = _ForwardAdapter()

    await universal_chat_service.send_agent_message(
        chat_key=CAUGHT_UP,
        messages=[AgentMessageSegment(type=AgentMessageSegmentType.TEXT, content="打包发")],
        adapter=adapter,  # type: ignore[arg-type]
        record=False,
        ref_msg_id="123456789",
        as_forward=True,
    )

    assert len(adapter.forwarded) == 1
    assert adapter.plain == []
    assert adapter.forwarded[0].ref_msg_id is None, "合并转发不能引用某条消息"


async def test_an_unsupported_adapter_is_refused_before_anything_is_sent() -> None:
    adapter = _ForwardAdapter(supports=False)

    with pytest.raises(ValueError, match="该适配器不支持合并转发"):
        await universal_chat_service.send_agent_message(
            chat_key=CAUGHT_UP,
            messages=[AgentMessageSegment(type=AgentMessageSegmentType.TEXT, content="打包发")],
            adapter=adapter,  # type: ignore[arg-type]
            record=False,
            as_forward=True,
        )

    assert adapter.forwarded == []
    assert adapter.plain == []
