"""内置 qbob 实例不发「处理中」表情回应

qbob（QQ 官方机器人桥）没有消息表情回应，它把 `set_msg_emoji_like` 降级成一条引用原消息的「[托腮]」文字：
NA 每轮开始设一次、结束撤一次，群里每条回复前后各多出一条「[托腮]」。NapCat 等个人号框架照常发。
"""

from __future__ import annotations

from typing import Any, Dict, List

import pytest
from tortoise import Tortoise

from nekro_agent.adapters.onebot_v11 import adapter as adapter_module
from nekro_agent.adapters.onebot_v11.adapter import OnebotV11Adapter
from nekro_agent.models.db_adapter_instance import DBAdapterInstance
from nekro_agent.schemas.console import InstanceProvider


class FakeBot:
    def __init__(self) -> None:
        self.calls: List[Dict[str, Any]] = []

    async def call_api(self, api: str, **kwargs: Any) -> None:
        self.calls.append({"api": api, **kwargs})


@pytest.fixture
async def db():
    await Tortoise.init(db_url="sqlite://:memory:", modules={"models": ["nekro_agent.models"]})
    await Tortoise.generate_schemas()
    try:
        yield
    finally:
        await Tortoise.close_connections()


@pytest.fixture
def bot(monkeypatch: pytest.MonkeyPatch) -> FakeBot:
    fake = FakeBot()

    async def _bot_by_chat_key(_chat_key: str) -> FakeBot:
        return fake

    monkeypatch.setattr(adapter_module, "get_bot_by_chat_key", _bot_by_chat_key)
    return fake


async def _instance(key: str, provider: InstanceProvider) -> None:
    await DBAdapterInstance.create(
        adapter_key="onebot_v11",
        instance_key=key,
        display_name=key,
        provider=provider.value,
        status="active",
        provider_account_id="",
    )


async def _react(chat_key: str, status: bool) -> bool:
    # set_message_reaction 不读实例属性，借一个空对象当 self
    return await OnebotV11Adapter.set_message_reaction(object(), "123", status, chat_key)  # type: ignore[arg-type]


async def test_qbob_instance_sends_no_reaction(db: None, bot: FakeBot) -> None:
    await _instance("qb1", InstanceProvider.BUILTIN_QBOB)
    assert await _react("onebot_v11-qb1-group_100", True) is False
    assert await _react("onebot_v11-qb1-group_100", False) is False
    assert bot.calls == []


async def test_napcat_instance_still_reacts(db: None, bot: FakeBot) -> None:
    await _instance("nc1", InstanceProvider.BUILTIN_NAPCAT)
    assert await _react("onebot_v11-nc1-group_100", True) is True
    assert await _react("onebot_v11-nc1-group_100", False) is True
    assert [call["set"] for call in bot.calls] == ["true", "false"]
    assert all(call["api"] == "set_msg_emoji_like" for call in bot.calls)


async def test_unknown_instance_or_legacy_chat_key_still_reacts(db: None, bot: FakeBot) -> None:
    assert await _react("onebot_v11-ghost-group_100", True) is True
    assert len(bot.calls) == 1


async def test_db_error_falls_back_to_reacting(bot: FakeBot) -> None:
    # 没初始化数据库：查库抛错，按非 qbob 处理，照旧调一次
    assert await _react("onebot_v11-qb1-group_100", True) is True
    assert len(bot.calls) == 1
