<template>
  <div class="portal">
    <BrandBar :hosts="orderedHosts" :connected="connected" />
    <main class="grid">
      <template v-if="orderedHosts.length">
        <div v-for="h in orderedHosts" :key="String(h.id)" class="slot" draggable="true"
             @dragstart="onDragStart($event, h)" @dragend="onDragEnd($event)"
             @dragover.prevent @drop="onDrop($event, h)">
          <HostCard :host="h" />
        </div>
      </template>
      <div v-else class="glass placeholder" style="grid-column: 1 / -1; min-height: 300px">
        <span class="icon">◉</span>
        <span>未注册主机</span>
        <span class="small">在 config/hosts.yaml 中添加主机后重启面板</span>
      </div>
    </main>
  </div>
</template>

<script setup>
import { computed, ref } from 'vue'
import BrandBar from '../components/BrandBar.vue'
import HostCard from '../components/HostCard.vue'
import { usePortalStream } from '../stream'

const { hosts, connected } = usePortalStream()

// 卡片顺序：拖拽自定义（localStorage，与「自动浏览」开关同一先例——按浏览器本地为准）。
// 去重按 id：WS/REST 推送若瞬时出现同 id 双条目（2026-11-18 用户实报 TVAI 卡×2），
// 保留第一条并告警——后端 registry 以 id 为键本就应唯一，重复即上游异常，UI 不放大它。
const ORDER_KEY = 'llmlens.card.order'
function loadOrder() {
  try { return JSON.parse(localStorage.getItem(ORDER_KEY)) || [] } catch (e) { return [] }
}
const savedOrder = ref(loadOrder())

const orderedHosts = computed(() => {
  const seen = new Set()
  const uniq = []
  for (const h of hosts.value || []) {
    const k = String(h.id)
    if (seen.has(k)) { console.warn('[portal] 主机条目重复 id=%s，已去重', k); continue }
    seen.add(k)
    uniq.push(h)
  }
  const rank = new Map(savedOrder.value.map((id, i) => [String(id), i]))
  const INF = Number.MAX_SAFE_INTEGER
  return uniq.sort((a, b) => {
    const ra = rank.has(String(a.id)) ? rank.get(String(a.id)) : INF
    const rb = rank.has(String(b.id)) ? rank.get(String(b.id)) : INF
    return ra - rb
  })
})

let dragId = null
function onDragStart(e, h) {
  dragId = String(h.id)
  try { e.dataTransfer.setData('text/plain', dragId) } catch (err) { /* Safari 兜底依赖 dragId */ }
  e.dataTransfer.effectAllowed = 'move'
  e.currentTarget.classList.add('dragging')
}
function onDragEnd(e) {
  e.currentTarget.classList.remove('dragging')
  dragId = null
}
function onDrop(e, h) {
  e.preventDefault()
  let src = dragId
  if (!src) { try { src = e.dataTransfer.getData('text/plain') } catch (err) { /* noop */ } }
  const tgt = String(h.id)
  if (!src || src === tgt) return
  const ids = orderedHosts.value.map(x => String(x.id))
  if (!ids.includes(src) || !ids.includes(tgt)) return
  ids.splice(ids.indexOf(src), 1)
  ids.splice(ids.indexOf(tgt), 0, src)
  savedOrder.value = ids
  try { localStorage.setItem(ORDER_KEY, JSON.stringify(ids)) } catch (err) { /* 隐私模式：本次会话内仍生效 */ }
}
</script>

<style scoped>
.grid {
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(min(360px, 100%), 1fr));
  gap: 16px;
  padding: 20px 24px;
}
.slot { min-width: 0; cursor: grab; }
.slot.dragging { opacity: 0.35; }
.slot:active { cursor: grabbing; }
</style>
