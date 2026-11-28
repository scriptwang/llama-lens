<template>
<div class="analytics">
  <section class="glass card">
    <div class="card-head">
      <h2>网关分析（含归档库）</h2>
      <div class="head-ops">
        <button class="mini" :disabled="busy" @click="rescan">重扫数据</button>
        <button class="mini" :disabled="busy" @click="load">刷新</button>
      </div>
    </div>
    <!-- 时间带：与观测页/功耗页/监控页同款控件（.time-bar 多处同步义务见 PowerTab 注释） -->
    <div class="time-bar">
      <span class="tb-label">时间范围</span>
      <span class="win-switch mono">
        <button v-for="p in AN_PRESETS" :key="p.k" :class="{ on: anWin === p.k && !anCustom }"
                @click="pickWin(p.k)">{{ p.label }}</button>
        <button :class="{ on: !!anCustom }" @click="toggleCustom">自定义</button>
      </span>
      <el-date-picker v-if="anCustom" v-model="anCustom" type="datetimerange" size="small"
                      range-separator="~" start-placeholder="开始时间" end-placeholder="结束时间"
                      :shortcuts="anShortcuts" @change="load" />
      <span class="dim mono tb-range">{{ rangeText }}</span>
    </div>
    <div class="totals">
      <div><span class="big">{{ fmtNum(t.reqs || 0) }}</span><span class="lbl">请求</span></div>
      <div><span class="big">{{ fmtNum((t.ptok || 0) + (t.ctok || 0)) }}</span><span class="lbl">tokens</span></div>
      <div><span class="big">{{ (t.cost || 0).toFixed(2) }}</span><span class="lbl">费用（元）</span></div>
      <div><span class="big">{{ errRate }}</span><span class="lbl">错误率</span></div>
      <div><span class="big">{{ avgTtft }}</span><span class="lbl">平均 TTFT</span></div>
      <div><span class="big">{{ avgTotal }}</span><span class="lbl">平均总耗时</span></div>
    </div>
  </section>

  <section class="glass card">
    <h2>每日趋势</h2>
    <div ref="seriesEl" class="chart h220"></div>
  </section>

  <section class="glass card">
    <h2>链路：用户 → Key → 模型 → 主机</h2>
    <p class="dim hint">按请求数取头部链路；数据来自 analytics.db 小时级快照（含全部归档库）。</p>
    <div ref="sankeyEl" class="chart h360"></div>
  </section>

  <section class="glass card">
    <h2>时段热力（周 × 小时）</h2>
    <div ref="heatEl" class="chart h260"></div>
  </section>

  <section class="glass card">
    <div class="card-head">
      <h2>内容分析：词频与关联</h2>
      <div class="head-ops">
        <select v-model="cUser" class="sel" @change="loadContent">
          <option value="">全部用户</option>
          <option v-for="u in userOpts" :key="u" :value="u">{{ u }}</option>
        </select>
        <select v-model="cKey" class="sel" @change="loadContent">
          <option value="">全部 Key</option>
          <option v-for="k in keyOpts" :key="k.id" :value="k.id">{{ k.name || k.id.slice(0, 12) }}</option>
        </select>
        <select v-model="cSide" class="sel" @change="loadContent">
          <option value="both">请求+响应</option>
          <option value="req">仅请求</option>
          <option value="resp">仅响应</option>
        </select>
      </div>
    </div>
    <p class="dim hint">词频 = 用户消息（system/developer 系统提示词不计）与模型回复文本，jieba 分词、停用词滤除；
      关系图 = 同一请求内共同出现的词对（Top 词间）。时间窗随上方时间带；每侧报文计前 16KB。</p>
    <div class="content-grid">
      <div ref="wordsEl" class="chart h320"></div>
      <div ref="graphEl" class="chart h320"></div>
    </div>
    <p v-if="cDone && !cData.words.length" class="dim">窗口内无内容数据（可能多为无报文的拒绝行，或内容扫描未跑完——「重扫数据」会继续补扫）。</p>
  </section>

  <div class="top-grid">
    <section class="glass card">
      <h2>Top 模型</h2>
      <table class="keys"><thead><tr><th>模型</th><th>请求</th><th>tokens</th><th>费用</th></tr></thead>
        <tbody><tr v-for="r in top.models" :key="r.g">
          <td>{{ r.g || '(未知)' }}</td><td>{{ fmtNum(r.reqs) }}</td><td>{{ fmtNum(r.tokens) }}</td><td>{{ (r.cost || 0).toFixed(3) }}</td>
        </tr></tbody></table>
      <p v-if="!top.models.length" class="dim">暂无数据</p>
    </section>
    <section class="glass card">
      <h2>Top 用户</h2>
      <table class="keys"><thead><tr><th>用户</th><th>请求</th><th>tokens</th><th>费用</th></tr></thead>
        <tbody><tr v-for="r in top.users" :key="r.g">
          <td>{{ r.g || '(未归属)' }}</td><td>{{ fmtNum(r.reqs) }}</td><td>{{ fmtNum(r.tokens) }}</td><td>{{ (r.cost || 0).toFixed(3) }}</td>
        </tr></tbody></table>
      <p v-if="!top.users.length" class="dim">暂无数据</p>
    </section>
    <section class="glass card">
      <h2>Top Key</h2>
      <table class="keys"><thead><tr><th>Key</th><th>请求</th><th>tokens</th><th>费用</th></tr></thead>
        <tbody><tr v-for="r in top.keys" :key="r.g">
          <td>{{ (r.g || '(无)').slice(0, 14) }}</td><td>{{ fmtNum(r.reqs) }}</td><td>{{ fmtNum(r.tokens) }}</td><td>{{ (r.cost || 0).toFixed(3) }}</td>
        </tr></tbody></table>
      <p v-if="!top.keys.length" class="dim">暂无数据</p>
    </section>
  </div>
