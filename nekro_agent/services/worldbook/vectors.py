"""世界书条目的向量同步与语义检索

条目上标了「参与语义触发」（或它所在的书开了「全部条目参与」）时，除了关键词，还用最近
几条消息的向量去找相似条目。命中的条目与关键词命中同等对待，之后照常走延迟 / 冷却 /
粘性、按用途路由、模板、预算、条数上限与信任级别。

## 只在这一份里判「参与」

「参与」只有 :func:`participates` 一个判据：条目启用、状态正常、不是常驻，并且条目自己
标了 `vectorized` 或书开了 `vector_all`。同步、检索、书详情的计数都调它，避免出现
「同步了却搜不到」或「页面上算参与、检索里不算」的分叉。

## 不接 L2 的查询向量复用

设计稿里「这一轮 L2 已算过同一段查询文本的向量就直接复用」这一版没有接：记忆召回的查询
文本是另一种拼法，而且它在世界书求值之后才算，两边的文本本来就不相同。模块内的短缓存
（见 :func:`_query_vector`）覆盖了同一轮迭代与触发测试反复点的情况。

## 读路径 fail-open

语义触发绝不能让一轮对话失败或明显变慢：整个检索包在 :func:`semantic_hits` 的超时里，
超时或任何异常都按「没有语义命中」处理。只有 :class:`asyncio.CancelledError` 原样抛出。
查询工具的 :func:`lookup_hits` 与它共用同一层包装（:func:`_guard_semantic`），超时与报错
同样按「没有语义命中」处理。

## 向量库与数据库的对账

条目表里的 `vector_hash` 只说明「这段正文算过向量」，点在不在 Qdrant 里要靠集合本身。
集合是新建的（首次部署、维度变了、集合被外部删掉、嵌入模型换了）就说明库里一个点都没
有，此时把全部条目的哈希清空，让看护循环按当前模型从头补；不清的话书详情会显示「已全部
生成」，语义一路却永远查不到东西。点的 payload 里记着生成它的嵌入指纹（模型组与组里的
模型名的摘要），换成同维度的另一个模型时靠它发现旧点不可比。

## 单条失败的退避

嵌入服务对个别条目可能每次都拒（超过输入上限、被内容审核拒）。失败记在条目 `ext` 的
`na_vector_failure` 里（`na_` 开头的键导出时会去掉），按次数指数退避；取待办时没失败过的
条目排在前面，退避中的条目不占名额，否则几十条坏条目堵在队首，后面的条目永远轮不到。
改动条目会清掉这条记录，立刻重试。

只有能说明「上游整体是好的」时才把失败算到条目头上、加次数：同一批里有别的条目算出来了，
或者这条上次失败之后，进程里有过成功的嵌入（同步或查询向量）。一整批都失败、又没有这样的
证据时（Key 失效、模型名配错、上游整体拒绝），按整体故障处理：不加次数，只挪到队尾等一个
基础间隔，并抛出让看护循环退避；故障修好后这些条目最多等一个基础间隔就会补上，不会被
整体故障一轮轮推到一天以后。
"""

from __future__ import annotations

import asyncio
import hashlib
import time
from collections import OrderedDict
from collections.abc import Awaitable, Iterable, Sequence
from typing import Any, TypeVar

from qdrant_client import models as qdrant_models
from tortoise.expressions import Q

from nekro_agent.core.config import config
from nekro_agent.core.logger import get_sub_logger
from nekro_agent.core.vector_db import get_qdrant_client
from nekro_agent.models.db_wb_book import DBWbBook
from nekro_agent.models.db_wb_entry import DBWbEntry
from nekro_agent.services.memory import embedding_service as embedding_service_module
from nekro_agent.services.memory.embedding_service import (
    get_memory_embedding_dimension,
    get_memory_embedding_model_group,
)

from .types import EntryStatus, WindowMessage

logger = get_sub_logger("worldbook.vectors")

COLLECTION = "nekro_worldbook_entries"
PAYLOAD_SCHEMA = 1
# 语义检索的总超时。世界书求值在提示词渲染的同步路径上，一次慢查询会拖慢整轮对话。
SEMANTIC_TIMEOUT_SECONDS = 8.0
# 一次同步最多处理多少条；剩余的留给下一轮（有成果就 2 秒后再跑）。
SYNC_BATCH_LIMIT = 64
# 条目正文参与嵌入的最大长度：超出的部分对语义没有帮助，却会让请求体变大。
EMBED_MAX_CHARS = 8000
# 查询文本的上限：最近几条消息可能都很长，截断后仍能覆盖主题。
QUERY_MAX_CHARS = 2000
# 查询向量缓存：键是（模型组, 文本哈希），最多 256 项、存活 120 秒。
QUERY_CACHE_MAX = 256
QUERY_CACHE_TTL_SECONDS = 120.0
# 看护循环的节奏与失败退避。
WATCHER_INITIAL_DELAY_SECONDS = 30.0
WATCHER_ACTIVE_DELAY_SECONDS = 2.0
WATCHER_IDLE_DELAY_SECONDS = 60.0
WATCHER_BACKOFF_SECONDS = (60.0, 120.0, 300.0)
# 同一种错误 5 分钟内只记一次：检索失败会在每一轮重复，日志不能被它刷满。
ERROR_LOG_INTERVAL_SECONDS = 300.0
LOG_SAMPLE_MAX = 64
# Qdrant 单次删除请求携带的点数，避免一次请求过大。
DELETE_CHUNK_SIZE = 256
# 检索时比书的上限多取的条数，留给过滤掉的陈旧点
SEARCH_OVERFETCH = 16
# 点 payload 里记嵌入指纹的键：换了同维度的另一个模型时靠它发现旧点不可比。
FINGERPRINT_KEY = "embedding_fingerprint"
# 条目 `ext` 里记向量生成失败的键；`na_` 开头，导出酒馆格式时会被去掉。
VECTOR_FAILURE_KEY = "na_vector_failure"
# 单条失败后的重试间隔：第一次 10 分钟，之后每次翻倍，最长一天。
VECTOR_RETRY_BASE_SECONDS = 600.0
VECTOR_RETRY_MAX_SECONDS = 86400.0
# 取待办时每次从库里读多少行（只读 id 与 ext）。
PENDING_SCAN_CHUNK = 500
# 失败日志里最多列出几条条目，够运维定位是哪本书。
FAILURE_LOG_SAMPLE = 5

