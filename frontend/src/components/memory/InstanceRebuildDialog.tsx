import { useMemo, useState, type ReactNode } from 'react'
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
  type InstanceRebuildEstimate,
  type InstanceRebuildScopeParams,
  type InstanceRebuildStatus,
} from '../../services/api/memory'
import { BORDER_RADIUS, CHIP_VARIANTS } from '../../theme/variants'
import MemoryNotFoundState from './MemoryNotFoundState'
import { memoryErrorMessage } from './errorMessage'
import { formatDateTime } from './format'
import {
  instanceRebuildStatusKey,
  useInstanceRebuildStatus,
} from './useInstanceRebuildStatus'

/**
 * 按实例重建聊天记忆
 *
 * 把这个实例下开着聊天记忆的频道逐个清掉当前人设（与「默认人设」）名下的记忆、按当前人设
 * 从聊天记录重新沉淀一遍，别的人设那份不动。与按频道重建同一个
 * 对话框骨架（loading / error / confirm / running / finished）：
 *
 * - 确认前：先取一次估计（多少频道会重建、会跳过、大约几次模型调用），说清后果；
 *   记忆域分区没开时（估计里的 `domain_scope_enabled`）说明原因并禁用「开始重建」；
 * - 进行中：进度每 2 秒取一次，可以请求取消；关掉对话框不影响任务继续跑；
 * - 结束：完成 / 失败 / 已取消，带同一组数字与跳过明细。
 *
 * 「同实例重复发起拿回正在跑的那个」由后端保证；另一个实例正在重建时会报错，这里照常提示。
 */

export interface InstanceRebuildDialogProps {
  open: boolean
  onClose: () => void
  instanceKey: string
  adapterKey: string
  /** 实例显示名；没有时显示 `adapter_key / instance_key` */
  instanceName?: string
}

type Phase = 'loading' | 'error' | 'confirm' | 'running' | 'finished'

const isFinished = (status: InstanceRebuildStatus) =>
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

