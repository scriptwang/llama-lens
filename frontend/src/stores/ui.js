import { defineStore } from 'pinia'
import { prefGet, prefSet, loadPrefs } from '../prefs'

const EDITOR_KEY = 'llama_editor_theme'

// 页面明暗由主题系统统一管理（theme/index.js 按 data-theme 同步 html.dark），
// 此处只保留 Monaco 编辑器主题偏好：服务器 prefs 权威，localStorage 首帧缓存。
export const useUiStore = defineStore('ui', {
  state: () => ({
    editorThemeId: localStorage.getItem(EDITOR_KEY) || 'solarized-night',
  }),
  actions: {
    setEditorTheme(id) {
      this.editorThemeId = id
      try { localStorage.setItem(EDITOR_KEY, id) } catch { /* ignore */ }
      prefSet(EDITOR_KEY, id)
    },
    syncFromPrefs() {
      loadPrefs().then(() => {
        const v = prefGet(EDITOR_KEY, '')
        if (v && v !== this.editorThemeId) {
          this.editorThemeId = v
          try { localStorage.setItem(EDITOR_KEY, v) } catch { /* ignore */ }
        }
      })
    },
  },
})
