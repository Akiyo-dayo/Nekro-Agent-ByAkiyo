"""扫码归属的时序竞态：NapCat 连上之后十几秒才公布登录账号

## 现场

内置 NapCat **先开反向 WS、后公布登录账号**，实测两者差约 17 秒。入站链路上的归属推导
（`claim_account_from_builtin_login`）只等得起几秒，等不到就把协议端登记成 `ob{QQ}` 待认领行；之后扫码轮询
拿到了账号，回写时被「账号已绑定到 ob{QQ}」挡住，只能人工去「并入既有实例」。

## 修法（本文件钉住）

1. 登记成待认领之后排一个后台跟进（`follow_up_builtin_login`），接着等候选容器公布账号；
2. 回写时挡路的若正是**本进程刚刚为这个号自动登记**的待认领行，直接走认领流程把它并进来；
   手工建的、早就存在的、窗口外的待认领行一律照旧拒绝、交给人工。
"""

from __future__ import annotations

import contextlib
from typing import Any, AsyncIterator, Dict, List, Optional, Tuple

import pytest
from tortoise import Tortoise

from nekro_agent.adapters.onebot_v11.core import instance as instance_module
from nekro_agent.models.db_adapter_instance import DBAdapterInstance
from nekro_agent.schemas.console import ContainerInfo, ContainerState
from nekro_agent.services.console import container_manager

ADAPTER = "onebot_v11"
ACCOUNT = "3000000001"
AUTO = f"ob{ACCOUNT}"
BUILTIN = "inst1"


@pytest.fixture
async def db(tmp_path, monkeypatch: pytest.MonkeyPatch):
    from nekro_agent.core.os_env import OsEnv

    monkeypatch.setattr(OsEnv, "DATA_DIR", str(tmp_path / "data"))
    await Tortoise.init(db_url="sqlite://:memory:", modules={"models": ["nekro_agent.models"]})
    await Tortoise.generate_schemas()
    instance_module.clear_instance_cache()
    instance_module._recent_auto_registrations.clear()  # noqa: SLF001
    try:
        yield
    finally:
        for task in list(instance_module._follow_up_tasks):  # noqa: SLF001
            task.cancel()
        instance_module._recent_auto_registrations.clear()  # noqa: SLF001
        instance_module.clear_instance_cache()
        await Tortoise.close_connections()


@pytest.fixture(autouse=True)
def fast_timing(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(container_manager, "LOGIN_ATTRIBUTION_RETRY_DELAYS", (0.0, 0.0))
    monkeypatch.setattr(container_manager, "LOGIN_FOLLOW_UP_INTERVAL_SECONDS", 0.0)


async def seed(instance_key: str, *, provider: str = "builtin_napcat", account: str = "", status: str = "unbound"):
    return await DBAdapterInstance.create(
        adapter_key=ADAPTER,
        instance_key=instance_key,
        display_name=instance_key,
        provider=provider,
        provider_account_id=account,
        status=status,
        enabled=True,
    )


class Prober:
    """「问容器登录的是谁」的替身：`answer` 可以随时改，模拟账号晚十几秒才公布"""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, answer: str = "") -> None:
        self.answer = answer
        self.calls: List[str] = []
        monkeypatch.setattr(container_manager, "read_container_login_account", self.read)

    async def read(self, instance: DBAdapterInstance) -> str:
        self.calls.append(instance.instance_key)
        return self.answer if instance.instance_key == BUILTIN else ""


