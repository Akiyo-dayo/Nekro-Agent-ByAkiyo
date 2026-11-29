/**
 * 六个功能域的「设置」抽屉配置
 *
 * 后端的配置项按 `i18n_category` 分类；同一个分类在一页里既有常用项，也有几十项高级项。
 * 这里只声明「哪些键算常用、高级项怎么分小组」，具体取值与保存仍由 `ConfigTable` 负责。
 *
 * `title` 存的是 `domain-settings` 命名空间里的文案键，而不是显示文本：组件里统一 `t(title)`。
 * 未匹配任何小组的键会落进「其他」，与规范 §5.3 一致。
 */

import type { ConfigItem } from '../components/common/ConfigTable'

export type DomainKey = 'memory' | 'affection' | 'worldbook' | 'state' | 'promptLab' | 'presets'

export interface DomainAdvancedGroup {
  /** `domain-settings` 命名空间里的文案键 */
  title: string
  /** 匹配规则；数组形式同时用来指定组内顺序（字符串项按精确键匹配） */
  match: RegExp | Array<string | RegExp>
}

/**
 * 功能页里混排的插件配置
 *
 * 分组规则与核心配置共用 `DomainAdvancedGroup`；插件配置不按 `i18n_category` 分类，
 * 所以候选集直接取插件配置的全部可见键。
 */
export interface DomainPluginDefinition {
  /** 插件 id，如 'Akiyo_dayo.state_table' */
  pluginId: string
  common: string[]
  advancedGroups: DomainAdvancedGroup[]
}

export interface DomainSettingsDefinition {
  key: DomainKey
  /** 后端 `i18n_category` 的中文名 */
  category: string
  /** 后端 `i18n_category` 的英文名；英文界面下配置分类会显示成它 */
  categoryEn: string
  /** 页面地址（带默认标签），用于系统设置页的「前往」 */
  pagePath: string
  /** 抽屉标题文案键 */
  titleKey: string
  common: string[]
  advancedGroups: DomainAdvancedGroup[]
  /**
   * 该功能页还混排了某个内置插件的配置时填这一项
   *
   * 插件配置不在核心配置的分类体系里（后端按插件作用域单独存），所以不能交给
   * `buildDomainSections` 按 `i18n_category` 过滤；这里单独声明插件 id 与分组规则，
   * 由 `buildPluginSections` 处理。抽屉会把同标题的小组画在同一个标题下，
   * 用户不需要知道哪一项属于插件。
   */
  plugin?: DomainPluginDefinition
}

/** 角色状态内置插件的 id；抽屉与插件管理页共用，别在两处各写一遍字面量 */
export const STATE_PLUGIN_ID = 'Akiyo_dayo.state_table'

export interface DomainConfigGroup {
  title: string
  keys: string[]
}

const MEMORY_COMMON = [
  'MEMORY_ENABLE_SYSTEM',
  'MEMORY_DOMAIN_SCOPE_ENABLED',
  'MEMORY_ENABLE_FOR_CHAT',
  'MEMORY_RECALL_GROUP_TO_GROUP',
  'MEMORY_RECALL_GROUP_TO_PRIVATE',
  'MEMORY_RECALL_PRIVATE_TO_GROUP',
  'MEMORY_CONTEXT_MAX_ITEMS',
  'MEMORY_CHANNEL_SUMMARY_ENABLED',
]

const MEMORY_RETENTION_KEYS = [
  'MEMORY_EPISODIC_HALF_LIFE_SECONDS',
  'MEMORY_RELATION_HALF_LIFE_SECONDS',
  'MEMORY_SEMANTIC_HALF_LIFE_DAYS',
  'MEMORY_RETRIEVAL_REINFORCE_BOOST',
  'MEMORY_PRUNE_ENABLED',
  'MEMORY_PRUNE_INTERVAL_HOURS',
  'MEMORY_PRUNE_PARAGRAPH_THRESHOLD',
  'MEMORY_PRUNE_RELATION_THRESHOLD',
  'MEMORY_AUTO_QUARANTINE_BLOCKED_ROUNDS',
  'MEMORY_LOG_RETENTION_DAYS',
  'MEMORY_PROMPT_ROUNDS_KEEP',
  'MEMORY_PROMPT_ROUNDS_MAX_AGE_DAYS',
]

