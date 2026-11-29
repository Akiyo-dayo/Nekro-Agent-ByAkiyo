/**
 * 主题配置管理
 * 提供主题获取和切换的核心功能
 */
import { useColorMode } from '../stores/theme'
import {
  themes,
  ThemeConfig,
  ThemeKeys,
  getAlphaColor,
  getDarkerColor,
  getExtendedPalette,
  getLighterColor,
  getMuiPaletteOptions,
} from './palette'
import { BORDER_RADIUS } from './variants'
// 导入高级渐变工具
import AdvancedGradients from './gradients'

// 获取当前主题模式
export function getCurrentThemeMode(): 'light' | 'dark' {
  return useColorMode.getState().getEffectiveMode()
}

// 获取当前生效的主题配置
export function getCurrentTheme(): ThemeConfig {
  const mode = getCurrentThemeMode()
  return themes[mode]
}

// 获取当前的扩展调色板 - 包含派生颜色
export function getCurrentExtendedPalette() {
  return getExtendedPalette(getCurrentTheme())
}

// 获取当前主题的背景色
export function getCurrentBackground() {
  return getCurrentExtendedPalette().background
}

// 获取指定主题的配置
export function getTheme(themeName: ThemeKeys): ThemeConfig {
  return themes[themeName] || themes['light'] // 默认返回浅色主题
}

// 兼容旧的条形图颜色映射
export const metricColors: Record<string, string> = {
  get messages() { 
    return getCurrentExtendedPalette().secondary.main
  },
  get sandbox_calls() { 
    return getCurrentExtendedPalette().warning 
  },
  get success_calls() { 
    return getCurrentExtendedPalette().success 
  },
  get failed_calls() { 
    return getCurrentExtendedPalette().error 
  },
  get success_rate() { 
    return getCurrentExtendedPalette().secondary.main 
  },
}

// 当前模式下 MUI 的文字色（扩展调色板里没有文字色，取 MUI 调色板同一份）
function getCurrentTextColors() {
  const mode = getCurrentThemeMode()
  return getMuiPaletteOptions(mode, getCurrentTheme()).text
}

/**
 * 图谱的簇色：按「角色」命名，记忆图、好感图（以后还有世界书图）共用
 *
 * 簇标题、节点、图例、类型标签都从这里取，换主题预设时一起变。`primary` 不作簇色（留给选中与品牌按钮），
 * `error` 不作簇色（只表达失败与硬删除）。
 */
export type AtlasColorRole = 'core' | 'person' | 'episodic' | 'semantic' | 'entity' | 'relation' | 'context'

export const ATLAS_COLORS: Record<AtlasColorRole, string> = {
  get core() {
    return getCurrentExtendedPalette().info
  },
  get person() {
    return getCurrentExtendedPalette().secondary.main
  },
  get episodic() {
    return getCurrentExtendedPalette().warning
  },
  get semantic() {
    return getCurrentExtendedPalette().success
  },
  get entity() {
    return getDarkerColor(getCurrentExtendedPalette().secondary.main, 0.25)
  },
  get relation() {
    return getDarkerColor(getCurrentExtendedPalette().info, 0.3)
  },
  get context() {
    return getCurrentTextColors().secondary
  },
}

/**
 * 派生关系（推导出来的连线）的颜色：同一族颜色往背景方向退一档，看起来更淡
 *
 * 亮色主题往白退、暗色主题往黑退，两种模式下都是「淡一档」，也不用在这里写死色值。
 * 世界书图里关键词引用用文字次要色，语义相近用同一个色再淡一档：两者都是「推导」出来的
 * 关系，与结构边分开，又保持同一族颜色。
 */
export function getAtlasMutedEdgeColor(color: string): string {
  return getCurrentThemeMode() === 'dark' ? getDarkerColor(color, 0.25) : getLighterColor(color, 0.25)
}

/**
 * 状态标签的语气 → 颜色（`StatusChip` 用）
 *
 * 一个格子只放一个状态标签；冻结、保护这类附加标记用同色小图标跟在后面。
 */
export type StatusTone =
  | 'active'
  | 'inactive'
  | 'disabled'
  | 'quarantined'
  | 'paused'
  | 'failed'
  | 'frozen'
  | 'protected'

export const STATUS_TONES: Record<StatusTone, string> = {
  get active() {
    return getCurrentExtendedPalette().success
  },
  get inactive() {
    return getCurrentTextColors().secondary
  },
  get disabled() {
    return getCurrentTextColors().disabled
  },
  get quarantined() {
    return getCurrentExtendedPalette().warning
  },
  get paused() {
    return getCurrentExtendedPalette().warning
  },
  get failed() {
    return getCurrentExtendedPalette().error
  },
  get frozen() {
    return getCurrentExtendedPalette().info
  },
  get protected() {
    return getCurrentExtendedPalette().primary.main
  },
}