# 已确认可用的（客户端, 维度, 嵌入指纹）。测试里每个用例换一个内存客户端，用客户端身份区分。
_ready_signature: tuple[int, int, str] | None = None
# 进程级查询向量缓存：值是（写入时刻 monotonic, 向量）。
_query_cache: OrderedDict[tuple[str, str], tuple[float, list[float]]] = OrderedDict()
# 语义检索失败的最近记录：错误键 → 上次记日志的时刻。
_error_log_at: dict[str, float] = {}
# 进程里最近一次有嵌入成功（同步算出至少一条，或查询向量算出来）的墙钟时间；
# 用来区分「条目自己算不出来」与「上游整体不可用」。重启后为 None，按整体故障处理。
_last_embed_success_at: float | None = None


def participates(entry: Any, book: Any) -> bool:
    """这条条目是否参与语义触发（整个模块唯一的「参与」判据）"""
    return (
        bool(getattr(entry, "enabled", False))
        and str(getattr(entry, "status", "")) == EntryStatus.ACTIVE.value
        and not bool(getattr(entry, "constant", False))
        and (bool(getattr(entry, "vectorized", False)) or bool(getattr(book, "vector_all", False)))
    )


def embed_source(content: str) -> str:
    """参与嵌入的正文：去首尾空白、截到上限"""
    return (content or "").strip()[:EMBED_MAX_CHARS]


def content_hash(text: str) -> str:
    """正文哈希（sha256 十六进制）"""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _now() -> float:
    """墙钟时间（秒）；失败记录要跨重启比较，不能用 monotonic"""
    return time.time()


def embedding_fingerprint() -> str:
    """当前嵌入配置的指纹：所用模型组里的模型名，取摘要（维度另由集合本身比）

    只比模型组名不够：平台方可能在同一个模型组里把模型换掉，组名不变。组名与接口地址都
    不算进来：只给模型组改个名、或换个中转站，同一个模型算出来的向量是一样的，算进来会让
    这类操作把全部条目重新付费嵌入一遍。

    模型组不在运行时视图里、或组里没填模型名时返回空串，表示「说不清当前是哪个模型」：
    这时不比指纹、不认领旧点，宁可不重建，也不能因为配置一时没加载全就把整库删掉重算。
    """
    group = str(get_memory_embedding_model_group() or "")
    info = config.MODEL_GROUPS.get(group) if isinstance(config.MODEL_GROUPS, dict) else None
    model = str(getattr(info, "CHAT_MODEL", "") or "").strip()
    if not group or not model:
        return ""
    return content_hash(f"model\n{model}")[:16]


def failure_record(ext: Any) -> dict[str, Any] | None:
    """条目 `ext` 里的向量失败记录；没有或格式不对时为 None"""
    if not isinstance(ext, dict):
        return None
    record = ext.get(VECTOR_FAILURE_KEY)
    if not isinstance(record, dict):
        return None
    try:
        return {
            "count": max(0, int(record.get("count", 0))),
            "retry_at": float(record.get("retry_at", 0.0)),
            "failed_at": float(record.get("failed_at", 0.0)),
            "error": str(record.get("error", "")),
        }
    except (TypeError, ValueError):
        return None


def _note_embed_success() -> None:
    """记下「上游刚算出过向量」：之后再失败的老条目才能算成条目自己的问题"""
    global _last_embed_success_at
    _last_embed_success_at = _now()


def _failed_on_its_own(row: DBWbEntry) -> bool:
    """这条老失败条目上次失败之后，上游是否成功算过别的向量

    是：上游整体是好的，这条又失败了，是条目自己的问题（超长、被拒），该加次数。
    否：说不清（可能一直是整体故障），不能算到条目头上。
    """
    record = failure_record(row.ext)
    if record is None or _last_embed_success_at is None:
        return False
    return record["failed_at"] < _last_embed_success_at


def _retry_delay(count: int) -> float:
    """第 count 次失败之后要等多久再试；count 为 0（整批失败、没法归到条目头上）按第一次算"""
    exponent = min(max(count - 1, 0), 20)  # 2**20 倍早已超过上限，再大只会让浮点溢出
    return min(VECTOR_RETRY_MAX_SECONDS, VECTOR_RETRY_BASE_SECONDS * (2**exponent))


async def _ensure_payload_indexes(client: Any) -> None:
    """为按书过滤建 payload 索引；已存在时的报错直接忽略"""
    try:
        await client.create_payload_index(
            collection_name=COLLECTION,
            field_name="book_id",
            field_schema=qdrant_models.PayloadSchemaType.INTEGER,
        )
    except Exception as error:  # noqa: BLE001 - 索引是优化，失败不影响正确性
        logger.debug(f"世界书 payload index 跳过: field=book_id, error={error}")


