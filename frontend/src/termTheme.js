import { reactive } from 'vue'
import { themeState, isDarkTheme } from './theme'

// =====================================================================
// 终端显示设置（字号 + 配色主题）：只作用于 xterm，与面板整体主题独立。
// 持久化在浏览器 localStorage（每台浏览器各自记，不入库、不跨设备）。
// =====================================================================

const FONT_KEY = 'llamalens.termFont'
const PALETTE_KEY = 'llamalens.termPalette'

export const FONT_MIN = 10
export const FONT_MAX = 28
export const FONT_DEFAULT = 14

function clampFont(v) {
  const n = Math.round(Number(v))
  if (!Number.isFinite(n)) return FONT_DEFAULT
  return Math.min(FONT_MAX, Math.max(FONT_MIN, n))
}

function storedFont() {
  try {
    const v = localStorage.getItem(FONT_KEY)
    // 注意：Number(null) === 0 会被 clampFont 夹到下限，所以未存过必须直接给默认值
    if (v == null || v === '') return FONT_DEFAULT
    return clampFont(v)
  } catch (e) { return FONT_DEFAULT }
}
function storedPalette() {
  try {
    const p = localStorage.getItem(PALETTE_KEY)
    return TERM_PALETTES.some((x) => x.id === p) ? p : 'auto'
  } catch (e) { return 'auto' }
}

// ---------------- 配色主题（xterm ITheme：ANSI 16 色一起给，ls/vim 才好看）----------------
// auto = 跟随面板主题（见 PANEL_TO_PALETTE），其余为固定配色，与面板主题无关。
const P_ONEDARK = {
  background: '#161822', foreground: '#d8dce8', cursor: '#7aa2f7', selectionBackground: '#3d4466',
  black: '#3b4048', red: '#e06c75', green: '#98c379', yellow: '#e5c07b', blue: '#61afef',
  magenta: '#c678dd', cyan: '#56b6c2', white: '#abb2bf',
  brightBlack: '#5c6370', brightRed: '#e06c75', brightGreen: '#98c379', brightYellow: '#e5c07b',
  brightBlue: '#61afef', brightMagenta: '#c678dd', brightCyan: '#56b6c2', brightWhite: '#ffffff',
}
// 与改造前硬编码的 XTERM_DARK 同色系（#161822/#d8dce8/#7aa2f7），默认观感零回归
const P_TOKYONIGHT = {
  background: '#161822', foreground: '#d8dce8', cursor: '#7aa2f7', selectionBackground: '#3d4466',
  black: '#15161e', red: '#f7768e', green: '#9ece6a', yellow: '#e0af68', blue: '#7aa2f7',
  magenta: '#bb9af7', cyan: '#7dcfff', white: '#a9b1d6',
  brightBlack: '#414868', brightRed: '#f7768e', brightGreen: '#9ece6a', brightYellow: '#e0af68',
  brightBlue: '#7aa2f7', brightMagenta: '#bb9af7', brightCyan: '#7dcfff', brightWhite: '#c0caf5',
}
const P_DRACULA = {
  background: '#282a36', foreground: '#f8f8f2', cursor: '#ffb86c', selectionBackground: '#44475a',
  black: '#21222c', red: '#ff5555', green: '#50fa7b', yellow: '#f1fa8c', blue: '#bd93f9',
  magenta: '#ff79c6', cyan: '#8be9fd', white: '#f8f8f2',
  brightBlack: '#6272a4', brightRed: '#ff6e6e', brightGreen: '#69ff94', brightYellow: '#ffffa5',
  brightBlue: '#d6acff', brightMagenta: '#ff92df', brightCyan: '#a4ffff', brightWhite: '#ffffff',
}
const P_MONOKAI = {
  background: '#272822', foreground: '#f8f8f2', cursor: '#f8f8f0', selectionBackground: '#49483e',
  black: '#272822', red: '#f92672', green: '#a6e22e', yellow: '#fd971f', blue: '#66d9ef',
  magenta: '#ae81ff', cyan: '#56d5c9', white: '#f8f8f2',
  brightBlack: '#75715e', brightRed: '#f92672', brightGreen: '#a6e22e', brightYellow: '#f4bf75',
  brightBlue: '#66d9ef', brightMagenta: '#ae81ff', brightCyan: '#5ef0ef', brightWhite: '#f8f8f2',
}
const P_NORD = {
  background: '#2e3440', foreground: '#eceff4', cursor: '#88c0d0', selectionBackground: '#434c5e',
  black: '#3b4252', red: '#bf616a', green: '#a3be8c', yellow: '#ebcb8b', blue: '#81a1c1',
  magenta: '#b48ead', cyan: '#88c0d0', white: '#e5e9f0',
  brightBlack: '#4c566a', brightRed: '#bf616a', brightGreen: '#a3be8c', brightYellow: '#ebcb8b',
  brightBlue: '#81a1c1', brightMagenta: '#b48ead', brightCyan: '#8fbcbb', brightWhite: '#eceff4',
}
const P_MATRIX = {
  background: '#04100a', foreground: '#38e07a', cursor: '#7dffb0', selectionBackground: 'rgba(56, 224, 122, 0.28)',
  black: '#04100a', red: '#1f8f4f', green: '#38e07a', yellow: '#7dff9f', blue: '#1f9f6f',
  magenta: '#2fbf7f', cyan: '#4fffb0', white: '#9fffd0',
  brightBlack: '#123324', brightRed: '#2fbf7f', brightGreen: '#7dffb0', brightYellow: '#b8ffd6',
  brightBlue: '#4fffb0', brightMagenta: '#7dffb0', brightCyan: '#b8ffd6', brightWhite: '#e6fff2',
}
const P_SOLARIZED = {
  background: '#002b36', foreground: '#93a1a1', cursor: '#268bd2', selectionBackground: '#073642',
  black: '#002b36', red: '#dc322f', green: '#859900', yellow: '#b58900', blue: '#268bd2',
  magenta: '#d33682', cyan: '#2aa198', white: '#eee8d5',
  brightBlack: '#006488', brightRed: '#cb4b16', brightGreen: '#586e75', brightYellow: '#657b83',
  brightBlue: '#839496', brightMagenta: '#6c71c4', brightCyan: '#93a1a1', brightWhite: '#fdf6e3',
}
const P_LIGHT = {
  background: '#f6f8fa', foreground: '#24292f', cursor: '#0969da', selectionBackground: 'rgba(9, 105, 218, 0.22)',
  black: '#24292f', red: '#cf222e', green: '#116329', yellow: '#9a6700', blue: '#0969da',
  magenta: '#8250df', cyan: '#1b7c83', white: '#6e7781',
  brightBlack: '#57606a', brightRed: '#a40e26', brightGreen: '#1a7f37', brightYellow: '#633c01',
  brightBlue: '#218bff', brightMagenta: '#6639ba', brightCyan: '#3192aa', brightWhite: '#24292f',
}
const P_SYNTHWAVE = {
  background: '#241b2f', foreground: '#ffffff', cursor: '#ff78c4', selectionBackground: 'rgba(255, 120, 196, 0.3)',
  black: '#000000', red: '#f70e7b', green: '#2eea9a', yellow: '#fede5d', blue: '#31d1ff',
  magenta: '#ff78c4', cyan: '#00f5ff', white: '#ffffff',
  brightBlack: '#585858', brightRed: '#ff5fa2', brightGreen: '#7bffc4', brightYellow: '#fff76b',
  brightBlue: '#76f7ff', brightMagenta: '#ffa8d8', brightCyan: '#76f7ff', brightWhite: '#ffffff',
}

