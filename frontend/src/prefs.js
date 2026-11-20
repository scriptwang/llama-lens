// 偏好权威在服务器 settings 表（ui.prefs.* 命名空间）：跨浏览器/设备一致。
// localStorage 只留两种角色：① 首帧关键路径（主题等）的本地缓存；② 旧数据一次性迁移源（迁完即删）。
// 值保持各组件原有字符串形态，迁移零翻译。
import http from './api/client'

const vals = {}          // key -> string（服务器值）
const subs = new Map()   // key -> Set<Ref>
let loading = null
const timers = new Map()

export function loadPrefs() {
  if (!loading) {
    loading = http.get('/ui/prefs', { silent: true })
      .then((d) => {
        const p = (d && d.prefs) || {}
        for (const k of Object.keys(p)) {
          if (typeof p[k] === 'string') {
            vals[k] = p[k]
            for (const r of subs.get(k) || []) r.value = p[k]
          }
        }
        return vals
      })
      .catch(() => vals)
  }
  return loading
}

export function prefGet(key, def = '') { return key in vals ? vals[key] : def }

export function prefSet(key, value) {
  if (vals[key] === value) return
  vals[key] = value
  clearTimeout(timers.get(key))
  timers.set(key, setTimeout(() => {
    http.put('/ui/prefs', { key, value }, { silent: true }).catch(() => {})
  }, 700))
}

// 响应式偏好：初始=default/本地缓存，服务器值到达后自动刷新；改动防抖回写。
import { ref, watch } from 'vue'
export function prefRef(key, def = '') {
  const r = ref(prefGet(key, def))
  if (!subs.has(key)) subs.set(key, new Set())
  subs.get(key).add(r)
  loadPrefs().then(() => { if (key in vals) r.value = vals[key] })
  watch(r, (v) => { if (vals[key] !== v) prefSet(key, v) })
  return r
}

// 首帧关键项（主题/终端配色等）：先用 localStorage 缓存即时应用，服务器值到达后校正并回写缓存。
// 返回当前生效值；apply 会被调用至多两次（缓存一次 + 服务器校正一次）。
export function prefCached(key, def, apply) {
  let cur
  try { cur = localStorage.getItem(key) } catch { cur = null }
  if (cur === null) cur = def
  apply(cur)
  loadPrefs().then(() => {
    const v = key in vals ? vals[key] : def
    if (v !== cur) {
      cur = v
      try { localStorage.setItem(key, v) } catch { /* 隐私模式 */ }
      apply(v)
    }
  })
  return cur
}

// 旧 localStorage 键一次性上收：服务器没有该键且本地有旧值 → 上传 + 删本地。
export function migrateLegacy() {
  const keys = ['llamalens.fpPrefs', 'llamalens.pg.width', 'llamalens.pg.tall', 'llamalens.autobrowse.v3',
    'llamalens.theme', 'llamalens.termFont', 'llamalens.termPalette', 'llama_editor_theme',
    'llmlens.term.fill', 'llamalens.fpWidth', 'llamalens.fpFavsMigrated']
  const put = (k, v) => http.put('/ui/prefs', { key: k, value: v }, { silent: true })
  let ls = {}
  try {
    for (const k of keys) { const v = localStorage.getItem(k); if (v !== null) ls[k] = v }
    // 动态键：沙盒参数按主机
    for (let i = 0; i < localStorage.length; i++) {
      const k = localStorage.key(i)
      if (k && k.startsWith('llamalens.pg.params.')) ls[k] = localStorage.getItem(k)
    }
  } catch { return }
  loadPrefs().then(async () => {
    for (const k of Object.keys(ls)) {
      if (!(k in vals)) {
        // 服务器缺这个键：先传成功再删源，失败保留下次再迁（绝不丢偏好）
        try { await put(k, ls[k]); vals[k] = ls[k] } catch { continue }
      }
      try { localStorage.removeItem(k) } catch { /* ignore */ }
    }
    // llama_term_sessions 的迁移在 TerminalTab（那里懂每主机结构）
  })
  // llama_favs 由 FilePanel.migrateFavs 负责（迁/清都有主机语境）；llama_host_id 由 auth store 读取时改名，勿抢先删
}
