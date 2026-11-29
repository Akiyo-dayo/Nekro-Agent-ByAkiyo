"""账号落到实例上之后让协议端重连，超级用户命令当场生效

## 修的是什么

超级用户的来源判定看**握手记录**（`super_users.judge_onebot_source`）：握手时账号还没绑到这个实例的连接
（待认领、还没绑定、部署级令牌为空时不校验），认领 / 并入 / 扫码回写之后照样判不可信。令牌不同的旧连接会被复核断掉，
令牌相同的那一格却一直留着——实测：并入之后私聊 `/na-on` 被回「仅限高级用户」，协议端重连一次才好，界面上什么都不说。

现在绑定之后主动断开「握手不是凭这个实例」的连接（判据与超级用户判定同一份 `handshake_speaks_for_instance`），
协议端按重连间隔连回来，新握手直接解析到这个实例；凭这个实例握手的连接不动。
"""

from __future__ import annotations

import json
from typing import Any, Dict, List, MutableMapping, Optional

import pytest
from tortoise import Tortoise

from nekro_agent.adapters.onebot_v11.core import access_token as gate
from nekro_agent.adapters.onebot_v11.core.access_token import (
    HandshakeRecord,
    LiveConnection,
    TokenSource,
    request_reconnect_for_binding,
)
from nekro_agent.models.db_adapter_instance import DBAdapterInstance
from nekro_agent.services.console import container_manager, instance_manager
from nekro_agent.services.user.token_exposure import token_fingerprint

ONEBOT = "onebot_v11"
ACCOUNT = "40001"
OTHER = "40002"
INSTANCE_TOKEN = "instance-token-abc"


@pytest.fixture(autouse=True)
def isolated_state(tmp_path, monkeypatch: pytest.MonkeyPatch):
    from nekro_agent.core.os_env import OsEnv
    from nekro_agent.services.user import token_exposure

    monkeypatch.setattr(OsEnv, "DATA_DIR", str(tmp_path / "data"))
    token_exposure._write([], seeded=True)  # noqa: SLF001
    monkeypatch.setattr(token_exposure, "_rebuild_pending", False)
    monkeypatch.setattr(token_exposure, "_rebuild_lock", None)
    monkeypatch.setattr(token_exposure, "_unwritten_fingerprints", set())
    # 现场形态：部署级令牌留空（握手不校验，未绑定账号的握手记录里实例与令牌指纹都是空的）
    monkeypatch.delenv("ONEBOT_ACCESS_TOKEN", raising=False)
    gate._live_connections.clear()  # noqa: SLF001
    gate._revalidation_scheduled = False  # noqa: SLF001
    yield
    gate._live_connections.clear()  # noqa: SLF001
    gate._revalidation_scheduled = False  # noqa: SLF001


@pytest.fixture
async def db():
    await Tortoise.init(db_url="sqlite://:memory:", modules={"models": ["nekro_agent.models"]})
    await Tortoise.generate_schemas()
    try:
        yield
    finally:
        await Tortoise.close_connections()


class RecordingConnection(LiveConnection):
    def __init__(self, handshake: HandshakeRecord) -> None:
        self.sent: List[Dict[str, Any]] = []
        super().__init__(handshake, self._record)

    async def _record(self, message: MutableMapping[str, Any]) -> None:
        self.sent.append(dict(message))


def register(
    *,
    self_id: str = ACCOUNT,
    instance_key: str = "",
    source: TokenSource = TokenSource.DEPLOYMENT,
    expected: str = "",
    presented: str = INSTANCE_TOKEN,
) -> RecordingConnection:
    connection = RecordingConnection(
        HandshakeRecord(
            self_id=self_id,
            source=source,
            instance_key=instance_key,
            token_fingerprint=token_fingerprint(expected),
            presented_fingerprint=token_fingerprint(presented),
        ),
    )
    gate._live_connections.add(connection)  # noqa: SLF001
    return connection


async def add_instance(
    instance_key: str,
    *,
    account: str = "",
    token: str = "",
    status: str = "offline",
    provider: str = "builtin_napcat",
    tenant_id: Optional[int] = None,
) -> DBAdapterInstance:
    return await DBAdapterInstance.create(
        adapter_key=ONEBOT,
        instance_key=instance_key,
        display_name=instance_key,
        provider=provider,
        provider_account_id=account,
        status=status,
        enabled=True,
        tenant_id=tenant_id,
        metadata_json=json.dumps({"access_token": token}) if token else "",
    )


