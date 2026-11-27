import { ref, watch, onScopeDispose, isRef } from 'vue'

// ---------------- 格式化 ----------------
export function fmtNum(v, digits = 0) {
  if (v === null || v === undefined || Number.isNaN(v)) return '—'
  return Number(v).toLocaleString('en-US', {
    minimumFractionDigits: digits,
    maximumFractionDigits: digits
  })
}

export function fmtBytes(v) {
  if (v === null || v === undefined || Number.isNaN(v)) return '—'
  const units = ['B', 'KB', 'MB', 'GB', 'TB']
  let i = 0
  let n = Number(v)
  while (n >= 1024 && i < units.length - 1) { n /= 1024; i++ }
  return `${n >= 100 || i === 0 ? Math.round(n) : n.toFixed(1)} ${units[i]}`
}

// 模型/权重文件体量：十进制 GB/T（gguf 工具与 llama 侧口径一致，卡片与详情同一函数，
// 不再一个十进制一个 GiB 出两个数）。
export function fmtSize(b) {
  if (!b) return ''
  const g = b / 1e9
  return g >= 1000 ? (g / 1000).toFixed(1) + 'T' : (g >= 100 ? Math.round(g) + 'G' : g.toFixed(1) + 'G')
}

export function fmtPct(v, digits = 1) {
  if (v === null || v === undefined || Number.isNaN(v)) return '—'
  return `${Number(v).toFixed(digits)}%`
}

export function fmtParams(n) {
  if (!n) return '—'
  if (n >= 1e9) return `${(n / 1e9).toFixed(2)}B`
  if (n >= 1e6) return `${(n / 1e6).toFixed(1)}M`
  return String(n)
}

export function fmtTokens(n) {
  if (n === null || n === undefined || Number.isNaN(n)) return '—'
  n = Number(n)
  if (n >= 1e6) return `${(n / 1e6).toFixed(1)}M`
  if (n >= 1e3) return `${(n / 1e3).toFixed(n >= 1e4 ? 0 : 1)}k`
  return String(Math.round(n))
}

// ---------------- 缓存命中率口径 ----------------
// 「命中率 96%」在不同引擎里根本不是一回事：有的是一次采集周期的差分，有的是开机
// 以来的累计，有的是上一条请求自报。后端取到哪一档就把档名写进 engine.cache_hit_source，
// 前端只翻译成人话；字段缺失（旧后端）就不加标注，不替引擎猜口径。
const CACHE_HIT_SRC = {
  counters: ['本周期', '相邻两次采集的引擎累计计数器差分'],
  requests: ['近期请求', '最近 2 分钟内全部请求的 Σ复用 token / Σprompt token（窗口按引擎自己的时钟锚定，引擎空闲时这几条可能是早先的）'],
  totals: ['开机以来', '进程开机以来的累计比值（长驻会被历史抹平，只在窗口没数据时兜底）'],
  slots: ['上次任务', '引擎 /slots 逐槽自报的比值，代表当前或上一次任务，不是窗口平均'],
  engine_reported: ['引擎自报', '引擎每次 /health 自报的百分比取采样均值'],
}

export function cacheHitTag(src) {
  return (CACHE_HIT_SRC[src] || [])[0] || ''
}

export function cacheHitTip(src) {
  const d = CACHE_HIT_SRC[src]
  return d ? `口径：${d[1]}` : ''
}

export function fmtGB(mb) {
  if (mb === null || mb === undefined || Number.isNaN(mb)) return '—'
  return `${(mb / 1024).toFixed(1)}G`
}

export function fmtDuration(s) {
  if (s === null || s === undefined || Number.isNaN(s)) return '—'
  s = Math.floor(s)
  const h = Math.floor(s / 3600)
  const m = Math.floor((s % 3600) / 60)
  const sec = s % 60
  if (h > 0) return `${h}h${String(m).padStart(2, '0')}m`
  if (m > 0) return `${m}m${String(sec).padStart(2, '0')}s`
  return `${sec}s`
}

export function fmtClock(ts) {
  if (!ts) return '—'
  const d = new Date(ts * 1000)
  return d.toTimeString().slice(0, 8)
}

export function fmtTimeShort(ts) {
  if (!ts) return '—'
  const d = new Date(ts * 1000)
  return `${String(d.getHours()).padStart(2, '0')}:${String(d.getMinutes()).padStart(2, '0')}:${String(d.getSeconds()).padStart(2, '0')}`
}

// 锚点时间范围起点（毫秒）：today=今日 0 点 / week=本周一 0 点 / month=本月 1 号 0 点
export function anchorStartMs(a) {
  const d = new Date()
  if (a === 'week') {
    const day = (d.getDay() + 6) % 7  // 周一=0
    return new Date(d.getFullYear(), d.getMonth(), d.getDate() - day).getTime()
  }
  if (a === 'month') return new Date(d.getFullYear(), d.getMonth(), 1).getTime()
  return new Date(d.getFullYear(), d.getMonth(), d.getDate()).getTime()  // today（缺省）
}

