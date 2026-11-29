import axios from './axios'
import type { WorldbookBudgetInfo } from './worldbook'

/**
 * 记忆管理接口
 *
 * 路径都相对 `/memory`，权限一律 `Role.Admin`。可见范围由服务端按当前身份算出：
 * 请求里的实例、频道、人设、人都只当**筛选条件**，不是授权依据，所以这里照常原样传。
 *
 * 查询参数统一做一次空值清理：空串与 `undefined` 不写进 URL，让后端的默认值生效。
 * `0` 与 `'all'` 是有效取值（`preset_id=0` 指默认人设），不能被当成空值丢掉。
 */

/** 实例作用域：平台方全局视图不带 `instance_key`；租户必须带上 */
export interface MemoryScopeParams {
  instance_key?: string
  /** 选了实例时一起带：同名实例可以出现在两个适配器下 */
  adapter_key?: string
  domain?: 'self' | 'group'
  /**
   * 工作区：不带实例时是「按工作区授权」（看这个工作区的全部行，由后端按工作区归属放行）；
   * 带实例时只是在实例范围里多一个筛选条件
   */
  workspace_id?: number
}

export const MEMORY_TYPES = ['paragraph', 'episode', 'relation', 'entity'] as const
export type MemoryType = (typeof MEMORY_TYPES)[number]

export const MEMORY_STATUSES = ['active', 'quarantined', 'deleted', 'pruned'] as const
export type MemoryStatus = (typeof MEMORY_STATUSES)[number]

/** 列表筛选多一档「全部」 */
export const MEMORY_STATUS_FILTERS = [...MEMORY_STATUSES, 'all'] as const
export type MemoryStatusFilter = (typeof MEMORY_STATUS_FILTERS)[number]

/** 明细里还会出现这两种：真删之后的残留引用、以及无法归类 */
export const MEMORY_DETAIL_STATUSES = [...MEMORY_STATUSES, 'hard_deleted', 'unknown'] as const
export type MemoryDetailStatus = (typeof MEMORY_DETAIL_STATUSES)[number]

export const PARTITIONS = ['all', 'domain', 'workspace'] as const
export type MemoryPartition = (typeof PARTITIONS)[number]

export const COGNITIVE_TYPES = ['episodic', 'semantic'] as const
export type CognitiveType = (typeof COGNITIVE_TYPES)[number]

export const KNOWLEDGE_TYPES = [
  'conversation',
  'preference',
  'fact',
  'experience',
  'decision',
  'emotion',
] as const
export type KnowledgeType = (typeof KNOWLEDGE_TYPES)[number]

/** 段落列表认的排序；`event_time` 只有段落有 */
export const SORTS = ['create_time', 'update_time', 'event_time', 'blocked_round_hits'] as const
export type MemorySort = (typeof SORTS)[number]

/** 事件列表认的排序：事件表没有「事件时间」这一列（它有的是起止时间） */
export const EPISODE_SORTS = ['create_time', 'update_time', 'blocked_round_hits'] as const
export type EpisodeSort = (typeof EPISODE_SORTS)[number]

/** 实体与关系的列表只按两种时间排 */
export const SIMPLE_SORTS = ['create_time', 'update_time'] as const
export type SimpleSort = (typeof SIMPLE_SORTS)[number]

/** 实体与关系只有「正常 / 失活」两态，列表筛选另有一档「全部」 */
export const SIMPLE_STATUS_FILTERS = ['active', 'inactive', 'all'] as const
export type SimpleStatusFilter = (typeof SIMPLE_STATUS_FILTERS)[number]

export const ORDERS = ['desc', 'asc'] as const
export type MemoryOrder = (typeof ORDERS)[number]

/**
 * 段落的来源类型（对应后端 `OriginKind`）
 *
 * 空串是「全部」这一档，所以列表与筛选都把它单独拿出来，不混进数组里。
 */
export const ORIGIN_KINDS = [
  'message',
  'consolidation',
  'task',
  'manual',
  'plugin',
  'affection',
] as const
export type OriginKind = (typeof ORIGIN_KINDS)[number]

export const PARAGRAPH_ACTIONS = [
  'freeze',
  'unfreeze',
  'protect',
  'unprotect',
  'reinforce',
  'demote',
  'quarantine',
  'restore',
] as const
export type ParagraphAction = (typeof PARAGRAPH_ACTIONS)[number]

/** episode 没有冻结 / 保护 / 调权这些列，只有隔离与放回 */
export const EPISODE_ACTIONS = ['quarantine', 'restore'] as const
export type EpisodeAction = (typeof EPISODE_ACTIONS)[number]

export type MemoryItemAction = ParagraphAction | EpisodeAction

export const BULK_ACTIONS = [
  'delete',
  'hard_delete',
  'quarantine',
  'restore',
  'freeze',
  'unfreeze',
] as const
export type BulkAction = (typeof BULK_ACTIONS)[number]

export interface MemoryInstanceOption {
  adapter_key: string
  instance_key: string
  display_name: string
}

export interface MemoryChannelOption {
  chat_key: string
  channel_name: string
  channel_type: string
}

export interface MemoryPresetOption {
  preset_id: number
  name: string
}

export interface MemoryWorkspaceOption {
  workspace_id: number
  name: string
}

export interface ScopeOptionsResponse {
  instances: MemoryInstanceOption[]
  channels: MemoryChannelOption[]
  presets: MemoryPresetOption[]
  /** 能选的工作区：平台方是全部，租户是自己可访问的那些；老后端没有这个键 */
  workspaces?: MemoryWorkspaceOption[]
  /**
   * 记忆域分区开没开：没开时按频道 / 按实例重建、清理近重复都做不了，页头把按钮置灰并说明原因。
   * 老后端没有这个键（`undefined`），按「不知道」处理，不置灰
   */
  domain_scope_enabled?: boolean | null
}