// UI元素样式生成器对象
export const UI_STYLES = {
  // 获取边框样式
  getBorder: (opacity: number = 0.1): string => {
    const palette = getCurrentExtendedPalette()
    return `1px solid ${getAlphaColor(palette.primary.main, opacity)}`
  },
  
  // 获取阴影样式
  getShadow: (depth: 'light' | 'medium' | 'deep'): string => {
    const mode = getCurrentThemeMode()
    const palette = getCurrentExtendedPalette()
    
    switch (depth) {
      case 'light':
        return mode === 'light' 
          ? `0 2px 8px rgba(0, 0, 0, 0.08), 0 0 1px rgba(0, 0, 0, 0.03), 0 1px 3px ${getAlphaColor(palette.primary.main, 0.05)}`
          : `0 2px 8px rgba(0, 0, 0, 0.25), 0 0 2px rgba(0, 0, 0, 0.1), 0 1px 3px ${getAlphaColor(palette.primary.main, 0.1)}`
      case 'medium':
        return mode === 'light'
          ? `0 4px 12px rgba(0, 0, 0, 0.12), 0 1px 4px rgba(0, 0, 0, 0.05), 0 2px 6px ${getAlphaColor(palette.primary.main, 0.08)}`
          : `0 4px 12px rgba(0, 0, 0, 0.35), 0 1px 4px rgba(0, 0, 0, 0.15), 0 2px 6px ${getAlphaColor(palette.primary.main, 0.12)}`
      case 'deep':
        return mode === 'light'
          ? `0 8px 20px rgba(0, 0, 0, 0.15), 0 2px 8px rgba(0, 0, 0, 0.06), 0 3px 12px ${getAlphaColor(palette.primary.main, 0.1)}`
          : `0 8px 20px rgba(0, 0, 0, 0.4), 0 2px 8px rgba(0, 0, 0, 0.2), 0 3px 12px ${getAlphaColor(palette.primary.main, 0.15)}`
      default:
        return mode === 'light'
          ? `0 2px 8px rgba(0, 0, 0, 0.08), 0 0 1px rgba(0, 0, 0, 0.03)`
          : `0 2px 8px rgba(0, 0, 0, 0.25), 0 0 2px rgba(0, 0, 0, 0.1)`
    }
  },
  
  // 获取渐变背景 - 使用高级渐变系统
  getGradient: (type: 'primary' | 'secondary' | 'background' | 'card'): string => {
    const palette = getCurrentExtendedPalette()
    const background = palette.background
    const mode = getCurrentThemeMode()
    
    switch (type) {
      case 'primary':
        return AdvancedGradients.buttonGradient(palette.primary.main);
      case 'secondary':
        return AdvancedGradients.buttonGradient(palette.secondary.main);
      case 'background':
        return AdvancedGradients.smoothBackground(background.main, mode);
      case 'card':
        return AdvancedGradients.smoothCard(background.paper, mode);
      default:
        return 'none';
    }
  },
  
  // 获取透明度颜色
  getAlphaColor: (color: string, opacity: number): string => {
    return getAlphaColor(color, opacity)
  },

  // 兼容旧版constants.ts中的MENU_STYLES
  get HOVER() {
    const palette = getCurrentExtendedPalette()
    return getAlphaColor(palette.primary.main, 0.1)
  },

  get SELECTED() {
    const palette = getCurrentExtendedPalette()
    return getAlphaColor(palette.primary.main, 0.18)
  },

  get SELECTED_HOVER() {
    const palette = getCurrentExtendedPalette()
    return getAlphaColor(palette.primary.main, 0.25)
  },

  // 兼容旧版constants.ts中的BORDERS
  BORDERS: {
    MENU: {
      get ACTIVE() {
        const palette = getCurrentExtendedPalette()
        return `3px solid ${palette.primary.main}`
      }
    },
    CARD: {
      get DEFAULT() {
        return UI_STYLES.getBorder()
      }
    },
    DIVIDER: {
      get DEFAULT() {
        const mode = getCurrentThemeMode()
        return `1px solid ${mode === 'light' ? 'rgba(0, 0, 0, 0.12)' : 'rgba(255, 255, 255, 0.07)'}`
      }
    }
  },

  // 兼容旧版constants.ts中的GRADIENTS
  BACKGROUND: {
    get PRIMARY() {
      return UI_STYLES.getGradient('background')
    },
    get CONTENT() {
      const mode = getCurrentThemeMode()
      const palette = getCurrentExtendedPalette()
      const background = palette.background
      
      // 使用高级渐变系统
      return AdvancedGradients.smoothBackground(
        mode === 'light' ? '#ffffff' : background.paper,
        mode,
        mode === 'light' ? 0.95 : 0.85
      )
    }
  },

  // 兼容旧版APP_BAR
  APP_BAR: {
    get DEFAULT() {
      const palette = getCurrentExtendedPalette()
      // 使用高级渐变按钮效果
      return AdvancedGradients.buttonGradient(palette.primary.main)
    }
  },

  // 兼容旧版SHADOWS
  SHADOWS: {
    APP_BAR: {
      get DEFAULT() {
        return UI_STYLES.getShadow('medium')
      }
    },
    CARD: {
      get DEFAULT() {
        return UI_STYLES.getShadow('light')
      },
      get HOVER() {
        return UI_STYLES.getShadow('medium')
      }
    },
    BUTTON: {
      get DEFAULT() {
        return UI_STYLES.getShadow('light')
      },
      get HOVER() {
        return UI_STYLES.getShadow('medium')
      }
    }
  },

  // 兼容旧版CARD
  CARD: {
    get DEFAULT() {
      return UI_STYLES.getBorder()
    }
  },

  // 兼容旧版GRADIENTS.CARD - 使用高级渐变
  GRADIENTS: {
    CARD: {
      get DEFAULT() {
        const palette = getCurrentExtendedPalette()
        const mode = getCurrentThemeMode()
        return AdvancedGradients.smoothCard(palette.background.paper, mode)
      },
      get STATISTIC() {
        const palette = getCurrentExtendedPalette()
        const mode = getCurrentThemeMode()
        return AdvancedGradients.smoothCard(palette.background.paper, mode)
      },
      get SUCCESS() {
        const palette = getCurrentExtendedPalette()
        const mode = getCurrentThemeMode()
        return AdvancedGradients.smoothBackground(palette.success, mode, 0.08)
      },
      get ERROR() {
        const palette = getCurrentExtendedPalette()
        const mode = getCurrentThemeMode()
        return AdvancedGradients.smoothBackground(palette.error, mode, 0.08)
      },
      get WARNING() {
        const palette = getCurrentExtendedPalette()
        const mode = getCurrentThemeMode()
        return AdvancedGradients.smoothBackground(palette.warning, mode, 0.08)
      },
      get INFO() {
        const palette = getCurrentExtendedPalette()
        const mode = getCurrentThemeMode()
        return AdvancedGradients.smoothBackground(palette.info, mode, 0.08)
      },
    },
    BUTTON: {
      get PRIMARY() {
        const palette = getCurrentExtendedPalette()
        return AdvancedGradients.buttonGradient(palette.primary.main)
      },
      get SECONDARY() {
        const palette = getCurrentExtendedPalette()
        return AdvancedGradients.buttonGradient(palette.secondary.main)
      }
    }
  },

  // 兼容旧版CARD_LAYOUT
  CARD_LAYOUT: {
    CHART_HEIGHT: {
      MOBILE: 180,
      DESKTOP: 200,
    },
    LOADING_HEIGHT: '200px',
    TRANSITION: 'all 0.3s ease',
    BACKDROP_FILTER: 'blur(10px)',
  }
}

