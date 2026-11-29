import type { ScopeOptionsResponse } from '../../services/api/memory'
import { parseInstanceKeyFromChatKey } from '../../services/api/instance-scope'

/**
 * 作用域选项里的显示名
 *
 * 摘要列表与摘要对话框都要把 `chat_key` / `preset_id` 翻成人能读的名字。选项只来自
 * `GET /memory/scope-options`：查不到时保留原始标识，而不是凭列表里的行自己拼一份 ——
 * 同一屏两处各拼一份，迟早会出现两处叫法不一样。
 */

// 控制台直发 CC 的结论专用的人设档（后端 `instance_scope.CONSOLE_ONLY_PRESET_ID`）。
// 它是负数，绝不是一个"被删掉的人设"：显示成 `#-1` 会让管理员以为数据坏了。
export const CONSOLE_ONLY_PRESET_ID = -1

export function channelNameOf(
  options: ScopeOptionsResponse | undefined,
  chatKey: string
): string {
  return (
    options?.channels.find(channel => channel.chat_key === chatKey)?.channel_name || chatKey
  )
}

/**
 * 「来源频道」下拉的选项：同名的频道后面带上实例名
 *
 * 全局视图下不同实例里常有同名群（同一批人在几个号上各有一个群），只写群名时下拉里会出现
 * 两个一模一样的项，选哪个都像蒙的。只给撞名的项加后缀，不撞名的保持原样，免得整列变长：
 * 先加实例名（取不到显示名时用实例标识）；同一实例里仍然撞名（如同名的群和私聊）再退到
 * 会话标识，保证每一项都分得开。
 */
export function channelOptionsOf(
  options: ScopeOptionsResponse | undefined
): Array<{ value: string; label: string }> {
  const channels = options?.channels ?? []
  const instanceNames = new Map<string, string>()
  for (const instance of options?.instances ?? []) {
    const name = instance.display_name?.trim()
    if (name && !instanceNames.has(instance.instance_key)) instanceNames.set(instance.instance_key, name)
  }

  const countBy = (labels: string[]) => {
    const counts = new Map<string, number>()
    for (const label of labels) counts.set(label, (counts.get(label) ?? 0) + 1)
    return counts
  }

  const baseLabels = channels.map(channel => channel.channel_name?.trim() || channel.chat_key)
  const baseCounts = countBy(baseLabels)
  const withInstance = channels.map((channel, index) => {
    const base = baseLabels[index]
    if ((baseCounts.get(base) ?? 0) < 2) return base
    const instanceKey = parseInstanceKeyFromChatKey(channel.chat_key)
    if (!instanceKey) return `${base} · ${channel.chat_key}`
    return `${base} · ${instanceNames.get(instanceKey) ?? instanceKey}`
  })
  const finalCounts = countBy(withInstance)
  return channels.map((channel, index) => ({
    value: channel.chat_key,
    label:
      (finalCounts.get(withInstance[index]) ?? 0) < 2
        ? withInstance[index]
        : `${baseLabels[index]} · ${channel.chat_key}`,
  }))
}

export function presetNameOf(
  options: ScopeOptionsResponse | undefined,
  presetId: number,
  noneLabel: string,
  consoleOnlyLabel?: string
): string {
  // 0 是「无人设档」，它没有对应的选项行
  if (presetId === 0) return noneLabel
  if (presetId === CONSOLE_ONLY_PRESET_ID && consoleOnlyLabel) return consoleOnlyLabel
  return options?.presets.find(preset => preset.preset_id === presetId)?.name || `#${presetId}`
}