export const DOMAIN_SETTINGS: Record<DomainKey, DomainSettingsDefinition> = {
  memory: {
    key: 'memory',
    category: '记忆系统',
    categoryEn: 'Memory System',
    pagePath: '/memory/items',
    titleKey: 'title.memory',
    common: MEMORY_COMMON,
    advancedGroups: [
      { title: 'advanced.memory.retention', match: MEMORY_RETENTION_KEYS },
      {
        title: 'advanced.memory.injection',
        match: [
          /^MEMORY_CONTEXT_MAX_LENGTH$/,
          /^MEMORY_RECALL_COOLDOWN_/,
          /^MEMORY_MEMBER_ACTIVE_DAYS$/,
          /^MEMORY_CHANNEL_SUMMARY_MAX_CHARS$/,
          /^MEMORY_INSTANCE_SHARING_GROUPS$/,
        ],
      },
      {
        title: 'advanced.memory.retrieval',
        match: [/^MEMORY_RETRIEVAL_(?!REINFORCE_BOOST$)/, /^MEMORY_ENHANCED_RETRIEVAL_/],
      },
      {
        title: 'advanced.memory.consolidation',
        match: [
          /^MEMORY_CONSOLIDATION_/,
          /^MEMORY_LLM_MAX_RETRIES$/,
          /^MEMORY_SEMANTIC_/,
          /^MEMORY_EMBEDDING_/,
        ],
      },
      { title: 'advanced.memory.episode', match: [/^MEMORY_EPISODE_/] },
      {
        title: 'advanced.memory.scheduler',
        match: [
          /^MEMORY_SCHEDULER_/,
          /^MEMORY_REBUILD_LOOKBACK_DAYS$/,
          /^MEMORY_STARTUP_RECOVERY_/,
        ],
      },
    ],
  },
  affection: {
    key: 'affection',
    category: '好感度系统',
    categoryEn: 'Affection System',
    pagePath: '/affection',
    titleKey: 'title.affection',
    common: [
      'AFFECTION_ENABLE_SYSTEM',
      'AFFECTION_ENABLE_PROMPT_INJECTION',
      'AFFECTION_ENABLE_REPLY_GATE',
      'AFFECTION_MILESTONE_ENABLED',
      'AFFECTION_MODEL_GROUP',
    ],
    advancedGroups: [
      {
        title: 'advanced.affection.prompt',
        match: [
          /^AFFECTION_PROMPT_MAX_USERS$/,
          /^AFFECTION_UPDATE_MIN_INTERVAL_SECONDS$/,
          /^AFFECTION_CACHE_TTL_SECONDS$/,
          /^AFFECTION_ABSENCE_HINT_DAYS$/,
        ],
      },
      {
        title: 'advanced.affection.budget',
        match: [
          /^AFFECTION_MAX_DELTA_PER_ROUND$/,
          /^AFFECTION_DAILY_/,
          /^AFFECTION_WEEKLY_/,
          /^AFFECTION_ENABLE_DIMINISHING_RETURNS$/,
        ],
      },
      { title: 'advanced.affection.milestone', match: [/^AFFECTION_MILESTONE_/] },
    ],
  },
  worldbook: {
    key: 'worldbook',
    category: '世界书',
    categoryEn: 'Worldbook',
    pagePath: '/worldbook/books',
    titleKey: 'title.worldbook',
    common: [
      'WORLDBOOK_ENABLED',
      'WORLDBOOK_VECTOR_ENABLED',
      'WORLDBOOK_BUDGET_PERCENT',
      'WORLDBOOK_BUDGET_CAP_TOKENS',
      'WORLDBOOK_AUTO_QUARANTINE_BLOCKED_ROUNDS',
    ],
    advancedGroups: [
      { title: 'advanced.worldbook.lookup', match: [/^WORLDBOOK_LOOKUP_/] },
      {
        title: 'advanced.worldbook.maintenance',
        match: [/^WORLDBOOK_MAX_ENTRIES_PER_ROUND$/],
      },
    ],
  },
  state: {
    key: 'state',
    category: '角色状态',
    categoryEn: 'Character State',
    pagePath: '/state/channels',
    titleKey: 'title.state',
    common: ['STATE_IMAGE_SEND_MODE', 'STATE_IMAGE_EVERY_N', 'STATE_COMPAT_PARSE'],
    advancedGroups: [
      // 核心配置在这一组没有键，但抽屉按核心分组的顺序拼出插件分组，
      // 这里留一个空组占住「更新调用」的位置，插件那几项才会排在「状态块」之前。
      { title: 'advanced.state.update', match: [] },
      {
        title: 'advanced.state.block',
        match: [/^STATE_PROMPT_MAX_TOKENS$/, /^STATE_PRESENT_WINDOW_MINUTES$/],
      },
      { title: 'advanced.state.image', match: [/^STATE_IMAGE_MIN_N$/] },
    ],
    plugin: {
      pluginId: STATE_PLUGIN_ID,
      common: [
        'UPDATE_MODEL_GROUP',
        'GROUP_UPDATE_EVERY_N',
        'PERSON_SCOPE',
        'INLINE_UPDATE_ENABLED',
      ],
      advancedGroups: [
        {
          title: 'advanced.state.update',
          match: [
            'UPDATE_CONTEXT_MESSAGES',
            'UPDATE_MAX_OUTPUT_TOKENS',
            'MAX_OPS_PER_UPDATE',
            'FAILURE_PAUSE_AFTER',
          ],
        },
        {
          title: 'advanced.state.block',
          match: ['STATE_POSITION', 'STATE_DEPTH'],
        },
        {
          title: 'advanced.state.command',
          match: ['COMMAND_TEXT_COOLDOWN_SECONDS', 'COMMAND_IMAGE_COOLDOWN_SECONDS'],
        },
        {
          title: 'advanced.state.data',
          match: ['SNAPSHOT_KEEP', 'RESET_ON_CHANNEL_RESET', 'PRIVATE_WORDS'],
        },
        {
          title: 'advanced.state.slots',
          match: ['UPDATE_PRELUDE', 'UPDATE_PREFILL'],
        },
      ],
    },
  },
  promptLab: {
    key: 'promptLab',
    category: '高级提示词槽位',
    categoryEn: 'Advanced Prompt Slots',
    pagePath: '/prompt-lab/preview',
    titleKey: 'title.promptLab',
    common: ['PROMPT_ADVANCED_SLOTS_ENABLED', 'PROMPT_RP_PRESET_ID'],
    advancedGroups: [
      {
        title: 'advanced.promptLab.slots',
        match: [/^PROMPT_POST_HISTORY$/, /^PROMPT_AUXILIARY$/, /^PROMPT_PREFILL$/],
      },
    ],
  },
  presets: {
    key: 'presets',
    category: '酒馆兼容',
    categoryEn: 'Tavern Compatibility',
    pagePath: '/presets',
    titleKey: 'title.presets',
    common: ['TAVERN_COMPAT_ENABLED'],
    advancedGroups: [
      {
        title: 'advanced.presets.runtime',
        match: [/^TAVERN_CARD_TEMPLATE$/, /^TAVERN_TRIAL_DAILY_LIMIT$/],
      },
    ],
  },
}

