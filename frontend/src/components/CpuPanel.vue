<template>
  <div class="panel glass" :class="levelClass">
    <div class="panel-head">
      <span class="panel-title">CPU</span>
      <span class="head-right">
        <span class="mono dim small">{{ cpu.model || '—' }} · {{ cpu.cores || '—' }} 核</span>
        <StressButton v-if="hostId" :host-id="hostId" kind="cpu" :cores="cpu.cores || 0" />
      </span>
    </div>

    <div class="usage-row">
      <span class="mono big" :class="levelClass">{{ usageText }}</span>
      <div class="cores" :class="{ dense: dense }">
        <div v-for="(c, i) in perCore" :key="i" class="core" :title="coreTitle(i, c)">
          <div class="core-bar"><i :class="coreClass(c)" :style="{ height: (c === null ? 0 : c) + '%' }"></i></div>
          <div v-if="freqPct(i) !== null" class="core-freq"><i :style="{ width: freqPct(i) + '%' }"></i></div>
          <span v-if="!dense" class="core-idx mono">{{ i }}</span>
        </div>
      </div>
    </div>

    <div class="kv-row">
      <div class="kv"><span class="k">Load 1/5/15</span><span class="v mono">{{ loadText }}</span></div>
      <div class="kv" title="全核当前最高频率 / boost 上限（2s 刷新）"><span class="k">频率</span><span class="v mono">{{ mhzText }}</span></div>
      <div class="kv" title="coretemp package 温度"><span class="k">温度</span><span class="v mono">{{ tempText }}</span></div>
      <div class="kv" title="RAPL package 功耗（能量计数器差分值）"><span class="k">功耗</span><span class="v mono">{{ powerText }}</span></div>
      <div v-if="cpu.voltage_v != null" class="kv" title="hwmon 电压传感器读数（多数消费级主板不暴露 Vcore，取不到即不显示此行）"><span class="k">电压</span><span class="v mono">{{ voltageText }}</span></div>
      <div v-if="cpu.deep_idle_pct != null" class="kv" title="cpu0 cpuidle 计数器差分：唤醒延迟≥100µs 的深睡档（C6 级及更深）驻留占比。高=核心大块时间在停机等活（省电）；压测时应趋近 0。容器无 cpuidle 不显示此行"><span class="k">深睡 C6+</span><span class="v mono">{{ deepIdleText }}</span></div>
    </div>
  </div>
</template>

<script setup>
import { computed } from 'vue'
import StressButton from './StressButton.vue'

const props = defineProps({
  cpu: { type: Object, default: () => ({}) },
  alerts: { type: Array, default: () => [] },
  hostId: { type: String, default: '' }
})