class TestRequestReconnectForBinding:
    async def test_connection_that_handshook_unbound_is_cut(self) -> None:
        stale = register(instance_key="", source=TokenSource.DEPLOYMENT, expected="")

        assert request_reconnect_for_binding(ACCOUNT, "inst1", INSTANCE_TOKEN, delay=0) == 1

        assert stale.closed is True

    async def test_connection_that_handshook_as_another_instance_is_cut(self) -> None:
        stale = register(instance_key="ob40001", source=TokenSource.DEPLOYMENT, expected="")

        assert request_reconnect_for_binding(ACCOUNT, "inst1", INSTANCE_TOKEN, delay=0) == 1
        assert stale.closed is True

    async def test_connection_already_speaking_for_the_instance_is_kept(self) -> None:
        """内置 NapCat 首次扫码凭待绑实例自己那枚令牌连上来：已经可信，不该白白断一次"""
        good = register(instance_key="inst1", source=TokenSource.AWAITING_ACCOUNT, expected=INSTANCE_TOKEN)

        assert request_reconnect_for_binding(ACCOUNT, "inst1", INSTANCE_TOKEN, delay=0) == 0
        assert good.closed is False

    async def test_other_accounts_are_untouched(self) -> None:
        other = register(self_id=OTHER, instance_key="", expected="")

        assert request_reconnect_for_binding(ACCOUNT, "inst1", INSTANCE_TOKEN, delay=0) == 0
        assert other.closed is False

    async def test_no_expected_token_means_nothing_to_gain(self) -> None:
        """不校验令牌时超级用户恒判不可信，重连改变不了，不断"""
        stale = register(instance_key="", expected="")

        assert request_reconnect_for_binding(ACCOUNT, "inst1", "", delay=0) == 0
        assert stale.closed is False

    async def test_cut_is_deferred_so_the_triggering_event_can_finish(self) -> None:
        import asyncio

        stale = register(instance_key="", expected="")

        assert request_reconnect_for_binding(ACCOUNT, "inst1", INSTANCE_TOKEN, delay=0.05) == 1
        assert stale.closed is False
        await asyncio.sleep(0.1)
        assert stale.closed is True


class TestRequestProtocolReconnect:
    async def test_tenant_instance_is_skipped(self, db) -> None:
        stale = register(instance_key="", expected="")
        instance = await add_instance("inst1", account=ACCOUNT, token=INSTANCE_TOKEN, tenant_id=7)

        assert instance_manager.request_protocol_reconnect(instance) == 0
        assert stale.closed is False

    async def test_platform_instance_reconnects(self, db) -> None:
        register(instance_key="", expected="")
        instance = await add_instance("inst1", account=ACCOUNT, token=INSTANCE_TOKEN)

        # 默认延迟 1 秒才断：这里只看挑中了几条
        assert instance_manager.request_protocol_reconnect(instance) == 1


class TestBindingPathsRequestReconnect:
    async def test_login_writeback_reconnects_the_unbound_connection(
        self,
        db,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        calls: List[str] = []
        real = gate.request_reconnect_for_binding

        def spy(account: str, instance_key: str, token: str, **kwargs: Any) -> int:
            calls.append(f"{account}->{instance_key}")
            return real(account, instance_key, token, delay=0)

        monkeypatch.setattr(gate, "request_reconnect_for_binding", spy)
        stale = register(instance_key="", expected="")
        instance = await add_instance("inst1", token=INSTANCE_TOKEN, status="unbound")

        assert await container_manager.bind_login_account(instance, ACCOUNT) is True

        assert calls == [f"{ACCOUNT}->inst1"]
        assert stale.closed is True

    async def test_adopting_into_an_instance_reconnects_and_says_so(
        self,
        db,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """实测形态：账号先被登记成待认领行，NapCat 出示的是目标实例的令牌（复核放行、不断），
        握手记录却指着待认领行——并入之后超级用户判不可信，直到重连"""

        real = gate.request_reconnect_for_binding

        def no_delay(account: str, instance_key: str, token: str, **_kwargs: Any) -> int:
            return real(account, instance_key, token, delay=0)

        monkeypatch.setattr(gate, "request_reconnect_for_binding", no_delay)
        source = await add_instance("ob40001", account=ACCOUNT, status="unclaimed", provider="onebot_v11")
        target = await add_instance("inst1", token=INSTANCE_TOKEN, status="unbound")
        stale = register(instance_key=source.instance_key, source=TokenSource.DEPLOYMENT, expected="")

        outcome = await instance_manager.adopt_unclaimed_instance(source, target)

        assert outcome.account_moved is True
        assert outcome.reconnect_requested == 1
        assert stale.closed is True
