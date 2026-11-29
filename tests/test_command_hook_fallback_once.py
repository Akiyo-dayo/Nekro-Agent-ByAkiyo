"""命令钩子被替换后的兜底：只在框架实现还没开始处理这条消息时才退回框架实现

市场插件（照上游写的 6 参透传包装）在包装函数里调用的正是框架实现。框架实现把命令执行完、
发输出时出错（Bot 被禁言、消息被拒收、协议端瞬断），异常会穿过包装冒出来。这时再交给框架实现
处理一遍，就是把同一条命令执行两次；wait 交互已经被消费，第二遍返回 False，回答被当成普通聊天。

这里钉住：

1. 框架实现在包装里出错：异常原样冒出，命令只执行一次，wait 回答不会变成聊天；
2. 框架实现处理完、包装的后续代码出错：沿用框架实现的结果，不再执行第二遍；
3. 包装在调用框架实现之前出错：照旧退回框架实现处理一次（签名不符等场景）。
"""

from typing import Any, List, Optional, Tuple

import pytest

from nekro_agent.adapters.interface import collector
from nekro_agent.adapters.interface.schemas.platform import PlatformChannel, PlatformMessage, PlatformUser
from nekro_agent.schemas.chat_message import ChatType

ADAPTER = "onebot_v11"
CHANNEL_ID = "group_123456"
CHAT_KEY = f"{ADAPTER}-{CHANNEL_ID}"


@pytest.fixture(autouse=True)
def fresh_warn_state(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(collector, "_warned_command_hooks", set())


@pytest.fixture(autouse=True)
def plain_user(monkeypatch: pytest.MonkeyPatch) -> None:
    async def flags(*_args: Any, **_kwargs: Any) -> Tuple[bool, bool]:
        return False, False

    monkeypatch.setattr(collector, "_resolve_user_command_flags", flags)


class _Adapter:
    """`/sh` 被识别为命令；`execute_command` 先把命令执行掉（记一笔），按需再像发输出失败那样抛错"""

    key: str = ADAPTER

    def __init__(self, *, fail_after_execute: bool = False) -> None:
        self.executed: List[str] = []
        self.fail_after_execute = fail_after_execute

    def build_chat_key(self, channel_id: str, instance_key: str = "") -> str:
        return f"{self.key}-{channel_id}"

    def detect_command(self, text: str) -> Optional[Tuple[str, str]]:
        return ("sh", text[len("/sh") :].strip()) if text.startswith("/sh") else None

    async def execute_command(self, **kwargs: Any) -> None:
        self.executed.append(f"{kwargs['command_name']} {kwargs['raw_args']}")
        if self.fail_after_execute:
            raise RuntimeError("send_group_msg failed: bot is muted")

    async def try_handle_wait_input(self, **_kwargs: Any) -> bool:
        return False


def _inbound(text: str) -> Tuple[PlatformChannel, PlatformUser, PlatformMessage]:
    return (
        PlatformChannel(channel_id=CHANNEL_ID, channel_name="", channel_type=ChatType.GROUP),
        PlatformUser(platform_name="qq", user_id="10001", user_name="tester"),
        PlatformMessage(message_id="1", sender_id="10001", sender_name="tester", content_text=text),
    )


async def _dispatch(adapter: Any, text: str) -> bool:
    channel, user, message = _inbound(text)
    return await collector._dispatch_try_handle_command(adapter, CHAT_KEY, channel, user, message, text)


def _install_passthrough(monkeypatch: pytest.MonkeyPatch) -> None:
    """市场插件的常见写法：其余消息原样交给替换前的原函数（也就是框架实现）"""
    original = collector._try_handle_command

    async def market_style_wrapper(adapter, chat_key, platform_channel, platform_user, platform_message, content_text):
        return await original(adapter, chat_key, platform_channel, platform_user, platform_message, content_text)

    monkeypatch.setattr(collector, "_try_handle_command", market_style_wrapper)


async def test_framework_error_inside_wrapper_runs_the_command_once(monkeypatch: pytest.MonkeyPatch) -> None:
    _install_passthrough(monkeypatch)
    adapter = _Adapter(fail_after_execute=True)

    with pytest.raises(RuntimeError, match="bot is muted"):
        await _dispatch(adapter, "/sh docker restart some_container")

    assert adapter.executed == ["sh docker restart some_container"]


async def test_consumed_wait_input_is_not_turned_into_chat(monkeypatch: pytest.MonkeyPatch) -> None:
    from nekro_agent.services.command.wait_manager import wait_manager

    pending = {"n": 1}
    monkeypatch.setattr(wait_manager, "has_pending", lambda _chat_key, _user_id: pending["n"] > 0)

    class _WaitAdapter(_Adapter):
        def detect_command(self, text: str) -> Optional[Tuple[str, str]]:
            return None

        async def try_handle_wait_input(self, **kwargs: Any) -> bool:
            pending["n"] -= 1  # 消费 wait 会话
            self.executed.append(f"wait:{kwargs['text']}")
            raise RuntimeError("send_group_msg failed: bot is muted")

    _install_passthrough(monkeypatch)
    adapter = _WaitAdapter()

    with pytest.raises(RuntimeError, match="bot is muted"):
        await _dispatch(adapter, "确认")

    assert adapter.executed == ["wait:确认"]


async def test_wrapper_error_after_framework_finished_keeps_the_framework_result(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    original = collector._try_handle_command

    async def post_processing_bug(adapter, chat_key, platform_channel, platform_user, platform_message, content_text):
        await original(adapter, chat_key, platform_channel, platform_user, platform_message, content_text)
        raise KeyError("plugin bookkeeping")

    monkeypatch.setattr(collector, "_try_handle_command", post_processing_bug)
    adapter = _Adapter()

    assert await _dispatch(adapter, "/sh uptime") is True
    assert adapter.executed == ["sh uptime"]
    # 普通聊天消息：框架实现返回 False，包装出错后同样沿用 False，消息照常往下走
    assert await _dispatch(adapter, "hello") is False
    assert adapter.executed == ["sh uptime"]
    assert len(collector._warned_command_hooks) == 1


async def test_wrapper_error_before_calling_the_framework_still_falls_back_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def inner_legacy(adapter, chat_key, platform_user, platform_message, content_text):
        return False

    async def outer(adapter, chat_key, platform_channel, platform_user, platform_message, content_text):
        return await inner_legacy(adapter, chat_key, platform_channel, platform_user, platform_message, content_text)  # type: ignore[call-arg]

    monkeypatch.setattr(collector, "_try_handle_command", outer)
    adapter = _Adapter()

    assert await _dispatch(adapter, "/sh uptime") is True
    assert adapter.executed == ["sh uptime"]
    assert len(collector._warned_command_hooks) == 1


async def test_progress_marker_is_cleared_after_dispatch(monkeypatch: pytest.MonkeyPatch) -> None:
    """框架实现在分发之外被直接调用时不留下上一次分发的进度"""
    _install_passthrough(monkeypatch)
    adapter = _Adapter()

    await _dispatch(adapter, "/sh uptime")

    assert collector._framework_hook_state.get() is None
