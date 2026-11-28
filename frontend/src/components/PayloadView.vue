<template>
  <!-- 一个内容框 = 该 PayloadView 实例（请求一块 / 响应一块）。框高固定内部滚动；
       右上角 ⛶ 只看本框内容的全屏。 -->
  <div class="pv" :class="{ 'pv-full': full }">
    <div class="pv-top">
      <span class="dim">{{ summary }}</span>
      <span>
        <button v-if="full" class="pv-btn" @click="full = false">✕ 退出全屏</button>
        <button v-else class="pv-btn" title="全屏预览本内容" @click="full = true">⛶ 全屏</button>
      </span>
    </div>
    <template v-if="parsed">
      <div v-if="meta.length" class="pv-meta">
        <span v-for="m in meta" :key="m.k" class="pv-chip mono">{{ m.k }}={{ m.v }}</span>
      </div>
      <div v-for="(msg, i) in messages" :key="i" class="pv-msg">
        <span class="pv-role" :class="'r-' + (msg.role || 'x')">{{ msg.role || '?' }}</span>
        <template v-if="Array.isArray(msg.content)">
          <template v-for="(p, j) in msg.content" :key="j">
            <div v-if="p && p.type === 'text'" class="md" v-html="md(p.text ?? p.content ?? '')"></div>
            <img v-else-if="p && p.type === 'image_url' && p.image_url && p.image_url.url"
                 class="pv-img" loading="lazy" :src="p.image_url.url"
                 alt="消息图片" @click="$event.target.classList.toggle('big')" />
            <span v-else class="pv-else mono">[{{ (p && p.type) || 'part' }}]</span>
          </template>
        </template>
        <div v-else class="md" v-html="md(fmt(msg.content))"></div>
      </div>
      <div v-if="genImages.length" class="pv-msg">
        <span class="pv-role r-assistant">生成图像</span>
        <img v-for="(u, i) in genImages" :key="i" class="pv-img" loading="lazy" :src="u"
             alt="生成图片" @click="$event.target.classList.toggle('big')" />
      </div>
    </template>
    <!-- 非 JSON（SSE chunk 原文等）保持原样 -->
    <pre v-else class="mono pv-raw">{{ raw }}</pre>
  </div>
</template>

<script setup>
import { computed, ref, onMounted, onUnmounted } from 'vue'
import { marked } from 'marked'
import hljs from 'highlight.js/lib/common'
import 'highlight.js/styles/github-dark.css'

const props = defineProps({ raw: { type: String, default: '' } })

const esc = (s) => String(s).replace(/[&<>"']/g,
  (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]))

