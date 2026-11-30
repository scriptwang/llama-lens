async function getJson(url) {
  const headers = { Accept: 'application/json' }
  const resp = await fetch(url, { headers })
  if (resp.status === 401) {
    window.location.href = '/login'
    throw new Error(`${url} → 401`)
  }
  if (!resp.ok) throw new Error(`${url} → ${resp.status}`)
  return unwrap(await resp.json(), url)
}

// ctl 信封 {code,msg,data}：HTTP 200 也可能 code!=0（如权限 3003）。
// 不查 code 会把业务失败当成功（写操作假 toast）。信封签名统一解包+抛错。
function unwrap(j, url) {
  if (j && typeof j === 'object' && 'code' in j && 'msg' in j) {
    if (j.code !== 0) throw new Error(j.msg || `${url} → 业务码 ${j.code}`)
    return 'data' in j ? j.data : j
  }
  return j && typeof j === 'object' && 'data' in j ? j.data : j
}

async function request(method, url, body) {
  const headers = { Accept: 'application/json' }
  if (body !== undefined) headers['Content-Type'] = 'application/json'
  const resp = await fetch(url, { method, headers, body: body !== undefined ? JSON.stringify(body) : undefined })
  if (resp.status === 401) {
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
  return unwrap(await resp.json(), url)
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
  // /api/ui 是 ctl 接口（{code,msg,data} 信封），getJson 已统一解包
  uiConfig: () => getJson('/api/ui'),
  // 集群卡顺序：ctl settings 表存储，跨浏览器一致（request 已解 data 信封）
  cardOrder: () => request('GET', '/api/ui/card-order'),
  saveCardOrder: (order) => request('PUT', '/api/ui/card-order', { order }),
  serviceFavs: () => request('GET', '/api/ui/service-favs'),
  saveServiceFavs: (favs) => request('PUT', '/api/ui/service-favs', { favs }),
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
  gatewayTopology: (params = {}) => {
    const q = new URLSearchParams()
    Object.entries(params).forEach(([k, v]) => { if (v !== '' && v != null) q.set(k, v) })
    const qs = q.toString()
    return request('GET', `/api/gateway/topology${qs ? '?' + qs : ''}`)
  },
  gatewayParams: () => request('GET', '/api/gateway/params'),
  gatewayParamsPut: (body) => request('PUT', '/api/gateway/params', body),
  gatewayArchives: (params = {}) => {
    const qs = Object.entries(params)
      .filter(([, v]) => v !== '' && v != null)
      .map(([k, v]) => `${encodeURIComponent(k)}=${encodeURIComponent(v)}`).join('&')
    return request('GET', '/api/gateway/archives' + (qs ? '?' + qs : ''))
  },
  gatewayRollover: () => request('POST', '/api/gateway/archives/rollover'),
  gatewayDeleteArchive: (id) => request('DELETE', `/api/gateway/archives/${encodeURIComponent(id)}`),
  gatewayArchiveRequests: (id, params = {}) => {
    const q = new URLSearchParams()
    Object.entries(params).forEach(([k, v]) => { if (v !== '' && v != null) q.set(k, v) })
    const qs = q.toString()
    return request('GET', `/api/gateway/archives/${encodeURIComponent(id)}/requests${qs ? '?' + qs : ''}`)
  },
  gatewayArchiveDetail: (id, rid) => request('GET', `/api/gateway/archives/${encodeURIComponent(id)}/requests/${encodeURIComponent(rid)}`),
  gatewayHosts: () => request('GET', '/api/gateway/hosts'),
  gatewayStats: (params = {}) => {
    const q = new URLSearchParams()
    Object.entries(params).forEach(([k, v]) => { if (v !== '' && v != null) q.set(k, v) })
    const qs = q.toString()
    return request('GET', `/api/gateway/stats${qs ? '?' + qs : ''}`)
  },
  gatewaySetStrategy: (body) => request('PATCH', '/api/gateway/strategy', body),
  gatewaySetPrices: (body) => request('PATCH', '/api/gateway/prices', body),
  gatewaySetLimits: (body) => request('PATCH', '/api/gateway/limits', body),
  gatewayUserUsage: () => request('GET', '/api/gateway/user_usage'),
  gatewayAnalytics: (start, end) => request('GET', `/api/gateway/analytics?start=${start}&end=${end}`),
  gatewayAnalyticsRefresh: () => request('POST', '/api/gateway/analytics/refresh', {}),
  gatewayContent: (params = {}) => {
    const qs = Object.entries(params).filter(([, v]) => v !== '' && v != null)
      .map(([k, v]) => `${k}=${encodeURIComponent(v)}`).join('&')
    return request('GET', '/api/gateway/content' + (qs ? '?' + qs : ''))
  },
  gatewayContentRefresh: () => request('POST', '/api/gateway/content/refresh', {}),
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
  powerRecommend: (id) => request('GET', `/api/power/hosts/${encodeURIComponent(id)}/recommend`),
  powerIdleProbe: (id) => request('POST', `/api/power/hosts/${encodeURIComponent(id)}/idle-probe`),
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
  // 功耗分析：任意区间的统计+自适应桶+事件（选完即时出图）
  powerRange: (id, start, end) => request('GET', `/api/power/hosts/${encodeURIComponent(id)}/range?start=${start}&end=${end}`),
  powerWake: (id) => request('POST', `/api/power/hosts/${encodeURIComponent(id)}/wake`),
  // MAC 刷新：SSH 读现网卡真实 MAC 落库（换网卡后旧 MAC 合法但发不出去，只有在线实测能纠正）
  powerMacRefresh: (id) => request('POST', `/api/power/hosts/${encodeURIComponent(id)}/mac-refresh`),
  powerBroadcastRefresh: (id) => request('POST', `/api/power/hosts/${encodeURIComponent(id)}/broadcast-refresh`),
  // 手动挂起/关机：后端限 action ∈ {suspend, poweroff}，并要求该主机已开【允许自动动作】
  powerHostAction: (id, action) => request('POST', `/api/power/hosts/${encodeURIComponent(id)}/action`, { action }),
  // 功耗审计：服务端分页（mid 省略 = 全部主机），返回 {rows, total, limit, offset}
  powerActions: (opts = {}) => {
    const q = new URLSearchParams()
    if (opts.mid) q.set('mid', opts.mid)
    q.set('limit', String(opts.limit || 25))
    if (opts.offset) q.set('offset', String(opts.offset))
    if (opts.start != null) q.set('start', String(opts.start))
    if (opts.end != null) q.set('end', String(opts.end))
    return request('GET', `/api/power/actions?${q.toString()}`)
  },
}
