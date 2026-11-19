<template>
  <div class="svc-card" :class="cardClass">
    <div class="svc-head">
      <div class="svc-name-wrap">
        <span class="status-dot" :class="dotClass" />
        <span class="svc-name" :title="service.name">{{ service.name }}</span>
        <el-tooltip content="重命名服务" placement="top">
          <el-icon class="svc-rename" @click="$emit('rename', service)"><EditPen /></el-icon>
        </el-tooltip>
      </div>
      <span class="svc-head-right">
        <el-tooltip :content="fav ? '取消收藏' : '收藏服务'" placement="top">
          <el-icon class="svc-fav" :class="{ on: fav }" @click="$emit('fav', service)">
            <StarFilled v-if="fav" /><Star v-else />
          </el-icon>
        </el-tooltip>
        <span class="svc-status">{{ statusText }}</span>
      </span>
    </div>

    <div class="svc-meta">
      <el-tag size="small" :type="service.unit_file_state === 'enabled' ? 'success' : 'info'" effect="plain">
        {{ service.unit_file_state === 'enabled' ? '开机自启' : '未自启' }}
      </el-tag>
      <el-tag size="small" :type="service.match_type === 'content' ? 'warning' : 'primary'" effect="plain">
        {{ service.match_type === 'content' ? '内容识别' : '名称匹配' }}
      </el-tag>
    </div>

    <div class="svc-times">
      <span title="单元文件创建时间（文件 mtime）">创建 {{ createdText }}</span>
      <span title="主进程最近一次启动时间（systemd ExecMainStartTimestamp）">最近启动 {{ lastStartedText }}</span>
    </div>
    <div class="svc-path" :title="service.fragment_path">{{ service.fragment_path || '（无单元文件）' }}</div>
    <div class="svc-cmd" :class="{ open: cmdOpen }" :title="service.execstart">{{ service.execstart || '（未找到 ExecStart）' }}</div>
    <div class="cmd-tools">
      <button class="cmd-tool" :title="service.execstart ? '复制 ExecStart 命令' : ''"
              :disabled="!service.execstart" @click="copyCmd">{{ copied ? '已复制' : '复制命令' }}</button>
      <button v-if="cmdLong" class="cmd-tool" @click="cmdOpen = !cmdOpen">{{ cmdOpen ? '收起 ▲' : '看全 ▼' }}</button>
    </div>

    <div v-if="isActive && svcMetrics" class="svc-metrics">
      <span class="sm-item" title="进程启动以来 CPU 均值"><el-icon><Cpu /></el-icon>CPU {{ fmtPct(svcMetrics.cpu_percent) }}</span>
      <span class="sm-item" title="进程内存占用"><el-icon><Odometer /></el-icon>{{ fmtMem(svcMetrics.mem_mb) }}</span>
      <span class="sm-item" title="已运行时长"><el-icon><Timer /></el-icon>{{ fmtUptime(svcMetrics.uptime_sec) }}</span>
    </div>
    <!-- 等高占位：停止卡也让出资源条的行高，同行卡片按钮排对齐（2026-11-19 用户点名错位） -->
    <div v-else class="svc-metrics svc-metrics-ghost" aria-hidden="true" />

    <div class="svc-actions">
      <el-button size="small" type="success" :disabled="isActive" :loading="actionLoading === 'start'" @click="$emit('action', service, 'start')">
        <el-icon style="margin-right:3px"><VideoPlay /></el-icon>启动
      </el-button>
      <el-button size="small" type="danger" :disabled="isInactive" :loading="actionLoading === 'stop'" @click="$emit('action', service, 'stop')">
        <el-icon style="margin-right:3px"><VideoPause /></el-icon>停止
      </el-button>
      <el-button size="small" type="warning" :loading="actionLoading === 'restart'" @click="$emit('action', service, 'restart')">
        <el-icon style="margin-right:3px"><RefreshRight /></el-icon>重启
      </el-button>
      <el-button size="small" type="danger" plain :loading="actionLoading === 'delete'" @click="$emit('delete', service)">
        <el-icon style="margin-right:3px"><Delete /></el-icon>删除
      </el-button>
    </div>
    <div class="svc-actions">
      <el-button size="small" type="primary" plain @click="$emit('edit', service)">
        <el-icon style="margin-right:3px"><EditPen /></el-icon>编辑
      </el-button>
      <el-button size="small" plain @click="$emit('restore', service)">
        <el-icon style="margin-right:3px"><Back /></el-icon>恢复
      </el-button>
      <el-button size="small" plain @click="$emit('logs', service)">
        <el-icon style="margin-right:3px"><Document /></el-icon>日志
      </el-button>
      <el-button size="small" plain @click="$emit('duplicate', service)">
        <el-icon style="margin-right:3px"><CopyDocument /></el-icon>复制
      </el-button>
    </div>
  </div>
