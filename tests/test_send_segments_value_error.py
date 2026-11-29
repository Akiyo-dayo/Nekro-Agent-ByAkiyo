"""`api.message.send_segments` 的异常类型与插件文档一致

`NekroPlugin.send_segments` 的文档写着：`as_forward=True` 而适配器不支持合并转发时下游抛
`ValueError`，插件照这个写 `except ValueError` 退回逐条发送。中间这一层把它包成裸 `Exception`，
插件就接不住了。
"""

from typing import Any

import pytest

from nekro_agent.api import message as api_message
from nekro_agent.schemas.agent_message import AgentMessageSegment, AgentMessageSegmentType
from nekro_agent.services.chat.universal_chat_service import universal_chat_service

SEGMENTS = [AgentMessageSegment(type=AgentMessageSegmentType.TEXT, content="hi")]


class _NoForwardAdapter:
    key = "telegram"

    def supports_forward_segments(self) -> bool:
        return False


@pytest.fixture()
def no_forward_adapter(monkeypatch: pytest.MonkeyPatch) -> None:
    async def adapter_for_ctx(_ctx: Any) -> Any:
        return _NoForwardAdapter()

    async def always_active(_self: Any, _chat_key: str) -> None:
        return None

    monkeypatch.setattr(api_message.adapter_utils, "get_adapter_for_ctx", adapter_for_ctx)
    # 打在类上：打在单例实例上时，monkeypatch 还原会把原方法写成实例属性留下来，
    # 之后别的测试对类方法打的补丁就被这个实例属性挡住了
    monkeypatch.setattr(type(universal_chat_service), "_assert_instance_active", always_active)


async def test_unsupported_forward_raises_value_error(no_forward_adapter: None) -> None:
    with pytest.raises(ValueError, match="合并转发") as excinfo:
        await api_message.send_segments("telegram-group_1", SEGMENTS, object(), as_forward=True)  # type: ignore[arg-type]

    # 原来的报错文字与原因链都保留
    assert str(excinfo.value).startswith("发送图文混合消息失败")
    assert isinstance(excinfo.value.__cause__, ValueError)


async def test_other_failures_keep_the_plain_exception(monkeypatch: pytest.MonkeyPatch) -> None:
    async def adapter_for_ctx(_ctx: Any) -> Any:
        raise RuntimeError("adapter offline")

    monkeypatch.setattr(api_message.adapter_utils, "get_adapter_for_ctx", adapter_for_ctx)

    with pytest.raises(Exception, match="发送图文混合消息失败") as excinfo:
        await api_message.send_segments("telegram-group_1", SEGMENTS, object())  # type: ignore[arg-type]
    assert not isinstance(excinfo.value, ValueError)
