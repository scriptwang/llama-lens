<template>
  <div class="panel glass" :class="levelClass">
    <div class="panel-head">
      <span class="panel-title">磁盘</span>
      <span class="mono dim small">Σ 读 {{ readText }} · 写 {{ writeText }} MB/s</span>
    </div>
    <div class="scroll">
      <table class="tbl mono">
        <thead>
          <tr><th>挂载点</th><th>设备</th><th>文件系统</th><th class="num">容量</th><th class="num">已用</th><th class="num">可用</th><th class="num">使用率</th><th></th><th class="num">inode</th></tr>
        </thead>
        <tbody>
          <tr v-for="m in mounts" :key="m.mount">
            <td :title="mountTitle(m)">{{ m.mount }}</td>
            <td class="dim" :title="blkTitle(m)">{{ shortDev(m) }}<span v-if="m.rotational !== undefined && m.rotational !== null" class="chip-dim"> {{ m.rotational ? 'HDD' : 'SSD' }}</span></td>
            <td class="dim">{{ m.fs_type || '—' }}</td>
            <td class="num">{{ fmtSize(m.size_gb) }}</td>
            <td class="num">{{ fmtSize(m.used_gb) }}</td>
            <td class="num">{{ fmtSize(m.avail_gb) }}</td>
            <td class="num" :class="valClass(m.use_pct)">{{ m.use_pct.toFixed(0) }}%</td>
            <td class="barcell"><div class="bar"><i :class="barClass(m.use_pct)" :style="{ width: m.use_pct + '%' }"></i></div></td>
            <td class="num dim">{{ m.inode_pct != null ? m.inode_pct.toFixed(0) + '%' : '—' }}</td>
          </tr>
          <tr v-if="!mounts.length"><td colspan="9" class="faint">无数据</td></tr>
        </tbody>
      </table>
    </div>

    <template v-if="devices.length">
      <div class="sub-title mono">物理磁盘</div>
      <div class="scroll">
        <table class="tbl mono">
          <thead>
            <tr><th>设备</th><th>型号</th><th class="num">容量</th><th class="num">已用</th><th class="num">可用</th><th class="num">读</th><th class="num">写</th><th class="num">IOPS↓/↑</th></tr>
          </thead>
          <tbody>
            <tr v-for="d in devices" :key="d.name">
              <td>{{ d.name }}<span v-if="d.rotational" class="dim"> · HDD</span></td>
              <td class="dim">{{ d.model || '—' }}</td>
              <td class="num dim">{{ fmtSize(d.size_gb) }}</td>
              <td class="num" :class="valClass(spacePct(d))">{{ d.used_gb != null ? fmtSize(d.used_gb) : '—' }}</td>
              <td class="num dim" :title="spaceTitle(d)">{{ d.free_gb != null ? fmtSize(d.free_gb) : '—' }}</td>
              <td class="num" style="color: var(--cyan)">{{ d.read_mb_s.toFixed(2) }} MB/s</td>
              <td class="num" style="color: var(--green)">{{ d.write_mb_s.toFixed(2) }} MB/s</td>
              <td class="num dim">{{ d.r_iops.toFixed(0) }} / {{ d.w_iops.toFixed(0) }}</td>
            </tr>
          </tbody>
        </table>
      </div>
    </template>
  </div>
</template>

<script setup>
import { computed } from 'vue'

const props = defineProps({
  disk: { type: Object, default: () => ({}) },
  alerts: { type: Array, default: () => [] }
})

const mounts = computed(() => props.disk.mounts || [])
const devices = computed(() => props.disk.devices || [])
const readText = computed(() => (props.disk.read_mb_s === null || props.disk.read_mb_s === undefined ? '—' : props.disk.read_mb_s.toFixed(1)))
const writeText = computed(() => (props.disk.write_mb_s === null || props.disk.write_mb_s === undefined ? '—' : props.disk.write_mb_s.toFixed(1)))

function fmtSize(gb) {
  if (gb === null || gb === undefined) return '—'
  if (gb >= 1024) {
    const t = (gb / 1024).toFixed(1)
    return t.replace(/\.0$/, '') + 'T'
  }
  if (gb >= 1) return Math.round(gb) + 'G'
  if (gb < 0.05) return '0G'
  return Math.round(gb * 1024) + 'M'
}

function shortDev(m) {
  const d = m.device || ''
  return d.replace(/^\/dev\/(mapper\/)?/, '') || '—'
}
function mountTitle(m) {
  const parts = []
  if (m.device) parts.push(m.device)
  if (m.opts) parts.push(m.opts)
  return parts.join(' · ') || null
}
function blkTitle(m) {
  if (m.rotational === undefined || m.rotational === null) return null
  const parts = []
  if (m.model) parts.push(m.model)
  parts.push(m.rotational ? '机械盘' : '固态盘')
  if (m.blk_size_gb) parts.push('裸容量 ' + fmtSize(m.blk_size_gb))
  return parts.join(' · ')
}

function valClass(v) {
  if (v >= 90) return 'lv-danger'
  if (v >= 80) return 'lv-warn'
  return ''
}
// 物理盘空间账：条 = 已用/裸容量；悬停拆解构成（FS/LVM 空闲/未分区/已分区未纳入/io）
function spacePct(d) {
  if (d.used_gb == null || !d.size_gb) return 0
  return Math.min(100, (d.used_gb / d.size_gb) * 100)
}
function spaceTitle(d) {
  const parts = []
  if (d.fs_mounts && d.fs_mounts.length) parts.push('文件系统 ' + d.fs_mounts.join(' ') + ' 已用 ' + fmtSize(d.used_gb))
  if (d.lvm_free_gb) parts.push('LVM 未分配 ' + fmtSize(d.lvm_free_gb))
  if (d.unpart_gb) parts.push('未分区 ' + fmtSize(d.unpart_gb))
  if (d.reserved_gb) parts.push('已分区未纳入 ~' + fmtSize(d.reserved_gb))
  if (!d.used_gb && !d.lvm_free_gb && !d.unpart_gb && !d.reserved_gb) parts.push('无容量信息')
  parts.push('io 繁忙 ' + (d.util_pct || 0).toFixed(0) + '%')
  return parts.join(' · ')
}
function barClass(v) {
  if (v >= 90) return 'danger'
  if (v >= 80) return 'warn'
  return ''
}

const level = computed(() => {
  let level = 'normal'
  for (const a of props.alerts || []) {
    if (!a.metric.startsWith('disk:')) continue
    if (a.level === 'danger') return 'danger'
    if (a.level === 'warn') level = 'warn'
  }
  return level
})
const levelClass = computed(() => (level.value === 'danger' ? 'card-danger' : level.value === 'warn' ? 'card-warn' : ''))
</script>

<style scoped>
.panel { padding: 12px 16px; }
.panel-head { display: flex; align-items: baseline; justify-content: space-between; margin-bottom: 8px; }
.panel-title { font-size: 11px; color: var(--text-dim); letter-spacing: 1px; }
.barcell { width: 100px; }
.barcell .bar { height: 5px; }
.sub-title { font-size: 10px; color: var(--text-dim); letter-spacing: 1px; margin: 10px 0 4px; }
.scroll { max-height: 200px; overflow-y: auto; }
.chip-dim { color: var(--text-dim); font-size: 9px; letter-spacing: 0.5px; }
</style>
