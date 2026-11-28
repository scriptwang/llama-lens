<template>
  <!-- 链路拓扑汇聚：客户端IP → 网关 → 上游主机；节点可点，联动审计过滤 -->
  <div class="tg">
    <div class="tg-col">
      <div class="tg-col-h">客户端</div>
      <button v-for="c in data.clients" :key="c.id" class="tg-node cli"
              :class="{ on: active && active.kind === 'client' && active.value === c.id }"
              @click="$emit('pick', { kind: 'client', value: c.id })">
        <span class="tg-nm mono">{{ c.id }}</span>
        <span class="tg-st">{{ c.n }} 次<template v-if="c.err"><b class="e">· {{ c.err }} 错</b></template></span>
      </button>
      <span v-if="!data.clients || !data.clients.length" class="dim tg-empty">窗口内无请求</span>
    </div>
    <div class="tg-edge"><i></i><em>{{ gw.n || 0 }} 请求</em></div>
    <div class="tg-mid">
      <button class="tg-node gw" :class="{ on: active && active.kind === 'gw' }"
              @click="$emit('pick', { kind: 'gw', value: '' })">
        <span class="tg-nm">网关</span>
        <span class="tg-st">{{ gw.n || 0 }} 请求
          <b v-if="gw.err" class="e">· {{ gw.err }} 错</b></span>
        <span class="tg-st dim">均值 {{ fmtMs(gw.avg_ms) }} · TTFT {{ fmtMs(gw.avg_ttft) }}</span>
      </button>
    </div>
    <div class="tg-edge"><i></i><em>{{ fmtMs(gw.avg_ms) }}</em></div>
    <div class="tg-col">
      <div class="tg-col-h">上游</div>
      <button v-for="h in data.hosts" :key="h.id" class="tg-node up"
              :class="{ on: active && active.kind === 'host' && active.value === h.id }"
              @click="$emit('pick', { kind: 'host', value: h.id })">
        <span class="tg-nm">{{ h.id }}</span>
        <span class="tg-st">{{ h.n }} 次
          <b v-if="h.err" class="e">· {{ h.err }} 错</b>
          <b v-if="h.deg" class="d">· {{ h.deg }} 降级</b></span>
        <span class="tg-st dim">均 {{ fmtMs(h.avg_ms) }}</span>
      </button>
      <span v-if="!data.hosts || !data.hosts.length" class="dim tg-empty">无上游记录</span>
    </div>
  </div>
</template>

<script setup>
import { computed } from 'vue'
const props = defineProps({
  data: { type: Object, default: () => ({}) },
  active: { type: Object, default: null },
})
defineEmits(['pick'])
const gw = computed(() => props.data.gw || {})
function fmtMs(v) { return v == null ? '—' : (v >= 1000 ? (v / 1000).toFixed(1) + 's' : Math.round(v) + 'ms') }
</script>

<style scoped>
.tg { display: flex; align-items: stretch; gap: 0; }
.tg-col { flex: 1 1 0; min-width: 0; display: flex; flex-direction: column; gap: 6px; }
.tg-col-h { font-size: 11px; color: var(--text-dim); letter-spacing: 1px; margin-bottom: 2px; }
.tg-mid { flex: 0 0 190px; display: flex; align-items: center; }
.tg-node { text-align: left; background: rgba(255, 255, 255, 0.02); border: 1px solid var(--card-border);
           border-radius: 8px; padding: 7px 11px; cursor: pointer; font-family: inherit;
           display: flex; flex-direction: column; gap: 1px; transition: border-color .15s; }
.tg-node:hover { border-color: var(--cyan); }
.tg-node.on { border-color: var(--cyan); background: rgba(0, 229, 255, 0.08); }
.tg-nm { font-size: 12.5px; font-weight: 600; color: var(--text); white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
.tg-node.up .tg-nm { color: var(--green, #00e59d); }
.tg-node.gw { width: 100%; text-align: center; align-items: center; }
.tg-node.gw .tg-nm { color: #4da3ff; font-size: 14px; }
.tg-st { font-size: 11px; color: var(--text-dim); }
.tg-st .e { color: #ff5b5b; font-weight: 400; }
.tg-st .d { color: #e8b04b; font-weight: 400; }
.tg-edge { flex: 0 0 110px; position: relative; display: flex; align-items: center; justify-content: center; }
.tg-edge i { position: absolute; left: 4px; right: 10px; top: 50%; height: 1px; background: var(--card-border); }
.tg-edge i::after { content: ''; position: absolute; right: -1px; top: -3px; border: 3px solid transparent; border-left-color: var(--text-dim); }
.tg-edge em { font-style: normal; font-size: 10px; color: var(--text-dim); background: var(--bg, #10141a); padding: 0 5px; position: relative; }
.tg-empty { font-size: 12px; }
.mono { font-family: var(--mono, monospace); }

@media (max-width: 900px) {
  /* 窄屏拓扑纵向堆叠：客户端→网关→上游 自上而下，连线转竖 */
  .tg { flex-direction: column; align-items: stretch; }
  .tg-mid { flex: none; }
  .tg-edge { flex: none; height: 20px; }
  .tg-edge i { left: 50%; right: auto; top: 2px; bottom: 8px; width: 1px; height: auto; }
  .tg-edge em { margin-left: 8px; }
}
</style>
