"""世界书向量：单条失败退避、按书分开检索、集合丢失与换嵌入模型后的重建

只用 SQLite 内存库、本地 Qdrant 内存实例与确定性假嵌入，不碰外网。

- 嵌入服务对个别条目每次都拒时，这些条目记失败、按次数退避，不再堵在队首；书详情把
  「生成失败」与「生成中」分开数。
- 查询工具的语义一路按书分开查：门槛高的大书占不了门槛低的书的名额。
- 集合被外部删掉：写入失败时抛出让看护循环退避，下一轮重建集合并把全部条目重新同步；
  重启后新建集合也要清哈希，不能显示「已全部生成」却一个点都没有。
- 换成同维度的另一个嵌入模型：点上记的嵌入指纹对不上，整库重建。
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any, AsyncIterator

import pytest
from qdrant_client import AsyncQdrantClient
from tortoise import Tortoise

from nekro_agent.core.config import ModelConfigGroup, config
from nekro_agent.models.db_wb_book import DBWbBook
from nekro_agent.models.db_wb_entry import DBWbEntry
from nekro_agent.schemas.worldbook import EntryUpdateRequest
from nekro_agent.services.memory import embedding_service as embedding_service_module
from nekro_agent.services.worldbook import service as wb_service
from nekro_agent.services.worldbook import vectors

ADAPTER = "onebot_v11"
INSTANCE = "resilience-a"
DIMENSION = 8
TOPIC_DIMENSIONS = {"猫": 0, "狗": 1, "雨": 2, "晴": 3, "剑": 4, "盾": 5, "火": 6, "水": 7}


def _fake_vector(text: str, *, rotate: int = 0) -> list[float]:
    """确定性假向量；`rotate` 模拟「换了一个同维度的嵌入模型」：同一段文字落到别的维度上"""
    values = [0.01] * DIMENSION
    for word, index in TOPIC_DIMENSIONS.items():
        if word in text:
            values[(index + rotate) % DIMENSION] += 1.0
    norm = math.sqrt(sum(value * value for value in values))
    return [value / norm for value in values]


@dataclass
class Env:
    client: AsyncQdrantClient
    embed_calls: list[str] = field(default_factory=list)
    model: dict[str, Any] = field(default_factory=lambda: {"group": "model-a", "rotate": 0, "fail_marker": None})
    clock: list[float] = field(default_factory=lambda: [1_000_000.0])


@pytest.fixture
async def env(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Env]:
    vectors._ready_signature = None  # noqa: SLF001
    vectors._query_cache.clear()  # noqa: SLF001
    vectors._error_log_at.clear()  # noqa: SLF001
    monkeypatch.setattr(vectors, "_last_embed_success_at", None)
    client = AsyncQdrantClient(location=":memory:")
    state = Env(client=client)

    monkeypatch.setattr(vectors, "get_memory_embedding_dimension", lambda: DIMENSION)
    monkeypatch.setattr(vectors, "get_memory_embedding_model_group", lambda: state.model["group"])
    # 指纹按运行时视图里的模型名算：两个同维度、模型名不同的嵌入模型组
    monkeypatch.setitem(config.MODEL_GROUPS, "model-a", ModelConfigGroup(CHAT_MODEL="embed-a", MODEL_TYPE="embedding"))
    monkeypatch.setitem(config.MODEL_GROUPS, "model-b", ModelConfigGroup(CHAT_MODEL="embed-b", MODEL_TYPE="embedding"))
    monkeypatch.setattr(vectors, "_now", lambda: state.clock[0])

    async def fake_embed(text: str, **_kwargs: Any) -> list[float]:
        state.embed_calls.append(text)
        return _fake_vector(text, rotate=state.model["rotate"])

    async def fake_batch(texts: list[str], **_kwargs: Any) -> list[list[float] | None]:
        state.embed_calls.extend(texts)
        marker = state.model["fail_marker"]
        # 与真实 `embed_batch` 一致：单条失败的位置是 None（上游 4xx：超长、被内容审核拒等）
        return [
            None if marker and marker in text else _fake_vector(text, rotate=state.model["rotate"]) for text in texts
        ]

    monkeypatch.setattr(embedding_service_module, "embed_text", fake_embed)
    monkeypatch.setattr(embedding_service_module, "embed_batch", fake_batch)

    async def fake_get_client() -> AsyncQdrantClient:
        return client

    monkeypatch.setattr(vectors, "get_qdrant_client", fake_get_client)
    await Tortoise.init(db_url="sqlite://:memory:", modules={"models": ["nekro_agent.models"]})
    await Tortoise.generate_schemas()
    try:
        yield state
    finally:
        await client.close()
        await Tortoise.close_connections()
        vectors._ready_signature = None  # noqa: SLF001
        vectors._query_cache.clear()  # noqa: SLF001
        vectors._error_log_at.clear()  # noqa: SLF001


async def _book(*, vector_threshold: float = 0.55) -> DBWbBook:
    return await DBWbBook.create(
        name="向量书",
        description="",
        scope_kind="domain",
        adapter_key=ADAPTER,
        instance_key=INSTANCE,
        preset_id=0,
        enabled=True,
        scan_depth=4,
        budget_tokens=0,
        inject_mode="both",
        active_scene="both",
        vector_all=True,
        vector_threshold=vector_threshold,
    )


async def _entry(book: DBWbBook, *, uid: int, content: str) -> DBWbEntry:
    return await DBWbEntry.create(
        book=book,
        uid=uid,
        comment=f"条目{uid}",
        keys=[],
        secondary_keys=[],
        selective_logic="and_any",
        use_regex=False,
        constant=False,
        content=content,
        order=100,
        position="before_history",
        depth=4,
        enabled=True,
        status="active",
        trusted=False,
        vectorized=False,
        ext={},
    )


async def _sync_until_idle(rounds: int = 10) -> list[str]:
    outcomes: list[str] = []
    for _ in range(rounds):
        try:
            count = await vectors.sync_pending()
        except RuntimeError as error:
            outcomes.append(f"error: {error}")
            continue
        outcomes.append(f"synced={count}")
        if count == 0:
            break
    return outcomes


class TestFailingEntriesBackOff:
    async def test_permanently_failing_entries_do_not_starve_later_entries(self, env: Env) -> None:
        book = await _book()
        # 前 64 条（id 小）每次都被上游拒：一整批都失败
        bad = [await _entry(book, uid=uid, content=f"坏条目{uid} 猫") for uid in range(vectors.SYNC_BATCH_LIMIT)]
        good = await _entry(book, uid=1000, content="正常条目 狗")
        env.model["fail_marker"] = "坏条目"

        with pytest.raises(RuntimeError):
            await vectors.sync_pending()  # 整批失败、没有上游可用的证据：仍抛出让看护循环退避
        env.clock[0] += vectors.WATCHER_BACKOFF_SECONDS[0]  # 看护循环退避一分钟后再跑
        assert await vectors.sync_pending() == 1, "坏条目退避中，不再占队首的名额"

        await good.refresh_from_db()
        assert good.vector_hash != ""
        participating, pending, failed = await vectors.vector_status_counts(book)
        assert (participating, pending, failed) == (65, 0, 64), "失败的单独数，「生成中」能归零"
        assert await vectors.participation_counts(book) == (65, 0)
        await bad[0].refresh_from_db()
        record = vectors.failure_record(bad[0].ext)
        assert record is not None and record["count"] == 0, "整批失败不算到条目头上"

        # 退避中：一条都不重试
        env.embed_calls.clear()
        assert await vectors.sync_pending() == 0
        assert env.embed_calls == []

        # 到点重试、又整批失败：它们上次失败之后上游成功算过别的条目，是条目自己的问题，
        # 按单条失败记次数、不抛错（否则次数永远不涨，每个基础间隔都要整批重打一次上游）
        env.clock[0] += vectors.VECTOR_RETRY_BASE_SECONDS + 1
        assert await vectors.sync_pending() == 0
        assert len(env.embed_calls) == vectors.SYNC_BATCH_LIMIT
        await bad[0].refresh_from_db()
        record = vectors.failure_record(bad[0].ext)
        assert record is not None and record["count"] == 1
        assert record["retry_at"] == pytest.approx(env.clock[0] + vectors.VECTOR_RETRY_BASE_SECONDS)

    async def test_upstream_outage_does_not_push_entries_into_long_backoff(self, env: Env) -> None:
        """整体故障（Key 失效、模型名配错）持续多轮：次数不涨，修好后一个基础间隔内补上"""
        book = await _book()
        entries = [await _entry(book, uid=uid, content=f"条目{uid} 猫") for uid in range(3)]
        env.model["fail_marker"] = "条目"

        for _ in range(8):
            with pytest.raises(RuntimeError):
                await vectors.sync_pending()  # 每一轮都抛出，让看护循环退避
            for entry in entries:
                await entry.refresh_from_db()
                record = vectors.failure_record(entry.ext)
                assert record is not None and record["count"] == 0, "整体故障不算到条目头上"
                assert record["retry_at"] == pytest.approx(env.clock[0] + vectors.VECTOR_RETRY_BASE_SECONDS)
            env.clock[0] += vectors.VECTOR_RETRY_BASE_SECONDS + 1

        # 故障修好：到点的条目一轮全部补上，失败记录清掉
        env.model["fail_marker"] = None
        assert await vectors.sync_pending() == len(entries)
        participating, pending, failed = await vectors.vector_status_counts(book)
        assert (participating, pending, failed) == (3, 0, 0)

    async def test_entry_that_failed_before_an_outage_escalates_at_most_once(self, env: Env) -> None:
        """上次失败后上游成功过，这次赶上整体故障：最多再加一次，之后不再往上涨"""
        book = await _book()
        bad = await _entry(book, uid=0, content="坏条目 猫")
        await _entry(book, uid=1, content="正常条目 狗")
        env.model["fail_marker"] = "坏条目"
        assert await vectors.sync_pending() == 1  # 部分失败：坏条目 count=1

        # 之后一次查询向量算成功了：这也说明上游整体可用
        env.clock[0] += 1
        await vectors._query_vector("q", "狗", requester=None)  # noqa: SLF001
        env.model["fail_marker"] = "条目"  # 整体故障开始

        env.clock[0] += vectors.VECTOR_RETRY_BASE_SECONDS
        assert await vectors.sync_pending() == 0, "上次失败后上游成功过：算条目自己的，不抛错"
        await bad.refresh_from_db()
        record = vectors.failure_record(bad.ext)
        assert record is not None and record["count"] == 2

        for _ in range(4):
            env.clock[0] += vectors.VECTOR_RETRY_MAX_SECONDS
            with pytest.raises(RuntimeError):
                await vectors.sync_pending()
            await bad.refresh_from_db()
            record = vectors.failure_record(bad.ext)
            assert record is not None and record["count"] == 2, "故障期间没有成功过：次数不再涨"

    async def test_partial_failure_escalates_backoff_and_retries_when_due(self, env: Env) -> None:
        book = await _book()
        bad = await _entry(book, uid=0, content="坏条目 猫")
        good = await _entry(book, uid=1, content="正常条目 狗")
        env.model["fail_marker"] = "坏条目"

        assert await vectors.sync_pending() == 1, "同一批里有成功的：不抛错，失败的记次数"
        await bad.refresh_from_db()
        record = vectors.failure_record(bad.ext)
        assert record is not None and record["count"] == 1
        assert record["retry_at"] == pytest.approx(env.clock[0] + vectors.VECTOR_RETRY_BASE_SECONDS)
        await good.refresh_from_db()
        assert vectors.failure_record(good.ext) is None

        # 退避时间到了才重试；又失败一次，间隔翻倍
        env.embed_calls.clear()
        env.clock[0] += vectors.VECTOR_RETRY_BASE_SECONDS - 1
        assert await vectors.sync_pending() == 0
        assert env.embed_calls == []
        env.clock[0] += 2
        newcomer = await _entry(book, uid=2, content="新条目 雨")
        assert await vectors.sync_pending() == 1
        assert env.embed_calls == ["新条目 雨", "坏条目 猫"], "没失败过的排在前面"
        await bad.refresh_from_db()
        record = vectors.failure_record(bad.ext)
        assert record is not None and record["count"] == 2
        assert record["retry_at"] == pytest.approx(env.clock[0] + 2 * vectors.VECTOR_RETRY_BASE_SECONDS)
        await newcomer.refresh_from_db()
        assert newcomer.vector_hash != ""

        # 上游恢复后，到点重试成功：失败记录清掉
        env.model["fail_marker"] = None
        env.clock[0] += 2 * vectors.VECTOR_RETRY_BASE_SECONDS
        assert await vectors.sync_pending() == 1
        await bad.refresh_from_db()
        assert bad.vector_hash != ""
        assert vectors.failure_record(bad.ext) is None
        assert vectors.VECTOR_FAILURE_KEY not in (bad.ext or {})

    async def test_editing_an_entry_clears_its_failure_and_retries_now(self, env: Env) -> None:
        book = await _book()
        bad = await _entry(book, uid=0, content="坏条目 猫")
        await _entry(book, uid=1, content="正常条目 狗")
        env.model["fail_marker"] = "坏条目"
        assert await vectors.sync_pending() == 1

        await bad.refresh_from_db()
        updated = await wb_service.update_entry(
            bad,
            EntryUpdateRequest(content="改好的条目 猫"),
            is_platform=True,
            username="admin",
        )
        assert vectors.failure_record(updated.ext) is None
        assert await vectors.sync_pending() == 1, "不用等退避"

    async def test_retry_delay_is_capped(self) -> None:
        assert vectors._retry_delay(0) == vectors.VECTOR_RETRY_BASE_SECONDS  # noqa: SLF001
        assert vectors._retry_delay(3) == 4 * vectors.VECTOR_RETRY_BASE_SECONDS  # noqa: SLF001
        assert vectors._retry_delay(10_000) == vectors.VECTOR_RETRY_MAX_SECONDS  # noqa: SLF001


class TestLookupSearchesEachBook:
    async def test_high_threshold_book_does_not_crowd_out_low_threshold_book(self, env: Env) -> None:
        # A 书：门槛 0.9，40 条「猫 狗」对查询「猫」约 0.71 分，都低于 A 自己的门槛
        book_a = await _book(vector_threshold=0.9)
        a_entries = [await _entry(book_a, uid=uid, content="猫 狗") for uid in range(40)]
        # B 书：默认门槛 0.55，一条「猫 雨 晴」约 0.58 分，高于 B 的门槛，应当命中
        book_b = await _book(vector_threshold=0.55)
        b_entry = await _entry(book_b, uid=0, content="猫 雨 晴")
        await _sync_until_idle()
        for row in (*a_entries, b_entry):
            await row.refresh_from_db()

        hits = await vectors.lookup_hits(
            [book_a, book_b],
            [*a_entries, b_entry],
            "猫",
            limit=15,  # search(limit=5) 传给语义一路的是 limit × 3
            requester=None,
        )

        assert [entry_id for entry_id, _score in hits] == [b_entry.id]

    async def test_non_candidate_points_do_not_take_slots(self, env: Env) -> None:
        book = await _book(vector_threshold=0.55)
        # 30 条高分条目有点，但调用方没把它们当候选（模板、停用后来不及删点等）
        excluded = [await _entry(book, uid=uid, content="猫") for uid in range(30)]
        wanted = await _entry(book, uid=100, content="猫 雨")
        await _sync_until_idle()
        await wanted.refresh_from_db()

        hits = await vectors.lookup_hits([book], [wanted], "猫", limit=1, requester=None)

        assert [entry_id for entry_id, _score in hits] == [wanted.id]
        assert excluded, "前提：书里确有更像的非候选点"


class TestCollectionLoss:
    async def test_collection_lost_while_running_backs_off_then_rebuilds(self, env: Env) -> None:
        book = await _book()
        old = await _entry(book, uid=0, content="猫的习性")
        assert await vectors.sync_pending() == 1

        # 运维把集合删了：进程内仍认为集合就绪
        await env.client.delete_collection(vectors.COLLECTION)
        new = await _entry(book, uid=1, content="狗的习性")
        env.embed_calls.clear()

        with pytest.raises(RuntimeError, match="写入失败"):
            await vectors.sync_pending()  # 抛出：看护循环按 60/120/300 秒退避，不再每分钟付费重算

        # 下一轮重新确认集合：不在就重建，并把旧条目的哈希也清掉，一起重新同步
        assert await vectors.sync_pending() == 2
        for row in (old, new):
            await row.refresh_from_db()
            assert row.vector_hash != ""
        hits = await vectors.lookup_hits([book], [old, new], "猫", limit=3, requester=None)
        assert [entry_id for entry_id, _score in hits] == [old.id]

    async def test_collection_lost_across_restart_resyncs_old_entries(self, env: Env) -> None:
        book = await _book()
        entry = await _entry(book, uid=0, content="猫的习性")
        assert await vectors.sync_pending() == 1

        # 重启：集合没了，进程内缓存清空；启动时 ensure_collection 新建空集合
        await env.client.delete_collection(vectors.COLLECTION)
        vectors._ready_signature = None  # noqa: SLF001
        assert await vectors.ensure_collection() is True
        await entry.refresh_from_db()
        assert entry.vector_hash == ""
        assert await vectors.participation_counts(book) == (1, 1), "不能显示「已全部生成」"

        assert await vectors.sync_pending() == 1
        await entry.refresh_from_db()
        hits = await vectors.lookup_hits([book], [entry], "猫", limit=3, requester=None)
        assert [entry_id for entry_id, _score in hits] == [entry.id]


class TestEmbeddingModelSwitch:
    async def test_switching_model_with_same_dimension_rebuilds_entry_vectors(self, env: Env) -> None:
        book = await _book()
        entry = await _entry(book, uid=0, content="猫的习性")
        assert await vectors.sync_pending() == 1
        env.embed_calls.clear()

        # 平台方把记忆嵌入模型组从 model-a 换成同为 8 维的 model-b
        env.model["group"] = "model-b"
        env.model["rotate"] = 3
        assert await vectors.ensure_collection(verify_model=True) is True
        assert await vectors.sync_pending() == 1
        assert env.embed_calls == ["猫的习性"]

        points = await env.client.retrieve(vectors.COLLECTION, ids=[entry.id], with_vectors=True, with_payload=True)
        assert points[0].vector == pytest.approx(_fake_vector("猫的习性", rotate=3))
        assert points[0].payload[vectors.FINGERPRINT_KEY] == vectors.embedding_fingerprint()
        await entry.refresh_from_db()
        hits = await vectors.lookup_hits([book], [entry], "猫", limit=3, requester=None)
        assert [entry_id for entry_id, _score in hits] == [entry.id]

    async def test_same_model_does_not_rebuild(self, env: Env) -> None:
        book = await _book()
        await _entry(book, uid=0, content="猫的习性")
        assert await vectors.sync_pending() == 1

        vectors._ready_signature = None  # noqa: SLF001 - 模拟重启
        assert await vectors.ensure_collection(verify_model=True) is False
        assert await vectors.sync_pending() == 0

    async def test_same_model_under_another_group_name_does_not_rebuild(
        self, env: Env, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """只给模型组改名（或换成同一模型的另一个组），模型没变：不重新付费嵌入"""
        book = await _book()
        await _entry(book, uid=0, content="猫的习性")
        assert await vectors.sync_pending() == 1
        env.embed_calls.clear()

        monkeypatch.setitem(
            config.MODEL_GROUPS, "renamed", ModelConfigGroup(CHAT_MODEL="embed-a", MODEL_TYPE="embedding")
        )
        env.model["group"] = "renamed"
        assert await vectors.ensure_collection(verify_model=True) is False
        assert await vectors.sync_pending() == 0
        assert env.embed_calls == []

    async def test_switch_is_noticed_by_the_sync_round_not_the_startup_call(self, env: Env) -> None:
        book = await _book()
        entry = await _entry(book, uid=0, content="猫的习性")
        assert await vectors.sync_pending() == 1
        env.embed_calls.clear()

        # 启动时那一次调用排在模型组引导之前，读到的模型名不可信：不比指纹，不删库
        env.model["group"] = "model-b"
        env.model["rotate"] = 3
        vectors._ready_signature = None  # noqa: SLF001 - 模拟重启
        assert await vectors.ensure_collection() is False
        await entry.refresh_from_db()
        assert entry.vector_hash != ""

        # 看护循环这一轮才比：发现点来自另一个模型，整库重建
        assert await vectors.sync_pending() == 1
        assert env.embed_calls == ["猫的习性"]

    async def test_unknown_model_never_wipes_the_collection(self, env: Env) -> None:
        book = await _book()
        entry = await _entry(book, uid=0, content="猫的习性")
        assert await vectors.sync_pending() == 1

        # 模型组不在运行时视图里（配置没加载全、组被删）：说不清是哪个模型，宁可不重建
        env.model["group"] = "not-loaded"
        vectors._ready_signature = None  # noqa: SLF001
        assert vectors.embedding_fingerprint() == ""
        assert await vectors.ensure_collection(verify_model=True) is False
        await entry.refresh_from_db()
        assert entry.vector_hash != ""
        points = await env.client.retrieve(vectors.COLLECTION, ids=[entry.id])
        assert len(points) == 1

    async def test_unlabeled_points_from_older_versions_are_adopted(self, env: Env) -> None:
        book = await _book()
        entry = await _entry(book, uid=0, content="猫的习性")
        assert await vectors.sync_pending() == 1
        # 旧版本写进去的点没有指纹
        await env.client.delete_payload(
            collection_name=vectors.COLLECTION,
            keys=[vectors.FINGERPRINT_KEY],
            points=[entry.id],
        )

        vectors._ready_signature = None  # noqa: SLF001 - 模拟升级后重启
        assert await vectors.ensure_collection(verify_model=True) is False, "旧点按当前模型认领，不整库重算"
        points = await env.client.retrieve(vectors.COLLECTION, ids=[entry.id], with_payload=True)
        assert points[0].payload[vectors.FINGERPRINT_KEY] == vectors.embedding_fingerprint()
        await entry.refresh_from_db()
        assert entry.vector_hash != ""
