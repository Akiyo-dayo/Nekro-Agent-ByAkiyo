"""导入文件与相关表的 NUL 清洗在真 PostgreSQL 上的验收

SQLite 收 NUL，所以 `test_import_nul.py` 只能证明「清洗有没有被调用」；这里要证明的是
**原始问题真的存在、修复真的解决它**。因此先做反向对照：不经 ORM，直接用 asyncpg 往
`wb_entry.content` 插一个带 NUL 的字符串，断言 PG 确实拒绝（否则整套用例就是在证明一个
不存在的问题）。

设 `NA_TEST_PG_DSN`（如 `postgres://postgres@127.0.0.1:55499/natest`）开门，未设则 skip。
每个用例建自己的随机 schema，结束时 `DROP SCHEMA ... CASCADE`；`EXECUTOR_CACHE` 进出两端都清
（它是进程级缓存、不含方言）。
"""

import json
import os
import uuid
from typing import AsyncIterator, List
from urllib.parse import urlencode

import pytest
from tortoise import Tortoise, connections
from tortoise.backends.base.executor import EXECUTOR_CACHE

from nekro_agent.models.db_preset import DBPreset
from nekro_agent.models.db_wb_book import DBWbBook
from nekro_agent.models.db_wb_entry import DBWbEntry
from nekro_agent.services.tavern.card_format import parse_card_file
from nekro_agent.services.worldbook.st_format import parse_world_file
from tests.test_import_nul import _card_json_bytes, _world_payload

PG_DSN_ENV = "NA_TEST_PG_DSN"

# 本文件用到的五张表。外键只在彼此之间，五张一起登记才能解析 `models.DBWbBook` /
# `models.DBPreset` 这些关系。
MODEL_MODULES = [
    "nekro_agent.models.db_wb_book",
    "nekro_agent.models.db_wb_entry",
    "nekro_agent.models.db_preset",
    "nekro_agent.models.db_preset_card",
    "nekro_agent.models.db_rp_preset",
]


def _pg_dsn_or_skip() -> str:
    dsn = os.environ.get(PG_DSN_ENV, "")
    if not dsn:
        pytest.skip(
            f"需要真实 PostgreSQL：设 {PG_DSN_ENV}（如 postgres://postgres@127.0.0.1:55499/natest）。"
            "SQLite 侧同名契约由 test_import_nul.py 覆盖。",
        )
    return dsn


@pytest.fixture
async def pg_env() -> AsyncIterator[str]:
    """独占 schema 里按模型生成的本文件用到的五张表；EXECUTOR_CACHE 进出两端都清"""
    dsn = _pg_dsn_or_skip()
    import asyncpg

    schema = f"na_import_nul_{uuid.uuid4().hex[:12]}"
    admin = await asyncpg.connect(dsn=dsn)
    await admin.execute(f'CREATE SCHEMA "{schema}"')
    sep = "&" if "?" in dsn else "?"
    EXECUTOR_CACHE.clear()
    await Tortoise.init(
        db_url=f"{dsn}{sep}{urlencode({'schema': schema})}",
        modules={"models": MODEL_MODULES},
    )
    await Tortoise.generate_schemas()
    try:
        yield schema
    finally:
        await Tortoise.close_connections()
        EXECUTOR_CACHE.clear()
        await admin.execute(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')
        await admin.close()


def _find_in_exception_chain(error: BaseException, needle: str) -> bool:
    seen: List[BaseException] = []
    current: BaseException | None = error
    while current is not None and current not in seen:
        seen.append(current)
        if needle in str(current) or needle in type(current).__name__:
            return True
        current = current.__cause__ or current.__context__
    return False


def _is_nul_rejection(error: BaseException) -> bool:
    """PG 拒绝 NUL 的几种形态都算数

    text 列上 asyncpg 抛 `CharacterNotInRepertoireError`（消息含 `0x00`）；
    jsonb 在解析 `\\u0000` 转义时抛的是 `UntranslatableCharacterError`
    （`unsupported Unicode escape sequence`）。以消息内容为准，避免把版本差异写死。
    """
    for needle in ("0x00", "\\u0000", "CharacterNotInRepertoireError", "Unicode escape sequence"):
        if _find_in_exception_chain(error, needle):
            return True
    return False


class TestPostgresReallyRejectsNulInWbEntry:
    """反向对照：不经 ORM 往 `wb_entry` 写带 NUL 的 content，PG 必须拒绝"""

    async def test_raw_insert_with_nul_is_rejected(self, pg_env: str) -> None:  # noqa: ARG002
        book = await DBWbBook.create(
            name="反向对照",
            scope_kind="domain",
            adapter_key="onebot_v11",
            instance_key="i1",
        )
        # TextField / JSONField 的 default 不会生成数据库默认值，这几列必须显式给值；
        # 其余有默认值的列交给表定义。`comment` / `keys` / `secondary_keys` / `ext` 都给空值。
        table = DBWbEntry._meta.db_table
        with pytest.raises(Exception) as exc_info:
            await connections.get("default").execute_query(
                f'INSERT INTO "{table}" ("book_id", "uid", "comment", "keys", "secondary_keys", "content", "ext") '
                "VALUES ($1, $2, $3, $4, $5, $6, $7)",
                [book.id, 1, "", "[]", "[]", "a\x00b", "{}"],
            )

        assert _is_nul_rejection(exc_info.value), f"期望 PG 因 NUL 拒绝写入，实际异常: {exc_info.value!r}"


class TestTablesOnPostgres:
    """验收：带 NUL 的 `create` 在 PG 上成功，读回来没有 NUL"""

    async def test_wb_entry_create_with_nul_succeeds(self, pg_env: str) -> None:  # noqa: ARG002
        book = await DBWbBook.create(
            name="书",
            scope_kind="domain",
            adapter_key="onebot_v11",
            instance_key="i1",
        )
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

    async def test_preset_create_with_nul_succeeds(self, pg_env: str) -> None:  # noqa: ARG002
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


class TestParsedImportLandsOnPostgres:
    """用例 1 与用例 3 的解析结果真的能写进 PG"""

    async def test_parsed_card_lands_in_preset(self, pg_env: str) -> None:  # noqa: ARG002
        parsed, _info = parse_card_file(_card_json_bytes())

        created = await DBPreset.create(
            name=parsed.data["name"],
            title=parsed.data["name"],
            avatar="",
            content=parsed.data["description"],
            description=parsed.data["description"],
            tags="",
            author="",
        )

        stored = await DBPreset.get(id=created.id)
        assert stored.name == "ab"
        assert stored.content == "ab"

    async def test_parsed_worldbook_lands_in_wb_entry(self, pg_env: str) -> None:  # noqa: ARG002
        parsed = parse_world_file(json.dumps(_world_payload(), ensure_ascii=False).encode("utf-8"))
        first_entry = parsed.entries[0][1]

        book = await DBWbBook.create(
            name="书",
            scope_kind="domain",
            adapter_key="onebot_v11",
            instance_key="i1",
        )
        created = await DBWbEntry.create(
            book=book,
            uid=1,
            content=first_entry["content"],
        )

        stored = await DBWbEntry.get(id=created.id)
        assert stored.content == "ab"