// 【日志表格】样式
export const LOG_TABLE_STYLES = {
  SEVERITY: {
    // 信息日志
    get INFO() {
      const palette = getCurrentExtendedPalette()
      return {
        backgroundColor: getAlphaColor(palette.info, 0.15),
        color: palette.info,
        borderRadius: '4px',
        padding: '2px 8px',
        transition: 'opacity 0.2s ease',
      }
    },
    // 调试日志
    get DEBUG() {
      const palette = getCurrentExtendedPalette()
      return {
        backgroundColor: getAlphaColor(palette.secondary.main, 0.15),
        color: palette.secondary.main,
        borderRadius: '4px',
        padding: '2px 8px',
        transition: 'opacity 0.2s ease',
      }
    },
    // 错误日志
    get ERROR() {
      const palette = getCurrentExtendedPalette()
      return {
        backgroundColor: getAlphaColor(palette.error, 0.15),
        color: palette.error,
        borderRadius: '4px',
        padding: '2px 8px',
        transition: 'opacity 0.2s ease',
      }
    },
    // 警告日志
    get WARNING() {
      const palette = getCurrentExtendedPalette()
      return {
        backgroundColor: getAlphaColor(palette.warning, 0.15),
        color: palette.warning,
        borderRadius: '4px',
        padding: '2px 8px',
        transition: 'opacity 0.2s ease',
      }
    },
    // 成功日志
    get SUCCESS() {
      const palette = getCurrentExtendedPalette()
      return {
        backgroundColor: getAlphaColor(palette.success, 0.15),
        color: palette.success,
        borderRadius: '4px',
        padding: '2px 8px',
        transition: 'opacity 0.2s ease',
      }
    },
  },
  ROW: {
    // 交替行样式
    get ALTERNATE() {
      const mode = getCurrentThemeMode()
      return mode === 'light' ? 'rgba(250, 245, 245, 0.5)' : 'rgba(39, 35, 36, 0.3)'
    },
    // 悬停样式
    get HOVER() {
      const mode = getCurrentThemeMode()
      const palette = getCurrentExtendedPalette()
      return getAlphaColor(palette.primary.main, mode === 'light' ? 0.1 : 0.15)
    }
  },
  // 表格容器样式
  CONTAINER: {
    get styles() {
      const mode = getCurrentThemeMode()
      const palette = getCurrentExtendedPalette()
      return {
        backgroundColor: mode === 'light'
          ? palette.background.paper
          : getAlphaColor(palette.background.paper, 0.95),
        borderRadius: '6px',
        border: `1px solid ${getAlphaColor(palette.primary.main, mode === 'light' ? 0.06 : 0.1)}`,
        boxShadow: mode === 'light'
          ? '0 2px 8px rgba(0, 0, 0, 0.08), 0 0 1px rgba(0, 0, 0, 0.03)'
          : `0 2px 8px rgba(0, 0, 0, 0.25), 0 0 2px rgba(0, 0, 0, 0.1)`,
        overflow: 'hidden',
        transition: 'box-shadow 0.3s ease',
        position: 'relative',
        '&::before': {
          content: '""',
          position: 'absolute',
          top: 0,
          left: 0,
          width: '100%',
          height: '2px',
          backgroundColor: getAlphaColor(palette.primary.main, 0.2),
          opacity: 0.7,
        },
        '&:hover': {
          boxShadow: mode === 'light'
            ? '0 4px 12px rgba(0, 0, 0, 0.12), 0 1px 4px rgba(0, 0, 0, 0.05)'
            : '0 4px 12px rgba(0, 0, 0, 0.35), 0 1px 4px rgba(0, 0, 0, 0.15)',
        }
      }
    }
  },
  // 表头样式
  HEADER: {
    get styles() {
      const mode = getCurrentThemeMode()
      const palette = getCurrentExtendedPalette()
      return {
        fontWeight: 600,
        backgroundColor: mode === 'light'
          ? getAlphaColor(palette.primary.main, 0.04)
          : getAlphaColor(palette.primary.darker, 0.6),
        boxShadow: mode === 'dark'
          ? '0 4px 6px -1px rgba(0, 0, 0, 0.15)'
          : '0 4px 6px -1px rgba(0, 0, 0, 0.08)',
        textTransform: 'uppercase',
        fontSize: '0.75rem',
        letterSpacing: '0.02em',
      }
    }
  }
}

