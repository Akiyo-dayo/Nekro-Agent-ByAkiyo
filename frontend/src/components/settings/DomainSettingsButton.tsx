/**
 * 功能页页头的「设置」按钮 + 右侧抽屉
 *
 * 六个功能域共用这一个组件：按钮只传 `domain`，具体哪些键算常用、高级项怎么分组
 * 由 `config/domainSettings.ts` 声明。抽屉里仍然用 `ConfigTable` 渲染每一行，
 * 只是换成紧凑版（隐藏「属性」「类型」两列），所以行内编辑、覆盖开关、保存校验
 * 与系统设置页完全同一套实现。
 *
 * 编辑层：
 * - 平台方的「全局」层直连 `createConfigService('system')`；
 * - 「实例」层与系统设置页一致，复用 `createInstanceConfigService` 的实例覆盖接口。
 *   租户身份没有全局层，只显示「实例」。
 *
 * 带插件配置的域（目前只有「角色状态」，见 `DomainSettingsDefinition.plugin`）：
 * 插件配置和核心配置混排在同一套「常用 / 高级」分组里，同标题的小组画在同一个
 * 小标题下（核心表在前、插件表在后），用户不必知道哪一项属于插件。
 * - 取数：插件配置走自己的接口，查询键与插件管理页完全一致
 *   （`['plugin-config', 插件 id, 实例标识或 null]`）。两边共用同一个缓存条目，
 *   在任一页保存、失效后另一页都会跟着刷新，不会出现一边改完另一边还是旧值。
 * - 保存：每张插件表照常把自己的未保存键与保存函数按 `id` 上报，抽屉底部的
 *   「保存」并发调用所有表的保存函数，于是一次保存就把核心与插件配置都写下去。
 * - 读失败（例如插件根本没加载）：插件部分整块不画，只在底部留一句说明和
 *   「去插件管理」的入口，避免把插件配置当成空配置误导用户。
 */

import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import {
  Accordion,
  AccordionDetails,
  AccordionSummary,
  Box,
  CircularProgress,
  Divider,
  Drawer,
  Stack,
  type SxProps,
  TextField,
  type Theme,
  Typography,
} from '@mui/material'
import CloseRoundedIcon from '@mui/icons-material/CloseRounded'
import ExpandMoreIcon from '@mui/icons-material/ExpandMore'
import SearchIcon from '@mui/icons-material/Search'
import SettingsRoundedIcon from '@mui/icons-material/SettingsRounded'
import {
  Link as RouterLink,
  unstable_usePrompt as usePrompt,
  useSearchParams,
  type BlockerFunction,
} from 'react-router-dom'
import { useQuery } from '@tanstack/react-query'
import { useTranslation } from 'react-i18next'
import ActionButton from '../common/ActionButton'
import ConfigTable, {
  type ConfigItem,
  type ConfigTableEditorState,
  type ConfigTableProps,
} from '../common/ConfigTable'
import IconActionButton from '../common/IconActionButton'
import SegmentedControl from '../common/SegmentedControl'
import {
  buildDomainSections,
  buildPluginSections,
  getDomainSettings,
  STATE_PLUGIN_ID,
  type DomainKey,
} from '../../config/domainSettings'
import { useIdentity } from '../../hooks/useIdentity'
import { useInstanceScope } from '../../hooks/useInstanceScope'
import {
  createInstanceConfigService,
  createPluginInstanceConfigService,
  instanceScopeApi,
} from '../../services/api/instance-scope'
import { createConfigService, unifiedConfigApi } from '../../services/api/unified-config'
import { getLocalizedText } from '../../services/api/types'
import { SCROLL_COLUMN_STYLES } from '../../theme/variants'
import { pluginsManagementPath } from '../../router/routes'

type EditLayer = 'global' | 'instance'

const EMPTY_EDITOR_STATE: ConfigTableEditorState = {
  dirtyKeys: [],
  save: async () => {},
}