</template>

<script setup>
import { computed, ref } from 'vue'

const props = defineProps({
  service: Object,
  fav: { type: Boolean, default: false },
  metrics: { type: Object, default: null },
  actionLoading: { type: String, default: '' },  // 当前进行中的动作（start/stop/restart/delete）
})
defineEmits(['action', 'edit', 'restore', 'logs', 'duplicate', 'rename', 'delete', 'fav'])

const cmdOpen = ref(false)
const copied = ref(false)
const cmdLong = computed(() => (props.service.execstart || '').length > 110)

// 复制 ExecStart：http（非 secure context）下 navigator.clipboard 不存在，退回 textarea+execCommand
async function copyCmd() {
  const text = props.service.execstart || ''
  if (!text) return
  try {
    if (navigator.clipboard && window.isSecureContext) {
      await navigator.clipboard.writeText(text)
    } else {
      const ta = document.createElement('textarea')
      ta.value = text
      ta.style.position = 'fixed'
      ta.style.opacity = '0'
      document.body.appendChild(ta)
      ta.select()
      document.execCommand('copy')
      ta.remove()
    }
    copied.value = true
    setTimeout(() => (copied.value = false), 1500)
  } catch (e) { /* 复制失败静默：块上本就有 title 全量兜底 */ }
}

const isActive = computed(() => props.service.active_state === 'active')
// 停止仅在「已停止」时禁用：启动中/停止中/失败等非停止态都允许停止（如 auto-restart 循环中服务永远不是 active，仍需可停）
const isInactive = computed(() => props.service.active_state === 'inactive')
const svcMetrics = computed(() => (props.metrics ? props.metrics[props.service.name] : null))

// epoch 秒 → 本地时区文本；后端 scanner 把 UTC 时间戳转成 epoch 下发
function fmtDate(epoch) {
  if (!epoch) return '—'
  const d = new Date(epoch * 1000)
  const p = (n) => String(n).padStart(2, '0')
  return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())}`
}
function fmtDateTime(epoch) {
  if (!epoch) return '—'
  const d = new Date(epoch * 1000)
  const p = (n) => String(n).padStart(2, '0')
  return `${fmtDate(epoch)} ${p(d.getHours())}:${p(d.getMinutes())}`
}
const createdText = computed(() => fmtDate(props.service.created_at))
const lastStartedText = computed(() => fmtDateTime(props.service.last_started_at))

function fmtPct(v) {
  if (v == null) return '—'
  return (Math.round(v * 10) / 10).toFixed(1) + '%'
}

function fmtMem(mb) {
  if (mb == null) return '—'
  return mb >= 1024 ? (mb / 1024).toFixed(1) + ' GB' : Math.round(mb) + ' MB'
}

function fmtUptime(sec) {
  if (sec == null) return '—'
  const d = Math.floor(sec / 86400)
  const h = Math.floor((sec % 86400) / 3600)
  const m = Math.floor((sec % 3600) / 60)
  if (d) return `${d}d ${h}h`
  if (h) return `${h}h ${m}m`
  if (m) return `${m}m`
  return `${sec}s`
}
const dotClass = computed(() => ({
  active: props.service.active_state === 'active',
  failed: props.service.active_state === 'failed',
  inactive: props.service.active_state === 'inactive',
  other: !['active', 'failed', 'inactive'].includes(props.service.active_state),
}))
const cardClass = computed(() => ({
  'is-active': props.service.active_state === 'active',
  'is-failed': props.service.active_state === 'failed',
}))
const statusText = computed(
  () =>
    ({
      active: '运行中',
      failed: '失败',
      inactive: '已停止',
      activating: '启动中',
      deactivating: '停止中',
    }[props.service.active_state] || props.service.active_state),
)
</script>
