import { useEffect, useMemo, useRef, useState } from 'react'
import {
  Alert,
  Box,
  Card,
  CardContent,
  Chip,
  CircularProgress,
  Dialog,
  DialogActions,
  DialogContent,
  DialogTitle,
  ListItemText,
  Menu,
  MenuItem,
  Stack,
  Typography,
} from '@mui/material'
import { alpha, useTheme } from '@mui/material/styles'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { useTranslation } from 'react-i18next'
import { useNavigate, useSearchParams } from 'react-router-dom'
import CloseRoundedIcon from '@mui/icons-material/CloseRounded'
import MoreHorizRoundedIcon from '@mui/icons-material/MoreHorizRounded'
import RefreshRoundedIcon from '@mui/icons-material/RefreshRounded'
import ActionButton from '../common/ActionButton'
import IconActionButton from '../common/IconActionButton'
import QueryErrorState from '../common/QueryErrorState'
import SegmentedControl from '../common/SegmentedControl'
import { SimpleTooltip } from '../common/ThemedTooltip'
import { useInstanceScope } from '../../hooks/useInstanceScope'
import { useNotification } from '../../hooks/useNotification'
import GraphTab from '../../pages/memory/GraphTab'
import ItemsTab from '../../pages/memory/ItemsTab'
import QuarantineTab from '../../pages/memory/QuarantineTab'
import {
  DEFAULT_MEMORY_PAGE_TAB,
  isMemoryPageTab,
  type MemoryPageTab,
} from '../../router/routes'
import { isNotFoundError } from '../../services/api/axios'
import {
  memoryApi,
  type MemoryRebuildStatus,
  type MemoryScopeParams,
} from '../../services/api/memory'
import { type WorkspaceDetail } from '../../services/api/workspace'
import { ATLAS_COLORS } from '../../theme/themeConfig'
import { CARD_VARIANTS, CHIP_VARIANTS } from '../../theme/variants'
import {
  DEFAULT_MEMORY_FILTERS,
  MEMORY_TAB_FILTER_FIELDS,
  filtersFromSearchParams,
  filtersToSearchParams,
  type MemoryFilterState,
} from './filters'
import { formatDateTime } from './format'
import MemoryNotFoundState from './MemoryNotFoundState'
import { rebuildPollBackoff } from './rebuildPolling'

/**
 * 工作区详情里的「记忆」标签
 *
 * 不另写一套列表与图谱：直接嵌「记忆」页的图谱 / 条目 / 隔离区三个组件，范围锁在这个工作区。
 * **这里不带实例**——工作区范围由后端按工作区归属授权，与顶栏的实例切换器无关，所以切实例
 * 不会让这一页变样。
 *
 * 自上而下：记忆系统关闭时的提示条 → 工具条（内部视图切换、四个计数、刷新、「更多操作」）→
 * 重建进度卡（有任务在跑或刚失败时）→ 当前视图。
 *
 * 「更多操作」里是工作区才有的整库操作（清理低价值、清空并重新沉淀、取消重建、清空），
 * 走「记忆」页接口里按工作区做的那一组（`/memory/maintenance/*`）；做完之后让
 * `['memory']` 开头的查询一起失效，
 * 列表、图谱与计数跟着刷新。
 *
 * 内部视图存在地址栏的 `mview` 里；三个组件的筛选与分页也在地址栏，所以把 `mview`
 * 交给它们原样留着（`keepParams`）。切到工作区别的标签时地址整个换掉，这些参数不会带过去。
 */

const VIEW_PARAM = 'mview'
const KEEP_PARAMS: readonly string[] = [VIEW_PARAM]

// 嵌在这里不适用的筛选：范围已经锁在这个工作区，且不带实例（「域」是实例那一维的）。
// 「分区」也收起：工作区范围里选「域」必然为空，留着只会让人选出一张空表
const HIDDEN_FIELDS: readonly (keyof MemoryFilterState)[] = ['domain', 'workspaceId', 'partition']

const PANEL_VIEWS: readonly MemoryPageTab[] = ['graph', 'items', 'quarantine']

type ConfirmAction = 'prune' | 'reset' | 'rebuild'

type RebuildTone = 'error' | 'warning' | 'success' | 'idle'

