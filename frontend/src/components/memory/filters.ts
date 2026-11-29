import {
  COGNITIVE_TYPES,
  EPISODE_SORTS,
  KNOWLEDGE_TYPES,
  MEMORY_STATUS_FILTERS,
  ORDERS,
  ORIGIN_KINDS,
  PARTITIONS,
  SIMPLE_SORTS,
  SIMPLE_STATUS_FILTERS,
  SORTS,
  type CognitiveType,
  type EpisodeListParams,
  type EpisodeSort,
  type KnowledgeType,
  type MemoryGraphParams,
  type MemoryOrder,
  type MemoryPartition,
  type MemoryScopeParams,
  type MemorySort,
  type MemoryStatusFilter,
  type OriginKind,
  type ParagraphFilterSelection,
  type ParagraphListParams,
  type QuarantineListParams,
  type SimpleListParams,
  type SimpleStatusFilter,
} from '../../services/api/memory'
import type { MemoryPageTab } from '../../router/routes'

/**
 * 记忆页的筛选状态与 URL 的互转
 *
 * 规则与全站一致：筛选属于「刷新后应当还在」的状态，所以进 query；路径只表达
 * 当前在哪个标签。空值与默认值不写进 URL，非法值在解析时回落默认。
 */

export const MEMORY_SEARCH_MAX_LENGTH = 64

export const MEMORY_PAGE_SIZE_OPTIONS = [20, 50, 100] as const
export const DEFAULT_MEMORY_PAGE_SIZE = 20

export const MEMORY_DOMAINS = ['self', 'group'] as const
export type MemoryDomain = (typeof MEMORY_DOMAINS)[number]

/** 「记忆条目」里能列的四种类型（地址栏 `kind`） */
export const MEMORY_KINDS = ['paragraph', 'episode', 'entity', 'relation'] as const
export type MemoryKind = (typeof MEMORY_KINDS)[number]

/**
 * 状态筛选的取值
 *
 * 段落与事件是四态加「全部」；实体与关系只有「正常 / 失活」两态加「全部」，多出来的那个
 * `inactive` 只对它们有意义。两套共用地址栏的 `status`，发请求时各自收窄（见下面两个函数）。
 */
export type MemoryFilterStatus = MemoryStatusFilter | SimpleStatusFilter

/** 敏感筛选：空串看全部，`only` 只看敏感，`exclude` 不含敏感 */
export const MEMORY_SENSITIVE_FILTERS = ['only', 'exclude'] as const
export type MemorySensitiveFilter = '' | (typeof MEMORY_SENSITIVE_FILTERS)[number]

export interface MemoryFilterState {
  /** 发给后端时叫 `q` */
  search: string
  status: MemoryFilterStatus
  chatKey: string
  presetId: number | null
  partition: MemoryPartition
  /** 只看某一个工作区；`null` 不筛。发给后端时并进作用域（`workspace_id`） */
  workspaceId: number | null
  domain: MemoryDomain
  person: string
  cognitiveType: CognitiveType | ''
  knowledgeType: KnowledgeType | ''
  sensitive: MemorySensitiveFilter
  /** 来源类型；空串 = 全部来源 */
  originKind: OriginKind | ''
  /**
   * 所属事件：空串不筛，`none` = 没归入任何事件，数字串 = 事件 ID
   *
   * 「按事件分组」视图里点「在列表里看这一组」时带上；筛选栏里不单独画控件，由列表上方的
   * 一枚可删除的标签表示。
   */
  episode: string
  timeFrom: string
  timeTo: string
  sort: MemorySort
  order: MemoryOrder
  page: number
}

export const DEFAULT_MEMORY_FILTERS: MemoryFilterState = {
  search: '',
  status: 'active',
  chatKey: '',
  presetId: null,
  partition: 'all',
  workspaceId: null,
  domain: 'self',
  person: '',
  cognitiveType: '',
  knowledgeType: '',
  sensitive: '',
  originKind: '',
  episode: '',
  timeFrom: '',
  timeTo: '',
  sort: 'create_time',
  order: 'desc',
  page: 1,
}