export const DOMAIN_SETTINGS_LIST = Object.values(DOMAIN_SETTINGS)

export const getDomainSettings = (domain: DomainKey): DomainSettingsDefinition =>
  DOMAIN_SETTINGS[domain]

/** 按域名找定义；系统设置页跳转卡用 */
export const findDomainByCategory = (category: string): DomainSettingsDefinition | undefined =>
  DOMAIN_SETTINGS_LIST.find(
    item => item.category === category || item.categoryEn === category
  )

const categoryOf = (item: ConfigItem): string => {
  const dict = item.i18n_category
  if (dict && typeof dict === 'object') {
    return dict['zh-CN'] || item.category || ''
  }
  return typeof dict === 'string' ? dict : item.category || ''
}

const matchesGroup = (group: DomainAdvancedGroup, key: string): boolean =>
  Array.isArray(group.match)
    ? group.match.some(rule => (typeof rule === 'string' ? rule === key : rule.test(key)))
    : group.match.test(key)

/**
 * 把一组候选配置项按「常用 / 高级小组」拆开
 *
 * 核心配置与插件配置的候选集来源不同（前者按分类过滤，后者取插件的全部可见键），
 * 但拆法完全一样：数组里的字符串项同时决定组内顺序，没被任何小组认领的落进「其他」。
 * 抽成内部函数是为了让两条路径不会各写一遍后慢慢分叉。
 */
