<template>
  <!-- 挂起/唤醒分步时间线（power_flow 表）：30 分钟内的最近一段才露面，
       进行中的流程末行转「等待下一步」脉冲。数据与功耗页同源，此处跟随唤醒按钮。
       float 模式（主机详情页）钉右下角浮窗，不占正文布局，可手动关闭。 -->
  <div class="pflow" :class="{ 'pflow-float': float }" v-if="run.length">
    <div class="pflow-head"><b>操作流水</b><em>{{ title }}</em>
      <button v-if="float" class="pf-close" title="关闭" @click="closeFlow">×</button>
    </div>
    <div class="pf-step" v-for="r in run" :key="r.id" :class="r.status">
      <span class="pf-dot">{{ r.status === 'ok' ? '✓' : r.status === 'fail' ? '✗' : '–' }}</span>
      <span class="pf-name">{{ stepName(r.step) }}</span>
      <span class="pf-detail" v-if="r.detail">{{ r.detail }}</span>
      <span class="pf-time">{{ hm(r.ts) }}</span>
    </div>
    <div class="pf-step pending" v-if="pending">
      <span class="pf-dot spin"></span><span class="pf-name">等待下一步…</span>
    </div>
  </div>
</template>

<script setup>
import { computed, onBeforeUnmount, onMounted, ref } from 'vue'
import { api } from '../api.js'

const props = defineProps({ hostId: String, float: Boolean })

const rows = ref([])
const closedId = ref(0)   // 浮窗关闭水位：只让更新的流水重新露面
let cursor = 0
let timer = null

const STEP = {
  begin: '开始动作', check_mem: '检测内存', stop_unit: '停止服务', send_cmd: '发送指令',
  wol_sent: '发送唤醒包', mac_probe: '网卡实测', ssh_up: '主机上线',
  start_unit: '启动服务', verify: '状态读回',
}
const stepName = st => STEP[st] || st

function terminal(r) {
  if (!r) return true
  if (r.status === 'fail') return true
  if (r.flow === 'wake') return r.step === 'verify' || r.step === 'ssh_up'
  return r.step === 'send_cmd'
}
const run = computed(() => {
  const a = rows.value.filter(r => r.id > closedId.value)
  if (!a.length) return []
  const last = a[a.length - 1]
  if (Date.now() / 1000 - last.ts > 1800 && terminal(last)) return []   // 旧段不缠身
  let start = a.length - 1
  for (let i = a.length - 1; i >= 0; i--) {
    if (a[i].flow === last.flow && (a[i].step === 'begin' || a[i].step === 'wol_sent')) { start = i; break }
  }
  return a.slice(start).filter(r => r.flow === last.flow)
})
const title = computed(() => {
  const f = run.value.length && run.value[0].flow
  return f === 'wake' ? '唤醒流程' : f === 'poweroff' ? '关机流程' : '挂起流程'
})
const pending = computed(() => run.value.length > 0 && !terminal(run.value[run.value.length - 1]))

async function load(reset) {
  try {
    const r = await api.powerFlow(props.hostId, reset ? 0 : cursor)
    const a = (r && r.rows) || []
    if (reset) rows.value = a
    else if (a.length) rows.value = rows.value.concat(a)
    if (rows.value.length) cursor = rows.value[rows.value.length - 1].id
  } catch (e) { /* 辅助视图，拉不到不打扰 */ }
}
function hm(ts) {
  const d = new Date(ts * 1000)
  return String(d.getHours()).padStart(2, '0') + ':' + String(d.getMinutes()).padStart(2, '0')
}
function closeFlow() {
  const a = run.value
  if (a.length) closedId.value = a[a.length - 1].id   // 关闭后仅更新的流水重新出现
}

onMounted(() => {
  load(true)
  timer = setInterval(() => load(false), 4000)   // 唤醒点在顶栏：这里 4s 内把 wol_sent 拉出来
})
onBeforeUnmount(() => { if (timer) clearInterval(timer) })
</script>

<style scoped>
.pflow { margin: 6px 0 10px; padding: 8px 12px; border: 1px solid rgba(120, 140, 170, 0.22);
  border-radius: 8px; background: rgba(10, 16, 26, 0.5); }
.pflow-float { position: fixed; right: 22px; bottom: 22px; width: 460px;
  max-width: calc(100vw - 44px); max-height: 42vh; overflow-y: auto; z-index: 1600;
  margin: 0; background: rgba(10, 16, 26, 0.94); box-shadow: 0 10px 34px rgba(0, 0, 0, 0.5); }
.pf-close { margin-left: auto; border: none; background: none; color: inherit;
  font-size: 15px; line-height: 1; opacity: 0.55; cursor: pointer; padding: 0 2px; }
.pf-close:hover { opacity: 1; }
.pflow-head { display: flex; gap: 10px; align-items: baseline; margin-bottom: 4px; }
.pflow-head b { font-size: 12px; }
.pflow-head em { font-style: normal; font-size: 11px; opacity: 0.6; }
.pf-step { display: flex; align-items: baseline; gap: 8px; padding: 2px 0; font-size: 12px; }
.pf-dot { width: 14px; text-align: center; flex: none; }
.pf-step.ok .pf-dot { color: #35c76b; }
.pf-step.skip .pf-dot { color: #8a93a6; }
.pf-step.fail { color: #ff6a6a; }
.pf-name { flex: none; min-width: 76px; }
.pf-detail { opacity: 0.8; word-break: break-all; }
.pf-time { margin-left: auto; flex: none; font-size: 11px; opacity: 0.6; }
.pf-step.pending .pf-name { opacity: 0.6; }
</style>
