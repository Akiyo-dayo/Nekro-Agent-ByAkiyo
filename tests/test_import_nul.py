"""导入文件与相关表的 NUL 清洗

PostgreSQL 的 text / varchar 列不收 `0x00`，jsonb 也不收 `\\u0000`；SQLite 都收，所以默认
跑 SQLite 的用例发现不了这类数据。这里钉住两件事：

1. 用户上传的人设卡、世界书、对话补全预设，在解析之后、识别与规范化之前就把 NUL 剔干净；
2. `wb_book` / `wb_entry` / `presets` / `preset_card` / `rp_preset` 五张表挂了 `pre_save`
   保险：控制台直接编辑这些对象时，请求体里的 NUL 也不会写进库。

真 PG 上的验收（含「PG 确实拒绝 NUL」的反向对照）在 `test_import_nul_pg.py`。
"""

from __future__ import annotations

import copy
import json
from typing import Any

import pytest
from tortoise import Tortoise

from nekro_agent.models.db_preset import DBPreset
from nekro_agent.models.db_preset_card import DBPresetCard
from nekro_agent.models.db_rp_preset import DBRpPreset
from nekro_agent.models.db_wb_book import DBWbBook
from nekro_agent.models.db_wb_entry import DBWbEntry
from nekro_agent.routers import rp_presets
from nekro_agent.schemas.errors import ValidationError
from nekro_agent.services.tavern.card_format import parse_card_file, parse_card_object
from nekro_agent.services.tavern.rp_preset import segment_as_dict
from nekro_agent.services.worldbook.st_format import parse_world_file

NUL = "\x00"


def _contains_nul(value: Any) -> bool:
    """递归检查字符串、dict 的键与值、list / tuple 里有没有 NUL"""
    if isinstance(value, str):
        return NUL in value
    if isinstance(value, dict):
        return any(_contains_nul(key) or _contains_nul(item) for key, item in value.items())
    if isinstance(value, (list, tuple)):
        return any(_contains_nul(item) for item in value)
    return False


def _card_payload() -> dict[str, Any]:
    """V2 卡：文字字段、卡内书正文与一个扩展键名里都带 NUL"""
    return {
        "spec": "chara_card_v2",
        "spec_version": "2.0",
        "data": {
            "name": "a\x00b",
            "description": "a\x00b",
            "first_mes": "a\x00b",
            "character_book": {
                "name": "书",
                "entries": [{"content": "a\x00b"}],
            },
            "extensions": {"a\x00b": {"nested": "x\x00y"}},
        },
    }


def _card_json_bytes() -> bytes:
    """序列化成 JSON 文本；`json.dumps` 会把真 NUL 写成字面的 `\\u0000`"""
    text = json.dumps(_card_payload(), ensure_ascii=False)
    assert "\\u0000" in text
    return text.encode("utf-8")


def _world_payload() -> dict[str, Any]:
    """酒馆世界书：条目正文、标题与主关键词里都带 NUL"""
    return {
        "name": "a\x00b",
        "entries": {
            "1": {
                "uid": 1,
                "content": "a\x00b",
                "comment": "c\x00d",
                "key": ["k\x00ey"],
                "keysecondary": ["s\x00k"],
            },
        },
    }


def _minimal_preset() -> dict[str, Any]:
    """能通过 `parse_preset` 的最小预设：一段普通提示词加一个聊天记录占位段"""
    return {
        "name": "a\x00b",
        "prompts": [
            {
                "identifier": "main",
                "name": "Ma\x00in",
                "role": "system",
                "content": "a\x00b",
                "marker": False,
                "injection_position": 0,
                "injection_depth": 0,
                "injection_order": 100,
            },
            {
                "identifier": "chatHistory",
                "name": "Chat History",
                "role": "system",
                "content": "",
                "marker": True,
                "injection_position": 0,
                "injection_depth": 0,
                "injection_order": 100,
            },
        ],
        "prompt_order": [
            {
                "character_id": 1,
                "order": [
                    {"identifier": "main", "enabled": True},
                    {"identifier": "chatHistory", "enabled": True},
                ],
            },
        ],
    }


class TestCardImport:
    """人设卡的文件上传与云端信封共用 `parse_card_object` 这一处清洗"""

    def test_parse_card_file_has_no_nul(self) -> None:
        parsed, info = parse_card_file(_card_json_bytes())

        assert info is None
        assert not _contains_nul(parsed.data)
        assert not _contains_nul(parsed.raw)
        # NUL 以外的文字逐字不变
        assert parsed.data["name"] == "ab"
        assert parsed.data["description"] == "ab"
        assert parsed.data["first_mes"] == "ab"
        assert parsed.data["character_book"]["entries"][0]["content"] == "ab"
        assert parsed.data["extensions"]["ab"] == {"nested": "xy"}

    def test_parse_card_object_from_cloud_has_no_nul(self) -> None:
        original = copy.deepcopy(_card_payload())

        parsed = parse_card_object(original, source_format="cloud")

        assert parsed.source_format == "cloud"
        assert not _contains_nul(parsed.data)
        assert not _contains_nul(parsed.raw)
        assert parsed.data["name"] == "ab"
        assert parsed.data["extensions"]["ab"] == {"nested": "xy"}
        # 返回新容器：调用方手上那份原文不被就地改掉
        assert _contains_nul(original)


