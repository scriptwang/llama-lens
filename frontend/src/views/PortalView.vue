<template>
  <div class="portal">
    <BrandBar :hosts="orderedHosts" :connected="connected" :degraded="degraded" />
    <main class="grid">
      <template v-if="orderedHosts.length">
        <div v-for="h in orderedHosts" :key="String(h.id)" class="slot" draggable="true"
             :ref="el => slotEls[String(h.id)] = el"
             :class="{ dragging: dragId === String(h.id),
                       'drop-before': dropId === String(h.id) && !dropAfter,
                       'drop-after': dropId === String(h.id) && dropAfter }"
             @dragstart="onDragStart($event, h)" @dragend="onDragEnd()"
             @dragover.prevent="onDragOver($event, h)" @dragleave="onDragLeave($event, h)"
             @drop="onDrop($event, h)">
          <HostCard :host="h" />
        </div>
      </template>
      <div v-else class="glass placeholder" style="grid-column: 1 / -1; min-height: 300px">
        <template v-if="!loaded">
          <span class="icon">◌</span>
          <span>加载主机数据…</span>
        </template>
        <template v-else>
          <span class="icon">◉</span>
          <span>未注册主机</span>
          <span class="small">点顶栏「⚙ 主机管理」添加主机；普通用户还需在「用户」页授予可见机器</span>
        </template>
      </div>
    </main>
  </div>
</template>

<script setup>
import { computed, nextTick, onMounted, ref } from 'vue'
import BrandBar from '../components/BrandBar.vue'
import HostCard from '../components/HostCard.vue'
import { api } from '../api'
import { usePortalStream } from '../stream'

const { hosts, connected, degraded, loaded } = usePortalStream()

// 卡片顺序：权威在 ctl settings 表（二十一批续4，跨浏览器一致）；localStorage 只作
// 首帧即时值与离线兜底。服务器为空且本地有值=旧版单机序，首次上迁一次。
// 去重按 id：WS/REST 推送若瞬时出现同 id 双条目（2026-11-18 用户实报 TVAI 卡×2），
// 保留第一条并告警——后端 registry 以 id 为键本就应唯一，重复即上游异常，UI 不放大它。
const ORDER_KEY = 'llmlens.card.order'
function loadOrder() {
  try { return JSON.parse(localStorage.getItem(ORDER_KEY)) || [] } catch (e) { return [] }
}
const savedOrder = ref(loadOrder())
onMounted(async () => {
  try {
    const r = await api.cardOrder()
    const server = (r && r.order) || []
    if (server.length) {
      savedOrder.value = server
      try { localStorage.setItem(ORDER_KEY, JSON.stringify(server)) } catch (e) { /* 隐私模式忽略 */ }
    } else if (savedOrder.value.length) {
      api.saveCardOrder(savedOrder.value).catch(() => {})   // 旧单机序上迁
    }
  } catch (e) { /* 拉不到：维持本地值 */ }
})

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

// ---- 拖拽排序：幽灵卡 + 插入线 + FLIP 动画 ----
const dragId = ref(null)
const dropId = ref(null)
const dropAfter = ref(false)
const slotEls = {}          // id → DOM（FLIP 记位用）