export interface ParagraphListItem {
  id: number
  workspace_id: number
  adapter_key: string
  instance_key: string
  preset_id: number
  origin_chat_key: string | null
  origin_chat_type: string
  /** 来源类型；老行上可能为空，调用方按「未知来源」处理 */
  origin_kind: string | null
  /** 来源引用（里程碑那类会指回产生它的对象）；空 = 没有 */
  origin_ref: string | null
  summary: string
  content: string
  cognitive_type: string
  knowledge_type: string
  status: string
  is_frozen: boolean
  is_protected: boolean
  /** 敏感事：只在来源频道里被想起；老后端没有这个键时按非敏感处理 */
  is_sensitive?: boolean
  blocked_round_hits: number
  quarantined_at: string | null
  quarantine_reason: string
  create_time: string | null
  update_time: string | null
  person_accounts: string[]
  /** 与 `person_accounts` 一一对应、顺序相同，带显示名；老后端没有这个键 */
  persons?: PersonLabel[]
  /** 所属事件；没归入任何事件时为空 */
  episode_id?: number | null
  /**
   * 当前身份只是因为这一行所在的工作区归自己才看得到它（行上的实例不在自己名下）：
   * 只有它自己的内容，不带「涉及的人」，能做的操作也少一些
   */
  limited?: boolean
}

/**
 * 一段记忆里「涉及的人」的显示名
 *
 * `display_name` 是这个账号在来源频道里最近的昵称（没有就取好感记录里的）；`call_name` 是
 * 好感里模型给这个人记的称呼——模型写的不可信内容，只当纯文本显示。查不到时都是空串。
 */
export interface PersonLabel {
  account: string
  display_name: string
  call_name: string
  name_source?: PersonNameSource
}

/**
 * 昵称从哪来：`chat` 来源频道里的发言；`affection` 好感记录（好感域共用的「最近一次见到的
 * 昵称」，可能是在别的群或私聊里看到的）；空串或缺省 = 没查到 / 老后端
 */
export type PersonNameSource = 'chat' | 'affection' | ''

/** 「记忆里出现过的人」的一行；`account` 原样传给段落列表的 `person` 筛出来的就是这一组 */
export interface MemoryPersonItem {
  account: string
  /** 并进这一行的全部账号（选了实例时同一个人的几个账号并成一行） */
  accounts: string[]
  display_name: string
  call_name: string
  name_source?: PersonNameSource
  paragraph_count: number
  last_paragraph_id: number
  /** 这一行的人在哪些实例上出现过；全局视图下打开人物卡要从这里挑一个 */
  instances: Array<{ adapter_key: string; instance_key: string }>
}

export interface MemoryPersonListResponse {
  total: number
  items: MemoryPersonItem[]
}

/**
 * 按事件分组的一行
 *
 * `episode_id` 为空的那一行是「没归入任何事件」的段落；`visible` 为假表示段落还指着这个事件，
 * 但事件已经没了或不在可见范围里，此时只有编号。
 */
export interface MemoryTopicItem {
  episode_id: number | null
  title: string
  narrative_summary: string
  paragraph_count: number
  last_time: string | null
  visible: boolean
}

export interface MemoryTopicListResponse {
  total: number
  items: MemoryTopicItem[]
}

export interface ParagraphListResponse {
  total: number
  items: ParagraphListItem[]
}

export interface EpisodeListItem {
  id: number
  workspace_id: number
  adapter_key: string
  instance_key: string
  preset_id: number
  origin_chat_key: string | null
  origin_chat_type: string
  title: string
  narrative_summary: string
  status: string
  blocked_round_hits: number
  quarantined_at: string | null
  quarantine_reason: string
  time_start: string | null
  time_end: string | null
  create_time: string | null
  update_time: string | null
}

export interface EpisodeListResponse {
  total: number
  items: EpisodeListItem[]
}

/** 实体列表的一行；`status` 只有 `active` / `inactive` 两种 */
export interface EntityListItem {
  id: number
  workspace_id: number
  adapter_key: string
  instance_key: string
  preset_id: number
  origin_chat_key: string | null
  entity_type: string
  name: string
  canonical_name: string
  appearance_count: number
  status: string
  create_time: string
  update_time: string
}

export interface EntityListResponse {
  total: number
  items: EntityListItem[]
}

/**
 * 关系列表的一行
 *
 * `subject_name` / `object_name` 是主语 / 宾语实体的规范名；实体行不在、或当前身份看不见
 * 那个实体时是空串（编号照给）。`effective_weight` 是读时衰减后的权重。
 */
export interface RelationListItem {
  id: number
  workspace_id: number
  adapter_key: string
  instance_key: string
  preset_id: number
  origin_chat_key: string | null
  subject_entity_id: number
  subject_name: string
  predicate: string
  object_entity_id: number
  object_name: string
  paragraph_id: number | null
  base_weight: number
  effective_weight: number
  status: string
  create_time: string
  update_time: string
}

export interface RelationListResponse {
  total: number
  items: RelationListItem[]
}

/** 请求范围内的计数；「正常状态」指没有失活（隔离、软删、清理都算失活） */
export interface MemoryStatsResponse {
  paragraph_count: number
  episodic_count: number
  semantic_count: number
  episode_count: number
  entity_count: number
  relation_count: number
  /** 最近 7 天的强化记录条数 */
  reinforcement_count_7d: number
}

/** 整库维护：清理低价值的结果 */
export interface MemoryPruneResponse {
  paragraphs_pruned: number
  relations_pruned: number
  entities_pruned: number
}