// ---------------- 阈值级别 ----------------
// alerts: [{metric, level, ...}]；返回某指标的最高级别
export function alertLevel(alerts, metricPrefix) {
  if (!alerts) return 'normal'
  let level = 'normal'
  for (const a of alerts) {
    if (metricPrefix && !a.metric.startsWith(metricPrefix)) continue
    if (a.level === 'danger') return 'danger'
    if (a.level === 'warn') level = 'warn'
  }
  return level
}

export function alertOf(alerts, metric) {
  if (!alerts) return null
  return alerts.find((a) => a.metric === metric) || null
}

// ---------------- 条形图动态量程（1/2/2.5/5 × 10^n 取整） ----------------
export function niceMax(v) {
  if (v === null || v === undefined || !Number.isFinite(v) || v <= 0) return 10
  const exp = Math.floor(Math.log10(v))
  const base = Math.pow(10, exp)
  for (const m of [1, 2, 2.5, 5, 10]) {
    if (m * base >= v) return m * base
  }
  return 10 * base
}

// ---------------- sparkline（内联 SVG 路径） ----------------
// ---------------- sparkline（内联 SVG 路径） ----------------
// spark 平滑：按固定时间宽分桶取均值（空桶 null=断线）。逐秒 tok/s 毛刺重，
// 卡片与详情统一 2s 桶；与后端 store.bucket_mean 同一语义。
export function sparkBucket(points, width = 2) {
  if (!points || points.length < 2) return points || []
  const t0 = points[0][0]
  const t1 = points[points.length - 1][0]
  if (t1 - t0 < width) return points
  const buckets = Math.max(1, Math.round((t1 - t0) / width))
  const sums = new Array(buckets).fill(0)
  const cnts = new Array(buckets).fill(0)
  for (const [t, v] of points) {
    if (v === null || v === undefined) continue
    let b = Math.floor((t - t0) / width)
    if (b >= buckets) b = buckets - 1
    sums[b] += v
    cnts[b] += 1
  }
  const out = []
  for (let b = 0; b < buckets; b++) {
    out.push([t0 + b * width, cnts[b] ? sums[b] / cnts[b] : null])
  }
  return out
}

export function sparkPath(points, w = 120, h = 28, pad = 2, minZero = false) {
  if (!points || points.length < 2) return ''
  let min = Infinity
  let max = -Infinity
  for (const p of points) {
    const v = p[1]
    if (v === null || v === undefined) continue
    if (v < min) min = v
    if (v > max) max = v
  }
  if (!Number.isFinite(min) || !Number.isFinite(max)) return ''
  // minZero：速率/占比类基线锚 0——纯忙窗（如 94~116）不再被 auto-scale 拉满高度画成噪声
  if (minZero) min = Math.min(min, 0)
  if (max - min < 1e-9) {
    if (minZero) { min = 0; max = 1 } else { min -= 1; max += 1 }
  }
  const t0 = points[0][0]
  const t1 = points[points.length - 1][0]
  const span = Math.max(1e-9, t1 - t0)
  let d = ''
  let started = false
  for (const [t, v] of points) {
    if (v === null || v === undefined) { started = false; continue }
    const x = pad + ((t - t0) / span) * (w - pad * 2)
    const y = h - pad - ((v - min) / (max - min)) * (h - pad * 2)
    d += started ? ` L${x.toFixed(1)},${y.toFixed(1)}` : `M${x.toFixed(1)},${y.toFixed(1)}`
    started = true
  }
  return d
}

// ---------------- count-up 数字动画（300ms rAF） ----------------
export function useCountUp(target, duration = 300) {
  const value = ref(0)
  let raf = 0
  // target 可能是 ref/computed 或普通值；getter 必须解包，
  // 否则 watcher 追踪不到值变化（回调只触发一次且拿到 ref 对象）
  const getter = () => (isRef(target) ? target.value : target)
  watch(
    getter,
    (to) => {
      if (typeof to !== 'number' || Number.isNaN(to)) {
        value.value = to
        return
      }
      const from = typeof value.value === 'number' ? value.value : 0
      if (from === to) { value.value = to; return }
      const t0 = performance.now()
      cancelAnimationFrame(raf)
      const step = (now) => {
        const k = Math.min(1, (now - t0) / duration)
        const eased = 1 - Math.pow(1 - k, 3)
        value.value = from + (to - from) * eased
        if (k < 1) raf = requestAnimationFrame(step)
      }
      raf = requestAnimationFrame(step)
    },
    { immediate: true }
  )
  onScopeDispose(() => cancelAnimationFrame(raf))
  return value
}
