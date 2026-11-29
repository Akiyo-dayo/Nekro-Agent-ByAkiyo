"""沉淀落库前去掉客串标记〔Bot·客串〕

别的人设借这个账号说的 Bot 行在沉淀的对话文本里写成「名字〔Bot·客串〕」。它和〔Bot〕〔P1〕一样
只属于提示词：模型照抄进正文、摘要、实体名或关系时，落库前要去掉，只留名字。

- 闸开的域行走 `_scrub_for_storage`：清洗规则认这个标记；
- 闸关路径与工作区行本来不清洗：只单独去掉这个标记，其余写法不变；
- 生成标记与清洗共用同一个常量，改措辞时两边不会对不上。
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, List

import pytest
from tortoise import Tortoise

from nekro_agent.core.config import config
from nekro_agent.models.db_chat_channel import DBChatChannel
from nekro_agent.models.db_mem_entity import DBMemEntity
from nekro_agent.models.db_mem_relation import DBMemRelation
from nekro_agent.services.memory import consolidator as consolidator_module
from nekro_agent.services.memory.consolidator import CAMEO_SPEAKER_MARK, EpisodicConsolidator

CHAT_KEY = "onebot_v11-cameo-a-group_1"
INSTANCE = "cameo-a"

ITEM: dict[str, Any] = {
    "content": "维里奈〔Bot·客串〕嘲讽了大家，小满说下次一定赢回来。",
    "summary": "维里奈〔Bot·客串〕嘲讽大家",
    "knowledge_type": "experience",
    "entities": ["维里奈〔Bot·客串〕", "小满"],
    "relations": [{"subject": "维里奈〔Bot·客串〕", "predicate": "嘲讽", "object": "小满"}],
}


def test_the_label_and_the_scrub_share_one_mark() -> None:
    """标记的字面值钉死，`_other_persona_label` 产出的正是它"""
    assert CAMEO_SPEAKER_MARK == "〔Bot·客串〕"
    consolidator = EpisodicConsolidator(0)
    consolidator.preset_id = 1
    message = SimpleNamespace(speaker_preset_id=2, sender_nickname="维里奈", sender_name="")
    assert consolidator._other_persona_label(message) == f"维里奈{CAMEO_SPEAKER_MARK}"  # noqa: SLF001


def test_the_storage_scrub_removes_every_prompt_marker() -> None:
    consolidator = EpisodicConsolidator(0)
    consolidator._reset_batch_participants()  # noqa: SLF001
    consolidator.preset_id = 1
    label = consolidator._other_persona_label(  # noqa: SLF001
        SimpleNamespace(speaker_preset_id=2, sender_nickname="维里奈", sender_name=""),
    )

    cleaned = consolidator._scrub_for_storage(f"{label}嘲讽了大家，薄荷〔Bot〕出来劝架，阿青〔他 Bot〕没说话")  # noqa: SLF001

    assert cleaned == "维里奈嘲讽了大家，薄荷出来劝架，阿青没说话"


@pytest.fixture
async def memory_db() -> Any:
    await Tortoise.init(db_url="sqlite://:memory:", modules={"models": ["nekro_agent.models"]})
    await Tortoise.generate_schemas()
    try:
        yield
    finally:
        await Tortoise.close_connections()


@pytest.fixture(autouse=True)
def quiet_side_effects(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(config, "MEMORY_ENABLE_SYSTEM", True)
    # 只测标记清洗；输出过滤在别的文件里单独测
    monkeypatch.setattr(config, "OUTPUT_FILTER_ENABLE", False)
    monkeypatch.setattr(config, "OUTPUT_FILTER_BEFORE_MEMORY", False)

    async def fake_embed(_text: str, **_kwargs: object) -> List[float]:
        return [0.1, 0.2, 0.3]

    async def fake_upsert(**_kwargs: Any) -> bool:
        return True

    monkeypatch.setattr(consolidator_module, "embed_text", fake_embed)
    monkeypatch.setattr(consolidator_module.memory_qdrant_manager, "upsert_paragraph", fake_upsert)


@pytest.mark.parametrize("domain_gate", [True, False])
async def test_a_copied_cameo_mark_never_reaches_storage(
    memory_db: None,
    monkeypatch: pytest.MonkeyPatch,
    domain_gate: bool,
) -> None:
    """闸开走完整清洗、闸关只去这个标记：两条路落库的正文、摘要、实体与关系里都没有它"""
    del memory_db
    monkeypatch.setattr(config, "MEMORY_DOMAIN_SCOPE_ENABLED", domain_gate)
    await DBChatChannel.create(
        chat_key=CHAT_KEY,
        adapter_key="onebot_v11",
        instance_key=INSTANCE,
        channel_id="group_1",
        channel_name=CHAT_KEY,
        channel_type="group",
        is_active=True,
        workspace_id=None,
        data="{}",
    )
    consolidator = EpisodicConsolidator(0)
    await consolidator._load_channel(CHAT_KEY)  # noqa: SLF001

    paragraph, _entities, _relations = await consolidator._store_memory(dict(ITEM), CHAT_KEY, [])  # noqa: SLF001

    assert paragraph is not None
    assert paragraph.content == "维里奈嘲讽了大家，小满说下次一定赢回来。"
    assert paragraph.summary == "维里奈嘲讽大家"
    names = dict(await DBMemEntity.all().values_list("id", "name"))
    assert set(names.values()) == {"维里奈", "小满"}
    relations = await DBMemRelation.all().values_list("subject_entity_id", "object_entity_id")
    assert [(names[subject], names[obj]) for subject, obj in relations] == [("维里奈", "小满")]
