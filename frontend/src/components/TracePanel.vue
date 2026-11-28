<template>
  <!-- SkyWalking 式链路透视：拓扑（客户端→网关→后端）+ 段/事件点瀑布 -->
  <div class="tp">
    <!-- 拓扑 -->
    <div class="tp-topo">
      <div class="tp-node client">
        <span class="tp-ic">◱</span>
        <span class="tp-nm">客户端</span>
        <em>{{ clientIp || '—' }}</em>
      </div>
      <div class="tp-link">
        <i></i><em>接入 {{ recvAt }}ms</em>
      </div>
      <div class="tp-node gw">
        <span class="tp-ic">⇄</span>
        <span class="tp-nm">网关</span>
        <em>{{ gwMs != null ? gwMs + 'ms' : '—' }}</em>
      </div>
      <div class="tp-link">
        <i :class="{ deg: req.degraded, err: isError }"></i>
        <em>{{ upMs != null ? '上游 ' + upMs + 'ms' : '未到达上游' }}<template v-if="retryN"> · 重试{{ retryN }}</template></em>
      </div>
      <div class="tp-node up" :class="{ deg: req.degraded, err: isError }">
        <span class="tp-ic">▣</span>
        <span class="tp-nm">
          {{ req.target_host || '无可用主机' }}
          <template v-if="req.degraded && req.served_by && req.served_by !== req.target_host">
            → <b>{{ req.served_by }}</b>
          </template>
        </span>
        <em>{{ req.status || '—' }}</em>
      </div>
    </div>

    <!-- 瀑布 -->
    <template v-if="spans.length">
      <div class="wf-axis"><span>0ms</span><span>{{ Math.round(maxEnd) }}ms</span></div>
      <!-- 合成段：网关全程 / 上游往返 -->
      <div v-for="(seg, i) in segments" :key="'s' + i" class="wf-row seg">
        <div class="wf-name">{{ seg.label }}</div>
        <div class="wf-track">
          <div class="wf-bar" :class="seg.cls"
               :style="{ left: pct(seg.a), width: Math.max(0.6, pct(seg.b - seg.a)) }"></div>
        </div>
        <div class="wf-time">{{ Math.round(seg.a) }}→{{ Math.round(seg.b) }}ms（{{ Math.round(seg.b - seg.a) }}ms）</div>
      </div>
      <!-- 事件点 -->
      <div v-for="(sp, i) in spans" :key="'p' + i" class="wf-row">
        <div class="wf-name">{{ spanName(sp.name) }}</div>
        <div class="wf-track">
          <div class="wf-bar" :class="barClass(sp)"
               :style="{ left: pct(sp.start_ms), width: Math.max(0.8, pct(sp.end_ms - sp.start_ms)) }"></div>
        </div>
        <div class="wf-time">{{ sp.start_ms.toFixed(0) }}→{{ sp.end_ms.toFixed(0) }}ms</div>
        <div v-if="sp.meta && openMeta['' + i]" class="wf-meta-lines">
          <div v-for="(kv, j) in metaLines(sp.meta)" :key="j" class="wf-meta-line">
            <span class="wk">{{ kv.k }}</span><span class="wv">{{ kv.v }}</span>
          </div>
        </div>
        <div class="wf-meta-toggle"><button class="mini" v-if="sp.meta" @click="toggleMeta('' + i)">
          {{ openMeta['' + i] ? '收起' : '详情' }}</button></div>
      </div>
      <div class="wf-legend">
        <span><i class="lg gw"></i>网关</span><span><i class="lg up"></i>上游</span>
        <span><i class="lg retry"></i>重试</span><span><i class="lg deg"></i>降级</span>
      </div>
    </template>
    <p v-else class="dim">无 span 记录</p>
  </div>
</template>

<script setup>
import { computed, reactive } from 'vue'

const props = defineProps({
  req: { type: Object, default: () => ({}) },
  spans: { type: Array, default: () => [] },
})

const SPAN_NAMES = {
  received: '接收 (received)', auth: '鉴权 (auth)', route: '路由 (route)',
  normalize: '规范化 (normalize)', forward: '转发 (forward)',
  ttft: '首字 (ttft)', done: '完成 (done)', retry: '重试 (retry)',
}
const META_KEYS = {
  path: '路径', model: '模型', ip: '来源IP', api_key: 'Key', ok: '结果',
  error: '错误', host: '主机', upstream: '上游', explicit: '显式指定',
  new_model: '实际模型', degraded: '降级原因', status: '状态码',
  tokens: 'Tokens', ms: '耗时(ms)', attempt: '重试次数', wait: '等待(s)',
  changes: '变更',
}
function spanName(n) { return SPAN_NAMES[n] || n }
function metaLines(meta) {
  try {
    const obj = JSON.parse(meta)
    return Object.entries(obj).map(([k, v]) => ({
      k: META_KEYS[k] || k,
      v: typeof v === 'object' && v !== null ? JSON.stringify(v) : String(v),
    }))
  } catch { return [{ k: '', v: meta }] }
}
function barClass(sp) {
  if (sp.name === 'retry') return 'retry'
  if (sp.name === 'route' && sp.meta && sp.meta.includes('"degraded": "')) return 'deg'
  if (sp.name === 'forward') return 'up'
  return 'gw'
}

const byName = computed(() => {
  const m = {}
  for (const s of props.spans) if (!m[s.name]) m[s.name] = s
  return m
})
const maxEnd = computed(() => Math.max(1, props.spans.reduce((m, s) => Math.max(m, s.end_ms), 1)))
const pct = (ms) => (ms / maxEnd.value * 100) + '%'

