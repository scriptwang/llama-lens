<template>
  <el-button v-if="!running" size="small" :loading="busy" @click="onStart">
    <el-icon style="margin-right:3px"><Lightning /></el-icon>{{ label }}
  </el-button>
  <el-button v-else size="small" type="danger" plain :loading="stopping" @click="onStop">
    停止{{ verb }} · {{ remaining }}s
  </el-button>
</template>

<script setup>
import { ref, computed, onMounted, onBeforeUnmount } from 'vue'
import { ElMessage, ElMessageBox } from 'element-plus'
import { api } from '../api'

const props = defineProps({
  hostId: { type: String, required: true },
  kind: { type: String, required: true },  // 'cpu' | 'memspeed' | 'vram' | 'gpucalc'
  cores: { type: Number, default: 0 },     // CPU 压测话术用
  availMb: { type: Number, default: 0 },   // 预留：测速缓冲话术用
  gpuIdx: { type: Number, default: 0 },    // vram 测速 / gpucalc 压测的卡序号
})

const isCpu = computed(() => props.kind === 'cpu')
const isVram = computed(() => props.kind === 'vram')
const isCalc = computed(() => props.kind === 'gpucalc')
// GPU 类会话后端按卡分槽：状态/停止都带本卡序号，别的卡在跑不串到这张卡上
const gpuSlot = computed(() => (isVram.value || isCalc.value) ? props.gpuIdx : undefined)
const label = computed(() => (isCpu.value ? 'CPU 压测' : isVram.value ? '显存测速' : isCalc.value ? '算力压测' : '内存测速'))
const verb = computed(() => (isCpu.value || isCalc.value ? '压测' : '测速'))
const running = ref(null)   // 后端会话 {kind, pid, duration, end, remaining_s, summary[, result]}
const busy = ref(false)
const stopping = ref(false)
const remaining = ref(0)
const reported = new Set()  // 已弹过测速结果的会话 pid（避免重复弹窗）
let tick = null
let refreshAt = 0

const defaultDuration = computed(() => (isCpu.value ? 60 : 10))

function confirmText() {
  if (isCpu.value) {
    const n = props.cores || '全部'
    return `将占用该主机全部 ${n} 个 CPU 逻辑核，期间引擎推理性能会明显下降，到时自动结束。`
  }
  if (isVram.value) {
    return '调用驱动自带的 CUDA 做显存整块互拷（零安装），测显存实际带宽；缓冲约占空闲显存 30%，到时自动结束。注意：会短时挤占显存，引擎正在推理时可能 OOM，建议空闲时测。结果写入卡片「显存带宽」实测值。'
  }
  if (isCalc.value) {
    return '调用驱动自带的 CUDA 跑手写 PTX 的 FMA 满载循环（零安装、几乎不占显存），挤占 GPU 算力，引擎推理会变慢，到时自动结束。结果写入卡片「算力·实测」（fp32 GFLOPS）。'
  }
  return '并发整块拷贝测内存实际带宽（缓冲约占可用内存 25%，到时自动结束），结果写入卡片「带宽」行的实测值。'
}

async function refresh() {
  try {
    const st = await api.stressStatus(props.hostId, gpuSlot.value)
    const r = st.running
    if (r && r.kind === props.kind) {
      if (r.running) {
        running.value = r
        remaining.value = r.remaining_s
      } else {
        running.value = null
        if (r.result && !reported.has(r.pid) && (r.result.gbps != null || r.result.gflops != null)) {
          reported.add(r.pid)
          if (r.result.gflops != null) {
            ElMessage.success(`算力压测 ≈ ${r.result.gflops} GFLOPS（${r.summary}）`)
          } else {
            ElMessage.success(`${isVram.value ? '显存' : '内存'}测速 ≈ ${r.result.gbps} GB/s（${r.summary}）`)
          }
        }
      }
    } else {
      running.value = null
    }
  } catch (e) { /* SSH 断着/404：保持当前 UI 状态 */ }
}

async function onStart() {
  if (busy.value) return
  busy.value = true
  let duration = defaultDuration.value
  try {
    const { value } = await ElMessageBox.prompt(
      `${confirmText()}\n\n${verb.value}时长（5-600 秒，默认 ${defaultDuration.value}）：`, `${verb.value}时长`, {
        confirmButtonText: '开始',
        cancelButtonText: '取消',
        inputValue: String(defaultDuration.value),
        inputPattern: /^\d+$/,
        inputErrorMessage: '请输入整数秒',
      })
    duration = Math.max(5, Math.min(600, parseInt(value) || defaultDuration.value))
  } catch { return } // 取消
  busy.value = false
  try {
    await api.stressStart(props.hostId, { kind: props.kind, duration_s: duration, gpu: props.gpuIdx })
    ElMessage.success(`${label.value}已开始（${duration}s）`)
    await refresh()
  } catch (e) {
    ElMessage.error(String((e && e.message) || e))
  }
}

async function onStop() {
  if (stopping.value) return
  stopping.value = true
  try {
    await api.stressStop(props.hostId, gpuSlot.value)
    ElMessage.success(`已停止${verb.value}`)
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
