<template>
  <div class="du-scope">
    <div class="du-bar">
      <div class="du-crumb">
        <button class="du-seg" @click="go('/')">/</button>
        <template v-for="(seg, i) in segs" :key="i">
          <span class="du-sep">/</span>
          <button class="du-seg" @click="go(segPaths[i])">{{ seg }}</button>
        </template>
      </div>
      <span class="du-stat dim">{{ statLine }}</span>
      <span v-if="partial" class="du-warn" title="远端统计超过硬超时，只得到部分结果；可用更大超时重扫或进入子目录细看">⚠ 未扫完</span>
      <select v-model="minKb" class="du-filter" title="只显示不小于该大小的文件（目录始终显示）">
        <option :value="0">全部文件</option>
        <option :value="1024">≥ 1 MB</option>
        <option :value="102400">≥ 100 MB</option>
        <option :value="1048576">≥ 1 GB</option>
      </select>
      <button class="du-q" title="重扫当前目录" @click="fetchTree(cur)">↻</button>
      <button class="du-q" title="提高本次扫描超时（慢挂载/巨目录），再点回落 30s" @click="bumpT">超时 {{ tS }}s</button>
      <button class="du-q du-x" title="关闭磁盘占用视图" @click="$emit('close')">✕</button>
    </div>
    <div class="du-body">
      <div ref="el" class="du-canvas"></div>
      <div class="du-side">
        <div class="du-side-h">本层最大文件</div>
        <div v-if="!topFiles.length" class="dim du-side-empty">该层没有文件（或都被大小过滤了）</div>
        <button v-for="f in topFiles" :key="f.path" class="du-top-row" :title="f.path + '（点开预览）'" @click="$emit('preview', f)">
          <span class="du-top-n">{{ f.name }}</span><span class="du-top-k mono">{{ kb(f.kb) }}</span>
        </button>
        <div class="du-legend">
          <span><i class="du-sw du-sw-d"></i>目录（点块进入）</span>
          <span><i class="du-sw du-sw-f"></i>文件（点开预览）</span>
        </div>
      </div>
    </div>
    <div v-if="loading" class="du-mask">扫描中… 远端硬超时 {{ tS }}s，扫多少算多少</div>
    <div v-if="err" class="du-mask du-err">{{ err }}</div>
  </div>
</template>

<script setup>
import { ref, computed, onMounted, onBeforeUnmount, watch, nextTick } from 'vue'
import http from '../api/client'
import { fmtBytes } from '../utils'
import { themeState } from '../theme'

const props = defineProps({ dbId: { type: [String, Number], default: '' }, initialPath: { type: String, default: '/' } })
defineEmits(['close', 'preview'])

const el = ref(null)
const cur = ref(props.initialPath || '/')
const data = ref(null)         // {kb, dirs, files, partial}
const loading = ref(false)
const err = ref('')
const minKb = ref(0)
const tS = ref(30)
let chart = null
let ro = null

const segs = computed(() => cur.value.split('/').filter(Boolean))
const segPaths = computed(() => segs.value.map((_, i) => '/' + segs.value.slice(0, i + 1).join('/')))
const partial = computed(() => !!data.value?.partial)
const statLine = computed(() => {
  const d = data.value
  if (!d) return ''
  return `共 ${fmtBytes(d.kb * 1024)} · 目录 ${d.dirs.length} · 文件 ${d.files.length}${d.files.length >= 500 ? '（封顶）' : ''}`
})
const topFiles = computed(() => (data.value?.files || []).slice(0, 8))
function kb(v) { return fmtBytes(v * 1024) }

function cssVar(name, fb) {
  const v = getComputedStyle(document.documentElement).getPropertyValue(name).trim()
  return v || fb
}

function buildData() {
  const d = data.value
  if (!d) return []
  const nodes = d.dirs.map((x) => ({
    name: x.name, value: x.kb, path: x.path, isDir: true,
    children: x.children.length
      ? x.children.map((c) => ({ name: c.name, value: c.kb, path: c.path, isDir: true }))
      : undefined,
  }))
  for (const f of d.files) {
    if (f.kb >= minKb.value) nodes.push({ name: f.name, value: f.kb, path: f.path, isDir: false })
  }
  return nodes
}

function render() {
  if (!chart) return
  const nodes = buildData().filter((n) => (n.value || 0) > 0)
  if (!nodes.length) { chart.clear(); return }
  const dirC = cssVar('--cyan', '#00e5ff')
  const fileC = cssVar('--amber', '#ffc53d')
  const txt = cssVar('--text', '#e6f1ff')
  const dim = cssVar('--text-dim', '#8fa3c8')
  chart.setOption({
    color: [dirC, fileC],
    tooltip: {
      formatter: (p) => `${p.data.isDir ? '目录' : '文件'}<br>${p.data.path || p.name}<br><b>${fmtBytes((p.data.value || 0) * 1024)}</b>`,
    },
    series: [{
      type: 'treemap',
      data: nodes,
      roam: false,
      nodeClick: false,
      breadcrumb: { show: false },
      width: '100%', height: '100%', top: 0, left: 0,
      squareRatio: 0.5 * (1 + Math.sqrt(5)),
      upperLabel: { show: true, height: 18, color: dim, fontSize: 11 },
      label: {
        color: txt, fontSize: 12,
        formatter: (p) => p.data.isDir && p.data.children ? p.name : `${p.name}\n${fmtBytes((p.data.value || 0) * 1024)}`,
      },
      itemStyle: { borderColor: cssVar('--bg', '#0a0e17'), borderWidth: 1, gapWidth: 1 },
      levels: [
        { itemStyle: { borderWidth: 0, gapWidth: 2 } },
        { itemStyle: { borderWidth: 1, gapWidth: 1 }, upperLabel: { show: true, height: 16 } },
        { itemStyle: { borderWidth: 1, gapWidth: 1 }, color: fileC, colorMappingBy: 'value' },
      ],
    }],
  })
}

