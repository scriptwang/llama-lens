<template>
  <div class="term-host-wrap" :style="{ background: termBg, borderColor: termBorder }">
    <div ref="termHost" class="term-host" @contextmenu.prevent="onContextMenu" />
    <div v-if="status === 'idle' || status === 'connecting'" class="term-overlay"
         :style="{ background: overlayBg, color: termFg }">
      <span v-if="status === 'connecting'">正在连接 {{ hostLabel || '服务器' }} …</span>
      <template v-else>
        <span>终端未连接</span>
        <el-button size="small" type="primary" @click="connect">连接</el-button>
      </template>
    </div>
    <div v-else-if="status === 'error' || status === 'closed'" class="term-overlay"
         :style="{ background: overlayBg, color: termFg }">
      <span>{{ status === 'error' ? (errMsg || '连接失败') : '会话已结束' }}</span>
      <el-button size="small" type="primary" @click="reconnect">重新连接</el-button>
    </div>
  </div>
</template>

<script setup>
import { computed, nextTick, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { ElMessage } from 'element-plus/es/components/message/index.mjs'
import { Terminal } from '@xterm/xterm'
import { FitAddon } from '@xterm/addon-fit'
import { WebLinksAddon } from '@xterm/addon-web-links'
import { ClipboardAddon } from '@xterm/addon-clipboard'
import '@xterm/xterm/css/xterm.css'
import { termDisplay, resolveTermTheme } from '../termTheme'

// 配色与字号来自【终端 · Aa 显示】设置（termTheme.js）：
// palette=auto 时跟随面板主题（含明暗），否则用用户选的固定配色。
// computed 自动跟踪 themeState.id 与 termDisplay.palette，改哪边都会实时重绘。
const termTheme = computed(() => resolveTermTheme())
const termBg = computed(() => termTheme.value.background || '#161822')
const termFg = computed(() => termTheme.value.foreground || '#d8dce8')
const termBorder = computed(() => termTheme.value.selectionBackground || '#333')
// 浮层用主题背景 + 不透明度（hex 直接加 d9 = 85% 不透明；非 hex 原样透传）
const overlayBg = computed(() =>
  /^#[0-9a-fA-F]{6}$/.test(termBg.value) ? `${termBg.value}d9` : termBg.value)

// 单个终端会话：独立 xterm + 独立 WS（后端每个连接开独立 SSH shell，互不干扰）
const props = defineProps({
  id: Number,
  dbId: { type: Number, default: null },
  active: Boolean,
  hostLabel: { type: String, default: '' },
  tmuxName: { type: String, default: '' },
})
const emit = defineEmits(['status', 'persist'])

const termHost = ref(null)
const status = ref('idle')  // idle | connecting | connected | closed | error
const errMsg = ref('')
let term = null
let fit = null
let ws = null
let ro = null

watch(status, (v) => emit('status', { id: props.id, status: v }))

function wsUrl() {
  const proto = location.protocol === 'https:' ? 'wss' : 'ws'
  const token = encodeURIComponent(localStorage.getItem('llama_token') || '')
  const sess = props.tmuxName ? `&session=${encodeURIComponent(props.tmuxName)}` : ''
  return `${proto}://${location.host}/api/hosts/${props.dbId}/terminal/ws?token=${token}${sess}`
}

function initTerm() {
  if (term || !termHost.value) return
  term = new Terminal({
    cursorBlink: true,
    fontSize: termDisplay.fontSize,
    fontFamily: 'ui-monospace, SFMono-Regular, "JetBrains Mono", Menlo, Consolas, monospace',
    theme: termTheme.value,
    scrollback: 5000,
    allowProposedApi: true,
  })
  fit = new FitAddon()
  term.loadAddon(fit)
  term.loadAddon(new WebLinksAddon())
  term.loadAddon(new ClipboardAddon())
  term.open(termHost.value)
  try { fit.fit() } catch { /* 隐藏时忽略 */ }
  // Ctrl/Cmd+C：有选区=复制（放行浏览器原生 copy 事件），无选区=发 ^C（SIGINT）
  // Ctrl/Cmd+V：粘贴（放行浏览器原生 paste 事件）
  // 默认 xterm.js 会把 Ctrl+C/V 转成 ^C/^V 发给 shell 并 preventDefault，导致复制/粘贴失效
  term.attachCustomKeyEventHandler((ev) => {
    if (ev.type === 'keydown' && (ev.ctrlKey || ev.metaKey) && !ev.shiftKey && !ev.altKey) {
      if (ev.code === 'KeyC') return !term.hasSelection()
      if (ev.code === 'KeyV') return false
    }
    return true
  })
  term.onData((d) => {
    if (ws && ws.readyState === WebSocket.OPEN) ws.send(JSON.stringify({ type: 'input', data: d }))
  })
  // ---------------- tmux 滚轮：合成按键，不走鼠标 ----------------
  // 刻意不开 tmux mouse（2026-11-12 开过当晚撤回）：mouse on 会把左键拖拽整个
  // 喂给 tmux，xterm 选区形同虚设——高亮松手即消失、选中即复制失效。
  // 滚轮 = C-b [ 进 copy-mode + PgUp/PgDn 翻页；停滚 800ms 自动 Esc 回壳，
  // 不滚动时 arrow/历史键完全属于 shell。prefix 由后端 attach 时钉死 C-b（会话级）。
  let copyMode = false
  let copyExit = 0
  let wheelAcc = 0
  term.attachCustomWheelEventHandler((ev) => {
    if (!props.tmuxName) return true // 无 tmux 的会话：走 xterm 自己的 5000 行回滚
    ev.preventDefault()
    if (!ws || ws.readyState !== WebSocket.OPEN) return false
    wheelAcc += ev.deltaY
    while (Math.abs(wheelAcc) >= 96) {
      const down = wheelAcc > 0
      wheelAcc -= down ? 96 : -96
      if (!copyMode) { term.input('\x02['); copyMode = true }
      term.input(down ? '\x1b[6~' : '\x1b[5~')
    }
    clearTimeout(copyExit)
    copyExit = setTimeout(() => {
      if (copyMode) { term.input('\x1b'); copyMode = false }
    }, 800)
    return false
  })
  term.onKey(({ domEvent }) => {
    // 用户敲普通键：tmux 对 copy-mode 未绑定的键自己会退出并透传，别注入 Esc 弄脏；
    // 翻页/方向键视为滚动还在继续，不拆状态。
    if (!copyMode) return
    if (['ArrowUp', 'ArrowDown', 'PageUp', 'PageDown', 'Home', 'End', ' '].includes(domEvent.key)) return
    clearTimeout(copyExit)
    copyMode = false
  })
  // 选中即复制（鼠标松开时）
  termHost.value.addEventListener('mouseup', () => {
    const sel = term?.getSelection()
    if (sel) void copyText(sel)
  })
  ro = new ResizeObserver(() => {
    const el = termHost.value
    // 隐藏（切走 Tab）时尺寸为 0：忽略，避免把 shell 收缩成 2x1
    if (!el || el.clientWidth === 0 || el.clientHeight === 0) return
    try {
      fit.fit()
      if (ws && ws.readyState === WebSocket.OPEN) {
        ws.send(JSON.stringify({ type: 'resize', cols: term.cols, rows: term.rows }))
      }
    } catch { /* 隐藏时忽略 */ }
  })
  ro.observe(termHost.value)
}

function connect() {
  if (!props.dbId) return
  if (ws) { try { ws.close() } catch { /* ignore */ } ws = null }
  term?.clear()
  errMsg.value = ''
  status.value = 'connecting'
  ws = new WebSocket(wsUrl())
  ws.onopen = () => {
    if (term) ws.send(JSON.stringify({ type: 'resize', cols: term.cols, rows: term.rows }))
  }
  ws.onmessage = (ev) => {
    let m
    try { m = JSON.parse(ev.data) } catch { return }
    if (m.type === 'output') term?.write(m.data)
    else if (m.type === 'status') {
      if (m.state === 'ready') { status.value = 'connected'; emit('persist', { id: props.id, persist: !!m.persist }) }
      else if (m.state === 'closed') status.value = 'closed'
      else if (m.state === 'error') { status.value = 'error'; errMsg.value = m.reason || '' }
    }
  }
  ws.onerror = () => { if (status.value !== 'connected') { status.value = 'error'; errMsg.value = 'WebSocket 连接错误' } }
  ws.onclose = () => { if (status.value === 'connected' || status.value === 'connecting') status.value = 'closed' }
}

function reconnect() { connect() }
// 重新计算尺寸并把 cols/rows 同步给远端 pty（字号变化、标签切回可见时都要）
function refit() {
  try {
    fit?.fit()
    if (ws && ws.readyState === WebSocket.OPEN && term) {
      ws.send(JSON.stringify({ type: 'resize', cols: term.cols, rows: term.rows }))
    }
  } catch { /* 隐藏/未连接时忽略 */ }
}
function clearTerm() { term?.clear() }
// 关闭标签时通知后端杀 tmux 会话（WS 断开本身不杀，刷新后要重连恢复）
function kill() {
  if (props.tmuxName && ws && ws.readyState === WebSocket.OPEN) {
    try { ws.send(JSON.stringify({ type: 'kill' })) } catch { /* ignore */ }
  }
}

// ---------------- 剪贴板（右键：有选区=复制，无选区=粘贴；选中即复制） ----------------
// 兼容非安全上下文（http://dev.lan）：Clipboard API 不可用时回退 execCommand
async function copyText(text) {
  try {
    if (navigator.clipboard?.writeText) {
      await navigator.clipboard.writeText(text)
      return true
    }
  } catch { /* 继续回退 */ }
  try {
    const prev = document.activeElement
    const ta = document.createElement('textarea')
    ta.value = text
    ta.style.cssText = 'position:fixed;top:0;left:0;opacity:0'
    document.body.appendChild(ta)
    ta.focus()
    ta.select()
    const okc = document.execCommand('copy')
    ta.remove()
    // 回退路径会偷焦点：不还原则终端收不到按键（vim 里表现为"卡住"）
    if (prev && prev !== document.body && prev.focus) prev.focus()
    return okc
  } catch { return false }
}
// http（非安全上下文）粘贴：Chrome 在 http 页面禁程序化读剪贴板，也禁止网页伪造
// Ctrl+V（paste 事件必须由真实按键产生）——浏览器手里只剩用户那一键。
// 所以右键不再弹任何浮层：焦点留在终端，Ctrl+V 直接进 xterm；只给一条 2s 自淡
// 气泡交代手势。https/localhost 走上面的 readText，连气泡都不出现。
let pasteHint = null
let pasteHintTimer = 0
function showPasteHint(msg) {
  const wrap = termHost.value?.parentElement
  if (!wrap) return
  clearTimeout(pasteHintTimer)
  if (!pasteHint) {
    pasteHint = document.createElement('div')
    pasteHint.className = 'term-paste-hint'
  }
  pasteHint.textContent = msg
  if (!pasteHint.isConnected) wrap.appendChild(pasteHint)
  pasteHint.classList.add('show')
  pasteHintTimer = setTimeout(() => pasteHint?.classList.remove('show'), 2200)
}
function hidePasteHint() {
  clearTimeout(pasteHintTimer)
  pasteHint?.classList.remove('show')
}
async function pasteText() {
  term?.focus()
  try {
    if (navigator.clipboard?.readText) {
      const text = await navigator.clipboard.readText()
      if (text) term?.paste(text)
      return
    }
  } catch { /* 权限被拒 / API 不可用 → 走提示 */ }
  // Firefox 等允许 execCommand('paste') 的浏览器直接命中
  try {
    const ta = term?.textarea
    if (ta) {
      ta.focus()
      if (document.execCommand('paste')) return
    }
  } catch { /* ignore */ }
  // Chrome + http：只剩真按键。焦点还给终端，按 Ctrl+V 即刻进终端。
  term?.focus()
  showPasteHint('按 Ctrl+V 粘贴进终端（http 页面浏览器禁程序化读取剪贴板）')
}
function onContextMenu(e) {
  e.preventDefault()
  const sel = term?.getSelection()
  if (sel) {
    void copyText(sel).then((okc) => {
      if (okc) ElMessage.success('已复制选中文本')
      else ElMessage.warning('复制失败，请选中文字后按 Ctrl+C')
    })
  } else {
    void pasteText()
  }
}

// ---------------- 生命周期 ----------------
onMounted(() => {
  initTerm()
  if (props.dbId && props.active) connect()
})
watch(() => props.dbId, (v) => {
  if (v && (status.value === 'idle' || status.value === 'error' || status.value === 'closed')) connect()
})
// 主题切换时实时更新 xterm 配色（无需重建终端）
watch(termTheme, (t) => { if (term) term.options.theme = t })
// 字号实时生效：换完必须重新 fit，并把新的 cols/rows 告诉远端 pty（否则 vim/top 排版错位）
watch(() => termDisplay.fontSize, (n) => {
  if (!term) return
  term.options.fontSize = n
  refit()
})
watch(() => props.active, (a) => {
  if (a) {
    nextTick(() => {
      initTerm()
      refit()
    })
  } else {
    hidePasteHint()
  }
})
onBeforeUnmount(() => {
  hidePasteHint()
  pasteHint?.remove()
  pasteHint = null
  ro?.disconnect()
  if (ws) { try { ws.close() } catch { /* ignore */ } }
  term?.dispose()
})

defineExpose({ clear: clearTerm, reconnect, paste: pasteText, kill })
</script>

<style scoped>
.term-host-wrap { position: absolute; inset: 0; border-radius: 10px; overflow: hidden; border: 1px solid var(--lc-border, #333); padding: 8px 4px 4px 10px; background: #161822; }
.term-host { width: 100%; height: 100%; }
.term-overlay { position: absolute; inset: 0; display: flex; flex-direction: column; gap: 12px; align-items: center; justify-content: center; background: rgba(22, 24, 34, 0.82); color: #aab; font-size: 13px; }
</style>

<style>
/* 粘贴提示气泡：贴底居中，2s 自淡，pointer-events:none——它是提示不是对话框 */
.term-paste-hint { position: absolute; left: 50%; bottom: 16px; transform: translateX(-50%); z-index: 30; pointer-events: none; opacity: 0; transition: opacity .3s; background: rgba(20, 24, 36, 0.88); border: 1px solid rgba(122, 162, 247, 0.35); border-radius: 8px; padding: 6px 14px; font-size: 12px; color: #c8d0e0; white-space: nowrap; }
.term-paste-hint.show { opacity: 1; }
</style>