function rebuildTone(status: MemoryRebuildStatus | undefined): RebuildTone {
  if (!status) return 'idle'
  if (status.status === 'failed' || status.status === 'stalled') return 'error'
  if (status.status === 'cancel_requested' || status.is_running) return 'warning'
  if (status.status === 'completed') return 'success'
  return 'idle'
}

function rebuildStatusKey(status: MemoryRebuildStatus | undefined): string {
  if (status?.status === 'failed') return 'failed'
  if (status?.status === 'cancel_requested') return 'cancelling'
  if (status?.status === 'stalled') return 'stalled'
  if (status?.is_running) return 'running'
  if (status?.status === 'completed') return 'completed'
  return 'idle'
}

export default function WorkspaceMemoryPanel({ workspace }: { workspace: WorkspaceDetail }) {
  const theme = useTheme()
  const { t } = useTranslation('memory')
  const { t: tCommon } = useTranslation('common')
  const navigate = useNavigate()
  const queryClient = useQueryClient()
  const notification = useNotification()
  const [searchParams, setSearchParams] = useSearchParams()
  // 不用实例，但要等身份到位：批量菜单按「是不是租户」收放，筛选项的请求也等它
  const { isScopeReady } = useInstanceScope()

  const viewParam = searchParams.get(VIEW_PARAM)
  const view: MemoryPageTab = isMemoryPageTab(viewParam) ? viewParam : DEFAULT_MEMORY_PAGE_TAB
  const scope = useMemo<MemoryScopeParams>(() => ({ workspace_id: workspace.id }), [workspace.id])
  const memorySystemDisabled = !workspace.memory_system_enabled

  const [actionsAnchor, setActionsAnchor] = useState<null | HTMLElement>(null)
  // 确认框问的是哪一件事与它开没开分开存：关上的过渡里文字不该先空掉
  const [confirmAction, setConfirmAction] = useState<ConfirmAction>('prune')
  const [confirmOpen, setConfirmOpen] = useState(false)
  const [dismissedRebuildJobId, setDismissedRebuildJobId] = useState<string | null>(null)

  const invalidateMemory = () => {
    void queryClient.invalidateQueries({ queryKey: ['memory'] })
  }

  const statsQuery = useQuery({
    queryKey: ['memory', 'stats', scope],
    queryFn: () => memoryApi.getStats(scope),
    enabled: isScopeReady,
    retry: false,
  })

  const {
    data: rebuildStatus,
    refetch: refetchRebuildStatus,
    isError: isRebuildStatusError,
    error: rebuildStatusError,
  } = useQuery<MemoryRebuildStatus>({
    queryKey: ['memory-rebuild-status', workspace.id],
    queryFn: () => memoryApi.getWorkspaceRebuildStatus(workspace.id),
    refetchInterval: query => {
      const data = query.state.data as MemoryRebuildStatus | undefined
      // 出错时退避、查不到时停：不拿一份过时的「进行中」一直轮询（见 `rebuildPollBackoff`）
      const backoff = data ? rebuildPollBackoff(query.state, 2000) : undefined
      if (backoff !== undefined) return backoff
      if (data?.is_running) return 2000
      if (data?.status === 'failed' || data?.status === 'completed') return 10000
      return false
    },
  })

  /** 列表、图谱、计数一起刷新，并重新取一次重建状态；整库操作做完与工具条的刷新按钮都走这里 */
  const afterMaintenance = () => {
    invalidateMemory()
    void refetchRebuildStatus()
  }

  // 重建是后台任务：它跑完（或中途停下）的那一刻库里的内容才定下来，这时再刷新一次
  const wasRebuildRunning = useRef(false)
  const isRebuildRunning = Boolean(rebuildStatus?.is_running)
  useEffect(() => {
    if (wasRebuildRunning.current && !isRebuildRunning) {
      void queryClient.invalidateQueries({ queryKey: ['memory'] })
    }
    wasRebuildRunning.current = isRebuildRunning
  }, [isRebuildRunning, queryClient])

  const resetMutation = useMutation({
    mutationFn: () => memoryApi.resetWorkspace(workspace.id),
    onSuccess: () => {
      notification.success(t('workspacePanel.messages.resetSuccess'))
      afterMaintenance()
    },
    onError: () => notification.error(t('workspacePanel.messages.resetFailed')),
  })

  const rebuildMutation = useMutation({
    mutationFn: () => memoryApi.rebuildWorkspace(workspace.id),
    onSuccess: result => {
      notification.success(
        result.reused
          ? t('workspacePanel.messages.rebuildReused')
          : t('workspacePanel.messages.rebuildStarted')
      )
      afterMaintenance()
    },
    onError: () => notification.error(t('workspacePanel.messages.rebuildFailed')),
  })

  const cancelRebuildMutation = useMutation({
    mutationFn: () => memoryApi.cancelWorkspaceRebuild(workspace.id),
    onSuccess: result => {
      notification.success(result.message || t('workspacePanel.messages.cancelRequested'))
      afterMaintenance()
    },
    onError: () => notification.error(t('workspacePanel.messages.cancelFailed')),
  })

  const pruneMutation = useMutation({
    mutationFn: () => memoryApi.pruneWorkspace(workspace.id),
    onSuccess: result => {
      notification.success(
        t('workspacePanel.messages.pruneSuccess', {
          paragraphs: result.paragraphs_pruned,
          relations: result.relations_pruned,
          entities: result.entities_pruned,
        })
      )
      afterMaintenance()
    },
    onError: () => notification.error(t('workspacePanel.messages.pruneFailed')),
  })

  const tone = rebuildTone(rebuildStatus)
  const toneColor =
    tone === 'error'
      ? theme.palette.error.main
      : tone === 'warning'
        ? theme.palette.warning.main
        : tone === 'success'
          ? theme.palette.success.main
          : theme.palette.text.secondary
  const shouldShowRebuildCard = Boolean(
    rebuildStatus &&
      rebuildStatus.job_id !== dismissedRebuildJobId &&
      (rebuildStatus.is_running ||
        rebuildStatus.status === 'failed' ||
        rebuildStatus.status === 'cancel_requested' ||
        rebuildStatus.status === 'stalled')
  )
  const visibleRebuildChannels = useMemo(
    () =>
      (rebuildStatus?.channels ?? [])
        .slice()
        .sort(
          (a, b) =>
            Number(a.completed) - Number(b.completed) || b.progress_ratio - a.progress_ratio
        )
        .slice(0, 4),
    [rebuildStatus]
  )
  // 旧任务的状态里没有这个字段，按 true 处理：那时确实回放了频道
  const includeChannels = rebuildStatus?.include_channels ?? true

  // 收起过的那张卡：换了任务、或同一个任务又跑起来时重新亮出来
  useEffect(() => {
    if (!rebuildStatus?.job_id) {
      setDismissedRebuildJobId(null)
      return
    }
    if (rebuildStatus.is_running && rebuildStatus.job_id === dismissedRebuildJobId) {
      setDismissedRebuildJobId(null)
      return
    }
    if (dismissedRebuildJobId && rebuildStatus.job_id !== dismissedRebuildJobId) {
      setDismissedRebuildJobId(null)
    }
  }, [dismissedRebuildJobId, rebuildStatus?.is_running, rebuildStatus?.job_id])

  /**
   * 切内部视图：只带新视图也认的筛选，其余回落默认（与「记忆」页切标签同一条规则），
   * 条目视图自己的类型、看法、每页条数、开着的那一条也不带
   */
  const handleViewChange = (nextView: MemoryPageTab) => {
    if (nextView === view) return
    const filters = filtersFromSearchParams(searchParams)
    const carried: MemoryFilterState = { ...DEFAULT_MEMORY_FILTERS, page: 1 }
    MEMORY_TAB_FILTER_FIELDS[nextView].forEach(field => {
      Object.assign(carried, { [field]: filters[field] })
    })
    const params = filtersToSearchParams(carried)
    if (nextView !== DEFAULT_MEMORY_PAGE_TAB) params.set(VIEW_PARAM, nextView)
    setSearchParams(params)
  }

  /** 图谱里「在条目里看这个人」：留在这一页，换到条目视图 */
  const showInItems = (params: URLSearchParams) => {
    const next = new URLSearchParams(params)
    next.set(VIEW_PARAM, 'items')
    setSearchParams(next)
  }

  const stats = statsQuery.data
  const statValue = (value: number | undefined) =>
    value === undefined ? '—' : value.toLocaleString()
  const statChips = [
    {
      key: 'paragraph',
      label: t('workspacePanel.stats.paragraph', { value: statValue(stats?.paragraph_count) }),
      color: ATLAS_COLORS.semantic,
    },
    {
      key: 'episode',
      label: t('workspacePanel.stats.episode', { value: statValue(stats?.episode_count) }),
      color: ATLAS_COLORS.core,
    },
    {
      key: 'entity',
      label: t('workspacePanel.stats.entity', { value: statValue(stats?.entity_count) }),
      color: ATLAS_COLORS.entity,
    },
    {
      key: 'relation',
      label: t('workspacePanel.stats.relation', { value: statValue(stats?.relation_count) }),
      color: ATLAS_COLORS.relation,
    },
  ]

  const emptyNote = t('workspacePanel.emptyNote')
  const tabProps = {
    scope,
    isScopeReady,
    hiddenFields: HIDDEN_FIELDS,
    keepParams: KEEP_PARAMS,
    emptyNote,
  }

  const closeMenu = () => setActionsAnchor(null)

  const openConfirm = (action: ConfirmAction) => {
    closeMenu()
    setConfirmAction(action)
    setConfirmOpen(true)
  }

  return (
    <Box sx={{ display: 'flex', flexDirection: 'column', gap: 1.5, flex: 1, minHeight: 0 }}>
      {memorySystemDisabled && (
        <Alert
          severity="warning"
          sx={{
            flexShrink: 0,
            alignItems: 'flex-start',
            borderRadius: 2,
            '& .MuiAlert-message': {
              minWidth: 0,
            },
          }}
          action={
            <ActionButton
              tone="secondary"
              size="small"
              onClick={() =>
                navigate(
                  `/settings/system?category=${encodeURIComponent(
                    t('workspacePanel.disabled.settingsCategory')
                  )}&search=MEMORY_ENABLE_SYSTEM`
                )
              }
              sx={{ whiteSpace: 'nowrap', minWidth: 88, alignSelf: 'center' }}
            >
              {t('workspacePanel.disabled.action')}
            </ActionButton>
          }
        >
          {t('workspacePanel.disabled.message')}
        </Alert>
      )}

      <Box
        sx={{
          display: 'flex',
          flexWrap: 'wrap',
          alignItems: 'center',
          gap: 1,
          flexShrink: 0,
        }}
      >
        <SegmentedControl
          value={view}
          options={PANEL_VIEWS.map(item => ({
            value: item,
            label: t(`workspacePanel.views.${item}`),
          }))}
          onChange={handleViewChange}
        />
        <Stack
          direction="row"
          spacing={0.75}
          flexWrap="wrap"
          useFlexGap
          sx={{
            flex: '1 1 240px',
            minWidth: 0,
            justifyContent: { xs: 'flex-start', sm: 'center' },
          }}
        >
          {statChips.map(chip => (
            <Chip
              key={chip.key}
              size="small"
              label={chip.label}
              sx={CHIP_VARIANTS.getCustomColorChip(chip.color, true)}
            />
          ))}
        </Stack>
        <Box sx={{ display: 'flex', flexShrink: 0, ml: { sm: 'auto' } }}>
          <SimpleTooltip title={tCommon('actions.refresh')}>
            <span>
              <IconActionButton aria-label={tCommon('actions.refresh')} onClick={afterMaintenance}>
                <RefreshRoundedIcon />
              </IconActionButton>
            </span>
          </SimpleTooltip>
        </Box>
        <ActionButton
          tone="secondary"
          size="small"
          startIcon={<MoreHorizRoundedIcon />}
          onClick={event => setActionsAnchor(event.currentTarget)}
          sx={{ flexShrink: 0 }}
        >
          {t('workspacePanel.moreActions')}
        </ActionButton>
      </Box>

      {shouldShowRebuildCard && !!rebuildStatus && (
        <Card
          sx={{
            ...(CARD_VARIANTS.default.styles as object),
            flexShrink: 0,
            borderColor: alpha(toneColor, 0.2),
            '&:hover': { borderColor: alpha(toneColor, 0.28) },
          }}
        >
          <CardContent sx={{ p: 1.5, '&:last-child': { pb: 1.5 } }}>
            <Stack spacing={1}>
              <Stack direction="row" spacing={1} alignItems="center" justifyContent="space-between">
                <Stack direction="row" spacing={1} alignItems="center">
                  <Chip
                    size="small"
                    label={t(`workspacePanel.rebuild.status.${rebuildStatusKey(rebuildStatus)}`)}
                    sx={CHIP_VARIANTS.getCustomColorChip(toneColor, true)}
                  />
                  {rebuildStatus.is_running && !isRebuildStatusError && (
                    <CircularProgress size={16} thickness={4} />
                  )}
                </Stack>
                <Stack direction="row" spacing={0.5} alignItems="center">
                  {includeChannels ? (
                    <Typography variant="caption" color="text.secondary">
                      {t('workspacePanel.rebuild.channels', {
                        done: rebuildStatus.completed_channels,
                        total: rebuildStatus.total_channels,
                      })}
                    </Typography>
                  ) : (
                    <Typography variant="caption" color="text.secondary">
                      {t('workspacePanel.rebuild.channelsSkipped')}
                    </Typography>
                  )}
                  {!rebuildStatus.is_running && (
                    <SimpleTooltip title={tCommon('actions.close')}>
                      <span>
                        <IconActionButton
                          size="small"
                          aria-label={tCommon('actions.close')}
                          onClick={() => setDismissedRebuildJobId(rebuildStatus.job_id ?? null)}
                          sx={{ ml: 0.25 }}
                        >
                          <CloseRoundedIcon sx={{ fontSize: 16 }} />
                        </IconActionButton>
                      </span>
                    </SimpleTooltip>
                  )}
                </Stack>
              </Stack>

              <Stack direction="row" spacing={1.5} flexWrap="wrap" useFlexGap>
                <Typography variant="caption" color="text.secondary">
                  {t('workspacePanel.rebuild.progress', {
                    percent: Math.round(rebuildStatus.overall_progress_percent || 0),
                  })}
                </Typography>
                <Typography variant="caption" color="text.secondary">
                  {t('workspacePanel.rebuild.processed', {
                    value: rebuildStatus.total_messages_processed,
                  })}
                </Typography>
                {rebuildStatus.phase && (
                  <Typography variant="caption" color="text.secondary">
                    {t('workspacePanel.rebuild.phase', { phase: rebuildStatus.phase })}
                  </Typography>
                )}
                {rebuildStatus.current_chat_key && (
                  <Typography variant="caption" color="text.secondary">
                    {t('workspacePanel.rebuild.currentChannel', {
                      chatKey: rebuildStatus.current_chat_key,
                    })}
                  </Typography>
                )}
                {rebuildStatus.cutoff && (
                  <Typography variant="caption" color="text.secondary">
                    {t('workspacePanel.rebuild.cutoff', {
                      time: formatDateTime(rebuildStatus.cutoff),
                    })}
                  </Typography>
                )}
                {rebuildStatus.started_at && (
                  <Typography variant="caption" color="text.secondary">
                    {t('workspacePanel.rebuild.startedAt', {
                      time: formatDateTime(rebuildStatus.started_at),
                    })}
                  </Typography>
                )}
              </Stack>

              {/* 进度取不到了：上面是上一次取到的数字，把失败说清楚并给「重试」 */}
              {isRebuildStatusError &&
                (isNotFoundError(rebuildStatusError) ? (
                  <MemoryNotFoundState compact />
                ) : (
                  <QueryErrorState
                    error={rebuildStatusError}
                    onRetry={() => void refetchRebuildStatus()}
                    compact
                  />
                ))}

              {rebuildStatus.failure_reason && (
                <Alert
                  severity={rebuildStatus.status === 'failed' ? 'error' : 'warning'}
                  sx={{ py: 0 }}
                >
                  {rebuildStatus.failure_reason}
                </Alert>
              )}

              {includeChannels && visibleRebuildChannels.length > 0 && (
                <Stack spacing={0.8}>
                  {visibleRebuildChannels.map(channel => (
                    <Box key={channel.chat_key}>
                      <Stack direction="row" justifyContent="space-between" spacing={1}>
                        <Typography variant="caption" sx={{ fontFamily: 'monospace' }}>
                          {channel.chat_key}
                        </Typography>
                        <Typography variant="caption" color="text.secondary">
                          {channel.completed
                            ? t('workspacePanel.rebuild.channelDone')
                            : `${Math.round(channel.progress_ratio * 100)}%`}
                        </Typography>
                      </Stack>
                      <Box
                        sx={{
                          mt: 0.4,
                          height: 5,
                          borderRadius: 999,
                          overflow: 'hidden',
                          backgroundColor: alpha(theme.palette.text.primary, 0.08),
                        }}
                      >
                        <Box
                          sx={{
                            width: `${Math.max(4, Math.round(channel.progress_ratio * 100))}%`,
                            height: '100%',
                            borderRadius: 999,
                            background: channel.completed
                              ? `linear-gradient(90deg, ${theme.palette.success.light}, ${theme.palette.success.main})`
                              : `linear-gradient(90deg, ${theme.palette.warning.light}, ${theme.palette.warning.main})`,
                            transition: 'width 240ms ease',
                          }}
                        />
                      </Box>
                    </Box>
                  ))}
                </Stack>
              )}
            </Stack>
          </CardContent>
        </Card>
      )}

      {view === 'graph' && <GraphTab {...tabProps} onShowInItems={showInItems} />}
      {view === 'items' && <ItemsTab {...tabProps} />}
      {view === 'quarantine' && <QuarantineTab {...tabProps} />}

      <Menu
        anchorEl={actionsAnchor}
        open={!!actionsAnchor}
        onClose={closeMenu}
        anchorOrigin={{ vertical: 'bottom', horizontal: 'right' }}
        transformOrigin={{ vertical: 'top', horizontal: 'right' }}
      >
        <MenuItem onClick={() => openConfirm('prune')}>
          <ListItemText
            primary={t('workspacePanel.menu.prune.title')}
            secondary={t('workspacePanel.menu.prune.desc')}
          />
        </MenuItem>
        <MenuItem onClick={() => openConfirm('rebuild')} disabled={isRebuildRunning}>
          <ListItemText
            primary={t('workspacePanel.menu.rebuild.title')}
            secondary={t('workspacePanel.menu.rebuild.desc')}
          />
        </MenuItem>
        <MenuItem
          onClick={() => {
            closeMenu()
            cancelRebuildMutation.mutate()
          }}
          disabled={!isRebuildRunning || cancelRebuildMutation.isPending}
        >
          <ListItemText
            primary={t('workspacePanel.menu.cancelRebuild.title')}
            secondary={t('workspacePanel.menu.cancelRebuild.desc')}
          />
        </MenuItem>
        <MenuItem onClick={() => openConfirm('reset')}>
          <ListItemText
            primary={t('workspacePanel.menu.reset.title')}
            secondary={t('workspacePanel.menu.reset.desc')}
          />
        </MenuItem>
      </Menu>

      <Dialog open={confirmOpen} onClose={() => setConfirmOpen(false)} maxWidth="xs" fullWidth>
        <DialogTitle>{t(`workspacePanel.confirm.${confirmAction}.title`)}</DialogTitle>
        <DialogContent>
          <Stack spacing={1.25}>
            <Typography variant="body2">
              {t(`workspacePanel.confirm.${confirmAction}.body`)}
            </Typography>
            <Typography
              variant="body2"
              color={confirmAction === 'prune' ? 'text.secondary' : 'warning.main'}
            >
              {t(`workspacePanel.confirm.${confirmAction}.risk`)}
            </Typography>
          </Stack>
        </DialogContent>
        <DialogActions>
          <ActionButton tone="secondary" onClick={() => setConfirmOpen(false)}>
            {tCommon('actions.cancel')}
          </ActionButton>
          <ActionButton
            tone={confirmAction === 'reset' ? 'danger' : 'secondary'}
            onClick={() => {
              setConfirmOpen(false)
              if (confirmAction === 'reset') {
                resetMutation.mutate()
              } else if (confirmAction === 'rebuild') {
                rebuildMutation.mutate()
              } else {
                pruneMutation.mutate()
              }
            }}
            disabled={
              resetMutation.isPending ||
              pruneMutation.isPending ||
              rebuildMutation.isPending ||
              (confirmAction === 'rebuild' && isRebuildRunning)
            }
          >
            {t('workspacePanel.confirm.execute')}
          </ActionButton>
        </DialogActions>
      </Dialog>
    </Box>
  )
}
