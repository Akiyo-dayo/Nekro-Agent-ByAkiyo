import { useEffect, useState, type ReactNode } from 'react'
import {
  Alert,
  Autocomplete,
  Box,
  Chip,
  CircularProgress,
  Divider,
  List,
  ListItem,
  ListItemText,
  Stack,
  TextField,
  Typography,
} from '@mui/material'
import { useMutation, useQuery } from '@tanstack/react-query'
import { useTranslation } from 'react-i18next'
import { useNavigate } from 'react-router-dom'
import AcUnitIcon from '@mui/icons-material/AcUnit'
import BlockIcon from '@mui/icons-material/Block'
import DeleteForeverIcon from '@mui/icons-material/DeleteForever'
import DeleteOutlineIcon from '@mui/icons-material/DeleteOutline'
import FavoriteRoundedIcon from '@mui/icons-material/FavoriteRounded'
import GppBadIcon from '@mui/icons-material/GppBad'
import GppGoodIcon from '@mui/icons-material/GppGood'
import HistoryIcon from '@mui/icons-material/History'
import RestoreIcon from '@mui/icons-material/Restore'
import TrendingDownIcon from '@mui/icons-material/TrendingDown'
import TrendingUpIcon from '@mui/icons-material/TrendingUp'
import ActionButton from '../common/ActionButton'
import IconActionButton from '../common/IconActionButton'
import NekroDialog from '../common/NekroDialog'
import QueryErrorState from '../common/QueryErrorState'
import { SimpleTooltip } from '../common/ThemedTooltip'
import { isNotFoundError } from '../../services/api/axios'
import { affectionApi } from '../../services/api/affection'
import {
  memoryApi,
  type MemoryItemAction,
  type MemoryScopeParams,
  type MemoryType,
} from '../../services/api/memory'
import { withDeepLinkInstance } from '../../hooks/useDeepLinkInstance'
import { useIdentity } from '../../hooks/useIdentity'
import { useNotification } from '../../hooks/useNotification'
import { CHIP_VARIANTS } from '../../theme/variants'
import DeleteConfirmDialog from './DeleteConfirmDialog'
import MemoryNotFoundState from './MemoryNotFoundState'
import {
  MemoryFlagChips,
  MemorySensitiveChip,
  MemoryStatusChip,
} from './MemoryStatusChips'
import { memoryErrorMessage } from './errorMessage'
import { isWorkspaceAuthorizedScope } from './filters'
import { formatDateTime, formatUnixSeconds } from './format'

/**
 * 单条记忆详情
 *
 * 放在 `components/memory` 而不是页面目录：频道详情的「记忆」标签也要打开同一个对话框，
 * 两处各写一份会让「哪个动作该在什么状态下出现」慢慢长成两套。
 *
 * 删除确认也复用同一个组件（`DeleteConfirmDialog`），彻底删除前的连带条数由它去取。
 *
 * 状态是 `deleted` / `pruned` 时只读，操作区只剩「彻底删除」：这两种状态下编辑或
 * 冻结都不会改变它是否被注入，摆出来只会让人以为还能救回来。
 *
 * 实体与关系也用这一个对话框，但只读：没有可编辑的正文，动作只有删除（关系另有强化 / 降权），
 * 与后端的动作白名单一致。
 *
 * 详情带 `limited` 的行（当前身份只是因为它所在的工作区归自己才看得到）后端只接受强化、降权、
 * 冻结、保护、改正文与摘要、软删：隔离 / 放回、彻底删除、「涉及的人」与事件的编辑入口在这里收起，
 * 免得摆出来点了才报错。
 */

interface MemoryItemDialogProps {
  memoryType: MemoryType
  itemId: number | null
  /** 彻底删除前预览连带条数用的作用域，见 `DeleteConfirmDialog` */
  scope: MemoryScopeParams
  onClose: () => void
  onChanged: () => void
}

type ConfirmMode = 'soft' | 'hard'

const READ_ONLY_STATUSES = ['deleted', 'pruned', 'hard_deleted']

const QUARANTINE_REASON_KEYS: Record<string, string> = {
  manual: 'quarantineReason.manual',
  auto_blocked: 'quarantineReason.auto_blocked',
  dedup: 'quarantineReason.dedup',
}

