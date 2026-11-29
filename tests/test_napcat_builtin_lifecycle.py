"""内置 NapCat：接网、反连地址与建容器失败的处理

## 这份测试在守什么

1. **网络按 NA 实际加入的网络来选**（`select_napcat_network`）：之前只认名字以 `nekro_network` 结尾的网络，
   且探测前先用「64 位十六进制」过滤 `/etc/hostname`——Docker 默认写进去的是 12 位短 ID，探测永远跳过，
   回落到写死的 `nekro_network`。设了 `INSTANCE_NAME` 或用 dev compose（`nekro_dev_network`）时，
   NapCat 就建在一张不存在的网络上。
2. **探测不到要报错，不再静默回落**（`_resolve_nekro_network`）。
3. **反连地址用 NA 在那张网络上真能解析到的名字**（`select_self_host_on_network`）：配置的主机名不在
   NA 的容器名 / 别名里时，改用容器名。
4. **建容器时启动失败**：把刚建出来的半成品删掉，原因带回前端（向导之前停在「Start container」一直转圈）。
"""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest
from aiodocker.exceptions import DockerError
from tortoise import Tortoise

from nekro_agent.core.os_env import OsEnv
from nekro_agent.models.db_adapter_instance import DBAdapterInstance
from nekro_agent.schemas.errors import NapCatOperationError
from nekro_agent.services.console import container_manager

ACCOUNT = "3000000001"


# ---------------------------------------------------------------------------
# 一、选网络（纯函数）
# ---------------------------------------------------------------------------


def endpoint(*aliases: str) -> Dict[str, Any]:
    return {"Aliases": list(aliases) or None}


class TestSelectNapcatNetwork:
    @pytest.mark.parametrize(
        ("networks", "expected"),
        [
            pytest.param({"nekro_network": endpoint("nekro_agent")}, "nekro_network", id="标准 compose"),
            pytest.param(
                {"na_a_nekro_network": endpoint("nekro_agent")}, "na_a_nekro_network", id="设了 INSTANCE_NAME"
            ),
            pytest.param({"nekro_dev_network": endpoint("nekro_agent")}, "nekro_dev_network", id="dev compose"),
            pytest.param({"mystack_default": endpoint("app")}, "mystack_default", id="自己写的编排文件"),
            pytest.param(
                {"bridge": endpoint(), "nekro_network": endpoint("nekro_agent")},
                "nekro_network",
                id="默认网桥不算",
            ),
            pytest.param(
                {
                    "nekro_network": endpoint("nekro_agent"),
                    "abcnekro_sandbox_net": endpoint(),
                    "abcnekro_cc_net": endpoint(),
                    "abcnekro_cc_net_t3": endpoint(),
                },
                "nekro_network",
                id="NA 自己建的沙盒 / 工作区网络不算",
            ),
            pytest.param(
                {"na_nekro_network": endpoint("nekro_agent", "abc123"), "manual_net": endpoint()},
                "na_nekro_network",
                id="多张网络时取 NA 有别名的那张",
            ),
        ],
    )
    def test_picks_the_network_na_is_actually_on(self, networks: Dict[str, Any], expected: str) -> None:
        network, _candidates = container_manager.select_napcat_network(networks)
        assert network == expected

    @pytest.mark.parametrize(
        "networks",
        [
            pytest.param({"bridge": endpoint()}, id="只在默认网桥上"),
            pytest.param({}, id="一张网络都没有"),
            pytest.param({"a_net": endpoint("x"), "b_net": endpoint("y")}, id="两张都有别名"),
            pytest.param({"a_net": endpoint(), "b_net": endpoint()}, id="两张都没别名"),
        ],
    )
    def test_ambiguous_or_missing_selects_nothing(self, networks: Dict[str, Any]) -> None:
        network, _candidates = container_manager.select_napcat_network(networks)
        assert network == ""

    def test_docker_supplied_names_are_not_compose_aliases(self) -> None:
        """容器名、短 ID、DNSNames 是 Docker 自己补的，手工接上去的网络也有：不能拿来区分 compose 网络"""
        short_id = "0123456789ab"
        networks = {
            "na_nekro_network": {
                "Aliases": ["nekro_agent", short_id],
                "DNSNames": ["na-nekro_agent-1", short_id, "nekro_agent"],
            },
            "manual_net": {"Aliases": [short_id], "DNSNames": ["na-nekro_agent-1", short_id]},
            "manual_net2": {"Aliases": ["na-nekro_agent-1"], "DNSNames": ["na-nekro_agent-1"]},
        }
        network, _candidates = container_manager.select_napcat_network(
            networks, self_names=("na-nekro_agent-1", short_id + "cd" * 26, short_id)
        )
        assert network == "na_nekro_network"

    def test_explicit_network_wins_only_if_na_is_on_it(self) -> None:
        networks = {"a_net": endpoint("x"), "b_net": endpoint("y")}
        assert container_manager.select_napcat_network(networks, "b_net")[0] == "b_net"
        assert container_manager.select_napcat_network(networks, "c_net")[0] == ""


