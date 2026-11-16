<template>
  <div class="panel glass" :class="levelClass">
    <div class="panel-head">
      <span class="panel-title">磁盘</span>
      <span class="mono dim small">Σ 读 {{ readText }} · 写 {{ writeText }} MB/s</span>
    </div>
    <table class="tbl mono">
      <thead>
        <tr><th>挂载点</th><th>文件系统</th><th class="num">容量</th><th class="num">已用</th><th class="num">可用</th><th class="num">使用率</th><th></th><th class="num">inode</th></tr>
      </thead>
      <tbody>
        <tr v-for="m in mounts" :key="m.mount">
          <td>{{ m.mount }}</td>
          <td class="dim">{{ m.fs_type || '—' }}</td>
          <td class="num">{{ m.size_gb.toFixed(0) }}G</td>
          <td class="num">{{ m.used_gb.toFixed(0) }}G</td>
          <td class="num">{{ m.avail_gb.toFixed(0) }}G</td>
          <td class="num" :class="valClass(m.use_pct)">{{ m.use_pct.toFixed(0) }}%</td>
          <td class="barcell"><div class="bar"><i :class="barClass(m.use_pct)" :style="{ width: m.use_pct + '%' }"></i></div></td>
          <td class="num dim">{{ m.inode_pct != null ? m.inode_pct.toFixed(0) + '%' : '—' }}</td>
        </tr>
        <tr v-if="!mounts.length"><td colspan="8" class="faint">无数据</td></tr>
      </tbody>
    </table>

    <template v-if="devices.length">
      <div class="sub-title mono">物理磁盘</div>
      <div class="scroll">
        <table class="tbl mono">
          <thead>
            <tr><th>设备</th><th>型号</th><th class="num">容量</th><th class="num">读</th><th class="num">写</th><th class="num">IOPS↓/↑</th><th class="num">利用率</th></tr>
          </thead>
          <tbody>
            <tr v-for="d in devices" :key="d.name">
              <td>{{ d.name }}<span v-if="d.rotational" class="dim"> · HDD</span></td>
              <td class="dim">{{ d.model || '—' }}</td>
              <td class="num dim">{{ d.size_gb ? d.size_gb.toFixed(0) + 'G' : '—' }}</td>
              <td class="num" style="color: var(--cyan)">{{ d.read_mb_s.toFixed(2) }} MB/s</td>
              <td class="num" style="color: var(--green)">{{ d.write_mb_s.toFixed(2) }} MB/s</td>
              <td class="num dim">{{ d.r_iops.toFixed(0) }} / {{ d.w_iops.toFixed(0) }}</td>
              <td class="num" :class="d.util_pct >= 90 ? 'lv-danger' : d.util_pct >= 60 ? 'lv-warn' : ''">{{ d.util_pct.toFixed(0) }}%</td>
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

function valClass(v) {
  if (v >= 90) return 'lv-danger'
  if (v >= 80) return 'lv-warn'
  return ''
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
</style>