def _foreign_fingerprint_filter(fingerprint: str) -> qdrant_models.Filter:
    """payload 里记了指纹、且不是当前这一个的点"""
    return qdrant_models.Filter(
        must_not=[
            qdrant_models.FieldCondition(key=FINGERPRINT_KEY, match=qdrant_models.MatchValue(value=fingerprint)),
            qdrant_models.IsEmptyCondition(is_empty=qdrant_models.PayloadField(key=FINGERPRINT_KEY)),
        ],
    )


def _unlabeled_filter() -> qdrant_models.Filter:
    """payload 里还没有指纹的点（这一版之前写进去的）"""
    return qdrant_models.Filter(
        must=[qdrant_models.IsEmptyCondition(is_empty=qdrant_models.PayloadField(key=FINGERPRINT_KEY))],
    )


async def _adopt_unlabeled_points(client: Any, fingerprint: str) -> None:
    """给旧版本写进去、没有指纹的点补上当前指纹

    旧点是哪个模型算的已经无从得知；按「就是当前模型」认领，与升级前的行为一致。不认领的
    话，只能在升级时把全部条目重算一遍。
    """
    unlabeled = await client.count(collection_name=COLLECTION, count_filter=_unlabeled_filter(), exact=True)
    if not int(unlabeled.count or 0):
        return
    await client.set_payload(
        collection_name=COLLECTION,
        payload={FINGERPRINT_KEY: fingerprint},
        points=qdrant_models.FilterSelector(filter=_unlabeled_filter()),
    )
    logger.info(f"世界书向量点补记嵌入指纹: count={unlabeled.count}")


async def _clear_failure_records() -> int:
    """清掉全部条目的向量失败记录（重建集合时用：换了模型，以前的失败不再说明问题）

    失败的条目一定还没有向量，只扫 `vector_hash == ""` 的那些，不读全表。
    """
    cleared = 0
    last_id = 0
    while True:
        rows = list(
            await DBWbEntry.filter(vector_hash="", id__gt=last_id)
            .order_by("id")
            .limit(PENDING_SCAN_CHUNK)
            .values("id", "ext"),
        )
        if not rows:
            break
        for row in rows:
            ext = row.get("ext")
            if failure_record(ext) is None or not isinstance(ext, dict):
                continue
            remaining = {key: value for key, value in ext.items() if key != VECTOR_FAILURE_KEY}
            cleared += await DBWbEntry.filter(id=int(row["id"])).update(ext=remaining)
        last_id = int(rows[-1]["id"])
    return cleared


async def _reset_entry_vectors(reason: str) -> None:
    """集合要新建了：库里一个点都没有，全部条目都得按当前模型重新生成"""
    await _clear_failure_records()
    reset = await DBWbEntry.exclude(vector_hash="").update(vector_hash="")
    if reset:
        logger.warning(f"世界书向量集合{reason}，已清空 {reset} 条条目的 vector_hash，后台会按当前模型重新生成")


async def ensure_collection(dimension: int | None = None, *, verify_model: bool = False) -> bool:
    """确保向量集合存在且与当前嵌入配置一致，不一致就重建

    以下情况都会新建集合，并把全部条目的 `vector_hash` 清空，让看护循环按当前模型重新
    生成：集合不存在（首次部署、被外部删掉）、维度变了、库里的点来自另一个嵌入模型（指纹
    不同，只在 `verify_model=True` 时比）。不清空的话，这些条目在数据库里标着「已同步」，
    库里却没有点，永远补不回来。返回是否新建 / 重建了集合。

    比指纹要等模型组的运行时视图从数据库建好：启动时这一次调用排在模型组引导之前，读到
    的模型名可能是配置文件里的旧值，拿它去比会误删整库。所以默认不比，由看护循环里的
    :func:`sync_pending`（启动 30 秒后才第一次跑）带 `verify_model=True` 来比。

    客户端不可用（压测模式）时安静返回 False；Qdrant 调用出错则抛出，启动侧与看护循环
    各自决定怎么记日志 / 退避。
    """
    global _ready_signature

    resolved_dimension = dimension or get_memory_embedding_dimension()
    client = await get_qdrant_client()
    if client is None:
        return False

    fingerprint = embedding_fingerprint() if verify_model else ""
    signature = (id(client), resolved_dimension, fingerprint)
    if _ready_signature is not None and _ready_signature[:2] == signature[:2] and not fingerprint:
        # 不比指纹的调用：集合已经按同一客户端、同一维度确认过就够了。
        return False
    if _ready_signature == signature:
        return False

    reason = "不存在"
    collections = await client.get_collections()
    existing_names = [collection.name for collection in collections.collections]
    if COLLECTION in existing_names:
        info = await client.get_collection(COLLECTION)
        try:
            current_size = int(info.config.params.vectors.size)  # type: ignore[union-attr]
        except Exception:  # noqa: BLE001 - 结构不认识时按「维度未知」处理，重建更安全
            current_size = None
        if current_size is not None and current_size != resolved_dimension:
            reason = f"维度不匹配（current={current_size}, expected={resolved_dimension}）"
            logger.warning(
                f"世界书向量集合维度不匹配，删除重建: current={current_size}, expected={resolved_dimension}, "
                f"points={int(info.points_count or 0)}",
            )
            await client.delete_collection(COLLECTION)
        else:
            if not fingerprint:
                # 说不清当前是哪个模型（或这次不比）：只确认集合在、维度对。
                await _ensure_payload_indexes(client)
                _ready_signature = signature
                return False
            foreign = await client.count(
                collection_name=COLLECTION,
                count_filter=_foreign_fingerprint_filter(fingerprint),
                exact=True,
            )
            if int(foreign.count or 0) == 0:
                await _ensure_payload_indexes(client)
                await _adopt_unlabeled_points(client, fingerprint)
                _ready_signature = signature
                return False
            # 换成了同维度的另一个嵌入模型：旧点与新查询向量的分数没有意义，整库重建。
            reason = "里的点来自另一个嵌入模型"
            logger.warning(
                f"世界书向量集合里有 {foreign.count} 个点来自另一个嵌入模型，删除重建",
            )
            await client.delete_collection(COLLECTION)

    await _reset_entry_vectors(reason)
    await client.create_collection(
        collection_name=COLLECTION,
        vectors_config=qdrant_models.VectorParams(
            size=resolved_dimension,
            distance=qdrant_models.Distance.COSINE,
        ),
    )
    await _ensure_payload_indexes(client)
    _ready_signature = signature
    logger.info(f"世界书向量集合 {COLLECTION} 创建成功")
    return True


