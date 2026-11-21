<template>
  <div class="du-scope">
    <div class="du-bar">
      <div class="du-crumb">
        <button class="du-seg" @click="go('/')">/</button>
        <template v-for="(seg, i) in segs" :key="i">
          <span v-if="i > 0" class="du-sep">/</span>
          <button class="du-seg" :class="{ on: i === segs.length - 1 }" @click="go(segPaths[i])">{{ seg }}</button>
        </template>
      </div>
      <span class="du-stat dim">{{ statLine }}</span>
      <span v-if="scanning" class="du-scan"><i class="du-pulse"></i>扫描中 · 已出 {{ blocks }} 块</span>
      <span v-else-if="partial" class="du-warn" title="扫描被中断，结果不完整；可点 ↻ 重扫或进入子目录细看">⚠ 未扫完</span>
      <span class="du-spring"></span>
      <select v-model="minKb" class="du-filter" title="只显示不小于该大小的文件（目录始终显示）">
        <option :value="0">全部文件</option>
        <option :value="1024">≥ 1 MB</option>
        <option :value="102400">≥ 100 MB</option>
        <option :value="1048576">≥ 1 GB</option>
      </select>
      <button class="du-q" title="重扫当前目录" @click="start(cur)">↻</button>
      <button class="du-q du-x" title="关闭磁盘占用视图" @click="$emit('close')">✕</button>
    </div>
    <div class="du-body">
      <div ref="el" class="du-canvas"></div>
      <div class="du-side">
        <div class="du-side-h">最大文件<span v-if="scanning" class="dim">（先到先列）</span></div>
        <div v-if="!topFiles.length" class="dim du-side-empty">{{ scanning ? '等待文件行…' : '该层没有文件（或都被大小过滤了）' }}</div>
        <button v-for="f in topFiles" :key="f.path" class="du-top-row" :title="f.path + '（点开预览）'" @click="$emit('preview', f)">
          <i class="du-top-bar" :style="{ width: barPct(f.kb) }"></i>
          <span class="du-top-n">{{ f.name }}</span><span class="du-top-k mono">{{ kb(f.kb) }}</span>
        </button>
        <div class="du-legend">
          <span><i class="du-sw du-sw-d"></i>目录（点块进入）</span>
          <span><i class="du-sw du-sw-f"></i>文件（点开预览）</span>
          <span><i class="du-sw du-sw-m"></i>挂载点/网络盘（进入后才计容）</span>
        </div>
      </div>
      <div v-if="err" class="du-mask du-err">{{ err }}</div>
    </div>
  </div>
</template>

<script setup>
import { ref, computed, onMounted, onBeforeUnmount, watch, nextTick } from 'vue'
import { fmtBytes } from '../utils'
import { themeState } from '../theme'

const props = defineProps({ dbId: { type: [String, Number], default: '' }, path: { type: String, default: '/' } })
const emit = defineEmits(['close', 'preview', 'nav'])

const el = ref(null)
const cur = ref(props.path || '/')
const scanning = ref(false)
const err = ref('')
const minKb = ref(0)
const blocks = ref(0)
let chart = null
let ro = null
let themeMo = null
let ws = null
let rafId = 0

// 增量累加器：ws 事件逐条并入。du 后序输出=sub 行先于 dir 父行到达；
// dir 行到达=该子树完整可成块；孤儿 sub 挂 pending，父到连坐嵌入。
let acc = null
function newAcc(path) {
  return { path, root: null, partial: false, got: 0,
    dirs: new Map(), subs: new Map(), files: [], mnts: new Set() }
}
const dataView = ref(null)   // {kb, dirs, files, partial}——render/stats 的唯一视图源

