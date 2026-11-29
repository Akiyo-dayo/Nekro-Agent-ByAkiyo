/**
 * 一个人在某一个实例下的状态档案（人物卡里的「状态档案」一段）
 *
 * 原来这一段的做法是：先看好感那一段返回了哪些 (人设, 实例组)，再用 `lookup` 逐个换成档案
 * 编号、再逐个 `get` 取内容。人设一多就是两倍次数的往返，而且只看得见「好感里出现过的人设」。
 * 现在直接问列表端点要这个人的档案：`with_data=true` 让每行自带值与值人设名，一次请求就够。
 *
 * 打不通（插件没启用、这个人没写过档案、接口报错）对人物卡都是同一句话：没有状态档案。
 * 因此失败一律吞成空列表，不把错误样式带进这一段。
 */

import { useMemo } from 'react'
import { useQuery } from '@tanstack/react-query'
import {
  stateTableApi,
  type StatePersonItem,
  type StateScope,
} from '../../services/api/stateTable'

/** 人物卡里最多显示几份档案：这里只取最近更新的那几份 */
const MAX_PROFILES = 3

export interface PersonStateProfile {
  id: number
  /** 这份档案挂在哪个人设下；好感详情要按它挑回自己那一份 */
  presetId: number
  /** 大于 0 表示这一份属于实例组 */
  domainGroupId: number
  /** 人设名；没有值人设档（`preset_id` 为 0）或人设已删时是 `#<编号>` */
  presetName: string
  data: Record<string, unknown>
  updateTime: string | null
}

/** 时间列可能缺失或不是合法时间：这类行排在最后，但不丢 */
function updateTimeValue(item: StatePersonItem): number {
  if (!item.update_time) return 0
  const parsed = Date.parse(item.update_time)
  return Number.isNaN(parsed) ? 0 : parsed
}

export function usePersonStateProfiles(
  scope: StateScope | null,
  uid: string,
  options?: {
    /**
     * 只要某一个人设下的档案（好感详情：要的是这一行好感对应的那一份）。不给时取最近更新的几份；
     * 给了就让后端按人设筛，免得这个人档案多时，要的那一份排不进前几名
     */
    presetId?: number
  }
): { profiles: PersonStateProfile[]; isPending: boolean } {
  const presetId = options?.presetId
  const enabled = scope !== null && Boolean(uid)

  const query = useQuery({
    queryKey: ['person-card', 'state', scope?.adapter_key, scope?.instance_key, uid, presetId ?? null],
    queryFn: async (): Promise<StatePersonItem[]> => {
      try {
        const page = await stateTableApi.listPeople(scope as StateScope, {
          uid,
          with_data: true,
          size: MAX_PROFILES,
          ...(presetId === undefined ? {} : { preset_id: presetId }),
        })
        return page.items
      } catch {
        // 没有档案与接口失败在人物卡里是同一件事，见文件头
        return []
      }
    },
    enabled,
    retry: false,
  })

  const profiles = useMemo<PersonStateProfile[]>(() => {
    const items = query.data ?? []
    return [...items]
      .sort((left, right) => updateTimeValue(right) - updateTimeValue(left))
      .slice(0, MAX_PROFILES)
      .map(item => ({
        id: item.id,
        presetId: item.preset_id,
        domainGroupId: item.domain_group_id,
        presetName: item.preset_name?.trim() || `#${item.preset_id}`,
        data: item.data ?? {},
        updateTime: item.update_time,
      }))
  }, [query.data])

  return { profiles, isPending: enabled && query.isPending }
}