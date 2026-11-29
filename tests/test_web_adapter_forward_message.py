"""Web Adapter 的发送路径

`forward_message` 是这个适配器唯一的"协议端"：它自己把回复写进会话历史，并返回
`recorded=True` 让通用发送层跳过重复记录。这里钉住三件事：文本与媒体都进了历史、
远端媒体先落盘、`recorded=True` 时通用层不再写第二遍。
"""

from pathlib import Path
from typing import Any, List

import pytest

from nekro_agent.adapters.interface.schemas.platform import (
    PlatformSendRequest,
    PlatformSendSegment,
    PlatformSendSegmentType,
)
from nekro_agent.adapters.web.adapter import WebAdapter
from nekro_agent.schemas.agent_message import AgentMessageSegmentType


class _FakeMessageService:
    def __init__(self) -> None:
        self.calls: List[dict[str, Any]] = []

    async def push_bot_message(self, *args: Any, **kwargs: Any) -> None:
        from nekro_agent.services.message_service import _BOT_MESSAGE_PERSIST

        self.calls.append({"args": args, "kwargs": kwargs, "persist": _BOT_MESSAGE_PERSIST.get()})


@pytest.mark.asyncio
async def test_web_adapter_forward_message_records_text_and_media(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from nekro_agent.services import message_service as message_service_mod

    image_path = tmp_path / "help.png"
    image_path.write_bytes(b"fake-png")
    recorder = _FakeMessageService()
    monkeypatch.setattr(message_service_mod, "message_service", recorder)

    adapter = WebAdapter()
    response = await adapter.forward_message(
        PlatformSendRequest(
            chat_key="web-session_test",
            segments=[
                PlatformSendSegment(type=PlatformSendSegmentType.TEXT, content="帮助结果"),
                PlatformSendSegment(type=PlatformSendSegmentType.IMAGE, file_path=str(image_path)),
            ],
            ref_msg_id="ref_1",
        ),
    )

    assert response.success is True
    assert response.recorded is True
    assert response.message_id and response.message_id.startswith("webout_")
    assert len(recorder.calls) == 1

    call = recorder.calls[0]
    assert call["args"][0] == "web-session_test"
    assert call["args"][2] is response
    assert call["kwargs"] == {"ref_msg_id": "ref_1", "normalize_at_markup": False}

    messages = call["args"][1]
    assert [message.type for message in messages] == [AgentMessageSegmentType.TEXT, AgentMessageSegmentType.IMAGE]
    assert messages[0].content == "帮助结果"
    assert messages[1].content == str(image_path)


@pytest.mark.asyncio
async def test_web_adapter_forward_message_downloads_remote_media(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from nekro_agent.adapters.web import adapter as adapter_mod
    from nekro_agent.services import message_service as message_service_mod

    downloaded_path = tmp_path / "remote.png"
    downloaded_path.write_bytes(b"remote-png")
    recorder = _FakeMessageService()
    monkeypatch.setattr(message_service_mod, "message_service", recorder)

    async def fake_download_file(url: str, *, from_chat_key: str, **kwargs: Any) -> tuple[str, str]:
        del kwargs
        assert url == "https://example.com/remote.png"
        assert from_chat_key == "web-session_test"
        return str(downloaded_path), downloaded_path.name

    monkeypatch.setattr(adapter_mod, "download_file", fake_download_file)

    response = await WebAdapter().forward_message(
        PlatformSendRequest(
            chat_key="web-session_test",
            segments=[
                PlatformSendSegment(
                    type=PlatformSendSegmentType.IMAGE,
                    file_path="https://example.com/remote.png",
                ),
            ],
        ),
    )

    assert response.success is True
    assert response.recorded is True
    messages = recorder.calls[0]["args"][1]
    assert [message.type for message in messages] == [AgentMessageSegmentType.IMAGE]
    assert messages[0].content == str(downloaded_path)


@pytest.mark.asyncio
async def test_web_adapter_forward_message_skips_missing_local_media(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """本地文件不存在就跳过该段；只剩文本时照旧发送"""
    from nekro_agent.services import message_service as message_service_mod

    recorder = _FakeMessageService()
    monkeypatch.setattr(message_service_mod, "message_service", recorder)

    response = await WebAdapter().forward_message(
        PlatformSendRequest(
            chat_key="web-session_test",
            segments=[
                PlatformSendSegment(type=PlatformSendSegmentType.TEXT, content="只有文本"),
                PlatformSendSegment(type=PlatformSendSegmentType.IMAGE, file_path=str(tmp_path / "gone.png")),
            ],
        ),
    )

    assert response.success is True
    messages = recorder.calls[0]["args"][1]
    assert [message.type for message in messages] == [AgentMessageSegmentType.TEXT]


@pytest.mark.asyncio
async def test_web_adapter_forward_message_rejects_empty_request(monkeypatch: pytest.MonkeyPatch) -> None:
    from nekro_agent.services import message_service as message_service_mod

    recorder = _FakeMessageService()
    monkeypatch.setattr(message_service_mod, "message_service", recorder)

    response = await WebAdapter().forward_message(PlatformSendRequest(chat_key="web-session_test", segments=[]))

    assert response.success is False
    assert recorder.calls == []


def test_web_adapter_declares_command_input_recording() -> None:
    """命令原文入库依赖这个属性；网页适配器必须声明为真"""
    assert WebAdapter().record_command_input is True


async def _ok(_chat_key: str) -> None:
    return None


@pytest.mark.asyncio
@pytest.mark.parametrize("record", [False, True])
async def test_web_session_honours_record_flag(monkeypatch: pytest.MonkeyPatch, record: bool) -> None:
    """网页会话里 `record=False` 的消息（一次性确认码、宿主的临时通知）只推给前端、不进聊天记录"""
    from nekro_agent.services import message_service as message_service_mod
    from nekro_agent.services.chat import universal_chat_service as ucs_mod

    recorder = _FakeMessageService()
    monkeypatch.setattr(message_service_mod, "message_service", recorder)
    monkeypatch.setattr(ucs_mod.UniversalChatService, "_assert_instance_active", staticmethod(_ok))

    await ucs_mod.universal_chat_service.send_agent_message(
        chat_key="web-session_test",
        messages="【网页提交确认】只有发起这次请求的人回复「确认 123456」才会提交",
        adapter=WebAdapter(),
        record=record,
    )

    # 适配器自己推一次；通用层看到 `recorded` 与 `record` 一致，不再补写
    assert len(recorder.calls) == 1
    call = recorder.calls[0]
    response = call["args"][2]
    # 签名不变（插件会替换 push_bot_message），「不落库」走上下文变量
    assert "persist" not in call["kwargs"]
    assert call["persist"] is record
    assert response.recorded is record
    # 发送结束后恢复默认：直接调 forward_message 的发送照旧落库
    assert ucs_mod.current_send_records() is True


@pytest.fixture
async def db() -> Any:
    from tortoise import Tortoise

    await Tortoise.init(db_url="sqlite://:memory:", modules={"models": ["nekro_agent.models"]})
    await Tortoise.generate_schemas()
    try:
        yield
    finally:
        await Tortoise.close_connections()


@pytest.mark.asyncio
@pytest.mark.parametrize("persist", [False, True])
async def test_push_bot_message_without_persist_only_broadcasts(
    db: Any, monkeypatch: pytest.MonkeyPatch, persist: bool
) -> None:
    from types import SimpleNamespace

    from nekro_agent.models.db_chat_message import DBChatMessage
    from nekro_agent.services import message_service as message_service_mod
    from tests.test_persona_stage import CHAT_KEY, _channel, _preset

    del db
    published: List[Any] = []

    async def self_info(_chat_key: str) -> Any:
        return SimpleNamespace(user_id="bot")

    async def publish(chat_key: str, message: Any) -> None:
        published.append((chat_key, message))

    async def notify(**_kwargs: Any) -> None:
        return None

    monkeypatch.setattr(
        message_service_mod.adapter_utils, "get_adapter", lambda _key: SimpleNamespace(get_self_info=self_info)
    )
    monkeypatch.setattr(message_service_mod.message_broadcaster, "publish", publish)
    monkeypatch.setattr(message_service_mod, "_notify_memory_scheduler", notify)
    preset = await _preset("薄荷")
    await _channel(preset.id)

    from contextlib import nullcontext

    with nullcontext() if persist else message_service_mod.bot_message_not_persisted():
        await message_service_mod.MessageService().push_bot_message(
            CHAT_KEY,
            "回复「确认 123456」才会提交",
            None,
            normalize_at_markup=False,
        )
    # 离开上下文后恢复默认：照常落库
    assert message_service_mod._BOT_MESSAGE_PERSIST.get() is True

    assert len(published) == 1 and "123456" in published[0][1].content_text
    assert await DBChatMessage.filter(chat_key=CHAT_KEY).count() == (1 if persist else 0)
