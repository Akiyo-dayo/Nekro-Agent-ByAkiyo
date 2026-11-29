import { useEffect, useRef } from 'react'
import { useQuery, useQueryClient } from '@tanstack/react-query'
import { memoryApi, type ChannelRebuildStatus } from '../../services/api/memory'
import { rebuildPollBackoff } from './rebuildPolling'

/**
 * 某一个频道的重建进度
 *
 * 「记忆」页页头的按钮与重建对话框看的是同一份状态，所以共用一个查询键；键不以
 * `memory` 开头，列表刷新（让 `['memory']` 失效）不会顺带把它也重取一遍。
 *
 * `watch` 表示「这一处负责盯着它」：只有盯着的那一处在任务运行时每 2 秒轮询，也只有它在
 * 任务从运行变成结束的那一刻让 `['memory']` 开头的查询失效。同一时刻只该有一处盯着
 * （对话框开着时是对话框，关着时是页头按钮），否则请求与刷新都会翻倍。
 */

export const CHANNEL_REBUILD_POLL_MS = 2000

export const channelRebuildStatusKey = (chatKey: string) =>
  ['memory-channel-rebuild-status', chatKey] as const

export function useChannelRebuildStatus(
  chatKey: string,
  { enabled, watch }: { enabled: boolean; watch: boolean }
) {
  const queryClient = useQueryClient()

  const query = useQuery<ChannelRebuildStatus>({
    queryKey: channelRebuildStatusKey(chatKey),
    queryFn: () => memoryApi.getChannelRebuildStatus(chatKey),
    enabled: enabled && chatKey !== '',
    retry: false,
    // 出错时退避、查不到时停（见 `rebuildPollBackoff`），不拿一份过时的「进行中」一直轮询
    refetchInterval: current =>
      watch && current.state.data?.is_running
        ? rebuildPollBackoff(current.state, CHANNEL_REBUILD_POLL_MS) ?? CHANNEL_REBUILD_POLL_MS
        : false,
  })

  // 重建是后台任务：它跑完（或中途停下）的那一刻库里的内容才定下来，这时列表、图谱、统计一起刷新。
  // 记下是哪个频道在跑：换了频道不算「跑完了」
  const isRunning = Boolean(query.data?.is_running)
  const lastSeen = useRef({ chatKey, running: false })
  useEffect(() => {
    const previous = lastSeen.current
    if (watch && previous.chatKey === chatKey && previous.running && !isRunning) {
      void queryClient.invalidateQueries({ queryKey: ['memory'] })
    }
    lastSeen.current = { chatKey, running: isRunning }
  }, [chatKey, isRunning, queryClient, watch])

  return query
}