def _pending_queryset() -> Any:
    """参与、但还没有可用向量的条目（判据与 :func:`participates` 一致）"""
    return DBWbEntry.filter(
        enabled=True,
        status=EntryStatus.ACTIVE.value,
        constant=False,
        vector_hash="",
    ).filter(Q(vectorized=True) | Q(book__vector_all=True))


async def _pending_entries(limit: int) -> list[DBWbEntry]:
    """这一轮要算的待办条目（连书一起取，等会儿要判书级开关）

    没失败过的按 id 排在前面；失败过、退避时间已到的按失败次数少的优先补进剩下的名额；
    还在退避中的不取。只读 `id, ext` 往后扫，攒够了没失败过的就停，避免每轮读全表。
    """
    now = _now()
    fresh: list[int] = []
    due: list[tuple[int, int]] = []
    last_id = 0
    while len(fresh) < limit:
        rows = list(
            await _pending_queryset().filter(id__gt=last_id).order_by("id").limit(PENDING_SCAN_CHUNK).values("id", "ext"),
        )
        if not rows:
            break
        for row in rows:
            entry_id = int(row["id"])
            failure = failure_record(row.get("ext"))
            if failure is None:
                fresh.append(entry_id)
            elif failure["retry_at"] <= now:
                due.append((failure["count"], entry_id))
        last_id = int(rows[-1]["id"])

    chosen = fresh[:limit]
    if len(chosen) < limit:
        due.sort()
        chosen.extend(entry_id for _count, entry_id in due[: limit - len(chosen)])
    if not chosen:
        return []
    order = {entry_id: index for index, entry_id in enumerate(chosen)}
    rows = list(await DBWbEntry.filter(id__in=chosen).select_related("book"))
    rows.sort(key=lambda row: order.get(int(row.id), len(order)))
    return rows


def _point(row: DBWbEntry, vector: list[float], digest: str, fingerprint: str) -> qdrant_models.PointStruct:
    payload: dict[str, Any] = {
        "entry_id": int(row.id),
        "book_id": int(row.book_id),
        "content_hash": digest,
        "payload_schema": PAYLOAD_SCHEMA,
    }
    if fingerprint:
        # 说不清当前模型时不记：留给之后按当前模型认领，不能记一个空指纹让它显得来自「另一个模型」。
        payload[FINGERPRINT_KEY] = fingerprint
    return qdrant_models.PointStruct(id=int(row.id), vector=vector, payload=payload)


async def _write_hash(row: DBWbEntry, digest: str) -> bool:
    """条件写回哈希：正文在这期间被改过就不写，避免把新正文标成已同步

    这条以前失败过的话，顺带把失败记录清掉。
    """
    updated = await DBWbEntry.filter(id=row.id, content=row.content).update(vector_hash=digest)
    if updated and failure_record(row.ext) is not None:
        await _update_failure(row, None)
    return bool(updated)


async def _update_failure(row: DBWbEntry, record: dict[str, Any] | None) -> None:
    """写入（record 为 None 时删除）这条条目 `ext` 里的失败记录

    写之前重新读一次 `ext`：嵌入要花几秒，这期间管理员可能改过条目，用内存里那份旧的
    `ext` 覆盖回去会把他的改动冲掉。正文变了就不写：新正文要按没失败过的待办重新算。
    """
    current = await DBWbEntry.filter(id=row.id, content=row.content).values_list("ext", flat=True)
    if not current:
        return
    ext = dict(current[0]) if isinstance(current[0], dict) else {}
    if record is None:
        if VECTOR_FAILURE_KEY not in ext:
            return
        ext.pop(VECTOR_FAILURE_KEY, None)
    else:
        ext[VECTOR_FAILURE_KEY] = record
    await DBWbEntry.filter(id=row.id, content=row.content).update(ext=ext)


async def _record_failures(rows: Sequence[DBWbEntry], *, escalate: bool) -> None:
    """给这一批嵌入失败的条目记失败、定下次重试时间

    `escalate=False` 用于说不清是不是条目自己的问题的时候（整批失败、又没有上游可用的
    证据）：多半是模型组没配好、Key 失效这类整体故障，不该算到条目头上，只把它们挪到
    队尾（按已有次数退避）、不加次数；配置修好后，没被单独记过次数的条目最多等一个基础
    间隔就会重试。
    """
    now = _now()
    for row in rows:
        previous = failure_record(row.ext)
        count = (previous["count"] if previous else 0) + (1 if escalate else 0)
        await _update_failure(
            row,
            {
                "count": count,
                "retry_at": now + _retry_delay(count),
                "failed_at": now,
                "error": "embed_failed" if escalate else "batch_failed",
            },
        )


