<template>
  <div class="tab-pane term-scope" :class="{ 'page-fill': fill }">
    <div class="term-toolbar">
      <span class="term-status" :class="'st-' + activeStatus">
        <span class="st-dot" />{{ activeStatusText }}
      </span>
      <span v-if="activeNoPersist" class="term-warn"
            title="主机上没有 tmux 程序：会话不保持——刷新、断线、面板重启都会丢现场（含运行中的程序）。在主机装 tmux（如 apt install tmux）后点「重连」即可保持">
        ⚠ 主机无 tmux · 不保持
      </span>
      <span v-if="hostLabel" class="term-host-label">{{ hostLabel }}</span>
      <div class="term-tabs">
        <div v-for="t in tabs" :key="t.id" class="term-tab" :class="{ on: t.id === activeTabId }"
             :title="t.title + '（双击重命名）'" @click="switchTab(t.id)" @dblclick="renameTab(t)">
          <span class="tt-title">{{ t.title }}</span>
          <span v-if="t.sessions.length > 1" class="tt-count" :title="'已分屏 ' + t.sessions.length + ' 个终端'">{{ t.sessions.length }}</span>
          <el-icon class="tt-close" @click.stop="closeTab(t.id)"><Close /></el-icon>
        </div>
        <el-button class="tt-add" size="small" :disabled="totalSessions >= maxSessions"
                   :title="totalSessions >= maxSessions ? `最多 ${maxSessions} 个终端（config.yaml ui.terminal_max_sessions 可调）` : '新建标签（全屏终端，可再内部分屏）'" @click="addTab">
          <el-icon><Plus /></el-icon>
        </el-button>
      </div>
      <span class="toolbar-spacer" />
      <!-- 显示设置：字号 + 配色主题（localStorage，按浏览器各自记忆，对所有终端即时生效） -->
      <el-popover trigger="click" placement="bottom-end" :width="330">
        <template #reference>
          <el-button size="small" plain
                     title="终端字号与配色主题（即时生效，记在本浏览器）">Aa 显示</el-button>
        </template>
        <div class="tdp">
          <div class="tdp-row">
            <span class="tdp-label">字号</span>
            <div class="tdp-fs">
              <button :disabled="termDisplay.fontSize <= FONT_MIN" @click="bumpFont(-1)">A−</button>
              <b class="mono">{{ termDisplay.fontSize }}px</b>
              <button :disabled="termDisplay.fontSize >= FONT_MAX" @click="bumpFont(1)">A＋</button>
            </div>
          </div>
          <div class="tdp-div" />
          <div class="tdp-label tdp-sub">配色主题</div>
          <div class="tdp-list">
            <button v-for="p in TERM_PALETTES" :key="p.id" class="tdp-item"
                    :class="{ on: termDisplay.palette === p.id }" @click="setTermPalette(p.id)">
              <i class="tdp-sw"
                 :style="{ background: p.swatch.background, color: p.swatch.foreground, borderColor: p.swatch.cursor }">Aa</i>
              <span>{{ p.label }}</span>
              <i v-if="termDisplay.palette === p.id" class="tdp-check">✓</i>
            </button>
          </div>
          <p class="tdp-note">
            「跟随面板主题」= 终端跟着面板换肤；其余配色与面板无关。设置记在本浏览器。
          </p>
        </div>
      </el-popover>
      <el-button size="small" :disabled="!activeSession" @click="activeSession?.clear()">清屏</el-button>
      <el-button size="small" type="warning" plain :disabled="activeStatus !== 'connected'" @click="activeSession?.reconnect()">重连</el-button>
      <el-button size="small" :disabled="!activeSession" @click="activeSession?.paste()">粘贴</el-button>
      <!-- 全屏 = 页面级铺满：终端整块浮到视口最上层，顶栏 / Tab 栏 / 页面留白全被盖住，
           上下左右贴视口边。刻意不走浏览器 Fullscreen API：那套 API 要用户手势、会被 iframe/权限
           策略挡（实测抛 Permissions check failed），而且浏览器把 Esc 定义成"退出全屏"——Esc 在终端
           里是 vim / less 的真按键，绑上等于废掉 Esc。要连浏览器自己的标签栏一起藏：按 F11
           （macOS Chrome 用 Cmd+Ctrl+F），浏览器全屏 + 本按钮全屏叠加，比原来那个"终端区全屏"更完整。 -->
      <el-button size="small" :type="fill ? 'primary' : 'default'" :plain="!fill" @click="toggleFill"
                 :title="fill ? '退出全屏（回到页面内布局）' : '终端全屏：铺满整个视口（再点一次退出）'">
        <el-icon style="margin-right:3px"><FullScreen /></el-icon>{{ fill ? '退出全屏' : '全屏' }}
      </el-button>
      <el-button size="small" :type="filePanel ? 'primary' : 'default'" :plain="!filePanel" @click="filePanel = !filePanel">
        <el-icon style="margin-right:3px"><FolderOpened /></el-icon>文件
      </el-button>
      <el-button size="small" type="danger" plain :disabled="!totalSessions"
                 :title="`一键关闭全部 ${totalSessions} 个终端（含正在运行的命令）`" @click="closeAll">关闭全部</el-button>
      <el-button size="small" plain :disabled="!dbId"
                 title="清理远端主机上不在当前标签里的孤儿终端会话（tmux），释放残留资源" @click="cleanupOrphans">清理孤儿</el-button>
    </div>
    <div class="term-body">
      <div class="term-sessions">
        <SplitPane v-if="activeTab && activeTab.layout" :node="activeTab.layout" :sessions="activeTab.sessions"
                   :db-id="dbId" :active="active" :host-label="hostLabel" :active-id="activeTab.activeId"
                   :max-sessions="maxSessions"
                   @split="splitPane" @close="closePane" @pick="pickSession"
                   @status="onSessionStatus" @persist="onSessionPersist" @focus="focusSession"
                   @layout="save" />
        <div v-else class="term-empty">
          <span>暂无终端</span>
          <el-button size="small" type="primary" @click="addTab">新建标签</el-button>
        </div>
      </div>
      <div v-if="filePanel" class="fp-resizer" @mousedown="startFpDrag" title="拖动调整文件面板宽度" />
      <aside v-if="filePanel" class="file-panel" :style="{ width: fpWidth + 'px' }">
        <FilePanel ref="filePanelRef" :db-id="dbId" :active="active && filePanel" :wide="false" />
      </aside>
    </div>
  </div>