class TestLateAccountIsMergedAutomatically:
    async def test_follow_up_binds_and_merges_the_freshly_registered_row(self, db, monkeypatch) -> None:
        await seed(BUILTIN)
        prober = Prober(monkeypatch, answer="")
        spawned: List[str] = []
        monkeypatch.setattr(instance_module, "_schedule_builtin_login_follow_up", spawned.append)

        # 入站第一步：容器还答不上 → 先登记成待认领行
        assert await instance_module.resolve_instance_key(ACCOUNT) == AUTO
        assert spawned == [ACCOUNT]

        # 十几秒后容器公布了账号，后台跟进这一轮问到了
        prober.answer = ACCOUNT
        owner = await container_manager.follow_up_builtin_login(ADAPTER, ACCOUNT)

        assert owner is not None and owner.instance_key == BUILTIN
        assert (await DBAdapterInstance.get(instance_key=BUILTIN)).provider_account_id == ACCOUNT
        auto = await DBAdapterInstance.get(instance_key=AUTO)
        assert auto.provider_account_id == ""
        assert auto.status == "archived"
        # 入站路由跟着走：下一条消息解析到内置实例
        assert await instance_module.resolve_instance_key(ACCOUNT) == BUILTIN

    async def test_qrcode_polling_also_merges(self, db, monkeypatch) -> None:
        """扫码弹窗开着时，它的轮询先拿到账号：同一条回写路径，同样自动并入"""
        builtin = await seed(BUILTIN)
        Prober(monkeypatch, answer="")
        monkeypatch.setattr(instance_module, "_schedule_builtin_login_follow_up", lambda _self_id: None)
        assert await instance_module.resolve_instance_key(ACCOUNT) == AUTO

        async def fake_info(_instance: DBAdapterInstance) -> Optional[ContainerInfo]:
            return ContainerInfo(name="nekro_napcat_inst1", state=ContainerState.RUNNING)

        @contextlib.asynccontextmanager
        async def fake_session(*_args, **_kwargs) -> AsyncIterator[Optional[Tuple[Any, str, str]]]:
            yield (None, "http://napcat", "cred")

        async def fake_call(_client, _base_url, _method, path: str, _credential, json_body=None):  # noqa: ARG001
            if path.endswith("/CheckLoginStatus"):
                data: Dict[str, Any] = {"isLogin": True, "qrcodeurl": ""}
            elif path.endswith("/GetQQLoginInfo"):
                data = {"uid": "u_x", "uin": ACCOUNT, "nick": "n"}
            else:
                return None
            return container_manager._NapCatEnvelope(code=0, data=data)  # noqa: SLF001

        monkeypatch.setattr(container_manager, "get_container_info", fake_info)
        monkeypatch.setattr(container_manager, "_webui_session", fake_session)
        monkeypatch.setattr(container_manager, "_webui_call", fake_call)

        result = await container_manager.get_login_qrcode(builtin)

        assert result.bound_account_id == ACCOUNT
        assert (await DBAdapterInstance.get(instance_key=AUTO)).status == "archived"

    async def test_follow_up_stops_when_nobody_is_waiting_for_an_account(self, db, monkeypatch) -> None:
        prober = Prober(monkeypatch, answer=ACCOUNT)

        assert await container_manager.follow_up_builtin_login(ADAPTER, ACCOUNT) is None
        assert prober.calls == []

    async def test_follow_up_gives_up_after_its_window(self, db, monkeypatch) -> None:
        await seed(BUILTIN)
        prober = Prober(monkeypatch, answer="")
        monkeypatch.setattr(container_manager, "LOGIN_FOLLOW_UP_WINDOW_SECONDS", 0.0)

        assert await container_manager.follow_up_builtin_login(ADAPTER, ACCOUNT) is None
        assert prober.calls == [BUILTIN]

    async def test_registration_schedules_the_follow_up(self, db, monkeypatch) -> None:
        """调用点接上了：自动登记之后真的排了后台跟进，而且它会把这一行并进来"""
        await seed(BUILTIN)
        prober = Prober(monkeypatch, answer="")

        assert await instance_module.resolve_instance_key(ACCOUNT) == AUTO
        prober.answer = ACCOUNT
        tasks = list(instance_module._follow_up_tasks)  # noqa: SLF001
        assert len(tasks) == 1
        await tasks[0]

        assert (await DBAdapterInstance.get(instance_key=BUILTIN)).provider_account_id == ACCOUNT


class TestOnlyTheFreshRowIsMerged:
    async def test_manually_created_unclaimed_row_still_blocks(self, db) -> None:
        """不是本进程为这个号自动登记的（重启前登记的、手工建的），照旧交给人工认领"""
        await seed(AUTO, provider="onebot_v11", account=ACCOUNT, status="unclaimed")
        builtin = await seed(BUILTIN)

        assert await container_manager.bind_login_account(builtin, ACCOUNT) is False
        assert (await DBAdapterInstance.get(instance_key=AUTO)).status == "unclaimed"

    async def test_registration_outside_the_window_still_blocks(self, db, monkeypatch) -> None:
        await seed(AUTO, provider="onebot_v11", account=ACCOUNT, status="unclaimed")
        builtin = await seed(BUILTIN)
        instance_module._note_auto_registration(ACCOUNT, AUTO)  # noqa: SLF001
        monkeypatch.setattr(instance_module, "AUTO_REGISTRATION_MERGE_WINDOW_SECONDS", -1)

        assert await container_manager.bind_login_account(builtin, ACCOUNT) is False

    async def test_already_claimed_row_is_never_taken(self, db) -> None:
        """人已经认领过的行（不再是待认领）不动，哪怕它是本进程登记出来的"""
        await seed(AUTO, provider="onebot_v11", account=ACCOUNT, status="offline")
        builtin = await seed(BUILTIN)
        instance_module._note_auto_registration(ACCOUNT, AUTO)  # noqa: SLF001

        assert await container_manager.bind_login_account(builtin, ACCOUNT) is False
        assert (await DBAdapterInstance.get(instance_key=AUTO)).provider_account_id == ACCOUNT

    async def test_fresh_row_is_merged(self, db) -> None:
        await seed(AUTO, provider="onebot_v11", account=ACCOUNT, status="unclaimed")
        builtin = await seed(BUILTIN)
        instance_module._note_auto_registration(ACCOUNT, AUTO)  # noqa: SLF001

        assert await container_manager.bind_login_account(builtin, ACCOUNT) is True
        assert (await DBAdapterInstance.get(instance_key=BUILTIN)).provider_account_id == ACCOUNT
        assert not instance_module.was_auto_registered_recently(ACCOUNT, AUTO)
