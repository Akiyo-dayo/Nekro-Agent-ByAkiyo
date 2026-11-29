"""存量近重复清理：先扫出一个频道里的近重复对，再按人勾选把多余的那条隔离

沉淀流程在写入时就会把近重复的较不具体的一段转进隔离区（`consolidator.mark_paragraph_dedup`），
但那之前已经存进库里的那些没有工具清。这里补的是「事后清理」：扫描只读，预览给人看；
执行时逐对重新校验，通过才隔离。

## 判据只有一份

留谁的结论必须与沉淀一致，否则后台清掉的那段、沉淀下次又会以另一段为准，两边来回挑。
所以这里用的是 `consolidator.prefer_existing` 与 `consolidator.mark_paragraph_dedup`，
不另写一套。执行时还把判据重算一遍（不重算相似度）：请求里的 keep 与重算不一致就跳过——
前端的列表可能已经过期，按旧结论执行等于用一份过时的判据改库。

## 受保护 / 冻结的段落不会被去掉

`prefer_existing` 是为沉淀写的：那时「新段」刚生成，不可能被保护，所以它只看已有段的标记。
存量清理里两段都是库里的老行，哪一段都可能被管理员保护或冻结过，判据要对称
（`_scan_keep`）：只有一段受保护或冻结时留它；两段都是时这一对不处理；都不是时才按
`prefer_existing`（id 小的当已有段）。执行前还有一道硬闸：drop 受保护或冻结一律跳过，
拿过期预览或手工拼的请求也动不了它。

## 候选范围

只看这个频道的域记忆（`workspace_id = 0`）、有效、来源是沉淀的段落。**一律经
`AdminMemoryScope.apply`**：作用域列（实例、人设、频道）只在那里拼，本模块
`.filter(...)` 里不出现任何一个，否则授权判据就多了一份需要同步维护的实现
（`tests/test_memory_scope_static_guard.py` 会扫这个文件）。

记忆域分区（`MEMORY_DOMAIN_SCOPE_ENABLED`）关着时沉淀照旧写工作区行，这里的候选恒为 0 条。
那时扫描与执行由路由先拒掉（400，说明原因），不走到这里返回一个看起来「已经干净」的空列表。

## 只在组内比

同一件事要记两遍，前提是「同一人设、同一群涉及的人」。两个人各自抽中同一个角色是两件事，
所以按 `(preset_id, 涉及的人集合)` 分组，组之间不比。每组只取最近 300 条，超出的那部分
这次不扫（结果里标 `truncated`）。

## 读库分片

一个跑了很久的群可能有上万条段落。扫描先只按主键分页读 `(id, preset_id)` 两列，分好组、
截到每组上限之后，才把真正要比的那些行按 ID 分片读成完整对象；执行只读请求里出现的那几行。
每页 / 每片之间让出一次事件循环：建 ORM 对象是事件循环上的 CPU 活，一次建上万个会把所有
实例的消息处理一起卡住。

## 按簇选唯一留下的那条

组内的相似边连成簇，按判据从「最该留」到「最不该留」排好（不受保护的段落之间判据是全序：
稳定类型 > 内容更具体 > id 更小），从最该留的那条开始，把与它直接相似、还没定的段落都定为
「去掉」，再看下一条还没定的。于是每一对的 keep 都是最后真正留下的那条，不会出现「这一对里
留它、下一对里又去掉它」的链——那样执行时会按「同一段不能既留又去」跳过前一对，结果与预览
对不上。三条两两相似只留一条、出两对；只与被去掉的那条相似、与留下的不相似的段落这次留着
（两者没有直接相似，不算同一件事）。组之间互不影响，最后合并成一个列表按分数降序返回。
"""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime
from functools import cmp_to_key
from typing import Any, Optional

from nekro_agent.core.logger import get_sub_logger
from nekro_agent.models.db_mem_paragraph import DBMemParagraph, OriginKind
from nekro_agent.models.db_mem_paragraph_person import DBMemParagraphPerson
from nekro_agent.schemas.errors import ValidationError
from nekro_agent.services.memory.consolidator import mark_paragraph_dedup, prefer_existing
from nekro_agent.services.memory.instance_scope import AdminFilter, AdminMemoryScope
from nekro_agent.services.memory.qdrant_manager import memory_qdrant_manager
from nekro_agent.services.memory.scope_condition import MemTable