</template>

<script setup>
import { computed, onBeforeUnmount, onMounted, provide, reactive, ref, watch } from 'vue'
import { ElMessage } from 'element-plus/es/components/message/index.mjs'
import { ElMessageBox } from 'element-plus/es/components/message-box/index.mjs'
import { FullScreen } from '@element-plus/icons-vue'
import http from '../api/client'
import { prefGet, prefSet, loadPrefs } from '../prefs'
import { api } from '../api'
import SplitPane from './SplitPane.vue'
import FilePanel from './FilePanel.vue'
import { termDisplay, setTermFontSize, setTermPalette, TERM_PALETTES, FONT_MIN, FONT_MAX } from '../termTheme'

// 终端字号 / 配色主题：见 src/termTheme.js（localStorage 持久化，TermSession 实时读取）
function bumpFont(delta) { setTermFontSize(termDisplay.fontSize + delta) }

const props = defineProps({
  hostId: String,
  active: Boolean,
  hostLabel: { type: String, default: '' },
  maxSessions: { type: Number, default: 20 },
})

// ---------------- 多标签 + 每标签独立树状分屏 ----------------
// 每个标签(TAB) = 一个独立工作区：可全屏(1 终端)或内部分屏(多终端)
// 标签内布局是二叉树：叶子=面板(绑定一个终端)，内部节点=分屏(方向 h/v + 可拖动比例)
// 每个终端 = 独立 xterm + 独立 WS + 后端独立 tmux 会话（刷新/切标签后重连恢复场景）
let nextTabId = 1
let nextSessionId = 1
const SESSIONS_KEY = 'llama_term_sessions'
const tabs = ref([])            // [{id, title, sessions:[{id,title,tmuxName}], layout, activeId}]
const activeTabId = ref(null)
const sessionRefs = reactive({})  // 会话实例注册表（provide 给 SplitPane 注册 TermSession）
const sessStatus = ref({})
const sessPersist = ref({})
const dbId = ref(null)
const filePanel = ref(false)
const filePanelRef = ref(null)   // FilePanel 实例（reload / reset 由这里驱动）

provide('termRegistry', sessionRefs)

const activeTab = computed(() => tabs.value.find((t) => t.id === activeTabId.value) || null)
const totalSessions = computed(() => tabs.value.reduce((n, t) => n + t.sessions.length, 0))
const activeSession = computed(() => (activeTab.value ? sessionRefs[activeTab.value.activeId] || null : null))
const activeStatus = computed(() => (activeTab.value ? sessStatus.value[activeTab.value.activeId] || 'idle' : 'idle'))
const activeStatusText = computed(() => ({
  idle: '未连接', connecting: '连接中', connected: '已连接', closed: '已断开', error: '连接失败',
}[activeStatus.value] || ''))
// 主机无 tmux：后端 ready 帧带 persist=false（tmux 探测失败回退普通 shell），必须说出来
const activeNoPersist = computed(() =>
  activeStatus.value === 'connected' && sessPersist.value[activeTab.value?.activeId] === false)

