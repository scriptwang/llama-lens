async function getJson(url) {
  const headers = { Accept: 'application/json' }
  const token = localStorage.getItem('llama_token')
  if (token) headers.Authorization = `Bearer ${token}`
  const resp = await fetch(url, { headers })
  if (resp.status === 401) {
    localStorage.removeItem('llama_token')
    window.location.href = '/login'
    throw new Error(`${url} → 401`)
  }
  if (!resp.ok) throw new Error(`${url} → ${resp.status}`)
  return resp.json()
}

async function request(method, url, body) {
  const headers = { Accept: 'application/json' }
  const token = localStorage.getItem('llama_token')
  if (token) headers.Authorization = `Bearer ${token}`
  if (body !== undefined) headers['Content-Type'] = 'application/json'
  const resp = await fetch(url, { method, headers, body: body !== undefined ? JSON.stringify(body) : undefined })
  if (resp.status === 401) {
    localStorage.removeItem('llama_token')
    window.location.href = '/login'
    throw new Error(`${url} → 401`)
  }
  if (!resp.ok) {
    // /api/power、/api/gateway 用 FastAPI HTTPException：原因在 body.detail。
    // 只报状态码会把「该主机未开启【允许自动动作】」这类可执行信息丢掉。
    let detail = ''
    try {
      const j = await resp.json()
      detail = (j && (j.detail || j.msg)) || ''
    } catch (e) { /* 非 JSON 响应（如 HTML 错误页）忽略 */ }
    throw new Error(detail || `${url} → ${resp.status}`)
  }
  const j = await resp.json()
  return j && typeof j === 'object' && 'data' in j ? j.data : j
}

