"""沙盒容器创建时把网络隔离状态写进环境变量

沙盒里的 `nekro_browser` 读 `NEKRO_SANDBOX_ISOLATED`：宿主侧没装上 iptables 隔离时它拒绝
启动浏览器。这个变量由 `runner.run_code_in_sandbox` 在 `container_config` 顶层写入，
所以这里驱动整条创建路径，把真正交给 Docker 的配置捞出来看一遍。

打桩方式照 `tests/test_deployment_scope_isolation.py` 里那些 fake Docker 的写法：
`aiodocker.Docker()` 换成只实现 `containers.run` 的对象；`prepare_sandbox_network` 与
`run_container_with_timeout` 换成固定返回值，免得用例真的去连 Docker。
"""

from __future__ import annotations

import asyncio
from typing import Any, Dict, List, Tuple

import pytest

from nekro_agent.models.db_exec_code import ExecStopType
from nekro_agent.services.agent.resolver import ParsedCodeRunData
from nekro_agent.services.sandbox import runner
from nekro_agent.services.sandbox.network_guard import LEGACY_PLAN, SandboxNetworkPlan

CHAT_KEY = "onebot_v11-ob1-group_1"


class _FakeContainer:
    """只提供 `run_code_in_sandbox` 用到的 id"""

    id = "sandbox-container-id"


class _FakeContainers:
    def __init__(self, captured: List[Dict[str, Any]]) -> None:
        self._captured = captured
        self.requested_name = ""

    async def run(self, name: str, config: Dict[str, Any]) -> _FakeContainer:
        self.requested_name = name
        self._captured.append(config)
        return _FakeContainer()


class _FakeDocker:
    def __init__(self, captured: List[Dict[str, Any]]) -> None:
        self.containers = _FakeContainers(captured)
        self.closed = False

    async def close(self) -> None:
        self.closed = True


def _network_plan(isolated: bool) -> SandboxNetworkPlan:
    if isolated:
        return SandboxNetworkPlan(network_mode="nekro_sandbox_net", extra_hosts=(), isolated=True)
    return LEGACY_PLAN


async def _drive(monkeypatch: pytest.MonkeyPatch, isolated: bool) -> Dict[str, Any]:
    """跑一次 `run_code_in_sandbox` 并返回它交给 Docker 的配置

    只打桩外部依赖（Docker、网络准备、容器运行、收尾的清洗与写库），`container_config` 的
    拼装本身走真实代码——否则这条用例只能证明 fake 里写了两个字符串。
    """
    captured: List[Dict[str, Any]] = []
    fake_docker = _FakeDocker(captured)

    monkeypatch.setattr(runner.aiodocker, "Docker", lambda *_a, **_k: fake_docker)

    async def _prepare(_docker: Any) -> SandboxNetworkPlan:
        return _network_plan(isolated)

    monkeypatch.setattr(runner, "prepare_sandbox_network", _prepare)

    async def _run_container(_container: Any, _timeout: int) -> Tuple[str, ExecStopType]:
        return "正常结束", ExecStopType.NORMAL

    monkeypatch.setattr(runner, "run_container_with_timeout", _run_container)

    from nekro_agent.models import db_exec_code
    from nekro_agent.services.ssh_gateway import scrub

    monkeypatch.setattr(scrub, "scrub_code_files", lambda *_a, **_k: 0)
    monkeypatch.setattr(scrub, "apply_pending", lambda _chat_key, text: text)

    async def _create_exec_code(**_kwargs: Any) -> None:
        return None

    monkeypatch.setattr(db_exec_code.DBExecCode, "create", _create_exec_code)

    try:
        await runner.run_code_in_sandbox(
            code_run_data=ParsedCodeRunData(raw_content="print(1)", code_content="print(1)", thought_chain=""),
            from_chat_key=CHAT_KEY,
            output_limit=1000,
        )
    finally:
        # `run_code_in_sandbox` 会排一个 30 分钟的后台清理任务，用例里不能把它留下
        task = runner.chat_key_sandbox_cleanup_task_map.pop(CHAT_KEY, None)
        if task is not None:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        runner.chat_key_sandbox_map.pop(CHAT_KEY, None)
        runner.chat_key_sandbox_container_map.pop(CHAT_KEY, None)

    assert captured, "没有捕获到任何容器创建参数，打桩脱靶了"
    return captured[0]


async def test_env_marks_the_sandbox_as_isolated(monkeypatch: pytest.MonkeyPatch) -> None:
    config = await _drive(monkeypatch, isolated=True)

    assert config["Env"] == ["NEKRO_SANDBOX_ISOLATED=1"]
    # 顶层键必须与 Image / Cmd 同级：写进 HostConfig 里容器读不到
    assert "Image" in config and "Cmd" in config
    assert "Env" not in config.get("HostConfig", {})


async def test_env_marks_the_sandbox_as_not_isolated(monkeypatch: pytest.MonkeyPatch) -> None:
    config = await _drive(monkeypatch, isolated=False)

    assert config["Env"] == ["NEKRO_SANDBOX_ISOLATED=0"]


def test_the_env_key_is_allowed_by_the_docker_guard() -> None:
    """硬化部署下 docker-guard 按精确键白名单校验，Env 必须在里面"""
    from nekro_agent.services.docker_guard import policy

    assert "Env" in policy._CREATE_TOP_FIELDS  # noqa: SLF001 - 白名单本身就是本条的契约
    assert "Env" not in policy._HOST_CONFIG_FIELDS  # noqa: SLF001