function genTmuxName() { return 'llama-' + Math.random().toString(36).slice(2, 8) }
function usedSessionNums() {
  const nums = new Set()
  tabs.value.forEach((t) => t.sessions.forEach((s) => {
    const m = s.title.match(/^终端 (\d+)$/)
    if (m) nums.add(parseInt(m[1], 10))
  }))
  return nums
}
function newSession() {
  const used = usedSessionNums()
  let num = 1
  while (used.has(num)) num++
  return { id: nextSessionId++, title: `终端 ${num}`, tmuxName: genTmuxName() }
}
function onSessionStatus({ id, status }) { sessStatus.value[id] = status }
function onSessionPersist({ id, persist }) { sessPersist.value[id] = persist }
function focusSession(id) { if (activeTab.value && id != null) activeTab.value.activeId = id }

// ---------------- 布局树操作（作用于某标签的 layout） ----------------
function findLeaf(node, sessionId) {
  if (!node) return null
  if (node.type === 'pane') return node.sessionId === sessionId ? node : null
  return findLeaf(node.a, sessionId) || findLeaf(node.b, sessionId)
}
function firstLeaf(node) {
  if (!node) return null
  if (node.type === 'pane') return node
  return firstLeaf(node.a) || firstLeaf(node.b)
}
function leavesOf(node) {
  if (!node) return []
  if (node.type === 'pane') return [node.sessionId]
  return [...leavesOf(node.a), ...leavesOf(node.b)]
}
function replaceLeaf(node, target, replacement) {
  if (!node) return node
  if (node === target) return replacement
  if (node.type === 'split') {
    return { ...node, a: replaceLeaf(node.a, target, replacement), b: replaceLeaf(node.b, target, replacement) }
  }
  return node
}
function removeLeaf(node, sessionId) {
  if (!node) return null
  if (node.type === 'pane') return node.sessionId === sessionId ? null : node
  const a = removeLeaf(node.a, sessionId)
  const b = removeLeaf(node.b, sessionId)
  if (a === null && b === null) return null
  if (a === null) return b
  if (b === null) return a
  return { ...node, a, b }
}
// 加载时按有效会话 id 重映射布局（被截断/缺失会话对应面板丢弃，父分屏自动折叠）
function remapLayout(node, validIds) {
  if (!node) return null
  if (node.type === 'pane') return validIds.has(node.sessionId) ? { ...node } : null
  const a = remapLayout(node.a, validIds)
  const b = remapLayout(node.b, validIds)
  if (a === null && b === null) return null
  if (a === null) return b
  if (b === null) return a
  return { ...node, a, b }
}
// 无保存布局时的默认布局：等分竖向堆叠
function defaultLayout(ids) {
  if (!ids.length) return null
  let node = { type: 'pane', sessionId: ids[0] }
  for (let i = 1; i < ids.length; i++) {
    node = { type: 'split', dir: 'v', ratio: i / (i + 1), a: node, b: { type: 'pane', sessionId: ids[i] } }
  }
  return node
}

// ---------------- 标签操作 ----------------
function usedTabNums() {
  const nums = new Set()
  tabs.value.forEach((t) => {
    const m = t.title.match(/^标签 (\d+)$/)
    if (m) nums.add(parseInt(m[1], 10))
  })
  return nums
}
function addTab() {
  if (totalSessions.value >= props.maxSessions) return
  const s = newSession()
  const used = usedTabNums()
  let num = 1
  while (used.has(num)) num++
  const tab = { id: nextTabId++, title: `标签 ${num}`, sessions: [s], layout: { type: 'pane', sessionId: s.id }, activeId: s.id }
  tabs.value.push(tab)
  activeTabId.value = tab.id
  save()
}
function switchTab(id) {
  if (id !== activeTabId.value) { activeTabId.value = id; save() }
}
async function renameTab(t) {
  try {
    const { value } = await ElMessageBox.prompt('标签名称', '重命名标签', {
      inputValue: t.title, confirmButtonText: '保存', cancelButtonText: '取消',
      inputValidator: (v) => (!v || !v.trim() ? '请输入名称' : true),
    })
    t.title = value.trim()
    save()
  } catch { /* 取消 */ }
}
function closeTab(tabId) {
  const tab = tabs.value.find((t) => t.id === tabId)
  if (!tab) return
  const doClose = () => {
    tab.sessions.forEach((s) => sessionRefs[s.id]?.kill())
    const i = tabs.value.indexOf(tab)
    if (i >= 0) tabs.value.splice(i, 1)
    tab.sessions.forEach((s) => { delete sessStatus.value[s.id]; delete sessPersist.value[s.id] })
    if (activeTabId.value === tabId) activeTabId.value = tabs.value.length ? tabs.value[tabs.value.length - 1].id : null
    save()
  }
  const anyConnected = tab.sessions.some((s) => (sessStatus.value[s.id] || 'idle') === 'connected')
  if (anyConnected) {
    ElMessageBox.confirm(`关闭「${tab.title}」将终止其中 ${tab.sessions.length} 个终端会话（含正在运行的命令），确定关闭？`, '关闭标签', {
      type: 'warning', confirmButtonText: '关闭', cancelButtonText: '取消',
    }).then(doClose).catch(() => {})
  } else doClose()
}