function onDragStart(e, h) {
  dragId.value = String(h.id)
  try { e.dataTransfer.setData('text/plain', dragId.value) } catch (err) { /* Safari 兜底依赖 dragId */ }
  e.dataTransfer.effectAllowed = 'move'
  // 拖影=整张卡微倾斜克隆（原生快照发虚且带不上样式，手感差）
  const card = e.currentTarget
  const r = card.getBoundingClientRect()
  const ghost = card.cloneNode(true)
  ghost.style.cssText = `position:fixed;top:-9999px;left:-9999px;width:${r.width}px;` +
    'transform:rotate(2deg) scale(0.97);opacity:0.92;z-index:-1;pointer-events:none'
  document.body.appendChild(ghost)
  try { e.dataTransfer.setDragImage(ghost, e.clientX - r.left, e.clientY - r.top) } catch (err) { /* noop */ }
  requestAnimationFrame(() => ghost.remove())
}
function onDragOver(e, h) {
  e.preventDefault()
  e.dataTransfer.dropEffect = 'move'
  const tgt = String(h.id)
  if (!dragId.value || tgt === dragId.value) { dropId.value = null; return }
  const r = e.currentTarget.getBoundingClientRect()
  dropId.value = tgt
  dropAfter.value = (e.clientX - r.left) > r.width / 2   // 指针在目标左/右半区决定插入侧
}
function onDragLeave(e, h) {
  const to = e.relatedTarget
  if (to && e.currentTarget.contains(to)) return          // 进入子元素不算离开
  if (dropId.value === String(h.id)) dropId.value = null
}
function onDragEnd() {
  dragId.value = null
  dropId.value = null
}
function onDrop(e, h) {
  e.preventDefault()
  let src = dragId.value
  if (!src) { try { src = e.dataTransfer.getData('text/plain') } catch (err) { /* noop */ } }
  const tgt = String(h.id)
  dropId.value = null
  if (!src || src === tgt) return
  const ids = orderedHosts.value.map(x => String(x.id))
  if (!ids.includes(src) || !ids.includes(tgt)) return
  // FLIP：重排前记旧位，DOM 更新后反演位移再放开 → 卡片滑到新位而不是瞬移
  const before = {}
  for (const [id, el] of Object.entries(slotEls)) if (el) before[id] = el.getBoundingClientRect()
  ids.splice(ids.indexOf(src), 1)
  let at = ids.indexOf(tgt)
  if (dropAfter.value) at += 1
  ids.splice(at, 0, src)
  savedOrder.value = ids
  try { localStorage.setItem(ORDER_KEY, JSON.stringify(ids)) } catch (err) { /* 隐私模式：本次会话内仍生效 */ }
  api.saveCardOrder(ids).catch(() => { /* 保存失败：下次挂载以本地值再迁 */ })
  nextTick(() => {
    for (const id of Object.keys(before)) {
      const el = slotEls[id]
      if (!el) continue
      const a = el.getBoundingClientRect()
      const dx = before[id].left - a.left
      const dy = before[id].top - a.top
      if (!dx && !dy) continue
      el.style.transition = 'none'
      el.style.transform = `translate(${dx}px, ${dy}px)`
      requestAnimationFrame(() => {
        el.style.transition = 'transform 260ms cubic-bezier(.2,.7,.3,1)'
        el.style.transform = ''
      })
      setTimeout(() => { el.style.transition = ''; el.style.transform = '' }, 320)
    }
  })
}
</script>

<style scoped>
.grid {
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(min(360px, 100%), 1fr));
  gap: 16px;
  padding: 20px 24px;
}
.slot { min-width: 0; cursor: grab; position: relative; }
/* 行高由最高卡定，其余卡填满 slot——卡高一致，不随 GPU 行数参差（二十一批续3） */
.slot :deep(.host-card) { height: 100%; }
.slot:active { cursor: grabbing; }
.slot.dragging { opacity: 0.35; outline: 2px dashed rgba(120, 140, 170, 0.35); outline-offset: 3px; border-radius: 10px; }
.slot.drop-before, .slot.drop-after { outline: 2px dashed rgba(0, 229, 255, 0.75); outline-offset: 3px; border-radius: 10px; }
.slot.drop-before::before, .slot.drop-after::before {
  content: ''; position: absolute; top: 4px; bottom: 4px; width: 3px; border-radius: 2px;
  background: #00e5ff; box-shadow: 0 0 10px rgba(0, 229, 255, 0.9);
}
.slot.drop-before::before { left: -11px; }
.slot.drop-after::before { right: -11px; }
</style>
