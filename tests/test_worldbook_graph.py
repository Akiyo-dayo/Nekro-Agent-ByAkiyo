"""世界书图谱：`GET /worldbook/graph` 与单条读接口

## 钉什么

- 结构：节点 ID 不重复、每条边两端都在节点里、计数与实际一致；书、条目与人设 / 频道 /
  人三种绑定对象都有；域书不建绑定节点；同一人设被两本书绑定只建一个节点。
- 作用域：租户只看到自己实例的书，外加平台方给全局人设建、人设对它可见的只读书；别的
  实例的书与条目看不到；带别人实例的 `book_id` 是 404；平台方不带实例看全部。
- 注入统计：最近提示词明细里的 `worldbook` / `worldbook_dropped` / `worldbook_lookup`
  分别数成 injected / dropped / lookups；别的实例的明细不计入；`rounds_scanned` 对。
- 截断与排序：条目多于 `limit` 时取注入最多的、常驻优先；被截掉的条目没有悬空的边。
- `include_inactive`、`q`、`book_id` 三个筛选。
- 关键词引用：纯文本关键词、大小写不敏感、自己不引用自己、正则与单字关键词不出边；
  限时改成 0 时接口照常返回并标 `references_truncated`。
- `GET /worldbook/entries/{id}`：可读返回、别人实例 404、只读开放的平台方书能读。
- 语义相近：只连进图的、有向量的条目；一对只一条边、端点按 id 升序；门槛取两本书各自
  `vector_threshold` 与全局最低分的较大者；少于 2 条有向量的条目不查向量库；向量库连不上
  与超时都标 `neighbors_unavailable`（超时还要记一次限频日志）；超过条数上限按分数截断。

## 数据

内存 SQLite 上的真表；租户、实例、人设、账号、书名与条目文案都是现编的。
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, AsyncIterator, Optional

import httpx
import pytest
from qdrant_client import AsyncQdrantClient
from qdrant_client import models as qdrant_models
from qdrant_client.http.exceptions import UnexpectedResponse
from tortoise import Tortoise

from nekro_agent.models.db_adapter_instance import DBAdapterInstance
from nekro_agent.models.db_chat_channel import DBChatChannel
from nekro_agent.models.db_mem_prompt_round import DBMemPromptRound
from nekro_agent.models.db_preset import DBPreset
from nekro_agent.models.db_tenant import DBTenant
from nekro_agent.models.db_user import DBUser
from nekro_agent.models.db_wb_book import DBWbBook
from nekro_agent.models.db_wb_entry import DBWbEntry
from nekro_agent.routers import worldbook as worldbook_router
from nekro_agent.routers.worldbook import get_entry, get_worldbook_graph
from nekro_agent.schemas.errors import NeighborMinScoreRangeError, NotFoundError, ValidationError
from nekro_agent.schemas.tenant import TenantRole
from nekro_agent.schemas.worldbook import EntryItem, WorldbookGraphResponse
from nekro_agent.services.memory import embedding_service as embedding_service_module
from nekro_agent.services.user.role import Role
from nekro_agent.services.worldbook import graph_view as graph_service
from nekro_agent.services.worldbook import vectors

ADAPTER = "onebot_v11"
INSTANCE_OWN = "inst-atlas-alpha"
INSTANCE_FOREIGN = "inst-atlas-beta"
TENANT_OWN = 61
TENANT_FOREIGN = 72
CHAT_OWN = f"{ADAPTER}-{INSTANCE_OWN}-group_alpha"
CHAT_FOREIGN = f"{ADAPTER}-{INSTANCE_FOREIGN}-group_beta"
PRESET_SHARED = 17
ACCOUNT_OWN = "account-alpha"
T0 = datetime(2026, 2, 1, tzinfo=timezone.utc)


@dataclass
class NeighborEnv:
    """语义近邻用例的内存 Qdrant；`queries` 记下它被请求了几次"""

    client: AsyncQdrantClient
    queries: list[Any] = field(default_factory=list)

# 语义近邻用的假向量：主题字 → 维度，余弦相似度可预测
DIMENSION = 8
TOPIC_DIMENSIONS = {
    "雪": 0,
    "冰": 0,
    "狼": 1,
    "犬": 1,
    "火": 2,
    "海": 3,
    "剑": 4,
    "盾": 5,
    "雨": 6,
    "晴": 7,
}


def fake_vector(text: str) -> list[float]:
    values = [0.01] * DIMENSION
    for word, index in TOPIC_DIMENSIONS.items():
        if word in text:
            values[index] += 1.0
    norm = math.sqrt(sum(value * value for value in values))
    return [value / norm for value in values]


def make_user(tenant_id: Optional[int]) -> DBUser:
    role = TenantRole.TENANT_ADMIN if tenant_id is not None else TenantRole.PLATFORM_OWNER
    return DBUser(
        username=f"operator-{tenant_id}",
        password="",
        adapter_key="webui",
        platform_userid="0",
        perm_level=Role.Admin if tenant_id is not None else Role.Super,
        login_time=datetime.now(timezone.utc),
        tenant_id=tenant_id,
        tenant_role=role.value,
    )


async def make_book(
    name: str,
    *,
    scope_kind: str = "domain",
    adapter_key: str = ADAPTER,
    instance_key: str = INSTANCE_OWN,
    preset_id: int = 0,
    chat_key: str = "",
    person_account: str = "",
    enabled: bool = True,
) -> DBWbBook:
    return await DBWbBook.create(
        name=name,
        description="",
        scope_kind=scope_kind,
        adapter_key=adapter_key,
        instance_key=instance_key,
        preset_id=preset_id,
        chat_key=chat_key,
        person_account=person_account,
        enabled=enabled,
    )


async def make_entry(
    book: DBWbBook,
    *,
    uid: int,
    comment: str = "",
    keys: Optional[list[str]] = None,
    content: str = "",
    constant: bool = False,
    use_regex: bool = False,
    enabled: bool = True,
    status: str = "active",
    order: int = 100,
) -> DBWbEntry:
    return await DBWbEntry.create(
        book_id=book.id,
        uid=uid,
        comment=comment,
        keys=keys or [],
        secondary_keys=[],
        selective_logic="and_any",
        use_regex=use_regex,
        constant=constant,
        content=content,
        order=order,
        position="before_history",
        depth=4,
        enabled=enabled,
        status=status,
        trusted=False,
    )


def make_round(
    round_id: str,
    items: list[dict[str, Any]],
    *,
    instance_key: str = INSTANCE_OWN,
    chat_key: str = CHAT_OWN,
) -> DBMemPromptRound:
    return DBMemPromptRound(
        round_id=round_id,
        chat_key=chat_key,
        adapter_key=ADAPTER,
        instance_key=instance_key,
        worldbook_items=items,
        started_at=T0,
        finished_at=T0,
    )


async def graph_of(user: DBUser, **params: Any) -> WorldbookGraphResponse:
    args: dict[str, Any] = {
        "instance_key": "",
        "adapter_key": "",
        "book_id": None,
        "q": "",
        "include_inactive": False,
        "limit": 240,
    }
    args.update(params)
    return await get_worldbook_graph(**args, _current_user=user)


@pytest.fixture(autouse=True)
def _no_real_qdrant(monkeypatch: pytest.MonkeyPatch) -> None:
    """默认让向量库「连不上」：既有用例不碰 Qdrant，语义近邻部分单独注入内存客户端"""

    async def _unavailable() -> None:
        return None

    monkeypatch.setattr(graph_service, "get_qdrant_client", _unavailable)


@pytest.fixture
async def neighbor_env(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[NeighborEnv]:
    """内存 Qdrant + 确定性嵌入：语义近邻用例共用

    图谱这边不生成向量（不改同步范围），用例直接在集合里放点，`vector_hash` 由造数据时写。
    """
    monkeypatch.setattr(vectors, "get_memory_embedding_dimension", lambda: DIMENSION)
    monkeypatch.setattr(vectors, "get_memory_embedding_model_group", lambda: "test-group")
    client = AsyncQdrantClient(location=":memory:")

    async def fake_batch(texts: list[str], **_kwargs: Any) -> list[list[float] | None]:
        return [fake_vector(text) for text in texts]

    async def fake_embed(text: str, **_kwargs: Any) -> list[float]:
        return fake_vector(text)

    monkeypatch.setattr(embedding_service_module, "embed_batch", fake_batch)
    monkeypatch.setattr(embedding_service_module, "embed_text", fake_embed)

    async def fake_get_client() -> AsyncQdrantClient:
        return client

    # 图谱与向量模块各自拿客户端：用例里两处都指向同一个内存实例
    monkeypatch.setattr(graph_service, "get_qdrant_client", fake_get_client)
    monkeypatch.setattr(vectors, "get_qdrant_client", fake_get_client)
    monkeypatch.setattr(vectors, "_ready_signature", None)
    queries: list[Any] = []
    original = client.query_batch_points

    async def counting(**kwargs: Any) -> Any:
        queries.append(kwargs)
        return await original(**kwargs)

    monkeypatch.setattr(client, "query_batch_points", counting)
    try:
        yield NeighborEnv(client=client, queries=queries)
    finally:
        await client.close()


async def seed_vectors(env: NeighborEnv, entries: list[tuple[DBWbEntry, str]]) -> None:
    """给这些条目写 `vector_hash` 并按它们的正文主题放进向量集合"""
    await seed_raw_vectors(env, [(entry, fake_vector(text)) for entry, text in entries])


async def seed_raw_vectors(env: NeighborEnv, entries: list[tuple[DBWbEntry, list[float]]]) -> None:
    """同上，但向量直接给：用例要精确控制相似度时用这一版"""
    await vectors.ensure_collection(DIMENSION)
    points: list[qdrant_models.PointStruct] = []
    for entry, vector in entries:
        entry.vector_hash = "synced"
        await entry.save(update_fields=["vector_hash"])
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


def tie_vector(fraction: float) -> list[float]:
    """与 `[1, 0, …]` 的余弦相似度等于 `fraction` 的向量（放在第 2 个维度上）"""
    other = math.sqrt(max(0.0, 1.0 - fraction * fraction))
    return [fraction, other, *([0.0] * (DIMENSION - 2))]


def angled_vector(score: float, axis: int) -> list[float]:
    """与 `[1, 0, …]` 的余弦相似度正好等于 `score`，方向落在第 `axis` 维上

    axis 不同的两条彼此几乎不相似：用例可以同时摆两条「与锚点够近、彼此不够近」的条目。
    """
    vector = [0.0] * DIMENSION
    vector[0] = score
    vector[axis] = math.sqrt(max(0.0, 1.0 - score * score))
    return vector


def neighbor_pairs(graph: WorldbookGraphResponse) -> list[tuple[str, str]]:
    """语义相近边的端点对（按边 id 里的 a、b 拼回来，便于直接比对）"""
    pairs: list[tuple[str, str]] = []
    for edge in graph.edges:
        if edge.edge_type != "semantic_neighbor":
            continue
        pairs.append((edge.source, edge.target))
    return pairs


def nodes_of(graph: WorldbookGraphResponse, kind: str) -> dict[str, Any]:
    return {node.id: node for node in graph.nodes if node.memory_type == kind}


def edges_of(graph: WorldbookGraphResponse, kind: str) -> list[tuple[str, str]]:
    return sorted((edge.source, edge.target) for edge in graph.edges if edge.edge_type == kind)


def assert_graph_consistent(graph: WorldbookGraphResponse) -> None:
    assert graph.node_count == len(graph.nodes)
    assert graph.edge_count == len(graph.edges)
    node_ids = [node.id for node in graph.nodes]
    assert len(node_ids) == len(set(node_ids))
    known = set(node_ids)
    for edge in graph.edges:
        assert edge.source in known, edge.id
        assert edge.target in known, edge.id


@pytest.fixture
async def world(monkeypatch: pytest.MonkeyPatch):
    await Tortoise.init(db_url="sqlite://:memory:", modules={"models": ["nekro_agent.models"]})
    await Tortoise.generate_schemas()
    try:
        for tenant_id, name in ((TENANT_OWN, "alpha"), (TENANT_FOREIGN, "beta")):
            await DBTenant.create(id=tenant_id, name=name, display_name=name)
        for instance_key, tenant_id in ((INSTANCE_OWN, TENANT_OWN), (INSTANCE_FOREIGN, TENANT_FOREIGN)):
            await DBAdapterInstance.create(
                adapter_key=ADAPTER,
                instance_key=instance_key,
                display_name=instance_key,
                status="online",
                provider=ADAPTER,
                tenant_id=tenant_id,
                metadata_json="",
            )
        for chat_key, instance_key, name in (
            (CHAT_OWN, INSTANCE_OWN, "本实例频道"),
            (CHAT_FOREIGN, INSTANCE_FOREIGN, "别的实例频道"),
        ):
            await DBChatChannel.create(
                chat_key=chat_key,
                adapter_key=ADAPTER,
                instance_key=instance_key,
                channel_id=chat_key.rsplit("-", 1)[-1],
                channel_name=name,
                channel_type="group",
                data="{}",
            )
        await DBPreset.create(
            id=PRESET_SHARED,
            owner_instance_key="",
            name="shared",
            title="共享人设",
            avatar="",
            content="设定",
            description="",
            tags="",
            author="",
        )
        await DBPreset.create(
            id=PRESET_SHARED + 6,
            owner_instance_key=INSTANCE_OWN,
            name="local",
            title="本实例人设",
            avatar="",
            content="设定",
            description="",
            tags="",
            author="",
        )

        local_book = await make_book("本地设定")
        preset_book_a = await make_book(
            "人设设定一",
            scope_kind="preset",
            preset_id=PRESET_SHARED,
        )
        preset_book_b = await make_book(
            "人设设定二",
            scope_kind="preset",
            preset_id=PRESET_SHARED,
        )
        channel_book = await make_book("频道设定", scope_kind="channel", chat_key=CHAT_OWN)
        person_book = await make_book("个人设定", scope_kind="person", person_account=ACCOUNT_OWN)
        platform_book = await make_book(
            "平台共享设定",
            scope_kind="preset",
            adapter_key="",
            instance_key="",
            preset_id=PRESET_SHARED,
        )
        foreign_book = await make_book(
            "别的实例设定",
            adapter_key=ADAPTER,
            instance_key=INSTANCE_FOREIGN,
        )

        alpha = await make_entry(
            local_book,
            uid=0,
            comment="阿尔法",
            keys=["星尘"],
            content="阿尔法的正文",
            order=300,
        )
        beta = await make_entry(
            local_book,
            uid=1,
            comment="贝塔",
            keys=["月影"],
            content="这里提到了星尘。",
            order=200,
        )
        gamma = await make_entry(
            local_book,
            uid=2,
            comment="伽马",
            keys=["星尘", "月影"],
            content="伽马自己的正文",
            order=100,
        )
        constant = await make_entry(
            local_book,
            uid=3,
            comment="常驻条目",
            keys=[],
            content="常驻正文",
            constant=True,
            order=400,
        )
        disabled = await make_entry(
            local_book,
            uid=4,
            comment="停用条目",
            keys=["停用"],
            content="停用正文",
            enabled=False,
        )
        quarantined = await make_entry(
            local_book,
            uid=5,
            comment="隔离条目",
            keys=["隔离"],
            content="隔离正文",
            status="quarantined",
        )
        regex_entry = await make_entry(
            local_book,
            uid=6,
            comment="正则条目",
            keys=["星.*"],
            content="正则正文",
            use_regex=True,
        )
        short_key = await make_entry(
            local_book,
            uid=7,
            comment="单字条目",
            keys=["星"],
            content="单字正文",
        )
        self_ref = await make_entry(
            local_book,
            uid=8,
            comment="自引用",
            keys=["自身"],
            content="自身重复自身",
        )
        starved = await make_entry(
            local_book,
            uid=9,
            comment="饥饿条目",
            keys=[],
            content="饥饿正文",
            order=500,
        )
        await make_entry(
            preset_book_a,
            uid=0,
            comment="人设条目",
            keys=["人设"],
            content="人设正文",
        )
        platform_entry = await make_entry(
            platform_book,
            uid=0,
            comment="平台条目",
            keys=["平台"],
            content="平台正文",
        )
        foreign_entry = await make_entry(
            foreign_book,
            uid=0,
            comment="外部条目",
            keys=["外部"],
            content="外部正文",
        )

        await make_round(
            "prompt-own-a",
            [
                {"type": "worldbook", "id": alpha.id, "book_id": local_book.id},
                {"type": "worldbook_dropped", "id": alpha.id, "book_id": local_book.id, "reason": "global_tokens"},
                {"type": "worldbook_lookup", "id": alpha.id, "book_id": local_book.id},
                {"type": "worldbook", "id": beta.id, "book_id": local_book.id},
            ],
        ).save()
        await make_round(
            "prompt-own-b",
            [
                {"type": "worldbook", "id": constant.id, "book_id": local_book.id},
                {"type": "worldbook_dropped", "id": quarantined.id, "book_id": local_book.id, "reason": "book_tokens"},
                {"type": "worldbook_dropped", "id": starved.id, "book_id": local_book.id, "reason": "global_tokens"},
            ],
        ).save()
        await make_round(
            "prompt-foreign",
            [
                {"type": "worldbook", "id": alpha.id, "book_id": local_book.id},
                {"type": "worldbook", "id": foreign_entry.id, "book_id": foreign_book.id},
            ],
            instance_key=INSTANCE_FOREIGN,
            chat_key=CHAT_FOREIGN,
        ).save()

        yield {
            "local_book": local_book,
            "preset_book_a": preset_book_a,
            "preset_book_b": preset_book_b,
            "channel_book": channel_book,
            "person_book": person_book,
            "platform_book": platform_book,
            "foreign_book": foreign_book,
            "alpha": alpha,
            "beta": beta,
            "gamma": gamma,
            "constant": constant,
            "disabled": disabled,
            "quarantined": quarantined,
            "regex_entry": regex_entry,
            "short_key": short_key,
            "self_ref": self_ref,
            "starved": starved,
            "platform_entry": platform_entry,
            "foreign_entry": foreign_entry,
        }
    finally:
        await Tortoise.close_connections()


async def test_structure_and_binding_nodes(world: dict[str, Any]) -> None:
    user = make_user(TENANT_OWN)
    graph = await graph_of(user, instance_key=INSTANCE_OWN)

    assert_graph_consistent(graph)
    assert nodes_of(graph, "book")
    assert nodes_of(graph, "entry")
    assert nodes_of(graph, "preset")
    assert nodes_of(graph, "channel")
    assert nodes_of(graph, "person")

    # 域级的书没有绑定对象
    domain_book_id = f"book-{world['local_book'].id}"
    assert not [
        edge for edge in graph.edges if edge.edge_type == "book_binding" and edge.source == domain_book_id
    ]

    # 同一人设被两本书绑定，只建一个节点，book_ids 列出这些书
    preset_nodes = [node for node in graph.nodes if node.id == f"preset-{PRESET_SHARED}"]
    assert len(preset_nodes) == 1
    assert set(preset_nodes[0].metadata["book_ids"]) >= {
        world["preset_book_a"].id,
        world["preset_book_b"].id,
    }

    # 每条 book_entry 两端都在节点里；条目节点数等于 entries_drawn
    entry_ids = {node.id for node in graph.nodes if node.memory_type == "entry"}
    for edge in graph.edges:
        if edge.edge_type == "book_entry":
            assert edge.source.startswith("book-")
            assert edge.target in entry_ids
    assert len(entry_ids) == graph.entries_drawn


async def test_a_person_bound_in_two_instances_lists_both(world: dict[str, Any]) -> None:  # noqa: ARG002
    # 同一本书里绑定的方式不变，再在别的实例的书上绑同一个人：person 节点只建一个，
    # 实例清单要把两本书所在的实例都收进来（平台方全局视图下才看得到两本）
    await make_book(
        "别的实例的个人设定",
        scope_kind="person",
        instance_key=INSTANCE_FOREIGN,
        person_account=ACCOUNT_OWN,
    )

    graph = await graph_of(make_user(None))
    person = nodes_of(graph, "person")[f"person-{ACCOUNT_OWN}"]

    assert person.metadata["instances"] == [
        {"adapter_key": ADAPTER, "instance_key": INSTANCE_OWN},
        {"adapter_key": ADAPTER, "instance_key": INSTANCE_FOREIGN},
    ]


async def test_scope_tenant_and_platform(world: dict[str, Any]) -> None:
    tenant = make_user(TENANT_OWN)
    graph = await graph_of(tenant, instance_key=INSTANCE_OWN)
    book_ids = {node.ref_id for node in graph.nodes if node.memory_type == "book"}
    assert world["local_book"].id in book_ids
    assert world["platform_book"].id in book_ids
    assert world["foreign_book"].id not in book_ids
    entry_ids = {node.ref_id for node in graph.nodes if node.memory_type == "entry"}
    assert world["foreign_entry"].id not in entry_ids

    with pytest.raises(NotFoundError):
        await graph_of(tenant, instance_key=INSTANCE_OWN, book_id=world["foreign_book"].id)
    with pytest.raises(ValidationError):
        await graph_of(tenant)

    platform = make_user(None)
    all_graph = await graph_of(platform)
    all_book_ids = {node.ref_id for node in all_graph.nodes if node.memory_type == "book"}
    assert world["foreign_book"].id in all_book_ids
    assert world["platform_book"].id in all_book_ids
    # 平台方不带实例：明细行也不按实例过滤
    assert all_graph.rounds_scanned == 3


async def test_injection_stats(world: dict[str, Any]) -> None:
    user = make_user(TENANT_OWN)
    graph = await graph_of(user, instance_key=INSTANCE_OWN)
    entries = {node.ref_id: node for node in graph.nodes if node.memory_type == "entry"}

    alpha = entries[world["alpha"].id]
    assert alpha.metadata["injected"] == 1
    assert alpha.metadata["dropped"] == 1
    assert alpha.metadata["lookups"] == 1
    assert alpha.metadata["starved"] is False

    beta = entries[world["beta"].id]
    assert beta.metadata["injected"] == 1
    assert beta.metadata["dropped"] == 0

    assert graph.rounds_scanned == 2
    assert entries[world["constant"].id].metadata["injected"] == 1
    assert entries[world["starved"].id].metadata["starved"] is True
    assert entries[world["starved"].id].metadata["injected"] == 0
    assert graph.entries_total == 10


async def test_limit_ordering_and_no_dangling_edges(world: dict[str, Any]) -> None:
    extra_book = await make_book("大量条目")
    extra_entries = []
    for index in range(60):
        extra_entries.append(
            await make_entry(
                extra_book,
                uid=index,
                comment=f"条目 {index:02d}",
                keys=[],
                content=f"正文 {index}",
                order=index,
            ),
        )
    # 让最后一条成为注入最多的：排序应按注入次数优先，而不是 order
    hot = extra_entries[-1]
    await make_round(
        "prompt-hot",
        [{"type": "worldbook", "id": hot.id, "book_id": extra_book.id}],
    ).save()

    user = make_user(TENANT_OWN)
    graph = await graph_of(user, instance_key=INSTANCE_OWN, book_id=extra_book.id, limit=50)
    assert graph.entries_total == 60
    assert graph.entries_drawn == 50
    assert graph.entries_total > graph.entries_drawn
    entry_nodes = {node.ref_id: node for node in graph.nodes if node.memory_type == "entry"}
    assert hot.id in entry_nodes
    assert len(entry_nodes) == 50
    assert_graph_consistent(graph)


async def test_include_inactive(world: dict[str, Any]) -> None:
    user = make_user(TENANT_OWN)
    graph = await graph_of(user, instance_key=INSTANCE_OWN)
    ids = {node.ref_id for node in graph.nodes if node.memory_type == "entry"}
    assert world["disabled"].id not in ids
    assert world["quarantined"].id not in ids

    graph2 = await graph_of(user, instance_key=INSTANCE_OWN, include_inactive=True)
    entry_nodes = {node.ref_id: node for node in graph2.nodes if node.memory_type == "entry"}
    assert entry_nodes[world["disabled"].id].status == "inactive"
    assert entry_nodes[world["quarantined"].id].status == "quarantined"


async def test_q_and_book_filter(world: dict[str, Any]) -> None:
    user = make_user(TENANT_OWN)
    by_comment = await graph_of(user, instance_key=INSTANCE_OWN, q="阿尔法")
    assert {node.ref_id for node in by_comment.nodes if node.memory_type == "entry"} == {world["alpha"].id}

    by_key = await graph_of(user, instance_key=INSTANCE_OWN, q="月影")
    assert {node.ref_id for node in by_key.nodes if node.memory_type == "entry"} == {
        world["beta"].id,
        world["gamma"].id,
    }

    by_content = await graph_of(user, instance_key=INSTANCE_OWN, q="常驻正文")
    assert {node.ref_id for node in by_content.nodes if node.memory_type == "entry"} == {world["constant"].id}

    one_book = await graph_of(user, instance_key=INSTANCE_OWN, book_id=world["local_book"].id)
    book_ids = {node.ref_id for node in one_book.nodes if node.memory_type == "book"}
    assert book_ids == {world["local_book"].id}


async def test_keyword_references(world: dict[str, Any]) -> None:
    user = make_user(TENANT_OWN)
    graph = await graph_of(user, instance_key=INSTANCE_OWN)
    references = [edge for edge in graph.edges if edge.edge_type == "key_reference"]
    # 贝塔的正文里有「星尘」，指向阿尔法
    assert (f"entry-{world['beta'].id}", f"entry-{world['alpha'].id}") in {
        (edge.source, edge.target) for edge in references
    }
    assert all(edge.metadata["derived"] is True for edge in references)
    # 正则条目、单字关键词、自引用都不出边
    assert not [edge for edge in references if edge.source == f"entry-{world['regex_entry'].id}"]
    assert not [edge for edge in references if edge.source == f"entry-{world['short_key'].id}"]
    assert not [edge for edge in references if edge.source == f"entry-{world['self_ref'].id}"]
    # 同一对只留一条
    pairs = [(edge.source, edge.target) for edge in references]
    assert len(pairs) == len(set(pairs))


async def test_keyword_references_are_case_insensitive_and_timeout(
    world: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    user = make_user(TENANT_OWN)
    book = await make_book("大小写")
    source = await make_entry(book, uid=0, comment="来源", keys=["Solar"], content="正文")
    target = await make_entry(book, uid=1, comment="目标", keys=["其它"], content="这里写了 SOLAR")

    graph = await graph_of(user, instance_key=INSTANCE_OWN, book_id=book.id)
    assert (f"entry-{target.id}", f"entry-{source.id}") in {
        (edge.source, edge.target) for edge in graph.edges if edge.edge_type == "key_reference"
    }

    monkeypatch.setattr(graph_service, "REFERENCE_TIMEOUT_SECONDS", 0)
    timed_out = await graph_of(user, instance_key=INSTANCE_OWN, book_id=book.id)
    assert timed_out.references_truncated is True
    assert timed_out.node_count > 0


class TestSemanticNeighbors:
    """语义相近边：候选、阈值、批量查询、不可用 / 超时、条数截断与可见范围"""

    async def test_close_entries_are_linked_and_unrelated_one_is_not(
        self,
        world: dict[str, Any],
        neighbor_env: NeighborEnv,
    ) -> None:
        book = await make_book("语义组")
        snow_a = await make_entry(book, uid=100, comment="雪原一", content="雪原上的狼群")
        snow_b = await make_entry(book, uid=101, comment="雪原二", content="冰原上的狼群")
        snow_c = await make_entry(book, uid=102, comment="雪原三", content="雪与冰的狼")
        sea = await make_entry(book, uid=103, comment="海边", content="海上的船")
        await seed_vectors(
            neighbor_env,
            [
                (snow_a, "雪原上的狼群"),
                (snow_b, "冰原上的狼群"),
                (snow_c, "雪与冰的狼"),
                (sea, "海上的船"),
                (world["alpha"], "完全无关的甲乙丙"),
                (world["beta"], "完全无关的丁戊己"),
                (world["gamma"], "完全无关的庚辛壬"),
                (world["constant"], "完全无关的常驻"),
                (world["disabled"], "完全无关的停用"),
                (world["quarantined"], "完全无关的隔离"),
                (world["regex_entry"], "完全无关的正则"),
                (world["short_key"], "完全无关的单字"),
                (world["self_ref"], "完全无关的自引用"),
                (world["starved"], "完全无关的饥饿"),
                (world["platform_entry"], "完全无关的平台"),
            ],
        )

        graph = await graph_of(make_user(TENANT_OWN), instance_key=INSTANCE_OWN, book_id=book.id)

        pairs = neighbor_pairs(graph)
        entry_ids = {snow_a.id, snow_b.id, snow_c.id}
        expected = {
            (f"entry-{small}", f"entry-{large}")
            for index, small in enumerate(sorted(entry_ids))
            for large in sorted(entry_ids)[index + 1 :]
        }
        assert set(pairs) == expected
        assert not [pair for pair in pairs if f"entry-{sea.id}" in pair]
        # 每对只有一条，且 id 里 a < b
        assert len(pairs) == len(set(pairs))
        for edge in graph.edges:
            if edge.edge_type != "semantic_neighbor":
                continue
            assert edge.metadata["derived"] is True
            assert edge.weight == edge.strength
            assert edge.label == f"{edge.weight:.2f}"
            small, large = edge.id.removeprefix("entry-similar-").split("-")
            assert int(small) < int(large)

    async def test_threshold_is_the_larger_of_book_threshold_and_min_score(
        self,
        world: dict[str, Any],
        neighbor_env: NeighborEnv,
    ) -> None:
        book = await make_book("阈值组")
        anchor = await make_entry(book, uid=110, comment="锚点", content="锚点")
        below_min = await make_entry(book, uid=111, comment="只到下限以下", content="近但不够")
        at_min = await make_entry(book, uid=112, comment="刚过下限", content="够近")
        await seed_raw_vectors(
            neighbor_env,
            [
                (anchor, [1.0, 0.0, *([0.0] * (DIMENSION - 2))]),
                (below_min, angled_vector(graph_service.NEIGHBOR_MIN_SCORE - 0.08, axis=1)),
                (at_min, angled_vector(graph_service.NEIGHBOR_MIN_SCORE + 0.03, axis=2)),
            ],
        )

        graph = await graph_of(make_user(TENANT_OWN), instance_key=INSTANCE_OWN, book_id=book.id)

        pairs = neighbor_pairs(graph)
        assert (f"entry-{anchor.id}", f"entry-{at_min.id}") in pairs
        assert (f"entry-{anchor.id}", f"entry-{below_min.id}") not in pairs

        # 书自己的阈值更高时按书算：这一对原本够近，抬到 0.95 之后就不出边了
        book.vector_threshold = 0.95
        await book.save(update_fields=["vector_threshold"])
        stricter = await graph_of(make_user(TENANT_OWN), instance_key=INSTANCE_OWN, book_id=book.id)
        assert neighbor_pairs(stricter) == []

    async def test_one_way_top_k_is_not_an_edge(
        self,
        world: dict[str, Any],
        neighbor_env: NeighborEnv,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A 的前 1 是 B，B 的前 1 是 D：A–B 只有单向，不能连；B–D 互为近邻才连"""
        book = await make_book("单向近邻")
        first = await make_entry(book, uid=200, comment="甲", content="甲")
        second = await make_entry(book, uid=201, comment="乙", content="乙")
        third = await make_entry(book, uid=202, comment="丁", content="丁")
        await seed_raw_vectors(
            neighbor_env,
            [
                (first, [1.0, 0.0, *([0.0] * (DIMENSION - 2))]),
                (second, [0.9, math.sqrt(1 - 0.9**2), *([0.0] * (DIMENSION - 2))]),
                (third, [0.8, 0.6, *([0.0] * (DIMENSION - 2))]),
            ],
        )
        monkeypatch.setattr(graph_service, "NEIGHBOR_K", 1)

        graph = await graph_of(make_user(TENANT_OWN), instance_key=INSTANCE_OWN, book_id=book.id)

        # 甲→乙 0.9、甲→丁 0.8；乙→丁约 0.98、乙→甲 0.9、丁→乙约 0.98
        assert neighbor_pairs(graph) == [(f"entry-{second.id}", f"entry-{third.id}")]
        assert not [pair for pair in neighbor_pairs(graph) if f"entry-{first.id}" in pair]

    async def test_min_score_below_book_threshold_still_links(
        self,
        world: dict[str, Any],
        neighbor_env: NeighborEnv,
    ) -> None:
        """界面选的相近门槛不再与书的门槛取较大者：书 0.95，选 0.3 时 0.7 的一对要出现"""
        book = await make_book("门槛覆盖")
        book.vector_threshold = 0.95
        await book.save(update_fields=["vector_threshold"])
        anchor = await make_entry(book, uid=210, comment="锚点", content="锚点")
        near = await make_entry(book, uid=211, comment="七成近", content="七成近")
        await seed_raw_vectors(
            neighbor_env,
            [
                (anchor, [1.0, 0.0, *([0.0] * (DIMENSION - 2))]),
                (near, angled_vector(0.7, axis=1)),
            ],
        )

        default_graph = await graph_of(make_user(TENANT_OWN), instance_key=INSTANCE_OWN, book_id=book.id)
        assert neighbor_pairs(default_graph) == []

        relaxed = await graph_of(
            make_user(TENANT_OWN),
            instance_key=INSTANCE_OWN,
            book_id=book.id,
            neighbor_min_score=0.3,
        )
        assert neighbor_pairs(relaxed) == [(f"entry-{anchor.id}", f"entry-{near.id}")]

    @pytest.mark.parametrize("value", [0.29, 0.96])
    async def test_neighbor_min_score_out_of_range_is_422(
        self,
        world: dict[str, Any],
        value: float,
    ) -> None:
        with pytest.raises(NeighborMinScoreRangeError) as exc:
            await graph_of(make_user(TENANT_OWN), instance_key=INSTANCE_OWN, neighbor_min_score=value)
        assert exc.value.http_status == 422

    async def test_entries_without_vectors_send_no_request_and_under_two_sources_skip_qdrant(
        self,
        world: dict[str, Any],
        neighbor_env: NeighborEnv,
    ) -> None:
        book = await make_book("没有向量")
        only = await make_entry(book, uid=120, comment="唯一", content="雪")
        graph = await graph_of(make_user(TENANT_OWN), instance_key=INSTANCE_OWN, book_id=book.id)
        assert graph.neighbors_unavailable is False
        assert graph.neighbors_truncated is False
        assert neighbor_pairs(graph) == []
        assert neighbor_env.queries == []

        await seed_vectors(neighbor_env, [(only, "雪")])
        single = await graph_of(make_user(TENANT_OWN), instance_key=INSTANCE_OWN, book_id=book.id)
        assert neighbor_pairs(single) == []
        assert neighbor_env.queries == [], "少于两条带向量的条目不碰 Qdrant"

    async def test_missing_source_point_falls_back_to_vector_query(
        self,
        world: dict[str, Any],
        neighbor_env: NeighborEnv,
    ) -> None:
        book = await make_book("缺一个点")
        first = await make_entry(book, uid=134, comment="有向量", content="雪")
        second = await make_entry(book, uid=135, comment="有向量二", content="雪")
        # 第三条只写了 vector_hash，库里没有它的点：按点 ID 查会整批报错。先建好集合：
        # 集合新建时会清空全部条目的 vector_hash，那样就造不出「有哈希没点」的条目了。
        await vectors.ensure_collection(DIMENSION)
        ghost = await make_entry(book, uid=136, comment="没同步", content="雪")
        ghost.vector_hash = "synced"
        await ghost.save(update_fields=["vector_hash"])
        await seed_vectors(neighbor_env, [(first, "雪"), (second, "雪")])

        graph = await graph_of(make_user(TENANT_OWN), instance_key=INSTANCE_OWN, book_id=book.id)

        # 一条坏点不该让另外两条的近邻一起消失
        assert neighbor_pairs(graph) == [(f"entry-{first.id}", f"entry-{second.id}")]
        assert graph.neighbors_unavailable is False
        assert len(neighbor_env.queries) >= 2

    async def test_server_not_found_on_id_query_also_falls_back(
        self,
        world: dict[str, Any],
        neighbor_env: NeighborEnv,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """服务端模式下缺点是 404（UnexpectedResponse），不是本地模式的 ValueError，也要退回"""
        book = await make_book("服务端缺点")
        first = await make_entry(book, uid=137, comment="甲", content="雪")
        second = await make_entry(book, uid=138, comment="乙", content="雪")
        await seed_vectors(neighbor_env, [(first, "雪"), (second, "雪")])

        current = neighbor_env.client.query_batch_points

        async def not_found_for_id_queries(**kwargs: Any) -> Any:
            if any(isinstance(request.query, int) for request in kwargs["requests"]):
                raise UnexpectedResponse(
                    status_code=404,
                    reason_phrase="Not Found",
                    content=b'{"status":{"error":"Not found: No point with id 1 found"}}',
                    headers=httpx.Headers(),
                )
            return await current(**kwargs)

        monkeypatch.setattr(neighbor_env.client, "query_batch_points", not_found_for_id_queries)
        graph = await graph_of(make_user(TENANT_OWN), instance_key=INSTANCE_OWN, book_id=book.id)

        assert neighbor_pairs(graph) == [(f"entry-{first.id}", f"entry-{second.id}")]
        assert graph.neighbors_unavailable is False

    async def test_qdrant_unavailable_and_timeout_flags(
        self,
        world: dict[str, Any],
        neighbor_env: NeighborEnv,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        book = await make_book("不可用")
        first = await make_entry(book, uid=130, comment="甲", content="雪")
        second = await make_entry(book, uid=131, comment="乙", content="雪")
        await seed_vectors(neighbor_env, [(first, "雪"), (second, "雪")])

        async def _unavailable() -> None:
            return None

        monkeypatch.setattr(graph_service, "get_qdrant_client", _unavailable)
        unavailable = await graph_of(make_user(TENANT_OWN), instance_key=INSTANCE_OWN, book_id=book.id)
        assert unavailable.neighbors_unavailable is True
        assert unavailable.neighbors_truncated is False
        # 图其余部分照常：条目节点与「包含」边都在，只是少了语义相近
        assert {node.ref_id for node in unavailable.nodes if node.memory_type == "entry"} >= {
            first.id,
            second.id,
        }
        assert {edge.edge_type for edge in unavailable.edges} >= {"book_entry"}
        assert not [edge for edge in unavailable.edges if edge.edge_type == "semantic_neighbor"]

    async def test_timeout_is_reported_unavailable_and_logged(
        self,
        world: dict[str, Any],
        neighbor_env: NeighborEnv,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        book = await make_book("超时")
        first = await make_entry(book, uid=132, comment="甲", content="雪")
        second = await make_entry(book, uid=133, comment="乙", content="雪")
        await seed_vectors(neighbor_env, [(first, "雪"), (second, "雪")])
        monkeypatch.setattr(graph_service, "NEIGHBOR_TIMEOUT_SECONDS", 0)
        logged: list[BaseException] = []
        monkeypatch.setattr(vectors, "_log_semantic_error", logged.append)

        timed_out = await graph_of(make_user(TENANT_OWN), instance_key=INSTANCE_OWN, book_id=book.id)

        # 超时时一条语义边都没算出来：不能报成「连线太多，只画了一部分」，按不可用报并记日志
        assert timed_out.neighbors_truncated is False
        assert timed_out.neighbors_unavailable is True
        assert not [edge for edge in timed_out.edges if edge.edge_type == "semantic_neighbor"]
        assert len(logged) == 1 and isinstance(logged[0], TimeoutError)
        assert {node.ref_id for node in timed_out.nodes if node.memory_type == "entry"} >= {
            first.id,
            second.id,
        }

    async def test_edges_are_truncated_by_score(
        self,
        world: dict[str, Any],
        neighbor_env: NeighborEnv,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        book = await make_book("边数上限")
        entries = [await make_entry(book, uid=140 + index, comment=f"条目{index}", content="雪") for index in range(4)]
        await seed_vectors(neighbor_env, [(entry, "雪") for entry in entries])
        monkeypatch.setattr(graph_service, "NEIGHBOR_EDGE_LIMIT", 2)

        graph = await graph_of(make_user(TENANT_OWN), instance_key=INSTANCE_OWN, book_id=book.id)

        neighbors = [edge for edge in graph.edges if edge.edge_type == "semantic_neighbor"]
        assert len(neighbors) == 2
        assert graph.neighbors_truncated is True
        scores = [edge.weight for edge in neighbors]
        assert scores == sorted(scores, reverse=True)

    async def test_only_entries_inside_the_graph_are_linked(
        self,
        world: dict[str, Any],
        neighbor_env: NeighborEnv,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        book = await make_book("可见范围")
        # 前两条几乎一样（得分最高），后四条与它们不同：条目上限压到 2 时只画得下两条
        entries = [await make_entry(book, uid=150 + index, comment=f"条目{index}", content="雪", order=index) for index in range(6)]
        await seed_raw_vectors(
            neighbor_env,
            [(entries[0], [1.0, 0.0, *([0.0] * (DIMENSION - 2))])]
            + [(entry, tie_vector(0.06)) for entry in entries[1:]],
        )
        # 条目上限的下限是 50；这里临时压低，只为构造「有条目被 limit 截掉」的图
        monkeypatch.setattr(graph_service, "GRAPH_LIMIT_MIN", 2)

        graph = await graph_of(make_user(TENANT_OWN), instance_key=INSTANCE_OWN, book_id=book.id, limit=2)
        drawn = {node.id for node in graph.nodes if node.memory_type == "entry"}
        assert len(drawn) == 2
        # 两条都在图里、内容一样：它们之间恰好一条边，且端点都在图内
        assert len(neighbor_pairs(graph)) == 1
        for edge in graph.edges:
            if edge.edge_type == "semantic_neighbor":
                assert edge.source in drawn and edge.target in drawn


async def test_get_entry_endpoint_scope(world: dict[str, Any]) -> None:
    tenant = make_user(TENANT_OWN)
    item = await get_entry(world["alpha"].id, _current_user=tenant)
    assert isinstance(item, EntryItem)
    assert item.id == world["alpha"].id
    assert item.book_id == world["local_book"].id

    with pytest.raises(NotFoundError):
        await get_entry(world["foreign_entry"].id, _current_user=tenant)

    # 平台方给全局人设建、对本实例可见的书：租户能只读打开
    platform_item = await get_entry(world["platform_entry"].id, _current_user=tenant)
    assert platform_item.id == world["platform_entry"].id

    with pytest.raises(NotFoundError):
        await get_entry(999999, _current_user=tenant)


def test_graph_route_before_book_route() -> None:
    paths = [getattr(route, "path", "") for route in worldbook_router.router.routes]
    assert paths.index("/worldbook/graph") < paths.index("/worldbook/books/{book_id}")
    assert paths.index("/worldbook/entries/{entry_id}") < paths.index("/worldbook/entries/{entry_id}/action")