export const TERM_PALETTES = [
  { id: 'auto', label: '跟随面板主题', swatch: P_TOKYONIGHT },
  { id: 'tokyonight', label: 'Tokyo Night', swatch: P_TOKYONIGHT },
  { id: 'onedark', label: 'One Dark', swatch: P_ONEDARK },
  { id: 'dracula', label: 'Dracula', swatch: P_DRACULA },
  { id: 'monokai', label: 'Monokai', swatch: P_MONOKAI },
  { id: 'nord', label: 'Nord', swatch: P_NORD },
  { id: 'solarized', label: 'Solarized Dark', swatch: P_SOLARIZED },
  { id: 'synthwave', label: "Synthwave '84", swatch: P_SYNTHWAVE },
  { id: 'matrix', label: 'Matrix 荧光绿', swatch: P_MATRIX },
  { id: 'light', label: '浅色（亮背景）', swatch: P_LIGHT },
]

const PALETTE_BY_ID = new Map(TERM_PALETTES.map((p) => [p.id, p.swatch]))

// 面板主题 → 终端配色（auto 模式）。aurora 用 Tokyo Night 色系 = 改造前的默认观感
const PANEL_TO_PALETTE = {
  aurora: 'tokyonight',
  terminal: 'onedark',
  light: 'light',
  monokai: 'monokai',
  nord: 'nord',
  dracula: 'dracula',
  synthwave: 'synthwave',
  tokyonight: 'tokyonight',
  matrix: 'matrix',
}

export const termDisplay = reactive({
  fontSize: storedFont(),
  palette: storedPalette(),
})

// 服务器 prefs 权威（跨设备），localStorage 是缓存；到达后校正响应式值，打开中的终端即时生效
import { prefGet as _pg, prefSet as _ps, loadPrefs as _pl } from './prefs'
queueMicrotask(() => _pl().then(() => {
  const f = _pg(FONT_KEY, '')
  if (f && clampFont(f) !== termDisplay.fontSize) {
    termDisplay.fontSize = clampFont(f)
    try { localStorage.setItem(FONT_KEY, String(termDisplay.fontSize)) } catch (e) { /* ignore */ }
  }
  const p = _pg(PALETTE_KEY, '')
  if (p && PALETTE_BY_ID.has(p) && p !== termDisplay.palette) {
    termDisplay.palette = p
    try { localStorage.setItem(PALETTE_KEY, p) } catch (e) { /* ignore */ }
  }
}))

export function setTermFontSize(v) {
  termDisplay.fontSize = clampFont(v)
  try { localStorage.setItem(FONT_KEY, String(termDisplay.fontSize)) } catch (e) { /* 隐私模式忽略 */ }
  _ps(FONT_KEY, String(termDisplay.fontSize))
}

export function setTermPalette(id) {
  if (!PALETTE_BY_ID.has(id)) return
  termDisplay.palette = id
  try { localStorage.setItem(PALETTE_KEY, id) } catch (e) { /* 隐私模式忽略 */ }
  _ps(PALETTE_KEY, id)
}

// 解析实际生效的 xterm 配色：固定主题直接用；auto 按面板主题映射，未知深色兜底 Tokyo Night
export function resolveTermTheme() {
  if (termDisplay.palette !== 'auto') return PALETTE_BY_ID.get(termDisplay.palette) || P_TOKYONIGHT
  const mapped = PANEL_TO_PALETTE[themeState.id]
  if (mapped) return PALETTE_BY_ID.get(mapped)
  return isDarkTheme(themeState.id) ? P_TOKYONIGHT : P_LIGHT
}