function bake() {
  const a = acc
  if (!a) { dataView.value = null; return }
  const dirs = [...a.dirs.values()].sort((x, y) => y.kb - x.kb)
  const kbTotal = a.root != null ? a.root
    : dirs.reduce((s, d) => s + d.kb, 0) + a.files.reduce((s, f) => s + f.kb, 0)
  dataView.value = { kb: kbTotal, dirs, files: a.files, partial: a.partial && !scanning.value, mnts: a.mnts }
}

const segs = computed(() => cur.value.split('/').filter(Boolean))
const segPaths = computed(() => segs.value.map((_, i) => '/' + segs.value.slice(0, i + 1).join('/')))
const partial = computed(() => !!dataView.value?.partial)
const statLine = computed(() => {
  const d = dataView.value
  if (!d) return ''
  return `共 ${fmtBytes(d.kb * 1024)} · 目录 ${d.dirs.length} · 文件 ${d.files.length}${d.files.length >= 500 ? '（封顶）' : ''}`
})
const topFiles = computed(() => (dataView.value?.files || []).slice(0, 8))
function kb(v) { return fmtBytes(v * 1024) }

function cssVar(name, fb) {
  const v = getComputedStyle(document.documentElement).getPropertyValue(name).trim()
  return v || fb
}

function buildData() {
  const d = dataView.value
  if (!d) return []
  const c1 = cssVar("--du-dir", "#1c2c3e")
  const c2 = cssVar("--du-dir2", "#24384e")
  const cf = cssVar("--du-file", "#2f8fb5")
  const cm = cssVar("--du-mnt", "#8f7440")
  const mnt = d.mnts || new Set()
  const nodes = d.dirs.map((x) => ({
    name: x.name, value: x.kb, path: x.path, isDir: true,
    itemStyle: { color: mnt.has(x.path) ? cm : c1 },
    children: x.children.length
      ? x.children.map((c) => ({ name: c.name, value: c.kb, path: c.path, isDir: true, itemStyle: { color: mnt.has(c.path) ? cm : c2 } }))
      : undefined,
  }))
  // 无二级子目录的一级目录=叶子：用二级色区分「可钻」与「到底」；挂载点保持琥珀色
  for (const n of nodes) if (n.isDir && !n.children && !mnt.has(n.path)) n.itemStyle = { color: c2 }
  // 文件色按大小做明度梯度（大=鲜、小=向目录色收敛）：满屏同色蓝=糊（2026-11-21 用户实拍「配色很丑」），
  // 梯度既保「文件=蓝」语义又让大块一眼锁定；sqrt 让中档块也分得开
  const hex2 = (h) => { const x = h.replace("#", ""); return [0, 2, 4].map((i) => parseInt(x.slice(i, i + 2), 16)) }
  const mix = (a, b, t) => `rgb(${a.map((v, i) => Math.round(v + (b[i] - v) * t)).join(",")})`
  const cfA = hex2(cf), c2A = hex2(c2)
  const fmax = Math.max(1, ...d.files.map((f) => f.kb))
  for (const f of d.files) {
    if (f.kb >= minKb.value) nodes.push({ name: f.name, value: f.kb, path: f.path, isDir: false, itemStyle: { color: mix(c2A, cfA, 0.25 + 0.75 * Math.sqrt(f.kb / fmax)) } })
  }
  // 挂载点(网络盘/其他 fs)被 du -x 整体跳过、无容量行——合成占位小块：悬停说明、双击下钻实扫
  if (mnt.size) {
    const parOf = (m) => m.replace(/\/[^/]*$/, '') || '/'
    const present = new Set(d.dirs.map((x) => x.path))
    const minK = d.dirs.length ? Math.min(...d.dirs.map((x) => x.kb)) : 4096
    for (const m of mnt) {
      if (parOf(m) !== cur.value || present.has(m)) continue
      const ph = Math.max(64, Math.min(2048, Math.floor(minK / 8)))
      nodes.push({ name: m.split('/').pop(), value: ph, path: m, isDir: true, isMnt: true, itemStyle: { color: cm } })
    }
  }
  return nodes
}

