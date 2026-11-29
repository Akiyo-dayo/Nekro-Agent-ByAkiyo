import axios from './axios'

export interface ConfigItem {
  key: string
  value: string | number | boolean | Array<string | number | boolean>
  title: string
  description?: string
  placeholder?: string
  type: string
  element_type?: string // 列表元素类型
  enum?: string[]
  is_secret?: boolean
  is_textarea?: boolean
  ref_model_groups?: boolean
  /** 从已导入的角色扮演预设里选一个；值是预设 ID，0 表示不使用 */
  ref_rp_presets?: boolean
  is_hidden?: boolean
  required?: boolean // 添加必填属性
  model_type?: string
  minimum?: number // 字段的 ge
  maximum?: number // 字段的 le
  /** 这个整数项用滑块编辑 */
  slider?: boolean
  /** 0 表示「不设上限」 */
  zero_means_unlimited?: boolean
  /**
   * 从关切到开时先弹的确认文案
   *
   * 后端 `ExtraField.enable_confirm` 原样透传，键是 `zh-CN` / `en-US`。缺这个键表示
   * 这个开关不需要确认；空对象也不弹，避免拿一个空对话框挡住保存。
   */
  enable_confirm?: Record<string, string> | null
}

export interface BatchUpdateConfigRequest {
  configs: Record<string, string>
}

export interface ModelGroupConfig {
  CHAT_MODEL: string
  CHAT_PROXY: string
  BASE_URL: string
  API_KEY: string
  MODEL_TYPE?: string
  TEMPERATURE?: number | null
  TOP_P?: number | null
  TOP_K?: number | null
  PRESENCE_PENALTY?: number | null
  FREQUENCY_PENALTY?: number | null
  EXTRA_BODY?: string | null
  ENABLE_VISION?: boolean
  ENABLE_COT?: boolean
  /** 预填方式；后端默认 off */
  PREFILL_MODE?: 'off' | 'assistant' | 'deepseek'
  /** 聊天接口格式；后端默认 openai（OpenAI 兼容），gemini / anthropic 走各自的原生接口 */
  API_FORMAT?: 'openai' | 'gemini' | 'anthropic'
  /** 模型上下文窗口（token）；0 = 未填 */
  CONTEXT_LENGTH?: number
  /** 分词系数（相对 o200k_base）；0 = 按模型名自动取 */
  TOKEN_COUNT_FACTOR?: number
}

export interface ModelTypeOption {
  value: string
  label: string
  description?: string
  color?: string
  icon?: string
}

/** 本分支的三个版本号：分支版本（界面展示）、插件兼容版本（市场兼容判定）、所基于的上游版本 */
export interface VersionInfo {
  fork_version: string
  compat_version: string
  upstream_base_version: string
}

export const configApi = {
  /** 插件兼容版本，插件市场按它判断 minNaVersion / maxNaVersion；界面展示产品版本请用 getVersionInfo */
  getVersion: async () => {
    const response = await axios.get<string>('/config/version')
    return response.data
  },
  getVersionInfo: async () => {
    const response = await axios.get<VersionInfo>('/config/version-info')
    return response.data
  },
}
