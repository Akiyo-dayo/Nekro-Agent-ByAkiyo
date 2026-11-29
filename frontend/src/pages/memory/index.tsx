import { useMemo, useState } from 'react'
import {
  Badge,
  Box,
  CircularProgress,
  Tab,
  Typography,
  useMediaQuery,
  useTheme,
} from '@mui/material'
import { useQuery, useQueryClient } from '@tanstack/react-query'
import { useTranslation } from 'react-i18next'
import { Navigate, useNavigate, useParams, useSearchParams } from 'react-router-dom'
import RefreshRoundedIcon from '@mui/icons-material/RefreshRounded'
import RestartAltRoundedIcon from '@mui/icons-material/RestartAltRounded'
import CleaningServicesRoundedIcon from '@mui/icons-material/CleaningServicesRounded'
import ActionButton from '../../components/common/ActionButton'
import IconActionButton from '../../components/common/IconActionButton'
import InstanceScopeBanner from '../../components/common/InstanceScopeBanner'
import { PageTabs } from '../../components/common/NekroTabs'
import { SimpleTooltip } from '../../components/common/ThemedTooltip'
import ChannelRebuildDialog from '../../components/memory/ChannelRebuildDialog'
import DedupScanDialog from '../../components/memory/DedupScanDialog'
import EmbeddingHealthBanner from '../../components/memory/EmbeddingHealthBanner'
import InstanceRebuildDialog from '../../components/memory/InstanceRebuildDialog'
import DomainSettingsButton from '../../components/settings/DomainSettingsButton'
import {
  DEFAULT_MEMORY_FILTERS,
  MEMORY_TAB_FILTER_FIELDS,
  filtersFromSearchParams,
  filtersToSearchParams,
  isWorkspaceAuthorizedScope,
  type MemoryFilterState,
} from '../../components/memory/filters'
import { useChannelRebuildStatus } from '../../components/memory/useChannelRebuildStatus'
import { useInstanceRebuildStatus } from '../../components/memory/useInstanceRebuildStatus'
import { useMemoryScopeOptions } from '../../components/memory/useMemoryScopeOptions'
import { useInstanceScope } from '../../hooks/useInstanceScope'
import {
  chatChannelPath,
  isMemoryPageTab,
  memoryPath,
  type MemoryPageTab,
} from '../../router/routes'
import { memoryApi, type MemoryScopeParams } from '../../services/api/memory'
import { UNIFIED_TABLE_STYLES } from '../../theme/variants'
import GraphTab from './GraphTab'
import ItemsTab from './ItemsTab'
import QuarantineTab from './QuarantineTab'
import type { MemoryPageTabDefinition } from './types'

/**
 * 记忆管理页
 *
 * 主视图（当前在哪个标签）进 path，筛选、分页与排序进 query；切标签时只把新标签也认的
 * 筛选项带过去（见 `MEMORY_TAB_FILTER_FIELDS`），其余回落默认，避免在隔离区里看到一条
 * 只对「记忆条目」有意义的搜索词。
 *
 * 作用域跟随顶栏的实例切换器。平台方不选实例时看全部；租户没有全局视图，越权访问
 * 由服务端按 404 处理，页面据此显示「未找到」而不是「你无权查看」。
 */

const MEMORY_PAGE_TAB_DEFS: MemoryPageTabDefinition[] = [
  {
    key: 'graph',
    labelKey: 'tabs.graph',
    render: context => <GraphTab scope={context.scope} isScopeReady={context.isScopeReady} />,
  },
  {
    key: 'items',
    labelKey: 'tabs.list',
    render: context => (
      <ItemsTab scope={context.scope} isScopeReady={context.isScopeReady} />
    ),
  },
  {
    key: 'quarantine',
    labelKey: 'tabs.quarantine',
    render: context => (
      <QuarantineTab scope={context.scope} isScopeReady={context.isScopeReady} />
    ),
  },
]