function render() {
  if (!chart) return
  const nodes = buildData().filter((n) => (n.value || 0) > 0)
  if (!nodes.length) { chart.clear(); return }
  // treemap 不吃 series.color 调色板——色必须显式进每个节点 itemStyle，否则 echarts 默认灰阶≈无色（浅色主题整片白块，2026-11-21 用户实拍）
  const dirC = cssVar("--du-dir", "#1c2c3e")
  const fileC = cssVar("--du-file", "#2f8fb5")
  const gapC = cssVar("--du-gap", "#0a0e17")
  const lineC = cssVar("--du-line", "#31435a")
  const txt = cssVar("--text", "#e6f1ff")
  const dim = cssVar("--text-dim", "#8fa3c8")
  // treemap 的 merge 式增量 setOption 布局会坏（大块失踪/错位，2026-11-21 clear+重放实验对照实锤）：
  // 流式每帧 notMerge 全量重放、动画关——动态感来自「块逐个出现」，非补间动画（SpaceSniffer 同款）。
  chart.setOption({
    animation: false,
    tooltip: {
      formatter: (p) => p.data.isMnt
        ? `挂载点 · 本层不计容<br>${p.data.path}<br><b>双击块进入实扫</b>`
        : `${p.data.isDir ? '目录' : '文件'}<br>${p.data.path || p.name}<br><b>${fmtBytes((p.data.value || 0) * 1024)}</b>`,
    },
    series: [{
      type: 'treemap',
      data: nodes,
      roam: false,
      nodeClick: false,
      breadcrumb: { show: false },
      width: '100%', height: '100%', top: 0, left: 0,
      squareRatio: 0.5 * (1 + Math.sqrt(5)),
      upperLabel: { show: true, height: 18, color: txt, fontSize: 12, fontWeight: 600 },
      label: {
        color: txt, fontSize: 12,
        formatter: (p) => p.data.isMnt ? `${p.name}\n〔挂载点〕` : p.data.isDir && p.data.children ? p.name : `${p.name}\n${fmtBytes((p.data.value || 0) * 1024)}`,
      },
      itemStyle: { borderColor: lineC, borderWidth: 1, gapWidth: 2 },
      levels: [
        { itemStyle: { borderWidth: 0, gapWidth: 3 } },
        { itemStyle: { borderWidth: 1, gapWidth: 1 }, upperLabel: { show: true, height: 16 } },
        { itemStyle: { borderWidth: 1, gapWidth: 1 } },
      ],
    }],
  }, { notMerge: true })
}

function scheduleRender() {
  bake()
  if (rafId) return
  rafId = requestAnimationFrame(() => { rafId = 0; render() })
}

function onMsg(m) {
  const a = acc
  if (!a) return
  if (m.ev === 'mnt') {
    for (const x of m.paths || []) a.mnts.add(x)
  } else if (m.ev === 'file') {
    a.files.push({ name: m.name, path: m.path, kb: m.kb })
    a.files.sort((x, y) => y.kb - x.kb)
  } else if (m.ev === 'dir') {
    const node = { name: m.name, path: m.path, kb: m.kb, children: a.subs.get(m.path) || [] }
    a.subs.delete(m.path)
    for (const c of node.children) a.subs.delete(c.path)   // 二级挂上后从孤儿表除名
    a.dirs.set(m.path, node)
  } else if (m.ev === 'sub') {
    const par = m.path.replace(/\/[^/]*$/, '') || '/'
    const pn = a.dirs.get(par)
    if (pn) { pn.children.push({ name: m.name, path: m.path, kb: m.kb }) }
    else {
      const arr = a.subs.get(par) || []
      arr.push({ name: m.name, path: m.path, kb: m.kb })
      a.subs.set(par, arr)
    }
  } else if (m.ev === 'root') {
    a.root = m.kb
  } else if (m.ev === 'done') {
    a.partial = !!m.partial
    scanning.value = false
  } else if (m.ev === 'err') {
    scanning.value = false
    err.value = m.msg || '扫描失败'
    setTimeout(() => { err.value = '' }, 5000)
    return
  }
  a.got++
  blocks.value = a.dirs.size + a.subs.size + a.files.length
  scheduleRender()
}