# ---------------------------------------------------------------------------
# 二、反连主机名（纯函数）
# ---------------------------------------------------------------------------


def na_info(container_name: str, networks: Dict[str, Any]) -> Dict[str, Any]:
    return {"Name": f"/{container_name}", "NetworkSettings": {"Networks": networks}}


class TestSelectSelfHost:
    def test_configured_name_that_resolves_is_kept(self) -> None:
        info = na_info("na_a_nekro_agent", {"na_a_nekro_network": endpoint("nekro_agent", "abc123")})
        assert container_manager.select_self_host_on_network(info, "na_a_nekro_network", "nekro_agent") == "nekro_agent"

    def test_configured_name_equal_to_container_name_is_kept(self) -> None:
        info = na_info("na_a_nekro_agent", {"na_a_nekro_network": endpoint()})
        assert (
            container_manager.select_self_host_on_network(info, "na_a_nekro_network", "na_a_nekro_agent")
            == "na_a_nekro_agent"
        )

    def test_unresolvable_configured_name_falls_back_to_the_container_name(self) -> None:
        """实测形态：配置回落到 `nekro_agent`，而 NA 的容器名是别的，网络上也没有这个别名"""
        info = na_info("prod_na", {"prod_net": endpoint("app", "abc123")})
        assert container_manager.select_self_host_on_network(info, "prod_net", "nekro_agent") == "prod_na"

    def test_dns_names_count_as_known_names(self) -> None:
        info = na_info("prod_na", {"prod_net": {"Aliases": None, "DNSNames": ["prod_na", "nekro_agent"]}})
        assert container_manager.select_self_host_on_network(info, "prod_net", "nekro_agent") == "nekro_agent"