// 安全：messages 是不可信外部输入。raw HTML 一律转义；markdown 图片不产 <img>
// （data: 图走自己的渲染）；链接只放行 http/https 且 noopener；代码经 hljs（内部转义）。
marked.use({
  gfm: true,
  breaks: true,
  renderer: {
    html: (h) => esc(h),
    image: (href, title, text) => esc(text || href || ''),
    link: (href, title, text) => {
      if (!/^https?:\/\//i.test(href || '')) return text || esc(href || '')
      return `<a href="${esc(href)}" target="_blank" rel="noopener noreferrer">${text || esc(href)}</a>`
    },
    code: (code, lang) => {
      let out
      if (lang && hljs.getLanguage(lang)) {
        try { out = hljs.highlight(code, { language: lang, ignoreIllegals: true }).value }
        catch { out = esc(code) }
      } else {
        try { out = hljs.highlightAuto(code).value } catch { out = esc(code) }
      }
      return `<pre class="hljs"><code>${out}</code></pre>\n`
    },
    codespan: (code) => `<code>${code}</code>`, // v12 传入前已转义，不再二次 esc
  },
})

const mdCache = new Map()
function md(text) {
  const t = text == null ? '' : String(text)
  if (!t) return ''
  let h = mdCache.get(t)
  if (h === undefined) {
    h = marked.parse(t)
    if (mdCache.size > 40) mdCache.clear()
    mdCache.set(t, h)
  }
  return h
}

const parsed = computed(() => {
  const s = props.raw
  if (!s) return null
  const t = s.trim()
  if (!t.startsWith('{') && !t.startsWith('[')) return null
  try { return JSON.parse(t) } catch { return null }
})

const messages = computed(() => {
  const d = parsed.value
  return d && Array.isArray(d.messages) ? d.messages : []
})

const chars = computed(() => {
  if (!parsed.value) return (props.raw || '').length
  return messages.value.reduce((s, m) => {
    if (typeof m.content === 'string') return s + m.content.length
    if (Array.isArray(m.content)) return s + m.content.reduce((a, p) => a + ((p && (p.text || p.content)) || '').length, 0)
    return s
  }, 0)
})
const summary = computed(() => {
  const n = chars.value
  const size = n > 9999 ? (n / 1000).toFixed(1) + 'k' : n
  return parsed.value && messages.value.length ? `${messages.value.length} 条消息 · ${size} 字` : `${size} 字`
})

// 顶层标量参数一行收纳，不占正文
const META_KEYS = ['model', 'stream', 'max_tokens', 'temperature', 'top_p', 'frequency_penalty',
                   'presence_penalty', 'stop', 'seed', 'n', 'tools', 'response_format']
const meta = computed(() => {
  const d = parsed.value
  if (!d || typeof d !== 'object') return []
  return META_KEYS.filter((k) => d[k] !== undefined && d[k] !== null)
    .map((k) => ({ k, v: typeof d[k] === 'object' ? JSON.stringify(d[k]).slice(0, 40) : String(d[k]) }))
})

// 图像生成响应：data[].b64_json / data[].url / images[]
const genImages = computed(() => {
  const d = parsed.value
  if (!d || typeof d !== 'object') return []
  const arr = Array.isArray(d.data) ? d.data : Array.isArray(d.images) ? d.images : []
  return arr.map((it) => (it && (it.b64_json
    ? 'data:image/png;base64,' + it.b64_json
    : it.url))).filter(Boolean)
})

function fmt(v) { return v == null ? '' : typeof v === 'object' ? JSON.stringify(v, null, 1) : String(v) }

// 全屏：仅本框升为覆盖层（请求框/响应框各自独立），Esc 退出
const full = ref(false)
function onKey(e) { if (e.key === 'Escape' && full.value) full.value = false }
onMounted(() => window.addEventListener('keydown', onKey))
onUnmounted(() => window.removeEventListener('keydown', onKey))
</script>

<style scoped>
/* 固定高度内容框：内部滚动，长 prompt 不顶穿抽屉 */
.pv { position: relative; border: 1px solid var(--card-border); border-radius: 8px;
      background: rgba(255, 255, 255, 0.02); max-height: 360px; overflow-y: auto; padding: 8px 12px 12px; }
.pv-top { position: sticky; top: -8px; z-index: 2; display: flex; justify-content: space-between; align-items: center;
          background: color-mix(in srgb, var(--bg, #0b0f14) 93%, transparent); margin: -8px -12px 6px;
          padding: 7px 12px; border-bottom: 1px solid var(--card-border); }
.pv-top .dim { font-size: 11px; }
.pv-btn { font-size: 11px; color: var(--text-dim); background: transparent; border: 1px solid var(--card-border);
          border-radius: 4px; padding: 2px 9px; cursor: pointer; font-family: inherit; }
.pv-btn:hover { color: var(--cyan); border-color: var(--cyan); }

/* 本框内容全屏 */
.pv.pv-full { position: fixed; inset: 18px; z-index: 3000; max-height: none; padding: 0 20px 24px;
              background: var(--bg, #0b0f14); border-color: var(--card-border-hover);
              box-shadow: 0 12px 48px rgba(0, 0, 0, 0.65); }
.pv.pv-full .pv-top { top: 0; margin: 0 -20px 10px; padding: 10px 20px; }

.pv-meta { display: flex; flex-wrap: wrap; gap: 5px; margin-bottom: 8px; }
.pv-chip { font-size: 11px; color: var(--text-dim); border: 1px solid var(--card-border); border-radius: 4px; padding: 1px 7px; }

/* 消息连续流：role 小标 + 正文，不再每条一个框 */
.pv-msg { padding: 8px 0; border-bottom: 1px dashed rgba(255, 255, 255, 0.05); }
.pv-msg:last-child { border-bottom: 0; }
.pv-role { display: inline-block; font-size: 11px; margin-bottom: 4px; color: var(--text-dim); }
.pv-role.r-system { color: #8a93a6; }
.pv-role.r-developer { color: var(--cyan); }
.pv-role.r-user { color: #7dd87d; }
.pv-role.r-assistant { color: #e8b04b; }

/* markdown 基本渲染 */
.md :deep(p) { margin: 0 0 8px; }
.md :deep(h1), .md :deep(h2), .md :deep(h3), .md :deep(h4) { margin: 10px 0 6px; font-size: 13px; color: var(--text); }
.md :deep(ul), .md :deep(ol) { margin: 0 0 8px; padding-left: 20px; }
.md :deep(li) { margin: 1px 0; }
.md :deep(a) { color: var(--cyan); }
.md :deep(blockquote) { margin: 0 0 8px; padding: 2px 10px; border-left: 3px solid var(--card-border); color: var(--text-dim); }
.md :deep(code) { font-family: var(--mono, monospace); font-size: 11.5px; background: rgba(0, 0, 0, 0.35);
                  border-radius: 3px; padding: 0 4px; }
.md :deep(pre.hljs) { font-size: 11.5px; margin: 0 0 8px; padding: 8px 10px; border-radius: 5px;
                      border: 1px solid var(--card-border); overflow-x: auto; background: #0d1117; }
.md :deep(pre.hljs code) { background: transparent; padding: 0; }
.md :deep(table) { border-collapse: collapse; margin: 0 0 8px; font-size: 11.5px; }
.md :deep(th), .md :deep(td) { border: 1px solid var(--card-border); padding: 2px 8px; }
.md { font-size: 12.5px; line-height: 1.55; }

.pv-raw { white-space: pre-wrap; word-break: break-all; font-size: 12px; }
.pv-else { font-size: 11px; color: var(--text-dim); }
.pv-img {
  display: block; max-width: 320px; max-height: 240px; margin: 6px 0;
  border: 1px solid var(--card-border); border-radius: 6px; cursor: zoom-in;
  background: rgba(0, 0, 0, 0.25);
}
.pv-img.big { max-width: 100%; max-height: none; cursor: zoom-out; }
</style>