async def sync_pending(limit: int = SYNC_BATCH_LIMIT) -> int:
    """为还未同步的参与条目生成向量，返回这一轮成功写回的条数

    正文为空的条目直接把 `vector_hash` 写成空正文的哈希并跳过（它们不需要向量）。
    嵌入失败的条目保持 `vector_hash == ""`，并在 `ext` 里记失败、按次数退避（见模块文档）。
    一整批都失败、或写入向量库失败时抛出，让看护循环整体退避。
    """
    global _ready_signature

    client = await get_qdrant_client()
    if client is None:
        return 0

    await ensure_collection(verify_model=True)
    fingerprint = embedding_fingerprint()
    rows = await _pending_entries(limit)
    if not rows:
        return 0

    synced = 0
    pending: list[tuple[DBWbEntry, str]] = []
    for row in rows:
        text = embed_source(row.content)
        digest = content_hash(text)
        if not text:
            # 空正文没有向量可算，但也要把哈希写掉，否则每一轮都会被当成待办。
            if await _write_hash(row, digest):
                synced += 1
            continue
        pending.append((row, text))

    if not pending:
        return synced

    vectors = await embedding_service_module.embed_batch([text for _row, text in pending])
    points: list[qdrant_models.PointStruct] = []
    prepared: list[tuple[DBWbEntry, str]] = []
    failed: list[DBWbEntry] = []
    # `embed_batch` 按位置返回；长度对不上时缺的那几条按失败算，不能悄悄跳过。
    padded = list(vectors) + [None] * max(0, len(pending) - len(vectors))
    for (row, text), vector in zip(pending, padded, strict=False):
        if vector is None:
            failed.append(row)
            continue
        digest = content_hash(text)
        points.append(_point(row, vector, digest, fingerprint))
        prepared.append((row, digest))

    if points:
        _note_embed_success()
    else:
        # 这一批一条向量都没算出来。上次失败之后上游成功算过别的向量的老条目，是自己的
        # 问题，记次数、拉长退避；其余的说不清（嵌入模型组没配好、Key 失效等整体故障），
        # 不加次数、挪到队尾，并抛出去让看护循环退避，否则每分钟都会把同一批再算一遍，
        # 白白打上游。整体故障持续多久都不会把条目推到一天以后，修好后最多等一个基础间隔。
        own = [row for row in failed if _failed_on_its_own(row)]
        unclear = [row for row in failed if not _failed_on_its_own(row)]
        if own:
            await _record_failures(own, escalate=True)
            _log_entry_failures(own)
        if unclear:
            await _record_failures(unclear, escalate=False)
            raise RuntimeError(f"世界书向量生成全部失败: count={len(pending)}")
        return synced

    try:
        await client.upsert(collection_name=COLLECTION, points=points)
    except Exception as error:
        # 集合可能被外部删掉了：作废进程内的「已就绪」，下一轮重新确认集合（不在就重建、
        # 清哈希）；抛出去让看护循环退避，不在每一轮都把同一批再付费嵌入一次。
        _ready_signature = None
        raise RuntimeError(f"世界书向量写入失败: count={len(points)}, error={error!r}") from error

    for row, digest in prepared:
        if await _write_hash(row, digest):
            synced += 1

    if failed:
        # 同一批里别的条目算出来了，说明上游整体可用：这几条是自己的问题（超长、被拒），
        # 记次数、按次数退避，不让它们每一轮都占着队首。
        await _record_failures(failed, escalate=True)
        _log_entry_failures(failed)
    return synced


def _log_entry_failures(failed: Sequence[DBWbEntry]) -> None:
    """记一条带条目 / 书编号的 WARNING，运维能定位是哪本书的哪几条"""
    sample = ", ".join(f"entry={int(row.id)}/book={int(row.book_id)}" for row in failed[:FAILURE_LOG_SAMPLE])
    logger.warning(
        f"世界书向量生成有 {len(failed)} 条失败，按次数退避后重试（改动条目会立刻重试）: {sample}",
    )


async def delete_entries(entry_ids: Iterable[int]) -> None:
    """删除这些条目对应的向量点；尽力而为，失败只记 WARNING"""
    ids = sorted({int(entry_id) for entry_id in entry_ids})
    if not ids:
        return
    client = await get_qdrant_client()
    if client is None:
        return
    try:
        for start in range(0, len(ids), DELETE_CHUNK_SIZE):
            chunk = ids[start : start + DELETE_CHUNK_SIZE]
            await client.delete(
                collection_name=COLLECTION,
                points_selector=qdrant_models.PointIdsList(points=chunk),
            )
    except asyncio.CancelledError:
        raise
    except Exception as error:  # noqa: BLE001 - 孤儿点没有害处，检索时会与数据库候选取交集
        logger.warning(f"删除世界书条目向量失败（忽略）: count={len(ids)}, error={error!r}")


async def delete_books(book_ids: Iterable[int]) -> None:
    """按 payload 里的 `book_id` 删除整本书的向量点；尽力而为"""
    ids = sorted({int(book_id) for book_id in book_ids})
    if not ids:
        return
    client = await get_qdrant_client()
    if client is None:
        return
    try:
        for book_id in ids:
            await client.delete(
                collection_name=COLLECTION,
                points_selector=qdrant_models.FilterSelector(
                    filter=qdrant_models.Filter(
                        must=[
                            qdrant_models.FieldCondition(
                                key="book_id",
                                match=qdrant_models.MatchValue(value=book_id),
                            ),
                        ],
                    ),
                ),
            )
    except asyncio.CancelledError:
        raise
    except Exception as error:  # noqa: BLE001
        logger.warning(f"删除世界书向量失败（忽略）: books={len(ids)}, error={error!r}")


