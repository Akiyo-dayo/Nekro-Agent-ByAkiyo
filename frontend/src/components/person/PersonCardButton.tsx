/**
 * 人物卡入口
 *
 * 好感图、记忆图、记忆分组、世界书图、状态页五处原来各写一份「什么时候能打开人物卡」：
 * 页面作用域里没有实例就整颗按钮不渲染。于是顶栏一进全局视图，五处入口一起消失 ——
 * 人在眼前，卡打不开。这里把那份判断收成一处：
 *
 * - 页面作用域本身有实例 → 就用它（与改造前完全一致）；
 * - 全局视图下这个人恰好只在一个实例里出现 → 用那一个；
 * - 出现在多个实例里 → 先让人选一个（每个人出现的位置都在节点 / 行上，后端已经给了）；
 * - 只在实例组里出现、没有具体实例 → 按钮留着但禁用，说清楚为什么；
 * - 只在没有实例段的会话里出现（网页测试会话等）→ 同样禁用，提示「这类用户没有人物卡」。
 *
 * 实例是人物卡里其他几段（好感、记忆、个人备注）的取数前提，所以必须先定下来再开抽屉。
 */

import { useState, type MouseEvent } from 'react'
import { Menu, MenuItem } from '@mui/material'
import PersonOutlineIcon from '@mui/icons-material/PersonOutline'
import { useTranslation } from 'react-i18next'
import ActionButton from '../common/ActionButton'
import IconActionButton from '../common/IconActionButton'
import { SimpleTooltip } from '../common/ThemedTooltip'
import { useInstanceScope } from '../../hooks/useInstanceScope'
import PersonCardDrawer from './PersonCardDrawer'

export interface PersonCardButtonProps {
  account: string
  /** 当前页面的作用域；全局视图时两者为空 */
  scopeAdapterKey?: string | null
  scopeInstanceKey?: string | null
  /** 这一行 / 这个节点上带的实例清单（后端 `instances`） */
  instances?: Array<{ adapter_key: string; instance_key: string }>
  /**
   * 这个人出现过的、没有实例段的适配器（如网页聊天；后端 `instanceless_adapters`）。
   * 只用来说清楚按钮为什么不可用：这类会话没有实例可选，不是「先去顶栏选一个」能解决的
   */
  instancelessAdapters?: string[]
  /** 'button'（带图标和文字的 ghost 按钮）或 'icon'（IconActionButton），沿用原入口的样子 */
  variant: 'button' | 'icon'
  /** 入口在可点击的整行 / 整块里时，别让点击冒泡成「打开这一行」 */
  stopPropagation?: boolean
}

interface InstanceChoice {
  adapterKey: string
  instanceKey: string
}

/** 后端已经在源头上过滤过空标识，这里再去一次重：坏数据不该变出一个打不开的菜单项 */
function usableChoices(
  instances: PersonCardButtonProps['instances']
): Array<{ adapter_key: string; instance_key: string }> {
  const seen = new Set<string>()
  const result: Array<{ adapter_key: string; instance_key: string }> = []
  for (const item of instances ?? []) {
    const adapterKey = item.adapter_key.trim()
    const instanceKey = item.instance_key.trim()
    if (!adapterKey || !instanceKey) continue
    const key = `${adapterKey}\u0000${instanceKey}`
    if (seen.has(key)) continue
    seen.add(key)
    result.push({ adapter_key: adapterKey, instance_key: instanceKey })
  }
  return result
}