</div>
</template>

<script setup>
import { computed, nextTick, onBeforeUnmount, onMounted, ref } from 'vue'
import { ElMessage } from 'element-plus'
import { api } from '../api'
import { chartTheme } from '../theme'

const busy = ref(false)
const t = ref({})
const top = ref({ models: [], users: [], keys: [] })
const seriesEl = ref(null)
const sankeyEl = ref(null)
const heatEl = ref(null)
let ed = null
const charts = []

// ---- 时间带：预设与换算照抄观测页口径（[start,end) epoch 秒） ----
const AN_PRESETS = [
  { k: 'today', label: '今日' },
  { k: 'yday', label: '昨日' },
  { k: 'd1', label: '24h', s: 86400 },
  { k: 'd7', label: '7d', s: 604800 },
  { k: 'd30', label: '30d', s: 2592000 },
]
const anWin = ref('d30')
const anCustom = ref(null)          // [startMs,endMs]：非空 = 自定义区间
function anSecs() {
  const now = Date.now()
  if (anCustom.value && anCustom.value[0] && anCustom.value[1]) {
    return [Math.floor(anCustom.value[0] / 1000), Math.floor(anCustom.value[1] / 1000)]
  }
  if (anWin.value === 'today') {
    const d = new Date(); d.setHours(0, 0, 0, 0)
    return [Math.floor(d.getTime() / 1000), Math.floor(now / 1000)]
  }
  if (anWin.value === 'yday') {
    const e = new Date(); e.setHours(0, 0, 0, 0)
    const st = new Date(e); st.setDate(st.getDate() - 1)
    return [Math.floor(st.getTime() / 1000), Math.floor(e.getTime() / 1000)]
  }
  const pr = AN_PRESETS.find((x) => x.k === anWin.value) || AN_PRESETS[4]
  return [Math.floor(now / 1000) - pr.s, Math.floor(now / 1000)]
}
function pickWin(k) { anCustom.value = null; anWin.value = k; load() }
function toggleCustom() {
  if (anCustom.value) { anCustom.value = null; anWin.value = 'd30'; load() }
  else {
    const now = Date.now()
    anCustom.value = [now - 7 * 86400000, now]
    anWin.value = ''
    load()
  }
}
function fmtSec(ts) {
  const d = new Date(ts * 1000)
  const p = (n) => String(n).padStart(2, '0')
  return p(d.getMonth() + 1) + '-' + p(d.getDate()) + ' ' + p(d.getHours()) + ':' + p(d.getMinutes())
}
const rangeText = computed(() => {
  const [st, en] = anSecs()
  const span = en - st
  const u = span >= 86400 ? (span / 86400).toFixed(1) + 'd' : Math.max(1, Math.round(span / 3600)) + 'h'
  return fmtSec(st) + ' ~ ' + fmtSec(en) + ' · ' + u
})
const anShortcuts = [
  { text: '最近24小时', value: () => { const e = new Date(); return [new Date(e - 86400000), e] } },
  { text: '今日', value: () => { const d = new Date(); d.setHours(0, 0, 0, 0); return [d, new Date()] } },
  { text: '昨日', value: () => { const e = new Date(); e.setHours(0, 0, 0, 0); const st = new Date(e); st.setDate(st.getDate() - 1); return [st, e] } },
  { text: '最近7天', value: () => { const e = new Date(); return [new Date(e - 7 * 86400000), e] } },
  { text: '最近30天', value: () => { const e = new Date(); return [new Date(e - 30 * 86400000), e] } },
  { text: '本月', value: () => { const d = new Date(); return [new Date(d.getFullYear(), d.getMonth(), 1), new Date()] } },
]