export default function InstanceRebuildDialog({
  open,
  onClose,
  instanceKey,
  adapterKey,
  instanceName,
}: InstanceRebuildDialogProps) {
  const theme = useTheme()
  const queryClient = useQueryClient()
  const notification = useNotification()
  const { t } = useTranslation('memory')
  const { t: tCommon } = useTranslation('common')

  const params = useMemo<InstanceRebuildScopeParams>(
    () => ({ instance_key: instanceKey, adapter_key: adapterKey }),
    [instanceKey, adapterKey]
  )

  // 对话框开着时由它盯着进度（轮询、跑完时刷新列表）；关着时不取
  const statusQuery = useInstanceRebuildStatus(params, { enabled: open, watch: open })
  const status = statusQuery.data

  // 看过上一次的结果、点了「再重建一次」的是哪个实例；记实例而不是记真假，换了实例自然不作数
  const [restartFor, setRestartFor] = useState<string | null>(null)
  const instanceLabel = `${adapterKey}/${instanceKey}`

  // 手里有上一次的进度、但这次取不到时（`isError` 且有 `data`）：404 说明任务已经查不到了
  // （实例被收回），按出错处理；其余失败照旧显示旧进度，在上面标出取不到并给「重试」
  const statusLost = statusQuery.isError && isNotFoundError(statusQuery.error)
  const phase: Phase = !status || statusLost
    ? statusQuery.isError
      ? 'error'
      : 'loading'
    : status.is_running
      ? 'running'
      : isFinished(status) && restartFor !== instanceLabel
        ? 'finished'
        : 'confirm'

  // 估计只在确认前取，每次进到确认前都重新取一遍：消息条数随聊天在变，上一次的数字不能拿来确认
  const estimateQuery = useQuery<InstanceRebuildEstimate>({
    queryKey: ['memory-instance-rebuild-estimate', adapterKey, instanceKey],
    queryFn: () => memoryApi.estimateInstanceRebuild(params),
    enabled: open && phase === 'confirm',
    retry: false,
    staleTime: 0,
    gcTime: 0,
    refetchOnWindowFocus: false,
  })
  const estimate = estimateQuery.isFetching ? undefined : estimateQuery.data

  const errorText = (error: unknown, fallback: string) =>
    memoryErrorMessage(error, { notFound: t('errors.notFoundHint'), fallback })

  const startMutation = useMutation({
    mutationFn: () => memoryApi.startInstanceRebuild(params),
    onSuccess: result => {
      queryClient.setQueryData(instanceRebuildStatusKey(params), result)
      setRestartFor(null)
      // 旧记忆在发起的那一刻就逐频道开始清：列表与图谱这时就该刷新
      void queryClient.invalidateQueries({ queryKey: ['memory'] })
    },
    onError: (error: unknown) =>
      notification.error(errorText(error, t('instanceRebuild.messages.startFailed'))),
  })

  const cancelMutation = useMutation({
    mutationFn: () => memoryApi.cancelInstanceRebuild(params),
    onSuccess: result => {
      queryClient.setQueryData(instanceRebuildStatusKey(params), result)
    },
    onError: (error: unknown) =>
      notification.error(errorText(error, t('instanceRebuild.messages.cancelFailed'))),
  })

  const count = (value: number) => t('instanceRebuild.countValue', { value: value.toLocaleString() })

  const skipReasonLabel = (reason: string) =>
    t(`instanceRebuild.skipReasons.${reason}`, { defaultValue: reason })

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
              label={t('instanceRebuild.estimate.channels')}
              value={count(estimate.channels_total)}
            />
            <StatRow
              label={t('instanceRebuild.estimate.rebuildChannels')}
              value={count(estimate.channels_to_rebuild)}
            />
            <StatRow
              label={t('instanceRebuild.estimate.skipChannels')}
              value={count(estimate.channels_to_skip)}
            />
            <StatRow
              label={t('instanceRebuild.estimate.messageCount')}
              value={count(estimate.message_count)}
            />
            <StatRow
              label={t('instanceRebuild.estimate.estimatedCalls')}
              value={t('instanceRebuild.estimate.estimatedCallsValue', {
                value: estimate.estimated_calls.toLocaleString(),
              })}
            />
          </StatBlock>
        ) : (
          <CenteredSpinner />
        )}
        {/* 闸关时后端会拒绝发起：先说清原因、禁用「开始重建」，不等点了才报错 */}
        {estimate && !estimate.domain_scope_enabled && (
          <Alert severity="warning" sx={{ py: 0 }}>
            {t('instanceRebuild.domainScopeDisabled')}
          </Alert>
        )}
        <Typography variant="body2">
          {t('instanceRebuild.description', {
            channels: estimate?.channels_to_rebuild ?? 0,
            skipped: estimate?.channels_to_skip ?? 0,
          })}
        </Typography>
        <Typography variant="body2" color="warning.main">
          {t('instanceRebuild.risk')}
        </Typography>
      </Stack>
    )
  }

  const renderNumbers = (current: InstanceRebuildStatus) => (
    <StatBlock>
      <StatRow
        label={t('instanceRebuild.progress.channels')}
        value={t('instanceRebuild.progress.channelsValue', {
          done: current.channels_done.toLocaleString(),
          total: current.channels_total.toLocaleString(),
        })}
      />
      <StatRow
        label={t('instanceRebuild.progress.skipped')}
        value={count(current.channels_skipped)}
      />
      <StatRow
        label={t('instanceRebuild.progress.failed')}
        value={count(current.channels_failed)}
      />
      {current.aborted_model_unavailable && (
        <StatRow
          label={t('instanceRebuild.progress.notStarted')}
          value={count(current.channels_not_started ?? 0)}
        />
      )}
      <StatRow
        label={t('instanceRebuild.progress.processed')}
        value={count(current.messages_processed)}
      />
      <StatRow
        label={t('instanceRebuild.progress.deleted')}
        value={count(current.paragraphs_deleted)}
      />
      <StatRow
        label={t('instanceRebuild.progress.created')}
        value={count(current.paragraphs_created)}
      />
      <StatRow
        label={t('instanceRebuild.progress.startedAt')}
        value={formatDateTime(current.started_at)}
      />
      {!current.is_running && (
        <StatRow
          label={t('instanceRebuild.progress.finishedAt')}
          value={formatDateTime(current.finished_at)}
        />
      )}
    </StatBlock>
  )

  const renderRunning = (current: InstanceRebuildStatus) => {
    const percent = Math.min(100, Math.max(0, current.progress_percent || 0))
    return (
      <Stack spacing={1.5}>
        <Stack direction="row" spacing={1} alignItems="center" justifyContent="space-between">
          <Stack direction="row" spacing={1} alignItems="center" minWidth={0}>
            <Chip
              size="small"
              label={t('instanceRebuild.result.running')}
              sx={CHIP_VARIANTS.getCustomColorChip(theme.palette.warning.main, true)}
            />
            {!statusQuery.isError && <CircularProgress size={16} thickness={4} />}
            {current.current_chat_key && (
              <Typography variant="body2" color="text.secondary" noWrap>
                {t('instanceRebuild.progress.currentChannel', { chatKey: current.current_chat_key })}
              </Typography>
            )}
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
            {t('instanceRebuild.progress.cancelling')}
          </Typography>
        )}
      </Stack>
    )
  }

  const renderFinished = (current: InstanceRebuildStatus) => {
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
            label={t(`instanceRebuild.result.${current.status}`)}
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
        {/* 后端的 last_error 已经写明停在哪、剩几个频道没开始；这里只补下一步怎么做，不再重复数字 */}
        {current.aborted_model_unavailable && (
          <Typography variant="body2" color="text.secondary">
            {t('instanceRebuild.modelUnavailable')}
          </Typography>
        )}
        {/* 有频道失败但不是全部失败时整体仍算完成：最近一次失败原因用警告提示，不当成整体失败。
            必须看 channels_failed：last_error 也会带上成功频道途中的重试提示（如试调重试），
            全部频道都成功的一次重建不能因此显示警告 */}
        {current.status === 'completed' && current.channels_failed > 0 && current.last_error && (
          <Alert severity="warning" sx={{ py: 0, '& .MuiAlert-message': { minWidth: 0 } }}>
            <Box component="span" sx={{ wordBreak: 'break-word' }}>
              {current.last_error}
            </Box>
          </Alert>
        )}
        {current.skipped_detail.length > 0 && (
          <Box>
            <Typography variant="body2" color="text.secondary" sx={{ mb: 0.5 }}>
              {t('instanceRebuild.progress.skippedDetail')}
            </Typography>
            <Stack spacing={0.25}>
              {current.skipped_detail.map(item => (
                <Typography
                  key={item.chat_key}
                  variant="caption"
                  color="text.secondary"
                  noWrap
                  title={item.chat_key}
                >
                  {`${item.chat_key} · ${skipReasonLabel(item.reason)}`}
                </Typography>
              ))}
            </Stack>
          </Box>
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
            disabled={!estimate || !estimate.domain_scope_enabled || startMutation.isPending}
            onClick={() => startMutation.mutate()}
          >
            {t('instanceRebuild.start')}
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
            onClick={() => cancelMutation.mutate()}
          >
            {t('instanceRebuild.cancel')}
          </ActionButton>
          {closeButton}
        </>
      )
    }
    if (phase === 'finished') {
      return (
        <>
          {closeButton}
          <ActionButton tone="secondary" onClick={() => setRestartFor(instanceLabel)}>
            {t('instanceRebuild.restart')}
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
      TransitionProps={{ onExited: () => setRestartFor(null) }}
    >
      <DialogTitle>
        {t('instanceRebuild.title')}
        <Typography
          component="span"
          variant="body2"
          color="text.secondary"
          noWrap
          sx={{ display: 'block' }}
        >
          {instanceName || instanceLabel}
        </Typography>
      </DialogTitle>
      <DialogContent>{renderBody()}</DialogContent>
      <DialogActions>{renderActions()}</DialogActions>
    </Dialog>
  )
}
