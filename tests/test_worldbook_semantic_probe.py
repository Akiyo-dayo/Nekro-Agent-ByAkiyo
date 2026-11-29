"""世界书阈值校准：低分探针、接口校验、建议门槛与失败文案

校准要回答的是「这个嵌入模型对这本书到底打多少分」，所以检索不能先按书的门槛筛：
门槛设到 0.9 时，一句无关闲聊照样要拿到它那 0.5 左右的分数。接口侧另外钉住四种拒绝
（没有参与条目、闲聊全是空白、看不到的书、嵌入出错）与三种建议门槛的算法。
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any, AsyncIterator

import pytest
from qdrant_client import AsyncQdrantClient
from qdrant_client import models as qdrant_models
from tortoise import Tortoise

from nekro_agent.models.db_adapter_instance import DBAdapterInstance
from nekro_agent.models.db_preset import GLOBAL_PRESET_OWNER, DBPreset
from nekro_agent.models.db_user import DBUser
from nekro_agent.models.db_wb_book import DBWbBook
from nekro_agent.models.db_wb_entry import DBWbEntry
from nekro_agent.routers import worldbook as worldbook_router
from nekro_agent.routers.worldbook import _gap_too_narrow, _suggest_threshold, probe_semantic_threshold
from nekro_agent.schemas.errors import NotFoundError, SemanticProbeUnavailableError, ValidationError
from nekro_agent.schemas.tenant import TenantRole
from nekro_agent.schemas.worldbook import SemanticProbeRequest
from nekro_agent.services.memory import embedding_service as embedding_service_module
from nekro_agent.services.user.role import Role
from nekro_agent.services.worldbook import vectors

ADAPTER = "onebot_v11"
INSTANCE = "probe-a"
FOREIGN_INSTANCE = "probe-b"
TENANT_ID = 91
DIMENSION = 4
# 主题字 → 维度：同一维度的两句话几乎一样，不同维度只有底噪那一点相似度。
TOPIC_DIMENSIONS = {"猫": 0, "狗": 1, "塔": 2}


def _fake_vector(text: str) -> list[float]:
    values = [0.01] * DIMENSION
    for word, index in TOPIC_DIMENSIONS.items():
        if word in text:
            values[index] += 1.0
    norm = math.sqrt(sum(value * value for value in values))
    return [value / norm for value in values]


@dataclass
class ProbeEnv:
    client: AsyncQdrantClient
    book: DBWbBook
    empty_book: DBWbBook
    foreign_book: DBWbBook
    entries: dict[str, DBWbEntry] = field(default_factory=dict)
    embed_calls: list[str] = field(default_factory=list)


def _tenant_user() -> DBUser:
    return DBUser(
        id=7,
        username="probe-tenant",
        password="",
        adapter_key="webui",
        platform_userid="0",
        perm_level=Role.Admin,
        tenant_id=TENANT_ID,
        tenant_role=TenantRole.TENANT_ADMIN.value,
    )


async def _book(name: str, *, instance_key: str = INSTANCE, vector_threshold: float = 0.9) -> DBWbBook:
    return await DBWbBook.create(
        name=name,
        description="",
        scope_kind="domain",
        adapter_key=ADAPTER,
        instance_key=instance_key,
        preset_id=0,
        enabled=True,
        scan_depth=4,
        budget_tokens=0,
        inject_mode="push",
        active_scene="both",
        vector_threshold=vector_threshold,
    )


async def _entry(
    book: DBWbBook,
    *,
    uid: int,
    content: str,
    comment: str = "",
    constant: bool = False,
    vectorized: bool = False,
    vector_hash: str = "",
) -> DBWbEntry:
    return await DBWbEntry.create(
        book=book,
        uid=uid,
        comment=comment,
        keys=[],
        secondary_keys=[],
        selective_logic="and_any",
        use_regex=False,
        constant=constant,
        content=content,
        order=100,
        position="before_history",
        depth=4,
        enabled=True,
        status="active",
        trusted=False,
        vectorized=vectorized,
        vector_hash=vector_hash,
        ext={},
    )


async def _seed(env: ProbeEnv, rows: list[tuple[DBWbEntry, list[float]]]) -> None:
    """把条目标成已同步并往内存 Qdrant 里放点；校准只看 `vector_hash` 非空的候选"""
    await vectors.ensure_collection(DIMENSION)
    points: list[qdrant_models.PointStruct] = []
    for entry, vector in rows:
        entry.vectorized = True
        entry.vector_hash = "synced"
        await entry.save(update_fields=["vectorized", "vector_hash"])
        points.append(
            qdrant_models.PointStruct(
                id=int(entry.id),
                vector=vector,
                payload={
                    "entry_id": int(entry.id),
                    "book_id": int(entry.book_id),
                    "content_hash": "x",
                    "payload_schema": vectors.PAYLOAD_SCHEMA,
                },
            ),
        )
    if points:
        await env.client.upsert(collection_name=vectors.COLLECTION, points=points)


@pytest.fixture
async def probe_env(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[ProbeEnv]:
    vectors._ready_signature = None  # noqa: SLF001
    vectors._query_cache.clear()  # noqa: SLF001
    monkeypatch.setattr(vectors, "get_memory_embedding_dimension", lambda: DIMENSION)
    monkeypatch.setattr(vectors, "get_memory_embedding_model_group", lambda: "test-group")
    calls: list[str] = []

    async def fake_embed(text: str, **_kwargs: Any) -> list[float]:
        calls.append(text)
        return _fake_vector(text)

    async def fake_batch(texts: list[str], **_kwargs: Any) -> list[list[float] | None]:
        calls.extend(texts)
        return [_fake_vector(text) for text in texts]

    monkeypatch.setattr(embedding_service_module, "embed_text", fake_embed)
    monkeypatch.setattr(embedding_service_module, "embed_batch", fake_batch)

    client = AsyncQdrantClient(location=":memory:")

    async def fake_get_client() -> AsyncQdrantClient:
        return client

    monkeypatch.setattr(vectors, "get_qdrant_client", fake_get_client)

    await Tortoise.init(db_url="sqlite://:memory:", modules={"models": ["nekro_agent.models"]})
    await Tortoise.generate_schemas()
    try:
        await DBAdapterInstance.create(
            adapter_key=ADAPTER,
            instance_key=INSTANCE,
            display_name="校准实例",
            tenant_id=TENANT_ID,
            provider_account_id="bot-probe-a",
        )
        await DBAdapterInstance.create(
            adapter_key=ADAPTER,
            instance_key=FOREIGN_INSTANCE,
            display_name="别人的实例",
            tenant_id=TENANT_ID + 1,
            provider_account_id="bot-probe-b",
        )
        book = await _book("校准书")
        empty_book = await _book("没有参与条目")
        foreign_book = await _book("别人的书", instance_key=FOREIGN_INSTANCE)
        env = ProbeEnv(client=client, book=book, empty_book=empty_book, foreign_book=foreign_book, embed_calls=calls)
        env.entries["cat"] = await _entry(book, uid=0, content="猫的习性", comment="猫条")
        env.entries["dog"] = await _entry(book, uid=1, content="狗的习性", comment="狗条")
        # 参与语义但还没生成向量：算 pending，不参与检索
        env.entries["pending"] = await _entry(book, uid=2, content="塔的习性", comment="塔条", vectorized=True)
        env.entries["constant"] = await _entry(empty_book, uid=0, content="常驻设定", comment="常驻", constant=True)
        await _seed(
            env,
            [
                (env.entries["cat"], _fake_vector("猫的习性")),
                (env.entries["dog"], _fake_vector("狗的习性")),
            ],
        )
        yield env
    finally:
        await client.close()
        await Tortoise.close_connections()
        vectors._ready_signature = None  # noqa: SLF001
        vectors._query_cache.clear()  # noqa: SLF001


class TestProbeScores:
    async def test_scores_below_book_threshold_are_returned_but_lookup_still_filters(
        self,
        probe_env: ProbeEnv,
    ) -> None:
        entries = [probe_env.entries["cat"], probe_env.entries["dog"]]

        probes = await vectors.probe_scores(probe_env.book, entries, ["今天天气"], top_k=3, requester=None)

        assert len(probes) == 1
        assert probes[0], "门槛 0.9 时无关闲聊也要拿到低于门槛的分数"
        assert all(score < probe_env.book.vector_threshold for _entry_id, score in probes[0])
        # 回归：公开的查询路径仍按书的门槛过滤，同一句话一条都不命中
        assert await vectors.lookup_hits([probe_env.book], entries, "今天天气", limit=3, requester=None) == []


@pytest.mark.parametrize(
    ("off_max", "on_min", "has_on_topic", "expected"),
    [
        (0.481, None, False, 0.51),  # 没有相关问法：闲聊最高分 + 0.02，向上取两位
        (0.53, None, False, 0.55),  # 正好落在两位小数上：浮点误差不能把它多抬成 0.56
        (0.40, 0.71, True, 0.56),  # 分得开：取中点
        (0.70, 0.60, True, 0.72),  # 分不开：仍抬到闲聊最高分之上
        (0.10, None, False, 0.30),  # 夹到下限
        (0.99, None, False, 0.95),  # 夹到上限
    ],
)
def test_suggest_threshold_algorithms(
    off_max: float,
    on_min: float | None,
    has_on_topic: bool,
    expected: float,
) -> None:
    assert _suggest_threshold(off_max, on_min, has_on_topic=has_on_topic) == pytest.approx(expected)


@pytest.mark.parametrize(
    ("off_max", "on_min", "expected"),
    [
        # 间隙不到一两档：中点向上取两位会越过相关问法的地板，退到地板向下取两位
        (0.545, 0.55, 0.55),
        (0.501, 0.515, 0.51),
    ],
)
def test_separable_suggestion_never_exceeds_weakest_on_topic_line(
    off_max: float,
    on_min: float,
    expected: float,
) -> None:
    suggested = _suggest_threshold(off_max, on_min, has_on_topic=True)
    assert suggested == pytest.approx(expected)
    # 命中判据是「分数不低于门槛」：闲聊挡在门槛下，最弱的相关问法仍能命中
    assert suggested is not None and off_max < suggested <= on_min
    assert _gap_too_narrow(off_max, on_min, suggested) is False


@pytest.mark.parametrize(
    ("off_max", "on_min"),
    [
        (0.50, 0.505),  # 两档之间放不下一个两位小数的门槛
        (0.20, 0.28),  # 分数整体偏低的嵌入模型：中点被 0.30 的下限抬过了相关问法的地板
    ],
)
def test_gap_too_narrow_is_flagged_when_no_threshold_fits(off_max: float, on_min: float) -> None:
    suggested = _suggest_threshold(off_max, on_min, has_on_topic=True)
    assert suggested is not None
    assert suggested > on_min, "放不进间隙时照旧给挡住闲聊的值"
    assert _gap_too_narrow(off_max, on_min, suggested) is True


def test_gap_too_narrow_only_applies_when_separable() -> None:
    assert _gap_too_narrow(0.70, 0.60, 0.72) is False, "分不开另有 separable=False 的提示"
    assert _gap_too_narrow(0.48, None, 0.50) is False
    assert _gap_too_narrow(0.40, 0.71, 0.56) is False


class TestSemanticProbeApi:
    async def test_returns_below_threshold_scores_and_pending_count(self, probe_env: ProbeEnv) -> None:
        response = await probe_semantic_threshold(
            probe_env.book.id,
            SemanticProbeRequest(off_topic=[" 今天天气 ", "   "], on_topic=["猫"]),
            _current_user=_tenant_user(),
        )

        assert len(response.off_topic) == 1, "空串丢掉"
        assert response.off_topic[0].text == "今天天气", "每句先去首尾空白"
        off_row = response.off_topic[0]
        assert off_row.best is not None and off_row.best < probe_env.book.vector_threshold
        assert off_row.top and all(hit.score < probe_env.book.vector_threshold for hit in off_row.top)

        on_row = response.on_topic[0]
        assert on_row.best is not None and on_row.best > off_row.best
        assert on_row.top[0].entry_id == probe_env.entries["cat"].id
        assert on_row.top[0].comment == "猫条", "标题与触发测试同源"

        assert response.off_topic_max == pytest.approx(off_row.best)
        assert response.on_topic_min == pytest.approx(on_row.best)
        assert response.separable is True
        assert response.suggested_threshold == pytest.approx(
            _suggest_threshold(response.off_topic_max, response.on_topic_min, has_on_topic=True),
        )
        assert response.current_threshold == pytest.approx(0.9)
        assert response.participating == 3
        assert response.pending == 1

    async def test_book_without_participating_entries_is_400(self, probe_env: ProbeEnv) -> None:
        with pytest.raises(ValidationError) as exc:
            await probe_semantic_threshold(
                probe_env.empty_book.id,
                SemanticProbeRequest(off_topic=["今天天气"]),
                _current_user=_tenant_user(),
            )
        assert exc.value.http_status == 400
        assert "没有参与语义触发的条目" in str(exc.value)

    async def test_all_blank_off_topic_is_400(self, probe_env: ProbeEnv) -> None:
        with pytest.raises(ValidationError) as exc:
            await probe_semantic_threshold(
                probe_env.book.id,
                SemanticProbeRequest(off_topic=["  ", "\t"]),
                _current_user=_tenant_user(),
            )
        assert exc.value.http_status == 400
        assert "至少给一句无关的闲聊" in str(exc.value)

    async def test_invisible_book_is_404(self, probe_env: ProbeEnv) -> None:
        with pytest.raises(NotFoundError):
            await probe_semantic_threshold(
                probe_env.foreign_book.id,
                SemanticProbeRequest(off_topic=["今天天气"]),
                _current_user=_tenant_user(),
            )

    async def test_embedding_failure_is_409_without_upstream_detail(
        self,
        probe_env: ProbeEnv,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        secret = "上游地址 http://secret.internal/v1 不可用"

        async def failing_embed(_text: str, **_kwargs: Any) -> list[float]:
            raise RuntimeError(secret)

        monkeypatch.setattr(embedding_service_module, "embed_text", failing_embed)
        vectors._query_cache.clear()  # noqa: SLF001

        with pytest.raises(SemanticProbeUnavailableError) as exc:
            await probe_semantic_threshold(
                probe_env.book.id,
                SemanticProbeRequest(off_topic=["今天天气"]),
                _current_user=_tenant_user(),
            )

        assert exc.value.http_status == 409
        assert secret not in str(exc.value)
        assert "嵌入模型或向量库暂时不可用" in str(exc.value)


async def _platform_book(env: ProbeEnv) -> DBWbBook:
    """平台方给全局人设建的书：归属实例对为空，对租户只读可见"""
    preset = await DBPreset.create(
        name="全局人设",
        title="全局人设",
        avatar="",
        content="人设正文",
        description="",
        tags="",
        author="platform",
        owner_instance_key=GLOBAL_PRESET_OWNER,
    )
    book = await DBWbBook.create(
        name="平台方的人设书",
        description="",
        scope_kind="preset",
        adapter_key="",
        instance_key="",
        preset_id=preset.id,
        enabled=True,
        scan_depth=4,
        budget_tokens=0,
        inject_mode="push",
        active_scene="both",
        vector_threshold=0.9,
    )
    entry = await _entry(book, uid=0, content="猫的习性", comment="平台猫条")
    await _seed(env, [(entry, _fake_vector("猫的习性"))])
    return book


class TestPlatformBookProbeByTenant:
    @pytest.fixture(autouse=True)
    def _reset_rate(self) -> None:
        worldbook_router._probe_timestamps.clear()  # noqa: SLF001

    async def test_usage_is_attributed_to_the_tenant_instance(
        self,
        probe_env: ProbeEnv,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        book = await _platform_book(probe_env)
        requesters: list[Any] = []

        async def recording_embed(text: str, **kwargs: Any) -> list[float]:
            requesters.append(kwargs.get("requester"))
            return _fake_vector(text)

        monkeypatch.setattr(embedding_service_module, "embed_text", recording_embed)
        vectors._query_cache.clear()  # noqa: SLF001

        response = await probe_semantic_threshold(
            book.id,
            SemanticProbeRequest(off_topic=["今天天气", "晚饭吃什么"], on_topic=["猫"]),
            _current_user=_tenant_user(),
        )

        assert response.participating == 1
        # 用量流水按 requester 记账：租户点的校准记在他自己的实例上，不落进平台方名下
        assert requesters == [(ADAPTER, INSTANCE)] * 3

    async def test_platform_admin_on_platform_book_stays_unattributed(
        self,
        probe_env: ProbeEnv,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        book = await _platform_book(probe_env)
        requesters: list[Any] = []

        async def recording_embed(text: str, **kwargs: Any) -> list[float]:
            requesters.append(kwargs.get("requester"))
            return _fake_vector(text)

        monkeypatch.setattr(embedding_service_module, "embed_text", recording_embed)
        vectors._query_cache.clear()  # noqa: SLF001
        platform_user = DBUser(
            id=1,
            username="platform",
            password="",
            adapter_key="webui",
            platform_userid="0",
            perm_level=Role.Super,
        )

        await probe_semantic_threshold(
            book.id,
            SemanticProbeRequest(off_topic=["今天天气"]),
            _current_user=platform_user,
        )

        assert requesters == [None]

    async def test_tenant_probes_on_platform_book_are_rate_limited(self, probe_env: ProbeEnv) -> None:
        book = await _platform_book(probe_env)
        for _ in range(worldbook_router._PROBE_PLATFORM_BOOK_PER_MINUTE):  # noqa: SLF001
            await probe_semantic_threshold(
                book.id,
                SemanticProbeRequest(off_topic=["今天天气"]),
                _current_user=_tenant_user(),
            )

        with pytest.raises(ValidationError) as exc:
            await probe_semantic_threshold(
                book.id,
                SemanticProbeRequest(off_topic=["今天天气"]),
                _current_user=_tenant_user(),
            )
        assert exc.value.http_status == 400
        assert "校准太频繁" in str(exc.value)

        # 租户自己的书不受这条限制：用量本来就记在他的实例上
        await probe_semantic_threshold(
            probe_env.book.id,
            SemanticProbeRequest(off_topic=["今天天气"]),
            _current_user=_tenant_user(),
        )