// 一键关闭所有终端：杀掉全部会话，收敛为零标签 + 空状态页
function closeAll() {
  if (!totalSessions.value) return
  ElMessageBox.confirm(`将关闭全部 ${totalSessions.value} 个终端会话（含正在运行的命令），确定关闭？`, '关闭全部终端', {
    type: 'warning', confirmButtonText: '关闭全部', cancelButtonText: '取消',
  }).then(() => {
    tabs.value.forEach((t) => t.sessions.forEach((s) => {
      sessionRefs[s.id]?.kill()
      delete sessStatus.value[s.id]
      delete sessPersist.value[s.id]
    }))
    tabs.value = []
    activeTabId.value = null
    // 刻意不再 addTab：「关闭全部」= 0 个，空状态页自带【新建标签】。
    // 曾经这里每次都塞一个空白标签回来，等于按了关闭只换来换皮（2026-11-13 用户点名）。
    save()
  }).catch(() => {})
}

// 清理远端孤儿 tmux 会话：keep 收集【所有】标签正在用的会话名（非仅活动标签），避免误杀切走的标签
async function cleanupOrphans() {
  if (!dbId.value) return
  const keep = tabs.value.flatMap((t) => t.sessions.map((s) => s.tmuxName))
  try {
    await ElMessageBox.confirm('将清理远端主机上不在当前标签里的孤儿终端会话（tmux），确定？', '清理孤儿会话', {
      type: 'warning', confirmButtonText: '清理', cancelButtonText: '取消',
    })
  } catch { return }
  try {
    const data = await http.post(`/hosts/${dbId.value}/terminal/cleanup`, { keep })
    ElMessage.success(`已清理 ${data?.killed?.length || 0} 个孤儿会话`)
  } catch { /* client 已提示 */ }
}

// ---------------- 面板操作（作用于活动标签） ----------------
function splitPane(paneNode, dir) {
  const tab = activeTab.value
  if (!tab) return
  if (totalSessions.value >= props.maxSessions) {
    ElMessage.warning(`最多 ${props.maxSessions} 个终端（config.yaml ui.terminal_max_sessions 可调）`)
    return
  }
  const s = newSession()
  tab.sessions.push(s)
  tab.layout = replaceLeaf(tab.layout, paneNode, { type: 'split', dir: dir || 'h', ratio: 0.5, a: paneNode, b: { type: 'pane', sessionId: s.id } })
  tab.activeId = s.id
  save()
}
function closePane(paneNode) {
  const tab = activeTab.value
  if (!tab) return
  const sess = tab.sessions.find((s) => s.id === paneNode.sessionId)
  if (!sess) return
  const doClose = () => {
    sessionRefs[paneNode.sessionId]?.kill()
    tab.layout = removeLeaf(tab.layout, paneNode.sessionId)
    tab.sessions = tab.sessions.filter((s) => s.id !== paneNode.sessionId)
    delete sessStatus.value[paneNode.sessionId]
    delete sessPersist.value[paneNode.sessionId]
    if (tab.activeId === paneNode.sessionId) {
      const remaining = leavesOf(tab.layout)
      tab.activeId = remaining.length ? remaining[0] : null
    }
    if (!tab.sessions.length) { closeTab(tab.id); return }
    save()
  }
  if ((sessStatus.value[paneNode.sessionId] || 'idle') === 'connected') {
    ElMessageBox.confirm(`关闭「${sess.title}」将终止其 shell 会话（含正在运行的命令），确定关闭？`, '关闭终端', {
      type: 'warning', confirmButtonText: '关闭', cancelButtonText: '取消',
    }).then(doClose).catch(() => {})
  } else doClose()
}
// 面板切换显示哪个终端：与目标终端所在面板交换（限本标签内，保持“每个终端恰在一个面板”）
function pickSession(paneNode, newId) {
  const tab = activeTab.value
  if (!tab || newId == null || newId === paneNode.sessionId) return
  const other = findLeaf(tab.layout, newId)
  if (!other) return
  const oldId = paneNode.sessionId
  paneNode.sessionId = newId
  other.sessionId = oldId
  save()
}