export interface MemoryRebuildChannelStatus {
  chat_key: string
  status: string
  upper_bound_message_db_id: number
  initial_cursor_db_id: number
  last_cursor_db_id: number
  message_count_total: number
  messages_processed: number
  completed: boolean
  progress_ratio: number
  last_error?: string | null
}

export interface MemoryRebuildStartResponse {
  job_id: string
  reused: boolean
  status: string
  message: string
}

export interface MemoryRebuildStatus {
  workspace_id: number
  job_id?: string | null
  is_running: boolean
  status: 'idle' | 'running' | 'completed' | 'failed' | string
  phase?: string | null
  started_at: string | null
  finished_at: string | null
  cutoff: string | null
  semantic_replayed: boolean
  cancel_requested: boolean
  current_chat_key?: string | null
  last_heartbeat_at?: string | null
  failure_code?: string | null
  failure_reason?: string | null
  overall_progress_percent: number
  total_channels: number
  completed_channels: number
  total_messages_processed: number
  /** 这次任务要不要回放绑定频道；缺省（旧任务）按 true 处理 */
  include_channels?: boolean
  channels: MemoryRebuildChannelStatus[]
}

/** 按频道重建：发起之前的预估 */
export interface ChannelRebuildEstimate {
  chat_key: string
  /** 要回放的消息条数 */
  message_count: number
  /** 大约几次模型调用 */
  estimated_calls: number
  /** 回看起点（ISO 时间）；`null` = 不限 */
  cutoff: string | null
  /** 记忆域分区开没开；没开不能按频道重建 */
  domain_scope_enabled: boolean
  /**
   * 这个频道的聊天记忆开没开（频道找不到也算没开）；没开时发起会被拒（重建只删不写）。
   * 老后端没有这个键，按开着处理
   */
  chat_memory_enabled?: boolean
}

export const CHANNEL_REBUILD_STATUSES = [
  'idle',
  'running',
  'completed',
  'failed',
  'cancelled',
] as const
export type ChannelRebuildState = (typeof CHANNEL_REBUILD_STATUSES)[number]

/**
 * 按频道重建的进度
 *
 * `idle` 表示这个频道没有重建记录；记录只在服务进程里，进程重启之后也回到 `idle`。
 */
export interface ChannelRebuildStatus {
  chat_key: string
  status: ChannelRebuildState
  is_running: boolean
  /** 已请求取消；当前这一批跑完才停 */
  cancel_requested: boolean
  started_at: string | null
  finished_at: string | null
  message_count_total: number
  messages_processed: number
  /** 0 ~ 100 */
  progress_percent: number
  /** 开始时清掉的旧段落数 */
  paragraphs_deleted: number
  /** 到目前新写出的段落数 */
  paragraphs_created: number
  /** 失败原因；`completed` 时若有值，是「部分批次被跳过」的警告 */
  last_error: string | null
  /** 回放中被沉淀判为跳过的批次数；老后端没有这个键 */
  skipped_batches?: number
  /** 最近一次跳过的原因代码；界面翻成人话，认不出的原样显示 */
  last_skip_reason?: string | null
  /** 删旧记忆之前试调沉淀模型就失败了：任务失败，但旧记忆原样保留 */
  probe_failed?: boolean
}

/** 近重复预览里的一段；正文是后端截断过的 */
export interface DedupParagraphPreview {
  id: number
  content: string
  knowledge_type: string
  create_time: string | null
  base_weight: number
  is_protected: boolean
  is_frozen: boolean
}

/** 一对近重复：`keep` 留下、`drop` 隔离 */
export interface DedupPair {
  keep: DedupParagraphPreview
  drop: DedupParagraphPreview
  score: number
}

export interface DedupScanResponse {
  chat_key: string
  pairs: DedupPair[]
  /** 实际参与比较的段落数 */
  scanned: number
  /** 有分组超过上限，只扫了最近的那些；清完可以再扫一次 */
  truncated: boolean
  min_score: number
}

export interface DedupScanParams extends MemoryScopeParams {
  chat_key: string
  /** 不传则用服务端配置的门槛（返回值里的 `min_score` 是实际用的那个） */
  min_score?: number
}

export interface DedupApplyResponse {
  applied: number
  skipped: number
}

/** 按实例重建之前的估计：只数，不调模型 */
export interface InstanceRebuildEstimate {
  instance_key: string
  adapter_key: string
  channels_total: number
  channels_to_rebuild: number
  channels_to_skip: number
  message_count: number
  estimated_calls: number
  /** 记忆域分区开没开；没开不能按实例重建 */
  domain_scope_enabled: boolean
}

/** 跳过的一个频道与原因代码；界面翻成人话，认不出的原样显示 */
export interface InstanceRebuildSkipItem {
  chat_key: string
  reason: string
}

export const INSTANCE_REBUILD_STATUSES = [
  'idle',
  'running',
  'completed',
  'failed',
  'cancelled',
] as const
export type InstanceRebuildState = (typeof INSTANCE_REBUILD_STATUSES)[number]

/** 按实例重建的进度；记录只在服务进程里，进程重启之后回到 `idle` */
export interface InstanceRebuildStatus {
  instance_key: string
  adapter_key: string
  status: InstanceRebuildState
  is_running: boolean
  cancel_requested: boolean
  started_at: string | null
  finished_at: string | null
  channels_total: number
  channels_done: number
  channels_skipped: number
  channels_failed: number
  current_chat_key: string | null
  messages_processed: number
  paragraphs_deleted: number
  paragraphs_created: number
  last_error: string | null
  skipped_detail: InstanceRebuildSkipItem[]
  /** 0 ~ 100，按已经轮到的频道数算 */
  progress_percent: number
  /** 某个频道试调沉淀模型失败，整次就此停下；老后端没有这个键 */
  aborted_model_unavailable?: boolean
  /** 停下时没轮到、记忆保持原样的频道数 */
  channels_not_started?: number
}

