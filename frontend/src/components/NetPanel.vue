<template>
  <div class="panel glass">
    <div class="panel-head">
      <span class="panel-title">网络</span>
      <span class="mono dim small">{{ ifaces.length }} 个网卡</span>
    </div>
    <div class="scroll">
      <table class="tbl mono">
        <thead>
          <tr>
            <th>网卡</th><th>IP</th><th class="num">下行</th><th class="num">上行</th>
            <th class="num">累计 ↓</th><th class="num">累计 ↑</th><th class="num">链路</th><th>状态</th>
          </tr>
        </thead>
        <tbody>
          <tr v-for="n in ifaces" :key="n.name">
            <td>{{ n.name }}</td>
            <td class="dim">{{ (n.ips || []).map(stripCidr).join(' ') || '—' }}</td>
            <td class="num" style="color: var(--cyan)">{{ n.rx_mb_s.toFixed(2) }} MB/s</td>
            <td class="num" style="color: var(--green)">{{ n.tx_mb_s.toFixed(2) }} MB/s</td>
            <td class="num dim">{{ fmtBytes(n.rx_total_mb * 1024 * 1024) }}</td>
            <td class="num dim">{{ fmtBytes(n.tx_total_mb * 1024 * 1024) }}</td>
            <td class="num dim">{{ linkText(n.speed_mbps) }}</td>
            <td><span :class="n.state === 'up' ? 'net-up' : 'net-down'">{{ n.state || '—' }}</span></td>
          </tr>
          <tr v-if="!ifaces.length"><td colspan="8" class="faint">无数据</td></tr>
        </tbody>
      </table>
    </div>
  </div>
</template>

<script setup>
import { computed } from 'vue'
import { fmtBytes } from '../utils'

const props = defineProps({
  net: { type: Object, default: () => ({}) }
})
const ifaces = computed(() => props.net.ifaces || [])
const stripCidr = (ip) => ip.split('/')[0]
function linkText(mbps) {
  if (mbps === null || mbps === undefined) return '—'
  if (mbps >= 1000) {
    const g = mbps / 1000
    return (Number.isInteger(g) ? g : g.toFixed(1)) + ' Gb/s'
  }
  return mbps + ' Mb/s'
}
</script>

<style scoped>
.panel { padding: 12px 16px; }
.panel-head { display: flex; align-items: baseline; justify-content: space-between; margin-bottom: 8px; }
.panel-title { font-size: 11px; color: var(--text-dim); letter-spacing: 1px; }
/* 网卡限高滚动（滤掉 PVE fwbr/fwln/fwpr/vnet 防火墙对后仍多的主机）；卡底半透明不钉表头 */
.scroll { max-height: 240px; overflow-y: auto; }
.net-up { color: var(--green); }
.net-down { color: var(--red); }
</style>