async def vector_status_counts(book: DBWbBook) -> tuple[int, int, int]:
    """这本书里参与语义触发的条目数、还在等着生成向量的条数、生成失败正在退避的条数

    后两者互不重叠：失败的条目单独数，「生成中」才能归零，校准页「等生成中归零再试」的
    提示才等得到。
    """
    rows = await DBWbEntry.filter(book_id=book.id).only(
        "id",
        "enabled",
        "status",
        "constant",
        "vectorized",
        "vector_hash",
    )
    participating = [row for row in rows if participates(row, book)]
    missing = [int(row.id) for row in participating if not row.vector_hash]
    failed = 0
    if missing:
        # 只为还没有向量的那几条读 `ext`（里面装着原始酒馆条目，整本书一起读太贵）。
        exts = await DBWbEntry.filter(id__in=missing).values_list("ext", flat=True)
        failed = sum(1 for ext in exts if failure_record(ext) is not None)
    return len(participating), len(missing) - failed, failed


async def participation_counts(book: DBWbBook) -> tuple[int, int]:
    """这本书里参与语义触发的条目数，以及其中还在等着生成向量的条数（不含生成失败的）"""
    participating, pending, _failed = await vector_status_counts(book)
    return participating, pending


def query_text(window: Sequence[WindowMessage], count: int) -> str:
    """窗口里最后 count 条非空消息，用换行连接并截断

    查询工具也要拼「查询词 + 最近几句闲聊」的检索文本，两边用同一个拼法、同一个长度上限，
    否则同一个向量库在两处算出来的相似度没法直接比。
    """
    texts = [message.content_text for message in window if message.content_text and message.content_text.strip()]
    if not texts:
        return ""
    return "\n".join(texts[-max(1, count) :])[:QUERY_MAX_CHARS]


async def _query_vector(
    model_group: str,
    text: str,
    *,
    requester: tuple[str, str] | None,
) -> list[float]:
    """取查询向量；相同（嵌入指纹, 文本）在 120 秒内只算一次

    `model_group` 传 :func:`_query_cache_scope`：只按模型组名做键的话，组里换了模型后
    缓存里还是旧模型的向量。
    """
    key = (model_group, content_hash(text))
    now = time.monotonic()
    cached = _query_cache.get(key)
    if cached is not None and now - cached[0] <= QUERY_CACHE_TTL_SECONDS:
        _query_cache.move_to_end(key)
        return cached[1]
    if cached is not None:
        _query_cache.pop(key, None)

    vector = await embedding_service_module.embed_text(text, requester=requester)
    _note_embed_success()
    _query_cache[key] = (now, vector)
    while len(_query_cache) > QUERY_CACHE_MAX:
        _query_cache.popitem(last=False)
    return vector


def _query_cache_scope() -> str:
    """查询向量缓存键里的「模型」部分：有指纹用指纹，说不清当前模型时退回模型组名"""
    return embedding_fingerprint() or f"group:{get_memory_embedding_model_group()}"


def _log_semantic_error(error: BaseException) -> None:
    """同一种错误 5 分钟内只记一次 WARNING"""
    key = f"{type(error).__name__}:{error}"
    now = time.monotonic()
    last = _error_log_at.get(key)
    if last is not None and now - last < ERROR_LOG_INTERVAL_SECONDS:
        return
    _error_log_at[key] = now
    while len(_error_log_at) > LOG_SAMPLE_MAX:
        _error_log_at.pop(next(iter(_error_log_at)))
    logger.warning(f"世界书语义检索失败，这一轮按没有语义命中处理: {error!r}")


_T = TypeVar("_T")


async def _guard_semantic(awaitable: Awaitable[_T], *, fallback: _T) -> _T:
    """把一次语义检索包进总超时与报错吞掉的处理里，供自动注入与查询工具共用

    两条读路径都不能让一次慢查询或一次上游故障把调用方拖垮：超时与任何异常都记一次
    限频 WARNING 后返回 `fallback`。只有 :class:`asyncio.CancelledError` 原样抛出，
    否则关停 / 取消会变成「检索失败」被吞掉。
    """
    try:
        return await asyncio.wait_for(awaitable, timeout=SEMANTIC_TIMEOUT_SECONDS)
    except asyncio.CancelledError:
        raise
    except TimeoutError as error:
        _log_semantic_error(error)
        return fallback
    except Exception as error:  # noqa: BLE001 - 语义检索绝不能让调用方失败
        _log_semantic_error(error)
        return fallback