logger = get_sub_logger("memory.dedup_scan")

# 每组参与比较的段落上限。几百条的批量近邻查询是几毫秒级的往返；再多就该人先清一轮。
DEDUP_SCAN_GROUP_LIMIT = 300
# 每一段最多看几个近邻。近重复是「同一件事记了两遍」，一段真正的重复通常只有一个对家；
# 取 3 是为了容忍组里还有别的相似段把前两名占掉。
DEDUP_SCAN_NEIGHBOR_K = 3
# 一次执行最多接受多少对。列表里勾多了说明该分批清，一次改几百行也不方便回头核对。
DEDUP_APPLY_MAX_PAIRS = 200
# 段落正文在结果里截多少字：预览只需要认出是哪一件事，整段传回前端只会让响应变大。
DEDUP_PREVIEW_CHARS = 300
# 一次按 ID 查「涉及的人」、按 ID 读整行的分片大小：SQLite 对一条语句里的参数个数有上限，
# 分片比赌它高更稳；每片之后让出一次事件循环。
_PERSON_QUERY_CHUNK = 500
# 扫描时按主键分页读轻量列 `(id, preset_id)` 的每页行数。
_INDEX_PAGE_SIZE = 2000


@dataclass(frozen=True)
class DedupScanItem:
    """近重复对里的一段（预览用，正文截断）"""

    id: int
    content: str
    knowledge_type: str
    create_time: Optional[datetime]
    base_weight: float
    is_protected: bool
    is_frozen: bool


@dataclass(frozen=True)
class DedupPair:
    """一对近重复：`keep` 是判据认为该留下的那段，`drop` 是该隔离的那段"""

    keep: DedupScanItem
    drop: DedupScanItem
    score: float


@dataclass
class DedupScanResult:
    """一次扫描的结果

    Attributes:
        pairs: 该隔离的对，按相似度降序（组内贪心之后合并）
        scanned: 实际参与比较的段落数
        truncated: 有组超过每组上限，只扫了最近的那些
        min_score: 这次用的相似度门槛
    """

    pairs: list[DedupPair] = field(default_factory=list)
    scanned: int = 0
    truncated: bool = False
    min_score: float = 0.0


@dataclass
class DedupApplyResult:
    """一次执行的结果：真正隔离了几对、跳过了几对"""

    applied: int = 0
    skipped: int = 0


def _scan_item(row: DBMemParagraph) -> DedupScanItem:
    return DedupScanItem(
        id=int(row.id),
        content=(row.content or "")[:DEDUP_PREVIEW_CHARS],
        knowledge_type=row.knowledge_type.value if row.knowledge_type is not None else "",
        create_time=row.create_time,
        base_weight=float(row.base_weight or 0.0),
        is_protected=bool(row.is_protected),
        is_frozen=bool(row.is_frozen),
    )


def _candidate_queryset(scope: AdminMemoryScope, chat_key: str) -> Any:
    """这个频道能清理的段落：作用域内的域记忆、有效、来源是沉淀

    作用域以外的一律不进来：范围只由 `AdminMemoryScope` 产出，这里只追加「是不是这个频道
    的域记忆、还有效、是沉淀写的」这三种普通筛选。每次调用都给一条新的查询，调用方再往上
    追加按 ID 的分页 / 分片条件。
    """
    queryset = scope.apply(
        DBMemParagraph.all(),
        MemTable.PARAGRAPH,
        AdminFilter(partition="domain", chat_key=chat_key),
    )
    return queryset.filter(is_inactive=False, origin_kind=OriginKind.CONSOLIDATION)


async def _candidate_index(scope: AdminMemoryScope, chat_key: str) -> list[tuple[int, int]]:
    """候选段落的 `(id, preset_id)`，按主键游标分页读，每页之间让出事件循环

    只取两列、不建 ORM 对象：分组与截断只需要这两样，整行等确定要比的那几百条再读。
    """
    index: list[tuple[int, int]] = []
    last_id = 0
    while True:
        page = (
            await _candidate_queryset(scope, chat_key)
            .filter(id__gt=last_id)
            .order_by("id")
            .limit(_INDEX_PAGE_SIZE)
            .values_list("id", "preset_id")
        )
        index.extend((int(paragraph_id), int(preset_id or 0)) for paragraph_id, preset_id in page)
        if len(page) < _INDEX_PAGE_SIZE:
            return index
        last_id = index[-1][0]
        await asyncio.sleep(0)