async function fetchTree(path) {
  err.value = ''
  loading.value = true
  try {
    data.value = await http.get(`/hosts/${props.dbId}/files/du_tree`,
      { params: { path, timeout_s: tS.value }, silent: true, timeout: (tS.value + 20) * 1000 })
    cur.value = data.value.path
    render()
  } catch (e) {
    err.value = e?.msg || e?.message || '扫描失败'
    setTimeout(() => { err.value = '' }, 4000)
  } finally {
    loading.value = false
  }
}

function go(p) { if (p !== cur.value) fetchTree(p) }
function bumpT() { tS.value = tS.value >= 120 ? 30 : (tS.value >= 30 ? 60 : tS.value + 15); fetchTree(cur.value) }

onMounted(async () => {
  fetchTree(cur.value)   // 先发起请求；echarts chunk 编译可能慢于 30s 远端扫描
  await nextTick()
  const ed = await import('../theme/echarts-treemap')
  if (!el.value) return
  chart = ed.echarts.init(el.value)
  chart.on('click', (p) => {
    const d = p?.data
    if (!d || !d.path) return
    if (d.isDir) fetchTree(d.path)
  })
  ro = new ResizeObserver(() => { try { chart && chart.resize() } catch { /* 卸载竞态 */ } })
  ro.observe(el.value)
  if (data.value) render()   // init 完成前数据已回：补渲
})
onBeforeUnmount(() => { ro && ro.disconnect(); chart && chart.dispose(); chart = null })
watch(minKb, render)
watch(() => themeState.version, render)
</script>

<style scoped>
.du-scope { display: flex; flex-direction: column; flex: 1; min-height: 0; gap: 6px; }
.du-bar { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }
.du-crumb { display: flex; align-items: center; min-width: 0; overflow-x: auto; white-space: nowrap; }
.du-stat { font-size: 12px; }
.du-warn { font-size: 12px; color: #e6a23c; }
.du-filter { font-size: 12px; background: var(--lc-ctrl-bg, transparent); color: var(--lc-text, #ddd); border: 1px solid var(--lc-border, #333); border-radius: 5px; padding: 2px 6px; }
.du-body { position: relative; flex: 1; min-height: 0; display: flex; gap: 8px; }
.du-canvas { flex: 1; min-width: 0; min-height: 0; }
.du-side { flex: 0 0 250px; border: 1px solid var(--lc-border, #333); border-radius: 8px; background: var(--inset-bg, rgba(0,0,0,.25)); padding: 8px 10px; overflow-y: auto; display: flex; flex-direction: column; gap: 4px; }
.du-side-h { font-size: 11px; letter-spacing: 1.5px; color: var(--lc-text-muted, #8b93a3); font-weight: 600; }
.du-side-empty { font-size: 12px; padding: 6px 0; }
.du-top-row { display: flex; justify-content: space-between; gap: 8px; background: none; border: none; border-radius: 5px; color: var(--lc-text, #ddd); font: inherit; font-size: 12px; padding: 4px 6px; cursor: pointer; text-align: left; }
.du-top-row:hover { background: color-mix(in srgb, var(--lc-primary, #409eff) 12%, transparent); }
.du-top-n { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; min-width: 0; }
.du-top-k { flex: none; color: var(--lc-text-muted, #8b93a3); }
.du-legend { margin-top: auto; padding-top: 8px; display: flex; flex-direction: column; gap: 4px; font-size: 11px; color: var(--lc-text-muted, #8b93a3); }
.du-sw { display: inline-block; width: 10px; height: 10px; border-radius: 2px; margin-right: 6px; vertical-align: -1px; }
.du-sw-d { background: var(--cyan, #00e5ff); }
.du-sw-f { background: var(--amber, #ffc53d); }
.du-mask { position: absolute; inset: 0; display: flex; align-items: center; justify-content: center; background: var(--inset-bg-strong, rgba(0,0,0,.45)); color: var(--lc-text-muted, #999); font-size: 13px; border-radius: 8px; }
.du-err { color: #f56c6c; }
.du-seg { background: none; border: none; color: var(--lc-text, #ddd); font: inherit; font-size: 12px; padding: 2px 4px; border-radius: 4px; cursor: pointer; }
.du-seg:hover { background: color-mix(in srgb, var(--lc-primary, #409eff) 14%, transparent); }
.du-sep { color: var(--lc-text-muted, #777); font-size: 12px; }
.du-q { background: var(--lc-ctrl-bg, transparent); border: 1px solid var(--lc-border, #333); color: var(--lc-text, #ddd); border-radius: 5px; font-size: 12px; padding: 2px 8px; cursor: pointer; }
.du-q:hover { border-color: var(--lc-primary, #409eff); }
.du-x:hover { border-color: #f56c6c; color: #f56c6c; }
.mono { font-family: ui-monospace, Menlo, Consolas, monospace; }
</style>
