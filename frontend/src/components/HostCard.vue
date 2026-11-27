<template>
  <router-link :to="`/host/${host.id}`" class="host-card glass glass-hover" :class="cardClass">
    <div class="top">
      <span class="dot" :class="dotClass"></span>
      <span class="hostname">{{ host.name }}</span>
      <span class="hid mono faint">{{ host.id }}</span>
      <span v-if="host.engine_name" class="engine-tag mono">{{ host.engine_name }}</span>
      <span v-if="host.alerts_count > 0" class="alert-badge mono">{{ host.alerts_count }}</span>
    </div>

    <div class="model">
      <span class="model-name" :class="{ muted: !host.online }">{{ host.model_name || '未加载模型' }}</span>
      <span v-if="host.model_file_size" class="model-params mono dim" title="当前加载模型全量大小：分片 GGUF 按模型目录所有分片求和；单文件取引擎上报值">{{ fmtSize(host.model_file_size) }}</span>
      <span v-if="host.n_params" class="model-params mono dim">{{ fmtParams(host.n_params) }} 参数</span>
    </div>

    <div class="speed" :class="{ muted: !host.online }">
      <div class="speed-num">
        <span class="spd"><span class="mono big" :class="speedLevel">{{ speedText }}</span><span class="unit">gen tok/s</span></span>
        <span v-if="(host.prompt_speed_tps || 0) > 0" class="spd"
              title="prefill 速度（真计算 tokens/s：剔除 prefix-cache 命中；请求完成后入账，~30s 窗均）"><span class="mono big prefill">{{ prefillText }}</span><span class="unit pf-unit">prefill tok/s</span></span>
      </div>
      <svg v-if="sparkD" class="spark" :viewBox="`0 0 ${sparkW} ${sparkH}`" preserveAspectRatio="none">
        <path :d="sparkD" fill="none" :stroke="sparkColor" stroke-width="1.5" vector-effect="non-scaling-stroke" />
      </svg>
    </div>

    <div class="gpus">
      <div v-for="g in host.gpus" :key="g.index" class="gpu-row">
        <span class="gpu-label mono">GPU{{ g.index }}</span>
        <div class="bar"><i :class="barClass(g.util_pct)" :style="{ width: (g.util_pct || 0) + '%' }"></i></div>
        <span class="gpu-val mono" :class="valClass(g.util_pct)">{{ g.util_pct === null ? '—' : Math.round(g.util_pct) + '%' }}</span>
        <span class="gpu-temp mono" :class="tempClass(g.temp_c)"
              :title="'GPU 温度（warn 75° / danger 85°）'">{{ g.temp_c == null ? '—' : Math.round(g.temp_c) + '°C' }}</span>
        <span class="gpu-pw mono" :class="powerClass(g)" :title="powerTip(g)">{{ g.power_w == null ? '—' : Math.round(g.power_w) + 'W' }}</span>
        <span class="gpu-mem mono faint" :title="gpuMemTip(g)">{{ gpuMemText(g) }}</span>
      </div>
      <div v-if="!host.gpus.length" class="faint small">无 GPU 数据</div>
    </div>

    <div class="bottom mono">
      <span>CPU <b :class="valClass(host.cpu_pct)">{{ host.cpu_pct === null ? '—' : Math.round(host.cpu_pct) + '%' }}</b><i v-if="host.cpu_cores" class="lv-sub">{{ host.cpu_cores }}核</i></span>
      <span>MEM <b :class="valClass(host.mem_pct)">{{ host.mem_pct === null ? '—' : Math.round(host.mem_pct) + '%' }}</b><i v-if="host.mem_total_mb" class="lv-sub">{{ fmtG(host.mem_used_mb) }}/{{ fmtG(host.mem_total_mb) }}</i></span>
      <span v-if="host.mem_bw_supported" title="IMC 硬件计数器实测内存带宽：读 / 写（GB/s，与详情页「实时带宽」同口径）">BW <b>{{ bwText }}</b><i class="lv-sub">GB/s</i></span>
      <span v-if="tokensPerDay !== null" class="eff" title="近 24h Token 产出">⚡ {{ fmtTokens(tokensPerDay) }}/天</span>
      <span v-if="!host.ssh_ok" class="lv-warn">SSH 断开</span>
      <span v-else-if="!host.online && host.engine_name === '未识别'" class="lv-muted"
            title="端口自动探测未识别到推理引擎：对无引擎主机属正常；若应有引擎请检查进程与端口">无引擎</span>
      <span v-else-if="!host.online" class="lv-danger">{{ (host.engine_name || '引擎') + ' 离线' }}</span>
    </div>
  </router-link>