/**
 * 每个标签页认哪些筛选项
 *
 * 切标签时只把这些字段带过去，其余回落默认：隔离区不认「知识类型」「认知类型」，
 * 带过去只会让列表一直是空的。三张表与各标签页筛选栏里的 `fields` 必须一致。
 */
export const MEMORY_TAB_FILTER_FIELDS: Record<
  MemoryPageTab,
  readonly (keyof MemoryFilterState)[]
> = {
  graph: [
    'chatKey',
    'presetId',
    'partition',
    'workspaceId',
    'domain',
    'person',
    'timeFrom',
    'timeTo',
  ],
  items: [
    'search',
    'status',
    'chatKey',
    'presetId',
    'partition',
    'workspaceId',
    'domain',
    'person',
    'cognitiveType',
    'knowledgeType',
    'sensitive',
    'originKind',
    'timeFrom',
    'timeTo',
    'sort',
    'order',
  ],
  quarantine: ['chatKey', 'presetId', 'partition', 'workspaceId'],
}

const DATE_PATTERN = /^\d{4}-\d{2}-\d{2}$/

/** 事件筛选只认 `none` 与正整数；别的回落成不筛，不把非法值交给后端换一个 400 */
export function parseEpisodeFilter(value: string | null): string {
  if (value === null) return ''
  const text = value.trim().toLowerCase()
  if (text === 'none') return 'none'
  return /^[1-9][0-9]{0,17}$/.test(text) ? text : ''
}

const includes = <T extends string>(values: readonly T[], value: string | null): value is T =>
  value !== null && (values as readonly string[]).includes(value)

/** 日期输入框只接受真实存在的 `YYYY-MM-DD`：`2024-02-31` 会被回退成空串 */
function parseDateInput(value: string | null): string {
  if (!value || !DATE_PATTERN.test(value)) return ''
  const date = new Date(`${value}T00:00:00`)
  if (Number.isNaN(date.getTime())) return ''
  const roundTrip = `${date.getFullYear()}-${String(date.getMonth() + 1).padStart(2, '0')}-${String(
    date.getDate()
  ).padStart(2, '0')}`
  return roundTrip === value ? value : ''
}

function parsePresetId(value: string | null): number | null {
  if (value === null || value.trim() === '') return null
  const parsed = Number(value)
  return Number.isInteger(parsed) && parsed >= 0 ? parsed : null
}

// 数据库里工作区编号是 32 位有符号整数
const MAX_WORKSPACE_ID = 2 ** 31 - 1

/** 工作区编号只认正整数（32 位以内）；别的回落成不筛 */
function parseWorkspaceId(value: string | null): number | null {
  if (value === null || !/^[1-9][0-9]{0,9}$/.test(value.trim())) return null
  const parsed = Number(value.trim())
  return parsed <= MAX_WORKSPACE_ID ? parsed : null
}

function parsePage(value: string | null): number {
  if (value === null || value.trim() === '') return 1
  const parsed = Number(value)
  return Number.isInteger(parsed) && parsed >= 1 ? parsed : 1
}

export const isMemoryKind = (value: string | null | undefined): value is MemoryKind =>
  includes(MEMORY_KINDS, value ?? null)

export function parsePageSize(value: string | null): number {
  const parsed = Number(value)
  return (MEMORY_PAGE_SIZE_OPTIONS as readonly number[]).includes(parsed)
    ? parsed
    : DEFAULT_MEMORY_PAGE_SIZE
}

/**
 * 从 URL 读筛选状态
 *
 * 所有枚举都逐项核对，数字逐项校验；任何一项不合法就回落到默认值，
 * 而不是把非法值原样交给后端换一个 400。
 */