async def _candidate_rows_by_id(
    scope: AdminMemoryScope,
    chat_key: str,
    paragraph_ids: Sequence[int],
) -> dict[int, DBMemParagraph]:
    """按 ID 分片读整行（仍经同一份作用域与筛选），每片之间让出事件循环

    不在候选范围里的 ID（别的频道、作用域外、已失效、不是沉淀写的）读不出来，调用方按缺失处理。
    """
    ids = sorted({int(paragraph_id) for paragraph_id in paragraph_ids})
    rows: dict[int, DBMemParagraph] = {}
    for start in range(0, len(ids), _PERSON_QUERY_CHUNK):
        if start:
            await asyncio.sleep(0)
        chunk = ids[start : start + _PERSON_QUERY_CHUNK]
        for row in await _candidate_queryset(scope, chat_key).filter(id__in=chunk):
            rows[int(row.id)] = row
    return rows


async def _person_sets(paragraph_ids: Sequence[int]) -> dict[int, frozenset[str]]:
    """分片批量取「涉及的人」，按段落分组，每片之间让出事件循环

    「人集合」用账号集合表示，与沉淀判重同一个口径：只有整组对得上，相似度高才说明是
    同一件事记了两遍。
    """
    sets: dict[int, set[str]] = {int(paragraph_id): set() for paragraph_id in paragraph_ids}
    ids = list(sets)
    for start in range(0, len(ids), _PERSON_QUERY_CHUNK):
        if start:
            await asyncio.sleep(0)
        chunk = ids[start : start + _PERSON_QUERY_CHUNK]
        rows = await DBMemParagraphPerson.filter(paragraph_id__in=chunk).values_list("paragraph_id", "account")
        for paragraph_id, account in rows:
            sets[int(paragraph_id)].add(str(account))
    return {paragraph_id: frozenset(accounts) for paragraph_id, accounts in sets.items()}


def _locked(row: DBMemParagraph) -> bool:
    """管理员保护或冻结过：存量清理一律不去掉它"""
    return bool(row.is_protected or row.is_frozen)


def _scan_keep(first: DBMemParagraph, second: DBMemParagraph) -> Optional[DBMemParagraph]:
    """存量清理里这一对该留哪段；两段都受保护或冻结时返回 None（这一对不处理）

    两段都是库里的老行，保护 / 冻结标记要两边都看：只有一段带标记时留它。都不带时才交给
    沉淀的判据 `prefer_existing`，id 小的当「已有段」、id 大的当「新段」。
    """
    first_locked, second_locked = _locked(first), _locked(second)
    if first_locked and second_locked:
        return None
    if first_locked:
        return first
    if second_locked:
        return second
    existing, newcomer = (first, second) if int(first.id) < int(second.id) else (second, first)
    keep_existing = prefer_existing(newcomer.content or "", newcomer.knowledge_type, existing)
    return existing if keep_existing else newcomer


def _keep_order(first: DBMemParagraph, second: DBMemParagraph) -> int:
    """「更该留」排在前面的比较函数（给 `cmp_to_key` 用）

    带标记的排在不带的前面；两段都带标记时谁也不会被去掉，按 id 排只为顺序稳定。都不带标记时
    就是 `_scan_keep` 的结论：`prefer_existing` 在两段都不带标记时等价于按「稳定类型、内容
    具体程度、id 更小」比较，是一个全序，排序结果与逐对判据一致。
    """
    if int(first.id) == int(second.id):
        return 0
    first_locked, second_locked = _locked(first), _locked(second)
    if first_locked != second_locked:
        return -1 if first_locked else 1
    if first_locked:
        return -1 if int(first.id) < int(second.id) else 1
    return -1 if _scan_keep(first, second) is first else 1


