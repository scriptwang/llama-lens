<template>
  <div class="trend glass">
    <div class="trend-head">
      <span class="trend-title">{{ title }}</span>
      <span v-if="unit" class="trend-unit mono">{{ unit }}</span>
    </div>
    <div ref="el" class="trend-body" :style="{ height: height + 'px' }"></div>
  </div>
</template>

<script setup>
import { ref, watch, onMounted, onBeforeUnmount, nextTick } from 'vue'
import { themeState, palette, chartTheme } from '../theme'

const props = defineProps({
  title: { type: String, required: true },
  unit: { type: String, default: '' },
  // series: [{ name, ts: [], values: [], color?, step?, area?, stack?, markLine? }]
  series: { type: Array, default: () => [] },
  height: { type: Number, default: 180 },
  yMax: { type: Number, default: null },
  yMin: { type: Number, default: null },
  // span: 选择的时间窗口（秒）；x 轴范围与刻度格式按它计算，无数据时坐标依然正确
  span: { type: Number, default: null },
  // xMin/xMax: 显式 x 轴范围（毫秒时间戳，自定义时间范围用）；提供时优先于 span
  xMin: { type: Number, default: null },
  xMax: { type: Number, default: null }
})

const el = ref(null)
let chart = null
let ro = null

function buildOption() {
  const opt = ed.baseOption()
  // x 轴范围：显式 xMin/xMax（自定义时间范围）优先；否则按「选择的时间窗口」，未传 span 时退回数据跨度
  let spanSec
  if (props.xMin != null && props.xMax != null) {
    opt.xAxis.min = props.xMin
    opt.xAxis.max = props.xMax
    spanSec = (props.xMax - props.xMin) / 1000
  } else {
    spanSec = props.span || dataSpan() || 3600
    const now = Date.now()
    opt.xAxis.min = now - spanSec * 1000
    opt.xAxis.max = now
  }
  opt.xAxis.axisLabel.formatter = (v) => formatAxisTime(v, spanSec)
  opt.series = props.series.map((s, i) => {
    const pal = palette()
    const color = s.color || pal[i % pal.length]
    const data = (s.ts || []).map((t, j) => [t * 1000, s.values[j] === null || s.values[j] === undefined ? null : s.values[j]])
    let built
    if (s.bar) {
      built = ed.barSeries(s.name, data, color, { barMaxWidth: s.barMaxWidth })
    } else {
      built = ed.lineSeries(s.name, data, color, {
        step: s.step,
        area: s.area,
        stack: s.stack,
        markLine: s.markLine,
        connectNulls: s.connectNulls
      })
    }
    // 稳定 id：名字没变的更新走 merge 原地换数据，不重建 series（2026-11-13 性能：
    // 此前每 1-2s 快照全量 replaceMerge，12 图 × 数千点反复重建是页面 CPU 大头）
    built.id = s.name || ('s' + i)
    return built
  })
  if (props.yMax !== null) opt.yAxis.max = props.yMax
  if (props.yMin !== null) opt.yAxis.min = props.yMin
  if (props.series.length > 1) {
    opt.legend = {
      show: true,
      top: 0,
      right: 8,
      itemWidth: 12,
      itemHeight: 8,
      textStyle: { color: chartTheme().dim, fontSize: 10 }
    }
  }
  return opt
}

// 所有序列的时间跨度（秒）；无数据返回 0
function dataSpan() {
  let min = Infinity, max = -Infinity
  for (const s of props.series) {
    const ts = s.ts || []
    if (ts.length) {
      if (ts[0] < min) min = ts[0]
      if (ts[ts.length - 1] > max) max = ts[ts.length - 1]
    }
  }
  return max > min ? max - min : 0
}

function formatAxisTime(v, span) {
  const d = new Date(v)
  const p = (n) => String(n).padStart(2, '0')
  if (span >= 604800) return p(d.getMonth() + 1) + '-' + p(d.getDate())
  if (span >= 86400) return p(d.getMonth() + 1) + '-' + p(d.getDate()) + ' ' + p(d.getHours()) + ':' + p(d.getMinutes())
  if (span >= 3600) return p(d.getHours()) + ':' + p(d.getMinutes())
  return p(d.getHours()) + ':' + p(d.getMinutes()) + ':' + p(d.getSeconds())
}

let dirty = false
let lastSig = null
function render() {
  if (!chart) return
  if (!hasBox(el.value)) { dirty = true; return } // 非当前 Tab（v-show 隐藏）不做 setOption：
  // 你在终端页时监控的 12 张图不该每 1-2s 照算不误（2026-11-13 性能）。切回时 RO 补渲染。
  const opt = buildOption()
  const sig = opt.series.map((s) => s.id).join('\u0000')
  if (sig === lastSig && !dirty) {
    chart.setOption(opt) // 序列名单没变：按 id merge，只换数据
  } else {
    chart.setOption(opt, { replaceMerge: ['series'] })
    lastSig = sig
  }
  dirty = false
}

// echarts-dark 懒加载：echarts 不进首屏 vendor，仅在图表真正挂载时下载
let ed = null
function hasBox(node) { return !!node && node.clientWidth > 0 && node.clientHeight > 0 }
onMounted(async () => {
  await nextTick()
  ed = await import('../theme/echarts-dark')
  if (!el.value) return // 加载期间组件已卸载
  // 图表在非当前 Tab（v-show → display:none）里挂载时容器是 0×0：
  // echarts.init 会告警 "Can't get DOM width or height" 并退化成 100px 默认尺寸。
  // 懒一点：等容器真有尺寸再 init（切回该 Tab 时 ResizeObserver 会补触发）。
  if (hasBox(el.value)) { chart = ed.initChart(el.value); render() }
  ro = new ResizeObserver(() => {
    if (!chart) {
      if (el.value && hasBox(el.value)) { chart = ed.initChart(el.value); render() }
      return
    }
    if (hasBox(el.value)) { chart.resize(); if (dirty) render() }
  })
  ro.observe(el.value)
})

watch(() => props.series, render, { deep: false })
watch(() => [props.yMax, props.yMin], render)
watch(() => props.span, render)
watch(() => [props.xMin, props.xMax], render)
watch(() => themeState.version, render)

onBeforeUnmount(() => {
  if (ro) ro.disconnect()
  if (chart) { chart.dispose(); chart = null }
})
</script>

<style scoped>
.trend { padding: 10px 12px 6px; min-width: 0; }
.trend-head { display: flex; align-items: baseline; justify-content: space-between; padding: 0 4px 4px; }
.trend-title { font-size: 12px; color: var(--text-dim); letter-spacing: 1px; }
.trend-unit { font-size: 10px; color: var(--text-faint); }
.trend-body { width: 100%; }
</style>
