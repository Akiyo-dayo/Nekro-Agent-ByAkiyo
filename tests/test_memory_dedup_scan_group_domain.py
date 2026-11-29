"""清理近重复在实例组视图下要按组范围扫

记忆页选「实例组」时，频道下拉按组内全部实例列出，选到的可能是组内另一个实例的频道。
沉淀写段落时记的是频道自己的实例，所以只按顶栏实例（`domain=self`）扫，这个频道的段落
全被范围排除，对话框显示「已扫 0 条、没有近重复」，管理员会以为这个群已经干净了。
前端对话框因此要把 `domain` 一起带上（只去掉工作区）；这里钉住后端按 `domain=group`
扫描与执行都能覆盖组内另一个实例的频道。
"""

from __future__ import annotations

from typing import Any

import pytest

from nekro_agent.models.db_mem_paragraph import DBMemParagraph
from nekro_agent.routers import memory_admin
from nekro_agent.schemas.memory_admin import DedupApplyRequest, DedupPairRequest
from nekro_agent.services import identity_scope
from tests.test_memory_admin_workspace_scope import _platform
from tests.test_memory_consolidation_quality import ADAPTER, INSTANCE
from tests.test_memory_dedup_scan import (  # noqa: F401 - 固件按名字注入
    LONG,
    SHORT,
    VEC_A,
    DedupWorld,
    _row,
    dedup_world,
    memory_env,
)

GROUP_MEMBERS = [(ADAPTER, INSTANCE), (ADAPTER, "acme1")]


@pytest.fixture
def grouped(monkeypatch: pytest.MonkeyPatch) -> None:
    """顶栏实例与 acme1 同在一个实例组"""

    async def members(_adapter_key: str, _instance_key: str) -> list[tuple[str, str]]:
        return list(GROUP_MEMBERS)

    monkeypatch.setattr(identity_scope, "resolve_domain_members", members)


async def _seed_pair(world: DedupWorld) -> tuple[str, DBMemParagraph, DBMemParagraph]:
    chat_key = world.channels["acme"].chat_key  # 组内另一个实例 acme1 的频道
    older = await _row(chat_key, SHORT, instance_key="acme1", vector=VEC_A)
    newer = await _row(chat_key, LONG, instance_key="acme1", vector=VEC_A)
    return chat_key, older, newer


async def test_group_scope_scans_a_channel_of_another_member(dedup_world: DedupWorld, grouped: None) -> None:  # noqa: F811
    chat_key, older, newer = await _seed_pair(dedup_world)

    response = await memory_admin.scan_channel_memory_duplicates(
        chat_key=chat_key,
        min_score=0.9,
        instance_key=INSTANCE,
        adapter_key=ADAPTER,
        domain="group",
        _current_user=_platform(),
    )

    assert response.scanned == 2
    assert [(pair.keep.id, pair.drop.id) for pair in response.pairs] == [(newer.id, older.id)]


async def test_without_the_domain_the_same_channel_scans_nothing(dedup_world: DedupWorld, grouped: None) -> None:  # noqa: F811
    """丢了 `domain` 就是这个结果：前端只带实例时管理员看到的「已扫 0 条」"""
    chat_key, _older, _newer = await _seed_pair(dedup_world)

    response = await memory_admin.scan_channel_memory_duplicates(
        chat_key=chat_key,
        min_score=0.9,
        instance_key=INSTANCE,
        adapter_key=ADAPTER,
        _current_user=_platform(),
    )

    assert (response.scanned, response.pairs) == (0, [])


async def test_group_scope_applies_on_a_channel_of_another_member(dedup_world: DedupWorld, grouped: None) -> None:  # noqa: F811
    chat_key, older, newer = await _seed_pair(dedup_world)

    response: Any = await memory_admin.apply_channel_memory_duplicates(
        body=DedupApplyRequest(chat_key=chat_key, pairs=[DedupPairRequest(keep_id=newer.id, drop_id=older.id)]),
        instance_key=INSTANCE,
        adapter_key=ADAPTER,
        domain="group",
        _current_user=_platform(),
    )

    assert (response.applied, response.skipped) == (1, 0)
    assert (await DBMemParagraph.get(id=older.id)).is_inactive is True