</template>

<script setup>
import { computed, ref, onMounted } from 'vue'
import { fmtParams, fmtTokens, sparkPath, useCountUp, alertLevel } from '../utils'

const props = defineProps({
  host: { type: Object, required: true }
})

// 近 24h Token 产出（P1-2，静默拉取，失败不显示）
const tokensPerDay = ref(null)
onMounted(async () => {
  try {
    const resp = await fetch(`/api/efficiency?host_id=${encodeURIComponent(props.host.id)}&range=24h`, {
      headers: { Accept: 'application/json' },
    })
    if (resp.ok) {
      const d = await resp.json()
      if (d.available) tokensPerDay.value = d.tokens_per_day
    }
  } catch (e) { /* 忽略 */ }
})

const speed = useCountUp(computed(() => (props.host.online ? props.host.gen_speed_tps || 0 : 0)))
const speedText = computed(() => (speed.value === null || speed.value === undefined ? '—' : Number(speed.value).toFixed(1)))
const prefillText = computed(() => Math.round(props.host.prompt_speed_tps || 0))

const sparkW = 130
const sparkH = 30
const sparkD = computed(() => sparkPath(props.host.speed_spark || [], sparkW, sparkH, 2, true))
const sparkColor = computed(() => (props.host.online ? 'var(--cyan)' : 'var(--text-faint)'))

const cardLevel = computed(() => alertLevel(props.host.alerts, ''))
const cardClass = computed(() => (cardLevel.value === 'danger' ? 'card-danger' : cardLevel.value === 'warn' ? 'card-warn' : ''))
const dotClass = computed(() => {
  if (props.host.online) return 'online'
  if (props.host.ssh_ok) return 'warn'
  return 'offline'
})
const speedLevel = computed(() => (props.host.online ? '' : 'muted'))

function barClass(v) {
  if (v === null) return ''
  if (v >= 90) return 'danger'
  if (v >= 80) return 'warn'
  return ''
}
function valClass(v) {
  if (v === null) return ''
  if (v >= 90) return 'lv-danger'
  if (v >= 80) return 'lv-warn'
  return ''
}
// 阈值与后端 DEFAULT_THRESHOLDS 对齐：gpu_temp warn 75 / danger 85；gpu_power warn=85%×limit
function tempClass(v) {
  if (v === null || v === undefined) return ''
  if (v >= 85) return 'lv-danger'
  if (v >= 75) return 'lv-warn'
  return ''
}
function powerTip(g) {
  if (g.power_w === null || g.power_w === undefined) return 'GPU 功耗'
  if (g.power_limit_w) {
    const pct = Math.round(g.power_w / g.power_limit_w * 100)
    return `GPU 功耗 ${Math.round(g.power_w)}W / 上限 ${Math.round(g.power_limit_w)}W（${pct}%）`
  }
  return `GPU 功耗 ${Math.round(g.power_w)}W`
}
function powerClass(g) {
  if (g.power_w === null || g.power_w === undefined) return 'faint'
  if (g.power_limit_w && g.power_w / g.power_limit_w >= 0.85) return 'lv-warn'
  return 'faint'
}
// 显存绝对量（二十六批，用户点单）：卡上有用/总就报绝对值，没有退回占用率
function fmtG(mb) {
  if (mb === null || mb === undefined) return '—'
  const g = mb / 1024
  return (g >= 100 ? Math.round(g) : g.toFixed(1)) + 'G'
}
// 实时内存带宽（IMC 计数器 MiB/s，与详情页同口径）：卡上折算十进制 GB/s，单位在 lv-sub 只写一次
function fmtBw(mib) {
  if (mib === null || mib === undefined) return '—'
  const g = (mib * 1048576) / 1e9
  return g >= 10 ? String(Math.round(g)) : g.toFixed(1)
}
const bwText = computed(() => fmtBw(props.host.mem_bw_read_mib_s) + '/' + fmtBw(props.host.mem_bw_write_mib_s))
// 模型体量（引擎上报字节）：十进制 G/T，与 llama 系工具口径一致
function fmtSize(b) {
  if (!b) return ''
  const g = b / 1e9
  return g >= 1000 ? (g / 1000).toFixed(1) + 'T' : (g >= 100 ? Math.round(g) + 'G' : g.toFixed(1) + 'G')
}
function gpuMemText(g) {
  if (g.mem_total_mb) return fmtG(g.mem_used_mb) + '/' + fmtG(g.mem_total_mb)
  return g.mem_pct === null || g.mem_pct === undefined ? '' : '显存 ' + Math.round(g.mem_pct) + '%'
}
function gpuMemTip(g) {
  if (g.mem_total_mb) {
    const pct = g.mem_pct === null || g.mem_pct === undefined ? '' : `（${Math.round(g.mem_pct)}%）`
    return `显存 已用 ${fmtG(g.mem_used_mb)} / 全卡 ${fmtG(g.mem_total_mb)}${pct}`
  }
  return '显存占用率'
}
</script>

