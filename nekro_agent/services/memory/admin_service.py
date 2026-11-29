"""记忆管理端的服务函数

可见范围只由 :class:`AdminMemoryScope` 产出，本模块里所有列表 / 批量 / 详情查询都先经过
`scope.apply(...)`；状态、时间、关键词、排序这些**不是范围**的条件才由这里自己拼。把两者
分开的理由与召回侧一致：范围条件散落到第二处实现时，漏掉的那一处不会报错，只会静默多给
几行。

状态转换的写入顺序统一为「先数据库、提交后向量」。Qdrant 不参与数据库事务，把它放进事务
里失败会连带回滚已经正确的删除；反过来「行已失活、点还在」是检索侧已经挡住的形态
（`is_inactive` 在回表前就被过滤），而「点删了、行还正常」会让这条记忆**不再被召回**却仍
出现在列表里，是更难解释的中间态。

本模块不做权限判断：单条访问的归属由路由用 `admin_row_visible` 判。服务函数只接受已经
算好的范围与行。
"""

from __future__ import annotations

import time
from collections.abc import Awaitable, Callable, Iterable, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING, Any, Literal, Optional

from tortoise.expressions import Q, Subquery
from tortoise.functions import Count, Max
from tortoise.queryset import QuerySet
from tortoise.timezone import now as db_now
from tortoise.transactions import in_transaction

from nekro_agent.core.logger import get_sub_logger
from nekro_agent.models.db_adapter_instance import DBAdapterInstance
from nekro_agent.models.db_affection import DBAffection, DBAffectionEvent
from nekro_agent.models.db_chat_channel import DBChatChannel
from nekro_agent.models.db_chat_message import DBChatMessage
from nekro_agent.models.db_instance_group import SELF_DOMAIN_GROUP_ID
from nekro_agent.models.db_mem_channel_summary import DBMemChannelSummary
from nekro_agent.models.db_mem_channel_summary_state import DBMemChannelSummaryState
from nekro_agent.models.db_mem_entity import DBMemEntity
from nekro_agent.models.db_mem_episode import DBMemEpisode
from nekro_agent.models.db_mem_paragraph import CognitiveType, DBMemParagraph, KnowledgeType, OriginKind
from nekro_agent.models.db_mem_paragraph_person import DBMemParagraphPerson
from nekro_agent.models.db_mem_prompt_round import DBMemPromptRound
from nekro_agent.models.db_mem_reinforcement_log import DBMemReinforcementLog, TargetType
from nekro_agent.models.db_mem_relation import DBMemRelation
from nekro_agent.models.db_state_channel import DBStateChannel
from nekro_agent.models.db_state_person import DBStatePerson
from nekro_agent.models.db_state_snapshot import DBStateSnapshot
from nekro_agent.models.db_user import DBUser
from nekro_agent.models.db_wb_book import DBWbBook
from nekro_agent.models.db_wb_entry import DBWbEntry
from nekro_agent.schemas.errors import ConflictError, ValidationError
from nekro_agent.services.memory.instance_scope import CONSOLE_ONLY_PRESET_ID, AdminFilter, AdminMemoryScope
from nekro_agent.services.memory.retention import PRUNE_ACTIONS
from nekro_agent.services.memory.scope_condition import MemTable

if TYPE_CHECKING:  # pragma: no cover - 只在类型检查时需要；运行时延迟导入，避免与身份域模块成环
    from nekro_agent.services.identity_scope import ScopeDomain

logger = get_sub_logger("memory.admin")

# 一条 SQL 的 `IN (...)` 参数上限（asyncpg 是 32767，但这里取更保守的 1000，同时让单条
# 语句的执行时间可控）。真删的整条链路都按这个大小分批。
_BATCH_SIZE = 1000

# 批量操作一次最多匹配多少条。超过就让调用方缩小筛选；`restore` 要逐条重嵌，单独收紧。
_BULK_LIMIT = 5000
_BULK_RESTORE_LIMIT = 200

# 每个段落最多能挂多少个「涉及的人」。与沉淀写入侧的名单规模一致，超过说明请求拼错了。
_MAX_PERSON_ACCOUNTS = 10

MemoryType = Literal["paragraph", "episode", "relation", "entity"]


# ---------------------------------------------------------------------------
# 状态
# ---------------------------------------------------------------------------


def paragraph_status(row: DBMemParagraph) -> Literal["active", "quarantined", "deleted", "pruned"]:
    """段落的四态判据。

    隔离与软删都复用 `is_inactive`，靠 `quarantined_at` 分开；清理掉的行带有
    `last_manual_action` 为 `prune`（维护循环）或 `manual_prune`（管理员手动触发），
    它和手动软删在页面上是两回事。
    """
    if not row.is_inactive:
        return "active"
    if row.quarantined_at is not None:
        return "quarantined"
    if row.last_manual_action in PRUNE_ACTIONS:
        return "pruned"
    return "deleted"


def episode_status(row: DBMemEpisode) -> Literal["active", "quarantined", "deleted"]:
    """episode 没有 `last_manual_action` 列，失活且没隔离就是「已删除」。"""
    if not row.is_inactive:
        return "active"
    if row.quarantined_at is not None:
        return "quarantined"
    return "deleted"


_VALID_STATUSES = frozenset({"active", "quarantined", "deleted", "pruned", "all"})


def status_q(status: str) -> Q:
    """列表用的状态条件；`all` 不加条件。

    `deleted` 在这里**包含** `pruned`：本函数同时服务段落与 episode，不能引用只有段落
    有的 `last_manual_action`。段落列表要区分两者时，在调用点再叠 :func:`_not_pruned_q`
    （显式放行 NULL，不会像裸 `NOT IN` 那样把 NULL 行一起排除）。
    """
    if status == "all":
        return Q()
    if status == "active":
        return Q(is_inactive=False)
    if status == "quarantined":
        return Q(is_inactive=True, quarantined_at__isnull=False)
    if status == "deleted":
        return Q(is_inactive=True, quarantined_at__isnull=True)
    if status == "pruned":
        return Q(is_inactive=True, quarantined_at__isnull=True, last_manual_action__in=sorted(PRUNE_ACTIONS))
    raise ValidationError(reason=f"未知的状态筛选: {status}")


def _not_pruned_q() -> Q:
    """不是被清理掉的（两种清理动作名都不是；`last_manual_action` 为空的算「不是」）"""
    return Q(last_manual_action__isnull=True) | Q(last_manual_action__not_in=sorted(PRUNE_ACTIONS))


# ---------------------------------------------------------------------------
# 列表与详情
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ParagraphListFilters:
    """段落列表的普通筛选（不含可见范围，也不含排序与分页）。

    列表与批量共用它，条件只拼一次：批量按筛选执行时若与列表用了两份条件，「预览看到的
    条数」和「实际删掉的条数」就会在某个新增筛选维度上分叉。
    """

    status: str = "all"
    frozen: Optional[bool] = None
    protected: Optional[bool] = None
    # 敏感标记：`None` 不筛，`True` 只看敏感，`False` 只看非敏感
    sensitive: Optional[bool] = None
    cognitive_type: Optional[str] = None
    knowledge_type: Optional[str] = None
    time_from: Optional[datetime] = None
    time_to: Optional[datetime] = None
    q: Optional[str] = None
    # 来源类型，已经是 `OriginKind` 的取值；`None` 表示不筛
    origin_kind: Optional[str] = None
    # 所属事件：`None` 不筛，`NO_EPISODE`（0）是「没归入任何事件」，正数是事件 ID
    episode: Optional[int] = None


# 「没归入任何事件」在 `ParagraphListFilters.episode` 里的取值。事件 ID 是自增主键、从 1 开始，
# 0 不会撞上真实的事件。
NO_EPISODE = 0


@dataclass(frozen=True)
class QuarantineEntry:
    """隔离区的一行（段落与 episode 合并后的形状）。

    段落有认知类型与知识类型，episode 没有这两维（它只有时间窗与标题），因此 episode 行
    一律 `None`；前端据此决定要不要显示那两个标签。
    """

    memory_type: str
    id: int
    title_or_summary: str
    origin_chat_key: Optional[str]
    quarantined_at: datetime
    quarantine_reason: str
    blocked_round_hits: int
    cognitive_type: Optional[str] = None
    knowledge_type: Optional[str] = None
    # 行上的实例：路由据此判这一行是不是只靠工作区放行的，不出现在响应里
    adapter_key: str = ""
    instance_key: str = ""


_SORTS = frozenset({"create_time", "update_time", "blocked_round_hits"})
# 段落另认「事件时间」。事件表没有这一列（它有的是起止时间），所以事件列表不认；
# 空值排在哪头照数据库默认，不做特殊处理。
_PARAGRAPH_SORTS = _SORTS | {"event_time"}
# 实体与关系的列表只按两种时间排：它们没有「被拦次数」这一列。
_SIMPLE_SORTS = frozenset({"create_time", "update_time"})
_ORDERS = frozenset({"asc", "desc"})
_MAX_KEYWORD_LENGTH = 64

# 实体与关系只有「正常 / 失活」两态：没有隔离，也没有维护清理留下的标记。
_SIMPLE_STATUSES = frozenset({"active", "inactive", "all"})

# 主键列是 32 位有符号整数：JSON 列里记着的编号超过它时，带进 `IN (...)` 会在 PostgreSQL 上溢出。
_INT32_MAX = 2**31 - 1

# 事件详情里最多列多少条成员段落。
_EPISODE_MEMBER_LIMIT = 50

# 筛选项里最多给多少个工作区。
_WORKSPACE_OPTION_LIMIT = 500

# 「这一行对当前身份可见吗」的判定，由路由按当前身份给：服务层拿不到用户身份。
RowVisible = Callable[[Any], Awaitable[bool]]


def _validate_status(status: str) -> str:
    if status not in _VALID_STATUSES:
        raise ValidationError(reason=f"未知的状态筛选: {status}")
    return status


def _validate_sort_order(sort: str, order: str, allowed: frozenset[str] = _SORTS) -> None:
    if sort not in allowed:
        raise ValidationError(reason=f"不支持的排序字段: {sort}")
    if order not in _ORDERS:
        raise ValidationError(reason=f"不支持的排序方向: {order}")


def _simple_status_q(status: str) -> Q:
    """实体与关系列表的状态条件；`all` 不加条件。"""
    if status not in _SIMPLE_STATUSES:
        raise ValidationError(reason=f"未知的状态筛选: {status}")
    if status == "all":
        return Q()
    return Q(is_inactive=status == "inactive")


def _validate_page(page: int, page_size: int) -> int:
    if page < 1:
        raise ValidationError(reason="页码必须从 1 开始")
    if page_size < 1:
        raise ValidationError(reason="每页条数必须大于 0")
    # 上限直接截断而不是报错：前端把「全部」当成一个很大的数时，截断仍能给出可用结果。
    return min(page_size, 100)


def _order_by(sort: str, order: str) -> str:
    return f"-{sort}" if order == "desc" else sort


def _parse_cognitive_type(value: Optional[str]) -> Optional[CognitiveType]:
    if value is None or not value.strip():
        return None
    try:
        return CognitiveType(value.strip().lower())
    except ValueError as e:
        raise ValidationError(reason=f"未知的认知类型: {value}") from e


def _parse_knowledge_type(value: Optional[str]) -> Optional[KnowledgeType]:
    if value is None or not value.strip():
        return None
    try:
        return KnowledgeType(value.strip().lower())
    except ValueError as e:
        raise ValidationError(reason=f"未知的知识类型: {value}") from e


