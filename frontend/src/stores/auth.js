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
    token: localStorage.getItem('llama_token') || '',
    username: '',
    authEnabled: true,
    hosts: [],
    currentHostId: readCurrentHostId(),
  }),
  getters: {
    currentHost: (s) => s.hosts.find((h) => h.db_id === s.currentHostId) || null,
  },
  actions: {
    async login(username, password) {
      const data = await http.post('/auth/login', { username, password })
      this.token = data.token
      this.authEnabled = data.auth_enabled
      localStorage.setItem('llama_token', data.token)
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
      this.token = ''
      localStorage.removeItem('llama_token')
    },
  },
})