// ---------------- 持久化（服务器 term_sessions：标签+布局跨浏览器携带；旧 LS 键一次性上收） ----------------
let sessCache = null          // {hostId: entry}，模块级：多主机 Tab 共用一次 GET
const sessTimers = new Map()
async function serverSessions() {
  if (sessCache) return sessCache
  try { sessCache = ((await http.get('/term/sessions', { silent: true })) || {}).sessions || {} }
  catch { sessCache = {} }
  return sessCache
}
function buildEntry() {
  return {
    tabs: tabs.value.map((t) => ({
      id: t.id, title: t.title,
      sessions: t.sessions.map((s) => ({ id: s.id, title: s.title, tmuxName: s.tmuxName })),
      layout: t.layout, activeId: t.activeId,
    })),
    activeTabId: activeTabId.value,
  }
}
function save() {
  const entry = buildEntry()
  if (!sessCache) sessCache = {}
  sessCache[props.hostId] = entry
  clearTimeout(sessTimers.get(props.hostId))
  sessTimers.set(props.hostId, setTimeout(() => {
    http.put(`/term/sessions/${encodeURIComponent(props.hostId)}`, { value: entry }, { silent: true }).catch(() => {})
  }, 800))
}
async function load() {
  try {
    const all = await serverSessions()
    const saved = all[props.hostId]
    if (!saved) return
    if (Array.isArray(saved.tabs) && saved.tabs.length) {
      tabs.value = saved.tabs.map((t) => ({
        id: t.id, title: t.title || '标签',
        sessions: (t.sessions || []).map((s) => ({ id: s.id, title: s.title || '终端', tmuxName: s.tmuxName || genTmuxName() })),
        layout: t.layout, activeId: t.activeId,
      }))
      tabs.value.forEach((t) => {
        const valid = new Set(t.sessions.map((s) => s.id))
        t.layout = remapLayout(t.layout, valid) || defaultLayout(t.sessions.map((s) => s.id))
      })
      tabs.value = tabs.value.filter((t) => t.sessions.length)
      activeTabId.value = tabs.value.some((t) => t.id === saved.activeTabId) ? saved.activeTabId : (tabs.value[0]?.id ?? null)
    } else if (Array.isArray(saved.sessions) && saved.sessions.length) {
      // 旧格式（单一布局）迁移为单个标签
      const capped = saved.sessions.slice(0, props.maxSessions)
      const sessions = capped.map((s) => ({ id: (typeof s.id === 'number' ? s.id : nextSessionId++), title: s.title || '终端', tmuxName: s.tmuxName || genTmuxName() }))
      const valid = new Set(sessions.map((s) => s.id))
      const layout = (saved.layout ? remapLayout(saved.layout, valid) : null) || defaultLayout(sessions.map((s) => s.id))
      tabs.value = [{ id: nextTabId++, title: '标签 1', sessions, layout, activeId: sessions.some((s) => s.id === saved.activeId) ? saved.activeId : sessions[0].id }]
      activeTabId.value = tabs.value[0].id
    }
    if (tabs.value.length) {
      nextSessionId = Math.max(0, ...tabs.value.flatMap((t) => t.sessions.map((s) => s.id))) + 1
      nextTabId = Math.max(0, ...tabs.value.map((t) => t.id)) + 1
    }
  } catch { /* 忽略 */ }
}

async function resolveDbId() {
  try {
    const hosts = await api.hosts()
    const h = hosts.find((x) => x.id === props.hostId)
    dbId.value = h?.db_id || null
  } catch { dbId.value = null }
}

// 一次性迁移（2026-11-13 回归修复）：路由 id 从数字 db_id 换成 name 是 4ceb005 做的，
// 但本组件的 localStorage 条目按 props.hostId 存键——切换当天起，数字键下的标签布局
// （含 tmuxName，即远端 tmux 会话的名字）全体变孤儿：刷新 = 全新 tmux 窗口，
// 用户视角就是「会话没保持住」。这里把数字键条目搬到对应 name 键；两边都有布局时
// 新键为准（用户后来用的那套赢），数字键怎么都是垃圾，一律删。
// 旧 localStorage 键一次性上收：数字键→name 键（2026-11-13 教训保留），再逐个上传服务器。
// 服务器已有该主机数据＝服务器赢（新权威），旧浏览器残值直接丢弃。
async function migrateLegacyKeys() {
  try {
    const raw = localStorage.getItem(SESSIONS_KEY)
    if (!raw) return
    const all = JSON.parse(raw || '{}')
    const legacy = Object.keys(all).filter((k) => /^\d+$/.test(k))
    if (legacy.length) {
      const hosts = await api.hosts()
      const byDb = new Map(hosts.filter((h) => h.db_id != null).map((h) => [String(h.db_id), h.id]))
      for (const k of legacy) {
        const entry = all[k]
        const name = byDb.get(k)
        const keep = all[name] && (all[name].tabs || []).length
        if (name && entry && !keep) all[name] = entry
        delete all[k]
      }
    }
    const srv = await serverSessions()
    let ok = true
    for (const [hid, entry] of Object.entries(all)) {
      if (hid && !srv[hid] && (entry?.tabs?.length || entry?.sessions?.length)) {
        await http.put(`/term/sessions/${encodeURIComponent(hid)}`, { value: entry }, { silent: true }).then(() => { srv[hid] = entry }).catch(() => { ok = false })
      }
    }
    if (ok) localStorage.removeItem(SESSIONS_KEY)   // 全部安置妥当才删源，失败下次再试
  } catch { /* 忽略：迁移失败最坏维持现状 */ }
}