function InfoRow({ label, children }: { label: string; children: ReactNode }) {
  return (
    <>
      <Typography variant="caption" color="text.secondary">
        {label}
      </Typography>
      <Typography variant="body2" component="div" sx={{ wordBreak: 'break-word' }}>
        {children}
      </Typography>
    </>
  )
}

export default function MemoryItemDialog({
  memoryType,
  itemId,
  scope,
  onClose,
  onChanged,
}: MemoryItemDialogProps) {
  const notification = useNotification()
  const { t } = useTranslation('memory')
  const { t: tCommon } = useTranslation('common')
  const navigate = useNavigate()
  const { isTenantScoped } = useIdentity()

  const isEpisode = memoryType === 'episode'
  const isParagraph = memoryType === 'paragraph'
  const isRelation = memoryType === 'relation'
  const isEntity = memoryType === 'entity'
  // 实体与关系：只读展示，没有保存
  const isSimple = isRelation || isEntity

  const [content, setContent] = useState('')
  const [summary, setSummary] = useState('')
  const [personAccounts, setPersonAccounts] = useState<string[]>([])
  const [title, setTitle] = useState('')
  const [narrativeSummary, setNarrativeSummary] = useState('')
  const [confirmMode, setConfirmMode] = useState<ConfirmMode | null>(null)
  const [traceOpen, setTraceOpen] = useState(false)

  const detailQuery = useQuery({
    queryKey: ['memory', 'item', memoryType, itemId],
    queryFn: async () => {
      if (itemId === null) throw new Error('memory item id is missing')
      return memoryApi.getItem(memoryType, itemId)
    },
    enabled: itemId !== null,
    retry: false,
    refetchOnWindowFocus: false,
  })

  const detail = detailQuery.data

  useEffect(() => {
    if (!detail) return
    setContent(detail.content ?? '')
    setSummary(detail.summary ?? '')
    setPersonAccounts((detail.persons ?? []).map(person => person.account))
    setTitle(detail.title ?? '')
    setNarrativeSummary(detail.narrative_summary ?? '')
  }, [detail])

  useEffect(() => {
    setConfirmMode(null)
    setTraceOpen(false)
  }, [itemId, memoryType])

  const traceQuery = useQuery({
    queryKey: ['memory', 'trace', itemId],
    queryFn: async () => {
      if (itemId === null) throw new Error('memory item id is missing')
      return memoryApi.traceParagraph(itemId)
    },
    enabled: traceOpen && isParagraph && itemId !== null,
    retry: false,
    refetchOnWindowFocus: false,
  })

  // 按集合比：后端存的是一组账号，只是顺序不同不算改过
  const basePersons = (detail?.persons ?? []).map(person => person.account)
  const basePersonSet = new Set(basePersons)
  const personsDirty =
    new Set(personAccounts).size !== basePersonSet.size ||
    personAccounts.some(account => !basePersonSet.has(account))

  const saveMutation = useMutation({
    mutationFn: async () => {
      if (itemId === null) throw new Error('memory item id is missing')
      if (isEpisode) {
        return memoryApi.updateItem(memoryType, itemId, {
          title,
          narrative_summary: narrativeSummary,
        })
      }
      // 「涉及的人」只在真改了时才带：只靠工作区放行的行改不了它（带上这一项后端会整个拒绝）；
      // 人没改时带上原样的名单，来源频道被永久删除或聊天记录被清空之后过不了校验，连只改
      // 错字也保存不了
      return memoryApi.updateItem(
        memoryType,
        itemId,
        !detail?.limited && personsDirty
          ? { content, summary, person_accounts: personAccounts }
          : { content, summary }
      )
    },
    onSuccess: () => {
      notification.success(t('actions.saveSuccess'))
      onChanged()
      void detailQuery.refetch()
    },
    onError: (error: unknown) =>
      notification.error(
        memoryErrorMessage(error, {
          notFound: t('errors.notFoundHint'),
          fallback: tCommon('messages.operationFailed'),
        })
      ),
  })

  const actionMutation = useMutation({
    mutationFn: async (action: MemoryItemAction) => {
      if (itemId === null) throw new Error('memory item id is missing')
      return memoryApi.actOnItem(memoryType, itemId, action)
    },
    onSuccess: (_data, action) => {
      notification.success(t(`actions.${action}Success`))
      onChanged()
      void detailQuery.refetch()
    },
    onError: (error: unknown) =>
      notification.error(
        memoryErrorMessage(error, {
          notFound: t('errors.notFoundHint'),
          fallback: tCommon('messages.operationFailed'),
        })
      ),
  })

  const isMilestone = detail?.origin_kind === 'affection'
  // 反查好感记录要带实例：页面范围里有就用范围的，没有（比如嵌在工作区详情里）就用这一行
  // 自己的。行只靠工作区放行（`limited`，实例不在自己名下）时不给这个入口；两边都没有实例
  // 只会出现在平台方的全量视图里，那时不带实例去查，与原来一样。
  // 接口只收 `instance_key`，行上的 `adapter_key` 没处带
  const milestoneInstanceKey = scope.instance_key || detail?.instance_key || ''
  const canOpenAffection = isMilestone && !detail?.limited

  /**
   * 从记忆条目跳回它所属的好感详情
   *
   * 服务端只认段落编号，由它给出属于这份好感的记录编号 —— 前端不猜：
   * 里程碑与好感记录是两张表，猜一个 id 可能正好是别人的号。
   * 找不到就是「看不到或已不存在」，不做第二种解释（越权在服务端本来就是 404）。
   *
   * 链接带上这一段所属的实例（`useDeepLinkInstance`）：作用域是顶栏切换器的本地状态，
   * 不带的话链接一旦被复制到别处、或在别的实例视图下打开，就会显示「看不到」。
   */
  const openRecordMutation = useMutation({
    mutationFn: async () => {
      if (itemId === null) throw new Error('memory item id is missing')
      return affectionApi.recordOfMilestone(itemId, milestoneInstanceKey)
    },
    onSuccess: data => {
      onClose()
      navigate(withDeepLinkInstance(`/affection?record=${data.record_id}`, detail?.instance_key))
    },
    onError: (error: unknown) =>
      notification.error(
        isNotFoundError(error)
          ? t('detail.milestoneRecordNotFound')
          : memoryErrorMessage(error, {
              notFound: t('detail.milestoneRecordNotFound'),
              fallback: tCommon('messages.operationFailed'),
            })
      ),
  })

  const isLimited = Boolean(detail?.limited)
  // 彻底删除前的连带预览走批量接口，而租户按工作区授权时那个接口只接受删除、冻结、解冻。
  // 能在这里点到彻底删除的行，实例一定在自己名下（不是的话是 `limited`，按钮已经收起），
  // 所以这种范围下换成这一行自己的实例去预览
  const deleteScope: MemoryScopeParams =
    isTenantScoped && isWorkspaceAuthorizedScope(scope) && detail?.instance_key
      ? { instance_key: detail.instance_key, adapter_key: detail.adapter_key || undefined }
      : scope
  // 只靠工作区放行的事件没有能改的东西（标题与叙事都改不了）
  const canEdit = !isSimple && !(isEpisode && isLimited)
  const isDirty =
    detail && canEdit
      ? isEpisode
        ? title !== (detail.title ?? '') || narrativeSummary !== (detail.narrative_summary ?? '')
        : content !== (detail.content ?? '') ||
          summary !== (detail.summary ?? '') ||
          (!isLimited && personsDirty)
      : false

  const isReadOnly = detail ? READ_ONLY_STATUSES.includes(detail.status) : false
  const isActive = detail?.status === 'active'
  const isQuarantined = detail?.status === 'quarantined'
  const isFrozen = Boolean(detail?.is_frozen)
  const isProtected = Boolean(detail?.is_protected)

  const quarantineReason = detail?.quarantine_reason
    ? t(QUARANTINE_REASON_KEYS[detail.quarantine_reason] ?? 'quarantineReason.unknown')
    : '—'

  const partitionLabel =
    detail?.workspace_id === undefined
      ? '—'
      : detail.workspace_id === 0
        ? t('partition.domain')
        : t('partition.workspaceWithId', { id: detail.workspace_id })

  const instanceLabel = detail?.instance_key || detail?.adapter_key || '—'

  const cognitiveLabel = detail?.cognitive_type
    ? t(`cognitive.${detail.cognitive_type}`, { defaultValue: detail.cognitive_type })
    : '—'
  const knowledgeLabel = detail?.knowledge_type
    ? t(`knowledge.${detail.knowledge_type}`, { defaultValue: detail.knowledge_type })
    : '—'

  const renderTrace = () => {
    if (traceQuery.isPending) {
      return (
        <Box sx={{ display: 'flex', justifyContent: 'center', py: 2 }}>
          <CircularProgress size={20} />
        </Box>
      )
    }
    if (traceQuery.isError) {
      return isNotFoundError(traceQuery.error) ? (
        <MemoryNotFoundState compact />
      ) : (
        <QueryErrorState
          error={traceQuery.error}
          onRetry={() => void traceQuery.refetch()}
          compact
        />
      )
    }
    const trace = traceQuery.data
    return (
      <Box sx={{ display: 'flex', flexDirection: 'column', gap: 1 }}>
        {trace?.cross_channel && (
          <Alert severity="info" sx={{ py: 0 }}>
            {t('trace.crossChannel')}
          </Alert>
        )}
        {!trace || trace.messages.length === 0 ? (
          <Typography variant="body2" color="text.secondary">
            {t('trace.empty')}
          </Typography>
        ) : (
          <List dense disablePadding>
            {trace.messages.map(message => (
              <ListItem key={message.db_id} disableGutters divider>
                <ListItemText
                  primary={message.content_preview}
                  secondary={`${message.sender_name || '—'} · ${formatUnixSeconds(message.send_timestamp)}`}
                />
              </ListItem>
            ))}
          </List>
        )}
      </Box>
    )
  }

  const renderParagraphBody = () => {
    if (!detail) return null
    return (
      <>
        <Box sx={{ display: 'flex', flexDirection: 'column', gap: 2 }}>
          <TextField
            label={t('detail.content')}
            value={content}
            onChange={event => setContent(event.target.value)}
            multiline
            minRows={4}
            fullWidth
            size="small"
            disabled={isReadOnly}
          />
          <TextField
            label={t('detail.summary')}
            value={summary}
            onChange={event => setSummary(event.target.value)}
            fullWidth
            size="small"
            disabled={isReadOnly}
          />
          {!isLimited && (
            <Autocomplete
              multiple
              freeSolo
              size="small"
              options={basePersons}
              value={personAccounts}
              disabled={isReadOnly}
              onChange={(_event, next) => setPersonAccounts(next)}
              getOptionLabel={option => {
                const person = detail.persons?.find(item => item.account === option)
                return person?.display_name || option
              }}
              renderInput={params => (
                <TextField
                  {...params}
                  label={t('detail.persons')}
                  helperText={t('detail.personsHelper')}
                  size="small"
                />
              )}
            />
          )}
        </Box>
        <Divider />
        <Box
          sx={{
            display: 'grid',
            gridTemplateColumns: { xs: '1fr', sm: '160px 1fr' },
            columnGap: 2,
            rowGap: 0.75,
            alignItems: 'baseline',
          }}
        >
          <InfoRow label={t('detail.channel')}>
            {detail.origin_channel_name || detail.origin_chat_key || '—'}
          </InfoRow>
          <InfoRow label={t('detail.episode')}>
            {!detail.episode
              ? '—'
              : detail.episode.visible === false
                ? t('groups.hiddenEpisode', { id: detail.episode.id })
                : detail.episode.title || t('groups.untitledEpisode', { id: detail.episode.id })}
          </InfoRow>
          <InfoRow label={t('detail.cognitive')}>{cognitiveLabel}</InfoRow>
          <InfoRow label={t('detail.knowledge')}>{knowledgeLabel}</InfoRow>
          <InfoRow label={t('detail.baseWeight')}>
            {detail.base_weight === undefined ? '—' : String(detail.base_weight)}
          </InfoRow>
          <InfoRow label={t('detail.reinforceCount')}>
            {detail.reinforcement_count === undefined ? '—' : String(detail.reinforcement_count)}
          </InfoRow>
          <InfoRow label={t('detail.blockedHits')}>
            {detail.blocked_round_hits === undefined ? '—' : String(detail.blocked_round_hits)}
          </InfoRow>
          <InfoRow label={t('detail.quarantineReason')}>{quarantineReason}</InfoRow>
          <InfoRow label={t('detail.quarantinedAt')}>
            {formatDateTime(detail.quarantined_at)}
          </InfoRow>
          <InfoRow label={t('detail.partition')}>{partitionLabel}</InfoRow>
          <InfoRow label={t('detail.instance')}>{instanceLabel}</InfoRow>
        </Box>
        {/* 里程碑软删之后这条记忆是只读的，但「跳回好感页」仍要给 ——
            找回关系里程碑的入口就在这里，藏在只读判断后面等于找不回来。 */}
        {(canOpenAffection || !isReadOnly) && (
          <>
            <Divider />
            <Box sx={{ display: 'flex', gap: 1, flexWrap: 'wrap' }}>
              {canOpenAffection && (
                <ActionButton
                  tone="ghost"
                  startIcon={<FavoriteRoundedIcon />}
                  disabled={openRecordMutation.isPending}
                  onClick={() => openRecordMutation.mutate()}
                >
                  {t('detail.openAffection')}
                </ActionButton>
              )}
              {!isReadOnly && (
                <ActionButton
                  tone="ghost"
                  startIcon={<HistoryIcon />}
                  onClick={() => setTraceOpen(previous => !previous)}
                >
                  {t('trace.button')}
                </ActionButton>
              )}
            </Box>
            {!isReadOnly && traceOpen && <Box sx={{ mt: 1 }}>{renderTrace()}</Box>}
          </>
        )}
      </>
    )
  }

  const renderEpisodeBody = () => {
    if (!detail) return null
    // 参与实体与成员段落都只读，后端只列当前身份看得见的；成员段落已按事件时间排好
    const participants = Array.isArray(detail.participant_entities)
      ? detail.participant_entities
      : []
    const members = Array.isArray(detail.paragraphs) ? detail.paragraphs : []
    return (
      <>
        <Box sx={{ display: 'flex', flexDirection: 'column', gap: 2 }}>
          <TextField
            label={t('detail.titleField')}
            value={title}
            onChange={event => setTitle(event.target.value)}
            fullWidth
            size="small"
            disabled={isReadOnly || isLimited}
          />
          <TextField
            label={t('detail.narrativeSummary')}
            value={narrativeSummary}
            onChange={event => setNarrativeSummary(event.target.value)}
            multiline
            minRows={4}
            fullWidth
            size="small"
            disabled={isReadOnly || isLimited}
          />
          {participants.length > 0 && (
            <Box>
              <Typography variant="caption" color="text.secondary">
                {t('detail.participants')}
              </Typography>
              <Stack direction="row" spacing={0.75} flexWrap="wrap" useFlexGap sx={{ mt: 0.5 }}>
                {participants.map(participant => (
                  <Chip
                    key={participant.id}
                    size="small"
                    label={participant.name || `#${participant.id}`}
                    sx={CHIP_VARIANTS.base(true)}
                  />
                ))}
              </Stack>
            </Box>
          )}
          {members.length > 0 && (
            <Box>
              <Typography variant="caption" color="text.secondary">
                {t('detail.timeline')}
              </Typography>
              <Box sx={{ display: 'flex', flexDirection: 'column', gap: 0.75, mt: 0.5 }}>
                {members.map(member => (
                  <Box key={member.id} sx={{ minWidth: 0 }}>
                    {member.event_time && (
                      <Typography variant="caption" color="text.secondary" display="block">
                        {formatDateTime(member.event_time)}
                      </Typography>
                    )}
                    <Typography variant="body2" noWrap title={member.summary}>
                      {member.summary || `#${member.id}`}
                    </Typography>
                  </Box>
                ))}
              </Box>
            </Box>
          )}
        </Box>
        <Divider />
        <Box
          sx={{
            display: 'grid',
            gridTemplateColumns: { xs: '1fr', sm: '160px 1fr' },
            columnGap: 2,
            rowGap: 0.75,
            alignItems: 'baseline',
          }}
        >
          <InfoRow label={t('detail.timeRange')}>
            {formatDateTime(detail.time_start)} – {formatDateTime(detail.time_end)}
          </InfoRow>
          <InfoRow label={t('detail.channel')}>
            {detail.origin_chat_key || '—'}
          </InfoRow>
          <InfoRow label={t('detail.blockedHits')}>
            {detail.blocked_round_hits === undefined ? '—' : String(detail.blocked_round_hits)}
          </InfoRow>
          <InfoRow label={t('detail.quarantineReason')}>{quarantineReason}</InfoRow>
          <InfoRow label={t('detail.quarantinedAt')}>
            {formatDateTime(detail.quarantined_at)}
          </InfoRow>
          <InfoRow label={t('detail.partition')}>{partitionLabel}</InfoRow>
          <InfoRow label={t('detail.instance')}>{instanceLabel}</InfoRow>
        </Box>
      </>
    )
  }

  const formatWeight = (value: number | undefined) =>
    value === undefined ? '—' : value.toFixed(2)

  /** 关系的主语 / 宾语：名字为空（实体不在或看不见）时只剩编号 */
  const renderEntityRef = (name: string | undefined, entityId: number | undefined) => (
    <>
      {name || '—'}
      {entityId !== undefined && (
        <Typography component="span" variant="caption" color="text.secondary" sx={{ ml: 0.75 }}>
          #{entityId}
        </Typography>
      )}
    </>
  )

  const infoGridSx = {
    display: 'grid',
    gridTemplateColumns: { xs: '1fr', sm: '160px 1fr' },
    columnGap: 2,
    rowGap: 0.75,
    alignItems: 'baseline',
  }

  const renderRelationBody = () => {
    if (!detail) return null
    return (
      <Box sx={infoGridSx}>
        <InfoRow label={t('detail.subject')}>
          {renderEntityRef(detail.subject_name, detail.subject_entity_id)}
        </InfoRow>
        <InfoRow label={t('detail.predicate')}>{detail.predicate || '—'}</InfoRow>
        <InfoRow label={t('detail.object')}>
          {renderEntityRef(detail.object_name, detail.object_entity_id)}
        </InfoRow>
        <InfoRow label={t('detail.effectiveWeight')}>
          {formatWeight(detail.effective_weight)}
        </InfoRow>
        <InfoRow label={t('detail.baseWeight')}>{formatWeight(detail.base_weight)}</InfoRow>
        <InfoRow label={t('detail.cognitive')}>{cognitiveLabel}</InfoRow>
        <InfoRow label={t('detail.sourceParagraph')}>
          {detail.paragraph_id ? `#${detail.paragraph_id}` : '—'}
        </InfoRow>
        <InfoRow label={t('detail.partition')}>{partitionLabel}</InfoRow>
        <InfoRow label={t('detail.instance')}>{instanceLabel}</InfoRow>
      </Box>
    )
  }

  const renderEntityBody = () => {
    if (!detail) return null
    const aliases = Array.isArray(detail.aliases)
      ? detail.aliases.filter(alias => typeof alias === 'string' && alias.trim() !== '')
      : []
    return (
      <Box sx={infoGridSx}>
        <InfoRow label={t('detail.entityName')}>{detail.name || '—'}</InfoRow>
        <InfoRow label={t('detail.canonicalName')}>{detail.canonical_name || '—'}</InfoRow>
        <InfoRow label={t('detail.entityType')}>
          {detail.entity_type
            ? t(`graph.entityType.${detail.entity_type}`, { defaultValue: detail.entity_type })
            : '—'}
        </InfoRow>
        <InfoRow label={t('detail.aliases')}>
          {aliases.length > 0 ? aliases.join(' · ') : '—'}
        </InfoRow>
        <InfoRow label={t('detail.appearances')}>
          {detail.appearance_count === undefined
            ? '—'
            : detail.appearance_count.toLocaleString()}
        </InfoRow>
        <InfoRow label={t('detail.partition')}>{partitionLabel}</InfoRow>
        <InfoRow label={t('detail.instance')}>{instanceLabel}</InfoRow>
      </Box>
    )
  }

  const weightButtons = (
    <>
      <SimpleTooltip title={t('actions.reinforce')}>
        <IconActionButton
          size="small"
          disabled={actionMutation.isPending}
          onClick={() => actionMutation.mutate('reinforce')}
          aria-label={t('actions.reinforce')}
        >
          <TrendingUpIcon fontSize="small" />
        </IconActionButton>
      </SimpleTooltip>
      <SimpleTooltip title={t('actions.demote')}>
        <IconActionButton
          size="small"
          disabled={actionMutation.isPending}
          onClick={() => actionMutation.mutate('demote')}
          aria-label={t('actions.demote')}
        >
          <TrendingDownIcon fontSize="small" />
        </IconActionButton>
      </SimpleTooltip>
    </>
  )

  const renderActions = () => {
    if (!detail) return undefined

    // 实体与关系：没有保存，也不给彻底删除；失活之后只能看
    if (isSimple) {
      return (
        <Box
          sx={{ display: 'flex', width: '100%', alignItems: 'center', gap: 1, flexWrap: 'wrap' }}
        >
          {isActive && (
            <Box sx={{ display: 'flex', alignItems: 'center', gap: 0.5, flexWrap: 'wrap' }}>
              {isRelation && weightButtons}
              <ActionButton
                tone="ghost"
                size="small"
                startIcon={<DeleteOutlineIcon />}
                onClick={() => setConfirmMode('soft')}
              >
                {t('actions.delete')}
              </ActionButton>
            </Box>
          )}
          <Box sx={{ flex: 1 }} />
          <ActionButton tone="ghost" onClick={onClose}>
            {tCommon('actions.close')}
          </ActionButton>
        </Box>
      )
    }

    if (isReadOnly) {
      return (
        <Box
          sx={{ display: 'flex', width: '100%', alignItems: 'center', gap: 1, flexWrap: 'wrap' }}
        >
          {!isLimited && (
            <ActionButton
              tone="danger"
              startIcon={<DeleteForeverIcon />}
              onClick={() => setConfirmMode('hard')}
            >
              {t('actions.hardDelete')}
            </ActionButton>
          )}
          <Box sx={{ flex: 1 }} />
          <ActionButton tone="ghost" onClick={onClose}>
            {tCommon('actions.close')}
          </ActionButton>
        </Box>
      )
    }

    return (
      <Box sx={{ display: 'flex', width: '100%', alignItems: 'center', gap: 1, flexWrap: 'wrap' }}>
        <Box sx={{ display: 'flex', alignItems: 'center', gap: 0.5, flexWrap: 'wrap' }}>
          {!isEpisode && (
            <>
              <SimpleTooltip title={t(isFrozen ? 'actions.unfreeze' : 'actions.freeze')}>
                <IconActionButton
                  size="small"
                  disabled={actionMutation.isPending}
                  onClick={() => actionMutation.mutate(isFrozen ? 'unfreeze' : 'freeze')}
                  aria-label={t(isFrozen ? 'actions.unfreeze' : 'actions.freeze')}
                >
                  {isFrozen ? <RestoreIcon fontSize="small" /> : <AcUnitIcon fontSize="small" />}
                </IconActionButton>
              </SimpleTooltip>
              <SimpleTooltip title={t(isProtected ? 'actions.unprotect' : 'actions.protect')}>
                <IconActionButton
                  size="small"
                  disabled={actionMutation.isPending}
                  onClick={() => actionMutation.mutate(isProtected ? 'unprotect' : 'protect')}
                  aria-label={t(isProtected ? 'actions.unprotect' : 'actions.protect')}
                >
                  {isProtected ? (
                    <GppBadIcon fontSize="small" />
                  ) : (
                    <GppGoodIcon fontSize="small" />
                  )}
                </IconActionButton>
              </SimpleTooltip>
              {weightButtons}
            </>
          )}
          {isActive && !isLimited && (
            <ActionButton
              tone="ghost"
              size="small"
              startIcon={<BlockIcon />}
              disabled={actionMutation.isPending}
              onClick={() => actionMutation.mutate('quarantine')}
            >
              {t('actions.quarantine')}
            </ActionButton>
          )}
          {isQuarantined && !isLimited && (
            <ActionButton
              tone="ghost"
              size="small"
              startIcon={<RestoreIcon />}
              disabled={actionMutation.isPending}
              onClick={() => actionMutation.mutate('restore')}
            >
              {t('actions.restore')}
            </ActionButton>
          )}
          {(isActive || isQuarantined) && (
            <ActionButton
              tone="ghost"
              size="small"
              startIcon={<DeleteOutlineIcon />}
              onClick={() => setConfirmMode('soft')}
            >
              {t('actions.delete')}
            </ActionButton>
          )}
          {!isLimited && (
            <ActionButton
              tone="ghost"
              size="small"
              startIcon={<DeleteForeverIcon />}
              onClick={() => setConfirmMode('hard')}
            >
              {t('actions.hardDelete')}
            </ActionButton>
          )}
        </Box>

        <Box sx={{ flex: 1 }} />
        {canEdit ? (
          <>
            <ActionButton tone="ghost" onClick={onClose} disabled={saveMutation.isPending}>
              {tCommon('actions.cancel')}
            </ActionButton>
            <ActionButton
              tone="primary"
              disabled={!isDirty || saveMutation.isPending}
              onClick={() => saveMutation.mutate()}
            >
              {t('actions.save')}
            </ActionButton>
          </>
        ) : (
          <ActionButton tone="ghost" onClick={onClose}>
            {tCommon('actions.close')}
          </ActionButton>
        )}
      </Box>
    )
  }

  const renderContent = () => {
    if (detailQuery.isPending) {
      return (
        <Box sx={{ display: 'flex', justifyContent: 'center', py: 4 }}>
          <CircularProgress size={24} />
        </Box>
      )
    }
    if (isNotFoundError(detailQuery.error)) {
      return <MemoryNotFoundState />
    }
    if (detailQuery.isError) {
      return (
        <QueryErrorState
          error={detailQuery.error}
          onRetry={() => void detailQuery.refetch()}
        />
      )
    }
    if (!detail) {
      return <MemoryNotFoundState />
    }

    return (
      <Box sx={{ display: 'flex', flexDirection: 'column', gap: 2, pt: 1 }}>
        {isLimited && (
          <Typography variant="caption" color="text.secondary">
            {t('detail.limitedNote')}
          </Typography>
        )}
        <Stack direction="row" spacing={1} alignItems="center" sx={{ flexWrap: 'wrap' }}>
          {/* 实体与关系只有两态：详情接口把失活报成 `deleted`，这里与列表同一个说法 */}
          <MemoryStatusChip
            status={isSimple && detail.status === 'deleted' ? 'inactive' : detail.status}
          />
          <MemoryFlagChips isFrozen={detail.is_frozen} isProtected={detail.is_protected} />
          {detail.is_sensitive && <MemorySensitiveChip />}
        </Stack>
        {isEpisode
          ? renderEpisodeBody()
          : isRelation
            ? renderRelationBody()
            : isEntity
              ? renderEntityBody()
              : renderParagraphBody()}
      </Box>
    )
  }

  const dialogTitle = isEpisode
    ? t('detail.episodeTitle')
    : isRelation
      ? t('detail.relationTitle')
      : isEntity
        ? t('detail.entityTitle')
        : t('detail.title')

  return (
    <NekroDialog
      open={itemId !== null}
      onClose={onClose}
      title={dialogTitle}
      maxWidth="md"
      actions={renderActions()}
    >
      {renderContent()}
      {confirmMode && itemId !== null && (
        <DeleteConfirmDialog
          open
          memoryType={memoryType}
          itemId={itemId}
          hard={confirmMode === 'hard'}
          scope={deleteScope}
          onClose={() => setConfirmMode(null)}
          onDeleted={() => {
            setConfirmMode(null)
            onChanged()
            onClose()
          }}
        />
      )}
    </NekroDialog>
  )
}