const usage = computed(() => props.cpu.usage_pct ?? null)
const usageText = computed(() => (usage.value === null ? '—' : usage.value.toFixed(1) + '%'))
const perCore = computed(() => props.cpu.per_core_pct || [])
// 核心数 >24：隐藏序号标签、收窄间距，柱条变细以容纳（序号/占用率仍在 tooltip 里）
const dense = computed(() => perCore.value.length > 24)
const load = computed(() => props.cpu.load || [])
const loadText = computed(() => (load.value.length ? load.value.map((x) => x.toFixed(2)).join(' / ') : '—'))
function fmtMhz(v) {
  if (v === null || v === undefined || !isFinite(v)) return '—'
  const t = Math.round(v)
  return t >= 1000 ? (t / 1000).toFixed(1).replace(/\.0$/, '') + ' GHz' : t + ' MHz'
}
// 全核当前最高频 + boost 上限（旧实现只显示 core 0 的一次性静态值，
// 800MHz 开机快照在满载下也不动 —— 「为啥只有800MHz」的界面侧根因）
const mhzText = computed(() => {
  const cur = props.cpu.mhz
  if (!cur) return '—'
  const mx = props.cpu.mhz_max
  return mx ? fmtMhz(cur) + ' / max ' + fmtMhz(mx) : fmtMhz(cur)
})
const tempText = computed(() => (props.cpu.temp_c != null ? Math.round(props.cpu.temp_c) + ' °C' : '—'))
const freqs = computed(() => props.cpu.mhz_cores || [])
const deepIdleText = computed(() => (props.cpu.deep_idle_pct != null ? Math.round(props.cpu.deep_idle_pct) + '%' : '—'))
// 每核实时频率（scaling_cur_freq）：小横条按 boost 上限归一；无 cpufreq（容器）不渲染
function freqPct(i) {
  const f = freqs.value[i]
  const mx = props.cpu.mhz_max
  if (f == null || !mx) return null
  return Math.min(100, Math.round((f / mx) * 100))
}
function coreTitle(i, c) {
  let t = `core${i}: ${c === null ? '—' : c.toFixed(1) + '%'}`
  const f = freqs.value[i]
  if (f != null) t += ` @ ${fmtMhz(f)}`
  return t
}
const voltageText = computed(() => (props.cpu.voltage_v != null ? props.cpu.voltage_v.toFixed(3) + ' V' : '—'))
const powerText = computed(() => {
  if (props.cpu.power_w == null) return '—'
  const w = Math.round(props.cpu.power_w)
  const lim = props.cpu.power_limit_w
  return lim ? w + ' W / 限 ' + Math.round(lim) + ' W' : w + ' W'
})

function coreClass(v) {
  if (v === null) return ''
  if (v >= 90) return 'danger'
  if (v >= 80) return 'warn'
  return ''
}

const level = computed(() => {
  const a = (props.alerts || []).find((x) => x.metric === 'cpu')
  return a ? a.level : 'normal'
})
const levelClass = computed(() => (level.value === 'danger' ? 'lv-danger' : level.value === 'warn' ? 'lv-warn' : ''))
</script>

<style scoped>
.panel { padding: 12px 16px; }
.panel-head { display: flex; align-items: baseline; justify-content: space-between; margin-bottom: 8px; }
.head-right { display: inline-flex; align-items: center; gap: 8px; }
.panel-title { font-size: 11px; color: var(--text-dim); letter-spacing: 1px; }
.usage-row { display: flex; align-items: flex-end; gap: 16px; margin-bottom: 8px; }
.big { font-size: 26px; font-weight: 700; color: var(--text); line-height: 1; }
.cores { flex: 1; min-width: 0; display: flex; gap: 5px; align-items: flex-end; height: 44px; }
.cores.dense { gap: 2px; }
.core { flex: 1; min-width: 0; display: flex; flex-direction: column; align-items: center; gap: 2px; height: 100%; }
.core-bar {
  flex: 1;
  width: 100%;
  background: rgba(143, 163, 200, 0.12);
  border-radius: 3px;
  display: flex;
  align-items: flex-end;
  overflow: hidden;
}
.core-bar i {
  width: 100%;
  background: var(--cyan);
  border-radius: 3px;
  transition: height 0.3s ease;
  box-shadow: 0 0 5px rgba(0, 229, 255, 0.5);
}
.core-bar i.warn { background: var(--amber); box-shadow: 0 0 5px rgba(255, 197, 61, 0.5); }
.core-bar i.danger { background: var(--red); box-shadow: 0 0 5px rgba(255, 59, 92, 0.5); }
.core-idx { font-size: 9px; color: var(--text-faint); }
.core-freq {
  height: 4px;
  width: 100%;
  background: rgba(143, 163, 200, 0.12);
  border-radius: 2px;
  overflow: hidden;
}
.core-freq i {
  display: block;
  height: 100%;
  background: var(--cyan);
  opacity: 0.65;
  border-radius: 2px;
  transition: width 0.3s ease;
}
.kv-row { display: grid; grid-template-columns: 1fr 1fr; gap: 0 18px; }
</style>