export function filtersFromSearchParams(searchParams: URLSearchParams): MemoryFilterState {
  const status = searchParams.get('status')
  const partition = searchParams.get('partition')
  const domain = searchParams.get('domain')
  const cognitive = searchParams.get('cognitive')
  const knowledge = searchParams.get('knowledge')
  const sensitive = searchParams.get('sensitive')
  const origin = searchParams.get('origin')
  const sort = searchParams.get('sort')
  const order = searchParams.get('order')

  return {
    search: (searchParams.get('search') ?? '').slice(0, MEMORY_SEARCH_MAX_LENGTH),
    status:
      includes(MEMORY_STATUS_FILTERS, status) || includes(SIMPLE_STATUS_FILTERS, status)
        ? status
        : 'active',
    chatKey: searchParams.get('chat') ?? '',
    presetId: parsePresetId(searchParams.get('preset')),
    partition: includes(PARTITIONS, partition) ? partition : 'all',
    workspaceId: parseWorkspaceId(searchParams.get('workspace')),
    domain: includes(MEMORY_DOMAINS, domain) ? domain : 'self',
    person: searchParams.get('person') ?? '',
    cognitiveType: includes(COGNITIVE_TYPES, cognitive) ? cognitive : '',
    knowledgeType: includes(KNOWLEDGE_TYPES, knowledge) ? knowledge : '',
    sensitive: includes(MEMORY_SENSITIVE_FILTERS, sensitive) ? sensitive : '',
    originKind: includes(ORIGIN_KINDS, origin) ? origin : '',
    episode: parseEpisodeFilter(searchParams.get('episode')),
    timeFrom: parseDateInput(searchParams.get('from')),
    timeTo: parseDateInput(searchParams.get('to')),
    sort: includes(SORTS, sort) ? sort : 'create_time',
    order: includes(ORDERS, order) ? order : 'desc',
    page: parsePage(searchParams.get('page')),
  }
}

/** 写回 URL；空值与默认值不写 */
export function filtersToSearchParams(filters: MemoryFilterState): URLSearchParams {
  const params = new URLSearchParams()
  const put = (key: string, value: string) => {
    if (value) params.set(key, value)
  }

  put('search', filters.search.trim().slice(0, MEMORY_SEARCH_MAX_LENGTH))
  if (filters.status !== DEFAULT_MEMORY_FILTERS.status) put('status', filters.status)
  put('chat', filters.chatKey)
  if (filters.presetId !== null) put('preset', String(filters.presetId))
  if (filters.partition !== DEFAULT_MEMORY_FILTERS.partition) put('partition', filters.partition)
  if (filters.workspaceId !== null) put('workspace', String(filters.workspaceId))
  if (filters.domain !== DEFAULT_MEMORY_FILTERS.domain) put('domain', filters.domain)
  put('person', filters.person.trim())
  put('cognitive', filters.cognitiveType)
  put('knowledge', filters.knowledgeType)
  put('sensitive', filters.sensitive)
  put('origin', filters.originKind)
  put('episode', parseEpisodeFilter(filters.episode))
  put('from', filters.timeFrom)
  put('to', filters.timeTo)
  if (filters.sort !== DEFAULT_MEMORY_FILTERS.sort) put('sort', filters.sort)
  if (filters.order !== DEFAULT_MEMORY_FILTERS.order) put('order', filters.order)
  if (filters.page !== DEFAULT_MEMORY_FILTERS.page) put('page', String(filters.page))

  return params
}

/**
 * 这个范围是不是「按工作区授权」：带了工作区、没带实例
 *
 * 这种范围下可见的行由后端按工作区归属放行，里面可能有行上实例不在当前身份名下的；
 * 租户在这种范围里批量只能删除、冻结、解冻（后端别的一律拒绝）。
 */
export const isWorkspaceAuthorizedScope = (scope: MemoryScopeParams): boolean =>
  scope.workspace_id !== undefined && !scope.instance_key

