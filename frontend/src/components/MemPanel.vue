<template>
  <div class="panel glass" :class="levelClass">
    <div class="panel-head">
      <span class="panel-title">内存</span>
      <span class="head-right">
        <span class="mono dim small">{{ fmtNum(totalMb, 0) }} MB 总量</span>
        <StressButton v-if="hostId" :host-id="hostId" kind="mem" :avail-mb="mem.available_mb || 0" />
      </span>
    </div>

    <div class="stack-bar">
      <i class="used" :style="{ width: usedPct + '%' }" :title="`已用 ${fmtNum(usedMb, 0)} MB`"></i>
      <i class="cache" :style="{ width: cachePct + '%' }" :title="`buff/cache ${fmtNum(cacheMb, 0)} MB`"></i>
    </div>
    <div class="legend small mono">
      <span><i class="sw used"></i>已用 {{ fmtNum(usedMb, 0) }} MB</span>
      <span><i class="sw cache"></i>buff/cache {{ fmtNum(cacheMb, 0) }} MB</span>
      <span><i class="sw free"></i>可用 {{ fmtNum(availMb, 0) }} MB</span>
    </div>

    <div class="kv-row">
      <div class="kv"><span class="k">使用率</span><span class="v mono" :class="levelClass">{{ usedPctText }}</span></div>
      <div class="kv"><span class="k">Swap</span><span class="v mono">{{ swapText }}</span></div>
    </div>

    <template v-if="dmi && populated">
      <div class="kv-row dmi-row">
        <div class="kv"><span class="k">规格</span><span class="v mono">{{ specText }}</span></div>
        <div class="kv" :title="dimmLines"><span class="k">插槽</span><span class="v mono">{{ populated }} 条实插</span></div>
        <div class="kv" title="按实插条数推断（2 条=双通道 / 4 条=四通道），非严格检测"><span class="k">通道</span><span class="v mono">{{ channelText }}</span></div>
        <div class="kv"><span class="k">厂商</span><span class="v mono">{{ mfrText }}</span></div>
        <div class="kv" title="x86 无标准 DRAM 实时功耗接口（SMBIOS/hwmon 均不暴露），故不显示数值"><span class="k">功耗</span><span class="v mono dim">未提供</span></div>
      </div>
    </template>
  </div>
</template>

<script setup>
import { computed } from 'vue'
import { fmtNum } from '../utils'
import StressButton from './StressButton.vue'

const props = defineProps({
  mem: { type: Object, default: () => ({}) },
  alerts: { type: Array, default: () => [] },
  hostId: { type: String, default: '' }
})

const totalMb = computed(() => props.mem.total_mb || 0)
const usedMb = computed(() => props.mem.used_mb ?? 0)
const cacheMb = computed(() => props.mem.buff_cache_mb ?? 0)
const availMb = computed(() => props.mem.available_mb ?? 0)

const usedPct = computed(() => (totalMb.value ? (usedMb.value / totalMb.value) * 100 : 0))
const cachePct = computed(() => (totalMb.value ? (cacheMb.value / totalMb.value) * 100 : 0))
const usedPctText = computed(() => (totalMb.value ? usedPct.value.toFixed(1) + '%' : '—'))
const swapText = computed(() => {
  const st = props.mem.swap_total_mb || 0
  const su = props.mem.swap_used_mb ?? 0
  return st ? `${fmtNum(su, 0)} / ${fmtNum(st, 0)} MB` : '无'
})

// 内存条明细（后端 dmidecode 静态采集，mem.dmi = {dimms, channels, summary}）
const dmi = computed(() => props.mem.dmi || null)
const dimms = computed(() => (dmi.value ? dmi.value.dimms || [] : []))
const populated = computed(() => dimms.value.length)
const specText = computed(() => {
  const types = [...new Set(dimms.value.map((d) => d.type).filter((x) => x && x !== 'Unknown'))]
  const speedNum = (s) => parseInt(s) || 0
  const speeds = dimms.value.map((d) => d.configured_speed || d.speed).filter(Boolean)
  const best = speeds.length ? speeds.reduce((a, b) => (speedNum(a) >= speedNum(b) ? a : b)) : ''
  const bits = [types.join(' / ')]
  if (best) bits.push(best)
  return bits.filter(Boolean).join(' · ') || '—'
})
const channelText = computed(() => {
  const c = dmi.value ? dmi.value.channels : null
  if (c === 1) return '单通道'
  if (c === 2) return '双通道'
  if (c === 4) return '四通道'
  return '—'
})
const mfrText = computed(() => {
  const m = [...new Set(dimms.value.map((d) => d.manufacturer).filter((x) => x && x !== 'Unknown'))]
  return m.length ? m.join(' / ') : '—'
})
const dimmLines = computed(() => dimms.value.map((d) =>
  [d.size, d.type, d.configured_speed || d.speed, d.manufacturer, d.locator].filter(Boolean).join(' ')).join('\n'))

const level = computed(() => {
  const a = (props.alerts || []).find((x) => x.metric === 'mem')
  return a ? a.level : 'normal'
})
const levelClass = computed(() => (level.value === 'danger' ? 'lv-danger' : level.value === 'warn' ? 'lv-warn' : ''))
</script>

<style scoped>
.panel { padding: 12px 16px; }
.panel-head { display: flex; align-items: baseline; justify-content: space-between; margin-bottom: 8px; }
.head-right { display: inline-flex; align-items: center; gap: 8px; }
.panel-title { font-size: 11px; color: var(--text-dim); letter-spacing: 1px; }
.stack-bar {
  display: flex;
  height: 10px;
  border-radius: 5px;
  overflow: hidden;
  background: rgba(143, 163, 200, 0.12);
  margin-bottom: 6px;
}
.stack-bar i { display: block; height: 100%; transition: width 0.3s ease; }
.stack-bar .used { background: var(--cyan); box-shadow: 0 0 6px rgba(0, 229, 255, 0.5); }
.stack-bar .cache { background: rgba(0, 255, 157, 0.55); }
.legend { display: flex; gap: 14px; color: var(--text-dim); margin-bottom: 8px; }
.legend .sw { display: inline-block; width: 8px; height: 8px; border-radius: 2px; margin-right: 4px; }
.legend .sw.used { background: var(--cyan); }
.legend .sw.cache { background: rgba(0, 255, 157, 0.55); }
.legend .sw.free { background: rgba(143, 163, 200, 0.25); }
.kv-row { display: grid; grid-template-columns: 1fr 1fr; gap: 0 18px; }
</style>
