"""存量近重复清理（A）：扫描分组、贪心取舍与执行时的逐对复算

沉淀在写入时会把近重复的较不具体的一段转进隔离区，但那之前已经存进库里的那些没有工具清。
这里钉住补上的那条路：

1. 候选只看这个频道的域记忆、有效、来源是沉淀；作用域一律由 `AdminMemoryScope` 给；
2. 只在 `(人设, 涉及的人)` 整组相同的组内比；每组只取最近 300 条，超了标记 `truncated`；
3. 组内按簇选唯一留下的那条：三条两两相似只留一条、出两对，每一对的 keep 都是最终留下的
   那条，预览原样提交时执行结果与预览一致；
4. 留谁只认 `consolidator.prefer_existing`（与沉淀同一份判据），但受保护 / 冻结两边对称看：
   只有一边带标记时留它，两边都带时这一对不出；执行时 drop 带标记一律跳过；
5. 执行时逐对重新校验（含按 id 大小重算该留谁、不重算相似度），不一致就跳过并计数；
   扫描只按轻量列分页、只读要比的那些整行，执行只读请求里的那几行；
6. 接口层：看不到的频道 404、按工作区授权 403、向量库不可用 409、门槛越界 422、
   超过 200 对 400；记忆域分区没开时扫描与执行都报 400 说明原因，不返回空列表。
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient

from nekro_agent.core.config import config
from nekro_agent.models.db_adapter_instance import DBAdapterInstance
from nekro_agent.models.db_chat_channel import DBChatChannel
from nekro_agent.models.db_mem_paragraph import CognitiveType, DBMemParagraph, KnowledgeType, OriginKind
from nekro_agent.models.db_mem_paragraph_person import DBMemParagraphPerson
from nekro_agent.models.db_workspace import DBWorkspace
from nekro_agent.routers import memory_admin
from nekro_agent.schemas.errors import (
    AppError,
    DedupWorkspaceScopeForbiddenError,
    NotFoundError,
    ValidationError,
    VectorStoreUnavailableError,
)
from nekro_agent.schemas.i18n import SupportedLang
from nekro_agent.schemas.memory_admin import (
    DedupApplyRequest,
    DedupApplyResponse,
    DedupPairRequest,
    DedupPairResponse,
    DedupParagraphPreview,
    DedupScanResponse,
)
from nekro_agent.services.memory import dedup_scan
from nekro_agent.services.memory import qdrant_manager as qdrant_manager_module
from nekro_agent.services.memory.consolidator import BOT_SAID_PREFIX, mark_paragraph_dedup, prefer_existing
from nekro_agent.services.memory.instance_scope import AdminMemoryScope
from nekro_agent.services.user.deps import get_current_active_user
from tests.test_memory_admin_workspace_scope import (  # noqa: F401 - 用户构造与租户编号
    ACME,
    _platform,
    _tenant,
)
from tests.test_memory_consolidation_quality import (  # noqa: F401 - 固件按名字注入
    ADAPTER,
    EMBED_DIMENSION,
    INSTANCE,
    XIAOMAN,
    YOUTH,
)
from tests.test_memory_consolidation_quality import memory_env as _quality_env

memory_env = _quality_env

VEC_A = [1.0] + [0.0] * (EMBED_DIMENSION - 1)
VEC_B = [0.0, 1.0] + [0.0] * (EMBED_DIMENSION - 2)
VEC_SIM_06 = [0.6, 0.8] + [0.0] * (EMBED_DIMENSION - 2)
# 与 VEC_A、VEC_B 的相似度都约 0.707，而 VEC_A 与 VEC_B 互不相似：用来摆一条「链」
VEC_DIAGONAL = [0.7071, 0.7071] + [0.0] * (EMBED_DIMENSION - 2)

SHORT = "小满抽中了限定角色"
LONG = "小满昨晚十连抽中了限定角色，开心了一晚上"


@dataclass
class DedupWorld:
    channels: dict[str, DBChatChannel]
    workspace_id: int


async def _channel(
    chat_key: str,
    *,
    instance_key: str = INSTANCE,
    workspace_id: int | None = None,
    preset_id: int = 0,
) -> DBChatChannel:
    return await DBChatChannel.create(
        chat_key=chat_key,
        adapter_key=ADAPTER,
        instance_key=instance_key,
        channel_id=chat_key.rsplit("-", 1)[-1],
        channel_name=chat_key,
        channel_type="group",
        is_active=True,
        workspace_id=workspace_id,
        preset_id=preset_id or None,
        data="{}",
    )


@pytest.fixture
async def dedup_world(memory_env: Any) -> DedupWorld:  # noqa: ARG001 - 依赖它建库与向量集合
    for instance_key, tenant_id in (("acme1", ACME), ("rival1", 2)):
        await DBAdapterInstance.create(
            adapter_key=ADAPTER,
            instance_key=instance_key,
            display_name=instance_key,
            tenant_id=tenant_id,
            provider_account_id=f"bot_{instance_key}",
        )
    workspace = await DBWorkspace.create(name="dedup-ws", description="dedup")
    channels = {
        "main": await _channel(f"{ADAPTER}-{INSTANCE}-group_dedup_main"),
        "other": await _channel(f"{ADAPTER}-{INSTANCE}-group_dedup_other"),
        "acme": await _channel(f"{ADAPTER}-acme1-group_acme_main", instance_key="acme1"),
        "rival": await _channel(f"{ADAPTER}-rival1-group_rival_main", instance_key="rival1"),
        "acme_ws": await _channel(
            f"{ADAPTER}-acme1-group_acme_ws",
            instance_key="acme1",
            workspace_id=workspace.id,
        ),
    }
    return DedupWorld(channels=channels, workspace_id=workspace.id)


async def _row(
    chat_key: str,
    content: str,
    *,
    instance_key: str = INSTANCE,
    preset_id: int = 0,
    persons: tuple[str, ...] = (),
    knowledge_type: KnowledgeType = KnowledgeType.FACT,
    origin_kind: OriginKind = OriginKind.CONSOLIDATION,
    is_inactive: bool = False,
    workspace_id: int = 0,
    vector: list[float] | None = None,
) -> DBMemParagraph:
    row = await DBMemParagraph.create(
        workspace_id=workspace_id,
        adapter_key=ADAPTER,
        instance_key=instance_key,
        preset_id=preset_id,
        origin_chat_key=chat_key,
        origin_chat_type="group",
        memory_source="na",
        cognitive_type=CognitiveType.SEMANTIC,
        knowledge_type=knowledge_type,
        content=content,
        summary=content[:40],
        origin_kind=origin_kind,
        is_inactive=is_inactive,
    )
    for account in persons:
        await DBMemParagraphPerson.create(paragraph_id=row.id, account=account, display_name=account)
    if vector is not None:
        await qdrant_manager_module.memory_qdrant_manager.upsert_paragraph(
            paragraph_id=row.id,
            embedding=vector,
            payload={},
        )
    return row


async def _scan(world: DedupWorld, chat_key: str | None = None, *, min_score: float = 0.9) -> Any:
    return await dedup_scan.scan_channel_duplicates(
        AdminMemoryScope.platform_all(),
        chat_key or world.channels["main"].chat_key,
        min_score=min_score,
    )


class TestPreferExisting:
    """留谁的判据只有一份：与沉淀共用 `consolidator.prefer_existing`"""

    def test_protected_or_frozen_existing_always_stays(self) -> None:
        existing = DBMemParagraph(content=LONG, knowledge_type=KnowledgeType.CONVERSATION)
        existing.is_protected = True
        assert prefer_existing("短", KnowledgeType.PREFERENCE, existing) is True
        existing.is_protected = False
        existing.is_frozen = True
        assert prefer_existing("短", KnowledgeType.PREFERENCE, existing) is True

    def test_a_stable_knowledge_type_beats_a_longer_unstable_one(self) -> None:
        existing = DBMemParagraph(content="不吃香菜", knowledge_type=KnowledgeType.PREFERENCE)
        assert prefer_existing("昨天大家一起吃了火锅，" * 5, KnowledgeType.EXPERIENCE, existing) is True
        # 反过来：新段是稳定的，旧段是闲聊 → 不留旧的
        existing = DBMemParagraph(content="昨天大家一起吃了火锅，" * 5, knowledge_type=KnowledgeType.EXPERIENCE)
        assert prefer_existing("不吃香菜", KnowledgeType.PREFERENCE, existing) is False

    def test_the_more_specific_side_wins_and_ties_keep_the_existing(self) -> None:
        existing = DBMemParagraph(content=SHORT, knowledge_type=KnowledgeType.FACT)
        assert prefer_existing(LONG, KnowledgeType.FACT, existing) is False
        assert prefer_existing(SHORT, KnowledgeType.FACT, existing) is True

    def test_the_bot_said_prefix_is_not_information(self) -> None:
        existing = DBMemParagraph(content=f"{BOT_SAID_PREFIX}{SHORT}", knowledge_type=KnowledgeType.FACT)
        # 去掉前缀后一样长 → 留已有的
        assert prefer_existing(SHORT, KnowledgeType.FACT, existing) is True


class TestScanPairs:
    async def test_a_more_specific_newcomer_replaces_the_older_one(self, dedup_world: DedupWorld) -> None:
        chat_key = dedup_world.channels["main"].chat_key
        older = await _row(chat_key, SHORT, vector=VEC_A)
        newer = await _row(chat_key, LONG, vector=VEC_A)

        result = await _scan(dedup_world)

        assert result.scanned == 2
        assert result.truncated is False
        assert [pair.keep.id for pair in result.pairs] == [newer.id]
        assert [pair.drop.id for pair in result.pairs] == [older.id]
        assert result.pairs[0].score == pytest.approx(1.0, abs=1e-6)

    async def test_below_the_threshold_is_not_a_pair(self, dedup_world: DedupWorld) -> None:
        chat_key = dedup_world.channels["main"].chat_key
        await _row(chat_key, SHORT, vector=VEC_A)
        await _row(chat_key, LONG, vector=VEC_SIM_06)

        assert (await _scan(dedup_world, min_score=0.9)).pairs == []
        # 同一对在更低门槛下就能配出来：上面的空结果确实是门槛挡的
        assert len((await _scan(dedup_world, min_score=0.5)).pairs) == 1

    async def test_different_people_are_never_compared(self, dedup_world: DedupWorld) -> None:
        chat_key = dedup_world.channels["main"].chat_key
        await _row(chat_key, SHORT, persons=(XIAOMAN,), vector=VEC_A)
        await _row(chat_key, LONG, persons=(YOUTH,), vector=VEC_A)

        assert (await _scan(dedup_world)).pairs == []

    async def test_different_presets_are_never_compared(self, dedup_world: DedupWorld) -> None:
        chat_key = dedup_world.channels["main"].chat_key
        await _row(chat_key, SHORT, preset_id=1, vector=VEC_A)
        await _row(chat_key, LONG, preset_id=2, vector=VEC_A)

        assert (await _scan(dedup_world)).pairs == []

    async def test_only_active_consolidated_domain_rows_are_candidates(self, dedup_world: DedupWorld) -> None:
        chat_key = dedup_world.channels["main"].chat_key
        first = await _row(chat_key, SHORT, vector=VEC_A)
        second = await _row(chat_key, LONG, vector=VEC_A)
        # 三条相似但不该进候选的：失效、单条消息、工作区记忆
        await _row(chat_key, SHORT, is_inactive=True, vector=VEC_A)
        await _row(chat_key, SHORT, origin_kind=OriginKind.MESSAGE, vector=VEC_A)
        await _row(chat_key, SHORT, workspace_id=dedup_world.workspace_id, vector=VEC_A)

        result = await _scan(dedup_world)

        assert result.scanned == 2
        assert {pair.keep.id for pair in result.pairs} | {pair.drop.id for pair in result.pairs} == {
            first.id,
            second.id,
        }

    async def test_the_tenant_scope_excludes_another_instances_rows(self, dedup_world: DedupWorld) -> None:
        chat_key = dedup_world.channels["acme"].chat_key
        await _row(chat_key, SHORT, instance_key="acme1", vector=VEC_A)
        rival = await _row(chat_key, LONG, instance_key="rival1", vector=VEC_A)

        result = await dedup_scan.scan_channel_duplicates(
            AdminMemoryScope.for_pairs([(ADAPTER, "acme1")]),
            chat_key,
            min_score=0.9,
        )

        assert result.scanned == 1, "只有 acme1 的那一条进候选"
        assert result.pairs == []
        assert all(pair.drop.id != rival.id for pair in result.pairs)

    async def test_three_mutually_similar_rows_leave_one_and_produce_two_pairs(
        self,
        dedup_world: DedupWorld,
    ) -> None:
        chat_key = dedup_world.channels["main"].chat_key
        shortest = await _row(chat_key, "小满抽中限定角色", vector=VEC_A)
        middle = await _row(chat_key, "小满抽中了限定角色，很开心", vector=VEC_A)
        longest = await _row(chat_key, "小满昨晚十连抽中了限定角色，开心了一晚上", vector=VEC_A)

        result = await _scan(dedup_world)

        # 按簇选留下的那条：最长的留下，另外两条都对它——不出「这一对留中、下一对去中」的链
        assert [pair.drop.id for pair in result.pairs] == [shortest.id, middle.id]
        assert [pair.keep.id for pair in result.pairs] == [longest.id, longest.id]
        assert [pair.score for pair in result.pairs] == sorted(
            [pair.score for pair in result.pairs],
            reverse=True,
        )

    async def test_applying_the_preview_as_is_matches_the_preview(self, dedup_world: DedupWorld) -> None:
        """三条两两相似、越记越详细：扫描结果原样提交，两对都执行，只留最长的那条"""
        chat_key = dedup_world.channels["main"].chat_key
        shortest = await _row(chat_key, "小满抽中限定角色", vector=VEC_A)
        middle = await _row(chat_key, "小满抽中了限定角色，很开心", vector=VEC_A)
        longest = await _row(chat_key, "小满昨晚十连抽中了限定角色，开心了一晚上", vector=VEC_A)

        scan = await _scan(dedup_world)
        result = await dedup_scan.apply_duplicate_pairs(
            AdminMemoryScope.platform_all(),
            chat_key,
            [(pair.keep.id, pair.drop.id) for pair in scan.pairs],
        )

        assert (result.applied, result.skipped) == (2, 0)
        states = {
            row.id: row.is_inactive for row in await DBMemParagraph.filter(id__in=[shortest.id, middle.id, longest.id])
        }
        assert states == {shortest.id: True, middle.id: True, longest.id: False}

    async def test_a_row_only_similar_to_a_dropped_one_is_not_chained(self, dedup_world: DedupWorld) -> None:
        """A~M、M~B 相似而 A 与 B 不相似：M 归给最该留的 B，A 与 B 没有直接相似，这次留着"""
        chat_key = dedup_world.channels["main"].chat_key
        far = await _row(chat_key, "小满抽中限定角色", vector=VEC_A)
        middle = await _row(chat_key, "小满抽中了限定角色，很开心", vector=VEC_DIAGONAL)
        best = await _row(chat_key, "小满昨晚十连抽中了限定角色，开心了一晚上", vector=VEC_B)

        scan = await _scan(dedup_world, min_score=0.6)
        pairs = [(pair.keep.id, pair.drop.id) for pair in scan.pairs]
        result = await dedup_scan.apply_duplicate_pairs(AdminMemoryScope.platform_all(), chat_key, pairs)

        assert pairs == [(best.id, middle.id)]
        assert (result.applied, result.skipped) == (1, 0)
        assert (await DBMemParagraph.get(id=far.id)).is_inactive is False

    @pytest.mark.parametrize("flag", ["is_protected", "is_frozen"])
    async def test_a_protected_or_frozen_newer_row_is_kept(self, dedup_world: DedupWorld, flag: str) -> None:
        """id 大的那段也是库里的老行：它受保护 / 冻结时，判据要留它，哪怕它更短"""
        chat_key = dedup_world.channels["main"].chat_key
        older = await _row(chat_key, LONG, vector=VEC_A)
        newer = await _row(chat_key, SHORT, vector=VEC_A)
        await DBMemParagraph.filter(id=newer.id).update(**{flag: True})

        scan = await _scan(dedup_world)
        pairs = [(pair.keep.id, pair.drop.id) for pair in scan.pairs]
        result = await dedup_scan.apply_duplicate_pairs(AdminMemoryScope.platform_all(), chat_key, pairs)

        assert pairs == [(newer.id, older.id)]
        assert all(not (pair.drop.is_protected or pair.drop.is_frozen) for pair in scan.pairs)
        assert (result.applied, result.skipped) == (1, 0)
        assert (await DBMemParagraph.get(id=newer.id)).is_inactive is False
        assert (await DBMemParagraph.get(id=older.id)).is_inactive is True

    async def test_two_protected_rows_are_not_a_pair(self, dedup_world: DedupWorld) -> None:
        chat_key = dedup_world.channels["main"].chat_key
        older = await _row(chat_key, SHORT, vector=VEC_A)
        newer = await _row(chat_key, LONG, vector=VEC_A)
        await DBMemParagraph.filter(id=older.id).update(is_protected=True)
        await DBMemParagraph.filter(id=newer.id).update(is_frozen=True)

        assert (await _scan(dedup_world)).pairs == []

    async def test_a_protected_row_still_absorbs_its_unprotected_duplicates(self, dedup_world: DedupWorld) -> None:
        """一簇里有一条受保护、两条普通：受保护的留下，另两条都对它；不受保护的之间不再互相出对"""
        chat_key = dedup_world.channels["main"].chat_key
        protected = await _row(chat_key, SHORT, vector=VEC_A)
        middle = await _row(chat_key, "小满抽中了限定角色，很开心", vector=VEC_A)
        longest = await _row(chat_key, LONG, vector=VEC_A)
        await DBMemParagraph.filter(id=protected.id).update(is_protected=True)

        scan = await _scan(dedup_world)

        assert sorted((pair.keep.id, pair.drop.id) for pair in scan.pairs) == [
            (protected.id, middle.id),
            (protected.id, longest.id),
        ]

    async def test_more_than_the_group_limit_is_truncated(self, dedup_world: DedupWorld) -> None:
        chat_key = dedup_world.channels["main"].chat_key
        await DBMemParagraph.bulk_create(
            [
                DBMemParagraph(
                    workspace_id=0,
                    adapter_key=ADAPTER,
                    instance_key=INSTANCE,
                    preset_id=0,
                    origin_chat_key=chat_key,
                    origin_chat_type="group",
                    memory_source="na",
                    cognitive_type=CognitiveType.SEMANTIC,
                    knowledge_type=KnowledgeType.FACT,
                    content=f"第 {index} 条相似记忆",
                    summary=f"第 {index} 条",
                    origin_kind=OriginKind.CONSOLIDATION,
                )
                for index in range(301)
            ],
        )

        result = await _scan(dedup_world)

        assert result.truncated is True
        assert result.scanned == dedup_scan.DEDUP_SCAN_GROUP_LIMIT == 300


class TestApplyPairs:
    async def test_a_valid_pair_is_quarantined_and_can_be_restored(
        self,
        dedup_world: DedupWorld,
        memory_env: Any,
    ) -> None:
        chat_key = dedup_world.channels["main"].chat_key
        older = await _row(chat_key, SHORT, vector=VEC_A)
        newer = await _row(chat_key, LONG, vector=VEC_A)
        await DBMemParagraph.filter(id=newer.id).update(base_weight=2.5)

        result = await dedup_scan.apply_duplicate_pairs(
            AdminMemoryScope.platform_all(),
            chat_key,
            [(newer.id, older.id)],
        )

        assert (result.applied, result.skipped) == (1, 0)
        kept = await DBMemParagraph.get(id=newer.id)
        dropped = await DBMemParagraph.get(id=older.id)
        assert kept.is_inactive is False
        assert dropped.is_inactive is True
        assert (dropped.quarantine_reason, dropped.last_manual_action) == ("dedup", "dedup")
        assert dropped.quarantined_at is not None
        assert dropped.last_manual_action_at is not None
        # 存量清理不是「又说了一遍」：keep 的权重不能被强化
        assert kept.base_weight == pytest.approx(2.5)
        # drop 的向量点删掉，keep 的还在
        collection = qdrant_manager_module.memory_qdrant_manager.collection_name
        assert await memory_env.retrieve(collection_name=collection, ids=[older.id]) == []
        assert len(await memory_env.retrieve(collection_name=collection, ids=[newer.id])) == 1

    async def test_a_stale_keep_decision_is_skipped(self, dedup_world: DedupWorld) -> None:
        chat_key = dedup_world.channels["main"].chat_key
        older = await _row(chat_key, SHORT, vector=VEC_A)
        newer = await _row(chat_key, LONG, vector=VEC_A)

        # 请求说留短的，但按同一份判据该留长的：不重新算相似度，也不改库
        result = await dedup_scan.apply_duplicate_pairs(
            AdminMemoryScope.platform_all(),
            chat_key,
            [(older.id, newer.id)],
        )

        assert (result.applied, result.skipped) == (0, 1)
        assert (await DBMemParagraph.get(id=older.id)).is_inactive is False
        assert (await DBMemParagraph.get(id=newer.id)).is_inactive is False

    async def test_a_person_mismatch_or_foreign_row_is_skipped(self, dedup_world: DedupWorld) -> None:
        chat_key = dedup_world.channels["main"].chat_key
        first = await _row(chat_key, SHORT, persons=(XIAOMAN,), vector=VEC_A)
        second = await _row(chat_key, LONG, persons=(YOUTH,), vector=VEC_A)
        other_channel_row = await _row(
            dedup_world.channels["other"].chat_key,
            LONG,
            vector=VEC_A,
        )

        result = await dedup_scan.apply_duplicate_pairs(
            AdminMemoryScope.platform_all(),
            chat_key,
            [(second.id, first.id), (second.id, other_channel_row.id)],
        )

        assert (result.applied, result.skipped) == (0, 2)
        assert (await DBMemParagraph.get(id=first.id)).is_inactive is False
        assert (await DBMemParagraph.get(id=other_channel_row.id)).is_inactive is False

    async def test_the_same_row_cannot_be_kept_and_dropped(self, dedup_world: DedupWorld) -> None:
        chat_key = dedup_world.channels["main"].chat_key
        first = await _row(chat_key, SHORT, vector=VEC_A)
        second = await _row(chat_key, LONG, vector=VEC_A)

        result = await dedup_scan.apply_duplicate_pairs(
            AdminMemoryScope.platform_all(),
            chat_key,
            [(second.id, first.id), (first.id, second.id)],
        )

        assert (result.applied, result.skipped) == (0, 2), "两对都把对方当 keep：同一段不能既留又去"

    @pytest.mark.parametrize("flag", ["is_protected", "is_frozen"])
    async def test_a_protected_or_frozen_drop_is_always_skipped(
        self,
        dedup_world: DedupWorld,
        memory_env: Any,
        flag: str,
    ) -> None:
        """手工拼的请求（或过期预览）把受保护 / 冻结的那段当 drop：硬闸挡住，不隔离、不删点"""
        chat_key = dedup_world.channels["main"].chat_key
        older = await _row(chat_key, SHORT, vector=VEC_A)
        newer = await _row(chat_key, LONG, vector=VEC_A)
        await DBMemParagraph.filter(id=older.id).update(**{flag: True})

        result = await dedup_scan.apply_duplicate_pairs(
            AdminMemoryScope.platform_all(),
            chat_key,
            [(newer.id, older.id)],
        )

        assert (result.applied, result.skipped) == (0, 1)
        assert (await DBMemParagraph.get(id=older.id)).is_inactive is False
        collection = qdrant_manager_module.memory_qdrant_manager.collection_name
        assert len(await memory_env.retrieve(collection_name=collection, ids=[older.id])) == 1

    async def test_two_protected_rows_are_skipped_either_way(self, dedup_world: DedupWorld) -> None:
        chat_key = dedup_world.channels["main"].chat_key
        older = await _row(chat_key, SHORT, vector=VEC_A)
        newer = await _row(chat_key, LONG, vector=VEC_A)
        await DBMemParagraph.filter(id__in=[older.id, newer.id]).update(is_protected=True)

        for keep, drop in ((newer, older), (older, newer)):
            result = await dedup_scan.apply_duplicate_pairs(
                AdminMemoryScope.platform_all(),
                chat_key,
                [(keep.id, drop.id)],
            )
            assert (result.applied, result.skipped) == (0, 1)
        assert not any(row.is_inactive for row in await DBMemParagraph.filter(id__in=[older.id, newer.id]))

    async def test_protection_added_after_the_read_still_blocks_the_quarantine(
        self,
        dedup_world: DedupWorld,
    ) -> None:
        """隔离那一条 UPDATE 自己再判一次：读完行之后才被保护的段落也不动"""
        chat_key = dedup_world.channels["main"].chat_key
        row = await _row(chat_key, SHORT, vector=VEC_A)
        await DBMemParagraph.filter(id=row.id).update(is_frozen=True)

        assert await mark_paragraph_dedup(row.id, skip_locked=True) is False
        assert (await DBMemParagraph.get(id=row.id)).is_inactive is False
        # 沉淀那条路不带这个参数，行为不变
        assert await mark_paragraph_dedup(row.id) is True
        assert (await DBMemParagraph.get(id=row.id)).is_inactive is True

    async def test_the_sensitive_flag_moves_to_the_kept_row(self, dedup_world: DedupWorld) -> None:
        chat_key = dedup_world.channels["main"].chat_key
        older = await _row(chat_key, SHORT, vector=VEC_A)
        newer = await _row(chat_key, LONG, vector=VEC_A)
        await DBMemParagraph.filter(id=older.id).update(is_sensitive=True)

        await dedup_scan.apply_duplicate_pairs(
            AdminMemoryScope.platform_all(),
            chat_key,
            [(newer.id, older.id)],
        )

        assert (await DBMemParagraph.get(id=newer.id)).is_sensitive is True

    async def test_more_than_two_hundred_pairs_is_rejected(self, dedup_world: DedupWorld) -> None:
        chat_key = dedup_world.channels["main"].chat_key
        with pytest.raises(ValidationError) as error:
            await dedup_scan.apply_duplicate_pairs(
                AdminMemoryScope.platform_all(),
                chat_key,
                [(1, 2)] * (dedup_scan.DEDUP_APPLY_MAX_PAIRS + 1),
            )
        assert error.value.http_status == 400


def _count_hydrated_paragraphs(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    """数一数建了多少个段落 ORM 对象（Tortoise 从库里读出整行时都走 `_init_from_db`）"""
    counter = [0]
    original = DBMemParagraph._init_from_db.__func__  # type: ignore[attr-defined]

    def counting(cls: Any, **kwargs: Any) -> Any:
        counter[0] += 1
        return original(cls, **kwargs)

    monkeypatch.setattr(DBMemParagraph, "_init_from_db", classmethod(counting))
    return counter


async def _bulk_rows(chat_key: str, count: int) -> None:
    await DBMemParagraph.bulk_create(
        [
            DBMemParagraph(
                workspace_id=0,
                adapter_key=ADAPTER,
                instance_key=INSTANCE,
                preset_id=0,
                origin_chat_key=chat_key,
                origin_chat_type="group",
                memory_source="na",
                cognitive_type=CognitiveType.SEMANTIC,
                knowledge_type=KnowledgeType.FACT,
                content=f"第 {index} 条相似记忆",
                summary=f"第 {index} 条",
                origin_kind=OriginKind.CONSOLIDATION,
            )
            for index in range(count)
        ],
    )


class TestLightweightReads:
    """大频道不能一次把全部段落建成 ORM 对象：扫描只读要比的那些行，执行只读请求里的那几行"""

    async def test_the_scan_pages_light_columns_and_hydrates_only_the_compared_rows(
        self,
        dedup_world: DedupWorld,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        chat_key = dedup_world.channels["main"].chat_key
        await _bulk_rows(chat_key, 700)
        # 每页 128 行：700 行要翻好几页，分页的边界也一起走到
        monkeypatch.setattr(dedup_scan, "_INDEX_PAGE_SIZE", 128)
        yields = [0]
        real_sleep = dedup_scan.asyncio.sleep

        async def counting_sleep(delay: float, *args: Any, **kwargs: Any) -> Any:
            if delay == 0:
                yields[0] += 1
            return await real_sleep(delay, *args, **kwargs)

        monkeypatch.setattr(dedup_scan.asyncio, "sleep", counting_sleep)
        hydrated = _count_hydrated_paragraphs(monkeypatch)

        result = await _scan(dedup_world)

        assert result.truncated is True
        assert result.scanned == dedup_scan.DEDUP_SCAN_GROUP_LIMIT
        assert hydrated[0] <= dedup_scan.DEDUP_SCAN_GROUP_LIMIT, "只该读每组最近的那 300 条整行"
        assert yields[0] >= 700 // 128, "分页之间要让出事件循环"

    async def test_the_scan_still_compares_the_newest_rows_of_each_group(self, dedup_world: DedupWorld) -> None:
        """分页读轻量列之后再按 ID 读整行：截断留下的仍是最近的那些，配对照常"""
        chat_key = dedup_world.channels["main"].chat_key
        await _bulk_rows(chat_key, 301)
        older = await _row(chat_key, SHORT, vector=VEC_B)
        newer = await _row(chat_key, LONG, vector=VEC_B)

        result = await _scan(dedup_world)

        assert result.truncated is True
        assert [(pair.keep.id, pair.drop.id) for pair in result.pairs] == [(newer.id, older.id)]

    async def test_apply_reads_only_the_requested_rows(
        self,
        dedup_world: DedupWorld,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        chat_key = dedup_world.channels["main"].chat_key
        await _bulk_rows(chat_key, 500)
        older = await _row(chat_key, SHORT, vector=VEC_A)
        newer = await _row(chat_key, LONG, vector=VEC_A)
        hydrated = _count_hydrated_paragraphs(monkeypatch)

        result = await dedup_scan.apply_duplicate_pairs(
            AdminMemoryScope.platform_all(),
            chat_key,
            [(newer.id, older.id)],
        )

        assert (result.applied, result.skipped) == (1, 0)
        assert hydrated[0] <= 2, "执行只该读请求里出现的那两行"


class TestApi:
    async def test_a_channel_the_tenant_cannot_see_is_404(self, dedup_world: DedupWorld) -> None:
        with pytest.raises(NotFoundError):
            await memory_admin.scan_channel_memory_duplicates(
                chat_key=dedup_world.channels["rival"].chat_key,
                instance_key="acme1",
                adapter_key=ADAPTER,
                _current_user=_tenant(ACME),
            )

    async def test_workspace_authorized_scope_is_403(self, dedup_world: DedupWorld) -> None:
        with pytest.raises(DedupWorkspaceScopeForbiddenError):
            await memory_admin.scan_channel_memory_duplicates(
                chat_key=dedup_world.channels["acme_ws"].chat_key,
                workspace_id=dedup_world.workspace_id,
                _current_user=_tenant(ACME),
            )
        with pytest.raises(DedupWorkspaceScopeForbiddenError):
            await memory_admin.apply_channel_memory_duplicates(
                body=DedupApplyRequest(chat_key=dedup_world.channels["acme_ws"].chat_key, pairs=[]),
                workspace_id=dedup_world.workspace_id,
                _current_user=_tenant(ACME),
            )

    async def test_a_vector_store_failure_is_409_without_internal_details(
        self,
        dedup_world: DedupWorld,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        async def broken(*_args: Any, **_kwargs: Any) -> Any:
            raise RuntimeError("host=10.0.0.9 collection=secret_collection")

        monkeypatch.setattr(
            qdrant_manager_module.memory_qdrant_manager,
            "neighbors_within",
            broken,
        )
        chat_key = dedup_world.channels["main"].chat_key
        await _row(chat_key, SHORT, vector=VEC_A)
        await _row(chat_key, LONG, vector=VEC_A)

        with pytest.raises(VectorStoreUnavailableError) as error:
            await memory_admin.scan_channel_memory_duplicates(
                chat_key=chat_key,
                min_score=None,
                instance_key=INSTANCE,
                adapter_key=ADAPTER,
                _current_user=_platform(),
            )
        assert error.value.http_status == 409
        assert "10.0.0.9" not in error.value.get_message(SupportedLang.ZH_CN)
        assert "secret_collection" not in error.value.get_message(SupportedLang.ZH_CN)

    async def test_scan_and_apply_refuse_when_the_domain_scope_gate_is_off(
        self,
        dedup_world: DedupWorld,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """闸关时（老部署升上来的默认）沉淀写的是工作区行，扫描只看域记忆：恒为 0 条。

        这时必须明确报错并说清原因，不能返回 200 加空列表——界面会显示「没有近重复」，
        管理员以为这个频道已经扫干净了。
        """
        monkeypatch.setattr(config, "MEMORY_DOMAIN_SCOPE_ENABLED", False)
        chat_key = dedup_world.channels["acme_ws"].chat_key
        # 闸关时沉淀写的是工作区行：同一件事记了两遍
        older = await _row(chat_key, SHORT, instance_key="acme1", workspace_id=dedup_world.workspace_id, vector=VEC_A)
        newer = await _row(chat_key, LONG, instance_key="acme1", workspace_id=dedup_world.workspace_id, vector=VEC_A)

        for user in (_platform(), _tenant(ACME)):
            with pytest.raises(ValidationError) as error:
                await memory_admin.scan_channel_memory_duplicates(
                    chat_key=chat_key,
                    min_score=None,
                    instance_key="acme1",
                    adapter_key=ADAPTER,
                    _current_user=user,
                )
            assert error.value.http_status == 400
            message = error.value.get_message(SupportedLang.ZH_CN)
            assert "记忆域分区没有开启" in message
            assert "启用记忆域分区" in message, "要说清下一步去哪儿打开"

        with pytest.raises(ValidationError):
            await memory_admin.apply_channel_memory_duplicates(
                body=DedupApplyRequest(
                    chat_key=chat_key,
                    pairs=[DedupPairRequest(keep_id=newer.id, drop_id=older.id)],
                ),
                instance_key="acme1",
                adapter_key=ADAPTER,
                _current_user=_platform(),
            )
        assert (await DBMemParagraph.get(id=older.id)).is_inactive is False

    async def test_the_domain_scope_gate_does_not_hide_404(
        self,
        dedup_world: DedupWorld,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """闸的判断在频道归属之后：看不到的频道仍是 404，不因为闸关就换一种响应"""
        monkeypatch.setattr(config, "MEMORY_DOMAIN_SCOPE_ENABLED", False)
        with pytest.raises(NotFoundError):
            await memory_admin.scan_channel_memory_duplicates(
                chat_key=dedup_world.channels["rival"].chat_key,
                instance_key="acme1",
                adapter_key=ADAPTER,
                _current_user=_tenant(ACME),
            )

    async def test_scope_options_tell_whether_the_domain_scope_gate_is_open(
        self,
        dedup_world: DedupWorld,  # noqa: ARG002 - 固件建库建频道
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """页头在点开之前就要知道重建与近重复清理做不了：筛选项里带上闸的状态，每次现读"""
        opened = await memory_admin.get_scope_options(
            instance_key="acme1", adapter_key=ADAPTER, _current_user=_platform()
        )
        assert opened.domain_scope_enabled is True

        monkeypatch.setattr(config, "MEMORY_DOMAIN_SCOPE_ENABLED", False)
        closed = await memory_admin.get_scope_options(
            instance_key="acme1", adapter_key=ADAPTER, _current_user=_tenant(ACME)
        )
        assert closed.domain_scope_enabled is False
        assert closed.model_dump(mode="json")["domain_scope_enabled"] is False

    async def test_apply_through_the_endpoint(self, dedup_world: DedupWorld) -> None:
        chat_key = dedup_world.channels["main"].chat_key
        older = await _row(chat_key, SHORT, vector=VEC_A)
        newer = await _row(chat_key, LONG, vector=VEC_A)

        response = await memory_admin.apply_channel_memory_duplicates(
            body=DedupApplyRequest(
                chat_key=chat_key,
                pairs=[DedupPairRequest(keep_id=newer.id, drop_id=older.id)],
            ),
            instance_key=INSTANCE,
            adapter_key=ADAPTER,
            _current_user=_platform(),
        )

        assert (response.applied, response.skipped) == (1, 0)
        assert (await DBMemParagraph.get(id=older.id)).is_inactive is True

    async def test_scan_through_the_endpoint_returns_the_same_pairs(self, dedup_world: DedupWorld) -> None:
        chat_key = dedup_world.channels["main"].chat_key
        older = await _row(chat_key, SHORT, vector=VEC_A)
        newer = await _row(chat_key, LONG, vector=VEC_A)

        response = await memory_admin.scan_channel_memory_duplicates(
            chat_key=chat_key,
            min_score=0.9,
            instance_key=INSTANCE,
            adapter_key=ADAPTER,
            _current_user=_platform(),
        )

        assert response.scanned == 2
        assert response.min_score == 0.9
        assert [(pair.keep.id, pair.drop.id) for pair in response.pairs] == [(newer.id, older.id)]
        assert json.dumps(response.model_dump(mode="json"))  # 响应可序列化


def _test_app() -> FastAPI:
    app = FastAPI()
    app.include_router(memory_admin.router)

    async def handle_app_error(_request: Any, exc: AppError) -> JSONResponse:
        return JSONResponse(
            exc.to_response(SupportedLang.ZH_CN),
            status_code=exc.http_status,
        )

    app.add_exception_handler(AppError, handle_app_error)
    return app


def test_min_score_out_of_range_is_422() -> None:
    app = _test_app()
    app.dependency_overrides[get_current_active_user] = _platform
    with TestClient(app) as client:
        too_high = client.get(
            "/memory/dedup/scan",
            params={"chat_key": "x", "min_score": 1.5},
        )
        too_low = client.get(
            "/memory/dedup/scan",
            params={"chat_key": "x", "min_score": 0.1},
        )
    assert too_high.status_code == 422
    assert too_low.status_code == 422


def test_without_a_token_is_401() -> None:
    app = _test_app()
    with TestClient(app) as client:
        response = client.get("/memory/dedup/scan", params={"chat_key": "x"})
    assert response.status_code == 401


def test_the_response_schema_keeps_the_documented_fields() -> None:
    """接口字段名钉死：前端按这些名字读，改名就等于改契约"""
    assert set(DedupParagraphPreview.model_fields) == {
        "id",
        "content",
        "knowledge_type",
        "create_time",
        "base_weight",
        "is_protected",
        "is_frozen",
    }
    assert set(DedupPairResponse.model_fields) == {"keep", "drop", "score"}
    assert set(DedupScanResponse.model_fields) == {
        "chat_key",
        "pairs",
        "scanned",
        "truncated",
        "min_score",
    }
    assert set(DedupApplyResponse.model_fields) == {"applied", "skipped"}