function start(path) {
  err.value = ''
  if (ws) { try { ws.close() } catch { /* 已断 */ } ws = null }
  acc = newAcc(path)
  cur.value = path
  emit('nav', path)   // 联动：钻块/点面包屑=换目录，宿主文件列表同步跟进
  dataView.value = null
  blocks.value = 0
  scanning.value = true
  const proto = location.protocol === 'https:' ? 'wss:' : 'ws:'
  ws = new WebSocket(`${proto}//${location.host}/api/hosts/${props.dbId}/files/du_stream` +
    `?path=${encodeURIComponent(path)}`)
  ws.onmessage = (e) => { try { onMsg(JSON.parse(e.data)) } catch { /* 坏帧忽略 */ } }
  ws.onclose = () => { scanning.value = false; bake() }
  ws.onerror = () => {
    if (!acc || acc.got === 0) {
      err.value = '扫描连接失败'
      setTimeout(() => { err.value = '' }, 4000)
    }
  }
}

function go(p) { if (p !== cur.value) start(p) }
function barPct(v) {
  const mx = dataView.value?.files?.[0]?.kb || 1
  return Math.max(4, Math.round((v / mx) * 100)) + '%'
}

onMounted(async () => {
  start(cur.value)               // 先发起 ws，echarts chunk 编译不挡扫描
  await nextTick()
  const ed = await import('../theme/echarts-treemap')
  if (!el.value) return
  chart = ed.echarts.init(el.value)
  el.value.__duChart = chart     // e2e 钩子：断言块数随事件增长（动态性证据）
  chart.on('click', (p) => {
    const d = p?.data
    if (!d || !d.path) return
    if (d.isDir) start(d.path)
    else emit('preview', { name: d.name, path: d.path, kb: d.value })   // 文件块=点文件：走 FilePanel 侧栏预览（文本/图/视频/音频同款）
  })
  // 挂载瞬间 flex 盒可能未定型（0 高）：treemap 布局一旦按错盒算过，resize 只换视口不重排——必须 resize+全量重放（2026-11-21 布局半截实锤）
  ro = new ResizeObserver(() => { try { if (chart) { chart.resize(); render() } } catch { /* 卸载竞态 */ } })
  ro.observe(el.value)
  // echarts 吃的是 cssVar 快照色——切主题(html[data-theme])不会自动重取：必须监听并重放（2026-11-21 用户实拍「配色没跟着主题变」）
  themeMo = new MutationObserver(() => { try { if (chart) render() } catch { /* 卸载竞态 */ } })
  themeMo.observe(document.documentElement, { attributes: true, attributeFilter: ['data-theme'] })
  if (dataView.value) render()
})
onBeforeUnmount(() => {
  if (rafId) cancelAnimationFrame(rafId)
  if (ws) { try { ws.close() } catch { /* 已断 */ } }
  ro && ro.disconnect(); chart && chart.dispose(); chart = null
})
watch(minKb, () => render())
// 联动：文件列表路径变了（输入框/列点击）→ 本视图换目录重扫；同值不重扫防回环
watch(() => props.path, (p) => { if (p && p !== cur.value) start(p) })
watch(() => themeState.version, () => render())
</script>

