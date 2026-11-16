<template>
  <div class="panel glass">
    <div class="panel-head">
      <span class="panel-title">网络</span>
      <span class="mono dim small">{{ ifaces.length }} 网卡</span>
    </div>
    <div class="scroll">
      <table class="tbl mono">
        <thead>
          <tr><th>网卡</th><th>IP</th><th>驱动</th><th class="num">下行</th><th class="num">上行</th><th class="num">累计 ↓</th><th class="num">累计 ↑</th><th class="num">链路</th><th class="num">状态</th></tr>
        </thead>
        <tbody>
          <tr v-for="i in ifaces" :key="i.name">
            <td :title="hwText(i)">{{ i.name }}</td>
            <td class="dim">{{ stripCidr(i.ips) || '—' }}</td>
            <td class="dim">{{ i.driver || '虚拟' }}</td>
            <td class="num" style="color: var(--cyan)">{{ i.rx_mb_s.toFixed(2) }}</td>
            <td class="num" style="color: var(--green)">{{ i.tx_mb_s.toFixed(2) }}</td>
            <td class="num" :class="{ 'net-err': hasErr(i) }" :title="errText(i)">{{ fmtTotal(i.rx_total_mb) }}</td>
            <td class="num" :class="{ 'net-err': hasErr(i) }" :title="errText(i)">{{ fmtTotal(i.tx_total_mb) }}</td>
            <td class="num dim">{{ linkText(i.speed_mbps) }}</td>
            <td class="num" :class="i.state === 'up' ? 'net-up' : i.state === 'down' ? 'net-down' : 'dim'">{{ i.state || '—' }}</td>
          </tr>
          <tr v-if="!ifaces.length"><td colspan="9" class="faint">无数据</td></tr>
        </tbody>
      </table>
    </div>
  </div>
</template>

<script setup>
import { computed } from 'vue'

const props = defineProps({
  net: { type: Object, default: () => ({}) }
})

const ifaces = computed(() => props.net.ifaces || [])

function stripCidr(ips) {
  return (ips || []).map(s => s.split('/')[0]).join(' ')
}
function linkText(s) {
  if (s === null || s === undefined) return '—'
  if (s >= 10000) return (s / 1000) + ' Gb/s'
  if (s >= 1000) return (s / 1000 % 1 ? (s / 1000).toFixed(1) : s / 1000) + ' Gb/s'
  return s + ' Mb/s'
}
function hwText(i) {
  const parts = []
  if (i.driver) parts.push('驱动 ' + i.driver)
  if (i.pci) parts.push('PCI ' + i.pci)
  if (i.mac) parts.push('MAC ' + i.mac)
  if (i.mtu) parts.push('MTU ' + i.mtu)
  return parts.join(' · ') || null
}
function hasErr(i) {
  return (i.rx_errs || 0) + (i.tx_errs || 0) + (i.rx_drop || 0) + (i.tx_drop || 0) > 0
}
function errText(i) {
  if (!hasErr(i)) return '无错误/丢包'
  return `err ↓${i.rx_errs || 0}/↑${i.tx_errs || 0} · drop ↓${i.rx_drop || 0}/↑${i.tx_drop || 0}（累计）`
}
function fmtTotal(mb) {
  if (mb === null || mb === undefined) return '—'
  if (mb >= 1024 * 1024) return (mb / 1024 / 1024).toFixed(1) + ' TB'
  if (mb >= 1024) return (mb / 1024).toFixed(1) + ' GB'
  return mb.toFixed(0) + ' MB'
}
</script>

<style scoped>
.panel { padding: 12px 16px; display: flex; flex-direction: column; }
.panel-head { display: flex; align-items: baseline; justify-content: space-between; margin-bottom: 8px; }
.panel-title { font-size: 11px; color: var(--text-dim); letter-spacing: 1px; }
.scroll { max-height: 240px; overflow-y: auto; }
.net-up { color: var(--green); }
.net-down { color: var(--red); }
.net-err { color: var(--amber); }
</style>
