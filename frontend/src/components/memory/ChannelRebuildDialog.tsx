import { useState, type ReactNode } from 'react'
import {
  Alert,
  Box,
  Chip,
  CircularProgress,
  Dialog,
  DialogActions,
  DialogContent,
  DialogTitle,
  LinearProgress,
  Stack,
  Typography,
} from '@mui/material'
import { alpha, useTheme } from '@mui/material/styles'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { useTranslation } from 'react-i18next'
import ActionButton from '../common/ActionButton'
import QueryErrorState from '../common/QueryErrorState'
import { useNotification } from '../../hooks/useNotification'
import { isNotFoundError } from '../../services/api/axios'
import {
  memoryApi,
  type ChannelRebuildEstimate,
  type ChannelRebuildStatus,
} from '../../services/api/memory'
import { BORDER_RADIUS, CHIP_VARIANTS } from '../../theme/variants'
import MemoryNotFoundState from './MemoryNotFoundState'
import { memoryErrorMessage } from './errorMessage'
import { formatDateTime } from './format'
import { channelRebuildStatusKey, useChannelRebuildStatus } from './useChannelRebuildStatus'

/**
 * 重建一个频道的记忆
 *
 * 把这个频道在当前人设（与「默认人设」）名下沉淀的记忆清掉，再从聊天记录按当前人设重新沉淀
 * 一遍；别的人设那份不动。同一个对话框里三种状态：
 *
 * - 确认前：先取一次预估（回放多少消息、大约几次模型调用），说清后果，确认后发起；
 *   域分区没开或这个频道的聊天记忆没开时后端会拒，这里先说清原因并禁用「开始重建」；
 * - 进行中：进度每 2 秒取一次，可以请求取消；关掉对话框不影响任务继续跑；
 * - 结束：完成 / 失败 / 已取消，带同一组数字；完成但有批次被沉淀跳过时给警告；
 *   「再重建一次」回到确认前并重新取预估。
 *
 * 任务从运行变成结束的那一刻，列表、图谱与统计的刷新由 `useChannelRebuildStatus` 负责。
 */

export interface ChannelRebuildDialogProps {
  open: boolean
  onClose: () => void
  chatKey: string
  /** 频道名；没有时显示 `chatKey` */
  channelName?: string
}

type Phase = 'loading' | 'error' | 'confirm' | 'running' | 'finished'

const isFinished = (status: ChannelRebuildStatus) =>
  status.status === 'completed' || status.status === 'failed' || status.status === 'cancelled'

function StatRow({ label, value }: { label: string; value: ReactNode }) {
  return (
    <Stack direction="row" spacing={2} justifyContent="space-between" alignItems="baseline">
      <Typography variant="body2" color="text.secondary">
        {label}
      </Typography>
      <Typography variant="body2" sx={{ fontVariantNumeric: 'tabular-nums', textAlign: 'right' }}>
        {value}
      </Typography>
    </Stack>
  )
}

/** 几行「名称 — 数值」放在同一块轻底上，与上下的说明文字分开 */
function StatBlock({ children }: { children: ReactNode }) {
  const theme = useTheme()
  return (
    <Stack
      spacing={0.75}
      sx={{
        px: 1.5,
        py: 1.25,
        borderRadius: BORDER_RADIUS.DEFAULT,
        backgroundColor: alpha(theme.palette.text.primary, 0.04),
      }}
    >
      {children}
    </Stack>
  )
}

function CenteredSpinner() {
  return (
    <Box sx={{ display: 'flex', justifyContent: 'center', py: 3 }}>
      <CircularProgress size={24} />
    </Box>
  )
}