const fmtNum = (n) => (n >= 1e6 ? (n / 1e6).toFixed(2) + 'M' : n >= 1e3 ? (n / 1e3).toFixed(1) + 'k' : String(n || 0))
const errRate = computed(() => {
  const reqs = t.value.reqs || 0
  return reqs ? (((t.value.err || 0) / reqs) * 100).toFixed(1) + '%' : '—'
})
const avgTtft = computed(() => (t.value.ttft_n ? Math.round(t.value.ttft_sum / t.value.ttft_n) + 'ms' : '—'))
const avgTotal = computed(() => (t.value.total_n ? Math.round(t.value.total_sum / t.value.total_n) + 'ms' : '—'))

function mkChart(el) {
  const c = ed.echarts.init(el, null, { renderer: 'canvas' })
  charts.push(c)
  return c
}
const onResize = () => charts.forEach((c) => c.resize())
const onResizeC = () => cCharts.forEach((c) => c.resize())

async function load() {
  busy.value = true
  try {
    const [start, end] = anSecs()
    const d = await api.gatewayAnalytics(start, end)
    t.value = d.totals || {}
    top.value = d.top || { models: [], users: [], keys: [] }
    await render(d)
    loadContent()   // 时间带是全页时间入口：统计与内容分析同窗联动
  } catch (e) {
    ElMessage.error(e.message)
  } finally {
    busy.value = false
  }
}

async function rescan() {
  busy.value = true
  try {
    await api.gatewayAnalyticsRefresh()
    const [start, end] = anSecs()
    const d = await api.gatewayAnalytics(start, end)
    t.value = d.totals || {}
    top.value = d.top || { models: [], users: [], keys: [] }
    await render(d)
    await api.gatewayContentRefresh()
    await loadContent()
    ElMessage.success('已重扫（统计+内容）')
  } catch (e) {
    ElMessage.error(e.message)
  } finally {
    busy.value = false
  }
}

// ---- 内容分析：词频 + 共现关系（时间窗随时间带；用户/Key/side 独立筛选） ----
const cUser = ref('')
const cKey = ref('')
const cSide = ref('both')
const cBusy = ref(false)
const cDone = ref(false)
const cData = ref({ words: [], pairs: [], docs: 0 })
const wordsEl = ref(null)
const graphEl = ref(null)
const keyOpts = ref([])
const userOpts = computed(() => (top.value.users || []).map((u) => u.g).filter(Boolean))
let wChart = null
let gChart = null
const cCharts = []