// 【登录页面】样式
export const LOGIN_PAGE_STYLES = {
  // 背景渐变
  get BACKGROUND() {
    return UI_STYLES.getGradient('background')
  },
  // 卡片样式
  get CARD() {
    return UI_STYLES.getGradient('card')
  },
  // 阴影样式
  get SHADOW() {
    const mode = getCurrentThemeMode()
    const palette = getCurrentExtendedPalette()
    return {
      CARD: UI_STYLES.getShadow('medium'),
      CARD_HOVER: UI_STYLES.getShadow('deep'),
      BUTTON: mode === 'light' 
        ? `0 2px 10px ${getAlphaColor(palette.primary.main, 0.25)}`
        : `0 2px 10px ${getAlphaColor(palette.primary.main, 0.35)}`,
      BUTTON_HOVER: mode === 'light'
        ? `0 6px 15px ${getAlphaColor(palette.primary.main, 0.35)}`
        : `0 6px 15px ${getAlphaColor(palette.primary.main, 0.45)}`
    }
  },
  // 边框样式
  get BORDER() {
    return UI_STYLES.getBorder()
  }
}

// 导出兼容旧常量
export const GRADIENTS = UI_STYLES.GRADIENTS
export const SHADOWS = UI_STYLES.SHADOWS
export const BORDERS = UI_STYLES.BORDERS
export const MENU_STYLES = {
  SELECTED: UI_STYLES.SELECTED,
  SELECTED_HOVER: UI_STYLES.SELECTED_HOVER,
  HOVER: UI_STYLES.HOVER
}
export const CARD_LAYOUT = UI_STYLES.CARD_LAYOUT
export { BORDER_RADIUS } 