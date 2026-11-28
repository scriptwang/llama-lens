import { defineStore } from 'pinia'
import http from '../api/client'

// 「当前选中主机」的 localStorage key。旧名 llama_host_id 会被读成「llama 那台主机」，
// 实际存的是当前主机的 db_id，跟引擎类型没关系。改名时读一次旧键、写回新键并删掉旧键，
// 用户当前的选择不丢（不需要清缓存）。
const HOST_KEY = 'llmlens_host_id'
const LEGACY_HOST_KEY = 'llama_host_id'

function readCurrentHostId() {
  const legacy = localStorage.getItem(LEGACY_HOST_KEY)
  const raw = localStorage.getItem(HOST_KEY) ?? legacy
  if (legacy !== null) localStorage.removeItem(LEGACY_HOST_KEY)
  return Number(raw || 0)
}

export const useAuthStore = defineStore('auth', {
  state: () => ({
    session: null,   // null=未知 true=已登录(cookie) false=未登录；token 本体在 httpOnly cookie，JS 摸不到
    username: '',
    role: '',        // admin | user；auth 关闭时后端直接给 admin
    grants: {},      // {page:[], host:[], model:[], scope:[]} —— 前端导航/入口显隐用，后端 guard 才是闸
    authEnabled: true,
    hosts: [],
    currentHostId: readCurrentHostId(),
  }),
  getters: {
    currentHost: (s) => s.hosts.find((h) => h.db_id === s.currentHostId) || null,
    isAdmin: (s) => s.role === 'admin',
    // 页面点判定：与后端 perm._page_match 同一语义（父点盖子点；只授子点则主 tab 可见）。
    // 仅决定导航显隐——真正的墙是后端 guard。
    canPage: (s) => (page) => {
      if (!s.authEnabled || s.role === 'admin') return true
      const pats = s.grants?.page || []
      return pats.some((p) => p === page || page.startsWith(p + '/') || p.startsWith(page + '/'))
    },
  },
  actions: {
    async login(username, password) {
      const data = await http.post('/auth/login', { username, password })
      // 服务器同时下发 httpOnly cookie；body.token 仅 curl/脚本兼容用，浏览器不落任何存储
      this.session = true
      this.username = data.username || username
      this.authEnabled = data.auth_enabled
      this.role = data.role || ''
      this.grants = data.grants || {}
    },
    async fetchHosts() {
      this.hosts = await http.get('/hosts')
      return this.hosts
    },
    setCurrentHost(id) {
      this.currentHostId = id
      localStorage.setItem(HOST_KEY, String(id))
    },
    logout() {
      // 先把本地会话判死再后台删 cookie：反过来会让登录页 onMounted 的 checkSession 把用户弹回主页
      this.session = false
      this.username = ''
      this.role = ''
      this.grants = {}
      http.post('/auth/logout', {}, { silent: true }).catch(() => {})
    },
    async checkSession() {
      if (this.session === true) return true
      try {
        const me = await http.get('/auth/me', { silent: true })
        this.session = true
        this.username = me.username || ''
        this.role = me.role || ''
        this.grants = me.grants || {}
      } catch {
        this.session = false
      }
      return this.session
    },
  },
})