async function loadContent() {
  cBusy.value = true
  try {
    const [start, end] = anSecs()
    const d = await api.gatewayContent({
      q_user: cUser.value, api_key_id: cKey.value, side: cSide.value,
      start, end, top: 20, edges: 24,
    })
    cData.value = d
    cDone.value = true
    await nextTick()
    renderContent(d)
  } catch (e) {
    ElMessage.error(e.message)
  } finally {
    cBusy.value = false
  }
}

async function renderContent(d) {
  if (!ed) ed = await import('../theme/echarts-analytics')
  const th = chartTheme()
  const mono = { fontFamily: 'ui-monospace, SFMono-Regular, Menlo, Consolas, monospace' }
  if (!wChart && wordsEl.value) { wChart = ed.echarts.init(wordsEl.value); cCharts.push(wChart) }
  if (!gChart && graphEl.value) { gChart = ed.echarts.init(graphEl.value); cCharts.push(gChart) }
  if (!wChart || !gChart) return
  const words = (d.words || []).slice().reverse()
  wChart.setOption({
    backgroundColor: 'transparent', animation: false,
    grid: { left: 120, right: 44, top: 8, bottom: 22 },
    tooltip: { trigger: 'item', textStyle: { color: th.tooltipText, fontSize: 11, ...mono } },
    xAxis: { type: 'value', axisLabel: { color: th.dim, fontSize: 10, ...mono },
      splitLine: { lineStyle: { color: th.splitLine } } },
    yAxis: { type: 'category', data: words.map((w) => w.w),
      axisLabel: { color: th.text || '#cbd5e1', fontSize: 10, ...mono },
      axisLine: { lineStyle: { color: th.axisLine } } },
    series: [{ type: 'bar', data: words.map((w) => w.n), barMaxWidth: 11,
      itemStyle: { color: '#4fd1c5', opacity: 0.82, borderRadius: [0, 3, 3, 0] },
      label: { show: true, position: 'right', color: th.dim, fontSize: 10, ...mono } }],
  }, true)
  const nodes = (d.words || []).map((w) => ({
    name: w.w, value: w.n, symbolSize: 10 + Math.min(26, Math.sqrt(w.n) * 1.4),
  }))
  const links = (d.pairs || []).map((p) => ({ source: p.a, target: p.b, value: p.n }))
  const maxPair = links.length ? links[0].value : 1
  links.forEach((l) => { l.lineStyle = { width: 0.8 + 2.2 * (l.value / maxPair) } })
  gChart.setOption({
    // graph 的 force 布局靠动画帧迭代——这里绝不能 animation:false，
    // 否则节点停在初始堆叠位（实测 2026-11-28「显示坏掉」根因）
    backgroundColor: 'transparent', animation: true,
    tooltip: {
      trigger: 'item', textStyle: { color: th.tooltipText, fontSize: 11, ...mono },
      formatter: (p) => (p.dataType === 'edge'
        ? `${p.data.source} × ${p.data.target}：同现 ${p.data.value} 次`
        : `${p.name}：词频 ${p.value || 0}`),
    },
    series: [{
      type: 'graph', layout: 'force', left: 10, right: 10, top: 10, bottom: 10,
      data: nodes, links, roam: true, draggable: true,
      // circular 初始环形：收敛前也读得出结构，不是一团随机点
      force: { init: 'circular', repulsion: 320, edgeLength: [80, 160], gravity: 0.06 },
      lineStyle: { color: '#5a6b8c', opacity: 0.45, curveness: 0.12 },
      itemStyle: { color: '#4fd1c5' },
      label: { show: true, position: 'right', color: th.text || '#cbd5e1', fontSize: 10, ...mono },
      emphasis: { focus: 'adjacency', lineStyle: { width: 2.5, opacity: 0.9 } },
    }],
  }, true)
}