const splitSections = (
  items: ConfigItem[],
  rule: Pick<DomainSettingsDefinition, 'common' | 'advancedGroups'>
): { commonKeys: string[]; advancedGroups: DomainConfigGroup[] } => {
  const allKeys = new Set(items.map(item => item.key))
  const commonKeys = rule.common.filter(key => allKeys.has(key))
  const commonSet = new Set(commonKeys)
  const candidates = items.filter(
    item => !commonSet.has(item.key) && !item.key.startsWith('enable_')
  )
  const remaining = new Set(candidates.map(item => item.key))
  const advancedGroups: DomainConfigGroup[] = []

  rule.advancedGroups.forEach(group => {
    const matched = candidates.filter(
      item => remaining.has(item.key) && matchesGroup(group, item.key)
    )
    if (Array.isArray(group.match)) {
      const explicitOrder = group.match.filter((rule): rule is string => typeof rule === 'string')
      matched.sort(
        (a, b) => explicitOrder.indexOf(a.key) - explicitOrder.indexOf(b.key)
      )
    }
    if (matched.length === 0) {
      return
    }
    matched.forEach(item => remaining.delete(item.key))
    advancedGroups.push({ title: group.title, keys: matched.map(item => item.key) })
  })

  if (remaining.size > 0) {
    advancedGroups.push({
      title: 'advanced.other',
      keys: candidates.filter(item => remaining.has(item.key)).map(item => item.key),
    })
  }

  return { commonKeys, advancedGroups }
}

/**
 * 把某域名下的配置键拆成常用项与高级小组
 *
 * `configs` 应是接口返回的完整列表（实例层会额外带 `enable_X` 开关）。`enable_X` 不参与
 * 分组，它只用来让 `ConfigTable` 算出覆盖开关的状态。
 */
export function buildDomainSections(
  definition: DomainSettingsDefinition,
  configs: ConfigItem[]
): { commonKeys: string[]; advancedGroups: DomainConfigGroup[] } {
  const domainItems = configs.filter(
    item =>
      !item.is_hidden &&
      (categoryOf(item) === definition.category || categoryOf(item) === definition.categoryEn)
  )
  return splitSections(domainItems, definition)
}

/**
 * 把插件配置拆成常用项与高级小组
 *
 * 插件配置没有核心配置那套 `i18n_category`，所以候选集就是插件的全部可见键；
 * 其余规则（数组字符串项决定顺序、未匹配的进「其他」）与 `buildDomainSections` 相同。
 */
export function buildPluginSections(
  plugin: DomainPluginDefinition,
  configs: ConfigItem[]
): { commonKeys: string[]; advancedGroups: DomainConfigGroup[] } {
  const pluginItems = configs.filter(item => !item.is_hidden && !item.key.startsWith('enable_'))
  return splitSections(pluginItems, plugin)
}