<style scoped>
.host-card {
  display: block;
  padding: 16px 18px;
  color: var(--text);
  text-decoration: none;
  position: relative;
}
.host-card:hover { text-decoration: none; }
.top { display: flex; align-items: center; gap: 8px; margin-bottom: 10px; }
.hostname { font-size: 15px; font-weight: 600; }
.hid { font-size: 11px; }
.engine-tag { font-size: 10px; color: var(--cyan); border: 1px solid rgba(0,229,255,0.35); border-radius: 8px; padding: 0 6px; }
.alert-badge {
  margin-left: auto;
  background: var(--red);
  color: #fff;
  font-size: 11px;
  font-weight: 700;
  min-width: 18px;
  height: 18px;
  border-radius: 9px;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  padding: 0 5px;
  box-shadow: 0 0 10px rgba(255, 59, 92, 0.6);
}
.model { display: flex; align-items: baseline; gap: 8px; margin-bottom: 12px; min-height: 18px; }
.model-name { font-size: 13px; color: var(--text); overflow: hidden; text-overflow: ellipsis; white-space: nowrap; min-width: 0; flex: 0 1 auto; }
.model-params { font-size: 11px; flex: none; }
.speed {
  display: flex;
  align-items: flex-end;
  justify-content: space-between;
  gap: 10px;
  margin-bottom: 12px;
}
.speed-num { display: flex; align-items: flex-end; gap: 18px; flex: 1 1 auto; min-width: 0; }
/* 单位放数字脚下（2026-11-19 用户点名「不要挡住」）：数字与曲线各占各的道，
   横向上限=组宽（数字与标签取大者），任何宽度都不与 spark 重叠 */
.spd { display: inline-flex; flex-direction: column; align-items: center; white-space: nowrap; }
.big { font-size: 32px; font-weight: 700; color: var(--cyan); text-shadow: 0 0 14px rgba(0, 229, 255, 0.45); line-height: 1; }
.unit { color: var(--text-dim); font-size: 11px; line-height: 1.4; }
.prefill { color: #ffb454; }
.pf-unit { opacity: 0.6; }
/* 核数/内存总量小注：跟主数不抢视觉，也要跟主数拉开——挤在一起像读数粘连（2026-11-19 用户实报） */
.lv-sub { font-style: normal; font-size: 10.5px; color: var(--text-faint); margin-left: 7px; }
.muted { opacity: 0.45; }
.spark { width: 130px; height: 30px; flex: 0 1 130px; min-width: 56px; } /* 空间不足先缩图，数字不重叠 */
.gpus { display: flex; flex-direction: column; gap: 6px; margin-bottom: 12px; min-height: 42px; } /* 恒留两行高：0/1/2 卡数不牵动卡高 */
.gpu-row { display: flex; align-items: center; gap: 6px; }
.gpu-label { width: 38px; font-size: 11px; color: var(--text-dim); flex: none; }
.gpu-row .bar { flex: 1; min-width: 30px; }
.gpu-val { width: 36px; text-align: right; font-size: 12px; flex: none; }
.gpu-temp { width: 40px; text-align: right; font-size: 11px; flex: none; color: var(--text); }
.gpu-pw { width: 42px; text-align: right; font-size: 11px; flex: none; }
/* 显存列定宽装下「20.8G/22.0G」：曾按 58px 排版，绝对值一长就溢出贴到功耗上（2026-11-19 用户实报） */
.gpu-mem { width: 94px; text-align: right; font-size: 10px; flex: none; }
.bottom { display: flex; gap: 12px; font-size: 11.5px; color: var(--text-dim);
  /* 单行钉死（2026-11-19 用户点名「不要换行」）：加核数/内存总量后 PVE 卡「无引擎」被挤换行，
     卡高被撑不齐。宁可溢出裁掉也不许撑高——列对齐比多显示一个词重要 */
  flex-wrap: nowrap; white-space: nowrap; overflow: hidden; }
.bottom b { color: var(--text); font-weight: 600; }
.bottom .eff { color: var(--cyan); }
</style>