<style scoped>
.du-scope { display: flex; flex-direction: column; flex: 1; min-height: 0; gap: 6px; }
.du-bar { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }
.du-crumb { display: flex; align-items: center; min-width: 0; overflow-x: auto; white-space: nowrap; scrollbar-width: none; }
.du-crumb::-webkit-scrollbar { height: 0; }
/* 面包屑=文字链，不是徽章（2026-11-21 用户实拍灰底徽章条很丑——根因是 .du-seg 无样式，掉进全局 button 皮肤） */
.du-seg { background: none; border: none; padding: 2px 4px; border-radius: 4px; color: var(--lc-text, #cfd8e3); font: inherit; font-size: 13px; cursor: pointer; }
.du-seg:hover { color: var(--lc-primary, #409eff); background: rgba(128, 140, 160, 0.12); }
.du-seg.on { color: var(--lc-primary, #409eff); font-weight: 600; cursor: default; }
.du-sep { color: var(--lc-text-muted, #8b93a3); font-size: 12px; padding: 0 1px; }
.du-stat { font-size: 12px; }
.du-scan { display: inline-flex; align-items: center; gap: 6px; font-size: 12px; color: var(--lc-primary, #409eff); }
.du-pulse { width: 26px; height: 3px; border-radius: 2px; background: linear-gradient(90deg, transparent, var(--lc-primary, #409eff), transparent); animation: du-pulse 1.1s ease-in-out infinite; }
@keyframes du-pulse { 0% { opacity: .25; transform: translateX(-6px); } 50% { opacity: 1; } 100% { opacity: .25; transform: translateX(6px); } }
.du-spring { flex: 1; }
.du-warn { font-size: 12px; color: #e6a23c; }
.du-filter { font-size: 12px; background: transparent; color: var(--lc-text, #ddd); border: none; border-bottom: 1px solid var(--lc-border, #333); border-radius: 0; padding: 2px 2px; }
.du-body { position: relative; flex: 1; min-height: 0; display: flex; gap: 8px; }
.du-canvas { flex: 1; min-width: 0; min-height: 0; }
.du-side { flex: 0 0 250px; border: 1px solid var(--lc-border, #333); border-radius: 8px; background: var(--inset-bg, rgba(0,0,0,.25)); padding: 8px 10px; overflow-y: auto; display: flex; flex-direction: column; gap: 4px; }
.du-side-h { font-size: 11px; letter-spacing: 1.5px; color: var(--lc-text-muted, #8b93a3); font-weight: 600; }
.du-side-empty { font-size: 12px; padding: 6px 0; }
.du-top-row { position: relative; display: flex; justify-content: space-between; gap: 8px; background: none; border: none; border-radius: 5px; color: var(--lc-text, #ddd); font: inherit; font-size: 12px; padding: 4px 6px; cursor: pointer; text-align: left; overflow: hidden; }
.du-top-bar { position: absolute; left: 0; top: 0; bottom: 0; background: var(--du-file, #1f6f8f); opacity: .14; border-radius: 5px 0 0 5px; }
.du-top-row:hover { background: color-mix(in srgb, var(--lc-primary, #409eff) 12%, transparent); }
.du-top-n { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; min-width: 0; }
.du-top-k { flex: none; color: var(--lc-text-muted, #8b93a3); }
.du-legend { margin-top: auto; padding-top: 8px; display: flex; flex-direction: column; gap: 4px; font-size: 11px; color: var(--lc-text-muted, #8b93a3); }
.du-sw { display: inline-block; width: 10px; height: 10px; border-radius: 2px; margin-right: 6px; vertical-align: -1px; }
.du-sw-d { background: var(--du-dir2, #24384e); border: 1px solid var(--du-dir, #1c2c3e); }
.du-sw-f { background: var(--du-file, #2f8fb5); }
.du-sw-m { background: var(--du-mnt, #8f7440); }
.du-mask { position: absolute; inset: 0; display: flex; align-items: center; justify-content: center; background: var(--inset-bg-strong, rgba(0,0,0,.45)); color: var(--lc-text-muted, #999); font-size: 13px; border-radius: 8px; }
.du-err { color: #f56c6c; }
.mono { font-family: ui-monospace, Menlo, Consolas, monospace; }
</style>