class TestWorldbookImport:
    def test_parse_world_file_has_no_nul(self) -> None:
        parsed = parse_world_file(json.dumps(_world_payload(), ensure_ascii=False).encode("utf-8"))

        assert not _contains_nul(parsed.book_ext)
        assert not _contains_nul(parsed.entries)
        assert parsed.book_ext["name"] == "ab"
        assert parsed.entries[0][1]["content"] == "ab"
        assert parsed.entries[0][1]["comment"] == "cd"
        assert parsed.entries[0][1]["key"] == ["key"]
        assert parsed.entries[0][1]["keysecondary"] == ["sk"]


class TestRpPresetImport:
    def test_parse_upload_has_no_nul(self) -> None:
        text = json.dumps(_minimal_preset(), ensure_ascii=False).encode("utf-8")
        assert b"\\u0000" in text

        raw, segments, _rules, _notes = rp_presets._parse_upload(text)

        assert not _contains_nul(raw)
        assert not _contains_nul([segment_as_dict(segment) for segment in segments])
        assert raw["name"] == "ab"
        by_id = {segment.identifier: segment for segment in segments}
        assert by_id["main"].name == "Main"
        assert by_id["main"].content == "ab"

    def test_deeply_nested_upload_is_rejected_not_500(self) -> None:
        """解析器能吃下、递归清洗吃不下的深度：要报「嵌套太深」，不能抛 RecursionError"""
        depth = 600
        text = ('{"a":' * depth + "1" + "}" * depth).encode("utf-8")

        with pytest.raises(ValidationError, match="嵌套太深"):
            rp_presets._parse_upload(text)


@pytest.fixture
async def db():
    await Tortoise.init(db_url="sqlite://:memory:", modules={"models": ["nekro_agent.models"]})
    await Tortoise.generate_schemas()
    try:
        yield
    finally:
        await Tortoise.close_connections()


async def _make_preset() -> DBPreset:
    """一条最小可用的人设行；预设卡要挂在它上面"""
    return await DBPreset.create(
        name="人设",
        title="人设",
        avatar="",
        content="",
        description="",
        tags="",
        author="",
    )


class TestPreSaveGuard:
    """保险层：直接 `create` 也写不进 NUL（撤掉模型文件末尾的注册行就红）"""

    async def test_wb_book_is_cleaned(self, db) -> None:  # noqa: ARG002
        created = await DBWbBook.create(
            name="书\x00名",
            description="说\x00明",
            scope_kind="domain",
            adapter_key="onebot_v11",
            instance_key="i1",
            ext={"k\x00": ["v\x00"]},
        )

        stored = await DBWbBook.get(id=created.id)

        assert stored.name == "书名"
        assert stored.description == "说明"
        assert stored.ext == {"k": ["v"]}

    async def test_wb_entry_is_cleaned(self, db) -> None:  # noqa: ARG002
        book = await DBWbBook.create(name="书", scope_kind="domain", adapter_key="onebot_v11", instance_key="i1")
        created = await DBWbEntry.create(
            book=book,
            uid=1,
            comment="标\x00题",
            keys=["甲\x00"],
            secondary_keys=["乙\x00"],
            content="正\x00文",
            ext={"k\x00": ["v\x00"]},
        )

        stored = await DBWbEntry.get(id=created.id)

        assert stored.comment == "标题"
        assert stored.keys == ["甲"]
        assert stored.secondary_keys == ["乙"]
        assert stored.content == "正文"
        assert stored.ext == {"k": ["v"]}

    async def test_preset_is_cleaned(self, db) -> None:  # noqa: ARG002
        created = await DBPreset.create(
            name="名\x00称",
            title="标\x00题",
            avatar="a\x00vatar",
            content="正\x00文",
            description="描\x00述",
            tags="标\x00签",
            author="作\x00者",
            ext_data={"k\x00": ["v\x00"]},
        )

        stored = await DBPreset.get(id=created.id)

        assert stored.name == "名称"
        assert stored.title == "标题"
        assert stored.avatar == "avatar"
        assert stored.content == "正文"
        assert stored.description == "描述"
        assert stored.tags == "标签"
        assert stored.author == "作者"
        assert stored.ext_data == {"k": ["v"]}

    async def test_preset_card_is_cleaned(self, db) -> None:  # noqa: ARG002
        preset = await _make_preset()
        created = await DBPresetCard.create(
            preset=preset,
            nickname="昵\x00称",
            card_raw={"k\x00": ["v\x00"]},
            source_fields={"a\x00": "b\x00"},
            post_history="后\x00置",
            prefill="预\x00填",
            depth_prompt="深\x00度",
            cleanup_rules=[{"find": "x\x00"}],
            character_version="v\x00",
        )

        stored = await DBPresetCard.get(id=created.id)

        assert stored.nickname == "昵称"
        assert stored.card_raw == {"k": ["v"]}
        assert stored.source_fields == {"a": "b"}
        assert stored.post_history == "后置"
        assert stored.prefill == "预填"
        assert stored.depth_prompt == "深度"
        assert stored.cleanup_rules == [{"find": "x"}]
        assert stored.character_version == "v"

    async def test_rp_preset_is_cleaned(self, db) -> None:  # noqa: ARG002
        created = await DBRpPreset.create(
            name="名\x00称",
            segments=[{"content": "a\x00b"}],
            raw={"k\x00": "v\x00"},
            regex_rules=[{"find": "x\x00"}],
            notes=[{"text": "说\x00明"}],
            created_by="导\x00入人",
            updated_by="改\x00动人",
        )

        stored = await DBRpPreset.get(id=created.id)

        assert stored.name == "名称"
        assert stored.segments == [{"content": "ab"}]
        assert stored.raw == {"k": "v"}
        assert stored.regex_rules == [{"find": "x"}]
        assert stored.notes == [{"text": "说明"}]
        assert stored.created_by == "导入人"
        assert stored.updated_by == "改动人"