export interface InstanceRebuildScopeParams {
  instance_key: string
  adapter_key: string
}

export interface QuarantineListItem {
  memory_type: string
  id: number
  title_or_summary: string
  origin_chat_key: string | null
  quarantined_at: string | null
  quarantine_reason: string
  blocked_round_hits: number
  /** 认知类型；只有段落行有，事件行为空 */
  cognitive_type?: string | null
  /** 知识类型；只有段落行有，事件行为空 */
  knowledge_type?: string | null
  /** 同段落列表行上的 `limited`：只靠所在工作区放行的行，不能放回也不能彻底删除；老后端没有这个键 */
  limited?: boolean
}

export interface QuarantineListResponse {
  total: number
  items: QuarantineListItem[]
}

export interface MemoryPerson {
  account: string
  display_name: string
  /** 好感里的称呼；老后端没有这个键 */
  call_name?: string
  name_source?: PersonNameSource
}

/**
 * 单条详情
 *
 * 四种记忆类型的列不一样，服务端只固定三列共有的信息，其余原样透传；
 * 这里把段落与 episode 会用到的列都写成可选项，读取时按 `memory_type` 收窄。
 */
export interface MemoryItemDetail {
  id: number
  memory_type: MemoryType
  status: MemoryDetailStatus
  /** 这条记忆怎么来的，见 `OriginKind`；老数据可能为空 */
  origin_kind?: string | null
  /** 与 `origin_kind` 配套的来源标识（里程碑存的是事件编号） */
  origin_ref?: string | null
  content?: string
  summary?: string
  cognitive_type?: string
  knowledge_type?: string
  origin_chat_key?: string | null
  origin_channel_name?: string
  is_frozen?: boolean
  is_protected?: boolean
  /** 敏感事：只在来源频道里被想起；老后端没有这个键时按非敏感处理 */
  is_sensitive?: boolean
  base_weight?: number
  blocked_round_hits?: number
  quarantined_at?: string | null
  quarantine_reason?: string
  persons?: MemoryPerson[]
  /** 所属事件；`visible` 为假时事件已经没了或不在可见范围，只给编号（老后端没有这个键） */
  episode?: { id: number; title: string; visible?: boolean } | null
  reinforcement_count?: number
  workspace_id?: number
  instance_key?: string
  adapter_key?: string
  preset_id?: number
  title?: string
  narrative_summary?: string
  time_start?: string | null
  time_end?: string | null
  /** 同列表行上的 `limited`：只靠工作区放行的行，界面据此收起用不了的操作 */
  limited?: boolean
  /** 读时衰减后的权重；段落与关系有，算不出来时没有这个键 */
  effective_weight?: number
  /** 关系：主语 / 宾语实体的规范名；实体行不在或看不见时是空串 */
  subject_name?: string
  object_name?: string
  subject_entity_id?: number
  object_entity_id?: number
  predicate?: string
  /** 关系：它出自哪一段 */
  paragraph_id?: number | null
  /** 实体：原始名、规范名、类型、别名、出现次数 */
  name?: string
  canonical_name?: string
  entity_type?: string
  aliases?: string[] | null
  appearance_count?: number
  /** 事件：参与实体（只列当前身份看得见的） */
  participant_entities?: MemoryEpisodeParticipant[]
  /** 事件：成员段落，按事件时间排（只列当前身份看得见的） */
  paragraphs?: MemoryEpisodeMember[]
}

export interface MemoryEpisodeParticipant {
  id: number
  name: string
  entity_type: string
}

export interface MemoryEpisodeMember {
  id: number
  summary: string
  cognitive_type: string
  event_time: string | null
}

export interface MemoryItemUpdateBody {
  content?: string
  summary?: string
  person_accounts?: string[]
  title?: string
  narrative_summary?: string
}

export interface MemoryTraceMessage {
  db_id: number
  message_id: string
  sender_name: string
  send_timestamp: number
  content_preview: string
}

export interface MemoryTraceResponse {
  workspace_id: number
  memory_type: string
  memory_id: number
  origin_kind: string | null
  origin_ref: string | null
  origin_chat_key: string | null
  anchor_msg_id: string | null
  anchor_msg_id_start: string | null
  anchor_msg_id_end: string | null
  anchor_timestamp_start: number | null
  anchor_timestamp_end: number | null
  cross_channel: boolean
  messages: MemoryTraceMessage[]
}

export interface HardDeleteReport {
  paragraphs: number
  persons: number
  relations: number
  episodes: number
  entities: number
  reinforcement_logs: number
  vectors_failed: boolean
}

export interface BulkResult {
  matched: number
  affected: number
  failed_ids: number[]
  cascade: HardDeleteReport | null
}

/** 按筛选批量执行时的条件，键名与列表端点的查询参数一致 */
export interface ParagraphFilterSelection {
  partition?: MemoryPartition
  chat_key?: string | null
  preset_id?: number | null
  person?: string
  status?: MemoryStatusFilter
  frozen?: boolean | null
  protected?: boolean | null
  /** 敏感筛选：`true` 只看敏感，`false` 不含敏感，不传 = 不筛 */
  sensitive?: boolean
  cognitive_type?: string | null
  knowledge_type?: string | null
  time_from?: string | null
  time_to?: string | null
  q?: string | null
  origin_kind?: OriginKind | null
  /** 所属事件：`none` 或事件 ID，与列表的 `episode` 参数相同 */
  episode?: string | null
  sort?: MemorySort
  order?: MemoryOrder
  page?: number
  page_size?: number
}

export interface BulkSelection {
  ids?: number[]
  filter?: ParagraphFilterSelection
}