def _parse_origin_kind(value: Optional[str]) -> Optional[OriginKind]:
    """来源类型筛选；`None` / 空串表示不筛。

    服务层也校验一遍：调用方不止路由一处，写错的值到这里必须变成 400，
    而不是一条永远为真的 SQL 条件（那会把整页返回成全量）。
    """
    if value is None or not value.strip():
        return None
    try:
        return OriginKind(value.strip().lower())
    except ValueError as e:
        raise ValidationError(reason=f"未知的来源类型筛选: {value}") from e


def _paragraph_filter_q(filters: ParagraphListFilters) -> Optional[Q]:
    """段落列表 / 批量共用的普通条件；没有任何条件时返回 None。"""
    _validate_status(filters.status)
    conditions: list[Q] = []
    if filters.status != "all":
        status_condition = status_q(filters.status)
        if filters.status == "deleted":
            status_condition = status_condition & _not_pruned_q()
        conditions.append(status_condition)
    if filters.frozen is not None:
        conditions.append(Q(is_frozen=filters.frozen))
    if filters.protected is not None:
        conditions.append(Q(is_protected=filters.protected))
    if filters.sensitive is not None:
        conditions.append(Q(is_sensitive=filters.sensitive))
    cognitive_type = _parse_cognitive_type(filters.cognitive_type)
    if cognitive_type is not None:
        conditions.append(Q(cognitive_type=cognitive_type))
    knowledge_type = _parse_knowledge_type(filters.knowledge_type)
    if knowledge_type is not None:
        conditions.append(Q(knowledge_type=knowledge_type))
    origin_kind = _parse_origin_kind(filters.origin_kind)
    if origin_kind is not None:
        conditions.append(Q(origin_kind=origin_kind))
    if filters.time_from is not None:
        conditions.append(Q(event_time__gte=filters.time_from))
    if filters.time_to is not None:
        conditions.append(Q(event_time__lte=filters.time_to))
    if filters.q is not None and filters.q.strip():
        keyword = filters.q.strip()[:_MAX_KEYWORD_LENGTH]
        conditions.append(Q(content__icontains=keyword) | Q(summary__icontains=keyword))
    if filters.episode is not None:
        if filters.episode < 0:
            raise ValidationError(reason=f"未知的事件筛选: {filters.episode}")
        conditions.append(
            Q(episode_id__isnull=True) if filters.episode == NO_EPISODE else Q(episode_id=filters.episode),
        )
    if not conditions:
        return None
    combined = conditions[0]
    for condition in conditions[1:]:
        combined = combined & condition
    return combined


def _filtered_paragraphs(
    scope: AdminMemoryScope,
    f: AdminFilter,
    filters: ParagraphListFilters,
) -> QuerySet[DBMemParagraph]:
    """范围 + 普通条件，列表与批量唯一的查询起点。"""
    queryset = scope.apply(DBMemParagraph.all(), MemTable.PARAGRAPH, f)
    condition = _paragraph_filter_q(filters)
    if condition is not None:
        queryset = queryset.filter(condition)
    return queryset


async def list_paragraphs(
    scope: AdminMemoryScope,
    f: AdminFilter,
    *,
    status: str = "all",
    frozen: Optional[bool] = None,
    protected: Optional[bool] = None,
    sensitive: Optional[bool] = None,
    cognitive_type: Optional[str] = None,
    knowledge_type: Optional[str] = None,
    time_from: Optional[datetime] = None,
    time_to: Optional[datetime] = None,
    q: Optional[str] = None,
    origin_kind: Optional[str] = None,
    episode: Optional[int] = None,
    sort: str = "create_time",
    order: str = "desc",
    page: int = 1,
    page_size: int = 20,
) -> tuple[int, list[DBMemParagraph]]:
    """段落列表，返回 `(总数, 当前页)`。`sort` 比事件列表多认一个 `event_time`。"""
    _validate_sort_order(sort, order, _PARAGRAPH_SORTS)
    size = _validate_page(page, page_size)
    filters = ParagraphListFilters(
        status=status,
        frozen=frozen,
        protected=protected,
        sensitive=sensitive,
        cognitive_type=cognitive_type,
        knowledge_type=knowledge_type,
        time_from=time_from,
        time_to=time_to,
        q=q,
        origin_kind=origin_kind,
        episode=episode,
    )
    queryset = _filtered_paragraphs(scope, f, filters)
    total = await queryset.count()
    items = await queryset.order_by(_order_by(sort, order)).offset((page - 1) * size).limit(size)
    return total, list(items)


async def list_episodes(
    scope: AdminMemoryScope,
    f: AdminFilter,
    *,
    status: str = "all",
    time_from: Optional[datetime] = None,
    time_to: Optional[datetime] = None,
    q: Optional[str] = None,
    sort: str = "create_time",
    order: str = "desc",
    page: int = 1,
    page_size: int = 20,
) -> tuple[int, list[DBMemEpisode]]:
    """episode 列表。

    episode 没有认知 / 知识类型、冻结、保护这些列，就不接对应的参数；按人筛选在它上面
    也不成立，给了非空集合直接拒绝，空集合按「恒空」返回。
    """
    _validate_sort_order(sort, order)
    _validate_status(status)
    size = _validate_page(page, page_size)
    if f.person_accounts is not None:
        if not f.person_accounts:
            return 0, []
        raise ValidationError(reason="episode 不支持按人筛选")
    if status == "pruned":
        # episode 没有维护清理这一态。
        return 0, []

    queryset = scope.apply(DBMemEpisode.all(), MemTable.EPISODE, f)
    queryset = queryset.filter(status_q(status))
    if time_from is not None:
        queryset = queryset.filter(time_end__gte=time_from)
    if time_to is not None:
        queryset = queryset.filter(time_start__lte=time_to)
    if q is not None and q.strip():
        keyword = q.strip()[:_MAX_KEYWORD_LENGTH]
        queryset = queryset.filter(Q(title__icontains=keyword) | Q(narrative_summary__icontains=keyword))

    total = await queryset.count()
    items = await queryset.order_by(_order_by(sort, order)).offset((page - 1) * size).limit(size)
    return total, list(items)


def _person_filter_is_empty(f: AdminFilter, label: str) -> bool:
    """按人筛选只挂在段落上；别的表给了空集合按「恒空」、给了非空集合直接拒绝（与事件列表一致）"""
    if f.person_accounts is None:
        return False
    if not f.person_accounts:
        return True
    raise ValidationError(reason=f"{label}不支持按人筛选")


async def list_entities(
    scope: AdminMemoryScope,
    f: AdminFilter,
    *,
    status: str = "active",
    q: Optional[str] = None,
    sort: str = "create_time",
    order: str = "desc",
    page: int = 1,
    page_size: int = 20,
) -> tuple[int, list[DBMemEntity]]:
    """实体列表，返回 `(总数, 当前页)`。关键词按原始名与规范名包含。"""
    _validate_sort_order(sort, order, _SIMPLE_SORTS)
    status_condition = _simple_status_q(status)
    size = _validate_page(page, page_size)
    if _person_filter_is_empty(f, "实体"):
        return 0, []

    queryset = scope.apply(DBMemEntity.all(), MemTable.ENTITY, f).filter(status_condition)
    if q is not None and q.strip():
        keyword = q.strip()[:_MAX_KEYWORD_LENGTH]
        queryset = queryset.filter(Q(name__icontains=keyword) | Q(canonical_name__icontains=keyword))

    total = await queryset.count()
    items = await queryset.order_by(_order_by(sort, order)).offset((page - 1) * size).limit(size)
    return total, list(items)


async def list_relations(
    scope: AdminMemoryScope,
    f: AdminFilter,
    *,
    status: str = "active",
    q: Optional[str] = None,
    sort: str = "create_time",
    order: str = "desc",
    page: int = 1,
    page_size: int = 20,
) -> tuple[int, list[DBMemRelation]]:
    """关系列表，返回 `(总数, 当前页)`。关键词按谓词包含。

    主语 / 宾语实体的名字不在这里配：它们是别的行，可见性要按当前身份逐行判，
    由路由用 :func:`visible_entity_names` 一次批量取。
    """
    _validate_sort_order(sort, order, _SIMPLE_SORTS)
    status_condition = _simple_status_q(status)
    size = _validate_page(page, page_size)
    if _person_filter_is_empty(f, "关系"):
        return 0, []

    queryset = scope.apply(DBMemRelation.all(), MemTable.RELATION, f).filter(status_condition)
    if q is not None and q.strip():
        keyword = q.strip()[:_MAX_KEYWORD_LENGTH]
        queryset = queryset.filter(predicate__icontains=keyword)

    total = await queryset.count()
    items = await queryset.order_by(_order_by(sort, order)).offset((page - 1) * size).limit(size)
    return total, list(items)


async def memory_stats(scope: AdminMemoryScope, f: AdminFilter) -> dict[str, int]:
    """请求范围内的七个计数：正常状态的段落（及其中情景 / 语义两类）、事件、实体、关系，与近 7 天的强化记录

    四张记忆表都从 `scope.apply` 取数，「正常状态」是 `is_inactive=False`。

    强化记录表没有实例对、人设、来源频道这几列（只有一个 `workspace_id`），范围算不到它头上，
    所以按**目标**算：记录指着的段落 / 关系在范围内（`target_type` + `target_id` 对上范围内那张表
    的主键子查询）才计。目标行不看状态——记录说的是「这 7 天里强化过几次」，目标后来失活了，
    那几次也还是发生过。指着实体的记录不计：没有任何写入方会写这种记录。

    开销：四张表六条 `COUNT`，加两条带主键子查询的 `COUNT`（强化记录各按目标类型半连接一次）。
    """
    if _person_filter_is_empty(f, "统计"):
        return {
            "paragraph_count": 0,
            "episodic_count": 0,
            "semantic_count": 0,
            "episode_count": 0,
            "entity_count": 0,
            "relation_count": 0,
            "reinforcement_count_7d": 0,
        }

    paragraphs = scope.apply(DBMemParagraph.all(), MemTable.PARAGRAPH, f)
    relations = scope.apply(DBMemRelation.all(), MemTable.RELATION, f)
    active_paragraphs = paragraphs.filter(is_inactive=False)

    cutoff = db_now() - timedelta(days=7)
    reinforcement_count = 0
    for target_type, targets in ((TargetType.PARAGRAPH, paragraphs), (TargetType.RELATION, relations)):
        reinforcement_count += await DBMemReinforcementLog.filter(
            target_type=target_type,
            target_id__in=Subquery(targets.values("id")),
            create_time__gte=cutoff,
        ).count()

    return {
        "paragraph_count": await active_paragraphs.count(),
        "episodic_count": await active_paragraphs.filter(cognitive_type=CognitiveType.EPISODIC).count(),
        "semantic_count": await active_paragraphs.filter(cognitive_type=CognitiveType.SEMANTIC).count(),
        "episode_count": await scope.apply(DBMemEpisode.all(), MemTable.EPISODE, f).filter(is_inactive=False).count(),
        "entity_count": await scope.apply(DBMemEntity.all(), MemTable.ENTITY, f).filter(is_inactive=False).count(),
        "relation_count": await relations.filter(is_inactive=False).count(),
        "reinforcement_count_7d": reinforcement_count,
    }


