import { useMemo, useState } from 'react'
import {
  Alert,
  Box,
  Checkbox,
  CircularProgress,
  Dialog,
  DialogActions,
  DialogContent,
  DialogTitle,
  FormControl,
  InputLabel,
  MenuItem,
  Select,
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
  type DedupPair,
  type DedupScanResponse,
  type MemoryScopeParams,
} from '../../services/api/memory'
import { BORDER_RADIUS } from '../../theme/variants'
import MemoryNotFoundState from './MemoryNotFoundState'
import { memoryErrorMessage } from './errorMessage'
import { formatDateTime } from './format'

/**
 * 清理已存进库里的近重复
 *
 * 沉淀在写入时就会把近重复的较不具体的一段转进隔离区，但那之前已经存在的那些没有工具清。
 * 这个对话框扫一遍选定的频道，把「同一件事记了两遍」成对列出来：每对左「保留」右「隔离」，
 * 默认勾上，确认后把勾到的那几条转进隔离区（可以在隔离区里放回）。
 *
 * 门槛改了立刻重扫：扫描只读，代价只是一次向量查询；拿旧门槛的结果去执行等于用一份过时的
 * 预览改库。执行时后端还会逐对按沉淀同一份判据重新校验，列表过期也不会改错。
 */

export interface DedupScanDialogProps {
  open: boolean
  onClose: () => void
  chatKey: string
  /** 频道名；没有时显示 `chatKey` */
  channelName?: string
  /** 页面作用域；只用其中的实例与域（工作区去掉），与后端「按频道清理」同一套可见范围 */
  scope: MemoryScopeParams
  /**
   * 记忆域分区开没开（筛选项接口给的）。`false` 时不扫：候选只看域记忆，闸关时恒为 0 条，
   * 显示成「没有近重复」会让人以为已经扫干净了，这里直接说明原因。不知道时（`undefined`）照常扫，
   * 后端闸关时会报错说明原因
   */
  domainScopeEnabled?: boolean
}

// 门槛都是「同一件事换了个说法」已经很像的区间；更低会把不同的事也配成对，更高则几乎扫不出来
const THRESHOLDS = [0.88, 0.9, 0.92, 0.95] as const

const pairKey = (pair: DedupPair) => `${pair.keep.id}-${pair.drop.id}`

function CenteredSpinner() {
  return (
    <Box sx={{ display: 'flex', justifyContent: 'center', py: 3 }}>
      <CircularProgress size={24} />
    </Box>
  )
}

/** 一段正文摘要：类型、时间与正文；受保护 / 冻结标出来，因为这两类不会被判为「去掉」 */
function PreviewCard({
  item,
  tone,
  label,
}: {
  item: DedupPair['keep']
  tone: 'keep' | 'drop'
  label: string
}) {
  const theme = useTheme()
  const { t } = useTranslation('memory')
  const color = tone === 'keep' ? theme.palette.success.main : theme.palette.warning.main
  return (
    <Box
      sx={{
        flex: 1,
        minWidth: 0,
        p: 1,
        borderRadius: BORDER_RADIUS.DEFAULT,
        backgroundColor: alpha(color, 0.06),
        border: `1px solid ${alpha(color, 0.2)}`,
      }}
    >
      <Stack direction="row" spacing={0.5} alignItems="center" sx={{ mb: 0.5 }}>
        <Box
          component="span"
          sx={{
            px: 0.5,
            borderRadius: BORDER_RADIUS.SMALL,
            fontSize: 11,
            color,
            backgroundColor: alpha(color, 0.12),
          }}
        >
          {label}
        </Box>
        <Typography variant="caption" color="text.secondary" noWrap>
          {item.knowledge_type}
        </Typography>
        <Typography variant="caption" color="text.secondary" noWrap sx={{ ml: 'auto' }}>
          {formatDateTime(item.create_time)}
        </Typography>
      </Stack>
      <Typography
        variant="body2"
        sx={{ whiteSpace: 'pre-wrap', wordBreak: 'break-word', maxHeight: 96, overflow: 'hidden' }}
      >
        {item.content}
      </Typography>
      {(item.is_protected || item.is_frozen) && (
        <Typography variant="caption" color="text.secondary">
          {[
            item.is_protected ? t('dedup.flags.protected') : '',
            item.is_frozen ? t('dedup.flags.frozen') : '',
          ]
            .filter(Boolean)
            .join(' · ')}
        </Typography>
      )}
    </Box>
  )
}

