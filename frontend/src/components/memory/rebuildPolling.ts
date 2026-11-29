import { isNotFoundError } from '../../services/api/axios'

/**
 * 重建进度轮询出错时怎么办
 *
 * 请求失败后 TanStack Query 会留着上一次的 `data`，只看 `data.is_running` 的轮询会照旧每 2 秒
 * 发一次，界面也一直停在「进行中」，管理员无从知道进度早已取不到。这里统一定规则：
 *
 * - 404（频道被永久删除、实例被收回）：这个任务已经查不到了，停；
 * - 其余失败（5xx、断网）按「已经连续失败了多久」退避：下一次等的时长等于已经失败的时长
 *   （不少于正常间隔），相当于 2s、2s、4s、8s… 翻倍；连续失败超过一分钟就停，等人点「重试」。
 *   短暂断网能自己恢复，不会第一次出错就停在一份过时的「进行中」上。
 *
 * 「连续失败了多久」用 `errorUpdatedAt - dataUpdatedAt` 算：`fetchFailureCount` 在每次请求
 * 开始时都会清零，数不出连续失败的次数。
 *
 * 返回 `undefined` 表示没出错，由调用方按正常规则定间隔。
 */

export const REBUILD_POLL_GIVE_UP_MS = 60_000

export interface RebuildPollState {
  status: string
  error: unknown
  dataUpdatedAt: number
  errorUpdatedAt: number
}

export function rebuildPollBackoff(state: RebuildPollState, baseMs: number): number | false | undefined {
  if (state.status !== 'error') return undefined
  if (isNotFoundError(state.error)) return false
  const failingFor = state.errorUpdatedAt - state.dataUpdatedAt
  if (failingFor > REBUILD_POLL_GIVE_UP_MS) return false
  return Math.max(baseMs, failingFor)
}