async def list_quarantine(
    scope: AdminMemoryScope,
    f: AdminFilter,
    *,
    page: int = 1,
    page_size: int = 20,
) -> tuple[int, list[QuarantineEntry]]:
    """隔离区的段落与 episode 合并列表。

    两张表的行数都可能很大，但「按隔离时间倒序」的合并只能做在内存里。两边各取前
    `page * page_size` 条（不是全量）就够覆盖前 `page` 页：任何落在第 `page` 页的条目，
    在它自己那张表里的名次一定不超过 `page * page_size`。上限因此是 `2 * page * page_size`。
    """
    size = _validate_page(page, page_size)
    limit = page * size

    paragraph_base = scope.apply(
        DBMemParagraph.filter(is_inactive=True, quarantined_at__isnull=False),
        MemTable.PARAGRAPH,
        f,
    )
    # 人这一维只挂在段落上；隔离区是两类数据的合并视图，按人筛选时 episode 一侧不参与
    # 这条筛选（它本来就没有「涉及的人」），否则整个查询会因字段不存在而报错。
    episode_filter = replace(f, person_accounts=None)
    episode_base = scope.apply(
        DBMemEpisode.filter(is_inactive=True, quarantined_at__isnull=False),
        MemTable.EPISODE,
        episode_filter,
    )

    total = await paragraph_base.count() + await episode_base.count()
    paragraphs = await paragraph_base.order_by("-quarantined_at").limit(limit)
    episodes = await episode_base.order_by("-quarantined_at").limit(limit)

    entries: list[QuarantineEntry] = [
        QuarantineEntry(
            memory_type="paragraph",
            id=row.id,
            title_or_summary=row.summary or row.content[:80],
            origin_chat_key=row.origin_chat_key,
            quarantined_at=row.quarantined_at,
            quarantine_reason=row.quarantine_reason,
            blocked_round_hits=row.blocked_round_hits,
            cognitive_type=row.cognitive_type.value if row.cognitive_type is not None else None,
            knowledge_type=row.knowledge_type.value if row.knowledge_type is not None else None,
            adapter_key=row.adapter_key,
            instance_key=row.instance_key,
        )
        for row in paragraphs
        if row.quarantined_at is not None
    ]
    entries.extend(
        QuarantineEntry(
            memory_type="episode",
            id=row.id,
            title_or_summary=row.title,
            origin_chat_key=row.origin_chat_key,
            quarantined_at=row.quarantined_at,
            quarantine_reason=row.quarantine_reason,
            blocked_round_hits=row.blocked_round_hits,
            adapter_key=row.adapter_key,
            instance_key=row.instance_key,
        )
        for row in episodes
        if row.quarantined_at is not None
    )
    entries.sort(key=lambda entry: entry.quarantined_at, reverse=True)
    start = (page - 1) * size
    return total, entries[start : start + size]


_ITEM_MODELS: dict[str, type[Any]] = {
    "paragraph": DBMemParagraph,
    "episode": DBMemEpisode,
    "relation": DBMemRelation,
    "entity": DBMemEntity,
}


async def load_item(
    memory_type: str,
    item_id: int,
) -> Optional[DBMemParagraph | DBMemEpisode | DBMemRelation | DBMemEntity]:
    """按主键取一行，类型非法报 400，取不到返回 `None`。

    **不判权限**：归属由路由用 `admin_row_visible` 判，服务层拿不到用户身份。把权限判断
    放在路由的同一个守卫里，才能保证「不存在」与「无权访问」对外响应逐字相同。
    """
    model = _ITEM_MODELS.get(memory_type)
    if model is None:
        raise ValidationError(reason=f"未知的记忆类型: {memory_type}")
    return await model.get_or_none(id=item_id)


async def build_paragraph_detail(
    row: DBMemParagraph,
    *,
    episode_visible: Callable[[DBMemEpisode], Awaitable[bool]],
    with_people: bool = True,
) -> dict[str, Any]:
    """段落详情：模型字典 + 状态、涉及的人、来源频道、所属 episode、强化次数。

    涉及的人的显示名与列表同一处（`person_labels`）：昵称取来源频道里最近的发言，
    称呼取段落自己实例的好感记录。

    所属事件与「按事件分组」同一个口径：段落可见不等于它指着的事件可见（脏数据里段落与事件
    可以分属两个租户）。`episode_visible` 由路由按当前身份给（看事件行自己的实例对）；看不见
    或已经没了时只给编号，`title` 为空串、`visible` 为假。服务层拿不到用户身份，所以这一步
    做成必填参数，调用方不会忘。
    """
    from nekro_agent.services.memory.person_labels import label_paragraph_persons
    from nekro_agent.services.memory.persons import load_person_accounts

    # 「涉及的人」的显示名取自这一行的实例的好感记录与来源频道的发言，来源频道名取自频道表：
    # 这些都默认「这一行的实例是当前身份的」。行只是因为所在工作区归当前身份才可见时
    # （`with_people=False`），这个前提不成立，一样都不查——查了就是把别的租户的账号、
    # 昵称、称呼、频道名带出来。
    persons: list[dict[str, Any]] = []
    if with_people:
        accounts = await load_person_accounts([row.id])
        persons = [label.as_dict() for label in (await label_paragraph_persons([row], accounts))[row.id]]

    channel_name = ""
    if with_people and row.origin_chat_key:
        channel = await DBChatChannel.filter(Q(chat_key=row.origin_chat_key)).order_by("id").first()
        if channel is not None:
            channel_name = channel.channel_name or ""

    episode: Optional[dict[str, Any]] = None
    if row.episode_id is not None:
        episode_row = await DBMemEpisode.get_or_none(id=row.episode_id)
        if episode_row is not None and await episode_visible(episode_row):
            episode = {"id": episode_row.id, "title": episode_row.title, "visible": True}
        else:
            episode = {"id": row.episode_id, "title": "", "visible": False}

    reinforcement_count = await DBMemReinforcementLog.filter(
        target_type=TargetType.PARAGRAPH,
        target_id=row.id,
    ).count()

    payload = row.to_dict() | {
        "status": paragraph_status(row),
        "is_sensitive": row.is_sensitive,
        "persons": persons,
        "origin_channel_name": channel_name,
        "episode": episode,
        "reinforcement_count": reinforcement_count,
    }
    weight = effective_weight_of(row)
    if weight is not None:
        payload["effective_weight"] = weight
    return payload


def effective_weight_of(row: DBMemParagraph | DBMemRelation) -> Optional[float]:
    """读时衰减后的有效权重，用模型上现成的算法；算不出来返回 `None`（调用方略去这一项）

    算不出来只有一种已知情形：行上的半衰期是 0（除零）。它不该让整条详情报错。
    """
    try:
        return float(row.compute_effective_weight(time.time()))
    except (ArithmeticError, AttributeError, TypeError, ValueError):
        return None


def _int_ids(raw: Any) -> list[int]:
    """把 JSON 列里记的一串编号收成去重的正整数；不是列表、不是编号的一律丢掉"""
    if not isinstance(raw, list):
        return []
    result: list[int] = []
    for value in raw:
        number: Optional[int] = None
        if isinstance(value, bool):
            continue
        if isinstance(value, int):
            number = value
        elif isinstance(value, str) and value.isascii() and value.isdigit() and len(value) <= 10:
            number = int(value)
        if number is not None and 0 < number <= _INT32_MAX:
            result.append(number)
    return list(dict.fromkeys(result))


async def visible_entity_names(entity_ids: Iterable[int], *, visible: RowVisible) -> dict[int, str]:
    """一批实体的规范名：一次批量取回，再逐行问 `visible`；行不在或看不见的不进结果

    给关系的主语 / 宾语配名字用。关系可见不等于它指着的实体可见（脏数据里两者可以分属两个
    租户），所以实体行自己再判一次。`visible` 是必填参数，调用方不会忘。
    """
    ids = _int_ids(list(entity_ids))
    names: dict[int, str] = {}
    for chunk in _chunks(ids):
        for entity in await DBMemEntity.filter(id__in=chunk).order_by("id"):
            if await visible(entity):
                names[entity.id] = entity.canonical_name
    return names


async def relation_detail_extras(row: DBMemRelation, *, visible: RowVisible) -> dict[str, Any]:
    """关系详情在模型字典之外多给的几项：主语 / 宾语名与有效权重

    名字的规则与关系列表一致：实体行不在、或当前身份看不见时是空串。
    """
    names = await visible_entity_names([row.subject_entity_id, row.object_entity_id], visible=visible)
    extras: dict[str, Any] = {
        "subject_name": names.get(row.subject_entity_id, ""),
        "object_name": names.get(row.object_entity_id, ""),
    }
    weight = effective_weight_of(row)
    if weight is not None:
        extras["effective_weight"] = weight
    return extras


async def episode_detail_extras(row: DBMemEpisode, *, visible: RowVisible) -> dict[str, Any]:
    """事件详情在模型字典之外多给的两项：参与实体与成员段落

    两者都是「别的行」：事件可见不等于它记着的实体、段落可见，所以逐行问 `visible`，
    看不见的直接不列。成员段落按事件时间排，最多 `_EPISODE_MEMBER_LIMIT` 条——上限数的是
    看得见的条数，不是取回来的条数。
    """
    participants: list[dict[str, Any]] = []
    for chunk in _chunks(_int_ids(row.participant_entity_ids)):
        for entity in await DBMemEntity.filter(id__in=chunk).order_by("id"):
            if await visible(entity):
                participants.append(
                    {"id": entity.id, "name": entity.canonical_name, "entity_type": entity.entity_type.value},
                )

    members: list[dict[str, Any]] = []
    member_ids = _int_ids(row.paragraph_ids)[:_BATCH_SIZE]
    if member_ids:
        for paragraph in await DBMemParagraph.filter(id__in=member_ids).order_by("event_time", "id"):
            if len(members) >= _EPISODE_MEMBER_LIMIT:
                break
            if not await visible(paragraph):
                continue
            members.append(
                {
                    "id": paragraph.id,
                    "summary": paragraph.summary or paragraph.content[:72],
                    "cognitive_type": paragraph.cognitive_type.value,
                    "event_time": paragraph.event_time.isoformat() if paragraph.event_time else None,
                },
            )
    return {"participant_entities": participants, "paragraphs": members}


async def trace_paragraph(row: DBMemParagraph, *, origin_visible: bool = True) -> Any:
    """管理端的追溯：全量视角、不脱敏，直接复用召回侧的锚点逻辑。

    锚点消息给全文（`preview_chars=None`）：管理员追溯就是为了看原话；给模型用的工具出口
    走同一个函数的默认值，仍只有前 200 字。

    `origin_visible` 为假时（来源频道不归当前身份），按跨频道同一个形状返回：不查消息表，
    来源频道、锚点与锚点时间都置空，`cross_channel` 为真。原话与发言人昵称是按来源频道去
    聊天记录表里取的，频道不是自己的，取到的就是别人的。
    """
    from nekro_agent.services.memory.instance_scope import MemoryScope
    from nekro_agent.services.memory.query_service import (
        MemoryObjectType,
        MemoryOriginTraceResponse,
        trace_workspace_memory_origin,
    )

    if not origin_visible:
        return MemoryOriginTraceResponse(
            workspace_id=row.workspace_id,
            memory_type=MemoryObjectType.PARAGRAPH.value,
            memory_id=row.id,
            origin_kind=row.origin_kind.value,
            origin_ref=row.origin_ref,
            cross_channel=True,
            messages=[],
        )

    return await trace_workspace_memory_origin(
        row.workspace_id,
        MemoryObjectType.PARAGRAPH,
        row.id,
        scope=MemoryScope.unrestricted(),
        preview_chars=None,
    )


