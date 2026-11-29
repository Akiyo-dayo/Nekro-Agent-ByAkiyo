import { useEffect, useMemo, useState } from 'react'
import { Box, Typography } from '@mui/material'
import { alpha, useTheme } from '@mui/material/styles'
import { useTranslation } from 'react-i18next'
import SegmentedControl from '../common/SegmentedControl'
import PromptRoundsPanel from './PromptRoundsPanel'
import SummariesPanel from './SummariesPanel'
import type { MemoryConsolidationInfo } from '../../services/api/chat-channel'
import type { MemoryScopeParams } from '../../services/api/memory'
import { formatDateTime } from './format'

/**
 * 频道详情里的「记忆」标签
 *
 * 作用域用**频道自己的**实例（频道详情响应里的 `adapter_key` / `instance_key`），而不是
 * 顶栏的实例切换器：频道属于哪个实例是确定的，用顶栏会在「平台方从一个实例的频道列表点进
 * 另一个实例的频道」时看错数据；租户也必须带实例，否则后端直接 400。
 *
 * 不从会话标识里解析实例：它的格式随适配器而定，解析错了就是拿另一个实例的作用域去查。
 * 存量的单实例频道实例段为空，这时不带实例——平台方按全量看，租户本来就看不到这类频道。
 */

interface ChannelMemoryPanelProps {
  chatKey: string
  adapterKey: string
  instanceKey: string
  /** 从记忆页旧地址跳过来时先展开哪一块：`summaries` 或 `rounds` */
  view?: 'summaries' | 'rounds'
  /** 频道 data 里的沉淀跳过 / 失败计数；父组件从频道详情接口一起拿下来，不另发请求 */
  memoryConsolidation?: MemoryConsolidationInfo | null
}

type MemoryView = 'promptRounds' | 'summaries'

function toMemoryView(view: ChannelMemoryPanelProps['view']): MemoryView {
  return view === 'summaries' ? 'summaries' : 'promptRounds'
}

export default function ChannelMemoryPanel({
  chatKey,
  adapterKey,
  instanceKey,
  view: initialView,
  memoryConsolidation,
}: ChannelMemoryPanelProps) {
  const theme = useTheme()
  const { t } = useTranslation('memory')
  const [view, setView] = useState<MemoryView>(() => toMemoryView(initialView))

  // 同一个频道详情里从另一个旧链接进来时，地址里的 view 变了要跟着切
  useEffect(() => {
    if (!initialView) return
    setView(toMemoryView(initialView))
  }, [initialView])

  const scope = useMemo<MemoryScopeParams>(
    () =>
      instanceKey
        ? { instance_key: instanceKey, adapter_key: adapterKey || undefined }
        : {},
    [instanceKey, adapterKey]
  )

  // 原因代码翻成人话；认不出的代码原样显示（后端以后多一种原因时这里不必跟着改）
  const reasonLabel = (code: string | null | undefined) =>
    code ? t(`channelMemory.reasons.${code}`, { defaultValue: code }) : ''

  const skippedBatches = memoryConsolidation?.skipped_batches ?? 0
  const failures = memoryConsolidation?.consecutive_failures ?? 0
  const hasAnything =
    Boolean(memoryConsolidation?.last_consolidated_at) || skippedBatches > 0 || failures > 0

  return (
    <Box
      sx={{
        display: 'flex',
        flexDirection: 'column',
        gap: 1.5,
        minWidth: 0,
        p: { xs: 1.5, sm: 2 },
      }}
    >
      {memoryConsolidation && hasAnything && (
        <Box
          sx={{
            flexShrink: 0,
            px: 1.5,
            py: 1,
            borderRadius: 2,
            display: 'flex',
            flexDirection: 'column',
            gap: 0.25,
            backgroundColor: alpha(
              failures > 0 ? theme.palette.warning.main : theme.palette.text.primary,
              failures > 0 ? 0.08 : 0.04
            ),
          }}
        >
          {memoryConsolidation.last_consolidated_at && (
            <Typography variant="body2" color="text.secondary">
              {t('channelMemory.lastConsolidated', {
                time: formatDateTime(memoryConsolidation.last_consolidated_at),
              })}
            </Typography>
          )}
          {skippedBatches > 0 && (
            <Typography variant="body2" color="text.secondary">
              {t('channelMemory.skipped', {
                batches: skippedBatches,
                messages: memoryConsolidation.skipped_messages,
                reason: reasonLabel(memoryConsolidation.last_skip_reason),
              })}
            </Typography>
          )}
          {failures > 0 && (
            <Typography variant="body2" color="warning.main">
              {memoryConsolidation.retry_after
                ? t('channelMemory.failuresWithRetry', {
                    count: failures,
                    reason: reasonLabel(memoryConsolidation.last_failure_reason),
                    time: formatDateTime(memoryConsolidation.retry_after),
                  })
                : t('channelMemory.failures', {
                    count: failures,
                    reason: reasonLabel(memoryConsolidation.last_failure_reason),
                  })}
            </Typography>
          )}
        </Box>
      )}
      <Box sx={{ flexShrink: 0 }}>
        <SegmentedControl
          value={view}
          options={[
            { value: 'promptRounds', label: t('tabs.promptRounds') },
            { value: 'summaries', label: t('tabs.summaries') },
          ]}
          onChange={setView}
        />
      </Box>

      {view === 'promptRounds' ? (
        <PromptRoundsPanel scope={scope} chatKey={chatKey} />
      ) : (
        <SummariesPanel scope={scope} fixedChatKey={chatKey} />
      )}
    </Box>
  )
}
