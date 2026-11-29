"""世界书语义相似度下限的默认值：各处一致是 0.55，迁移把停在旧默认 0.25 的书抬上来。

0.25 是照酒馆抄的；在真实的嵌入模型上无关闲聊的分数也有 0.45 ~ 0.55，0.25 等于没有门槛，
开了语义触发的书每轮都会塞满。新默认要在后端模型、请求 / 响应结构、运行时读取、前端表单里同时生效。
"""

from __future__ import annotations

import asyncio
import importlib.util
import re
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import AsyncIterator

import pytest
from tortoise import Tortoise

from nekro_agent.models.db_wb_book import DBWbBook
from nekro_agent.schemas.worldbook import BookCreateRequest, BookItem
from nekro_agent.services.worldbook.types import MatchBook, book_to_match

ROOT = Path(__file__).resolve().parents[1]
NEW_DEFAULT = 0.55
OLD_DEFAULT = 0.25


def _migration() -> ModuleType:
    matches = sorted((ROOT / "migrations" / "models").glob("52_*_wb_vector_threshold_default.py"))
    assert len(matches) == 1, matches
    spec = importlib.util.spec_from_file_location("wb_vector_threshold_default_migration", matches[0])
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _statements(sql: str) -> list[str]:
    return [part.strip() for part in sql.split(";") if part.strip()]


class TestDefaultsAgree:
    def test_model_field_default(self) -> None:
        field = DBWbBook._meta.fields_map["vector_threshold"]  # noqa: SLF001
        assert field.default == pytest.approx(NEW_DEFAULT)

    def test_create_request_default(self) -> None:
        request = BookCreateRequest(name="书", scope_kind="domain")
        assert request.vector_threshold == pytest.approx(NEW_DEFAULT)

    def test_book_item_default(self) -> None:
        assert BookItem.model_fields["vector_threshold"].default == pytest.approx(NEW_DEFAULT)

    def test_match_book_default(self) -> None:
        assert MatchBook.__dataclass_fields__["vector_threshold"].default == pytest.approx(NEW_DEFAULT)

    def test_row_without_the_attribute_reads_new_default(self) -> None:
        # 读库的兜底：行上没有这一列（老数据 / 测试替身）时按新默认走，不是回到 0.25
        row = SimpleNamespace(
            id=1,
            name="书",
            scope_kind="domain",
            adapter_key="onebot_v11",
            instance_key="i1",
            preset_id=0,
            scan_depth=4,
            budget_tokens=0,
            inject_mode="both",
            active_scene="both",
            case_sensitive=False,
            match_whole_words=False,
        )
        assert book_to_match(row).vector_threshold == pytest.approx(NEW_DEFAULT)

    def test_frontend_form_default(self) -> None:
        text = (ROOT / "frontend" / "src" / "components" / "worldbook" / "bookForm.ts").read_text(encoding="utf-8")
        assert re.search(r"vectorThreshold: '0\.55',", text)
        assert "vectorThreshold: '0.25'" not in text

    @pytest.mark.parametrize("locale", ["zh-CN", "en-US"])
    def test_helper_text_states_new_default(self, locale: str) -> None:
        text = (ROOT / "frontend" / "src" / "locales" / locale / "worldbook.json").read_text(encoding="utf-8")
        helper = re.search(r'"thresholdHelper": "([^"]*)"', text)
        assert helper is not None
        assert "0.55" in helper.group(1)
        assert "0.25" not in helper.group(1)


class TestMigrationSql:
    def test_upgrade_sets_default_and_lifts_old_default_rows(self) -> None:
        statements = _statements(asyncio.run(_migration().upgrade(None)))
        assert 'ALTER TABLE "wb_book" ALTER COLUMN "vector_threshold" SET DEFAULT 0.55' in statements
        assert 'UPDATE "wb_book" SET "vector_threshold" = 0.55 WHERE "vector_threshold" = 0.25' in statements

    def test_downgrade_only_restores_the_column_default(self) -> None:
        statements = _statements(asyncio.run(_migration().downgrade(None)))
        assert statements == ['ALTER TABLE "wb_book" ALTER COLUMN "vector_threshold" SET DEFAULT 0.25']


@pytest.fixture
async def db() -> AsyncIterator[None]:
    await Tortoise.init(db_url="sqlite://:memory:", modules={"models": ["nekro_agent.models"]})
    await Tortoise.generate_schemas()
    try:
        yield
    finally:
        await Tortoise.close_connections()


async def _book(name: str, threshold: float) -> DBWbBook:
    return await DBWbBook.create(
        name=name,
        description="",
        scope_kind="domain",
        adapter_key="onebot_v11",
        instance_key="i1",
        preset_id=0,
        vector_threshold=threshold,
    )


class TestMigrationData:
    async def test_update_lifts_only_rows_at_the_old_default(self, db: None) -> None:
        old = await _book("旧默认", OLD_DEFAULT)
        tuned_low = await _book("调低过", 0.3)
        tuned_high = await _book("调高过", 0.8)
        already = await _book("已是新值", NEW_DEFAULT)

        statements = _statements(await _migration().upgrade(None))
        update = next(statement for statement in statements if statement.startswith("UPDATE"))
        await Tortoise.get_connection("default").execute_script(update)

        for book in (old, tuned_low, tuned_high, already):
            await book.refresh_from_db()
        assert old.vector_threshold == pytest.approx(NEW_DEFAULT)
        assert tuned_low.vector_threshold == pytest.approx(0.3)
        assert tuned_high.vector_threshold == pytest.approx(0.8)
        assert already.vector_threshold == pytest.approx(NEW_DEFAULT)