async def _semantic_hits(
    books: Sequence[DBWbBook],
    entries: Sequence[DBWbEntry],
    window: Sequence[WindowMessage],
    *,
    requester: tuple[str, str] | None,
) -> dict[int, float]:
    book_by_id = {int(book.id): book for book in books}
    candidates: dict[int, dict[int, DBWbEntry]] = {}
    for entry in entries:
        book = book_by_id.get(int(entry.book_id))
        if book is None or not entry.vector_hash:
            continue
        if not participates(entry, book):
            continue
        candidates.setdefault(int(book.id), {})[int(entry.id)] = entry

    # 没有任何候选就不算查询向量——默认路径（没人打开这个开关）一次嵌入请求都不发。
    if not candidates:
        return {}

    client = await get_qdrant_client()
    if client is None:
        return {}

    model_group = _query_cache_scope()
    scores: dict[int, float] = {}
    for book_id, book_candidates in candidates.items():
        book = book_by_id[book_id]
        text = query_text(window, int(book.vector_query_messages or 2))
        if not text:
            continue
        query_vector = await _query_vector(model_group, text, requester=requester)
        max_hits = max(1, int(book.vector_max_entries or 5))
        results = await client.search(
            collection_name=COLLECTION,
            query_vector=query_vector,
            query_filter=qdrant_models.Filter(
                must=[
                    qdrant_models.FieldCondition(
                        key="book_id",
                        match=qdrant_models.MatchValue(value=book_id),
                    ),
                ],
            ),
            # 多取一些：库里可能有已停用 / 已改成常驻 / 已不参与的条目留下的点，它们会占名额，
            # 过滤之后再按书的上限截。
            limit=max_hits + SEARCH_OVERFETCH,
            score_threshold=float(book.vector_threshold),
        )
        kept = 0
        for result in results:
            if kept >= max_hits:
                break
            entry_id = int(result.id)
            # 只保留这本书里仍然参与且已同步的候选：丢掉孤儿点、停用 / 改成常驻 / 已不参与的。
            if entry_id in book_candidates:
                scores[entry_id] = float(result.score)
                kept += 1
    return scores


async def semantic_hits(
    books: Sequence[DBWbBook],
    entries: Sequence[DBWbEntry],
    window: Sequence[WindowMessage],
    *,
    requester: tuple[str, str] | None,
) -> dict[int, float]:
    """这一轮语义命中的条目 id 到相似度；没有候选、超时或出错时返回空字典"""
    return await _guard_semantic(
        _semantic_hits(books, entries, window, requester=requester),
        fallback={},
    )


async def lookup_hits(
    books: Sequence[DBWbBook],
    entries: Sequence[DBWbEntry],
    query: str,
    *,
    limit: int,
    requester: tuple[str, str] | None,
) -> list[tuple[int, float]]:
    """查询工具用的语义检索：返回 (条目 id, 相似度)，按相似度从高到低；没有候选、超时或出错时返回空列表

    候选由调用方给的条目决定：有向量、仍然参与语义触发、所属书在 `books` 里。调用方只传
    非模板条目（模板原文不能参与任何打分），这里不再判模板。没有候选时直接返回，不算查询
    向量、不碰 Qdrant：没人打开语义开关的频道一次嵌入请求都不发。
    """
    return await _guard_semantic(
        _lookup_hits(books, entries, query, limit=limit, requester=requester),
        fallback=[],
    )


async def probe_scores(
    book: DBWbBook,
    entries: Sequence[DBWbEntry],
    texts: Sequence[str],
    *,
    top_k: int,
    requester: tuple[str, str] | None,
) -> list[list[tuple[int, float]]]:
    """阈值校准：每句文本各自检索一次，连低于门槛的分数也一并给出

    逐句各查一次而不是拼成一段：校准看的是「这一句闲聊最像哪条、有多像」，拼起来会让
    几句无关的话互相稀释，得到的分数既不代表其中任何一句，也设不出合适的新门槛。

    这里**不套** :func:`_guard_semantic`：校准要区分「分不开」与「向量库连不上」，超时与
    报错必须原样抛给调用方，不能像读路径那样按「没有命中」吞掉。
    """
    results: list[list[tuple[int, float]]] = []
    for text in texts:
        cleaned = str(text or "").strip()
        if not cleaned:
            results.append([])
            continue
        results.append(
            await _lookup_hits(
                [book],
                entries,
                cleaned,
                limit=top_k,
                requester=requester,
                apply_threshold=False,
            ),
        )
    return results


async def _lookup_hits(
    books: Sequence[DBWbBook],
    entries: Sequence[DBWbEntry],
    query: str,
    *,
    limit: int,
    requester: tuple[str, str] | None,
    apply_threshold: bool = True,
) -> list[tuple[int, float]]:
    """`lookup_hits` 的实际检索：查询向量只算一次，每本候选书各查一次再合并

    **按书分开查**，每次带上这本书自己的门槛（`score_threshold`），过滤条件限定在这本书的
    候选条目 ID 上（`HasIdCondition`）。一次检索覆盖所有书的话，名额是按全局分数截的：
    门槛高的大书里一堆「比别的书高、却没过自己门槛」的点会把名额占满，低门槛书里本来合格
    的条目根本取不回来；模板条目、停用 / 改成常驻留下的旧点也一样会占名额。

    `apply_threshold=False` 只是不带门槛，候选、排序与截断都不变：阈值校准要看的就是
    「低于门槛的那一档分数到底是多少」，门槛本身不能先把它们筛掉。
    """
    if limit <= 0:
        return []
    text = str(query or "").strip()[:QUERY_MAX_CHARS]
    if not text:
        return []

    book_by_id = {int(book.id): book for book in books}
    candidates: dict[int, DBWbEntry] = {}
    for entry in entries:
        book = book_by_id.get(int(entry.book_id))
        if book is None or not entry.vector_hash:
            continue
        if not participates(entry, book):
            continue
        candidates[int(entry.id)] = entry
    if not candidates:
        return []

    client = await get_qdrant_client()
    if client is None:
        return []

    query_vector = await _query_vector(
        _query_cache_scope(),
        text,
        requester=requester,
    )
    ids_by_book: dict[int, list[int]] = {}
    for entry_id, entry in candidates.items():
        ids_by_book.setdefault(int(entry.book_id), []).append(entry_id)

    hits: list[tuple[int, float]] = []
    for book_id in sorted(ids_by_book):
        book = book_by_id[book_id]
        threshold = float(book.vector_threshold)
        results = await client.search(
            collection_name=COLLECTION,
            query_vector=query_vector,
            query_filter=qdrant_models.Filter(
                must=[
                    qdrant_models.FieldCondition(key="book_id", match=qdrant_models.MatchValue(value=book_id)),
                    # 只在这本书的候选里找：非候选的点（模板、停用、孤儿点）不占名额。
                    qdrant_models.HasIdCondition(has_id=sorted(ids_by_book[book_id])),
                ],
            ),
            limit=limit,
            score_threshold=threshold if apply_threshold else None,
        )
        for result in results:
            entry_id = int(result.id)
            if entry_id not in candidates:
                continue
            score = float(result.score)
            # 门槛已经交给 Qdrant；这里再兜一层，不依赖客户端对边界值的处理。
            if apply_threshold and score < threshold:
                continue
            hits.append((entry_id, score))
    # 各书的结果合并后按分数降序（并列时按书、按 Qdrant 的返回顺序）。
    hits.sort(key=lambda row: -row[1])
    return hits[:limit]


