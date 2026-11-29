"""所有写段落 payload 的路径都要带上表里的「涉及的人」，删除路径要清掉关联行。"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

import pytest
from qdrant_client import AsyncQdrantClient
from qdrant_client import models as qdrant_models
from tortoise import Tortoise

from nekro_agent.core.config import config
from nekro_agent.models.db_adapter_instance import DBAdapterInstance
from nekro_agent.models.db_mem_entity import DBMemEntity
from nekro_agent.models.db_mem_episode import DBMemEpisode
from nekro_agent.models.db_mem_paragraph import DBMemParagraph
from nekro_agent.models.db_mem_paragraph_person import DBMemParagraphPerson
from nekro_agent.models.db_user import DBUser
from nekro_agent.models.db_workspace import DBWorkspace
from nekro_agent.routers.memory_admin import (
    act_on_memory_item,
    delete_memory_item,
    update_memory_item,
)
from nekro_agent.schemas.errors import ValidationError
from nekro_agent.schemas.memory_admin import MemoryItemActionRequest, MemoryItemUpdateRequest
from nekro_agent.services.console import instance_manager
from nekro_agent.services.memory import embedding_service as embedding_service_module
from nekro_agent.services.memory import qdrant_manager as qdrant_manager_module
from nekro_agent.services.memory.persons import replace_paragraph_persons
from nekro_agent.services.memory.qdrant_manager import MEMORY_PARAGRAPH_COLLECTION
from nekro_agent.services.user.role import Role


@pytest.fixture
async def memory_env(monkeypatch: pytest.MonkeyPatch) -> Any:
    monkeypatch.setattr(config, "MEMORY_ENABLE_SYSTEM", True)
    monkeypatch.setattr(config, "MEMORY_DOMAIN_SCOPE_ENABLED", True)

    async def fake_embed(_text: str, **_kwargs: object) -> list[float]:
        return [0.1, 0.2, 0.3, 0.4]

    async def fake_embed_batch(texts: list[str]) -> list[list[float]]:
        return [[0.1, 0.2, 0.3, 0.4] for _ in texts]

    monkeypatch.setattr(embedding_service_module, "embed_text", fake_embed)
    monkeypatch.setattr(embedding_service_module, "embed_batch", fake_embed_batch)
    monkeypatch.setattr(qdrant_manager_module, "embed_batch", fake_embed_batch)
    monkeypatch.setattr(qdrant_manager_module, "get_memory_embedding_dimension", lambda: 4)

    client = AsyncQdrantClient(location=":memory:")

    async def fake_get_client() -> AsyncQdrantClient:
        return client

    monkeypatch.setattr(qdrant_manager_module, "get_qdrant_client", fake_get_client)

    await Tortoise.init(db_url="sqlite://:memory:", modules={"models": ["nekro_agent.models"]})
    await Tortoise.generate_schemas()
    await qdrant_manager_module.memory_qdrant_manager.ensure_collection(4)
    try:
        yield client
    finally:
        await client.close()
        await Tortoise.close_connections()


async def _paragraph(
    *,
    workspace_id: int = 0,
    instance_key: str = "inst",
    content: str = "一条有人的记忆",
    embedding_ref: str | None = None,
) -> DBMemParagraph:
    paragraph = await DBMemParagraph.create(
        workspace_id=workspace_id,
        instance_key=instance_key,
        adapter_key="onebot_v11",
        origin_chat_key="onebot_v11-inst-group_1",
        origin_chat_type="group",
        memory_source="na",
        cognitive_type="episodic",
        knowledge_type="fact",
        content=content,
        summary=content,
        origin_kind="consolidation",
        embedding_ref=embedding_ref,
    )
    await replace_paragraph_persons(paragraph.id, ["uxw", "u151"])
    return paragraph


async def _payload_of(client: AsyncQdrantClient, paragraph_id: int) -> dict[str, Any]:
    records = await client.retrieve(
        collection_name=MEMORY_PARAGRAPH_COLLECTION,
        ids=[paragraph_id],
        with_payload=True,
    )
    assert len(records) == 1
    return dict(records[0].payload or {})


class TestBackfill:
    async def test_backfill_writes_the_real_person_accounts(
        self,
        memory_env: AsyncQdrantClient,
    ) -> None:
        paragraph = await _paragraph()
        await memory_env.upsert(
            collection_name=MEMORY_PARAGRAPH_COLLECTION,
            points=[
                qdrant_models.PointStruct(
                    id=paragraph.id,
                    vector=[0.1, 0.2, 0.3, 0.4],
                    payload={"workspace_id": 0},
                ),
            ],
            wait=True,
        )

        updated = await qdrant_manager_module.memory_qdrant_manager.backfill_paragraph_payloads()

        assert updated == 1
        assert (await _payload_of(memory_env, paragraph.id))["person_accounts"] == ["u151", "uxw"]


class TestRebuild:
    async def test_rebuild_writes_the_real_person_accounts(
        self,
        memory_env: AsyncQdrantClient,
    ) -> None:
        paragraph = await _paragraph()

        result = await qdrant_manager_module.memory_qdrant_manager.rebuild_collection()

        assert result["success"] == 1
        assert (await _payload_of(memory_env, paragraph.id))["person_accounts"] == ["u151", "uxw"]


class TestEditReembed:
    async def test_editing_content_keeps_the_person_accounts(
        self,
        memory_env: AsyncQdrantClient,
    ) -> None:
        workspace = await DBWorkspace.create(name="记忆编辑工作区", description="测试")
        paragraph = await _paragraph(workspace_id=workspace.id, embedding_ref="1")
        user = DBUser(
            username="平台管理员",
            password="",
            adapter_key="webui",
            platform_userid="0",
            perm_level=Role.Super,
            login_time=datetime.now(timezone.utc),
            tenant_id=None,
            tenant_role="platform_owner",
        )

        await update_memory_item(
            memory_type="paragraph",
            item_id=paragraph.id,
            body=MemoryItemUpdateRequest(content="编辑后的内容"),
            _current_user=user,
        )

        await paragraph.refresh_from_db()
        assert paragraph.content == "编辑后的内容"
        assert (await _payload_of(memory_env, paragraph.id))["person_accounts"] == ["u151", "uxw"]


def _platform_admin() -> DBUser:
    return DBUser(
        username="平台管理员",
        password="",
        adapter_key="webui",
        platform_userid="0",
        perm_level=Role.Super,
        login_time=datetime.now(timezone.utc),
        tenant_id=None,
        tenant_role="platform_owner",
    )


async def _has_point(client: AsyncQdrantClient, paragraph_id: int) -> bool:
    records = await client.retrieve(collection_name=MEMORY_PARAGRAPH_COLLECTION, ids=[paragraph_id])
    return len(records) == 1


async def _seed_point(client: AsyncQdrantClient, paragraph_id: int) -> None:
    await client.upsert(
        collection_name=MEMORY_PARAGRAPH_COLLECTION,
        points=[qdrant_models.PointStruct(id=paragraph_id, vector=[0.1, 0.2, 0.3, 0.4], payload={})],
        wait=True,
    )


class TestWritesOnWorkspaceRows:
    """工作区里的行与域记忆走同一组写接口：软删、编辑、冻结、保护的结果一致"""

    async def test_editing_a_deleted_paragraph_does_not_bring_its_vector_back(
        self,
        memory_env: AsyncQdrantClient,
    ) -> None:
        workspace = await DBWorkspace.create(name="软删后编辑", description="测试")
        paragraph = await _paragraph(workspace_id=workspace.id, embedding_ref="1")
        await _seed_point(memory_env, paragraph.id)
        user = _platform_admin()

        await delete_memory_item(
            memory_type="paragraph",
            item_id=paragraph.id,
            _current_user=user,
        )
        assert not await _has_point(memory_env, paragraph.id)

        await update_memory_item(
            memory_type="paragraph",
            item_id=paragraph.id,
            body=MemoryItemUpdateRequest(content="删掉以后又改了一次"),
            _current_user=user,
        )

        await paragraph.refresh_from_db()
        assert paragraph.content == "删掉以后又改了一次"
        assert paragraph.is_inactive is True
        # 已删除的段落只改库：写回向量会让它重新能被想起来，而列表里它仍是「已删除」
        assert not await _has_point(memory_env, paragraph.id)

    async def test_delete_records_the_action_and_clears_quarantine(
        self,
        memory_env: AsyncQdrantClient,
    ) -> None:
        workspace = await DBWorkspace.create(name="隔离中删除", description="测试")
        paragraph = await _paragraph(workspace_id=workspace.id, embedding_ref="1")
        paragraph.is_inactive = True
        paragraph.quarantined_at = datetime.now(timezone.utc)
        paragraph.quarantine_reason = "manual"
        await paragraph.save()

        await delete_memory_item(
            memory_type="paragraph",
            item_id=paragraph.id,
            _current_user=_platform_admin(),
        )

        await paragraph.refresh_from_db()
        assert paragraph.is_inactive is True
        assert paragraph.last_manual_action == "delete"
        assert paragraph.quarantined_at is None
        assert paragraph.quarantine_reason == ""

    async def test_editing_an_active_paragraph_without_a_vector_creates_one(
        self,
        memory_env: AsyncQdrantClient,
    ) -> None:
        workspace = await DBWorkspace.create(name="补向量", description="测试")
        paragraph = await _paragraph(workspace_id=workspace.id, embedding_ref=None)

        await update_memory_item(
            memory_type="paragraph",
            item_id=paragraph.id,
            body=MemoryItemUpdateRequest(content="原来没有向量的段落"),
            _current_user=_platform_admin(),
        )

        await paragraph.refresh_from_db()
        assert paragraph.embedding_ref == str(paragraph.id)
        assert await _has_point(memory_env, paragraph.id)

    async def test_empty_content_is_rejected(self, memory_env: AsyncQdrantClient) -> None:
        workspace = await DBWorkspace.create(name="空正文", description="测试")
        paragraph = await _paragraph(workspace_id=workspace.id, embedding_ref="1")

        with pytest.raises(ValidationError):
            await update_memory_item(
                memory_type="paragraph",
                item_id=paragraph.id,
                body=MemoryItemUpdateRequest(content="   "),
                _current_user=_platform_admin(),
            )

        await paragraph.refresh_from_db()
        assert paragraph.content == "一条有人的记忆"

    async def test_freeze_and_protect_go_through_the_shared_actions(
        self,
        memory_env: AsyncQdrantClient,
    ) -> None:
        workspace = await DBWorkspace.create(name="冻结与保护", description="测试")
        paragraph = await _paragraph(workspace_id=workspace.id, embedding_ref="1")
        user = _platform_admin()
        target = {"memory_type": "paragraph", "item_id": paragraph.id}

        await act_on_memory_item(**target, body=MemoryItemActionRequest(action="freeze"), _current_user=user)
        await paragraph.refresh_from_db()
        assert paragraph.is_frozen is True
        assert paragraph.last_manual_action == "freeze"

        await act_on_memory_item(**target, body=MemoryItemActionRequest(action="protect"), _current_user=user)
        await paragraph.refresh_from_db()
        assert paragraph.is_protected is True

        await act_on_memory_item(**target, body=MemoryItemActionRequest(action="unprotect"), _current_user=user)
        await paragraph.refresh_from_db()
        assert paragraph.is_protected is False
        assert paragraph.last_manual_action == "unprotect"

    async def test_reinforcing_an_entity_is_refused(self, memory_env: AsyncQdrantClient) -> None:
        workspace = await DBWorkspace.create(name="实体不支持强化", description="测试")
        entity = await DBMemEntity.create(
            workspace_id=workspace.id,
            instance_key="inst",
            adapter_key="onebot_v11",
            entity_type="person",
            name="某个实体",
            canonical_name="某个实体",
        )

        with pytest.raises(ValidationError):
            await act_on_memory_item(
                memory_type="entity",
                item_id=entity.id,
                body=MemoryItemActionRequest(action="reinforce", value=0.3),
                _current_user=_platform_admin(),
            )

    async def test_deleting_an_episode_releases_its_paragraphs(self, memory_env: AsyncQdrantClient) -> None:
        workspace = await DBWorkspace.create(name="删事件", description="测试")
        episode = await DBMemEpisode.create(
            workspace_id=workspace.id,
            instance_key="inst",
            adapter_key="onebot_v11",
            origin_chat_key="onebot_v11-inst-group_1",
            title="一件事",
            narrative_summary="经过",
        )
        paragraph = await _paragraph(workspace_id=workspace.id, embedding_ref="1")
        paragraph.episode_id = episode.id
        await paragraph.save()

        await delete_memory_item(
            memory_type="episode",
            item_id=episode.id,
            _current_user=_platform_admin(),
        )

        await episode.refresh_from_db()
        await paragraph.refresh_from_db()
        assert episode.is_inactive is True
        assert paragraph.episode_id is None

class TestPurgeInstance:
    async def test_purge_removes_person_rows(
        self,
        memory_env: AsyncQdrantClient,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        instance = await DBAdapterInstance.create(adapter_key="onebot_v11", instance_key="inst")
        paragraph = await _paragraph(instance_key="inst")
        assert await DBMemParagraphPerson.filter(paragraph_id=paragraph.id).count() == 2

        async def noop(_instance_key: str) -> None:
            return None

        async def noop_container(_instance_key: str, *, had_builtin_container: bool) -> None:
            del had_builtin_container
            return None

        monkeypatch.setattr(instance_manager, "purge_instance_vectors", noop)
        monkeypatch.setattr(instance_manager, "_reclaim_purged_instance_container", noop_container)

        counts = await instance_manager.purge_instance(instance)

        assert counts["mem_paragraph_person"] == 2
        assert await DBMemParagraphPerson.filter(paragraph_id=paragraph.id).count() == 0
        assert await DBMemParagraph.filter(id=paragraph.id).count() == 0