# ---------------------------------------------------------------------------
# 编辑
# ---------------------------------------------------------------------------


async def _validated_person_accounts(row: DBMemParagraph, accounts: Sequence[str]) -> list[str]:
    """校验「涉及的人」只能来自来源频道里发过言的非 Bot 账号。

    这是隐私边界：页面能选谁，就等于能把这段记忆关联到谁；不校验等于让管理员把任意账号
    （包括从未在这个频道出现过的）挂到记忆上，之后「跟人走」的召回就会把它带给那个人。
    """
    from nekro_agent.services.memory.persons import BOT_SENDER_ID, resolve_bot_account

    normalized = sorted({account.strip() for account in accounts if account and account.strip()})
    if len(normalized) > _MAX_PERSON_ACCOUNTS:
        raise ValidationError(reason=f"涉及的人最多 {_MAX_PERSON_ACCOUNTS} 个")
    if not normalized:
        return []
    if not row.origin_chat_key:
        raise ValidationError(reason="这段记忆没有来源频道，无法校验涉及的人")

    bot_account = await resolve_bot_account(row.adapter_key, row.instance_key)
    for account in normalized:
        if bot_account is not None and account == bot_account:
            raise ValidationError(reason=f"账号 {account} 是 Bot 自己，不能算作涉及的人")
        appeared = (
            await DBChatMessage.filter(
                Q(chat_key=row.origin_chat_key) & Q(platform_userid=account),
            )
            .exclude(sender_id=BOT_SENDER_ID)
            .exists()
        )
        if not appeared:
            raise ValidationError(reason=f"账号 {account} 没有在来源频道发过言，不能算作涉及的人")
    return normalized


async def edit_paragraph(
    row: DBMemParagraph,
    *,
    content: Optional[str],
    summary: Optional[str],
    person_accounts: Optional[list[str]],
    editor: str,
) -> DBMemParagraph:
    """编辑段落。正常状态同步向量；隔离 / 删除状态只改数据库，放回时会重嵌。"""
    from nekro_agent.services.memory.embedding_service import embed_text
    from nekro_agent.services.memory.persons import (
        build_paragraph_payload,
        load_person_accounts,
        replace_paragraph_persons,
    )
    from nekro_agent.services.memory.qdrant_manager import memory_qdrant_manager

    content_updated = False
    update_fields: list[str] = ["last_manual_action", "last_manual_action_at", "update_time"]
    if content is not None:
        if not content.strip():
            raise ValidationError(reason="段落正文不能为空")
        content_updated = content != row.content
        row.content = content
        update_fields.append("content")
    if summary is not None:
        row.summary = summary[:512]
        update_fields.append("summary")

    normalized_persons: Optional[list[str]] = None
    if person_accounts is not None:
        # 名单与现有的一样就当没改人：校验只防「新挂上一个人」，而来源频道被永久删除、聊天记录
        # 被清空之后，原样带回来的名单也过不了校验，只改错字的保存会被整个拒绝
        requested = sorted({account.strip() for account in person_accounts if account and account.strip()})
        current = (await load_person_accounts([row.id])).get(row.id, [])
        if requested != current:
            normalized_persons = await _validated_person_accounts(row, person_accounts)
            await replace_paragraph_persons(row.id, normalized_persons)

    row.last_manual_action = "edit"
    row.last_manual_action_at = datetime.now(timezone.utc)
    await row.save(update_fields=update_fields)
    logger.info(f"管理端编辑段落: paragraph_id={row.id}, editor={editor}")

    # 隔离 / 已删除的段落不碰向量：它的点已经删掉，此时写回会让这条内容重新具备被检索
    # 的形状，而列表里的状态仍是隔离。
    if paragraph_status(row) != "active":
        return row

    try:
        if content_updated:
            embedding = await embed_text(row.content)
            await memory_qdrant_manager.upsert_paragraph(
                paragraph_id=row.id,
                embedding=embedding,
                payload=await build_paragraph_payload(row),
            )
            if not row.embedding_ref:
                # 与沉淀写入侧同一规则：向量 ID 就是段落主键的字符串。
                row.embedding_ref = str(row.id)
                await row.save(update_fields=["embedding_ref", "update_time"])
        elif normalized_persons is not None:
            await memory_qdrant_manager.set_paragraph_payload([row.id], {"person_accounts": normalized_persons})
    except Exception as e:
        logger.warning(f"编辑后刷新段落向量失败: paragraph_id={row.id}, error={e}")
    return row


async def edit_episode(
    row: DBMemEpisode,
    *,
    title: Optional[str],
    narrative_summary: Optional[str],
) -> DBMemEpisode:
    """编辑 episode 的标题与叙事摘要（没有向量，只写数据库）。"""
    update_fields = ["update_time"]
    if title is not None:
        if not title.strip():
            raise ValidationError(reason="episode 标题不能为空")
        row.title = title
        update_fields.append("title")
    if narrative_summary is not None:
        if not narrative_summary.strip():
            raise ValidationError(reason="episode 叙事摘要不能为空")
        row.narrative_summary = narrative_summary
        update_fields.append("narrative_summary")
    await row.save(update_fields=update_fields)
    return row


# ---------------------------------------------------------------------------
# 动作
# ---------------------------------------------------------------------------


_ACTION_WHITELIST: dict[str, frozenset[str]] = {
    "paragraph": frozenset(
        {"freeze", "unfreeze", "protect", "unprotect", "reinforce", "demote", "quarantine", "restore"},
    ),
    "episode": frozenset({"quarantine", "restore"}),
    "relation": frozenset({"reinforce", "demote"}),
    "entity": frozenset(),
}


def _normalized_reason(reason: str) -> str:
    normalized = (reason or "manual").strip() or "manual"
    return normalized[:16]


def _strength(value: Optional[float], *, default: float) -> float:
    amount = default if value is None else value
    if amount < 0.05 or amount > 1.0:
        raise ValidationError(reason="权重调整幅度必须在 0.05 与 1.0 之间")
    return amount


async def _delete_vectors(ids: Sequence[int]) -> bool:
    """批量删点；失败只记日志，由调用方决定是否标记 `vectors_failed`。"""
    from nekro_agent.services.memory.qdrant_manager import memory_qdrant_manager

    if not ids:
        return True
    try:
        deleted = await memory_qdrant_manager.delete_paragraphs(list(ids))
    except Exception as e:
        logger.error(f"删除段落向量失败: count={len(ids)}, error={e}")
        return False
    if deleted < len(ids):
        logger.error(f"删除段落向量不完整: requested={len(ids)}, deleted={deleted}")
        return False
    return True


async def quarantine(row: DBMemParagraph | DBMemEpisode, *, reason: str = "manual") -> None:
    """隔离一条记忆：先写数据库，提交后删向量。

    行已隔离时是空操作（幂等）；已删除 / 已清理的行不能隔离——那不是「把一条正常记忆
    收起来」，而是改变一条已经不在注入集合里的行的语义。
    """
    from nekro_agent.services.memory.qdrant_manager import memory_qdrant_manager

    if isinstance(row, DBMemParagraph):
        current = paragraph_status(row)
    elif isinstance(row, DBMemEpisode):
        current = episode_status(row)
    else:
        raise ValidationError(reason="该类型不支持隔离")

    if current == "quarantined":
        return
    if current != "active":
        raise ValidationError(reason="只有正常状态的记忆可以隔离")

    now = datetime.now(timezone.utc)
    row.is_inactive = True
    row.quarantined_at = now
    row.quarantine_reason = _normalized_reason(reason)
    update_fields = ["is_inactive", "quarantined_at", "quarantine_reason", "update_time"]
    if isinstance(row, DBMemParagraph):
        row.last_manual_action = "quarantine"
        row.last_manual_action_at = now
        update_fields.extend(["last_manual_action", "last_manual_action_at"])
    await row.save(update_fields=update_fields)

    if isinstance(row, DBMemParagraph):
        # 数据库已经提交：删点失败时点还在，但召回回表按库里的 is_inactive 排除
        # （`retriever.py` 的段落回表），取不到行就不会注入，因此记 ERROR 而不是回滚。
        try:
            deleted = await memory_qdrant_manager.delete_paragraph(row.id)
        except Exception as e:
            logger.error(f"隔离后删除段落向量失败: paragraph_id={row.id}, error={e}")
            return
        if not deleted:
            logger.error(f"隔离后删除段落向量失败: paragraph_id={row.id}")


async def restore(row: DBMemParagraph | DBMemEpisode) -> None:
    """放回一条隔离的记忆。

    段落先重嵌并写点，再改数据库；数据库写失败时尽力把刚写的点删掉（fail-closed）。
    episode 没有向量，只改数据库。
    """
    from nekro_agent.services.memory.embedding_service import embed_text
    from nekro_agent.services.memory.persons import build_paragraph_payload
    from nekro_agent.services.memory.qdrant_manager import memory_qdrant_manager

    is_paragraph = isinstance(row, DBMemParagraph)
    if is_paragraph:
        current = paragraph_status(row)
    elif isinstance(row, DBMemEpisode):
        current = episode_status(row)
    else:
        raise ValidationError(reason="该类型不支持放回")
    if current != "quarantined":
        raise ValidationError(reason="只有隔离状态的记忆可以放回")

    now = datetime.now(timezone.utc)
    if is_paragraph and isinstance(row, DBMemParagraph):
        # 嵌入失败就直接抛出，数据库与向量都没有改动。
        embedding = await embed_text(row.content)
        old_state = (row.is_inactive, row.quarantined_at, row.quarantine_reason, row.blocked_round_hits)
        row.is_inactive = False
        row.quarantined_at = None
        row.quarantine_reason = ""
        row.blocked_round_hits = 0
        row.last_manual_action = "restore"
        row.last_manual_action_at = now
        try:
            written = await memory_qdrant_manager.upsert_paragraph(
                paragraph_id=row.id,
                embedding=embedding,
                payload=await build_paragraph_payload(row),
            )
            if not written:
                raise RuntimeError("向量写入返回失败")
        except Exception as e:
            row.is_inactive, row.quarantined_at, row.quarantine_reason, row.blocked_round_hits = old_state
            logger.error(f"放回段落时写入向量失败: paragraph_id={row.id}, error={e}")
            try:
                await memory_qdrant_manager.delete_paragraph(row.id)
            except Exception as delete_error:
                logger.error(f"放回失败后清理向量也失败: paragraph_id={row.id}, error={delete_error}")
            raise

        update_fields = [
            "is_inactive",
            "quarantined_at",
            "quarantine_reason",
            "blocked_round_hits",
            "last_manual_action",
            "last_manual_action_at",
            "update_time",
        ]
        if not row.embedding_ref:
            row.embedding_ref = str(row.id)
            update_fields.append("embedding_ref")
        try:
            await row.save(update_fields=update_fields)
        except Exception:
            # 行仍是隔离状态，但点已经写成正常状态；删掉它才是 fail-closed。
            try:
                await memory_qdrant_manager.delete_paragraph(row.id)
            except Exception as delete_error:
                logger.error(f"放回写库失败后清理向量也失败: paragraph_id={row.id}, error={delete_error}")
            raise
        return

    # episode：没有向量，只改数据库。
    assert isinstance(row, DBMemEpisode)
    row.is_inactive = False
    row.quarantined_at = None
    row.quarantine_reason = ""
    row.blocked_round_hits = 0
    await row.save(
        update_fields=[
            "is_inactive",
            "quarantined_at",
            "quarantine_reason",
            "blocked_round_hits",
            "update_time",
        ],
    )