export default function PersonCardButton({
  account,
  scopeAdapterKey,
  scopeInstanceKey,
  instances,
  instancelessAdapters,
  variant,
  stopPropagation = false,
}: PersonCardButtonProps) {
  const { t } = useTranslation('person')
  const { instances: knownInstances } = useInstanceScope()
  const [menuAnchor, setMenuAnchor] = useState<HTMLElement | null>(null)
  const [card, setCard] = useState<InstanceChoice | null>(null)

  const scopeAdapter = scopeAdapterKey?.trim() ?? ''
  const scopeInstance = scopeInstanceKey?.trim() ?? ''
  const hasScope = Boolean(scopeAdapter && scopeInstance)
  const choices = usableChoices(instances)
  // 只在全局视图下需要从清单里挑；页面作用域已有实例时清单是多余的
  const fallback = hasScope ? null : choices.length === 1 ? choices[0] : null
  const direct: InstanceChoice | null = hasScope
    ? { adapterKey: scopeAdapter, instanceKey: scopeInstance }
    : fallback
      ? { adapterKey: fallback.adapter_key, instanceKey: fallback.instance_key }
      : null
  const needsChoice = !hasScope && choices.length > 1
  const missingInstance = !hasScope && choices.length === 0
  const disabled = !account || missingInstance

  const displayNameOf = (instanceKey: string): string => {
    const known = knownInstances.find(instance => instance.instance_key === instanceKey)
    return known?.display_name?.trim() || instanceKey
  }

  const openCard = (choice: InstanceChoice) => {
    setMenuAnchor(null)
    setCard(choice)
  }

  const handleClick = (event: MouseEvent<HTMLElement>) => {
    if (stopPropagation) event.stopPropagation()
    if (!account || missingInstance) return
    if (direct) {
      openCard(direct)
      return
    }
    if (needsChoice) setMenuAnchor(event.currentTarget)
  }

  const handleMouseDown = (event: MouseEvent<HTMLElement>) => {
    if (stopPropagation) event.stopPropagation()
  }

  const stopBubble = (event: MouseEvent<HTMLElement>) => {
    event.stopPropagation()
  }

  // 只在「全局视图 + 没有具体实例」时解释被禁用的原因；其余时候沿用入口原来的文案。
  // 人物卡的好感、记忆、备注、状态档案都按实例取数，而后端把空实例当成「全局视图」，
  // 网页聊天这类没有实例段的会话因此打不开人物卡，只能如实说明，不能让人去顶栏找一个选不到的实例
  const fromInstancelessSession = (instancelessAdapters ?? []).some(adapterKey => adapterKey.trim())
  const tooltip = missingInstance
    ? fromInstancelessSession
      ? t('noInstanceInstanceless')
      : t('noInstance')
    : variant === 'icon'
      ? t('entry')
      : null

  const control =
    variant === 'icon' ? (
      <IconActionButton
        size="small"
        aria-label={tooltip ?? t('entry')}
        disabled={disabled}
        onClick={handleClick}
        onMouseDown={handleMouseDown}
      >
        <PersonOutlineIcon fontSize="small" />
      </IconActionButton>
    ) : (
      <ActionButton
        tone="ghost"
        size="small"
        startIcon={<PersonOutlineIcon />}
        disabled={disabled}
        onClick={handleClick}
        onMouseDown={handleMouseDown}
      >
        {t('open')}
      </ActionButton>
    )

  return (
    <>
      {/* 禁用的按钮不派发鼠标事件，包一层 span 才能让提示照常出现 */}
      {disabled || tooltip ? (
        <SimpleTooltip title={tooltip ?? t('entry')}>
          <span style={{ display: 'inline-flex' }}>{control}</span>
        </SimpleTooltip>
      ) : (
        control
      )}

      {/*
        菜单和抽屉虽然经 Portal 渲染到 body，React 合成事件仍沿组件树冒泡：
        不拦的话，点遮罩、复制账号、选实例都会冒到入口所在的整行 / 组头上，
        顺手打开档案详情或把分组收起 / 展开。这层不论 stopPropagation 与否都拦，
        抽屉和菜单里的点击本来就不该影响宿主；display: contents 不参与布局。
      */}
      <span
        style={{ display: 'contents' }}
        onClick={stopBubble}
        onMouseDown={stopBubble}
      >
        <Menu
          anchorEl={menuAnchor}
          open={menuAnchor !== null}
          onClose={() => setMenuAnchor(null)}
          anchorOrigin={{ vertical: 'bottom', horizontal: 'left' }}
        >
          {choices.map(choice => (
            <MenuItem
              key={`${choice.adapter_key}\u0000${choice.instance_key}`}
              onClick={() =>
                openCard({ adapterKey: choice.adapter_key, instanceKey: choice.instance_key })
              }
            >
              {displayNameOf(choice.instance_key)}
            </MenuItem>
          ))}
        </Menu>

        {card !== null && (
          <PersonCardDrawer
            open
            onClose={() => setCard(null)}
            adapterKey={card.adapterKey}
            instanceKey={card.instanceKey}
            account={account}
          />
        )}
      </span>
    </>
  )
}