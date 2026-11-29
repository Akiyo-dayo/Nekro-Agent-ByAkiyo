"""CC 工作区容器接哪张网络：与内置 NapCat 共用同一套探测

之前只认 64 位十六进制的 `/etc/hostname`（Docker 默认写 12 位短 ID）和 `nekro_network` 后缀，
dev compose 的 `nekro_dev_network`、自己写的编排文件都落空，回落到写死的 `nekro_network`。
"""

from typing import List

import pytest

from nekro_agent.services.console import container_manager
from nekro_agent.services.workspace import container as workspace_container


@pytest.fixture(autouse=True)
def _fresh_cache(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(workspace_container, "_resolved_nekro_network", "")


async def test_uses_the_network_na_is_actually_on(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: List[object] = []

    async def fake_resolve(docker: object) -> container_manager.NekroNetworkTarget:
        calls.append(docker)
        return container_manager.NekroNetworkTarget(network="nekro_dev_network", host="nekro_agent")

    monkeypatch.setattr(container_manager, "_resolve_nekro_network", fake_resolve)
    docker = object()

    assert await workspace_container.resolve_nekro_network(docker) == "nekro_dev_network"  # type: ignore[arg-type]
    assert await workspace_container.resolve_nekro_network(docker) == "nekro_dev_network"  # type: ignore[arg-type]
    assert calls == [docker], "成功的结果要缓存，同一进程只探测一次"


async def test_unresolved_falls_back_without_caching(monkeypatch: pytest.MonkeyPatch) -> None:
    outcomes: List[object] = [
        container_manager.NekroNetworkUnresolvedError(reason_zh="选不出", reason_en="none"),
        container_manager.NekroNetworkTarget(network="custom_net", host="na"),
    ]

    async def fake_resolve(docker: object) -> container_manager.NekroNetworkTarget:  # noqa: ARG001
        outcome = outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        assert isinstance(outcome, container_manager.NekroNetworkTarget)
        return outcome

    monkeypatch.setattr(container_manager, "_resolve_nekro_network", fake_resolve)

    assert await workspace_container.resolve_nekro_network(object()) == workspace_container.DEFAULT_NEKRO_NETWORK  # type: ignore[arg-type]
    # 兜底值不缓存：下次再探，这次探出来了
    assert await workspace_container.resolve_nekro_network(object()) == "custom_net"  # type: ignore[arg-type]


async def test_docker_errors_fall_back_too(monkeypatch: pytest.MonkeyPatch) -> None:
    async def fake_resolve(docker: object) -> container_manager.NekroNetworkTarget:  # noqa: ARG001
        raise OSError("socket gone")

    monkeypatch.setattr(container_manager, "_resolve_nekro_network", fake_resolve)

    assert await workspace_container.resolve_nekro_network(object()) == workspace_container.DEFAULT_NEKRO_NETWORK  # type: ignore[arg-type]
    assert workspace_container._resolved_nekro_network == ""  # noqa: SLF001