async def quarantine_paragraphs(ids: Iterable[int], *, reason: str = "manual") -> list[int]:
    """批量隔离段落：一条 UPDATE 只改正常状态的行，返回实际改动的 ID，提交后批量删点。

    供管理端批量使用。先按批次查出「当前仍是正常状态」的 ID，再带着 `is_inactive=False`
    更新，重复执行时已隔离的行不会被再写一次。
    """
    changed = await mark_paragraphs_quarantined(ids, reason=reason)
    await _delete_vectors(changed)
    return changed


async def mark_paragraphs_quarantined(ids: Iterable[int], *, reason: str = "manual") -> list[int]:
    """只改数据库、不删向量的批量隔离，返回实际改动的 ID。

    给需要把隔离与别的写入放进**同一个事务**的调用方（自动隔离：加计数与转隔离要么都
    提交、要么都不提交）。向量不参与数据库事务，调用方须在事务提交后再用
    :func:`delete_paragraph_vectors` 删点。
    """
    unique = _unique_ids(ids)
    changed: list[int] = []
    now = datetime.now(timezone.utc)
    normalized_reason = _normalized_reason(reason)
    for start in range(0, len(unique), _BATCH_SIZE):
        chunk = unique[start : start + _BATCH_SIZE]
        if not chunk:
            continue
        matched = [int(value) for value in await DBMemParagraph.filter(id__in=chunk, is_inactive=False).values_list("id", flat=True)]
        if not matched:
            continue
        await DBMemParagraph.filter(id__in=matched, is_inactive=False).update(
            is_inactive=True,
            quarantined_at=now,
            quarantine_reason=normalized_reason,
            last_manual_action="quarantine",
            last_manual_action_at=now,
        )
        changed.extend(matched)
    return changed


async def delete_paragraph_vectors(ids: Sequence[int]) -> bool:
    """批量删点；失败只记日志并返回 False（召回回表按 is_inactive 排除，不会因此注入）。"""
    return await _delete_vectors(ids)


async def quarantine_episodes(ids: Iterable[int], *, reason: str = "manual") -> list[int]:
    """批量隔离 episode；episode 没有向量，改完数据库即完成。"""
    unique = _unique_ids(ids)
    changed: list[int] = []
    now = datetime.now(timezone.utc)
    normalized_reason = _normalized_reason(reason)
    for start in range(0, len(unique), _BATCH_SIZE):
        chunk = unique[start : start + _BATCH_SIZE]
        if not chunk:
            continue
        matched = [int(value) for value in await DBMemEpisode.filter(id__in=chunk, is_inactive=False).values_list("id", flat=True)]
        if not matched:
            continue
        await DBMemEpisode.filter(id__in=matched, is_inactive=False).update(
            is_inactive=True,
            quarantined_at=now,
            quarantine_reason=normalized_reason,
        )
        changed.extend(matched)
    return changed


async def apply_action(
    memory_type: str,
    row: DBMemParagraph | DBMemEpisode | DBMemRelation | DBMemEntity,
    action: str,
    *,
    value: Optional[float] = None,
) -> None:
    """按白名单执行一个动作；数值动作的默认值与工作区页一致。"""
    allowed = _ACTION_WHITELIST.get(memory_type)
    if allowed is None:
        raise ValidationError(reason=f"未知的记忆类型: {memory_type}")
    if action not in allowed:
        raise ValidationError(reason=f"{memory_type} 不支持动作 {action}")

    now = datetime.now(timezone.utc)
    if action == "reinforce":
        if not isinstance(row, (DBMemParagraph, DBMemRelation)):
            raise ValidationError(reason="该类型不支持强化")
        await row.reinforce(_strength(value, default=0.2))
        return

    if action == "demote":
        delta = _strength(value, default=0.2)
        if isinstance(row, DBMemParagraph):
            row.manual_weight_delta -= delta
            row.last_manual_action = "demote"
            row.last_manual_action_at = now
            await row.save(
                update_fields=["manual_weight_delta", "last_manual_action", "last_manual_action_at", "update_time"],
            )
        elif isinstance(row, DBMemRelation):
            row.base_weight = max(0.0, row.base_weight - delta)
            await row.save(update_fields=["base_weight", "update_time"])
        else:
            raise ValidationError(reason="该类型不支持降权")
        return

    if action in {"freeze", "unfreeze"}:
        if not isinstance(row, DBMemParagraph):
            raise ValidationError(reason="当前仅段落记忆支持冻结")
        row.is_frozen = action == "freeze"
        row.last_manual_action = action
        row.last_manual_action_at = now
        await row.save(update_fields=["is_frozen", "last_manual_action", "last_manual_action_at", "update_time"])
        return

    if action in {"protect", "unprotect"}:
        if not isinstance(row, DBMemParagraph):
            raise ValidationError(reason="当前仅段落记忆支持保护")
        row.is_protected = action == "protect"
        row.last_manual_action = action
        row.last_manual_action_at = now
        await row.save(update_fields=["is_protected", "last_manual_action", "last_manual_action_at", "update_time"])
        return

    if action == "quarantine":
        await quarantine(row)
        return

    if action == "restore":
        await restore(row)
        return

    raise ValidationError(reason=f"未知的动作: {action}")


# ---------------------------------------------------------------------------
# 删除
# ---------------------------------------------------------------------------


@dataclass
class HardDeleteReport:
    """一次真删连带删掉的行数；`vectors_failed` 只表示提交后删点是否完整。"""

    paragraphs: int = 0
    persons: int = 0
    relations: int = 0
    episodes: int = 0
    entities: int = 0
    reinforcement_logs: int = 0
    vectors_failed: bool = False


async def soft_delete(
    memory_type: str,
    row: DBMemParagraph | DBMemEpisode | DBMemRelation | DBMemEntity,
) -> None:
    """软删：写 `is_inactive`，段落 / episode 清掉隔离字段，段落删点。"""
    now = datetime.now(timezone.utc)
    if memory_type == "paragraph" and isinstance(row, DBMemParagraph):
        row.is_inactive = True
        row.quarantined_at = None
        row.quarantine_reason = ""
        row.last_manual_action = "delete"
        row.last_manual_action_at = now
        await row.save(
            update_fields=[
                "is_inactive",
                "quarantined_at",
                "quarantine_reason",
                "last_manual_action",
                "last_manual_action_at",
                "update_time",
            ],
        )
        await _delete_vectors([row.id])
        return

    if memory_type == "episode" and isinstance(row, DBMemEpisode):
        row.is_inactive = True
        row.quarantined_at = None
        row.quarantine_reason = ""
        await row.save(update_fields=["is_inactive", "quarantined_at", "quarantine_reason", "update_time"])
        # 按 episode_id 定位，不加工作区条件：episode 是全局主键，成员段落可能跨工作区
        # （存量数据），漏清会让它们继续挂在一个已删除的 episode 下。
        await DBMemParagraph.filter(episode_id=row.id).update(episode_id=None, episode_phase=None)
        return

    if memory_type in {"relation", "entity"} and isinstance(row, (DBMemRelation, DBMemEntity)):
        row.is_inactive = True
        await row.save(update_fields=["is_inactive", "update_time"])
        return

    raise ValidationError(reason=f"未知的记忆类型: {memory_type}")


def _unique_ids(ids: Iterable[int]) -> list[int]:
    return list(dict.fromkeys(int(item_id) for item_id in ids))


def _chunks(values: Sequence[int]) -> list[list[int]]:
    return [list(values[start : start + _BATCH_SIZE]) for start in range(0, len(values), _BATCH_SIZE)]


async def _episode_ids_of_paragraphs(chunk: Sequence[int]) -> set[int]:
    rows = await DBMemParagraph.filter(id__in=list(chunk)).values_list("episode_id", flat=True)
    return {int(value) for value in rows if value is not None}


async def _paragraph_relation_ids(chunk: Sequence[int]) -> list[int]:
    rows = await DBMemRelation.filter(paragraph_id__in=list(chunk)).values_list("id", flat=True)
    return [int(value) for value in rows]


async def preview_hard_delete_paragraphs(ids: Iterable[int]) -> HardDeleteReport:
    """只数不删：批量预览与确认框要显示的连带条数。"""
    unique = _unique_ids(ids)
    report = HardDeleteReport()
    if not unique:
        return report

    episode_ids: set[int] = set()
    for chunk in _chunks(unique):
        report.persons += await DBMemParagraphPerson.filter(paragraph_id__in=chunk).count()
        report.reinforcement_logs += await DBMemReinforcementLog.filter(
            target_type=TargetType.PARAGRAPH,
            target_id__in=chunk,
        ).count()
        relation_ids = await _paragraph_relation_ids(chunk)
        report.relations += len(relation_ids)
        for relation_chunk in _chunks(relation_ids):
            report.reinforcement_logs += await DBMemReinforcementLog.filter(
                target_type=TargetType.RELATION,
                target_id__in=relation_chunk,
            ).count()
        episode_ids |= await _episode_ids_of_paragraphs(chunk)
        report.paragraphs += await DBMemParagraph.filter(id__in=chunk).count()
    for chunk in _chunks(sorted(episode_ids)):
        report.episodes += await DBMemEpisode.filter(id__in=chunk).count()
    return report


async def hard_delete_paragraphs(ids: Iterable[int]) -> HardDeleteReport:
    """真删段落及其连带数据：一个事务里删 PostgreSQL，提交后删向量。

    删除顺序照设计稿：强化日志 → 涉及的人 → 关系（连带它们的日志）→ 包含这些段落的
    episode（整条删，其余成员清空归属）→ 段落行。关系先于段落删，episode 先于段落删都
    只是风格；真正必须的是关联行先于主行，否则会留下指向不存在段落的孤儿行。
    """
    unique = _unique_ids(ids)
    report = HardDeleteReport()
    if not unique:
        return report

    episode_ids: set[int] = set()
    async with in_transaction():
        for chunk in _chunks(unique):
            report.persons += await DBMemParagraphPerson.filter(paragraph_id__in=chunk).delete()
            report.reinforcement_logs += await DBMemReinforcementLog.filter(
                target_type=TargetType.PARAGRAPH,
                target_id__in=chunk,
            ).delete()
            relation_ids = await _paragraph_relation_ids(chunk)
            for relation_chunk in _chunks(relation_ids):
                report.reinforcement_logs += await DBMemReinforcementLog.filter(
                    target_type=TargetType.RELATION,
                    target_id__in=relation_chunk,
                ).delete()
            report.relations += await DBMemRelation.filter(paragraph_id__in=chunk).delete()
            episode_ids |= await _episode_ids_of_paragraphs(chunk)
            report.paragraphs += await DBMemParagraph.filter(id__in=chunk).delete()

        for chunk in _chunks(sorted(episode_ids)):
            await DBMemParagraph.filter(episode_id__in=chunk).update(episode_id=None, episode_phase=None)
            report.episodes += await DBMemEpisode.filter(id__in=chunk).delete()

    report.vectors_failed = not await _delete_vectors(unique)
    return report


async def hard_delete_episodes(ids: Iterable[int]) -> HardDeleteReport:
    """真删 episode：只删 episode 行，成员段落的归属清空，段落本身不动。"""
    unique = _unique_ids(ids)
    report = HardDeleteReport()
    if not unique:
        return report
    async with in_transaction():
        for chunk in _chunks(unique):
            await DBMemParagraph.filter(episode_id__in=chunk).update(episode_id=None, episode_phase=None)
            report.episodes += await DBMemEpisode.filter(id__in=chunk).delete()
    return report