export const api = {
  hosts: () => getJson('/api/hosts'),
  overview: (id) => getJson(`/api/hosts/${encodeURIComponent(id)}/overview`),
  history: (id, window, start, end) => {
    const q = new URLSearchParams()
    if (window) q.set('window', window)
    if (start) q.set('start', start)
    if (end) q.set('end', end)
    return getJson(`/api/hosts/${encodeURIComponent(id)}/history?${q}`)
  },
  events: (id, limit = 50) => getJson(`/api/hosts/${encodeURIComponent(id)}/events?limit=${limit}`),
  // /api/ui 是 ctl 接口（{code,msg,data} 信封），需解包
  uiConfig: async () => {
    const j = await getJson('/api/ui')
    return j && typeof j === 'object' && 'data' in j ? j.data : j
  },
  // 集群卡顺序：ctl settings 表存储，跨浏览器一致（request 已解 data 信封）
  cardOrder: () => request('GET', '/api/ui/card-order'),
  saveCardOrder: (order) => request('PUT', '/api/ui/card-order', { order }),
  // 网关（集群视角，详见 docs/07）
  gatewayStatus: () => request('GET', '/api/gateway/status'),
  gatewayKeys: () => request('GET', '/api/gateway/keys'),
  gatewayCreateKey: (body) => request('POST', '/api/gateway/keys', body),
  gatewayUpdateKey: (id, body) => request('PATCH', `/api/gateway/keys/${id}`, body),
  gatewayDeleteKey: (id) => request('DELETE', `/api/gateway/keys/${id}`),
  gatewayRequests: (params = {}) => {
    const q = new URLSearchParams()
    Object.entries(params).forEach(([k, v]) => { if (v !== '' && v != null) q.set(k, v) })
    const qs = q.toString()
    return request('GET', `/api/gateway/requests${qs ? '?' + qs : ''}`)
  },
  gatewayTrace: (id) => request('GET', `/api/gateway/requests/${encodeURIComponent(id)}/trace`),
  gatewayHosts: () => request('GET', '/api/gateway/hosts'),
  gatewayStats: (params = {}) => {
    const q = new URLSearchParams()
    Object.entries(params).forEach(([k, v]) => { if (v !== '' && v != null) q.set(k, v) })
    const qs = q.toString()
    return request('GET', `/api/gateway/stats${qs ? '?' + qs : ''}`)
  },
  gatewaySetStrategy: (body) => request('PATCH', '/api/gateway/strategy', body),
  gatewaySetPrices: (body) => request('PATCH', '/api/gateway/prices', body),
  gatewaySetHostExcluded: (id, excluded) => request('PATCH', `/api/gateway/hosts/${encodeURIComponent(id)}`, { excluded }),
  // 功耗（主机详情「功耗」Tab，详见 docs/02 功耗模块）
  powerOverview: () => request('GET', '/api/power/overview'),
  powerPolicy: () => request('GET', '/api/power/policy'),
  powerSavePolicy: (body) => request('PUT', '/api/power/policy', body),
  // 每主机策略（改一台只管一台；后端未保存过的主机回退全局行作默认）
  powerHostPolicy: (id) => request('GET', `/api/power/hosts/${encodeURIComponent(id)}/policy`),
  powerSaveHostPolicy: (id, body) => request('PUT', `/api/power/hosts/${encodeURIComponent(id)}/policy`, body),
  powerHostConfig: (id) => request('GET', `/api/power/hosts/${encodeURIComponent(id)}/config`),
  powerSaveHostConfig: (id, body) => request('PUT', `/api/power/hosts/${encodeURIComponent(id)}/config`, body),
  // 压测（CPU/内存，纯 python3 免安装）
  stressStatus: (id, gpu) => request('GET', `/api/hosts/${encodeURIComponent(id)}/sys-stress${gpu != null ? `?gpu=${gpu}` : ''}`),
  stressStart: (id, body) => request('POST', `/api/hosts/${encodeURIComponent(id)}/sys-stress/start`, body),
  stressStop: (id, gpu) => request('POST', `/api/hosts/${encodeURIComponent(id)}/sys-stress/stop${gpu != null ? `?gpu=${gpu}` : ''}`),
  powerHistory: (id, params = {}) => {
    const q = new URLSearchParams()
    Object.entries(params).forEach(([k, v]) => { if (v !== '' && v != null) q.set(k, v) })
    const qs = q.toString()
    return request('GET', `/api/power/hosts/${encodeURIComponent(id)}/history${qs ? '?' + qs : ''}`)
  },
  powerWake: (id) => request('POST', `/api/power/hosts/${encodeURIComponent(id)}/wake`),
  // 挂起/唤醒分步流水（after_id 增量）：后端 power_flow 表，UI 时间线渲染
  powerFlow: (id, afterId = 0, limit = 80) => request(
    'GET', `/api/power/hosts/${encodeURIComponent(id)}/flow?after_id=${afterId}&limit=${limit}`),
  // MAC 刷新：SSH 读现网卡真实 MAC 落库（换网卡后旧 MAC 合法但发不出去，只有在线实测能纠正）
  powerMacRefresh: (id) => request('POST', `/api/power/hosts/${encodeURIComponent(id)}/mac-refresh`),
  // 手动挂起/关机：后端限 action ∈ {suspend, poweroff}，并要求该主机已开【允许自动动作】
  powerHostAction: (id, action) => request('POST', `/api/power/hosts/${encodeURIComponent(id)}/action`, { action }),
  // 功耗审计：服务端分页（mid 省略 = 全部主机），返回 {rows, total, limit, offset}
  powerActions: (opts = {}) => {
    const q = new URLSearchParams()
    if (opts.mid) q.set('mid', opts.mid)
    q.set('limit', String(opts.limit || 25))
    if (opts.offset) q.set('offset', String(opts.offset))
    return request('GET', `/api/power/actions?${q.toString()}`)
  },
  powerReports: () => request('GET', '/api/power/reports'),
  powerReport: (date, mid) => request('GET',
    `/api/power/reports/${encodeURIComponent(date)}` + (mid ? `?mid=${encodeURIComponent(mid)}` : '')),
  powerRegenerateReport: (date) => request('POST', `/api/power/reports/${encodeURIComponent(date)}/regenerate`),
}