export interface BulkParagraphsBody {
  selection: BulkSelection
  action: BulkAction
  dry_run?: boolean
  expected_count?: number
}

export interface SummaryListEntry {
  chat_key: string
  preset_id: number
  adapter_key: string
  instance_key: string
  id: number
  version: number
  content: string
  source: string
  create_time: string | null
  version_count: number
  paused: boolean
}

export interface SummaryListResponse {
  total: number
  items: SummaryListEntry[]
}

export interface SummaryVersionItem {
  id: number
  version: number
  content: string
  source: string
  source_version: number | null
  edited_by: string
  create_time: string | null
}

export interface SummaryVersionsResponse {
  chat_key: string
  preset_id: number
  paused: boolean
  paused_by: string
  paused_at: string | null
  versions: SummaryVersionItem[]
}

export interface SummaryPauseResponse {
  paused: boolean
  paused_by: string
  paused_at: string | null
}

export interface PromptRoundListItem {
  id: number
  chat_key: string
  preset_id: number
  outcome: string
  render_count: number
  memory_state: string
  memory_items_count: number
  memory_block_chars: number
  summary_state: string
  summary_version: number | null
  /** 这一轮注入的那一版摘要的生成时间；那一版已不保留时为空 */
  summary_created_at?: string | null
  summary_chars: number
  affection_shown: boolean
  affection_chars: number
  affection_people: number
  /** 这一轮注入的关系里程碑段落；空数组 = 没有 */
  affection_milestone_ids?: number[]
  /** 世界书一栏：注入状态与真正注入的条目数、字数 */
  worldbook_state: string
  worldbook_count: number
  worldbook_chars: number
  /** 注入条目的 token 合计；旧行没有这个口径，为 null */
  worldbook_tokens: number | null
  /**
   * 酒馆卡与高级槽位的本轮状态（门控结论、后置指令与预填的字数等）
   *
   * 后端是 `dict[str, Any]`，键随卡片版本与槽位开关而变，这里不猜形状；要用某个键的地方
   * 自己收窄。老行上是空对象。
   */
  tavern_items?: Record<string, unknown>
  /**
   * 角色状态块的本轮状态（注入与否、token、被截掉的组等）
   *
   * 与 `tavern_items` 同样是不定形状的字典，只含计数与名字；没有记录时是空对象。
   */
  state_items?: Record<string, unknown>
  started_at: string | null
  finished_at: string | null
}

export interface PromptRoundListResponse {
  total: number
  items: PromptRoundListItem[]
}

export interface PromptRoundMemoryItem {
  type: string
  id: number
  status: string
  preview: string
  chars: number
  renders: number
  /** 与当时那几句对话的向量相似度；旧行或非语义命中没有这个字段 */
  score?: number | null
}

/** 明细里的世界书条目：注入的、命中了但没注入的，以及模型自己查过的 */
export type PromptRoundWorldbookItemType =
  | 'worldbook'
  | 'worldbook_dropped'
  | 'worldbook_lookup'

/** 明细里的世界书条目；`type = 'worldbook'` 是注入的，`'worldbook_dropped'` 是命中了但没注入的，`'worldbook_lookup'` 是模型主动查的 */
export interface PromptRoundWorldbookItem {
  type: PromptRoundWorldbookItemType
  id: number
  /** 租户看不到的书（`status = 'hidden'`）没有这个键 */
  book_id?: number
  chars: number
  /** 这一轮分词系数下的 token 数；旧行没有这个字段 */
  tokens?: number | null
  position?: string
  trusted?: boolean
  renders?: number
  /**
   * 注入行里 `semantic` 表示这一条是语义命中；被跳过的行是预算新行 `global_tokens` /
   * `book_tokens` / `max_entries`（旧行 `global_chars` / `book_chars`），或用途与模板
   * `state_only` / `template_unsupported` / `template_trap` / `template_error` /
   * `template_empty` / `template_budget`
   */
  reason?: string
  /** 语义命中的相似度；旧行没有这个字段 */
  score?: number
  /** active / disabled / quarantined / hard_deleted / hidden */
  status: string
  book_name: string
  comment: string
}

export interface PromptRoundDetail {
  id: number
  round_id: string
  chat_key: string
  adapter_key: string
  instance_key: string
  preset_id: number
  workspace_id: number
  outcome: string
  render_count: number
  memory_state: string
  memory_items: PromptRoundMemoryItem[]
  /** 这一轮记忆筛选的模型判定；旧后端没有这个键。`paused`：筛选模型组熔断停用中，没有调用 */
  memory_judge?: { mode: 'model' | 'fallback' | 'paused'; pool: number; kept: number } | null
  memory_block_chars: number
  cooldown_skipped: number
  summary_state: string
  summary_id: number | null
  summary_version: number | null
  summary_chars: number
  affection_shown: boolean
  affection_chars: number
  affection_people: number
  /** 这一轮好感块里注入的关系里程碑段落，同样能点开记忆条目详情 */
  affection_milestone_ids: number[]
  worldbook_state: string
  worldbook_items: PromptRoundWorldbookItem[]
  worldbook_chars: number
  /** 注入条目的 token 合计；旧行没有这个口径，为 null */
  worldbook_tokens?: number | null
  /** 这一轮的预算换算结果；旧行为空对象 */
  worldbook_budget: WorldbookBudgetInfo | Record<string, never>
  /** 酒馆卡与高级槽位的本轮状态；形状同列表行，见上面的说明 */
  tavern_items?: Record<string, unknown>
  /** 角色状态块的本轮状态；形状同列表行，见上面的说明 */
  state_items?: Record<string, unknown>
  started_at: string | null
  finished_at: string | null
  summary: PromptRoundSummaryRef
}