async def hard_delete_relations(ids: Iterable[int]) -> HardDeleteReport:
    """真删关系，连同指向它们的强化日志。"""
    unique = _unique_ids(ids)
    report = HardDeleteReport()
    if not unique:
        return report
    async with in_transaction():
        for chunk in _chunks(unique):
            report.reinforcement_logs += await DBMemReinforcementLog.filter(
                target_type=TargetType.RELATION,
                target_id__in=chunk,
            ).delete()
            report.relations += await DBMemRelation.filter(id__in=chunk).delete()
    return report


async def hard_delete_entities(ids: Iterable[int]) -> HardDeleteReport:
    """真删实体；引用这些实体的关系一并真删，连同它们的强化日志。

    实体本身只是一个名字，变成孤儿的关系才是「还在被召回」的那一半，所以先删关系。
    """
    unique = _unique_ids(ids)
    report = HardDeleteReport()
    if not unique:
        return report

    relation_ids: set[int] = set()
    for chunk in _chunks(unique):
        rows = await DBMemRelation.filter(
            Q(subject_entity_id__in=chunk) | Q(object_entity_id__in=chunk),
        ).values_list("id", flat=True)
        relation_ids |= {int(value) for value in rows}

    async with in_transaction():
        for chunk in _chunks(sorted(relation_ids)):
            report.reinforcement_logs += await DBMemReinforcementLog.filter(
                target_type=TargetType.RELATION,
                target_id__in=chunk,
            ).delete()
            report.relations += await DBMemRelation.filter(id__in=chunk).delete()
        for chunk in _chunks(unique):
            report.entities += await DBMemEntity.filter(id__in=chunk).delete()
    return report


# ---------------------------------------------------------------------------
# 实例级统计与清空（划转 / 入组对话框）
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class InstanceMemoryCounts:
    """一个实例留在库里的记忆规模，供划转与入组对话框如实回显。

    `paragraphs` / `quarantined` 只数**域行**：工作区行跟着工作区走，不随实例划转，
    对话框里说的「跟着实例走」也不包括它们。`summaries` 按「频道 + 人设」计份数而不是
    版本数——一个频道最多保留几个版本，版本数不是运营能感知的单位。
    """

    paragraphs: int = 0
    quarantined: int = 0
    summaries: int = 0
    prompt_rounds: int = 0
    worldbook_books: int = 0
    worldbook_entries: int = 0
    affection_rows: int = 0
    affection_events: int = 0


async def count_instance_memory(adapter_key: str, instance_key: str) -> InstanceMemoryCounts:
    """数一个实例的记忆条数。

    可见范围仍由 :class:`AdminMemoryScope` 产出：这里要的是「这个实例对」的域行，
    不是「某个频道此刻能看到什么」，因此不走 `MemoryScope`。摘要、明细按频道归属，
    没有工作区分区，`AdminFilter` 只带实例对。

    世界书按书表的范围条件数：书的归属实例对是查询条件（走 `scope.apply`，不自己拼
    `adapter_key` / `instance_key`），条目再按书 ID 的子查询数——条目表没有归属列，
    它的范围永远算在书上，这里也不另写一套判据。
    """
    scope = AdminMemoryScope.for_pairs([(adapter_key, instance_key)])
    domain_filter = AdminFilter(partition="domain")

    paragraph_queryset = scope.apply(DBMemParagraph.all(), MemTable.PARAGRAPH, domain_filter)
    paragraphs = await paragraph_queryset.filter(is_inactive=False).count()
    quarantined = await paragraph_queryset.filter(is_inactive=True, quarantined_at__isnull=False).count()

    summary_queryset = scope.apply(DBMemChannelSummary.all(), MemTable.SUMMARY, AdminFilter())
    # DISTINCT 交给数据库：同一（频道, 人设）下每个保留的版本都是一行，这里要的是份数。
    summary_keys = await summary_queryset.distinct().values_list("chat_key", "preset_id")
    prompt_rounds = await scope.apply(DBMemPromptRound.all(), MemTable.PROMPT_ROUND, AdminFilter()).count()

    book_queryset = scope.apply(DBWbBook.all(), MemTable.WB_BOOK, AdminFilter())
    worldbook_books = await book_queryset.count()
    worldbook_entries = await DBWbEntry.filter(book_id__in=Subquery(book_queryset.values("id"))).count()

    affection_filter = {
        "adapter_key": adapter_key,
        "instance_key": instance_key,
        "domain_group_id": SELF_DOMAIN_GROUP_ID,
    }
    affection_rows = await DBAffection.filter(**affection_filter).count()
    affection_events = await DBAffectionEvent.filter(**affection_filter).count()

    return InstanceMemoryCounts(
        paragraphs=paragraphs,
        quarantined=quarantined,
        summaries=len(list(summary_keys)),
        prompt_rounds=prompt_rounds,
        worldbook_books=worldbook_books,
        worldbook_entries=worldbook_entries,
        affection_rows=affection_rows,
        affection_events=affection_events,
    )


async def purge_instance_domain_memory(adapter_key: str, instance_key: str) -> dict[str, int]:
    """真删一个实例的**域行**记忆、摘要、提示词明细与自成一域的好感，返回各类条数。

    ## 删什么、不删什么

    - 段落走 :func:`hard_delete_paragraphs`：它会连带「涉及的人」、强化日志、关系与
      包含这些段落的 episode，并在自己的事务提交后删向量；
    - 段落删完后仍留在本实例域内的 episode / 关系 / 实体再各走一次对应的真删函数，
      避免「段落删了、只挂在 episode 或实体上的行还在」；
    - 摘要与摘要暂停行、提示词明细按实例对真删；自成一域的好感（`domain_group_id = 0`
      且本行实例对）与事件整行删，软删过的事件也一样（删除就是要它看不见）；
    - 世界书按书表的范围条件真删（条目由外键级联删除）；条目在本进程正则熔断表里的
      记录在事务提交后逐个清掉，与删书接口同一个理由；
    - 工作区行（`workspace_id > 0`）一条都不碰：它们跟着工作区走，工作区有自己的归属。

    ## 事务与向量顺序

    `hard_delete_paragraphs` 自己开一个事务，并在提交后才删向量——向量库不参与数据库
    事务，把它放进事务里失败会连带回滚已经正确的删除。因此段落这一步单独调用，不包进
    外层事务。其余表没有向量，放在**一个**事务里（其中的 `hard_delete_*` 是嵌套保存点），
    失败时整体回滚，不会留下「摘要删了、好感还在」这种更难解释的中间态。

    代价是段落与其余表之间没有跨事务原子性：段落删掉之后其余表那一步失败时，这个实例
    的核心记忆已经不可恢复地删掉了（真删本来就是不可逆操作）。调用方会在失败时让请求
    报错，避免操作者以为整次清空没发生。
    """
    scope = AdminMemoryScope.for_pairs([(adapter_key, instance_key)])
    domain_filter = AdminFilter(partition="domain")

    paragraph_ids = [
        int(value)
        for value in await scope.apply(DBMemParagraph.all(), MemTable.PARAGRAPH, domain_filter).values_list(
            "id",
            flat=True,
        )
    ]

    counts: dict[str, int] = {
        "paragraphs": 0,
        "persons": 0,
        "relations": 0,
        "episodes": 0,
        "entities": 0,
        "reinforcement_logs": 0,
        "summaries": 0,
        "summary_states": 0,
        "prompt_rounds": 0,
        "worldbook_books": 0,
        "worldbook_entries": 0,
        "affection_rows": 0,
        "affection_events": 0,
        "state_channels": 0,
        "state_people": 0,
        "state_snapshots": 0,
        "vectors_failed": 0,
    }

    paragraph_report = await hard_delete_paragraphs(paragraph_ids)
    counts["paragraphs"] = paragraph_report.paragraphs
    counts["persons"] = paragraph_report.persons
    counts["relations"] = paragraph_report.relations
    counts["episodes"] = paragraph_report.episodes
    counts["entities"] = paragraph_report.entities
    counts["reinforcement_logs"] = paragraph_report.reinforcement_logs
    counts["vectors_failed"] = int(paragraph_report.vectors_failed)

    async with in_transaction():
        counts["summaries"] = await scope.apply(
            DBMemChannelSummary.all(),
            MemTable.SUMMARY,
            AdminFilter(),
        ).delete()
        counts["summary_states"] = await scope.apply(
            DBMemChannelSummaryState.all(),
            MemTable.SUMMARY_STATE,
            AdminFilter(),
        ).delete()
        counts["prompt_rounds"] = await scope.apply(
            DBMemPromptRound.all(),
            MemTable.PROMPT_ROUND,
            AdminFilter(),
        ).delete()
        # 条目 ID 要在删书之前取：删完之后查不到它们，而进程内的正则熔断表还挂着这些 ID。
        worldbook_entry_ids = [
            int(value)
            for value in await DBWbEntry.filter(
                book_id__in=Subquery(scope.apply(DBWbBook.all(), MemTable.WB_BOOK, AdminFilter()).values("id")),
            ).values_list("id", flat=True)
        ]
        counts["worldbook_entries"] = len(worldbook_entry_ids)
        counts["worldbook_books"] = await scope.apply(DBWbBook.all(), MemTable.WB_BOOK, AdminFilter()).delete()
        counts["affection_events"] = await DBAffectionEvent.filter(
            adapter_key=adapter_key,
            instance_key=instance_key,
            domain_group_id=SELF_DOMAIN_GROUP_ID,
        ).delete()
        counts["affection_rows"] = await DBAffection.filter(
            adapter_key=adapter_key,
            instance_key=instance_key,
            domain_group_id=SELF_DOMAIN_GROUP_ID,
        ).delete()
        # 角色状态与摘要、好感同一口径：频道状态与快照按实例对，个人档案只删自成一域的那一份
        # （属于实例组的挂在组上）。划给新租户以后，旧租户的状态与快照不该还读得到。
        counts["state_snapshots"] = await DBStateSnapshot.filter(
            adapter_key=adapter_key,
            instance_key=instance_key,
        ).delete()
        counts["state_people"] = await DBStatePerson.filter(
            adapter_key=adapter_key,
            instance_key=instance_key,
            domain_group_id=SELF_DOMAIN_GROUP_ID,
        ).delete()
        counts["state_channels"] = await DBStateChannel.filter(
            adapter_key=adapter_key,
            instance_key=instance_key,
        ).delete()

        # 段落删掉之后重新取一次：被连带删掉的 episode / 关系 / 实体不应再出现在这里。
        remaining_episode_ids = [
            int(value)
            for value in await scope.apply(DBMemEpisode.all(), MemTable.EPISODE, domain_filter).values_list(
                "id",
                flat=True,
            )
        ]
        episode_report = await hard_delete_episodes(remaining_episode_ids)
        counts["episodes"] += episode_report.episodes

        remaining_relation_ids = [
            int(value)
            for value in await scope.apply(DBMemRelation.all(), MemTable.RELATION, domain_filter).values_list(
                "id",
                flat=True,
            )
        ]
        relation_report = await hard_delete_relations(remaining_relation_ids)
        counts["relations"] += relation_report.relations
        counts["reinforcement_logs"] += relation_report.reinforcement_logs

        remaining_entity_ids = [
            int(value)
            for value in await scope.apply(DBMemEntity.all(), MemTable.ENTITY, domain_filter).values_list(
                "id",
                flat=True,
            )
        ]
        entity_report = await hard_delete_entities(remaining_entity_ids)
        counts["entities"] += entity_report.entities
        counts["relations"] += entity_report.relations
        counts["reinforcement_logs"] += entity_report.reinforcement_logs

    # 好感快照有缓存：行已经删了，缓存若还在，下一个读请求会把刚清掉的那份又念出来。
    if counts["affection_rows"] or counts["affection_events"]:
        from nekro_agent.services.affection.store import invalidate_cache

        invalidate_cache()

    # 外键级联删掉的条目不经过 `delete_entry`：正则熔断表里的记录必须显式清掉，
    # 否则它会一直指着已经不存在（或已被别人占用）的条目主键。
    from nekro_agent.services.worldbook import safe_regex

    for worldbook_entry_id in worldbook_entry_ids:
        safe_regex.forget_entry(worldbook_entry_id)

    return counts