async def backfill_legacy_vectorized() -> int:
    """把旧导入留在 `ext.vectorized` 里的标记回填到列上（启动时跑一次）

    分块读全部条目的 `id, ext`；`ext.get("vectorized") is True` 的置列。跑完在全局配置里
    写隐藏标记 `WORLDBOOK_VECTOR_BACKFILLED = True`，之后启动不再跑。失败时不写标记，
    下次启动重试；已经回填过的条目重复置 True 没有副作用。
    """
    if bool(getattr(config, "WORLDBOOK_VECTOR_BACKFILLED", False)):
        return 0

    total = 0
    last_id = 0
    while True:
        rows = list(
            await DBWbEntry.filter(id__gt=last_id)
            .order_by("id")
            .limit(500)
            .values("id", "ext"),
        )
        if not rows:
            break
        ids = [
            int(row["id"])
            for row in rows
            if isinstance(row.get("ext"), dict) and row["ext"].get("vectorized") is True
        ]
        if ids:
            total += await DBWbEntry.filter(id__in=ids).update(vectorized=True)
        last_id = int(rows[-1]["id"])

    setattr(config, "WORLDBOOK_VECTOR_BACKFILLED", True)
    if total:
        logger.info(f"世界书存量向量激活回填：回填了 {total} 条")
    return total


class VectorSyncWatcher:
    """在后台把待同步条目慢慢补上向量的看护循环

    启动后先睡 30 秒（避开启动时的数据库 / Qdrant 初始化）；之后每轮 `sync_pending()`，
    有成果就 2 秒后接着跑，没有待办就睡 60 秒；连续失败按 60 → 120 → 300 秒退避。
    `kick()` 让循环立刻醒一次：保存条目 / 书之后只叫醒它，不在请求路径上算向量。
    """

    def __init__(self) -> None:
        self._task: asyncio.Task[None] | None = None
        self._wake = asyncio.Event()

    def start(self) -> None:
        """启动看护循环（已启动时什么也不做）"""
        if self._task is not None and not self._task.done():
            return
        self._task = asyncio.create_task(self._run())

    async def stop(self) -> None:
        """停掉看护循环（关停时调用；没启动过时什么也不做）"""
        task, self._task = self._task, None
        if task is None or task.done():
            return
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        except Exception as error:  # noqa: BLE001 - 关停路径不往外抛
            logger.warning(f"世界书向量同步看护停止时出错（已忽略）: {error!r}")

    def kick(self) -> None:
        """叫醒看护循环，立刻检查一次待办"""
        self._wake.set()

    async def _sleep(self, seconds: float) -> None:
        """睡一会儿；`kick()` 可以让它提前醒来"""
        try:
            await asyncio.wait_for(self._wake.wait(), timeout=seconds)
        except TimeoutError:
            return
        self._wake.clear()

    async def _run(self) -> None:
        failures = 0
        try:
            await self._sleep(WATCHER_INITIAL_DELAY_SECONDS)
            while True:
                try:
                    count = await sync_pending()
                except asyncio.CancelledError:
                    raise
                except Exception as error:  # noqa: BLE001 - 看护循环不能因一次失败退出
                    delay = WATCHER_BACKOFF_SECONDS[min(failures, len(WATCHER_BACKOFF_SECONDS) - 1)]
                    failures += 1
                    logger.warning(f"世界书向量同步失败，{delay:.0f} 秒后重试: {error!r}")
                    await self._sleep(delay)
                    continue
                failures = 0
                await self._sleep(
                    WATCHER_ACTIVE_DELAY_SECONDS if count > 0 else WATCHER_IDLE_DELAY_SECONDS,
                )
        except asyncio.CancelledError:
            raise


vector_sync_watcher = VectorSyncWatcher()


def kick() -> None:
    """叫醒后台同步：保存条目 / 书之后只做这一件事，不在请求路径上算向量"""
    vector_sync_watcher.kick()


__all__ = [
    "COLLECTION",
    "EMBED_MAX_CHARS",
    "QUERY_CACHE_MAX",
    "QUERY_CACHE_TTL_SECONDS",
    "SEMANTIC_TIMEOUT_SECONDS",
    "VECTOR_FAILURE_KEY",
    "VectorSyncWatcher",
    "backfill_legacy_vectorized",
    "content_hash",
    "delete_books",
    "delete_entries",
    "embed_source",
    "embedding_fingerprint",
    "ensure_collection",
    "failure_record",
    "kick",
    "lookup_hits",
    "participates",
    "participation_counts",
    "probe_scores",
    "query_text",
    "semantic_hits",
    "sync_pending",
    "vector_status_counts",
    "vector_sync_watcher",
]