export default function DedupScanDialog({
  open,
  onClose,
  chatKey,
  channelName,
  scope,
  domainScopeEnabled,
}: DedupScanDialogProps) {
  const theme = useTheme()
  const queryClient = useQueryClient()
  const notification = useNotification()
  const { t } = useTranslation('memory')
  const { t: tCommon } = useTranslation('common')

  // `null` = 用服务端的默认门槛；扫描返回后再显示实际用的那个
  const [threshold, setThreshold] = useState<number | null>(null)
  // 记「用户取消了哪些对」而不是「勾了哪些对」：列表随时可能被重扫（执行之后、页头的频道
  // 重建跑完时让 ['memory'] 失效），记勾选就得在新结果到来时整体重置，用户刚取消的几对会被
  // 悄悄重新勾上。记取消则只有新出现的对默认勾上，取消过的仍是取消
  const [deselected, setDeselected] = useState<Set<string>>(() => new Set())
  const [confirmOpen, setConfirmOpen] = useState(false)

  // 去掉工作区：工作区筛选会把域记忆（workspace_id = 0）一起筛掉，扫描就没东西可比了。
  // 域（实例组）要留着：组视图下选到的可能是组内另一个实例的频道，只按顶栏实例扫会扫出 0 条
  const dedupScope = useMemo<MemoryScopeParams>(
    () => ({ instance_key: scope.instance_key, adapter_key: scope.adapter_key, domain: scope.domain }),
    [scope.instance_key, scope.adapter_key, scope.domain]
  )

  const scanQuery = useQuery<DedupScanResponse>({
    queryKey: ['memory', 'dedup-scan', chatKey, threshold, dedupScope],
    queryFn: () =>
      memoryApi.scanDuplicates({
        chat_key: chatKey,
        min_score: threshold ?? undefined,
        ...dedupScope,
      }),
    enabled: open && chatKey !== '' && domainScopeEnabled !== false,
    retry: false,
    staleTime: 0,
    gcTime: 0,
    refetchOnWindowFocus: false,
  })
  const result = scanQuery.data
  const effectiveThreshold = threshold ?? result?.min_score ?? 0.92
  // 配置里的默认门槛可能不在下拉的几档里：把它补进选项，否则选择框会显示空白
  const thresholdOptions = useMemo(() => {
    const values: number[] = [...THRESHOLDS]
    if (!values.includes(effectiveThreshold)) {
      values.push(effectiveThreshold)
    }
    return values.sort((left, right) => left - right)
  }, [effectiveThreshold])

  // 勾选由「当前列表 − 用户取消过的」算出来：上一轮的 key 对不上新列表时自然不参与计数
  const selectedPairs = useMemo(
    () => (result?.pairs ?? []).filter(pair => !deselected.has(pairKey(pair))),
    [result, deselected]
  )

  // 换了门槛就是另一份列表，之前的取消不再作数
  const changeThreshold = (value: number) => {
    setThreshold(value)
    setDeselected(new Set())
  }

  const applyMutation = useMutation({
    mutationFn: () =>
      memoryApi.applyDuplicates(
        {
          chat_key: chatKey,
          pairs: selectedPairs.map(pair => ({ keep_id: pair.keep.id, drop_id: pair.drop.id })),
        },
        dedupScope
      ),
    onSuccess: data => {
      notification.success(
        t('dedup.applied', {
          applied: data.applied,
          skipped: data.skipped,
        })
      )
      // 列表、图谱与隔离区一起刷新；扫描结果也在这之后重取一遍
      void queryClient.invalidateQueries({ queryKey: ['memory'] })
      void scanQuery.refetch()
    },
    onError: (error: unknown) =>
      notification.error(
        memoryErrorMessage(error, {
          notFound: t('errors.notFoundHint'),
          fallback: t('dedup.applyFailed'),
        })
      ),
  })

  const toggle = (pair: DedupPair) => {
    setDeselected(current => {
      const next = new Set(current)
      const key = pairKey(pair)
      if (next.has(key)) next.delete(key)
      else next.add(key)
      return next
    })
  }

  const renderBody = () => {
    if (domainScopeEnabled === false) {
      return (
        <Alert severity="warning" sx={{ py: 0 }}>
          {t('dedup.domainScopeDisabled')}
        </Alert>
      )
    }
    if (scanQuery.isPending) return <CenteredSpinner />
    if (scanQuery.isError) {
      return isNotFoundError(scanQuery.error) ? (
        <MemoryNotFoundState compact />
      ) : (
        <QueryErrorState error={scanQuery.error} onRetry={() => void scanQuery.refetch()} compact />
      )
    }
    if (!result) return <CenteredSpinner />
    return (
      <Stack spacing={1.5}>
        <Stack direction="row" spacing={1} alignItems="center" flexWrap="wrap" useFlexGap>
          <FormControl size="small" sx={{ minWidth: 140 }}>
            <InputLabel id="dedup-threshold-label">{t('dedup.threshold.label')}</InputLabel>
            <Select
              labelId="dedup-threshold-label"
              label={t('dedup.threshold.label')}
              value={effectiveThreshold}
              onChange={event => changeThreshold(Number(event.target.value))}
            >
              {thresholdOptions.map(value => (
                <MenuItem key={value} value={value}>
                  {value.toFixed(2)}
                </MenuItem>
              ))}
            </Select>
          </FormControl>
          <Typography variant="caption" color="text.secondary">
            {t('dedup.scanned', { scanned: result.scanned, pairs: result.pairs.length })}
          </Typography>
        </Stack>

        {result.truncated && (
          <Alert severity="info" sx={{ py: 0 }}>
            {t('dedup.truncated')}
          </Alert>
        )}

        {result.pairs.length === 0 ? (
          <Box sx={{ py: 4, textAlign: 'center' }}>
            <Typography variant="body2" color="text.secondary">
              {t('dedup.empty')}
            </Typography>
          </Box>
        ) : (
          <Stack spacing={1}>
            {result.pairs.map(pair => {
              const key = pairKey(pair)
              const checked = !deselected.has(key)
              return (
                <Box
                  key={key}
                  sx={{
                    display: 'flex',
                    alignItems: 'flex-start',
                    gap: 1,
                    p: 1,
                    borderRadius: BORDER_RADIUS.DEFAULT,
                    border: `1px solid ${alpha(theme.palette.text.primary, 0.12)}`,
                  }}
                >
                  <Checkbox
                    size="small"
                    checked={checked}
                    onChange={() => toggle(pair)}
                    inputProps={{ 'aria-label': t('dedup.selectPair', { score: pair.score.toFixed(3) }) }}
                  />
                  <Stack direction={{ xs: 'column', sm: 'row' }} spacing={1} sx={{ flex: 1, minWidth: 0 }}>
                    <PreviewCard item={pair.keep} tone="keep" label={t('dedup.keep')} />
                    <PreviewCard item={pair.drop} tone="drop" label={t('dedup.drop')} />
                  </Stack>
                  <Box sx={{ alignSelf: 'center', minWidth: 52, textAlign: 'right' }}>
                    <Typography
                      variant="body2"
                      sx={{ fontVariantNumeric: 'tabular-nums', fontWeight: 600 }}
                    >
                      {pair.score.toFixed(3)}
                    </Typography>
                    <Typography variant="caption" color="text.secondary">
                      {t('dedup.score')}
                    </Typography>
                  </Box>
                </Box>
              )
            })}
          </Stack>
        )}
      </Stack>
    )
  }

  const canApply = domainScopeEnabled !== false && selectedPairs.length > 0 && !applyMutation.isPending

  return (
    <>
      <Dialog
        open={open}
        onClose={onClose}
        maxWidth="md"
        fullWidth
        TransitionProps={{
          onExited: () => {
            setThreshold(null)
            setDeselected(new Set())
          },
        }}
      >
        <DialogTitle>
          {t('dedup.title')}
          <Typography component="span" variant="body2" color="text.secondary" noWrap sx={{ display: 'block' }}>
            {channelName || chatKey}
          </Typography>
        </DialogTitle>
        <DialogContent>{renderBody()}</DialogContent>
        <DialogActions>
          <ActionButton tone="secondary" onClick={onClose}>
            {tCommon('actions.close')}
          </ActionButton>
          <ActionButton tone="danger" disabled={!canApply} onClick={() => setConfirmOpen(true)}>
            {applyMutation.isPending ? t('dedup.applying') : t('dedup.apply', { count: selectedPairs.length })}
          </ActionButton>
        </DialogActions>
      </Dialog>

      <Dialog open={confirmOpen} onClose={() => setConfirmOpen(false)} maxWidth="xs" fullWidth>
        <DialogTitle>{t('dedup.confirmTitle')}</DialogTitle>
        <DialogContent>
          <Typography variant="body2">{t('dedup.confirmBody', { count: selectedPairs.length })}</Typography>
        </DialogContent>
        <DialogActions>
          <ActionButton tone="secondary" onClick={() => setConfirmOpen(false)}>
            {tCommon('actions.cancel')}
          </ActionButton>
          <ActionButton
            tone="danger"
            disabled={applyMutation.isPending}
            onClick={() => {
              setConfirmOpen(false)
              applyMutation.mutate()
            }}
          >
            {t('dedup.confirmAction', { count: selectedPairs.length })}
          </ActionButton>
        </DialogActions>
      </Dialog>
    </>
  )
}