async function ensureLoaded() {
  if (tabs.value.length) return
  await migrateLegacyKeys()
  await load()
  if (!tabs.value.length) addTab()
}

// ---------------- 终端全屏 + 文件面板宽度 ----------------
// ---------- 全屏（页面级铺满）：终端浮到视口最上层，上下左右贴视口边 ----------
// 纯 CSS（fixed + inset:0），不测 getBoundingClientRect、不写 calc(100vh − 魔术数)：
// 高度交给 .term-body { flex: 1 }，xterm 的行列由 TermSession 里的 ResizeObserver 重新 fit。
const FILL_KEY = 'llmlens.term.fill'
const fill = ref(prefGet(FILL_KEY, '') === '1')
loadPrefs().then(() => { const v = prefGet(FILL_KEY, ''); if (v !== '' && (v === '1') !== fill.value) fill.value = v === '1' })

function applyBodyLock(on) {
  // 铺满时锁掉整页滚动：留着页面滚动条就等于右边还有一条没盖住的空白，看着像没铺满
  try { document.body.style.overflow = on ? 'hidden' : '' } catch { /* 忽略 */ }
}

function toggleFill() {
  fill.value = !fill.value
  prefSet(FILL_KEY, fill.value ? '1' : '0')
  applyBodyLock(fill.value && props.active)
}

watch([fill, () => props.active, () => props.hostId], ([f, a]) => applyBodyLock(f && a))
onMounted(() => applyBodyLock(fill.value && props.active))
onBeforeUnmount(() => applyBodyLock(false))

// 文件面板宽度：按浏览器记忆，可拖
const FP_W_KEY = 'llamalens.fpWidth'
const FP_W_MIN = 320
const FP_W_MAX = 900
const FP_W_DEFAULT = 460
const fpWidth = ref(FP_W_DEFAULT)
function loadFpWidth() {
  const v = parseInt(prefGet(FP_W_KEY, '') || '', 10)
  if (Number.isFinite(v) && v >= FP_W_MIN && v <= FP_W_MAX) fpWidth.value = v
}
function startFpDrag(ev) {
  ev.preventDefault()
  const startX = ev.clientX
  const startW = fpWidth.value
  const move = (e) => {
    // 面板在右侧：往左拖 = 变宽
    const w = Math.min(FP_W_MAX, Math.max(FP_W_MIN, startW + (startX - e.clientX)))
    fpWidth.value = w
  }
  const up = () => {
    window.removeEventListener('mousemove', move)
    window.removeEventListener('mouseup', up)
    prefSet(FP_W_KEY, String(fpWidth.value))
  }
  window.addEventListener('mousemove', move)
  window.addEventListener('mouseup', up)
}

// ---------------- 生命周期 ----------------
// 文件面板自己会按 dbId/active 重载（FilePanel 内部 watch），这里只补两下：
// 面板刚打开时立刻刷一次 + 换主机时把路径与缓存整体作废。
onMounted(() => {
  resolveDbId()
  if (props.active) {
    ensureLoaded()
    if (filePanel.value) filePanelRef.value?.reload()
  }
})
watch(() => props.active, (a) => {
  if (a) {
    if (!tabs.value.length) ensureLoaded()
    if (filePanel.value) filePanelRef.value?.reload()
  }
})
watch(() => props.hostId, () => {
  // 切换主机：重建标签 + 重置文件面板（路径/列表/du 缓存全部作废）
  tabs.value = []
  activeTabId.value = null
  sessStatus.value = {}
  sessPersist.value = {}
  for (const k in sessionRefs) delete sessionRefs[k]
  dbId.value = null
  filePanelRef.value?.reset()
  resolveDbId()
  ensureLoaded().then(() => {
    if (props.active && filePanel.value) filePanelRef.value?.reload()
  })
})
</script>

<style scoped>
/* 工具栏一带原本是终端最浪费的一条：实测工具栏 31px + .tab-pane 默认 gap 22px + margin-bottom 10px
   = 63px 才轮到工作区（用户原话「这里太高了，这里都没东西」）。压成 25 + 8 + 0，工作区白赚两行。
   宽度方向保持左（状态/标签）右（动作）两端对齐：窄屏下按钮不会被标签挤掉。 */
