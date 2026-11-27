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

    <!-- 静态身份区（lscpu 一次性采集）：缓存拆 4 项、指令集并入网格——与内存卡同密度，
         行不拉伸（grid-auto-rows:1fr 曾把 40% 内容摊成 100% 高），块整体垂直居中兜底对齐 -->
    <div v-if="specText || topoText || cacheItems.length || flagTags.length" class="kv-row static-row">
      <div v-if="specText" class="kv" title="lscpu：家族 / 型号 / 步进（CPU-Z「规格」页的身份三件套，判 stepping 修订用）"><span class="k">家族·型号·步进</span><span class="v mono">{{ specText }}</span></div>
      <div v-if="cpu.microcode" class="kv" title="微码修订号——更新要刷 BIOS/固件，面板只读现值"><span class="k">微码</span><span class="v mono">{{ cpu.microcode }}</span></div>
      <div v-if="topoText" class="kv" title="封装×物理核×每核线程（lscpu 拓扑）"><span class="k">拓扑</span><span class="v mono">{{ topoText }}</span></div>
      <div v-if="cpu.virt" class="kv" title="硬件虚拟化扩展——跑虚拟机/嵌套虚拟化前提"><span class="k">虚拟化</span><span class="v mono">{{ cpu.virt }}</span></div>
      <div v-for="[k, v] in cacheItems" :key="k" class="kv" title="逻辑缓存合计（lscpu，全插槽求和）"><span class="k">{{ k }}</span><span class="v mono">{{ v }}</span></div>
      <div v-if="flagTags.length" class="kv isa-cell">
        <span class="k">指令集</span>
        <el-popover placement="top-start" trigger="hover" :width="480" popper-class="isa-pop">
          <template #reference>
            <span class="isa-trigger mono">{{ flagTags.length }} 位 · 悬停查看</span>
          </template>
          <div class="pop-chips"><span v-for="t in flagTags" :key="t" class="chip mono">{{ t }}</span></div>
          <div class="pop-foot">lscpu Flags 全量原样（{{ flagTags.length }} 位），含义见 Intel/AMD 指令集手册同名条目</div>
        </el-popover>
      </div>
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

// 静态身份（lscpu）：任一字段缺失即该行/标签不显示——不拿空值凑数
const specText = computed(() => {
  const c = props.cpu
  if (c.family == null && c.cpumodel == null && c.stepping == null) return ''
  const bits = []
  if (c.family != null) bits.push('家族 ' + c.family)
  if (c.cpumodel != null) bits.push('型号 ' + c.cpumodel)
  if (c.stepping != null) bits.push('步进 ' + c.stepping)
  return bits.join(' · ')
})
const topoText = computed(() => {
  const c = props.cpu
  if (!c.sockets || !c.cores_per_socket || !c.threads_per_core) return ''
  return `${c.sockets} 路 × ${c.cores_per_socket} 核 × ${c.threads_per_core} 线程`
})
// 拆 4 项进网格（单行「缓存 L1d…·L1i…·L2…·L3…」太长，撑出稀疏空格）
const cacheItems = computed(() => {
  const c = props.cpu.cache
  if (!c) return []
  const clean = (v) => String(v).replace(/\s*\([^)]*\)/g, '').replace(/\s+/g, '')
  return [['L1d', 'l1d'], ['L1i', 'l1i'], ['L2', 'l2'], ['L3', 'l3']]
    .filter(([, k]) => c[k])
    .map(([n, k]) => [n, clean(c[k])])
})
const flagTags = computed(() => props.cpu.flags || [])

const level = computed(() => {
  const a = (props.alerts || []).find((x) => x.metric === 'cpu')
  return a ? a.level : 'normal'
})
const levelClass = computed(() => (level.value === 'danger' ? 'lv-danger' : level.value === 'warn' ? 'lv-warn' : ''))
</script>

<style scoped>
.panel { padding: 12px 16px; display: flex; flex-direction: column; }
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
.kv-row { display: grid; grid-template-columns: minmax(0, 1fr) minmax(0, 1fr); gap: 0 22px; }
/* 值一律右端对齐成列（用户「这些数据对齐呀 右侧展示呀」）：全局 .v 是 break-all，
   长值（家族·型号·步进、频率 / max）会断词折行甩出参差；改单行不换行，极窄时省略号兜底。
   行保持自然高度（禁 1fr 拉伸——稀的根源），块在剩余高度里垂直居中 */
.kv-row .kv { min-width: 0; }
.kv-row .kv .v { white-space: nowrap; word-break: normal; overflow: hidden; text-overflow: ellipsis; }
.static-row { margin-top: 6px; border-top: 1px solid rgba(143, 163, 200, 0.1); padding-top: 6px; flex: 1; min-height: 0; gap: 1px 22px; align-content: center; }
.isa-cell { align-items: center; }
.isa-cell .k { font-size: 12px; color: var(--text-dim); }
.isa-row { display: flex; align-items: center; gap: 8px; margin-top: 8px; }
.isa-row .k { font-size: 11px; color: var(--text-dim); }
.isa-trigger {
  font-size: 10px;
  padding: 2px 9px;
  border: 1px dashed rgba(0, 229, 255, 0.35);
  border-radius: 3px;
  color: var(--cyan);
  cursor: pointer;
}
.isa-trigger:hover { background: rgba(0, 229, 255, 0.08); }
</style>