export default function MemoryPage() {
  const theme = useTheme()
  const isMobile = useMediaQuery(theme.breakpoints.down('sm'))
  const navigate = useNavigate()
  const queryClient = useQueryClient()
  const { t } = useTranslation('memory')
  const { t: tCommon } = useTranslation('common')
  const { tab: tabParam } = useParams<{ tab?: string }>()
  const [searchParams] = useSearchParams()
  const { currentInstanceKey, currentInstance, isScopeReady } = useInstanceScope()

  const filters = useMemo(() => filtersFromSearchParams(searchParams), [searchParams])
  const scope = useMemo<MemoryScopeParams>(
    () => ({
      instance_key: currentInstanceKey ?? undefined,
      adapter_key: currentInstance?.adapter_key,
      domain: filters.domain,
      // 「工作区」筛选并进作用域：三个标签的请求都是把作用域展开进去的，不用逐个改
      workspace_id: filters.workspaceId ?? undefined,
    }),
    [currentInstanceKey, currentInstance?.adapter_key, filters.domain, filters.workspaceId]
  )

  // 标签上的计数直接取隔离列表的 total，不新增接口；列表失效时跟着 ['memory'] 一起刷新
  const quarantineCountQuery = useQuery({
    queryKey: ['memory', 'quarantine-count', scope],
    queryFn: () => memoryApi.listQuarantine({ page: 1, page_size: 1, ...scope }),
    enabled: isScopeReady,
    retry: false,
  })
  const quarantineCount = quarantineCountQuery.data?.total ?? 0

  // 「重建频道记忆」的对象是筛选里选定的那一个频道；没选频道就没有对象，按钮不出现。
  // 「按工作区授权」的范围（带了工作区、没带实例）里也不提供
  const rebuildChatKey = isWorkspaceAuthorizedScope(scope) ? '' : filters.chatKey
  // 频道名取筛选栏那份选项（同一个查询键，不多发请求）；没取到时对话框显示 chat_key
  const scopeOptionsQuery = useMemoryScopeOptions(scope)
  const rebuildChannelName = scopeOptionsQuery.data?.channels.find(
    channel => channel.chat_key === rebuildChatKey
  )?.channel_name
  // 记下对话框是为哪个频道打开的：筛选换了频道（比如浏览器后退）它就算关了，不会跟着跳到新频道上
  const [rebuildDialogFor, setRebuildDialogFor] = useState<string | null>(null)
  const rebuildDialogOpen = rebuildChatKey !== '' && rebuildDialogFor === rebuildChatKey
  // 选定频道后查一次进度；对话框开着时由对话框盯着，这里只读同一份结果
  const rebuildStatusQuery = useChannelRebuildStatus(rebuildChatKey, {
    enabled: isScopeReady,
    watch: !rebuildDialogOpen,
  })
  // 进度取不到时（`isError`，手里只剩上一次的数据）不再转圈：那份「进行中」已经过时了，
  // 点开对话框能看到取不到的原因与「重试」
  const isRebuildRunning = Boolean(rebuildStatusQuery.data?.is_running) && !rebuildStatusQuery.isError

  // 「清理近重复」与「重建频道记忆」是同一个对象（选定的频道），出现条件也相同
  const [dedupDialogFor, setDedupDialogFor] = useState<string | null>(null)
  const dedupDialogOpen = rebuildChatKey !== '' && dedupDialogFor === rebuildChatKey

  // 「重建实例记忆」的对象是顶栏选定的实例；选了频道时频道重建已经在那个位置，两个按钮互斥
  const instanceRebuildKey =
    !isWorkspaceAuthorizedScope(scope) && !filters.chatKey && currentInstance?.adapter_key
      ? currentInstanceKey ?? ''
      : ''
  const instanceRebuildParams = useMemo(
    () => ({
      instance_key: instanceRebuildKey,
      adapter_key: currentInstance?.adapter_key ?? '',
    }),
    [instanceRebuildKey, currentInstance?.adapter_key]
  )
  const [instanceDialogFor, setInstanceDialogFor] = useState<string | null>(null)
  const instanceDialogOpen =
    instanceRebuildKey !== '' && instanceDialogFor === instanceRebuildKey
  const instanceRebuildStatusQuery = useInstanceRebuildStatus(instanceRebuildParams, {
    enabled: isScopeReady && instanceRebuildKey !== '',
    watch: !instanceDialogOpen,
  })
  const isInstanceRebuildRunning =
    Boolean(instanceRebuildStatusQuery.data?.is_running) && !instanceRebuildStatusQuery.isError

  // 记忆域分区没开时，按频道 / 按实例重建与清理近重复都做不了（后端会拒）：按钮置灰、悬停说明
  // 原因，不让人点开看完预估才报错，也不让近重复扫出一个「没有重复」的假结论。闸的状态随筛选项
  // 一起取；老后端没有这个键（undefined）时不置灰。
  //
  // 已经在跑的重建仍可点开看进度、取消：置灰看的是手里最后一份进度里的「进行中」，不剔除取不到
  // 的情形——进度取不到时（`isError`）恰恰要点开对话框看原因、点「重试」或取消。转圈另看剔除了
  // `isError` 的那个值（取不到时不转圈）
  const domainScopeDisabled = scopeOptionsQuery.data?.domain_scope_enabled === false
  const rebuildLastSeenRunning = Boolean(rebuildStatusQuery.data?.is_running)
  const instanceRebuildLastSeenRunning = Boolean(instanceRebuildStatusQuery.data?.is_running)
  const channelRebuildBlocked = domainScopeDisabled && !rebuildLastSeenRunning
  const instanceRebuildBlocked = domainScopeDisabled && !instanceRebuildLastSeenRunning
  // 悬停提示：在跑 → 正在重建；手里是「进行中」但这次取不到 → 点开看原因；闸关 → 闸关的原因
  const channelRebuildHint = isRebuildRunning
    ? t('channelRebuild.runningHint')
    : rebuildLastSeenRunning
      ? t('channelRebuild.statusUnavailableHint')
      : channelRebuildBlocked
        ? t('channelRebuild.domainScopeDisabled')
        : ''
  const instanceRebuildHint = isInstanceRebuildRunning
    ? t('instanceRebuild.runningHint')
    : instanceRebuildLastSeenRunning
      ? t('instanceRebuild.statusUnavailableHint')
      : instanceRebuildBlocked
        ? t('instanceRebuild.domainScopeDisabled')
        : ''

  // 旧地址：摘要 / 提示词明细已从记忆页移走，带 chatKey 时进频道详情的记忆标签
  if (tabParam === 'summaries' || tabParam === 'prompt-rounds') {
    const chatKey = searchParams.get('chatKey')
    if (chatKey) {
      const view = tabParam === 'summaries' ? 'summaries' : 'rounds'
      return (
        <Navigate to={`${chatChannelPath(chatKey, 'memory')}?view=${view}`} replace />
      )
    }
    return <Navigate to={memoryPath('graph')} replace />
  }

  if (!isMemoryPageTab(tabParam)) {
    return <Navigate to={memoryPath()} replace />
  }

  const tab: MemoryPageTab = tabParam
  const activeDefinition =
    MEMORY_PAGE_TAB_DEFS.find(definition => definition.key === tab) ?? MEMORY_PAGE_TAB_DEFS[0]

  // 切标签只带新标签认识的筛选项，其余回落默认、页码回到第一页：
  // 隔离区不认「知识类型」，把上一个标签的搜索词原样带过去只会让列表一直是空的。
  const handleTabChange = (nextTab: MemoryPageTab) => {
    const carried: MemoryFilterState = { ...DEFAULT_MEMORY_FILTERS, page: 1 }
    MEMORY_TAB_FILTER_FIELDS[nextTab].forEach(field => {
      Object.assign(carried, { [field]: filters[field] })
    })
    navigate(memoryPath(nextTab, Object.fromEntries(filtersToSearchParams(carried))))
  }

  return (
    <Box
      sx={{
        p: { xs: 1.5, sm: 2, md: 3 },
        height: '100%',
        minHeight: 0,
        display: 'flex',
        flexDirection: 'column',
        gap: 2,
        overflow: 'hidden',
        boxSizing: 'border-box',
      }}
    >
      <Box sx={{ display: 'flex', alignItems: 'flex-start', gap: 1.5, flexWrap: 'wrap' }}>
        {/* 标题要有真实的基准宽度：`flex: 1` 的基准是 0，换行时按 0 宽排，永远留在第一行，
            按钮一多（手机宽度）就被挤成一字一行。给了基准之后放不下时按钮组整体换到下一行 */}
        <Box sx={{ minWidth: 0, flex: '1 1 220px' }}>
          <Typography variant="h6" fontWeight={700}>
            {t('title')}
          </Typography>
          <Typography variant="caption" color="text.secondary">
            {t('subtitle')}
          </Typography>
        </Box>
        {/* 按钮作为一组参与换行，不会出现设置按钮单独掉到下一行 */}
        <Box
          sx={{
            display: 'flex',
            alignItems: 'center',
            gap: 1,
            flexWrap: 'wrap',
            justifyContent: 'flex-end',
            ml: 'auto',
          }}
        >
          {rebuildChatKey && (
            <SimpleTooltip title={channelRebuildHint}>
              <span>
                <ActionButton
                  tone="secondary"
                  size="small"
                  disabled={channelRebuildBlocked}
                  startIcon={
                    isRebuildRunning ? (
                      <CircularProgress size={14} thickness={5} color="inherit" />
                    ) : (
                      <RestartAltRoundedIcon />
                    )
                  }
                  onClick={() => setRebuildDialogFor(rebuildChatKey)}
                  sx={{ whiteSpace: 'nowrap' }}
                >
                  {t('channelRebuild.button')}
                </ActionButton>
              </span>
            </SimpleTooltip>
          )}
          {rebuildChatKey && (
            <SimpleTooltip title={domainScopeDisabled ? t('dedup.domainScopeDisabled') : ''}>
              <span>
                <ActionButton
                  tone="secondary"
                  size="small"
                  disabled={domainScopeDisabled}
                  startIcon={<CleaningServicesRoundedIcon />}
                  onClick={() => setDedupDialogFor(rebuildChatKey)}
                  sx={{ whiteSpace: 'nowrap' }}
                >
                  {t('dedup.button')}
                </ActionButton>
              </span>
            </SimpleTooltip>
          )}
          {instanceRebuildKey && (
            <SimpleTooltip title={instanceRebuildHint}>
              <span>
                <ActionButton
                  tone="secondary"
                  size="small"
                  disabled={instanceRebuildBlocked}
                  startIcon={
                    isInstanceRebuildRunning ? (
                      <CircularProgress size={14} thickness={5} color="inherit" />
                    ) : (
                      <RestartAltRoundedIcon />
                    )
                  }
                  onClick={() => setInstanceDialogFor(instanceRebuildKey)}
                  sx={{ whiteSpace: 'nowrap' }}
                >
                  {t('instanceRebuild.button')}
                </ActionButton>
              </span>
            </SimpleTooltip>
          )}
          <SimpleTooltip title={tCommon('actions.refresh')}>
            <span>
              <IconActionButton
                aria-label={tCommon('actions.refresh')}
                onClick={() => {
                  void queryClient.invalidateQueries({ queryKey: ['memory'] })
                  // 重建进度的键不在 `memory` 下（见 useChannelRebuildStatus）；轮询因连续出错停下后，
                  // 页头刷新也要能把它们重取回来
                  void queryClient.invalidateQueries({ queryKey: ['memory-channel-rebuild-status'] })
                  void queryClient.invalidateQueries({ queryKey: ['memory-instance-rebuild-status'] })
                }}
              >
                <RefreshRoundedIcon />
              </IconActionButton>
            </span>
          </SimpleTooltip>
          <DomainSettingsButton domain="memory" />
        </Box>
      </Box>

      <InstanceScopeBanner description={t('scopeBanner')} />
      <EmbeddingHealthBanner />

      <Box sx={{ flexShrink: 0, ...(UNIFIED_TABLE_STYLES.pageTabContainer as object) }}>
        <PageTabs
          value={tab}
          onChange={(_event, value: MemoryPageTab) => handleTabChange(value)}
          variant={isMobile ? 'scrollable' : 'standard'}
          scrollButtons="auto"
        >
          {MEMORY_PAGE_TAB_DEFS.map(definition => (
            <Tab
              key={definition.key}
              value={definition.key}
              label={
                definition.key === 'quarantine' && quarantineCount > 0 ? (
                  // 计数放在标签名右侧、与文字同一行：默认的右上角角标会被 Tab 的 overflow 裁掉
                  <Badge
                    color="warning"
                    badgeContent={quarantineCount}
                    max={99}
                    sx={{
                      alignItems: 'center',
                      '& .MuiBadge-badge': {
                        position: 'static',
                        transform: 'none',
                        ml: 0.75,
                      },
                    }}
                  >
                    <span>{t(definition.labelKey)}</span>
                  </Badge>
                ) : (
                  t(definition.labelKey)
                )
              }
            />
          ))}
        </PageTabs>
      </Box>

      <Box sx={{ flex: 1, minHeight: 0, display: 'flex', flexDirection: 'column' }}>
        {activeDefinition.render({ scope, isScopeReady })}
      </Box>

      {rebuildChatKey && (
        <ChannelRebuildDialog
          open={rebuildDialogOpen}
          onClose={() => setRebuildDialogFor(null)}
          chatKey={rebuildChatKey}
          channelName={rebuildChannelName}
        />
      )}

      {rebuildChatKey && (
        <DedupScanDialog
          open={dedupDialogOpen}
          onClose={() => setDedupDialogFor(null)}
          chatKey={rebuildChatKey}
          channelName={rebuildChannelName}
          scope={scope}
          domainScopeEnabled={scopeOptionsQuery.data?.domain_scope_enabled ?? undefined}
        />
      )}

      {instanceRebuildKey && (
        <InstanceRebuildDialog
          open={instanceDialogOpen}
          onClose={() => setInstanceDialogFor(null)}
          instanceKey={instanceRebuildKey}
          adapterKey={currentInstance?.adapter_key ?? ''}
          instanceName={currentInstance?.display_name}
        />
      )}
    </Box>
  )
}
