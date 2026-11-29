import { useEffect, useMemo, useRef, useState } from 'react'
import { useQuery, useQueryClient } from '@tanstack/react-query'
import {
  chatChannelApi,
  type ChannelDirectoryEntry,
  type ChannelListStreamEvent,
} from '../services/api/chat-channel'
import { CHANNEL_DIRECTORY_KEY, CHAT_CHANNEL_LIST_KEY } from '../pages/chat-channel/queryKeys'

export type { ChannelDirectoryEntry }

export interface ChannelDirectoryState {
  channels: ChannelDirectoryEntry[]
  channelMap: Map<string, ChannelDirectoryEntry>
  isLoading: boolean
}

function applyChannelStreamEvent(
  channels: ChannelDirectoryEntry[],
  event: ChannelListStreamEvent,
): ChannelDirectoryEntry[] {
  const next = [...channels]
  const index = next.findIndex(channel => channel.chat_key === event.chat_key)
  const hasCustomChannelName = Object.prototype.hasOwnProperty.call(event, 'custom_channel_name')

  if (event.event_type === 'deleted') {
    if (index >= 0) {
      next.splice(index, 1)
    }
    return next
  }

  if (index >= 0) {
    const updated = {
      ...next[index],
      channel_name: event.channel_name ?? next[index].channel_name,
      custom_channel_name: hasCustomChannelName ? event.custom_channel_name ?? null : next[index].custom_channel_name,
      is_active: event.is_active ?? next[index].is_active,
      status: event.status ?? next[index].status,
    }
    next.splice(index, 1)
    next.unshift(updated)
    return next
  }

  if (event.event_type === 'created') {
    next.unshift({
      id: 0,
      chat_key: event.chat_key,
      channel_name: event.channel_name ?? null,
      custom_channel_name: hasCustomChannelName ? event.custom_channel_name ?? null : null,
      is_active: event.is_active ?? true,
      status: event.status ?? 'active',
      chat_type: '',
    })
    return next
  }

  return next
}

/**
 * 频道流事件触发的重新取数要合并、限频
 *
 * 后端每收发一条消息都会推一条 `updated`（`message_service` 里更新频道状态时发），几个实例
 * 一起聊的时候差不多每秒一条。原来每条事件都让目录和频道管理列表各重取一次，只开一个标签页
 * `GET /chat-channel/directory` 十分钟就是五百多次。
 *
 * - 目录：已知频道的 `updated` / `activated` / `deactivated` 在本地已经按事件打好补丁，不必
 *   重取；只有新建、删除或没见过的频道（本地补不全：缺 `chat_type` 等）才需要，且合并成一次。
 * - 频道管理列表（只在那一页开着时才真的发请求）：新建 / 删除几秒内刷新；普通状态更新攒着，
 *   按固定间隔最多刷新一次，排序与计数稍晚几十秒可以接受。
 * - 页面在后台时不刷新，切回来再补一次。
 */
export const DIRECTORY_REFETCH_DELAY_MS = 3_000
export const CHANNEL_LIST_REFETCH_INTERVAL_MS = 30_000

function needsDirectoryRefetch(
  channels: ChannelDirectoryEntry[],
  event: ChannelListStreamEvent,
  unknownAlreadyRequested: Set<string>
): boolean {
  if (event.event_type === 'created' || event.event_type === 'deleted') return true
  if (channels.some(channel => channel.chat_key === event.chat_key)) return false
  // 目录里查不到的频道只为它重取一次：重取后仍然没有（目录不收它），再来事件也不再重取，
  // 否则这个频道每说一句话目录就重取一遍，又回到原来的轮询
  if (unknownAlreadyRequested.has(event.chat_key)) return false
  unknownAlreadyRequested.add(event.chat_key)
  return true
}

export function useChannelDirectory(): ChannelDirectoryState {
  const queryClient = useQueryClient()
  const [channels, setChannels] = useState<ChannelDirectoryEntry[]>([])
  const channelsRef = useRef<ChannelDirectoryEntry[]>([])

  const { data, isLoading } = useQuery({
    queryKey: [CHANNEL_DIRECTORY_KEY],
    queryFn: () => chatChannelApi.getDirectory(),
    staleTime: 5 * 60 * 1000,
  })

  useEffect(() => {
    if (!data) return
    channelsRef.current = data
    setChannels(data)
  }, [data])

  useEffect(() => {
    let directoryDirty = false
    let listDirty = false
    let directoryTimer: number | null = null
    let listTimer: number | null = null
    let listTimerIsSoon = false
    const unknownAlreadyRequested = new Set<string>()

    const flushDirectory = () => {
      directoryTimer = null
      if (!directoryDirty || document.hidden) return
      directoryDirty = false
      void queryClient.invalidateQueries({ queryKey: [CHANNEL_DIRECTORY_KEY] })
    }
    const flushList = () => {
      listTimer = null
      if (!listDirty || document.hidden) return
      listDirty = false
      void queryClient.invalidateQueries({ queryKey: [CHAT_CHANNEL_LIST_KEY] })
    }
    const scheduleDirectory = () => {
      directoryDirty = true
      if (directoryTimer === null) directoryTimer = window.setTimeout(flushDirectory, DIRECTORY_REFETCH_DELAY_MS)
    }
    const scheduleList = (soon: boolean) => {
      listDirty = true
      if (soon && !listTimerIsSoon && listTimer !== null) {
        window.clearTimeout(listTimer)
        listTimer = null
      }
      if (listTimer === null) {
        listTimerIsSoon = soon
        listTimer = window.setTimeout(flushList, soon ? DIRECTORY_REFETCH_DELAY_MS : CHANNEL_LIST_REFETCH_INTERVAL_MS)
      }
    }
    const handleVisibility = () => {
      if (document.hidden) return
      if (directoryDirty && directoryTimer === null) flushDirectory()
      if (listDirty && listTimer === null) flushList()
    }

    const cancel = chatChannelApi.streamChannels((event) => {
      const structural = needsDirectoryRefetch(channelsRef.current, event, unknownAlreadyRequested)
      channelsRef.current = applyChannelStreamEvent(channelsRef.current, event)
      setChannels(channelsRef.current)
      if (structural) scheduleDirectory()
      // 新建 / 删除要尽快在频道管理里看到；普通的状态更新攒着，按间隔刷新
      scheduleList(structural)
    })
    document.addEventListener('visibilitychange', handleVisibility)
    return () => {
      cancel()
      document.removeEventListener('visibilitychange', handleVisibility)
      if (directoryTimer !== null) window.clearTimeout(directoryTimer)
      if (listTimer !== null) window.clearTimeout(listTimer)
    }
  }, [queryClient])

  const channelMap = useMemo(() => {
    const map = new Map<string, ChannelDirectoryEntry>()
    for (const channel of channels) {
      map.set(channel.chat_key, channel)
    }
    return map
  }, [channels])

  return {
    channels,
    channelMap,
    isLoading: isLoading && channels.length === 0,
  }
}