/**
 * 明细里「这一轮注入的那一版摘要」
 *
 * `state`：current（仍是最新版）/ outdated（之后又更新过）/ deleted（那一版已不保留）/ none。
 * 那一版还在时带生成时间与正文。
 */
export interface PromptRoundSummaryRef {
  id?: number | null
  version?: number | null
  state?: string
  is_latest?: boolean
  create_time?: string | null
  content?: string
}

export interface ParagraphListParams {
  partition?: MemoryPartition
  chat_key?: string
  preset_id?: number | null
  person?: string
  status?: MemoryStatusFilter
  frozen?: boolean | null
  protected?: boolean | null
  /** 敏感筛选：`true` 只看敏感，`false` 不含敏感，不传 = 不筛 */
  sensitive?: boolean
  cognitive_type?: string
  knowledge_type?: string
  /** 来源类型；不传 = 全部 */
  origin_kind?: OriginKind
  /** 所属事件：`none` = 没归入任何事件，数字 = 事件 ID；不传 = 不筛 */
  episode?: string
  time_from?: string
  time_to?: string
  q?: string
  sort?: MemorySort
  order?: MemoryOrder
  page?: number
  page_size?: number
}

/** 「记忆里出现过的人」：与段落列表同一套筛选，去掉人这一项；`account_q` 只按账号匹配 */
export type MemoryPersonListParams = Omit<ParagraphListParams, 'person' | 'sort' | 'order'> & {
  account_q?: string
}

/** 按事件分组：与段落列表同一套筛选，去掉事件这一项 */
export type MemoryTopicListParams = Omit<ParagraphListParams, 'episode' | 'sort' | 'order'>

/** episode 不接受按人 / 认知类型 / 知识类型筛选，查询类型里索性不放这三项 */
export interface EpisodeListParams {
  partition?: MemoryPartition
  chat_key?: string
  preset_id?: number | null
  status?: MemoryStatusFilter
  time_from?: string
  time_to?: string
  q?: string
  sort?: EpisodeSort
  order?: MemoryOrder
  page?: number
  page_size?: number
}

/** 实体 / 关系列表：只有范围类的筛选、两态状态、关键词与两种时间排序 */
export interface SimpleListParams {
  partition?: MemoryPartition
  chat_key?: string
  preset_id?: number | null
  status?: SimpleStatusFilter
  /** 实体按原始名与规范名包含，关系按谓词包含 */
  q?: string
  sort?: SimpleSort
  order?: MemoryOrder
  page?: number
  page_size?: number
}

export interface MemoryStatsParams {
  partition?: MemoryPartition
  chat_key?: string
  preset_id?: number | null
}

export interface QuarantineListParams {
  partition?: MemoryPartition
  chat_key?: string
  preset_id?: number | null
  page?: number
  page_size?: number
}

export interface SummaryListParams {
  chat_key?: string
  preset_id?: number | null
  page?: number
  page_size?: number
}

export interface PromptRoundListParams {
  chat_key: string
  page?: number
  page_size?: number
}

/**
 * 图谱节点：段落 / 事件 / 实体 / 关系，外加「人」（`memory_type === 'person'`，`ref_id` 为 0，
 * 没有单条详情；账号、名字、段数在 `metadata` 里）
 *
 * 段落节点的 `metadata` 另带 `memory_status`（与列表同一套状态）、`is_milestone`（关系里程碑）
 * 与 `origin_chat_key`。
 */
export interface MemoryGraphNode {
  id: string
  memory_type: string
  ref_id: number
  label: string
  subtitle: string
  status: string
  cognitive_type: string | null
  weight: number
  size: number
  importance: number
  paragraph_id: number | null
  metadata: Record<string, unknown>
}

export interface MemoryGraphEdge {
  id: string
  source: string
  target: string
  edge_type: string
  label: string
  weight: number
  strength: number
  status: string
  cognitive_type: string | null
  metadata: Record<string, unknown>
}

export interface MemoryGraphResponse {
  generated_at: string
  node_count: number
  edge_count: number
  nodes: MemoryGraphNode[]
  edges: MemoryGraphEdge[]
}

/** 与段落列表同名同义的几项筛选，外加是否画失活的、最多画多少段 */
export interface MemoryGraphParams {
  partition?: MemoryPartition
  chat_key?: string
  preset_id?: number | null
  person?: string
  include_inactive?: boolean
  time_from?: string
  time_to?: string
  limit?: number
}

/** 去掉空值；`0`、`false`、`'all'` 都保留 */
function compact<T extends object>(params: T): Record<string, unknown> {
  return Object.fromEntries(
    Object.entries(params).filter(([, value]) => value !== undefined && value !== null && value !== '')
  )
}

