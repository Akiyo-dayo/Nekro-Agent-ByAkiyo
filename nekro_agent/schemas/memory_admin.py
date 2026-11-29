"""记忆管理接口的请求与响应模型。

列表一律是 `{total, items}`。段落列表项里的正文只截前 200 字：列表页要的是"能认出是哪
一条"，全文属于详情，而一页 100 条全文会把响应体撑大一个数量级。
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Optional

from pydantic import BaseModel, ConfigDict, Field


class PersonLabelItem(BaseModel):
    """一段记忆里「涉及的人」的显示名

    `display_name` 取这个账号在来源频道里最近的昵称（没有就取好感记录里的）；`call_name` 是
    好感里模型给这个人记的称呼，属于不可信内容，只当纯文本显示。两者查不到时为空串。
    `name_source` 说明昵称从哪来：`chat`（来源频道）/ `affection`（好感记录：好感域共用的「最近
    一次见到的昵称」，可能是在别的群或私聊里看到的）/ 空串（没查到）。
    """

    account: str
    display_name: str = ""
    call_name: str = ""
    name_source: str = ""


class ParagraphListItem(BaseModel):
    """段落列表的一行。"""

    id: int
    workspace_id: int
    adapter_key: str
    instance_key: str
    preset_id: int
    origin_chat_key: Optional[str] = None
    origin_chat_type: str = ""
    # 来源追溯：列表页要能标出「这段是里程碑」并回链到产生它的那条流水/任务
    origin_kind: Optional[str] = None
    origin_ref: Optional[str] = None
    summary: str = ""
    content: str
    cognitive_type: str
    knowledge_type: str
    status: str
    is_frozen: bool
    is_protected: bool
    # 敏感事：只在来源频道里被想起；列表上要能看见、也能单独筛
    is_sensitive: bool = False
    blocked_round_hits: int
    quarantined_at: Optional[datetime] = None
    quarantine_reason: str = ""
    create_time: Optional[datetime] = None
    update_time: Optional[datetime] = None
    person_accounts: list[str] = Field(default_factory=list)
    # 与 `person_accounts` 一一对应、顺序相同，带上显示名
    persons: list[PersonLabelItem] = Field(default_factory=list)
    # 所属事件；没归入任何事件时为空
    episode_id: Optional[int] = None
    # 当前身份只是因为这一行所在的工作区归自己才看得到它（行上的实例不在自己名下）。
    # 这种行只给它自己的内容，不带「涉及的人」；能做的操作也只有工作区记忆页原有的那几种。
    limited: bool = False


class ParagraphListResponse(BaseModel):
    total: int
    items: list[ParagraphListItem]


class InstancePairItem(BaseModel):
    """一个实例对 `(adapter_key, instance_key)`

    两列在组域行与单实例适配器上可能是空串；用到它挑实例的地方只收两列都非空的项。
    """

    adapter_key: str
    instance_key: str


class MemoryPersonItem(BaseModel):
    """「记忆里出现过的人」的一行（按段数倒序）

    `account` 原样传给段落列表的 `person` 筛选，筛出来的就是这一组；`accounts` 是并进这一行的
    全部账号（选了实例时同一个人的几个账号并成一行）。`instances` 是这个人出现过的实例：
    没选实例（全局视图）时界面靠它让人挑一个实例来打开人物卡。
    """

    account: str
    accounts: list[str] = Field(default_factory=list)
    display_name: str = ""
    call_name: str = ""
    # 与 `PersonLabelItem.name_source` 同义
    name_source: str = ""
    paragraph_count: int
    last_paragraph_id: int = 0
    instances: list[InstancePairItem] = Field(default_factory=list)


class MemoryPersonListResponse(BaseModel):
    total: int
    items: list[MemoryPersonItem]


class MemoryTopicItem(BaseModel):
    """按事件分组的一行

    `episode_id` 为空的那一行是「没归入任何事件」的段落；`visible` 为假表示段落还指着这个事件，
    但事件已经没了或不在可见范围里，此时只给编号。
    """

    episode_id: Optional[int] = None
    title: str = ""
    narrative_summary: str = ""
    paragraph_count: int
    last_time: Optional[datetime] = None
    visible: bool = True


class MemoryTopicListResponse(BaseModel):
    total: int
    items: list[MemoryTopicItem]


class EpisodeListItem(BaseModel):
    """episode 列表的一行。"""

    id: int
    workspace_id: int
    adapter_key: str
    instance_key: str
    preset_id: int
    origin_chat_key: Optional[str] = None
    origin_chat_type: str = ""
    title: str
    narrative_summary: str
    status: str
    blocked_round_hits: int
    quarantined_at: Optional[datetime] = None
    quarantine_reason: str = ""
    time_start: Optional[datetime] = None
    time_end: Optional[datetime] = None
    create_time: Optional[datetime] = None
    update_time: Optional[datetime] = None


class EpisodeListResponse(BaseModel):
    total: int
    items: list[EpisodeListItem]


class EntityListItem(BaseModel):
    """实体列表的一行。`status` 只有 `active` / `inactive` 两种。"""

    id: int
    workspace_id: int
    adapter_key: str
    instance_key: str
    preset_id: int
    origin_chat_key: Optional[str] = None
    entity_type: str
    name: str
    canonical_name: str
    appearance_count: int
    status: str
    create_time: datetime
    update_time: datetime


class EntityListResponse(BaseModel):
    total: int
    items: list[EntityListItem]


class RelationListItem(BaseModel):
    """关系列表的一行

    `subject_name` / `object_name` 是主语 / 宾语实体的规范名；实体行不在、或当前身份看不见
    那个实体时为空串（编号照给）。`effective_weight` 是读时衰减后的权重。
    """

    id: int
    workspace_id: int
    adapter_key: str
    instance_key: str
    preset_id: int
    origin_chat_key: Optional[str] = None
    subject_entity_id: int
    subject_name: str
    predicate: str
    object_entity_id: int
    object_name: str
    paragraph_id: Optional[int] = None
    base_weight: float
    effective_weight: float
    status: str
    create_time: datetime
    update_time: datetime


class RelationListResponse(BaseModel):
    total: int
    items: list[RelationListItem]


class MemoryStatsResponse(BaseModel):
    """请求范围内的计数；「正常状态」指没有失活（隔离、软删、清理都算失活）。"""

    # 正常状态的段落
    paragraph_count: int
    # 其中认知类型是 episodic 的
    episodic_count: int
    # 其中认知类型是 semantic 的
    semantic_count: int
    # 正常状态的事件
    episode_count: int
    # 正常状态的实体
    entity_count: int
    # 正常状态的关系
    relation_count: int
    # 最近 7 天的强化记录条数（记录指着的段落 / 关系在范围内才计）
    reinforcement_count_7d: int


class QuarantineListItem(BaseModel):
    """隔离区的一行：段落与 episode 合并后的形状。

    `cognitive_type` / `knowledge_type` 只有段落有；episode 行是 `None`。
    """

    memory_type: str
    id: int
    title_or_summary: str
    origin_chat_key: Optional[str] = None
    quarantined_at: Optional[datetime] = None
    quarantine_reason: str = ""
    blocked_round_hits: int = 0
    cognitive_type: Optional[str] = None
    knowledge_type: Optional[str] = None
    # 同段落列表行上的 `limited`：这类行不能放回、不能彻底删除，界面据此收起
    limited: bool = False


class QuarantineListResponse(BaseModel):
    total: int
    items: list[QuarantineListItem]


class InstanceOption(BaseModel):
    adapter_key: str
    instance_key: str
    display_name: str


class ChannelOption(BaseModel):
    chat_key: str
    channel_name: str
    channel_type: str


class PresetOption(BaseModel):
    preset_id: int
    name: str


class WorkspaceOption(BaseModel):
    workspace_id: int
    name: str


class ScopeOptionsResponse(BaseModel):
    """筛选栏的全部选项。

    `workspaces` 只有「记忆」页给：平台方是全部工作区，租户是自己可访问的那些；请求按工作区
    授权时只有那一个。世界书页没有工作区这一维，这一组恒空。
    """

    instances: list[InstanceOption] = Field(default_factory=list)
    channels: list[ChannelOption] = Field(default_factory=list)
    presets: list[PresetOption] = Field(default_factory=list)
    workspaces: list[WorkspaceOption] = Field(default_factory=list)
    # 记忆域分区开没开：只有「记忆」页给（世界书页恒为 None）。闸关时按频道 / 按实例重建、
    # 清理近重复都做不了，页头据此把这几个按钮置灰并说明原因，而不是点开才报错。
    domain_scope_enabled: Optional[bool] = None


class MemoryItemDetail(BaseModel):
    """单条详情。

    四种记忆类型的列并不一样，因此只固定三列共有的信息，其余列原样透传：为每种类型各写
    一份模型会让"新增一列"同时要改模型与服务，而它们本来就只是 `to_dict` 的输出。
    """

    model_config = ConfigDict(extra="allow")

    id: int
    memory_type: str
    status: str
    # 同列表行上的 `limited`：只靠工作区放行的行，界面据此收起用不了的操作
    limited: bool = False


class MemoryItemUpdateRequest(BaseModel):
    """编辑请求。四种类型共用，按类型只取自己那几项。"""

    content: Optional[str] = None
    summary: Optional[str] = None
    person_accounts: Optional[list[str]] = None
    title: Optional[str] = None
    narrative_summary: Optional[str] = None


class MemoryItemActionRequest(BaseModel):
    action: str
    value: Optional[float] = None


class ActionResponse(BaseModel):
    ok: bool = True


class HardDeleteReportResponse(BaseModel):
    paragraphs: int = 0
    persons: int = 0
    relations: int = 0
    episodes: int = 0
    entities: int = 0
    reinforcement_logs: int = 0
    vectors_failed: bool = False


class ParagraphFilterSelection(BaseModel):
    """批量按筛选执行时的筛选条件，键名与列表端点的查询参数一致。

    分页与排序也保留在这里：前端会把整份筛选状态原样带过来。它们不影响"选中哪些行"，
    批量匹配时忽略即可；删掉字段反而会让整份状态被 422 拒绝。
    """

    partition: str = "all"
    chat_key: Optional[str] = None
    preset_id: Optional[int] = None
    person: str = ""
    status: str = "active"
    frozen: Optional[bool] = None
    protected: Optional[bool] = None
    sensitive: Optional[bool] = None
    cognitive_type: Optional[str] = None
    knowledge_type: Optional[str] = None
    time_from: Optional[str] = None
    time_to: Optional[str] = None
    q: Optional[str] = None
    # 来源类型：列表能按它筛，批量「按筛选全选」就必须认它，否则看着是里程碑、删掉的是全部来源
    origin_kind: Optional[str] = None
    # 所属事件：同上一条的理由。取值与列表的 `episode` 参数相同（空 / `none` / 事件 ID）
    episode: Optional[str] = None
    sort: Optional[str] = None
    order: Optional[str] = None
    page: Optional[int] = None
    page_size: Optional[int] = None


class BulkSelection(BaseModel):
    ids: Optional[list[int]] = None
    filter: Optional[ParagraphFilterSelection] = None


class BulkParagraphsRequest(BaseModel):
    selection: BulkSelection
    action: str
    dry_run: bool = False
    expected_count: Optional[int] = None


class BulkResultResponse(BaseModel):
    matched: int
    affected: int = 0
    failed_ids: list[int] = Field(default_factory=list)
    cascade: Optional[HardDeleteReportResponse] = None


class MemoryTraceMessage(BaseModel):
    db_id: int
    message_id: str
    sender_name: str
    send_timestamp: int
    content_preview: str = Field(
        description="锚点消息的正文。字段名沿用召回侧的「预览」，但管理端的追溯给的是全文，不截断",
    )


class MemoryTraceResponse(BaseModel):
    workspace_id: int
    memory_type: str
    memory_id: int
    origin_kind: Optional[str] = None
    origin_ref: Optional[str] = None
    origin_chat_key: Optional[str] = None
    anchor_msg_id: Optional[str] = None
    anchor_msg_id_start: Optional[str] = None
    anchor_msg_id_end: Optional[str] = None
    anchor_timestamp_start: Optional[int] = None
    anchor_timestamp_end: Optional[int] = None
    cross_channel: bool = False
    messages: list[MemoryTraceMessage] = Field(default_factory=list)


class SummaryListEntry(BaseModel):
    """摘要列表的一行：一个（频道, 人设）的最新版与聚合信息。"""

    chat_key: str
    preset_id: int
    adapter_key: str
    instance_key: str
    id: int
    version: int
    content: str
    source: str
    create_time: Optional[datetime] = None
    version_count: int
    paused: bool


class SummaryListResponse(BaseModel):
    total: int
    items: list[SummaryListEntry]


class SummaryVersionItem(BaseModel):
    """摘要历史里的一版。"""

    id: int
    version: int
    content: str
    source: str
    source_version: Optional[int] = None
    edited_by: str = ""
    create_time: Optional[datetime] = None


class SummaryVersionsResponse(BaseModel):
    chat_key: str
    preset_id: int
    paused: bool
    paused_by: str = ""
    paused_at: Optional[datetime] = None
    versions: list[SummaryVersionItem]


class SummaryEditRequest(BaseModel):
    content: str
    base_version: int


class SummaryRollbackRequest(BaseModel):
    to_version: Optional[int] = None


class SummaryPauseRequest(BaseModel):
    paused: bool


class SummaryPauseResponse(BaseModel):
    paused: bool
    paused_by: str = ""
    paused_at: Optional[datetime] = None


class PromptRoundListItem(BaseModel):
    """提示词明细列表的一行：只给排查需要的计数与状态，正文在详情里。"""

    id: int
    chat_key: str
    preset_id: int
    outcome: str
    render_count: int
    memory_state: str
    memory_items_count: int
    memory_block_chars: int
    summary_state: str
    summary_version: Optional[int] = None
    # 这一轮注入的那一版摘要是什么时候生成的；那一版已经不保留（只留最近几版）时为空
    summary_created_at: Optional[datetime] = None
    summary_chars: int
    affection_shown: bool
    affection_chars: int
    affection_people: int
    # 这一轮好感块里注入的关系里程碑段落。它们也是记忆段落，能点到记忆页那一段。
    affection_milestone_ids: list[int] = Field(default_factory=list)
    # 世界书一栏：状态与真正注入的条目数、字数。`worldbook_count` 只数注入的条目，被预算
    # 跳过的不算（理由见 `routers/memory_admin` 的同名函数）。
    worldbook_state: str = "disabled"
    worldbook_count: int
    worldbook_chars: int = 0
    # 注入条目的 token 总数；0.4.7 之前的旧行没有 token 数，为 None（界面按旧口径显示字数）
    worldbook_tokens: Optional[int] = None
    # 酒馆一栏：高级槽位闸、各槽位的字数与状态、深度注入与开场白。只记字数与状态，
    # 不记原文；形状随运行时演进，因此原样透传而不是逐键建模。
    tavern_items: dict[str, Any] = Field(default_factory=dict)
    # 角色状态一栏：块的 token 数、截掉的组、上次更新的结果。只记计数与名字、不记状态值；
    # 形状随插件演进，原样透传。
    state_items: dict[str, Any] = Field(default_factory=dict)
    started_at: Optional[datetime] = None
    finished_at: Optional[datetime] = None


class PromptRoundListResponse(BaseModel):
    total: int
    items: list[PromptRoundListItem]


class PromptRoundMemoryItem(BaseModel):
    """明细里引用的一个记忆条目；带查询时的当前状态与预览。"""

    model_config = ConfigDict(extra="allow")

    type: str
    id: int
    status: str = ""
    preview: str = ""
    chars: int = 0
    renders: int = 0


class PromptRoundDetailResponse(BaseModel):
    """单轮提示词明细。"""

    id: int
    round_id: str
    chat_key: str
    adapter_key: str
    instance_key: str
    preset_id: int
    workspace_id: int
    outcome: str
    render_count: int
    memory_state: str
    memory_items: list[PromptRoundMemoryItem] = Field(default_factory=list)
    memory_block_chars: int
    cooldown_skipped: int
    # 自动注入前的模型筛选结果：`mode`（model / fallback）、交给筛选的候选数、留下的条数。
    # 旧行没有这个键，为空。
    memory_judge: Optional[dict[str, Any]] = None
    summary_state: str
    summary_id: Optional[int] = None
    summary_version: Optional[int] = None
    summary_chars: int
    affection_shown: bool
    affection_chars: int
    affection_people: int
    # 好感块里注入的关系里程碑段落 ID，与记忆条目同一套状态查询（软删 / 隔离 / 清理都看得见）。
    affection_milestone_ids: list[int] = Field(default_factory=list)
    # 世界书：状态、引用到的条目（每条已补上「现在」的状态与书名标题，看不见的标 hidden）、
    # 本轮注入的字数。`worldbook_items` 里同时有注入的与被预算跳过的条目，靠各自的
    # `type` 区分。
    worldbook_state: str = "disabled"
    worldbook_items: list[dict[str, Any]] = Field(default_factory=list)
    worldbook_chars: int = 0
    # 这一轮的世界书预算与算法（模型组、上下文长度、百分比、上限、分词系数、最终预算、
    # 备用组上下文更小时的提示），见 `services/worldbook/budget.py`；旧行为空
    worldbook_budget: dict[str, Any] = Field(default_factory=dict)
    # 酒馆一栏：与列表行同一份内容，详情里给全（服务层已给出这个键，响应模型不再丢）。
    tavern_items: dict[str, Any] = Field(default_factory=dict)
    # 角色状态一栏：与列表行同一份内容。
    state_items: dict[str, Any] = Field(default_factory=dict)
    started_at: Optional[datetime] = None
    finished_at: Optional[datetime] = None
    summary: dict[str, Any] = Field(default_factory=dict)


def detail_from_payload(payload: dict[str, Any]) -> MemoryItemDetail:
    """把服务层返回的字典收成响应模型；未声明的列由 `extra="allow"` 原样保留。"""
    return MemoryItemDetail.model_validate(payload)


class MemoryGraphNode(BaseModel):
    """图谱节点；与工作区记忆页图谱接口同形，`memory_type` 多一种 `person`（涉及的人，`ref_id` 为 0）。"""

    id: str
    memory_type: str
    ref_id: int
    label: str
    subtitle: str = ""
    status: str
    cognitive_type: Optional[str] = None
    weight: float = 0.0
    size: float = 1.0
    importance: float = 0.0
    paragraph_id: Optional[int] = None
    metadata: dict[str, Any] = Field(default_factory=dict)


class MemoryGraphEdge(BaseModel):
    """图谱的边；在工作区图谱的六类之外多一类 `paragraph_person`（段落涉及的人）。"""

    id: str
    source: str
    target: str
    edge_type: str
    label: str = ""
    weight: float = 0.0
    strength: float = 0.0
    status: str = "active"
    cognitive_type: Optional[str] = None
    metadata: dict[str, Any] = Field(default_factory=dict)


class MemoryGraphResponse(BaseModel):
    generated_at: datetime
    node_count: int
    edge_count: int
    nodes: list[MemoryGraphNode]
    edges: list[MemoryGraphEdge]


# ---------------------------------------------------------------------------
# 整库维护（`/memory/maintenance/*`）
# ---------------------------------------------------------------------------


class MaintenanceActionResponse(BaseModel):
    ok: bool = True
    message: str = ""


class MemoryPruneResponse(BaseModel):
    paragraphs_pruned: int
    relations_pruned: int
    entities_pruned: int


class MemoryRebuildChannelStatusResponse(BaseModel):
    chat_key: str
    status: str
    upper_bound_message_db_id: int
    initial_cursor_db_id: int
    last_cursor_db_id: int
    message_count_total: int
    messages_processed: int
    completed: bool
    progress_ratio: float
    last_error: Optional[str] = None


class MemoryRebuildStartResponse(BaseModel):
    job_id: str
    reused: bool
    status: str
    message: str


class MemoryRebuildStatusResponse(BaseModel):
    workspace_id: int
    job_id: Optional[str] = None
    is_running: bool
    status: str
    phase: Optional[str] = None
    started_at: Optional[str] = None
    finished_at: Optional[str] = None
    cutoff: Optional[str] = None
    semantic_replayed: bool
    cancel_requested: bool = False
    current_chat_key: Optional[str] = None
    last_heartbeat_at: Optional[str] = None
    failure_code: Optional[str] = None
    failure_reason: Optional[str] = None
    overall_progress_percent: float = 0.0
    total_channels: int
    completed_channels: int
    total_messages_processed: int
    include_channels: bool = True
    channels: list[MemoryRebuildChannelStatusResponse]


class ChannelRebuildEstimateResponse(BaseModel):
    """重建一个频道的记忆要回放多少消息、大约几次模型调用"""

    chat_key: str
    message_count: int
    estimated_calls: int
    cutoff: Optional[str] = None
    domain_scope_enabled: bool
    # 这个频道的聊天记忆开着没有（频道找不到也算没开）；关着时发起会被拒（只删不写），
    # 对话框据此提示并禁用「开始重建」
    chat_memory_enabled: bool = True


class ChannelRebuildStatusResponse(BaseModel):
    """一个频道最近一次由后台发起的重建；没有记录时 `status` 是 `idle`"""

    chat_key: str
    status: str
    is_running: bool = False
    cancel_requested: bool = False
    started_at: Optional[str] = None
    finished_at: Optional[str] = None
    message_count_total: int = 0
    messages_processed: int = 0
    progress_percent: float = 0.0
    paragraphs_deleted: int = 0
    paragraphs_created: int = 0
    last_error: Optional[str] = None
    # 回放中被沉淀判为跳过的批次数与最近一次原因代码（界面翻成人话，认不出的原样显示）。
    # 部分批次被跳过仍算完成，此时 `last_error` 是给人看的警告，不是失败原因
    skipped_batches: int = 0
    last_skip_reason: Optional[str] = None
    # 删旧记忆之前试调沉淀模型就失败了：任务失败，但旧记忆原样保留
    probe_failed: bool = False


class DedupParagraphPreview(BaseModel):
    """近重复预览里的一段

    正文只给截断版：预览只需要认出是哪一件事，整段传回前端只会让响应变大。够不够具体
    由后端用同一份判据判过，前端不需要读全文。
    """

    id: int
    content: str
    knowledge_type: str
    create_time: Optional[str] = None
    base_weight: float = 1.0
    is_protected: bool = False
    is_frozen: bool = False


class DedupPairResponse(BaseModel):
    """一对近重复：`keep` 留、`drop` 隔离"""

    keep: DedupParagraphPreview
    drop: DedupParagraphPreview
    score: float


class DedupScanResponse(BaseModel):
    """一次近重复扫描的结果"""

    chat_key: str
    pairs: list[DedupPairResponse]
    scanned: int
    truncated: bool
    min_score: float


class DedupPairRequest(BaseModel):
    keep_id: int
    drop_id: int


class DedupApplyRequest(BaseModel):
    chat_key: str
    pairs: list[DedupPairRequest]


class DedupApplyResponse(BaseModel):
    applied: int
    skipped: int


class InstanceRebuildSkipItem(BaseModel):
    """按实例重建时跳过的一个频道及原因代码

    原因只给代码：一种是频道没开聊天记忆，一种是它正被别的重建占用，一种是回看窗口里
    没有消息。界面按代码翻成人话，新代码在前端认不出时原样显示。
    """

    chat_key: str
    reason: str


class InstanceRebuildEstimateResponse(BaseModel):
    """按实例重建之前的估计：只数，不调模型"""

    instance_key: str
    adapter_key: str
    channels_total: int
    channels_to_rebuild: int
    channels_to_skip: int
    message_count: int
    estimated_calls: int
    # 记忆域分区开没开；没开不能按实例重建（与按频道重建的估计同一个字段）
    domain_scope_enabled: bool


class InstanceRebuildStatusResponse(BaseModel):
    """一个实例最近一次由后台发起的重建；没有记录时 `status` 是 `idle`"""

    instance_key: str
    adapter_key: str
    status: str
    is_running: bool = False
    cancel_requested: bool = False
    started_at: Optional[str] = None
    finished_at: Optional[str] = None
    channels_total: int = 0
    channels_done: int = 0
    channels_skipped: int = 0
    channels_failed: int = 0
    current_chat_key: Optional[str] = None
    messages_processed: int = 0
    paragraphs_deleted: int = 0
    paragraphs_created: int = 0
    last_error: Optional[str] = None
    skipped_detail: list[InstanceRebuildSkipItem] = []
    progress_percent: float = 0.0
    # 某个频道删旧记忆之前试调沉淀模型失败，整个任务就此停下；`channels_not_started` 是没轮到、
    # 记忆保持原样的频道数
    aborted_model_unavailable: bool = False
    channels_not_started: int = 0