/**
 * 把宿主放在地址栏里的参数带到新的查询串上
 *
 * 三个标签写回地址栏时是整串重写的。嵌进别的页面后，宿主自己放在地址栏里的参数
 * （比如当前在看哪个内部视图）不能被一次改筛选冲掉，由宿主点名要留哪几个。
 */
export function keepSearchParams(
  next: URLSearchParams,
  current: URLSearchParams,
  keys: readonly string[] = []
): URLSearchParams {
  keys.forEach(key => {
    const value = current.get(key)
    if (value !== null) next.set(key, value)
  })
  return next
}

/**
 * 日期框的值是「本地某一天」，后端要的是时间戳
 *
 * 起始取当天本地 0 点，结束取次日本地 0 点（左闭右开），这样「今天」不会因为
 * 时区问题漏掉当天后半段的记忆。
 */
function localDayStart(value: string): string | undefined {
  const normalized = parseDateInput(value)
  if (!normalized) return undefined
  const date = new Date(`${normalized}T00:00:00`)
  return date.toISOString()
}

function localDayEnd(value: string): string | undefined {
  const normalized = parseDateInput(value)
  if (!normalized) return undefined
  const date = new Date(`${normalized}T00:00:00`)
  date.setDate(date.getDate() + 1)
  return date.toISOString()
}

/** 敏感筛选转成后端的布尔参数：不筛时不传，避免 `false` 被当成「只看非敏感」 */
function sensitiveParam(value: MemorySensitiveFilter): boolean | undefined {
  if (value === 'only') return true
  if (value === 'exclude') return false
  return undefined
}

/** 段落 / 事件的状态筛选不认 `inactive`（那是实体与关系的），带着它时回落默认 */
export function fullStatusFilter(status: MemoryFilterStatus): MemoryStatusFilter {
  return status === 'inactive' ? 'active' : status
}

/** 实体 / 关系的状态筛选只认「正常 / 失活 / 全部」，别的回落默认 */
export function simpleStatusFilter(status: MemoryFilterStatus): SimpleStatusFilter {
  return includes(SIMPLE_STATUS_FILTERS, status) ? status : 'active'
}

/** 段落列表的查询参数（不含作用域，作用域由调用方拼上） */
export function filtersToParagraphQuery(
  filters: MemoryFilterState,
  pageSize: number
): ParagraphListParams {
  return {
    partition: filters.partition,
    chat_key: filters.chatKey || undefined,
    preset_id: filters.presetId ?? undefined,
    person: filters.person.trim() || undefined,
    status: fullStatusFilter(filters.status),
    cognitive_type: filters.cognitiveType || undefined,
    knowledge_type: filters.knowledgeType || undefined,
    sensitive: sensitiveParam(filters.sensitive),
    origin_kind: filters.originKind || undefined,
    episode: parseEpisodeFilter(filters.episode) || undefined,
    time_from: localDayStart(filters.timeFrom),
    time_to: localDayEnd(filters.timeTo),
    q: filters.search.trim().slice(0, MEMORY_SEARCH_MAX_LENGTH) || undefined,
    sort: filters.sort,
    order: filters.order,
    page: filters.page,
    page_size: pageSize,
  }
}

/**
 * 分组视图（按人 / 按事件）的查询参数：与段落列表同一套筛选，不带排序与分页
 *
 * 分组本身就是「按哪一维看」，按人分组时人这一项、按事件分组时事件这一项都不该再当筛选
 * 带上——否则分出来永远只有一组。
 */
export function filtersToGroupQuery(
  filters: MemoryFilterState,
  by: 'person' | 'topic'
): Omit<ParagraphListParams, 'sort' | 'order' | 'page' | 'page_size'> {
  const {
    sort: _sort,
    order: _order,
    page: _page,
    page_size: _pageSize,
    ...rest
  } = filtersToParagraphQuery(filters, DEFAULT_MEMORY_PAGE_SIZE)
  return by === 'person' ? { ...rest, person: undefined } : { ...rest, episode: undefined }
}