export const memoryApi = {
  getScopeOptions: async (scope: MemoryScopeParams): Promise<ScopeOptionsResponse> => {
    const response = await axios.get<ScopeOptionsResponse>('/memory/scope-options', {
      params: compact(scope),
    })
    return response.data
  },

  /** 记忆图谱（只读）；节点详情用 `getItem` */
  getGraph: async (params: MemoryGraphParams & MemoryScopeParams): Promise<MemoryGraphResponse> => {
    const response = await axios.get<MemoryGraphResponse>('/memory/graph', {
      params: compact(params),
    })
    return response.data
  },

  listParagraphs: async (
    params: ParagraphListParams & MemoryScopeParams
  ): Promise<ParagraphListResponse> => {
    const response = await axios.get<ParagraphListResponse>('/memory/paragraphs', {
      params: compact(params),
    })
    return response.data
  },

  /** 满足筛选的段落里出现过哪些人、各几段（只读，按段数倒序） */
  listPersons: async (
    params: MemoryPersonListParams & MemoryScopeParams
  ): Promise<MemoryPersonListResponse> => {
    const response = await axios.get<MemoryPersonListResponse>('/memory/persons', {
      params: compact(params),
    })
    return response.data
  },

  /** 满足筛选的段落按所属事件分组（只读） */
  listTopics: async (
    params: MemoryTopicListParams & MemoryScopeParams
  ): Promise<MemoryTopicListResponse> => {
    const response = await axios.get<MemoryTopicListResponse>('/memory/topics', {
      params: compact(params),
    })
    return response.data
  },

  listEpisodes: async (
    params: EpisodeListParams & MemoryScopeParams
  ): Promise<EpisodeListResponse> => {
    const response = await axios.get<EpisodeListResponse>('/memory/episodes', {
      params: compact(params),
    })
    return response.data
  },

  // --- 整库维护：按工作区做，范围就是这一个工作区（后端先核对工作区归属） ---

  /** 清空这个工作区的全部结构化记忆与向量 */
  resetWorkspace: async (workspaceId: number): Promise<void> => {
    await axios.post('/memory/maintenance/reset', null, { params: { workspace_id: workspaceId } })
  },

  /** 清理这个工作区里的低价值段落、关系与孤立实体 */
  pruneWorkspace: async (workspaceId: number): Promise<MemoryPruneResponse> => {
    const response = await axios.post<MemoryPruneResponse>('/memory/maintenance/prune', null, {
      params: { workspace_id: workspaceId },
    })
    return response.data
  },

  /** 清空并重新沉淀（后台任务，进度用 `getWorkspaceRebuildStatus` 看） */
  rebuildWorkspace: async (workspaceId: number): Promise<MemoryRebuildStartResponse> => {
    const response = await axios.post<MemoryRebuildStartResponse>(
      '/memory/maintenance/rebuild',
      null,
      { params: { workspace_id: workspaceId } }
    )
    return response.data
  },

  cancelWorkspaceRebuild: async (workspaceId: number): Promise<MemoryRebuildStartResponse> => {
    const response = await axios.post<MemoryRebuildStartResponse>(
      '/memory/maintenance/rebuild/cancel',
      null,
      { params: { workspace_id: workspaceId } }
    )
    return response.data
  },

  getWorkspaceRebuildStatus: async (workspaceId: number): Promise<MemoryRebuildStatus> => {
    const response = await axios.get<MemoryRebuildStatus>('/memory/maintenance/rebuild/status', {
      params: { workspace_id: workspaceId },
    })
    return response.data
  },

  // --- 按频道重建：清掉这一个频道在聊天里沉淀的记忆，再从聊天记录重新沉淀（后端先核对频道归属） ---

  /** 发起之前的预估：要回放多少消息、大约几次模型调用（只读） */
  estimateChannelRebuild: async (chatKey: string): Promise<ChannelRebuildEstimate> => {
    const response = await axios.get<ChannelRebuildEstimate>(
      '/memory/maintenance/channel-rebuild/estimate',
      { params: { chat_key: chatKey } }
    )
    return response.data
  },

  /** 发起（后台任务）；这个频道已有任务在跑时拿回的是那个任务，不会重复发起 */
  startChannelRebuild: async (chatKey: string): Promise<ChannelRebuildStatus> => {
    const response = await axios.post<ChannelRebuildStatus>(
      '/memory/maintenance/channel-rebuild',
      null,
      { params: { chat_key: chatKey } }
    )
    return response.data
  },

  getChannelRebuildStatus: async (chatKey: string): Promise<ChannelRebuildStatus> => {
    const response = await axios.get<ChannelRebuildStatus>(
      '/memory/maintenance/channel-rebuild/status',
      { params: { chat_key: chatKey } }
    )
    return response.data
  },

  /** 请求取消；当前这一批跑完才停 */
  cancelChannelRebuild: async (chatKey: string): Promise<ChannelRebuildStatus> => {
    const response = await axios.post<ChannelRebuildStatus>(
      '/memory/maintenance/channel-rebuild/cancel',
      null,
      { params: { chat_key: chatKey } }
    )
    return response.data
  },

  // --- 存量近重复：扫出这个频道里该隔离的多余段落，勾选后隔离（后端逐对重新校验） ---

  /** 扫描只读；门槛不传则用服务端配置值，返回值里的 `min_score` 是实际用的那个 */
  scanDuplicates: async (params: DedupScanParams): Promise<DedupScanResponse> => {
    const response = await axios.get<DedupScanResponse>('/memory/dedup/scan', {
      params: compact(params),
    })
    return response.data
  },

  /** `pairs` 是 `{ keep_id, drop_id }`；后端逐对重新校验，不通过的对进 `skipped` */
  applyDuplicates: async (
    body: { chat_key: string; pairs: Array<{ keep_id: number; drop_id: number }> },
    scope: MemoryScopeParams
  ): Promise<DedupApplyResponse> => {
    const response = await axios.post<DedupApplyResponse>('/memory/dedup/apply', body, {
      params: compact(scope),
    })
    return response.data
  },

  // --- 按实例重建：把这个实例下开着聊天记忆的频道逐个清掉、从聊天记录重新沉淀 ---

  estimateInstanceRebuild: async (
    params: InstanceRebuildScopeParams
  ): Promise<InstanceRebuildEstimate> => {
    const response = await axios.get<InstanceRebuildEstimate>(
      '/memory/maintenance/instance-rebuild/estimate',
      { params }
    )
    return response.data
  },

  /** 发起（后台任务）；这个实例已有任务在跑时拿回的是那个任务，另一个实例正在跑则报错 */
  startInstanceRebuild: async (
    params: InstanceRebuildScopeParams
  ): Promise<InstanceRebuildStatus> => {
    const response = await axios.post<InstanceRebuildStatus>(
      '/memory/maintenance/instance-rebuild',
      null,
      { params }
    )
    return response.data
  },

  getInstanceRebuildStatus: async (
    params: InstanceRebuildScopeParams
  ): Promise<InstanceRebuildStatus> => {
    const response = await axios.get<InstanceRebuildStatus>(
      '/memory/maintenance/instance-rebuild/status',
      { params }
    )
    return response.data
  },

  /** 请求取消；当前频道在批次之间停下，之后的频道不再开始 */
  cancelInstanceRebuild: async (
    params: InstanceRebuildScopeParams
  ): Promise<InstanceRebuildStatus> => {
    const response = await axios.post<InstanceRebuildStatus>(
      '/memory/maintenance/instance-rebuild/cancel',
      null,
      { params }
    )
    return response.data
  },

  /** 请求范围内正常状态的段落、事件、实体、关系各几条（只读） */
  getStats: async (
    params: MemoryStatsParams & MemoryScopeParams
  ): Promise<MemoryStatsResponse> => {
    const response = await axios.get<MemoryStatsResponse>('/memory/stats', {
      params: compact(params),
    })
    return response.data
  },

  listEntities: async (
    params: SimpleListParams & MemoryScopeParams
  ): Promise<EntityListResponse> => {
    const response = await axios.get<EntityListResponse>('/memory/entities', {
      params: compact(params),
    })
    return response.data
  },

  listRelations: async (
    params: SimpleListParams & MemoryScopeParams
  ): Promise<RelationListResponse> => {
    const response = await axios.get<RelationListResponse>('/memory/relations', {
      params: compact(params),
    })
    return response.data
  },

  listQuarantine: async (
    params: QuarantineListParams & MemoryScopeParams
  ): Promise<QuarantineListResponse> => {
    const response = await axios.get<QuarantineListResponse>('/memory/quarantine', {
      params: compact(params),
    })
    return response.data
  },

  getItem: async (memoryType: MemoryType, id: number): Promise<MemoryItemDetail> => {
    const response = await axios.get<MemoryItemDetail>(
      `/memory/items/${encodeURIComponent(memoryType)}/${id}`
    )
    return response.data
  },

  traceParagraph: async (id: number): Promise<MemoryTraceResponse> => {
    const response = await axios.get<MemoryTraceResponse>(`/memory/items/paragraph/${id}/trace`)
    return response.data
  },

  updateItem: async (
    memoryType: MemoryType,
    id: number,
    body: MemoryItemUpdateBody
  ): Promise<MemoryItemDetail> => {
    const response = await axios.put<MemoryItemDetail>(
      `/memory/items/${encodeURIComponent(memoryType)}/${id}`,
      body
    )
    return response.data
  },

  actOnItem: async (
    memoryType: MemoryType,
    id: number,
    action: MemoryItemAction
  ): Promise<{ ok: boolean }> => {
    const response = await axios.post<{ ok: boolean }>(
      `/memory/items/${encodeURIComponent(memoryType)}/${id}/actions`,
      { action }
    )
    return response.data
  },

  deleteItem: async (
    memoryType: MemoryType,
    id: number,
    hard: boolean
  ): Promise<HardDeleteReport> => {
    const response = await axios.delete<HardDeleteReport>(
      `/memory/items/${encodeURIComponent(memoryType)}/${id}`,
      { params: { hard } }
    )
    return response.data
  },

  bulkParagraphs: async (
    body: BulkParagraphsBody,
    scope: MemoryScopeParams
  ): Promise<BulkResult> => {
    const response = await axios.post<BulkResult>('/memory/paragraphs/bulk', body, {
      params: compact(scope),
    })
    return response.data
  },

  listSummaries: async (
    params: SummaryListParams & MemoryScopeParams
  ): Promise<SummaryListResponse> => {
    const response = await axios.get<SummaryListResponse>('/memory/summaries', {
      params: compact(params),
    })
    return response.data
  },

  getSummaryVersions: async (
    chatKey: string,
    presetId: number
  ): Promise<SummaryVersionsResponse> => {
    const response = await axios.get<SummaryVersionsResponse>(
      `/memory/summaries/${encodeURIComponent(chatKey)}/${presetId}`
    )
    return response.data
  },

  editSummary: async (
    chatKey: string,
    presetId: number,
    body: { content: string; base_version: number }
  ): Promise<SummaryVersionItem> => {
    const response = await axios.put<SummaryVersionItem>(
      `/memory/summaries/${encodeURIComponent(chatKey)}/${presetId}`,
      body
    )
    return response.data
  },

  rollbackSummary: async (
    chatKey: string,
    presetId: number,
    toVersion?: number
  ): Promise<SummaryVersionItem> => {
    const response = await axios.post<SummaryVersionItem>(
      `/memory/summaries/${encodeURIComponent(chatKey)}/${presetId}/rollback`,
      toVersion === undefined ? {} : { to_version: toVersion }
    )
    return response.data
  },

  pauseSummary: async (
    chatKey: string,
    presetId: number,
    paused: boolean
  ): Promise<SummaryPauseResponse> => {
    const response = await axios.post<SummaryPauseResponse>(
      `/memory/summaries/${encodeURIComponent(chatKey)}/${presetId}/pause`,
      { paused }
    )
    return response.data
  },

  listPromptRounds: async (
    params: PromptRoundListParams & MemoryScopeParams
  ): Promise<PromptRoundListResponse> => {
    const response = await axios.get<PromptRoundListResponse>('/memory/prompt-rounds', {
      params: compact(params),
    })
    return response.data
  },

  getPromptRound: async (id: number): Promise<PromptRoundDetail> => {
    const response = await axios.get<PromptRoundDetail>(`/memory/prompt-rounds/${id}`)
    return response.data
  },
}