.tab-pane.term-scope {
  gap: 8px;
  /* 整块高度 = 视口 − 页面 chrome（顶栏 / Tab 条 / content 上内边距，见 HostDetailView 的 --tb-h 等变量）。
     工作区自己 flex:1，工具栏以后变高变矮都不用再改 calc 里的魔术数。 */
  height: calc(100vh - var(--chrome-top, 0px) - var(--tb-h, 56px) - var(--tabs-h, 28px) - var(--pad-top, 10px));
  min-height: 480px;
}
.term-toolbar { display: flex; align-items: center; gap: 6px; margin-bottom: 0; }
.term-status { display: inline-flex; align-items: center; gap: 6px; font-size: 11.5px; padding: 1px 8px; border-radius: 20px; border: 1px solid var(--lc-border, #333); white-space: nowrap; }
.term-warn { display: inline-flex; align-items: center; font-size: 11.5px; padding: 1px 8px; border-radius: 20px; border: 1px solid var(--el-color-warning, #b8863b); color: var(--el-color-warning, #e6a23c); background: rgba(230, 162, 60, .08); white-space: nowrap; cursor: help; }
.st-dot { width: 8px; height: 8px; border-radius: 50%; background: #888; }
.st-connected { color: #22c55e; } .st-connected .st-dot { background: #22c55e; box-shadow: 0 0 6px #22c55e; }
.st-connecting { color: #eab308; } .st-connecting .st-dot { background: #eab308; animation: term-pulse 1s infinite; }
.st-closed, .st-error { color: #ef4444; } .st-closed .st-dot, .st-error .st-dot { background: #ef4444; }
@keyframes term-pulse { 50% { opacity: 0.3; } }
.term-host-label { color: var(--text-dim, #888); font-size: 12px; white-space: nowrap; }
.term-tabs { display: flex; align-items: center; gap: 4px; flex: 0 1 auto; min-width: 0; overflow-x: auto; padding: 0; scrollbar-width: thin; }
.term-tab { display: inline-flex; align-items: center; gap: 5px; padding: 2px 6px 2px 8px; border-radius: 6px; border: 1px solid var(--lc-border, #333); font-size: 12px; cursor: pointer; color: var(--lc-text-muted, #999); user-select: none; flex-shrink: 0; }
.term-tab:hover { color: var(--text, #ddd); }
.term-tab.on { background: color-mix(in srgb, var(--lc-primary, #409eff) 12%, transparent); border-color: var(--lc-primary, #409eff); color: var(--text, #eee); }
.tt-title { max-width: 120px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.tt-count { font-size: 10px; line-height: 14px; color: var(--lc-primary, #409eff); border: 1px solid color-mix(in srgb, var(--lc-primary, #409eff) 40%, transparent); border-radius: 8px; padding: 0 4px; flex-shrink: 0; }
.tt-close { font-size: 12px; color: #888; }
.tt-close:hover { color: #ef4444; }
.toolbar-spacer { flex: 1; }
/* 工作区高度由上面的 .term-scope 减掉工具栏得出，不再写 calc(100vh − 魔术数) */
.term-body { display: flex; gap: 12px; align-items: stretch; flex: 1 1 auto; min-height: 0; }
/* 全屏（页面级铺满）：整块浮到视口最上层，顶栏 / Tab 条 / 页面留白全被盖住。
   z-index 1000 是刻意选的：高于页面里最高的顶栏（20），低于 Element Plus 弹层（实测 popper 2028），
   所以下拉、消息、确认框照样能盖在终端上面。 */
.term-scope.page-fill {
  position: fixed; inset: 0; z-index: 1000; height: auto;   /* 铺满时高度由 inset 决定，覆盖上面的 chrome 推算 */
  display: flex; flex-direction: column; gap: 10px;
  padding: 10px 12px 12px; background: var(--bg, #10121a);
}
.term-scope.page-fill .term-toolbar { margin-bottom: 0; }
.term-scope.page-fill .term-body { flex: 1 1 auto; height: auto; min-height: 0; }
.term-sessions { display: flex; flex: 1; min-width: 0; min-height: 0; }
.term-empty { position: relative; flex: 1; display: flex; flex-direction: column; gap: 12px; align-items: center; justify-content: center; border-radius: 10px; border: 1px solid var(--lc-border, #333); background: #161822; color: #aab; font-size: 13px; }
.file-panel { width: 400px; flex-shrink: 0; display: flex; flex-direction: column; height: 100%; border: 1px solid var(--lc-border, #333); border-radius: 10px; overflow: hidden; background: var(--lc-bg, #fff); }
.fp-bar { display: flex; gap: 6px; padding: 8px; border-bottom: 1px solid var(--lc-border, #eee); }
.fp-bar .el-input { flex: 1; }
.fp-search { padding: 8px 8px 0; }
.fp-actions { display: flex; gap: 6px; padding: 8px; border-bottom: 1px solid var(--lc-border, #eee); }
.fp-list { flex: 1; overflow-y: auto; min-height: 0; }
.fp-row { display: flex; align-items: center; gap: 8px; padding: 6px 10px; cursor: pointer; border-bottom: 1px solid color-mix(in srgb, var(--lc-border, #ddd) 40%, transparent); font-size: 13px; }
.fp-row:hover { background: color-mix(in srgb, var(--lc-primary, #409eff) 8%, transparent); }
.fp-row .fp-ops { margin-left: auto; display: none; }
.fp-row:hover .fp-ops { display: inline-flex; }
.fp-ico { color: var(--lc-text-muted, #999); }
.fp-row.dir .fp-ico { color: #eab308; }
.fp-name { flex: 1; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.fp-meta { color: var(--lc-text-muted, #999); font-size: 12px; flex-shrink: 0; }
.fp-empty { padding: 30px 0; text-align: center; color: var(--lc-text-muted, #999); font-size: 13px; }
.fp-pager { display: flex; align-items: center; gap: 8px; padding: 8px; border-top: 1px solid var(--lc-border, #eee); }
.fp-pager-info { flex: 1; font-size: 12px; color: var(--lc-text-muted, #999); }
.fav-item { display: flex; align-items: center; gap: 8px; }
.fav-path { flex: 1; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.fav-del { color: #999; flex-shrink: 0; }
.fav-del:hover { color: #ef4444; }
.fp-up-progress { display: flex; align-items: center; gap: 8px; padding: 6px 8px; border-bottom: 1px solid var(--lc-border, #eee); background: color-mix(in srgb, var(--lc-primary, #409eff) 6%, transparent); }
.fp-up-label { font-size: 12px; color: var(--lc-text-muted, #666); max-width: 150px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.fp-up-bar { flex: 1; }

/* ---------------- 显示设置浮层（字号 + 配色主题） ---------------- */
.tdp { display: flex; flex-direction: column; gap: 10px; }
.tdp-row { display: flex; align-items: center; justify-content: space-between; gap: 10px; }
.tdp-label { font-size: 12px; color: var(--lc-text-muted, #888); letter-spacing: .02em; }
.tdp-sub { margin-top: 0; }
.tdp-div { height: 1px; background: var(--lc-border, rgba(255,255,255,.08)); margin: 1px 0; }
.tdp-fs {
  display: flex; align-items: center; gap: 2px; padding: 2px;
  background: rgba(127,127,127,.08); border: 1px solid var(--lc-border, rgba(255,255,255,.1));
  border-radius: 8px;
}
.tdp-fs button {
  background: transparent; color: var(--lc-text, #ddd); border: 0;
  border-radius: 6px; font-size: 12px; padding: 3px 10px; cursor: pointer; font-family: inherit;
  transition: background .12s, color .12s;
}
.tdp-fs button:hover:not(:disabled) { background: color-mix(in srgb, var(--lc-primary, #409eff) 16%, transparent); color: var(--lc-primary, #409eff); }
.tdp-fs button:disabled { opacity: .4; cursor: default; }
.tdp-fs b { font-size: 12.5px; min-width: 46px; text-align: center; font-weight: 600; }
.tdp-list { display: grid; grid-template-columns: 1fr 1fr; gap: 6px; max-height: 268px; overflow-y: auto; }
.tdp-item {
  position: relative; display: flex; align-items: center; gap: 8px; padding: 6px 8px;
  border: 1px solid var(--lc-border, rgba(255,255,255,.07)); border-radius: 8px;
  background: rgba(127,127,127,.05); color: var(--lc-text, #ddd); font-size: 12px;
  cursor: pointer; text-align: left; font-family: inherit; transition: border-color .12s, background .12s;
}
.tdp-item:hover { background: color-mix(in srgb, var(--lc-primary, #409eff) 10%, transparent); }
.tdp-item.on { border-color: var(--lc-primary, #409eff); background: color-mix(in srgb, var(--lc-primary, #409eff) 14%, transparent); }
.tdp-item span { white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
.tdp-sw {
  flex: none; width: 34px; height: 20px; border-radius: 5px; border: 1px solid;
  font-size: 10px; line-height: 18px; text-align: center; font-style: normal;
  box-shadow: inset 0 0 0 1px rgba(255,255,255,.06);
}
.tdp-check { position: absolute; right: 8px; font-style: normal; font-size: 11px; color: var(--lc-primary, #409eff); }
.tdp-note { margin: 0; font-size: 11px; line-height: 1.6; color: var(--lc-text-muted, #888); }
</style>
