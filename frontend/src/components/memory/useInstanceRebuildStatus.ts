import { useEffect, useRef } from 'react'
import { useQuery, useQueryClient } from '@tanstack/react-query'
import {
  memoryApi,
  type InstanceRebuildScopeParams,
  type InstanceRebuildStatus,
} from '../../services/api/memory'
import { rebuildPollBackoff } from './rebuildPolling'

/**
 * 某一个实例的重建进度
 *
 * 「记忆」页页头的按钮与重建对话框看的是同一份状态，所以共用一个查询键；键不以
 * `memory` 开头，列表刷新（让 `['memory']` 失效）不会顺带把它也重取一遍。
 *
 * `watch` 表示「这一处负责盯着它」：只有盯着的那一处在任务运行时每 2 秒轮询，也只有它在
 * 任务从运行变成结束的那一刻让 `['memory']` 开头的查询失效。同一时刻只该有一处盯着
 * （对话框开着时是对话框，关着时是页头按钮），否则请求与刷新都会翻倍。
 */

export const INSTANCE_REBUILD_POLL_MS = 2000

export const instanceRebuildStatusKey = (params: InstanceRebuildScopeParams) =>
  ['memory-instance-rebuild-status', params.adapter_key, params.instance_key] as const

export function useInstanceRebuildStatus(
  params: InstanceRebuildScopeParams,
  { enabled, watch }: { enabled: boolean; watch: boolean }
) {
  const queryClient = useQueryClient()
  const ready = enabled && params.instance_key !== '' && params.adapter_key !== ''

  const query = useQuery<InstanceRebuildStatus>({
    queryKey: instanceRebuildStatusKey(params),
    queryFn: () => memoryApi.getInstanceRebuildStatus(params),
    enabled: ready,
    retry: false,
    // 出错时退避、查不到时停（见 `rebuildPollBackoff`），不拿一份过时的「进行中」一直轮询
    refetchInterval: current =>
      watch && current.state.data?.is_running
        ? rebuildPollBackoff(current.state, INSTANCE_REBUILD_POLL_MS) ?? INSTANCE_REBUILD_POLL_MS
        : false,
  })

  // 重建是后台任务：它跑完（或中途停下）的那一刻库里的内容才定下来，这时列表、图谱、统计一起刷新。
  // 记下是哪个实例在跑：换了实例不算「跑完了」
  const isRunning = Boolean(query.data?.is_running)
  const lastSeen = useRef({ key: '', running: false })
  const key = `${params.adapter_key}/${params.instance_key}`
  useEffect(() => {
    const previous = lastSeen.current
    if (watch && previous.key === key && previous.running && !isRunning) {
      void queryClient.invalidateQueries({ queryKey: ['memory'] })
    }
    lastSeen.current = { key, running: isRunning }
  }, [key, isRunning, queryClient, watch])

  return query
}