const noopSearchChange = () => {}

interface EditorTableProps extends Omit<ConfigTableProps, 'onEditorStateChange'> {
  id: string
  onState: (id: string, state: ConfigTableEditorState) => void
}

/** 让每张表的未保存键走同一条上报通道；卸载时清掉自己的那一份 */
function EditorTable({ id, onState, ...props }: EditorTableProps) {
  const handleStateChange = useCallback(
    (state: ConfigTableEditorState) => onState(id, state),
    [id, onState]
  )

  useEffect(() => () => onState(id, EMPTY_EDITOR_STATE), [id, onState])

  return <ConfigTable {...props} onEditorStateChange={handleStateChange} />
}

const sameKeys = (a: string[], b: string[]) =>
  a.length === b.length && a.every((key, index) => key === b[index])

/** 核心配置与插件配置按标题合并后的一组：两张表共用一个小标题 */
interface MergedAdvancedGroup {
  title: string
  coreKeys: string[]
  pluginKeys: string[]
}

export interface DomainSettingsButtonProps {
  domain: DomainKey
}

export default function DomainSettingsButton({ domain }: DomainSettingsButtonProps) {
  const { t, i18n } = useTranslation('domain-settings')
  const definition = getDomainSettings(domain)
  const { currentInstance, currentInstanceKey, isScopeReady } = useInstanceScope()
  const { isTenantScoped, isLoading: isIdentityLoading } = useIdentity()
  const [searchParams, setSearchParams] = useSearchParams()

  const [open, setOpen] = useState(false)
  const [layer, setLayer] = useState<EditLayer>(() =>
    isTenantScoped || currentInstanceKey ? 'instance' : 'global'
  )
  const [advancedOpen, setAdvancedOpen] = useState(false)
  const [search, setSearch] = useState('')
  const [dirtyByTable, setDirtyByTable] = useState<Record<string, string[]>>({})
  const [editorVersion, setEditorVersion] = useState(0)
  const [saving, setSaving] = useState(false)
  const saveFnsRef = useRef<Record<string, () => Promise<void>>>({})
  const openRef = useRef(false)

  // 顶栏切换实例后回到实例层；身份确认完成前先按平台方处理，这是全站一致的兜底
  useEffect(() => {
    if (isIdentityLoading) {
      return
    }
    setLayer(isTenantScoped || currentInstanceKey ? 'instance' : 'global')
  }, [isIdentityLoading, isTenantScoped, currentInstanceKey])

  // 地址带 `?settings=open` 时自动打开；参数被浏览器后退掉时也跟着关掉
  useEffect(() => {
    const shouldOpen = searchParams.get('settings') === 'open'
    openRef.current = shouldOpen
    setOpen(shouldOpen)
    if (!shouldOpen) {
      setDirtyByTable({})
      saveFnsRef.current = {}
    }
  }, [searchParams])

  const syncSettingsParam = useCallback(
    (nextOpen: boolean) => {
      setSearchParams(
        prev => {
          const next = new URLSearchParams(prev)
          if (nextOpen) {
            next.set('settings', 'open')
          } else {
            next.delete('settings')
          }
          return next
        },
        { replace: true }
      )
    },
    [setSearchParams]
  )

  const handleOpen = () => {
    openRef.current = true
    setOpen(true)
    syncSettingsParam(true)
  }

  const handleClose = () => {
    openRef.current = false
    setOpen(false)
    setAdvancedOpen(false)
    setSearch('')
    setDirtyByTable({})
    saveFnsRef.current = {}
    syncSettingsParam(false)
  }

  const configService = useMemo(() => {
    if (layer === 'instance') {
      if (!currentInstance) {
        return null
      }
      return createInstanceConfigService(currentInstance.adapter_key, currentInstance.instance_key)
    }
    if (isTenantScoped) {
      return null
    }
    return createConfigService('system')
  }, [layer, currentInstance, isTenantScoped])

  const {
    data: configs = [],
    isLoading,
    refetch,
  } = useQuery({
    queryKey: [
      'domain-settings',
      domain,
      layer,
      layer === 'instance'
        ? `${currentInstance?.adapter_key ?? ''}:${currentInstance?.instance_key ?? ''}`
        : 'global',
    ],
    queryFn: () => (configService as NonNullable<typeof configService>).getConfigList('system'),
    enabled: configService !== null && isScopeReady,
    retry: false,
  })

  const pluginDefinition = definition.plugin

  const pluginConfigService = useMemo(() => {
    if (!pluginDefinition) {
      return null
    }
    if (layer === 'instance') {
      if (!currentInstanceKey) {
        return null
      }
      return createPluginInstanceConfigService(pluginDefinition.pluginId, currentInstanceKey)
    }
    if (isTenantScoped) {
      return null
    }
    return createConfigService(`plugin_${pluginDefinition.pluginId}`)
  }, [currentInstanceKey, isTenantScoped, layer, pluginDefinition])

  // 查询键与插件管理页保持一致：同一个缓存条目，任一边保存后失效，另一边自动刷新。
  // 实例层没有实例、或租户在全局层时 service 为 null，与核心那份同条件不查。
  const {
    data: pluginConfigs = [],
    isLoading: isPluginConfigLoading,
    isError: isPluginConfigError,
    refetch: refetchPluginConfig,
  } = useQuery({
    queryKey: [
      'plugin-config',
      pluginDefinition?.pluginId,
      layer === 'instance' ? currentInstanceKey : null,
    ],
    queryFn: () => {
      if (!pluginDefinition) {
        return Promise.resolve<ConfigItem[]>([])
      }
      if (layer === 'instance') {
        if (!currentInstanceKey) {
          return Promise.resolve<ConfigItem[]>([])
        }
        return instanceScopeApi.getPluginInstanceConfig(
          pluginDefinition.pluginId,
          currentInstanceKey
        )
      }
      return unifiedConfigApi.getPluginConfig(pluginDefinition.pluginId)
    },
    enabled: pluginConfigService !== null && isScopeReady,
    retry: false,
  })

  const configByKey = useMemo(
    () => new Map<string, ConfigItem>(configs.map(item => [item.key, item])),
    [configs]
  )

  // 插件键与核心键不重名，但单独存一份映射，判断时两处都查，不依赖这个前提。
  const pluginConfigByKey = useMemo(
    () => new Map<string, ConfigItem>(pluginConfigs.map(item => [item.key, item])),
    [pluginConfigs]
  )

  const sections = useMemo(() => buildDomainSections(definition, configs), [definition, configs])

  const pluginSections = useMemo(
    () =>
      pluginDefinition
        ? buildPluginSections(pluginDefinition, pluginConfigs)
        : { commonKeys: [], advancedGroups: [] },
    [pluginConfigs, pluginDefinition]
  )

  // 插件没加载或读失败时整块插件配置不画：画成空表会被误读成「这些项本来就没有」。
  const showPluginConfig =
    pluginDefinition !== undefined && !isPluginConfigLoading && !isPluginConfigError

  /**
   * 把核心与插件的高级小组按标题合并
   *
   * 顺序按核心定义声明的小组顺序走（插件独有的组接在后面），这样两边的同标题组
   * 落在同一个位置，不会出现「状态块」出现两次。核心在这一组没有键时插件那张表
   * 仍会画在这个标题下。
   */
  const advancedGroups = useMemo<MergedAdvancedGroup[]>(() => {
    const coreByTitle = new Map(sections.advancedGroups.map(group => [group.title, group.keys]))
    const pluginByTitle = new Map(
      pluginSections.advancedGroups.map(group => [group.title, group.keys])
    )
    const titles = [
      // 先按两份定义里声明的顺序排，插件独有的组才会接在核心组后面
      ...definition.advancedGroups.map(group => group.title),
      ...(pluginDefinition?.advancedGroups ?? []).map(group => group.title),
      // 兜底：定义里没声明的组（主要是「其他」）放在最后，否则未匹配的键会凭空消失
      ...sections.advancedGroups.map(group => group.title),
      ...pluginSections.advancedGroups.map(group => group.title),
    ]
    const seen = new Set<string>()
    const merged: MergedAdvancedGroup[] = []
    titles.forEach(title => {
      if (seen.has(title)) {
        return
      }
      seen.add(title)
      const coreKeys = coreByTitle.get(title) ?? []
      const pluginKeys = showPluginConfig ? (pluginByTitle.get(title) ?? []) : []
      if (coreKeys.length === 0 && pluginKeys.length === 0) {
        return
      }
      merged.push({ title, coreKeys, pluginKeys })
    })
    return merged
  }, [
    definition.advancedGroups,
    pluginDefinition,
    pluginSections.advancedGroups,
    sections.advancedGroups,
    showPluginConfig,
  ])

  const query = advancedOpen ? search.trim().toLowerCase() : ''
  const matchesQuery = useCallback(
    (key: string) => {
      if (!query) {
        return true
      }
      // 核心键与插件键不重名；两份映射都查，搜索引擎对两类配置一视同仁。
      const item = configByKey.get(key) ?? pluginConfigByKey.get(key)
      if (!item) {
        return false
      }
      const title = getLocalizedText(item.i18n_title, item.title, i18n.language)
      const description = getLocalizedText(
        item.i18n_description,
        item.description ?? '',
        i18n.language
      )
      return `${key} ${title} ${description}`.toLowerCase().includes(query)
    },
    [configByKey, i18n.language, pluginConfigByKey, query]
  )

  const commonKeys = useMemo(
    () => [
      ...sections.commonKeys,
      ...(showPluginConfig ? pluginSections.commonKeys : []),
    ],
    [pluginSections.commonKeys, sections.commonKeys, showPluginConfig]
  )

  // 高级区的总数要把插件高级键也算上：用户看到的是混排后的一整个列表。
  const advancedCount = useMemo(
    () => advancedGroups.reduce((total, group) => total + group.coreKeys.length + group.pluginKeys.length, 0),
    [advancedGroups]
  )

  const dirtyKeys = useMemo(
    () =>
      Array.from(
        new Set(
          Object.values(dirtyByTable)
            .flat()
            .filter(Boolean)
        )
      ),
    [dirtyByTable]
  )

  // 抽屉里同时挂多张表，各自注册 blocker 会互相顶掉；统一在这里拦一次。
  // 只拦 pathname 变化：开关抽屉本身只改 `?settings=`，不应弹确认。
  const shouldBlockNavigation = useCallback<BlockerFunction>(
    ({ currentLocation, nextLocation }) =>
      dirtyKeys.length > 0 && currentLocation.pathname !== nextLocation.pathname,
    [dirtyKeys.length]
  )
  usePrompt({ when: shouldBlockNavigation, message: t('unsavedLeaveConfirm') })

  const needsRestart = useMemo(
    () =>
      dirtyKeys.some(key => {
        const item = configByKey.get(key) ?? pluginConfigByKey.get(key)
        return Boolean(item?.is_need_restart || item?.field_schema?.[key]?.is_need_restart)
      }),
    [configByKey, dirtyKeys, pluginConfigByKey]
  )

  const worldbookBudgetConfigKey =
    layer === 'instance' && currentInstance
      ? `instance_override_${currentInstance.adapter_key}__${currentInstance.instance_key}`
      : 'system'

  const handleEditorState = useCallback((id: string, state: ConfigTableEditorState) => {
    // 抽屉关闭动画期间表格还没卸载，别把它们上一次的未保存键再报回来
    if (!openRef.current) {
      return
    }
    saveFnsRef.current[id] = state.save
    setDirtyByTable(prev => {
      if (sameKeys(prev[id] ?? [], state.dirtyKeys)) {
        return prev
      }
      return { ...prev, [id]: state.dirtyKeys }
    })
  }, [])

  const handleRefresh = useCallback(() => {
    void refetch()
  }, [refetch])

  const resetTables = () => {
    setDirtyByTable({})
    saveFnsRef.current = {}
    // React Query 会做结构共享，refetch 回来的数据可能还是同一个引用；
    // 换 key 强制重挂载，才能保证「放弃」真的把行内编辑值丢掉。
    setEditorVersion(version => version + 1)
  }

  const handleLayerChange = (nextLayer: EditLayer) => {
    setLayer(nextLayer)
    resetTables()
  }

  const handleDiscard = () => {
    resetTables()
    void refetch()
    // 插件那份改的是插件配置，放弃时同样要拉回服务端的最新值
    void refetchPluginConfig()
  }

  const handleSave = async () => {
    const ids = Object.entries(dirtyByTable)
      .filter(([, keys]) => keys.length > 0)
      .map(([id]) => id)
    if (ids.length === 0) {
      return
    }
    setSaving(true)
    try {
      await Promise.all(ids.map(id => saveFnsRef.current[id]?.() ?? Promise.resolve()))
    } finally {
      setSaving(false)
    }
  }

  const layerOptions = useMemo(() => {
    const options: { value: EditLayer; label: string; disabled?: boolean }[] = []
    // 身份没确认前不画层选择器：租户不该看到「全局」闪一下
    if (isIdentityLoading) {
      return options
    }
    if (!isTenantScoped) {
      options.push({ value: 'global', label: t('layer.global') })
    }
    if (currentInstance) {
      options.push({
        value: 'instance',
        label: t('layer.instance', { name: currentInstance.display_name || currentInstance.instance_key }),
      })
    } else if (isTenantScoped) {
      options.push({ value: 'instance', label: t('layer.instanceOnly'), disabled: true })
    }
    return options
  }, [currentInstance, isIdentityLoading, isTenantScoped, t])

  const commonHasMatch = commonKeys.some(matchesQuery)
  const advancedHasMatch = advancedGroups.some(group =>
    [...group.coreKeys, ...group.pluginKeys].some(matchesQuery)
  )
  const noSearchResults = Boolean(query) && !commonHasMatch && !advancedHasMatch

  const tableProps = {
    configKey: 'system',
    configService: configService ?? createConfigService('system'),
    configs,
    loading: isLoading,
    showSearchBar: false,
    showToolbar: false,
    showCategoryColumn: false,
    isOverridePage: layer === 'instance',
    compact: true,
    navigationPrompt: false,
    searchText: query,
    onSearchChange: noopSearchChange,
    onRefresh: handleRefresh,
    emptyMessage: t('empty'),
    worldbookBudgetConfigKey,
  } satisfies Omit<ConfigTableProps, 'visibleKeys'>

  // 插件表与核心表同一套外观，但读写都走插件自己的配置键与接口；
  // `isOverridePage` 固定 false —— 插件管理页也是这么画的，覆盖语义由后端决定。
  const pluginTableProps = {
    configKey: `plugin_${pluginDefinition?.pluginId ?? ''}`,
    configService:
      pluginConfigService ?? createConfigService(`plugin_${pluginDefinition?.pluginId ?? ''}`),
    configs: pluginConfigs,
    loading: isPluginConfigLoading,
    showSearchBar: false,
    showToolbar: false,
    showCategoryColumn: false,
    isOverridePage: false,
    compact: true,
    navigationPrompt: false,
    searchText: query,
    onSearchChange: noopSearchChange,
    onRefresh: () => {
      void refetchPluginConfig()
    },
    emptyMessage: t('empty'),
  } satisfies Omit<ConfigTableProps, 'visibleKeys'>

  return (
    <>
      <ActionButton
        tone="secondary"
        size="small"
        startIcon={<SettingsRoundedIcon />}
        onClick={handleOpen}
      >
        {t('button')}
      </ActionButton>

      <Drawer
        anchor="right"
        open={open}
        onClose={handleClose}
        PaperProps={{
          sx: {
            width: { xs: '100%', md: 720 },
            maxWidth: '100%',
            bgcolor: 'background.paper',
          },
        }}
      >
        <Box sx={{ height: '100%', display: 'flex', flexDirection: 'column', minHeight: 0 }}>
          <Box
            sx={{
              position: 'sticky',
              top: 0,
              zIndex: 2,
              px: 2,
              py: 1.5,
              bgcolor: 'background.paper',
              borderBottom: '1px solid',
              borderColor: 'divider',
            }}
          >
            <Stack direction="row" alignItems="center" spacing={1.5} flexWrap="wrap">
              <Typography variant="h6" fontWeight={700} sx={{ minWidth: 0 }}>
                {t(definition.titleKey)}
              </Typography>
              <Box sx={{ flex: 1 }} />
              <IconActionButton onClick={handleClose} aria-label={t('close')}>
                <CloseRoundedIcon />
              </IconActionButton>
            </Stack>
            {layerOptions.length > 0 && (
              <Stack direction="row" alignItems="center" spacing={1.5} sx={{ mt: 1 }}>
                <Typography variant="caption" color="text.secondary">
                  {t('layer.label')}
                </Typography>
                <SegmentedControl
                  value={layer}
                  options={layerOptions}
                  onChange={handleLayerChange}
                  density="compact"
                  disabled={layerOptions.length === 1}
                />
              </Stack>
            )}
          </Box>

          <Box
            sx={[
              SCROLL_COLUMN_STYLES,
              { flex: 1, px: 2, py: 2, gap: 1.5 },
            ] as SxProps<Theme>}
          >
            {!isScopeReady || isLoading ? (
              <Box sx={{ display: 'flex', justifyContent: 'center', py: 6 }}>
                <CircularProgress size={28} />
              </Box>
            ) : configService === null ? (
              <Typography variant="body2" color="text.secondary">
                {t('layer.instanceMissing')}
              </Typography>
            ) : (
              <>
                <Typography variant="overline" color="text.secondary">
                  {t('common')}
                </Typography>
                <Box sx={{ display: commonHasMatch ? 'block' : 'none' }}>
                  <EditorTable
                    key={`common:${currentInstanceKey ?? 'global'}:${layer}:${editorVersion}`}
                    id="common"
                    onState={handleEditorState}
                    {...tableProps}
                    visibleKeys={sections.commonKeys}
                  />
                  {/* 同一套写法；插件表单独一个 id，保存时各表各管各的键 */}
                  {showPluginConfig && pluginSections.commonKeys.length > 0 && (
                    <EditorTable
                      key={`plugin:common:${currentInstanceKey ?? 'global'}:${layer}:${editorVersion}`}
                      id="plugin:common"
                      onState={handleEditorState}
                      {...pluginTableProps}
                      visibleKeys={pluginSections.commonKeys}
                    />
                  )}
                </Box>

                <Accordion
                  expanded={advancedOpen}
                  onChange={(_event, next) => setAdvancedOpen(next)}
                  disableGutters
                  elevation={0}
                  sx={{
                    border: '1px solid',
                    borderColor: 'divider',
                    borderRadius: 1,
                    '&:before': { display: 'none' },
                  }}
                >
                  <AccordionSummary expandIcon={<ExpandMoreIcon />}>
                    <Typography variant="body2" fontWeight={600}>
                      {t('advancedSection', { count: advancedCount })}
                    </Typography>
                  </AccordionSummary>
                  <AccordionDetails sx={{ display: 'flex', flexDirection: 'column', gap: 2 }}>
                    {advancedOpen && (
                      <TextField
                        size="small"
                        value={search}
                        onChange={event => setSearch(event.target.value)}
                        placeholder={t('searchPlaceholder')}
                        InputProps={{
                          startAdornment: (
                            <Box sx={{ display: 'flex', alignItems: 'center', pr: 1 }}>
                              <SearchIcon fontSize="small" />
                            </Box>
                          ),
                        }}
                      />
                    )}
                    {noSearchResults && (
                      <Typography variant="body2" color="text.secondary" sx={{ py: 2 }}>
                        {t('empty')}
                      </Typography>
                    )}
                    {advancedGroups.map(group => {
                      const hasMatch = [...group.coreKeys, ...group.pluginKeys].some(matchesQuery)
                      return (
                        <Box
                          key={group.title}
                          sx={{ display: hasMatch ? 'flex' : 'none', flexDirection: 'column', gap: 1 }}
                        >
                          <Typography variant="overline" color="text.secondary">
                            {t(group.title)}
                          </Typography>
                          {group.coreKeys.length > 0 && (
                            <EditorTable
                              key={`${group.title}:${currentInstanceKey ?? 'global'}:${layer}:${editorVersion}`}
                              id={`advanced:${group.title}`}
                              onState={handleEditorState}
                              {...tableProps}
                              visibleKeys={group.coreKeys}
                            />
                          )}
                          {showPluginConfig && group.pluginKeys.length > 0 && (
                            <EditorTable
                              key={`plugin:${group.title}:${currentInstanceKey ?? 'global'}:${layer}:${editorVersion}`}
                              id={`plugin:advanced:${group.title}`}
                              onState={handleEditorState}
                              {...pluginTableProps}
                              visibleKeys={group.pluginKeys}
                            />
                          )}
                        </Box>
                      )
                    })}
                  </AccordionDetails>
                </Accordion>

                {/* 插件配置读成功时这块整个去掉；读失败才留一句说明与去插件管理页的入口 */}
                {pluginDefinition && !showPluginConfig && !isPluginConfigLoading && (
                  <>
                    <Divider />
                    <Stack
                      direction={{ xs: 'column', sm: 'row' }}
                      spacing={1}
                      alignItems={{ xs: 'flex-start', sm: 'center' }}
                      justifyContent="space-between"
                      sx={{ p: 1.5, border: '1px solid', borderColor: 'divider', borderRadius: 1 }}
                    >
                      <Typography variant="body2" color="text.secondary">
                        {t('statePlugin.loadFailed')}
                      </Typography>
                      <ActionButton
                        tone="ghost"
                        size="small"
                        component={RouterLink}
                        to={`${pluginsManagementPath(STATE_PLUGIN_ID)}?tab=config`}
                      >
                        {t('statePlugin.action')}
                      </ActionButton>
                    </Stack>
                  </>
                )}
              </>
            )}
          </Box>

          <Box
            sx={{
              position: 'sticky',
              bottom: 0,
              zIndex: 2,
              px: 2,
              py: 1.5,
              bgcolor: 'background.paper',
              borderTop: '1px solid',
              borderColor: 'divider',
            }}
          >
            {needsRestart && (
              <Typography variant="caption" color="warning.main" sx={{ display: 'block', mb: 0.5 }}>
                {t('restartHint')}
              </Typography>
            )}
            <Stack direction="row" alignItems="center" spacing={1}>
              <Typography variant="body2" color="text.secondary">
                {t('unsaved', { count: dirtyKeys.length })}
              </Typography>
              <Box sx={{ flex: 1 }} />
              <ActionButton
                tone="ghost"
                size="small"
                onClick={handleDiscard}
                disabled={dirtyKeys.length === 0 || saving}
              >
                {t('discard')}
              </ActionButton>
              <ActionButton
                tone="primary"
                size="small"
                onClick={() => void handleSave()}
                disabled={dirtyKeys.length === 0 || saving}
              >
                {saving ? <CircularProgress size={18} /> : t('save')}
              </ActionButton>
            </Stack>
          </Box>
        </Box>
      </Drawer>
    </>
  )
}