def _pair_candidates(
    group_rows: Sequence[DBMemParagraph],
    neighbors: dict[int, list[tuple[int, float]]],
    *,
    min_score: float,
) -> list[DedupPair]:
    """组内的近邻配对 + 按簇选留下的那条

    先把「一段 → 它的近邻」折成无向的 `(小 id, 大 id) → 分数`（两边各报一次时取较大的），
    再按「更该留」的顺序逐条处理：还没定的那条留下，把与它直接相似、还没定的段落都定为
    「去掉」。每一对的 keep 都是最终留下的那条，执行时不会因为链而跳过。
    """
    best: dict[tuple[int, int], float] = {}
    for source_id, items in neighbors.items():
        for target_id, score in items:
            if score < min_score:
                continue
            pair = (source_id, target_id) if source_id < target_id else (target_id, source_id)
            if score > best.get(pair, float("-inf")):
                best[pair] = float(score)

    by_id = {int(row.id): row for row in group_rows}
    adjacency: dict[int, dict[int, float]] = {}
    for (small_id, large_id), score in best.items():
        if small_id not in by_id or large_id not in by_id or small_id == large_id:
            # 过滤条件已经限定在组内；这里再兜一层，不认识的 ID 不参与取舍。
            continue
        adjacency.setdefault(small_id, {})[large_id] = score
        adjacency.setdefault(large_id, {})[small_id] = score

    settled: set[int] = set()
    pairs: list[DedupPair] = []
    for keeper in sorted((by_id[paragraph_id] for paragraph_id in adjacency), key=cmp_to_key(_keep_order)):
        keeper_id = int(keeper.id)
        if keeper_id in settled:
            continue
        settled.add(keeper_id)
        for other_id, score in sorted(adjacency[keeper_id].items(), key=lambda item: (-item[1], item[0])):
            if other_id in settled:
                continue
            other = by_id[other_id]
            if _scan_keep(keeper, other) is not keeper:
                # 两段都受保护或冻结：这一对不处理，另一段之后自己当留下的那条
                continue
            settled.add(other_id)
            pairs.append(DedupPair(keep=_scan_item(keeper), drop=_scan_item(other), score=score))
    return pairs


async def scan_channel_duplicates(
    scope: AdminMemoryScope,
    chat_key: str,
    *,
    min_score: float,
) -> DedupScanResult:
    """扫出这个频道里该隔离的近重复段落

    Args:
        scope: 当前身份的可见范围（路由已经解析好的那一份）
        chat_key: 只看这个频道的域记忆
        min_score: 相似度门槛，低于它的不算一对

    Returns:
        配对、实际扫了多少段、是否因为每组上限而截断

    Raises:
        RuntimeError: 向量库不可用或查询失败。调用方要把它转成明确的报错：
            「这次查不了」不能被当成「没有重复」——预览少几条看不出来，点了清理就真漏了。
    """
    index = await _candidate_index(scope, chat_key)
    if not index:
        return DedupScanResult(pairs=[], scanned=0, truncated=False, min_score=min_score)

    persons = await _person_sets([paragraph_id for paragraph_id, _preset_id in index])
    groups: dict[tuple[int, frozenset[str]], list[int]] = {}
    for paragraph_id, preset_id in index:
        groups.setdefault((preset_id, persons[paragraph_id]), []).append(paragraph_id)

    # 先在轻量列上分组、截断，再只读真正要比的那些行（每组最近的若干条、至少两条的组）
    scanned = 0
    truncated = False
    group_ids: list[list[int]] = []
    for ids in groups.values():
        ordered_ids = sorted(ids, reverse=True)
        if len(ordered_ids) > DEDUP_SCAN_GROUP_LIMIT:
            truncated = True
            ordered_ids = ordered_ids[:DEDUP_SCAN_GROUP_LIMIT]
        scanned += len(ordered_ids)
        if len(ordered_ids) >= 2:
            group_ids.append(ordered_ids)
    rows = await _candidate_rows_by_id(scope, chat_key, [paragraph_id for ids in group_ids for paragraph_id in ids])

    all_pairs: list[DedupPair] = []
    for ids in group_ids:
        # 分页读与读整行之间可能有行刚失效：读不出来的不参与这一组
        ordered = [rows[paragraph_id] for paragraph_id in ids if paragraph_id in rows]
        if len(ordered) < 2:
            continue
        neighbors = await memory_qdrant_manager.neighbors_within(
            [int(row.id) for row in ordered],
            k=DEDUP_SCAN_NEIGHBOR_K,
            score_threshold=min_score,
        )
        all_pairs.extend(_pair_candidates(ordered, neighbors, min_score=min_score))

    all_pairs.sort(key=lambda pair: (-pair.score, pair.keep.id, pair.drop.id))
    logger.info(
        f"近重复扫描完成: chat_key={chat_key}, candidates={len(index)}, scanned={scanned}, "
        f"groups={len(groups)}, pairs={len(all_pairs)}, truncated={truncated}, min_score={min_score}",
    )
    return DedupScanResult(pairs=all_pairs, scanned=scanned, truncated=truncated, min_score=min_score)