# ---------------------------------------------------------------------------
# 批量
# ---------------------------------------------------------------------------


@dataclass
class BulkResult:
    """批量操作的结果；`cascade` 只在真删时有值。

    `matched_ids` 只给路由层写操作日志用（真删之后库里就查不到是哪些行了），不随响应出去。
    """

    matched: int
    affected: int = 0
    failed_ids: list[int] = field(default_factory=list)
    cascade: Optional[HardDeleteReport] = None
    matched_ids: list[int] = field(default_factory=list)


_BULK_ACTIONS = frozenset({"delete", "hard_delete", "quarantine", "restore", "freeze", "unfreeze"})


async def _bulk_matched_ids(
    scope: AdminMemoryScope,
    f: AdminFilter,
    ids: Optional[list[int]],
    filters: Optional[ParagraphListFilters],
) -> list[int]:
    if ids is not None:
        unique = _unique_ids(ids)
        if not unique:
            return []
        queryset = scope.apply(DBMemParagraph.filter(id__in=unique), MemTable.PARAGRAPH, f)
    else:
        assert filters is not None
        queryset = _filtered_paragraphs(scope, f, filters)
    return [int(value) for value in await queryset.values_list("id", flat=True)]


async def _bulk_soft_delete(ids: Sequence[int]) -> int:
    """批量软删：正常与隔离两种状态都能删（与单条软删一致），已删除 / 已清理的不再碰。

    隔离区页面上的「批量删除」就是从隔离状态删；只认正常状态会让那个按钮什么都不做。
    """
    now = datetime.now(timezone.utc)
    affected = 0
    changed: list[int] = []
    deletable = Q(is_inactive=False) | Q(quarantined_at__isnull=False)
    for chunk in _chunks(list(ids)):
        matched = [
            int(value)
            for value in await DBMemParagraph.filter(Q(id__in=chunk) & deletable).values_list("id", flat=True)
        ]
        if not matched:
            continue
        affected += await DBMemParagraph.filter(Q(id__in=matched) & deletable).update(
            is_inactive=True,
            quarantined_at=None,
            quarantine_reason="",
            last_manual_action="delete",
            last_manual_action_at=now,
        )
        changed.extend(matched)
    await _delete_vectors(changed)
    return affected


async def soft_delete_paragraphs(ids: Sequence[int]) -> int:
    """按 ID 批量软删段落，返回真正被改动的条数。

    给记忆之外的调用方（好感里程碑的重置联动）用的公开入口。它**只做委托**，不复制
    `_bulk_soft_delete` 的判断：隔离中与正常的都能删、已删除的不再碰、删完清向量，
    这几条口径必须只有一份，否则两条路径迟早会对「隔离中的段落算不算删掉」给出不同答案。
    """
    unique = _unique_ids(list(ids))
    if not unique:
        return 0
    return await _bulk_soft_delete(unique)


async def _bulk_set_frozen(ids: Sequence[int], *, frozen: bool) -> int:
    now = datetime.now(timezone.utc)
    affected = 0
    for chunk in _chunks(list(ids)):
        affected += await DBMemParagraph.filter(id__in=chunk).update(
            is_frozen=frozen,
            last_manual_action="freeze" if frozen else "unfreeze",
            last_manual_action_at=now,
        )
    return affected


async def bulk_paragraphs(
    scope: AdminMemoryScope,
    *,
    ids: Optional[list[int]],
    f: Optional[AdminFilter],
    filters: Optional[ParagraphListFilters],
    action: str,
    dry_run: bool,
    expected_count: Optional[int],
) -> BulkResult:
    """批量操作段落。`ids` 与 `filters` 二选一；执行前必须带与当场重算一致的条数。"""
    if action not in _BULK_ACTIONS:
        raise ValidationError(reason=f"不支持的批量动作: {action}")
    if (ids is None) == (filters is None):
        raise ValidationError(reason="批量操作必须在 ID 列表与筛选条件之间二选一")

    effective_filter = f if f is not None else AdminFilter()
    matched_ids = await _bulk_matched_ids(scope, effective_filter, ids, filters)
    matched = len(matched_ids)

    limit = _BULK_RESTORE_LIMIT if action == "restore" else _BULK_LIMIT
    if matched > limit:
        raise ValidationError(reason=f"匹配 {matched} 条，超过单次上限 {limit} 条，请缩小筛选")

    if dry_run:
        cascade = await preview_hard_delete_paragraphs(matched_ids) if action == "hard_delete" else None
        return BulkResult(matched=matched, affected=0, failed_ids=[], cascade=cascade, matched_ids=matched_ids)

    if expected_count is None or expected_count != matched:
        raise ConflictError(
            resource=f"批量操作预览（期望 {expected_count} 条，当前 {matched} 条，请重新预览）",
            detail=f"expected_count={expected_count}, matched={matched}",
        )

    if action == "hard_delete":
        cascade = await hard_delete_paragraphs(matched_ids)
        return BulkResult(matched=matched, affected=cascade.paragraphs, failed_ids=[], cascade=cascade, matched_ids=matched_ids)

    if action == "restore":
        affected = 0
        failed_ids: list[int] = []
        rows = await DBMemParagraph.filter(id__in=matched_ids).order_by("id")
        for row in rows:
            try:
                await restore(row)
            except Exception as e:
                logger.warning(f"批量放回单条失败: paragraph_id={row.id}, error={e}")
                failed_ids.append(row.id)
                continue
            affected += 1
        return BulkResult(matched=matched, affected=affected, failed_ids=failed_ids, cascade=None, matched_ids=matched_ids)

    if action == "quarantine":
        changed = await quarantine_paragraphs(matched_ids)
        return BulkResult(matched=matched, affected=len(changed), failed_ids=[], cascade=None, matched_ids=matched_ids)

    if action == "delete":
        affected = await _bulk_soft_delete(matched_ids)
        return BulkResult(matched=matched, affected=affected, failed_ids=[], cascade=None, matched_ids=matched_ids)

    frozen = action == "freeze"
    affected = await _bulk_set_frozen(matched_ids, frozen=frozen)
    return BulkResult(matched=matched, affected=affected, failed_ids=[], cascade=None, matched_ids=matched_ids)


# ---------------------------------------------------------------------------
# 筛选项
# ---------------------------------------------------------------------------


async def scope_options(user: DBUser, scope: AdminMemoryScope) -> dict[str, list[dict[str, Any]]]:
    """筛选栏的选项：实例、频道、人设。

    频道的归属按实例对成对比较（`instance_refs_filter`），不能只比 `instance_key`：
    另一个适配器下可以有同名实例归别人。
    """
    from nekro_agent.services.identity_admin import preset_names
    from nekro_agent.services.user.tenant_perm import (
        accessible_instance_refs,
        get_tenant_scope,
        instance_refs_filter,
    )

    instance_rows = await DBAdapterInstance.all().order_by("id")
    if get_tenant_scope(user) is None:
        visible_instances = list(instance_rows)
    else:
        allowed_refs = await accessible_instance_refs(user)
        visible_instances = [
            row for row in instance_rows if (row.adapter_key, row.instance_key) in allowed_refs
        ]
    instances = [
        {
            "adapter_key": row.adapter_key,
            "instance_key": row.instance_key,
            "display_name": row.display_name or row.instance_key,
        }
        for row in visible_instances
    ]

    if scope.pairs is not None:
        channel_queryset = DBChatChannel.filter(instance_refs_filter(scope.pairs))
    elif scope.workspace_id is not None:
        # 按工作区授权的范围：能选的频道就是绑在这个工作区上的那些。这里不能落到下面的
        # 「全部频道」——那是平台方全量才有的选项。
        channel_queryset = DBChatChannel.filter(workspace_id=scope.workspace_id)
    else:
        channel_queryset = DBChatChannel.all()
    channel_rows = await channel_queryset.order_by("-update_time").limit(500)
    channels = [
        {
            "chat_key": row.chat_key,
            "channel_name": row.channel_name or "",
            "channel_type": row.channel_type or "",
        }
        for row in channel_rows
    ]

    # DISTINCT 交给数据库：平台方全量视图下段落表可能有几十万行，逐行取回再去重太重。
    # 人设名是按主键从人设表取的，不判人设对谁可见。租户按工作区授权时，范围里可能有
    # 行上实例是别人的存量行：人设只从自己实例的行里收集，别人的人设名不带出来。
    preset_scope = scope
    if get_tenant_scope(user) is not None and scope.pairs is None:
        preset_scope = AdminMemoryScope.for_pairs(await accessible_instance_refs(user))
        if scope.workspace_id is not None:
            preset_scope = preset_scope.within_workspace(scope.workspace_id)
    preset_id_rows = (
        await preset_scope.apply(DBMemParagraph.all(), MemTable.PARAGRAPH, AdminFilter())
        .distinct()
        .values_list("preset_id", flat=True)
    )
    preset_ids = sorted({int(value) for value in preset_id_rows})
    names = await preset_names(preset_ids)
    presets: list[dict[str, Any]] = []
    for preset_id in preset_ids:
        if preset_id == 0:
            presets.append({"preset_id": 0, "name": "无人设档"})
        elif preset_id == CONSOLE_ONLY_PRESET_ID:
            # 负数档不是"被删掉的人设"：它是控制台直发 CC 的结论专用的档。
            # 显示成「已删除的人设 #-1」会让管理员以为数据坏了，去清一件不该清的东西。
            presets.append({"preset_id": CONSOLE_ONLY_PRESET_ID, "name": "仅控制台（控制台直发 CC 的结论）"})
        else:
            presets.append({"preset_id": preset_id, "name": names.get(preset_id, f"已删除的人设 #{preset_id}")})

    return {"instances": instances, "channels": channels, "presets": presets}


async def workspace_options(user: DBUser, scope: AdminMemoryScope) -> list[dict[str, Any]]:
    """筛选栏的「工作区」选项：编号与名字，按编号升序，最多 `_WORKSPACE_OPTION_LIMIT` 个

    平台方给全部工作区；租户给自己可访问的那些（`accessible_workspace_ids`，与工作区列表页
    同一个函数——混用工作区、平台方的工作区都不在里面）。

    **不随当前选中的工作区收窄**：这张单子是给下拉框换着选用的，选了一个之后还得能直接换到
    另一个；它只取决于「这个身份能看哪些工作区」，所以 `scope` 在这里不参与。

    单独成函数而不并进 :func:`scope_options`：世界书页也用那个函数，它没有工作区这一维。
    """
    from nekro_agent.models.db_workspace import DBWorkspace
    from nekro_agent.services.workspace.tenant_scope import accessible_workspace_ids

    del scope
    allowed = await accessible_workspace_ids(user)
    if allowed is None:
        queryset = DBWorkspace.all()
    elif not allowed:
        return []
    else:
        queryset = DBWorkspace.filter(id__in=allowed[:_WORKSPACE_OPTION_LIMIT])
    rows = await queryset.order_by("id").limit(_WORKSPACE_OPTION_LIMIT)
    return [{"workspace_id": row.id, "name": row.name} for row in rows]