# ---------------------------------------------------------------------------
# 三、探测：报错而不是回落；结果进反连地址
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def reset_probe_cache(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(container_manager, "_resolved_network_target", None)
    monkeypatch.setattr(OsEnv, "NAPCAT_NETWORK", "")
    monkeypatch.setattr(OsEnv, "SELF_HOSTNAME", "")
    monkeypatch.setattr(OsEnv, "INSTANCE_NAME", "")
    yield


def install_self_info(monkeypatch: pytest.MonkeyPatch, info: Optional[Dict[str, Any]]) -> List[int]:
    calls: List[int] = []

    async def fake(_docker: Any) -> Optional[Dict[str, Any]]:
        calls.append(1)
        return info

    monkeypatch.setattr(container_manager, "_resolve_self_container_info", fake)
    return calls


class TestResolveNekroNetwork:
    async def test_success_is_cached_and_feeds_the_reverse_ws_host(self, monkeypatch: pytest.MonkeyPatch) -> None:
        calls = install_self_info(monkeypatch, na_info("prod_na", {"prod_net": endpoint("app")}))

        first = await container_manager._resolve_nekro_network(None)  # type: ignore[arg-type]  # noqa: SLF001
        second = await container_manager._resolve_nekro_network(None)  # type: ignore[arg-type]  # noqa: SLF001

        assert first == container_manager.NekroNetworkTarget(network="prod_net", host="prod_na")
        assert second == first
        assert calls == [1]
        assert container_manager.resolved_self_hostname() == "prod_na"

    async def test_unknown_self_container_raises_instead_of_guessing(self, monkeypatch: pytest.MonkeyPatch) -> None:
        install_self_info(monkeypatch, None)

        with pytest.raises(container_manager.NekroNetworkUnresolvedError):
            await container_manager._resolve_nekro_network(None)  # type: ignore[arg-type]  # noqa: SLF001
        # 失败不缓存，也不留下写死的默认网络名
        assert container_manager._resolved_network_target is None  # noqa: SLF001

    async def test_ambiguous_networks_raise_and_name_the_override(self, monkeypatch: pytest.MonkeyPatch) -> None:
        install_self_info(monkeypatch, na_info("na", {"a_net": endpoint("x"), "b_net": endpoint("y")}))

        with pytest.raises(container_manager.NekroNetworkUnresolvedError) as excinfo:
            await container_manager._resolve_nekro_network(None)  # type: ignore[arg-type]  # noqa: SLF001

        assert "NEKRO_NAPCAT_NETWORK" in str(excinfo.value)

    async def test_explicit_override(self, monkeypatch: pytest.MonkeyPatch) -> None:
        install_self_info(monkeypatch, na_info("na", {"a_net": endpoint("x"), "b_net": endpoint("y")}))
        monkeypatch.setattr(OsEnv, "NAPCAT_NETWORK", "b_net")

        target = await container_manager._resolve_nekro_network(None)  # type: ignore[arg-type]  # noqa: SLF001

        assert target.network == "b_net"

    def test_without_probe_the_configured_hostname_is_used(self) -> None:
        assert container_manager.resolved_self_hostname() == "nekro_agent"


# ---------------------------------------------------------------------------
# 四、建容器：接网、反连地址
# ---------------------------------------------------------------------------


class _FakeContainer:
    def __init__(self, name: str, info: Dict[str, Any], start_error: Optional[DockerError] = None) -> None:
        self.name = name
        self.info = info
        self.start_error = start_error
        self.calls: List[str] = []

    async def show(self) -> Dict[str, Any]:
        return self.info

    async def start(self) -> None:
        self.calls.append("start")
        if self.start_error is not None:
            raise self.start_error

    async def stop(self, t: int = 0) -> None:
        self.calls.append(f"stop:{t}")

    async def restart(self, t: int = 0) -> None:
        self.calls.append(f"restart:{t}")

    async def delete(self, force: bool = False) -> None:
        self.calls.append(f"delete:{force}")


class _FakeContainers:
    def __init__(self, state: Dict[str, Any]) -> None:
        self._state = state

    async def get(self, name: str) -> _FakeContainer:
        container = self._state["containers"].get(name)
        if container is None:
            raise DockerError(404, {"message": f"No such container: {name}"})
        return container

    async def create(self, config: Dict[str, Any], name: str) -> _FakeContainer:
        self._state["created"].append((name, config))
        container = _FakeContainer(
            name,
            {
                "Name": f"/{name}",
                "Config": {"Labels": dict(config.get("Labels") or {}), "Image": config.get("Image", "")},
                "HostConfig": {"Binds": list((config.get("HostConfig") or {}).get("Binds") or [])},
                "State": {"Status": "running", "StartedAt": "2026-01-01T00:00:00Z"},
            },
            start_error=self._state.get("start_error"),
        )
        self._state["containers"][name] = container
        return container


class _FakeImages:
    async def inspect(self, image: str) -> Dict[str, Any]:  # noqa: ARG002
        return {"Id": "sha256:" + "0" * 64}


class _FakeDocker:
    def __init__(self, state: Dict[str, Any]) -> None:
        self.containers = _FakeContainers(state)
        self.images = _FakeImages()

    async def close(self) -> None:
        return None


@pytest.fixture
def docker(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Dict[str, Any]:
    import aiodocker

    data_dir = tmp_path / "data" / "nekro_agent"
    data_dir.mkdir(parents=True)
    monkeypatch.setattr(OsEnv, "DATA_DIR", str(data_dir))
    state: Dict[str, Any] = {"containers": {}, "created": []}
    monkeypatch.setattr(aiodocker, "Docker", lambda *_a, **_k: _FakeDocker(state))
    return state


@pytest.fixture
async def db():
    await Tortoise.init(db_url="sqlite://:memory:", modules={"models": ["nekro_agent.models"]})
    await Tortoise.generate_schemas()
    try:
        yield
    finally:
        await Tortoise.close_connections()


async def seed(instance_key: str = "inst1", account: str = "") -> DBAdapterInstance:
    return await DBAdapterInstance.create(
        adapter_key="onebot_v11",
        instance_key=instance_key,
        display_name=instance_key,
        provider="builtin_napcat",
        provider_account_id=account,
        status="unbound" if not account else "offline",
        enabled=True,
    )


def managed_url(instance: DBAdapterInstance) -> str:
    config = container_manager._read_config_file(instance)  # noqa: SLF001
    assert config is not None
    return [entry for entry in config.network.websocketClients if entry.name == "nekro_agent"][0].url


class TestCreateContainerNetwork:
    async def test_container_joins_the_probed_network_and_dials_back_by_a_resolvable_name(
        self,
        db,
        docker: Dict[str, Any],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr(OsEnv, "RUN_IN_DOCKER", True)
        install_self_info(monkeypatch, na_info("prod_na", {"nekro_dev_network": endpoint("app")}))
        instance = await seed()

        await container_manager.create_container(instance, auto_pull=False)

        ((_name, config),) = docker["created"]
        assert config["HostConfig"]["NetworkMode"] == "nekro_dev_network"
        assert managed_url(instance).startswith("ws://prod_na:")

    async def test_unresolved_network_fails_before_creating_anything(
        self,
        db,
        docker: Dict[str, Any],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr(OsEnv, "RUN_IN_DOCKER", True)
        install_self_info(monkeypatch, na_info("na", {"bridge": endpoint()}))
        instance = await seed()

        with pytest.raises(NapCatOperationError):
            await container_manager.create_container(instance, auto_pull=False)

        assert docker["created"] == []

    async def test_outside_docker_no_network_is_set(
        self, db, docker: Dict[str, Any], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(OsEnv, "RUN_IN_DOCKER", False)
        calls = install_self_info(monkeypatch, None)
        instance = await seed()

        await container_manager.create_container(instance, auto_pull=False)

        ((_name, config),) = docker["created"]
        assert "NetworkMode" not in config["HostConfig"]
        assert calls == []


# ---------------------------------------------------------------------------
# 五、建容器启动失败：删掉半成品、原因带回去；零时间不交给前端
# ---------------------------------------------------------------------------


class TestCreateContainerStartFailure:
    async def test_start_failure_removes_the_half_built_container_and_explains_why(
        self,
        db,
        docker: Dict[str, Any],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr(OsEnv, "RUN_IN_DOCKER", False)
        docker["start_error"] = DockerError(404, {"message": "network nekro_network not found"})
        instance = await seed()

        with pytest.raises(NapCatOperationError) as excinfo:
            await container_manager.create_container(instance, auto_pull=False)

        ((name, _config),) = docker["created"]
        assert docker["containers"][name].calls == ["start", "delete:True"]
        message_zh = str(excinfo.value)
        assert "网络不存在" in message_zh and "nekro_network not found" in message_zh
        from nekro_agent.schemas.i18n import SupportedLang

        message_en = excinfo.value.get_message(SupportedLang.EN_US)
        assert message_en.startswith("Starting the container failed:")
        assert "快速" not in message_en and "启动" not in message_en
        # 元数据里不记一个不存在的容器
        await instance.refresh_from_db()
        assert container_manager.read_container_metadata(instance).container_name == ""

    async def test_other_docker_errors_keep_dockers_own_words(
        self,
        db,
        docker: Dict[str, Any],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr(OsEnv, "RUN_IN_DOCKER", False)
        docker["start_error"] = DockerError(500, {"message": "OCI runtime create failed"})
        instance = await seed()

        with pytest.raises(NapCatOperationError) as excinfo:
            await container_manager.create_container(instance, auto_pull=False)

        assert "OCI runtime create failed" in str(excinfo.value)


class TestNormalizeDockerTime:
    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            pytest.param("0001-01-01T00:00:00Z", None, id="从没启动过的零时间"),
            pytest.param(None, None, id="字段缺失（之前是字符串 None）"),
            pytest.param("", None, id="空串"),
            pytest.param("2026-11-28T11:00:51.123456789Z", "2026-11-28T11:00:51.123456789Z", id="正常时间原样"),
        ],
    )
    def test_values(self, raw: Any, expected: Optional[str]) -> None:
        assert container_manager.normalize_docker_time(raw) == expected


# ---------------------------------------------------------------------------
# 六、快速登录：建容器带账号、绑定后写自动登录、接口给出明确原因
# ---------------------------------------------------------------------------


class TestQuickLoginParameters:
    async def test_known_account_is_passed_as_the_quick_login_env(self, db, docker: Dict[str, Any]) -> None:
        instance = await seed(account=ACCOUNT)

        await container_manager.create_container(instance, auto_pull=False)

        ((_name, config),) = docker["created"]
        assert config["Env"] == [f"ACCOUNT={ACCOUNT}"]

    async def test_unknown_account_sets_no_env(self, db, docker: Dict[str, Any]) -> None:
        instance = await seed()

        await container_manager.create_container(instance, auto_pull=False)

        ((_name, config),) = docker["created"]
        assert "Env" not in config

    async def test_auto_login_account_is_merged_into_webui_json(self, db, docker: Dict[str, Any]) -> None:
        import json

        instance = await seed(account=ACCOUNT)
        config_dir = container_manager.get_napcat_config_dir(instance.instance_key)
        config_dir.mkdir(parents=True)
        (config_dir / "webui.json").write_text(json.dumps({"token": "keep-me", "port": 6099}), encoding="utf-8")

        assert container_manager._write_auto_login_account(instance) is True  # noqa: SLF001
        assert container_manager._write_auto_login_account(instance) is False  # noqa: SLF001

        written = json.loads((config_dir / "webui.json").read_text(encoding="utf-8"))
        assert written == {"token": "keep-me", "port": 6099, "autoLoginAccount": ACCOUNT}

    async def test_missing_webui_json_is_left_alone(self, db, docker: Dict[str, Any]) -> None:
        instance = await seed(account=ACCOUNT)

        assert container_manager._write_auto_login_account(instance) is False  # noqa: SLF001
        assert not (container_manager.get_napcat_config_dir(instance.instance_key) / "webui.json").exists()

    async def test_login_writeback_records_the_auto_login_account(self, db, docker: Dict[str, Any]) -> None:
        import json

        instance = await seed()
        config_dir = container_manager.get_napcat_config_dir(instance.instance_key)
        config_dir.mkdir(parents=True)
        (config_dir / "webui.json").write_text(json.dumps({"token": "t"}), encoding="utf-8")

        assert await container_manager.bind_login_account(instance, ACCOUNT) is True

        assert json.loads((config_dir / "webui.json").read_text(encoding="utf-8"))["autoLoginAccount"] == ACCOUNT


class FakeWebUI:
    """WebUI 的替身：按路径给出信封，记下调用顺序"""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, *, available: bool = True) -> None:
        import contextlib

        from nekro_agent.schemas.console import ContainerInfo, ContainerState

        self.logged_in_uin = ""
        self.quick_list: Any = []
        self.set_quick: Optional[Dict[str, Any]] = {"code": 0, "data": {}}
        self.calls: List[str] = []

        async def fake_info(_instance: DBAdapterInstance) -> ContainerInfo:
            return ContainerInfo(name="nekro_napcat_inst1", state=ContainerState.RUNNING)

        @contextlib.asynccontextmanager
        async def fake_session(*_args: Any, **_kwargs: Any):
            yield (None, "http://napcat", "cred") if available else None

        async def fake_call(_client: Any, _base: str, _method: str, path: str, _cred: str, json_body: Any = None):  # noqa: ARG001
            self.calls.append(path.rsplit("/", 1)[-1])
            if path.endswith("/GetQQLoginInfo"):
                data: Any = {"uid": "", "uin": self.logged_in_uin, "nick": ""}
                return container_manager._NapCatEnvelope(code=0, data=data)  # noqa: SLF001
            if path.endswith("/GetQuickLoginListNew"):
                return container_manager._NapCatEnvelope(code=0, data=self.quick_list)  # noqa: SLF001
            if path.endswith("/SetQuickLogin"):
                if self.set_quick is None:
                    return None
                return container_manager._NapCatEnvelope.model_validate(self.set_quick)  # noqa: SLF001
            return None

        monkeypatch.setattr(container_manager, "get_container_info", fake_info)
        monkeypatch.setattr(container_manager, "_webui_session", fake_session)
        monkeypatch.setattr(container_manager, "_webui_call", fake_call)


class TestQuickLoginErrors:
    async def test_already_logged_in_is_an_answer_not_a_500(self, db, monkeypatch: pytest.MonkeyPatch) -> None:
        instance = await seed(account=ACCOUNT)
        webui = FakeWebUI(monkeypatch)
        webui.logged_in_uin = ACCOUNT

        message = await container_manager.quick_login(instance)

        assert ACCOUNT in message and "已经登录" in message
        assert "SetQuickLogin" not in webui.calls

    async def test_unreachable_webui_says_why_in_both_languages(self, db, monkeypatch: pytest.MonkeyPatch) -> None:
        from nekro_agent.schemas.errors import NapCatStateError
        from nekro_agent.schemas.i18n import SupportedLang

        instance = await seed(account=ACCOUNT)
        FakeWebUI(monkeypatch, available=False)

        with pytest.raises(NapCatStateError) as excinfo:
            await container_manager.quick_login(instance)

        assert excinfo.value.http_status == 409
        assert "WebUI" in str(excinfo.value)
        english = excinfo.value.get_message(SupportedLang.EN_US)
        assert english.startswith("Quick login failed:")
        assert "快速登录" not in english

    async def test_bound_account_without_a_cache_asks_for_a_scan(self, db, monkeypatch: pytest.MonkeyPatch) -> None:
        from nekro_agent.schemas.errors import NapCatStateError

        instance = await seed(account=ACCOUNT)
        webui = FakeWebUI(monkeypatch)
        webui.quick_list = [{"uin": "1000000008", "isQuickLogin": True}]

        with pytest.raises(NapCatStateError) as excinfo:
            await container_manager.quick_login(instance)

        assert "扫码" in str(excinfo.value)
        assert "SetQuickLogin" not in webui.calls

    async def test_napcat_refusal_is_relayed(self, db, monkeypatch: pytest.MonkeyPatch) -> None:
        instance = await seed(account=ACCOUNT)
        webui = FakeWebUI(monkeypatch)
        webui.quick_list = [{"uin": int(ACCOUNT), "isQuickLogin": True}]
        webui.set_quick = {"code": -1, "message": "QuickLogin Failed"}

        with pytest.raises(NapCatOperationError) as excinfo:
            await container_manager.quick_login(instance)

        assert "QuickLogin Failed" in str(excinfo.value)

    async def test_numeric_uin_in_the_cache_list_is_accepted(self, db, monkeypatch: pytest.MonkeyPatch) -> None:
        instance = await seed()
        webui = FakeWebUI(monkeypatch)
        webui.quick_list = [{"uin": int(ACCOUNT), "isQuickLogin": True}]

        message = await container_manager.quick_login(instance)

        assert ACCOUNT in message
        assert webui.calls[-2:] == ["SetQuickLogin", "GetQQLoginInfo"]


class TestWebuiCredentialCache:
    """WebUI 登录接口有频率限制：扫码弹窗 3 秒一轮，每轮都重新登录很快被限流"""

    @pytest.fixture(autouse=True)
    def clean_cache(self, monkeypatch: pytest.MonkeyPatch):
        monkeypatch.setattr(container_manager, "_webui_credentials", {})

    async def test_valid_credential_is_reused_without_logging_in_again(self, monkeypatch: pytest.MonkeyPatch) -> None:
        logins: List[str] = []

        async def fake_login(_client: Any, _base: str, _token: str) -> str:
            logins.append("login")
            return f"cred{len(logins)}"

        async def always_valid(_client: Any, _base: str, _cred: str) -> bool:
            return True

        monkeypatch.setattr(container_manager, "_webui_login", fake_login)
        monkeypatch.setattr(container_manager, "_webui_credential_valid", always_valid)

        first = await container_manager._cached_webui_credential(None, "inst1", "http://n", "tok")  # type: ignore[arg-type]  # noqa: SLF001
        second = await container_manager._cached_webui_credential(None, "inst1", "http://n", "tok")  # type: ignore[arg-type]  # noqa: SLF001

        assert first == second == "cred1"
        assert logins == ["login"]

    async def test_rejected_or_changed_token_logs_in_again(self, monkeypatch: pytest.MonkeyPatch) -> None:
        logins: List[str] = []
        valid = {"ok": True}

        async def fake_login(_client: Any, _base: str, _token: str) -> str:
            logins.append("login")
            return f"cred{len(logins)}"

        async def check(_client: Any, _base: str, _cred: str) -> bool:
            return valid["ok"]

        monkeypatch.setattr(container_manager, "_webui_login", fake_login)
        monkeypatch.setattr(container_manager, "_webui_credential_valid", check)

        await container_manager._cached_webui_credential(None, "inst1", "http://n", "tok")  # type: ignore[arg-type]  # noqa: SLF001
        valid["ok"] = False
        assert await container_manager._cached_webui_credential(None, "inst1", "http://n", "tok") == "cred2"  # type: ignore[arg-type]  # noqa: SLF001
        valid["ok"] = True
        assert await container_manager._cached_webui_credential(None, "inst1", "http://n", "new-token") == "cred3"  # type: ignore[arg-type]  # noqa: SLF001
        assert logins == ["login", "login", "login"]


# ---------------------------------------------------------------------------
# 七、扫码对话框：以真正拿到账号为准；码停了能重新出
# ---------------------------------------------------------------------------


class FakeLoginWebUI:
    def __init__(self, monkeypatch: pytest.MonkeyPatch, *, available: bool = True) -> None:
        import contextlib

        from nekro_agent.schemas.console import ContainerInfo, ContainerState

        self.status: Dict[str, Any] = {"isLogin": False, "qrcodeurl": "", "loginError": ""}
        self.uin = ""
        self.refresh_code: Optional[int] = None
        self.calls: List[str] = []
        self.restarts: List[str] = []

        async def fake_info(_instance: DBAdapterInstance) -> ContainerInfo:
            return ContainerInfo(name="nekro_napcat_inst1", state=ContainerState.RUNNING)

        @contextlib.asynccontextmanager
        async def fake_session(*_args: Any, **_kwargs: Any):
            yield (None, "http://napcat", "cred") if available else None

        async def fake_call(_client: Any, _base: str, _method: str, path: str, _cred: str, json_body: Any = None):  # noqa: ARG001
            name = path.rsplit("/", 1)[-1]
            self.calls.append(name)
            if name == "CheckLoginStatus":
                return container_manager._NapCatEnvelope(code=0, data=dict(self.status))  # noqa: SLF001
            if name == "GetQQLoginInfo":
                return container_manager._NapCatEnvelope(code=0, data={"uin": self.uin})  # noqa: SLF001
            if name == "RefreshQRcode" and self.refresh_code is not None:
                return container_manager._NapCatEnvelope(code=self.refresh_code, data=None)  # noqa: SLF001
            return None

        async def fake_logs(_instance: DBAdapterInstance, tail: int, *, since_start: bool = False) -> List[str]:  # noqa: ARG001
            return []

        async def fake_restart(instance: DBAdapterInstance, timeout: int = 15) -> None:  # noqa: ARG001
            self.restarts.append(instance.instance_key)

        monkeypatch.setattr(container_manager, "get_container_info", fake_info)
        monkeypatch.setattr(container_manager, "_webui_session", fake_session)
        monkeypatch.setattr(container_manager, "_webui_call", fake_call)
        monkeypatch.setattr(container_manager, "_read_container_logs", fake_logs)
        monkeypatch.setattr(container_manager, "restart_container", fake_restart)


class TestQrCodeStatus:
    async def test_is_login_without_an_account_is_not_success(self, db, monkeypatch: pytest.MonkeyPatch) -> None:
        """`isLogin` 先变真、账号后公布：中间那几秒不能报「已登录」"""
        instance = await seed()
        webui = FakeLoginWebUI(monkeypatch)
        webui.status["isLogin"] = True

        result = await container_manager.get_login_qrcode(instance)

        assert result.logged_in_account_id == "" and result.bound_account_id == ""
        assert result.available is False

    async def test_real_account_is_reported(self, db, monkeypatch: pytest.MonkeyPatch) -> None:
        instance = await seed()
        webui = FakeLoginWebUI(monkeypatch)
        webui.status["isLogin"] = True
        webui.uin = ACCOUNT

        result = await container_manager.get_login_qrcode(instance)

        assert result.logged_in_account_id == ACCOUNT
        assert result.bound_account_id == ACCOUNT

    async def test_expired_qrcode_is_flagged(self, db, monkeypatch: pytest.MonkeyPatch) -> None:
        instance = await seed()
        webui = FakeLoginWebUI(monkeypatch)
        webui.status.update(qrcodeurl="https://txz.qq.com/p?k=x", loginError="二维码已过期，请刷新")

        result = await container_manager.get_login_qrcode(instance)

        assert result.available is True and result.qrcode_expired is True

    async def test_stopped_login_flow_is_flagged_without_a_code(self, db, monkeypatch: pytest.MonkeyPatch) -> None:
        instance = await seed()
        webui = FakeLoginWebUI(monkeypatch)
        webui.status.update(loginError="二维码已过期")

        result = await container_manager.get_login_qrcode(instance)

        assert result.available is False and result.qrcode_expired is True
        assert result.logged_in_account_id == ""

    async def test_no_code_yet_is_not_success(self, db, monkeypatch: pytest.MonkeyPatch) -> None:
        """容器刚重启、还没出码：既不是可扫的码，也不是已登录"""
        instance = await seed()
        FakeLoginWebUI(monkeypatch)

        result = await container_manager.get_login_qrcode(instance)

        assert result.available is False
        assert result.logged_in_account_id == "" and result.bound_account_id == ""


class TestRefreshQrCode:
    async def test_logged_in_needs_no_refresh(self, db, monkeypatch: pytest.MonkeyPatch) -> None:
        instance = await seed()
        webui = FakeLoginWebUI(monkeypatch)
        webui.uin = ACCOUNT

        message = await container_manager.refresh_login_qrcode(instance)

        assert ACCOUNT in message
        assert webui.restarts == [] and "RefreshQRcode" not in webui.calls

    async def test_webui_refresh_is_tried_first(self, db, monkeypatch: pytest.MonkeyPatch) -> None:
        instance = await seed()
        webui = FakeLoginWebUI(monkeypatch)
        webui.refresh_code = 0

        message = await container_manager.refresh_login_qrcode(instance)

        assert "重新出码" in message
        assert webui.restarts == []

    async def test_stuck_login_flow_restarts_the_container_and_says_so(
        self, db, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        instance = await seed()
        webui = FakeLoginWebUI(monkeypatch)
        webui.refresh_code = -1

        message = await container_manager.refresh_login_qrcode(instance)

        assert webui.restarts == ["inst1"]
        assert "重启容器" in message

    async def test_unreachable_webui_also_restarts(self, db, monkeypatch: pytest.MonkeyPatch) -> None:
        instance = await seed()
        webui = FakeLoginWebUI(monkeypatch, available=False)

        await container_manager.refresh_login_qrcode(instance)

        assert webui.restarts == ["inst1"]


_STARTED = int(datetime(2026, 11, 28, 11, 0, 51, tzinfo=timezone.utc).timestamp())


class TestLogsSinceStart:
    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            pytest.param("2026-11-28T11:00:51.123456789Z", _STARTED, id="带纳秒"),
            pytest.param("2026-11-28T11:00:51Z", _STARTED, id="不带小数"),
            pytest.param("0001-01-01T00:00:00Z", None, id="零时间"),
            pytest.param("garbage", None, id="解析不了"),
        ],
    )
    def test_docker_time_to_epoch(self, raw: str, expected: Optional[int]) -> None:
        assert container_manager.docker_time_to_epoch(raw) == expected