def _expected_keep_id(first: DBMemParagraph, second: DBMemParagraph) -> Optional[int]:
    """按扫描的同一份判据（`_scan_keep`）重算这一对该留谁；两段都受保护或冻结时返回 None"""
    keep = _scan_keep(first, second)
    return None if keep is None else int(keep.id)


async def apply_duplicate_pairs(
    scope: AdminMemoryScope,
    chat_key: str,
    pairs: Sequence[tuple[int, int]],
) -> DedupApplyResult:
    """按请求隔离近重复里多余的那一段

    Args:
        scope: 当前身份的可见范围
        chat_key: 段落必须属于这个频道
        pairs: `(keep_id, drop_id)`；keep 留下、drop 转进隔离区

    Returns:
        真正隔离了几对、跳过了几对

    Raises:
        ValidationError: 一次给了超过 `DEDUP_APPLY_MAX_PAIRS` 对（400）。
            一次改几百行已经不好回头核对，列表里勾多了应该分批清。
    """
    if len(pairs) > DEDUP_APPLY_MAX_PAIRS:
        raise ValidationError(
            reason=f"一次最多隔离 {DEDUP_APPLY_MAX_PAIRS} 对近重复，请分批清理",
        )

    # 只读请求里出现的那几行（最多 2 × 200 个 ID），不把整个频道读一遍；作用域与筛选同扫描。
    requested_ids = {int(paragraph_id) for pair in pairs for paragraph_id in pair}
    rows = await _candidate_rows_by_id(scope, chat_key, list(requested_ids)) if requested_ids else {}
    persons = await _person_sets(list(rows)) if rows else {}
    # 请求里所有「可能被去掉」的段落：任何一对的 keep 落在其中就跳过——同一段不能既留又去。
    # 扫描按簇选留下的那条，预览里的 keep 不会是别的对的 drop；这条只挡手工拼的互指请求。
    drop_ids = {int(drop_id) for _keep_id, drop_id in pairs}
    result = DedupApplyResult()

    for keep_id, drop_id in pairs:
        keep = rows.get(int(keep_id))
        drop = rows.get(int(drop_id))
        if keep is None or drop is None:
            result.skipped += 1
            continue
        if int(keep_id) == int(drop_id) or int(keep_id) in drop_ids:
            result.skipped += 1
            continue
        if int(keep.preset_id or 0) != int(drop.preset_id or 0):
            result.skipped += 1
            continue
        if persons.get(int(keep_id)) != persons.get(int(drop_id)):
            result.skipped += 1
            continue
        # 硬闸：受保护或冻结的段落不去掉。预览可能是管理员刚加保护之前拿的，请求也可能是手工拼的。
        if _locked(drop):
            result.skipped += 1
            continue
        # 请求里的 keep 可能来自一份过期的预览：按同一份判据重算一遍，结论不同就不动。
        if _expected_keep_id(keep, drop) != int(keep_id):
            result.skipped += 1
            continue

        if drop.is_sensitive and not keep.is_sensitive:
            # 与沉淀同口径：敏感标记在两段间取「或」，搁置的那段可能被放回来，标记不能丢。
            await DBMemParagraph.filter(id=keep.id).update(is_sensitive=True)
            keep.is_sensitive = True

        # 隔离那一步在库里再判一次保护 / 冻结：读完之后才加的保护也挡得住（keep 多一个敏感标记
        # 只是收得更窄，宁可多标不可漏标）。
        if not await mark_paragraph_dedup(int(drop.id), skip_locked=True):
            result.skipped += 1
            continue
        rows.pop(int(drop.id), None)
        result.applied += 1

    logger.info(
        f"近重复清理完成: chat_key={chat_key}, requested={len(pairs)}, "
        f"applied={result.applied}, skipped={result.skipped}",
    )
    return result