async def resolve_person_filter(
    scope: AdminMemoryScope,
    account: str,
    *,
    adapter_key: str,
    instance_key: str,
) -> frozenset[str]:
    """把「某个人」展开成账号集合。

    选了实例时走该实例记忆域的别名展开（同一人的副号也要命中）；平台方全量视图没有
    实例，就没有域可解析，只能按传入的那一个账号本身筛。
    """
    from nekro_agent.services.identity_scope import resolve_memory_domain
    from nekro_agent.services.memory.persons import expand_accounts

    normalized = account.strip()
    if not normalized:
        return frozenset()
    if not instance_key:
        return frozenset({normalized})
    domain = await resolve_memory_domain(adapter_key, instance_key)
    return await expand_accounts(domain, [normalized])


# ---------------------------------------------------------------------------
# 分组视图：按人、按事件
# ---------------------------------------------------------------------------

# 分组前最多聚合多少个组。超过时按条数（人）/ 最近时间（事件）取前面这些：分组视图是给人
# 翻看的，几千个组已经翻不完了，而聚合结果要整份拿回来做别名合并与排序。
_GROUP_SCAN_LIMIT = 5000


@dataclass(frozen=True)
class MemoryPersonEntry:
    """「记忆里出现过的人」的一行

    `account` 是这个人的标识：选了实例时别名已经并进主账号（与按人筛选的展开同一个域），
    平台方全量视图没有域可解析，就是账号本身。把它原样传回 `/paragraphs?person=` 筛出来的，
    正是这一组的段落（按人筛选会再按别名展开一次）。
    """

    account: str
    accounts: tuple[str, ...]
    paragraph_count: int
    last_paragraph_id: int
    display_name: str
    call_name: str
    # `display_name` 从哪来：`chat`（来源频道里的发言）/ `affection`（好感记录）/ 空串（没查到）
    name_source: str = ""
    # 这一行的人出现在哪些实例上，按 `(adapter_key, instance_key)` 去重排序；最多 8 个
    instances: tuple[tuple[str, str], ...] = ()


async def _person_instances(
    scope: AdminMemoryScope,
    f: AdminFilter,
    filters: ParagraphListFilters,
    accounts: set[str],
) -> dict[str, tuple[tuple[str, str], ...]]:
    """这一页的人分别出现在哪些实例上，按 `(adapter_key, instance_key)` 去重排序

    两次查询覆盖整页，不按人逐个查：一页最多几十个人，逐个查就是几十次往返。范围与筛选
    仍走 `_filtered_paragraphs`，因此租户看不到的实例永远不会从这条路径漏出来。

    只收两段标识都非空的实例对：组域段落与单实例适配器的这两列是空串，都不是一个能
    在顶栏选中的具体实例。一个人最多留 8 个实例，够前端列菜单了。
    """
    if not accounts:
        return {}
    paragraph_ids = _filtered_paragraphs(scope, f, filters).values("id")
    links = await DBMemParagraphPerson.filter(
        paragraph_id__in=Subquery(paragraph_ids),
        account__in=sorted(accounts),
    ).values("account", "paragraph_id")
    if not links:
        return {}
    paragraphs = await DBMemParagraph.filter(id__in={int(link["paragraph_id"]) for link in links}).values(
        "id",
        "adapter_key",
        "instance_key",
    )
    domain_of = {int(row["id"]): (str(row["adapter_key"] or ""), str(row["instance_key"] or "")) for row in paragraphs}
    collected: dict[str, set[tuple[str, str]]] = {}
    for link in links:
        domain = domain_of.get(int(link["paragraph_id"]))
        if domain is None or not all(domain):
            continue
        collected.setdefault(str(link["account"]), set()).add(domain)
    return {account: tuple(sorted(domains))[:8] for account, domains in collected.items()}


async def list_memory_persons(
    scope: AdminMemoryScope,
    f: AdminFilter,
    filters: ParagraphListFilters,
    *,
    domain: Optional[ScopeDomain],
    q: str = "",
    page: int = 1,
    page_size: int = 50,
) -> tuple[int, list[MemoryPersonEntry]]:
    """满足筛选的段落里出现过哪些人、各几段，按段数倒序；返回 `(总数, 当前页)`

    `domain` 是所选实例的记忆域（`resolve_memory_domain`），用来把同一个人的几个账号并成一行；
    为 `None` 时（平台方全量视图）按账号各算一行。

    `q` 只按账号匹配：名字要逐个去查消息与好感，查全量再筛太重。界面拿到第一页之后在本地
    按名字再筛一遍。

    一段记忆同时挂着同一个人的两个账号时（合并前各记了一次），这一行的段数会把它数两次——
    这种行极少，为它在 SQL 里按人去重得先把别名表连进来，不值得。
    """
    from nekro_agent.services.identity_scope import resolve_person_uids
    from nekro_agent.services.memory.person_labels import label_paragraph_persons

    size = _validate_page(page, page_size)
    paragraph_ids = _filtered_paragraphs(scope, f, filters).values("id")
    rows = (
        await DBMemParagraphPerson.filter(paragraph_id__in=Subquery(paragraph_ids))
        .annotate(paragraph_count=Count("id"), last_paragraph_id=Max("paragraph_id"))
        .group_by("account")
        .order_by("-paragraph_count", "-last_paragraph_id")
        .limit(_GROUP_SCAN_LIMIT)
        .values("account", "paragraph_count", "last_paragraph_id")
    )
    counts = {str(row["account"]): int(row["paragraph_count"]) for row in rows}
    last_ids = {str(row["account"]): int(row["last_paragraph_id"] or 0) for row in rows}

    person_of = {account: account for account in counts}
    if domain is not None and counts:
        # 最多 `_GROUP_SCAN_LIMIT` 个账号；`resolve_person_uids` 内部按每条 `IN` 1000 个分块
        person_of = await resolve_person_uids(domain, sorted(counts))

    grouped: dict[str, list[str]] = {}
    for account, person in person_of.items():
        grouped.setdefault(person, []).append(account)

    keyword = q.strip().lower()[:_MAX_KEYWORD_LENGTH]
    entries: list[tuple[str, tuple[str, ...], int, int, str]] = []
    for person, accounts in grouped.items():
        if keyword and not any(keyword in account.lower() for account in [person, *accounts]):
            continue
        # 显示名取这个人最近那段记忆里出现的那个账号：昵称按那段的来源频道查
        representative = max(accounts, key=lambda account: last_ids[account])
        entries.append(
            (
                person,
                tuple(sorted(accounts)),
                sum(counts[account] for account in accounts),
                last_ids[representative],
                representative,
            ),
        )
    entries.sort(key=lambda entry: (-entry[2], -entry[3], entry[0]))
    total = len(entries)
    window = entries[(page - 1) * size : page * size]

    instances_of_account = await _person_instances(
        scope,
        f,
        filters,
        {account for entry in window for account in entry[1]},
    )
    representatives = await DBMemParagraph.filter(id__in=[entry[3] for entry in window])
    by_id = {row.id: row for row in representatives}
    # 两个人的「最近一段」可能是同一段（两人对话里很常见）：同一段下的账号要并在一起，
    # 按段落 ID 直接建字典会让后一个人把前一个人盖掉
    accounts_of_paragraph: dict[int, list[str]] = {}
    for entry in window:
        accounts_of_paragraph.setdefault(entry[3], []).append(entry[4])
    labels = await label_paragraph_persons(representatives, accounts_of_paragraph)
    result: list[MemoryPersonEntry] = []
    for person, accounts, count, last_id, representative in window:
        label = next(
            (item for item in labels.get(last_id, []) if item.account == representative),
            None,
        )
        result.append(
            MemoryPersonEntry(
                account=person,
                accounts=accounts,
                paragraph_count=count,
                last_paragraph_id=last_id if last_id in by_id else 0,
                display_name=label.display_name if label is not None else "",
                call_name=label.call_name if label is not None else "",
                name_source=label.name_source if label is not None else "",
                # 一行可能并了几个账号（同名的人），出现的实例要取并集，不能只看代表账号
                instances=tuple(
                    sorted({domain for account in accounts for domain in instances_of_account.get(account, ())})
                )[:8],
            ),
        )
    return total, result


@dataclass(frozen=True)
class MemoryTopicEntry:
    """按事件分组的一行；`episode_id` 为 `None` 的那一行是「没归入任何事件」的段落

    `visible` 为假：段落还指着这个事件，但事件行已经没了、或不在这个身份的范围里。
    这种行只给编号，不给标题与叙事——范围外的事件标题不能借分组视图漏出来。
    """

    episode_id: Optional[int]
    title: str
    narrative_summary: str
    paragraph_count: int
    last_time: Optional[datetime]
    visible: bool


async def list_memory_topics(
    scope: AdminMemoryScope,
    f: AdminFilter,
    filters: ParagraphListFilters,
    *,
    page: int = 1,
    page_size: int = 20,
) -> tuple[int, list[MemoryTopicEntry]]:
    """满足筛选的段落按所属事件分组，返回 `(组数, 当前页)`

    有事件的组按组内最新一段的时间倒序；「没归入任何事件」那一组放在最后。
    事件的标题从按同一个范围取的事件表里查（`scope.apply`），查不到的组只给编号。
    """
    size = _validate_page(page, page_size)
    base = _filtered_paragraphs(scope, f, filters)
    rows = (
        await base.filter(episode_id__isnull=False)
        .annotate(paragraph_count=Count("id"), last_time=Max("create_time"))
        .group_by("episode_id")
        .order_by("-last_time", "-episode_id")
        .limit(_GROUP_SCAN_LIMIT)
        .values("episode_id", "paragraph_count", "last_time")
    )
    groups: list[tuple[Optional[int], int, Optional[datetime]]] = [
        (int(row["episode_id"]), int(row["paragraph_count"]), row["last_time"]) for row in rows
    ]
    loose_count = await _filtered_paragraphs(scope, f, filters).filter(episode_id__isnull=True).count()
    if loose_count:
        latest = (
            await _filtered_paragraphs(scope, f, filters)
            .filter(episode_id__isnull=True)
            .order_by("-create_time")
            .first()
        )
        groups.append((None, loose_count, latest.create_time if latest is not None else None))

    total = len(groups)
    window = groups[(page - 1) * size : page * size]
    episode_ids = [episode_id for episode_id, _, _ in window if episode_id is not None]
    episodes: dict[int, DBMemEpisode] = {}
    if episode_ids:
        visible_rows = await scope.apply(DBMemEpisode.all(), MemTable.EPISODE, AdminFilter()).filter(
            id__in=episode_ids,
        )
        episodes = {row.id: row for row in visible_rows}

    result: list[MemoryTopicEntry] = []
    for episode_id, count, last_time in window:
        episode = episodes.get(episode_id) if episode_id is not None else None
        result.append(
            MemoryTopicEntry(
                episode_id=episode_id,
                title=episode.title if episode is not None else "",
                narrative_summary=(episode.narrative_summary or "")[:200] if episode is not None else "",
                paragraph_count=count,
                last_time=last_time,
                visible=episode_id is None or episode is not None,
            ),
        )
    return total, result
