<template>
  <el-button v-if="!running" size="small" :loading="busy" @click="onStart">
    <el-icon style="margin-right:3px"><Lightning /></el-icon>{{ label }}
  </el-button>
  <el-button v-else size="small" type="danger" plain :loading="stopping" @click="onStop">
    停止压测 · {{ remaining }}s
  </el-button>
</template>

<script setup>
import { ref, computed, onMounted, onBeforeUnmount } from 'vue'
import { ElMessage, ElMessageBox } from 'element-plus'
import { api } from '../api'

const props = defineProps({
  hostId: { type: String, required: true },
  kind: { type: String, required: true },  // 'cpu' | 'mem'
  cores: { type: Number, default: 0 },     // CPU 压测话术用
  availMb: { type: Number, default: 0 },   // 内存压测话术用（后端按 25% 封顶 24G 计算）
})

const label = computed(() => (props.kind === 'cpu' ? 'CPU 压测' : '内存压测'))
const running = ref(null)   // 后端会话 {kind, pid, duration, end, remaining_s, summary}
const busy = ref(false)
const stopping = ref(false)
const remaining = ref(0)
let tick = null
let refreshAt = 0

const DURATION_DEFAULT = 60

function confirmText() {
  if (props.kind === 'cpu') {
    const n = props.cores || '全部'
    return `将占用该主机全部 ${n} 个 CPU 逻辑核，期间引擎推理性能会明显下降，到时自动结束。`
  }
  const gb = Math.max(1, Math.min(24, Math.round((props.availMb || 4096) * 0.25 / 1024)))
  return `将临时占用约 ${gb} GB 内存（可用内存的 25%，封顶 24 GB），可能挤占引擎运行内存，到时自动结束。`
}

async function refresh() {
  try {
    const st = await api.stressStatus(props.hostId)
    const r = st.running
    if (r && r.kind === props.kind) {
      running.value = r
      remaining.value = r.remaining_s
    } else {
      running.value = null
    }
  } catch (e) { /* SSH 断着/404：保持当前 UI 状态 */ }
}

async function onStart() {
  if (busy.value) return
  busy.value = true
  let duration = DURATION_DEFAULT
  try {
    const { value } = await ElMessageBox.prompt(
      `${confirmText()}\n\n压测时长（5-600 秒，默认 60）：`, '压测时长', {
        confirmButtonText: '开始压测',
        cancelButtonText: '取消',
        inputValue: String(DURATION_DEFAULT),
        inputPattern: /^\d+$/,
        inputErrorMessage: '请输入整数秒',
      })
    duration = Math.max(5, Math.min(600, parseInt(value) || DURATION_DEFAULT))
  } catch { return } // 取消
  busy.value = false
  try {
    await api.stressStart(props.hostId, { kind: props.kind, duration_s: duration })
    ElMessage.success(`${label.value}已开始（${duration}s）`)
    await refresh()
  } catch (e) {
    const msg = String((e && e.message) || e)
    if (msg.includes('未安装 stress-ng') || msg.includes('未安装')) {
      try {
        await ElMessageBox.confirm(
          `该主机未安装 stress-ng。将执行 apt-get install stress-ng（约 1-2 分钟，需要 apt 源可用）。`,
          '安装 stress-ng', { type: 'warning', confirmButtonText: '安装', cancelButtonText: '取消' })
      } catch { return } // 取消
      try {
        await api.stressInstall(props.hostId)
        await api.stressStart(props.hostId, { kind: props.kind, duration_s: duration })
        ElMessage.success('已安装并开始压测')
        await refresh()
      } catch (e2) {
        ElMessage.error(String((e2 && e2.message) || e2))
      }
    } else {
      ElMessage.error(msg)
    }
  }
}

async function onStop() {
  if (stopping.value) return
  stopping.value = true
  try {
    await api.stressStop(props.hostId)
    ElMessage.success('已停止压测')
    running.value = null
  } catch (e) {
    ElMessage.error(String((e && e.message) || e))
  } finally {
    stopping.value = false
  }
}

onMounted(() => {
  refresh()
  refreshAt = Date.now()
  tick = setInterval(() => {
    // 本地倒计时 1s 一跳；每 5s 拉一次服务端真值（对端停止/自然结束/页面刷新恢复）
    if (running.value) remaining.value = Math.max(0, remaining.value - 1)
    if (Date.now() - refreshAt > 5000) {
      refreshAt = Date.now()
      refresh()
    }
  }, 1000)
})
onBeforeUnmount(() => { if (tick) clearInterval(tick) })
</script>
