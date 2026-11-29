import type { ReactNode } from 'react'
import type { MemoryFilterState } from '../../components/memory/filters'
import type { MemoryPageTab } from '../../router/routes'
import type { MemoryScopeParams } from '../../services/api/memory'

/** 每个标签页拿到的上下文：作用域与作用域是否已就绪 */
export interface MemoryTabContext {
  scope: MemoryScopeParams
  isScopeReady: boolean
}

/**
 * 三个标签组件（图谱 / 条目 / 隔离区）共用的属性
 *
 * 后三项是给「嵌进别的页面」用的：宿主把范围定死、把自己的状态也放在地址栏里时，
 * 由宿主声明哪些筛选不画、哪些参数别冲掉、空的时候多说哪一句。组件自己不判断被嵌在哪。
 */
export interface MemoryTabProps extends MemoryTabContext {
  /** 不画的筛选项（宿主已经定死了的那几维） */
  hiddenFields?: readonly (keyof MemoryFilterState)[]
  /** 筛选写回地址栏时原样留着的参数（宿主自己放在地址栏里的） */
  keepParams?: readonly string[]
  /** 空状态里多说的一句 */
  emptyNote?: string
}

/**
 * 标签页定义
 *
 * 页面由这个数组驱动：以后加一个标签只往数组里加一项，不用再改 Tabs 的渲染与
 * 标签值的分支。
 */
export interface MemoryPageTabDefinition {
  key: MemoryPageTab
  /** 翻译键（`memory` 命名空间） */
  labelKey: string
  render: (context: MemoryTabContext) => ReactNode
}