export default function ChannelRebuildDialog({
  open,
  onClose,
  chatKey,
  channelName,
}: ChannelRebuildDialogProps) {
  const theme = useTheme()
  const queryClient = useQueryClient()
  const notification = useNotification()
  const { t } = useTranslation('memory')
  const { t: tCommon } = useTranslation('common')

  // 对话框开着时由它盯着进度（轮询、跑完时刷新列表）；关着时不取
  const statusQuery = useChannelRebuildStatus(chatKey, { enabled: open, watch: open })
  const status = statusQuery.data

  // 看过上一次的结果、点了「再重建一次」的是哪个频道；记频道而不是记真假，换了频道自然不作数
  const [restartFor, setRestartFor] = useState<string | null>(null)

  // 手里有上一次的进度、但这次取不到时（`isError` 且有 `data`）：404 说明任务已经查不到了
  // （频道被删、实例被收回），按出错处理；其余失败照旧显示旧进度，在上面标出取不到并给「重试」
  const statusLost = statusQuery.isError && isNotFoundError(statusQuery.error)
  const phase: Phase = !status || statusLost
    ? statusQuery.isError
      ? 'error'
      : 'loading'
    : status.is_running
      ? 'running'
      : isFinished(status) && restartFor !== chatKey
        ? 'finished'
        : 'confirm'

  // 预估只在确认前取，每次进到确认前都重新取一遍：消息条数随聊天在变，上一次的数字不能拿来确认
  const estimateQuery = useQuery<ChannelRebuildEstimate>({
    queryKey: ['memory-channel-rebuild-estimate', chatKey],
    queryFn: () => memoryApi.estimateChannelRebuild(chatKey),
    enabled: open && phase === 'confirm',
    retry: false,
    staleTime: 0,
    gcTime: 0,
    refetchOnWindowFocus: false,
  })
  const estimate = estimateQuery.isFetching ? undefined : estimateQuery.data
  // 老后端没有 `chat_memory_enabled`（undefined）时按开着处理，交给后端判
  const chatMemoryOff = estimate?.chat_memory_enabled === false
  const canStart = Boolean(estimate) && Boolean(estimate?.domain_scope_enabled) && !chatMemoryOff

  const skipReasonLabel = (reason: string | null | undefined) =>
    reason
      ? t(`channelRebuild.skipReasons.${reason}`, { defaultValue: reason })
      : t('channelMemory.reasons.unknown')

  const errorText = (error: unknown, fallback: string) =>
    memoryErrorMessage(error, { notFound: t('errors.notFoundHint'), fallback })

  // 发起与取消都直接拿回最新进度，写进共用的那份状态，页头按钮与这里一起变
  const startMutation = useMutation({
    mutationFn: (key: string) => memoryApi.startChannelRebuild(key),
    onSuccess: (result, key) => {
      queryClient.setQueryData(channelRebuildStatusKey(key), result)
      setRestartFor(null)
      // 旧记忆在发起的那一刻就清掉了：列表与图谱这时就该刷新，不然还摆着已经不存在的段落
      void queryClient.invalidateQueries({ queryKey: ['memory'] })
    },
    onError: (error: unknown) =>
      notification.error(errorText(error, t('channelRebuild.messages.startFailed'))),
  })

  const cancelMutation = useMutation({
    mutationFn: (key: string) => memoryApi.cancelChannelRebuild(key),
    onSuccess: (result, key) => {
      queryClient.setQueryData(channelRebuildStatusKey(key), result)
    },
    onError: (error: unknown) =>
      notification.error(errorText(error, t('channelRebuild.messages.cancelFailed'))),
  })

  const count = (value: number) => t('channelRebuild.countValue', { value: value.toLocaleString() })

  const renderQueryError = (error: unknown, onRetry: () => void) =>
    isNotFoundError(error) ? (
      <MemoryNotFoundState compact />
    ) : (
      <QueryErrorState error={error} onRetry={onRetry} compact />
    )

  const renderConfirm = () => {
    if (estimateQuery.isError && !estimateQuery.isFetching) {
      return renderQueryError(estimateQuery.error, () => void estimateQuery.refetch())
    }
    return (
      <Stack spacing={1.5}>
        {estimate ? (
          <StatBlock>
            <StatRow
              label={t('channelRebuild.estimate.messageCount')}
              value={count(estimate.message_count)}
            />
            <StatRow
              label={t('channelRebuild.estimate.estimatedCalls')}
              value={t('channelRebuild.estimate.estimatedCallsValue', {
                value: estimate.estimated_calls.toLocaleString(),
              })}
            />
            <StatRow
              label={t('channelRebuild.estimate.cutoff')}
              value={
                estimate.cutoff
                  ? formatDateTime(estimate.cutoff)
                  : t('channelRebuild.estimate.cutoffUnlimited')
              }
            />
          </StatBlock>
        ) : (
          <CenteredSpinner />
        )}
        {estimate && estimate.message_count === 0 && (
          <Typography variant="body2" color="text.secondary">
            {t('channelRebuild.estimate.empty')}
          </Typography>
        )}
        {estimate && !estimate.domain_scope_enabled && (
          <Alert severity="warning" sx={{ py: 0 }}>
            {t('channelRebuild.domainScopeDisabled')}
          </Alert>
        )}
        {/* 聊天记忆关着时后端会拒（重建只删不写）：先说清原因、禁用「开始重建」，不等点了才报错 */}
        {estimate && estimate.domain_scope_enabled && chatMemoryOff && (
          <Alert severity="warning" sx={{ py: 0 }}>
            {t('channelRebuild.chatMemoryDisabled')}
          </Alert>
        )}
        <Typography variant="body2">{t('channelRebuild.description')}</Typography>
        <Typography variant="body2" color="warning.main">
          {t('channelRebuild.risk')}
        </Typography>
      </Stack>
    )
  }

  const renderNumbers = (current: ChannelRebuildStatus) => (
    <StatBlock>
      <StatRow
        label={t('channelRebuild.progress.replayed')}
        value={t('channelRebuild.progress.replayedValue', {
          done: current.messages_processed.toLocaleString(),
          total: current.message_count_total.toLocaleString(),
        })}
      />
      <StatRow
        label={t('channelRebuild.progress.deleted')}
        value={count(current.paragraphs_deleted)}
      />
      <StatRow
        label={t('channelRebuild.progress.created')}
        value={count(current.paragraphs_created)}
      />
      {(current.skipped_batches ?? 0) > 0 && (
        <StatRow
          label={t('channelRebuild.progress.skippedBatches')}
          value={t('channelRebuild.progress.skippedBatchesValue', {
            value: (current.skipped_batches ?? 0).toLocaleString(),
          })}
        />
      )}
      <StatRow
        label={t('channelRebuild.progress.startedAt')}
        value={formatDateTime(current.started_at)}
      />
      {!current.is_running && (
        <StatRow
          label={t('channelRebuild.progress.finishedAt')}
          value={formatDateTime(current.finished_at)}
        />
      )}
    </StatBlock>
  )

  const renderRunning = (current: ChannelRebuildStatus) => {
    const percent = Math.min(100, Math.max(0, current.progress_percent || 0))
    return (
      <Stack spacing={1.5}>
        <Stack direction="row" spacing={1} alignItems="center" justifyContent="space-between">
          <Stack direction="row" spacing={1} alignItems="center">
            <Chip
              size="small"
              label={t('channelRebuild.result.running')}
              sx={CHIP_VARIANTS.getCustomColorChip(theme.palette.warning.main, true)}
            />
            {!statusQuery.isError && <CircularProgress size={16} thickness={4} />}
          </Stack>
          <Typography
            variant="body2"
            color="text.secondary"
            sx={{ fontVariantNumeric: 'tabular-nums' }}
          >
            {`${Math.round(percent)}%`}
          </Typography>
        </Stack>
        <LinearProgress
          variant="determinate"
          value={percent}
          sx={{ height: 8, borderRadius: BORDER_RADIUS.PILL }}
        />
        {renderNumbers(current)}
        {current.cancel_requested && (
          <Typography variant="body2" color="warning.main">
            {t('channelRebuild.progress.cancelling')}
          </Typography>
        )}
      </Stack>
    )
  }

  const renderFinished = (current: ChannelRebuildStatus) => {
    const skippedBatches = current.skipped_batches ?? 0
    const resultColor =
      current.status === 'completed'
        ? theme.palette.success.main
        : current.status === 'failed'
          ? theme.palette.error.main
          : theme.palette.text.secondary
    return (
      <Stack spacing={1.5}>
        <Box>
          <Chip
            size="small"
            label={t(`channelRebuild.result.${current.status}`)}
            sx={CHIP_VARIANTS.getCustomColorChip(resultColor, true)}
          />
        </Box>
        {renderNumbers(current)}
        {current.status === 'failed' && current.last_error && (
          <Alert severity="error" sx={{ py: 0, '& .MuiAlert-message': { minWidth: 0 } }}>
            <Box component="span" sx={{ wordBreak: 'break-word' }}>
              {current.last_error}
            </Box>
          </Alert>
        )}
        {current.status === 'failed' && current.probe_failed && (
          <Typography variant="body2" color="text.secondary">
            {t('channelRebuild.probeFailedKept')}
          </Typography>
        )}
        {/* 部分批次被沉淀跳过仍算完成，但这几批的消息没有写出记忆：用警告提示，不当成失败 */}
        {current.status === 'completed' && (skippedBatches > 0 || current.last_error) && (
          <Alert severity="warning" sx={{ py: 0, '& .MuiAlert-message': { minWidth: 0 } }}>
            <Box component="span" sx={{ wordBreak: 'break-word' }}>
              {skippedBatches > 0
                ? t('channelRebuild.skippedWarning', {
                    count: skippedBatches,
                    reason: skipReasonLabel(current.last_skip_reason),
                  })
                : current.last_error}
            </Box>
          </Alert>
        )}
      </Stack>
    )
  }

  const renderBody = () => {
    if (phase === 'loading') return <CenteredSpinner />
    if (phase === 'error') {
      return renderQueryError(statusQuery.error, () => void statusQuery.refetch())
    }
    const body =
      phase === 'running' && status
        ? renderRunning(status)
        : phase === 'finished' && status
          ? renderFinished(status)
          : renderConfirm()
    if (!statusQuery.isError) return body
    // 进度取不到了：下面是上一次取到的数字，先把失败说清楚并给「重试」，不再假装还在跑
    return (
      <Stack spacing={1.5}>
        {renderQueryError(statusQuery.error, () => void statusQuery.refetch())}
        {body}
      </Stack>
    )
  }

  const closeButton = (
    <ActionButton tone="secondary" onClick={onClose}>
      {tCommon('actions.close')}
    </ActionButton>
  )

  const renderActions = () => {
    if (phase === 'confirm') {
      return (
        <>
          <ActionButton tone="secondary" onClick={onClose}>
            {tCommon('actions.cancel')}
          </ActionButton>
          <ActionButton
            tone="danger"
            disabled={!canStart || startMutation.isPending}
            onClick={() => startMutation.mutate(chatKey)}
          >
            {t('channelRebuild.start')}
          </ActionButton>
        </>
      )
    }
    if (phase === 'running') {
      return (
        <>
          <ActionButton
            tone="danger"
            disabled={Boolean(status?.cancel_requested) || cancelMutation.isPending}
            onClick={() => cancelMutation.mutate(chatKey)}
          >
            {t('channelRebuild.cancel')}
          </ActionButton>
          {closeButton}
        </>
      )
    }
    if (phase === 'finished') {
      return (
        <>
          {closeButton}
          <ActionButton tone="secondary" onClick={() => setRestartFor(chatKey)}>
            {t('channelRebuild.restart')}
          </ActionButton>
        </>
      )
    }
    return closeButton
  }

  return (
    <Dialog
      open={open}
      onClose={onClose}
      maxWidth="sm"
      fullWidth
      // 「再重建一次」只在这一次打开里作数；等关闭的过渡走完再清，免得内容在淡出时跳一下
      TransitionProps={{ onExited: () => setRestartFor(null) }}
    >
      <DialogTitle>
        {t('channelRebuild.title')}
        <Typography
          component="span"
          variant="body2"
          color="text.secondary"
          noWrap
          sx={{ display: 'block' }}
        >
          {channelName || chatKey}
        </Typography>
      </DialogTitle>
      <DialogContent>{renderBody()}</DialogContent>
      <DialogActions>{renderActions()}</DialogActions>
    </Dialog>
  )
}