/** 事件列表不认「事件时间」排序（那是段落的），带着它时回落默认，不交给后端换一个 400 */
function episodeSort(sort: MemorySort): EpisodeSort {
  return includes(EPISODE_SORTS, sort) ? sort : 'create_time'
}

/** episode 列表不接受按人 / 认知类型 / 知识类型筛选 */
export function filtersToEpisodeQuery(
  filters: MemoryFilterState,
  pageSize: number
): EpisodeListParams {
  return {
    partition: filters.partition,
    chat_key: filters.chatKey || undefined,
    preset_id: filters.presetId ?? undefined,
    status: fullStatusFilter(filters.status),
    time_from: localDayStart(filters.timeFrom),
    time_to: localDayEnd(filters.timeTo),
    q: filters.search.trim().slice(0, MEMORY_SEARCH_MAX_LENGTH) || undefined,
    sort: episodeSort(filters.sort),
    order: filters.order,
    page: filters.page,
    page_size: pageSize,
  }
}

/** 实体 / 关系列表：只有频道、人设、分区、两态状态、关键词与两种时间排序 */
export function filtersToSimpleQuery(
  filters: MemoryFilterState,
  pageSize: number
): SimpleListParams {
  return {
    partition: filters.partition,
    chat_key: filters.chatKey || undefined,
    preset_id: filters.presetId ?? undefined,
    status: simpleStatusFilter(filters.status),
    q: filters.search.trim().slice(0, MEMORY_SEARCH_MAX_LENGTH) || undefined,
    sort: includes(SIMPLE_SORTS, filters.sort) ? filters.sort : 'create_time',
    order: filters.order,
    page: filters.page,
    page_size: pageSize,
  }
}

export function filtersToQuarantineQuery(
  filters: MemoryFilterState,
  pageSize: number
): QuarantineListParams {
  return {
    partition: filters.partition,
    chat_key: filters.chatKey || undefined,
    preset_id: filters.presetId ?? undefined,
    page: filters.page,
    page_size: pageSize,
  }
}

/** 批量操作里「当前筛选的全部」那一档；键名与后端一致 */
export function filtersToParagraphSelection(
  filters: MemoryFilterState
): ParagraphFilterSelection {
  return {
    partition: filters.partition,
    chat_key: filters.chatKey || undefined,
    preset_id: filters.presetId ?? undefined,
    person: filters.person.trim() || undefined,
    status: fullStatusFilter(filters.status),
    cognitive_type: filters.cognitiveType || undefined,
    knowledge_type: filters.knowledgeType || undefined,
    sensitive: sensitiveParam(filters.sensitive),
    time_from: localDayStart(filters.timeFrom),
    time_to: localDayEnd(filters.timeTo),
    q: filters.search.trim().slice(0, MEMORY_SEARCH_MAX_LENGTH) || undefined,
    // 批量接口也认来源类型：「按筛选全选」选中的必须正是列表里看到的那一批
    origin_kind: filters.originKind || undefined,
    // 同上：从「按事件分组」点进来的列表只看那一组，全选也只能选那一组
    episode: parseEpisodeFilter(filters.episode) || undefined,
  }
}

/** 图谱的查询参数：分区、频道、人设、人、时间与列表同义；失活与否由图谱自己的开关决定 */
export function filtersToGraphQuery(
  filters: MemoryFilterState,
  includeInactive: boolean
): MemoryGraphParams {
  return {
    partition: filters.partition,
    chat_key: filters.chatKey || undefined,
    preset_id: filters.presetId ?? undefined,
    person: filters.person.trim() || undefined,
    include_inactive: includeInactive || undefined,
    time_from: localDayStart(filters.timeFrom),
    time_to: localDayEnd(filters.timeTo),
  }
}