async function render(d) {
  if (!ed) ed = await import('../theme/echarts-analytics')
  const th = chartTheme()
  const mono = { fontFamily: 'ui-monospace, SFMono-Regular, Menlo, Consolas, monospace' }
  // 每日趋势
  const sc = charts[0] || mkChart(seriesEl.value)
  sc.setOption({
    backgroundColor: 'transparent',
    animation: false,
    grid: { left: 56, right: 56, top: 28, bottom: 24 },
    tooltip: { trigger: 'axis', textStyle: { color: th.tooltipText, fontSize: 11, ...mono } },
    xAxis: { type: 'category', data: (d.series || []).map((s) => s.d),
      axisLabel: { color: th.dim, fontSize: 10, ...mono }, axisLine: { lineStyle: { color: th.axisLine } } },
    yAxis: [
      { type: 'value', name: '请求', axisLabel: { color: th.dim, fontSize: 10, ...mono }, splitLine: { lineStyle: { color: th.splitLine } } },
      { type: 'value', name: 'tokens', axisLabel: { color: th.dim, fontSize: 10, ...mono }, splitLine: { show: false } },
    ],
    series: [
      { name: '请求', type: 'line', smooth: false, symbol: 'none', data: (d.series || []).map((s) => s.reqs),
        lineStyle: { color: th.accent || '#4fd1c5' }, itemStyle: { color: th.accent || '#4fd1c5' } },
      { name: 'tokens', type: 'line', yAxisIndex: 1, smooth: false, symbol: 'none', data: (d.series || []).map((s) => s.tokens),
        lineStyle: { color: '#7f9cf5', type: 'dashed' }, itemStyle: { color: '#7f9cf5' } },
    ],
  }, true)
  // sankey：层深配色（与全站暗色主题同调，不用默认调色板）
const SK_COLORS = ['#4fd1c5', '#6f8fc9', '#b09355', '#8d7bb0']
  const sk = charts[1] || mkChart(sankeyEl.value)
  sk.setOption({
    backgroundColor: 'transparent',
    animation: false,
    tooltip: { trigger: 'item', textStyle: { color: th.tooltipText, fontSize: 11, ...mono } },
    series: [{
      type: 'sankey', left: 8, right: 130, top: 10, bottom: 6,
      nodeWidth: 10, nodeGap: 8,
      emphasis: { focus: 'adjacency' },
      lineStyle: { color: 'gradient', opacity: 0.28 },
      label: { color: th.text || '#cbd5e1', fontSize: 10, ...mono },
      itemStyle: { borderWidth: 0 },
      levels: [
        { depth: 0, itemStyle: { color: '#4fd1c5' } },
        { depth: 1, itemStyle: { color: '#7f9cf5' } },
        { depth: 2, itemStyle: { color: '#c4a35a' } },
        { depth: 3, itemStyle: { color: '#9f7aea' } },
      ],
      data: ((d.sankey && d.sankey.nodes) || []).map((nd) => {
        const dep = nd.depth != null ? nd.depth
          : (nd.name || '').startsWith('用户:') ? 0
          : (nd.name || '').startsWith('Key:') ? 1
          : (nd.name || '').startsWith('模型:') ? 2 : 3
        return { ...nd, depth: dep, itemStyle: { color: SK_COLORS[Math.min(dep, 3)] } }
      }),
      links: (d.sankey && d.sankey.links) || [],
    }],
  }, true)
  // heatmap
  const hm = charts[2] || mkChart(heatEl.value)
  const wd = ['日', '一', '二', '三', '四', '五', '六']
  hm.setOption({
    backgroundColor: 'transparent',
    animation: false,
    grid: { left: 40, right: 20, top: 10, bottom: 46 },
    tooltip: { textStyle: { color: th.tooltipText, fontSize: 11, ...mono } },
    xAxis: { type: 'category', data: Array.from({ length: 24 }, (_, i) => String(i)),
      axisLabel: { color: th.dim, fontSize: 9, ...mono }, axisLine: { lineStyle: { color: th.axisLine } }, splitArea: { show: false } },
    yAxis: { type: 'category', data: wd, axisLabel: { color: th.dim, fontSize: 10, ...mono }, axisLine: { lineStyle: { color: th.axisLine } } },
    visualMap: { min: 0, max: Math.max(1, ...(d.heatmap || []).map((x) => x[2])), calculable: false,
      orient: 'horizontal', left: 'center', bottom: 0, itemHeight: 80,
      textStyle: { color: th.dim, fontSize: 10 },
      inRange: { color: ['#1a2332', '#2c4a52', '#4fd1c5'] } },
    series: [{ type: 'heatmap', data: d.heatmap || [],
      emphasis: { itemStyle: { borderColor: '#4fd1c5', borderWidth: 1 } } }],
  }, true)
}