const clientIp = computed(() => {
  try { return (JSON.parse(byName.value.received?.meta || '{}') || {}).ip || '' } catch { return '' }
})
const recvAt = computed(() => byName.value.received ? byName.value.received.start_ms.toFixed(0) : '0')
const gwMs = computed(() => {
  if (props.req.total_ms != null) return Math.round(props.req.total_ms)
  const a = byName.value.received, z = byName.value.done
  return a && z ? Math.round(z.end_ms - a.start_ms) : null
})
const upMs = computed(() => {
  const r = byName.value.route, f = byName.value.forward
  return r && f ? Math.round(f.end_ms - r.start_ms) : null
})
const retryN = computed(() => props.spans.filter((s) => s.name === 'retry').length)
const isError = computed(() => (props.req.status || 0) >= 400)

// 合成段条：网关全程、上游往返——事件点之上先看骨架
const segments = computed(() => {
  const segs = []
  const a = byName.value.received
  const z = byName.value.done
  if (a && z) segs.push({ label: '网关全程', cls: 'gw', a: a.start_ms, b: z.end_ms })
  const r = byName.value.route, f = byName.value.forward
  if (r && f) segs.push({ label: '上游往返', cls: 'up', a: r.start_ms, b: f.end_ms })
  return segs
})

const openMeta = reactive({})
function toggleMeta(k) { openMeta[k] = !openMeta[k] }
</script>

<style scoped>
/* 拓扑 */
.tp-topo { display: flex; align-items: stretch; gap: 0; margin: 4px 0 14px; }
.tp-node { flex: 1; min-width: 0; border: 1px solid var(--card-border); border-radius: 8px;
           padding: 8px 12px; display: flex; flex-direction: column; gap: 2px;
           background: rgba(255, 255, 255, 0.02); }
.tp-node .tp-ic { font-size: 13px; }
.tp-node .tp-nm { font-size: 13px; font-weight: 600; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
.tp-node .tp-nm b { color: #e8b04b; }
.tp-node em { font-style: normal; font-size: 11px; color: var(--text-dim); }
.tp-node.client .tp-ic { color: #8a93a6; }
.tp-node.gw { border-color: rgba(0, 150, 255, 0.45); }
.tp-node.gw .tp-ic, .tp-node.gw .tp-nm { color: #4da3ff; }
.tp-node.up .tp-ic, .tp-node.up .tp-nm { color: var(--green, #00e59d); }
.tp-node.up.deg { border-color: rgba(232, 176, 75, 0.5); }
.tp-node.up.deg .tp-ic, .tp-node.up.deg .tp-nm { color: #e8b04b; }
.tp-node.up.err { border-color: rgba(255, 91, 91, 0.5); }
.tp-node.up.err .tp-ic, .tp-node.up.err .tp-nm { color: #ff5b5b; }
.tp-link { flex: 0 0 130px; position: relative; display: flex; align-items: center; justify-content: center; }
.tp-link i { position: absolute; left: 6px; right: 12px; top: 50%; height: 1px; background: var(--card-border); }
.tp-link i::after { content: ''; position: absolute; right: -1px; top: -3px; border: 3px solid transparent; border-left-color: var(--text-dim); }
.tp-link i.deg { background: rgba(232, 176, 75, 0.5); }
.tp-link i.err { background: rgba(255, 91, 91, 0.5); }
.tp-link em { font-style: normal; font-size: 10px; color: var(--text-dim); background: var(--bg, #10141a); padding: 0 5px; position: relative; }

/* 瀑布（抽屉与审计区共用） */
.wf-axis { display: flex; justify-content: space-between; font-size: 10px; color: var(--text-dim); padding-left: 130px; padding-right: 120px; }
.wf-row { display: grid; grid-template-columns: 130px 1fr 120px; gap: 8px; align-items: center; padding: 3px 0; }
.wf-row.seg { padding: 5px 0; }
.wf-row.seg .wf-name { color: var(--text); font-weight: 600; }
.wf-name { font-size: 11px; color: var(--text-dim); white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
.wf-track { position: relative; height: 10px; background: rgba(255, 255, 255, 0.04); border-radius: 2px; }
.wf-row.seg .wf-track { height: 14px; }
.wf-bar { position: absolute; top: 1px; bottom: 1px; border-radius: 2px; }
.wf-bar.gw { background: rgba(0, 150, 255, 0.75); }
.wf-bar.up { background: rgba(0, 255, 136, 0.65); }
.wf-bar.retry { background: rgba(255, 180, 84, 0.8); }
.wf-bar.deg { background: rgba(232, 100, 100, 0.8); }
.wf-time { font-size: 10px; color: var(--text-dim); text-align: right; font-family: var(--mono, monospace); }
.wf-meta-lines { grid-column: 1 / -1; margin: 2px 0 4px 138px; border-left: 2px solid var(--card-border); padding-left: 10px; }
.wf-meta-line { font-size: 11px; display: flex; gap: 8px; }
.wf-meta-line .wk { color: var(--text-dim); flex: 0 0 90px; }
.wf-meta-line .wv { color: var(--text); word-break: break-all; }
.wf-meta-toggle { grid-column: 1 / -1; margin-left: 138px; }
.wf-meta-toggle .mini { margin: 0; padding: 1px 7px; font-size: 10px; }
.wf-legend { display: flex; gap: 14px; margin-top: 8px; font-size: 11px; color: var(--text-dim); }
.wf-legend .lg { display: inline-block; width: 10px; height: 10px; border-radius: 2px; margin-right: 4px; vertical-align: -1px; }
.wf-legend .lg.gw { background: rgba(0, 150, 255, 0.75); }
.wf-legend .lg.up { background: rgba(0, 255, 136, 0.65); }
.wf-legend .lg.retry { background: rgba(255, 180, 84, 0.8); }
.wf-legend .lg.deg { background: rgba(232, 100, 100, 0.8); }
</style>