onMounted(async () => {
  window.addEventListener('resize', onResize)
  window.addEventListener('resize', onResizeC)
  await load()
  api.gatewayKeys().then((d) => { keyOpts.value = d.keys || [] }).catch(() => {})
})
onBeforeUnmount(() => {
  window.removeEventListener('resize', onResize)
  window.removeEventListener('resize', onResizeC)
  charts.forEach((c) => c.dispose())
  charts.length = 0
  cCharts.forEach((c) => c.dispose())
  cCharts.length = 0
  wChart = null
  gChart = null
})
</script>

<style scoped>
.card { padding: 14px 16px; margin-bottom: 14px; }
.card h2 { font-size: 13px; margin: 0 0 8px; }
.card-head { display: flex; align-items: center; justify-content: space-between; margin-bottom: 12px; }
.head-ops { display: flex; gap: 8px; align-items: center; }
.hint { font-size: 11px; margin: 0 0 8px; }
/* 分析 Tab 时间带：与观测/功耗/监控同款控件。.time-bar 样式多副本同步义务见 PowerTab 注释 */
.time-bar {
  display: flex; align-items: center; gap: 10px; flex-wrap: wrap;
  margin: 0 0 14px; padding: 8px 12px;
  border: 1px solid var(--card-border); border-radius: 9px; background: var(--inset-bg);
}
.tb-label { font-size: 12px; color: var(--text-dim); font-weight: 600; }
.tb-range { margin-left: auto; font-size: 11px; }
.win-switch { display: inline-flex; gap: 4px; margin-left: 0; }
.win-switch button {
  background: transparent;
  border: 1px solid var(--card-border);
  color: var(--text-dim);
  font-size: 11px;
  padding: 2px 10px;
  border-radius: 12px;
  cursor: pointer;
}
.win-switch button.on {
  color: var(--cyan);
  border-color: rgba(0, 229, 255, 0.5);
  background: rgba(0, 229, 255, 0.08);
}
.time-bar :deep(.el-date-editor--datetimerange) { width: 300px; }
.totals { display: flex; gap: 26px; flex-wrap: wrap; }
.totals > div { display: flex; flex-direction: column; }
.big { font-size: 20px; font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace; }
.lbl { font-size: 11px; color: var(--text-faint); }
.chart { width: 100%; }
.h220 { height: 220px; }
.h260 { height: 260px; }
.h320 { height: 380px; }
.h360 { height: 360px; }
.content-grid { display: grid; grid-template-columns: minmax(300px, 1fr) minmax(340px, 1.25fr); gap: 10px; }
@media (max-width: 900px) { .content-grid { grid-template-columns: 1fr; } }
.sel {
  background: var(--inset-bg); color: var(--text);
  border: 1px solid var(--card-border); border-radius: 7px;
  font-size: 12px; padding: 3px 8px;
}
.top-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(280px, 1fr)); gap: 14px; }
table.keys { width: 100%; border-collapse: collapse; font-size: 12px; }
table.keys th { text-align: left; color: var(--text-faint); font-weight: 400; font-size: 11px; padding: 4px 6px; }
table.keys td { padding: 4px 6px; font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace; font-size: 11px; }
</style>
