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
    <!-- 响应内容视图（优先级最高）：新数据 = 网关已重组的 {"content",…} JSON 直读；
         旧数据 = 存的是逐帧 SSE 报文，这里兜底拼回 content/reasoning/tool_calls。 -->
    <template v-if="view">
      <div class="pv-meta">
        <span v-if="view.chunks" class="pv-chip mono">{{ view.chunks }} 帧流式</span>
        <span v-if="view.finish" class="pv-chip mono">finish={{ view.finish }}</span>
        <button v-if="sse" class="pv-btn" :class="{ on: showRaw }" @click="showRaw = !showRaw">
          {{ showRaw ? '看内容' : '看原始报文' }}
        </button>
      </div>
      <template v-if="!showRaw || !sse">
        <div v-if="view.skipped" class="dim mono" style="font-size:11px">{{ view.skipped }} 帧解析失败（原始报文可见）</div>
        <div v-if="view.reasoning" class="pv-msg">
          <span class="pv-role r-system">模型思考</span>
          <div class="md" v-html="md(view.reasoning)"></div>
        </div>
        <div v-if="view.content" class="pv-msg">
          <span class="pv-role r-assistant">模型回复</span>
          <div class="md" v-html="md(view.content)"></div>
        </div>
        <div v-for="(tc, i) in view.toolCalls" :key="i" class="pv-msg">
          <span class="pv-role r-developer">tool_call · {{ tc.name || '?' }}</span>
          <pre class="mono pv-raw">{{ tc.args }}</pre>
        </div>
        <div v-if="!view.content && !view.reasoning && !view.toolCalls.length" class="dim" style="font-size:12px">
          <template v-if="view.finish === 'length'">
            模型未产出正文（finish=length：思考/生成长度耗尽 max_tokens）——网关转发与上游均正常，不是故障。
          </template>
          <template v-else-if="view.finish === 'tool_calls'">
            工具调用轮（正文为空）——新口径此类行已不入库；旧行保留仅供对照。
          </template>
          <template v-else>
            模型无正文返回（finish={{ view.finish || '?' }}）{{ view.chunks ? ' · ' + view.chunks + ' 帧已正常转发' : '' }}。
          </template>
        </div>
      </template>
      <pre v-else class="mono pv-raw">{{ raw }}</pre>
    </template>
    <template v-else-if="parsed">
      <div v-if="meta.length" class="pv-meta">
        <span v-for="m in meta" :key="m.k" class="pv-chip mono">{{ m.k }}={{ m.v }}</span>
      </div>
      <div v-for="(msg, i) in messages" :key="i" class="pv-msg">
        <span class="pv-role" :class="'r-' + (msg.role || 'x')">{{ msg.role || '?' }}</span>
        <template v-if="Array.isArray(msg.content)">
          <template v-for="(p, j) in msg.content" :key="j">
            <div v-if="p && p.type === 'text'" class="md" v-html="md(p.text ?? p.content ?? '')"></div>
            <img v-else-if="p && p.type === 'image_url' && p.image_url && mediaUrl(p.image_url.url)"
                 class="pv-img" loading="lazy" :src="p.image_url.url"
                 alt="消息图片" @click="$event.target.classList.toggle('big')" />
            <span v-else class="pv-else mono">{{ (p && p.type) || 'part' }}{{ p && p.image_url && p.image_url.url ? ' · ' + p.image_url.url : '' }}</span>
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
    <!-- 其余非 JSON 保持原样；含 [image: … sha256:] 元数据行的纯文本
         （新口径 req）把元数据段渲染成压缩重编码图（原尺寸 JPG，库里无原图） -->
    <template v-else-if="textSegs">
      <template v-for="(s, i) in textSegs" :key="i">
        <span v-if="s.t === 'text'" class="mono" style="white-space:pre-wrap;word-break:break-all">{{ s.s }}</span>
        <div v-else class="pv-imgwrap">
          <span class="pv-else mono">{{ s.label }}</span>
          <img class="pv-img" loading="lazy" :src="'/api/gateway/images/' + s.sha"
               alt="审计图片（重编码压缩）" @click="$event.target.classList.toggle('big')"
               @error="$event.target.remove()" />
        </div>
      </template>
    </template>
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

// SSE 流式报文重组：`data: {...}` 逐帧累积出真实回复。只认 OpenAI 兼容 chunk 形态
// （chat.completion[.chunk] / message_stop 之类网关目前没有）；判不出 SSE 返回 null 走原样。
const sse = computed(() => {
  const s = props.raw
  if (parsed.value || !s || s.indexOf('data: ') < 0) return null
  let content = '', reasoning = '', finish = '', usage = '', skipped = 0, chunks = 0
  const tcs = []
  let maybe = false
  for (const line of s.split('\n')) {
    const t = line.trim()
    if (!t.startsWith('data:')) continue
    const body = t.slice(5).trim()
    if (body === '[DONE]') { maybe = true; continue }
    let d
    try { d = JSON.parse(body) } catch { skipped++; maybe = true; continue }
    if (!d || typeof d !== 'object' || !('object' in d)) { skipped++; continue }
    maybe = true
    chunks++
    if (d.usage) {
      const u = d.usage
      usage = [u.prompt_tokens, u.completion_tokens].filter((x) => x != null).join('+')
        || usage
    }
    const ch = Array.isArray(d.choices) ? d.choices[0] : null
    if (!ch) continue
    if (ch.finish_reason) finish = ch.finish_reason
    const dl = ch.delta || ch.message || {}
    if (typeof dl.content === 'string' && dl.content) content += dl.content
    // llama.cpp/Basalt 思考流字段：reasoning_content（个别 serve 层用 reasoning）
    const r = dl.reasoning_content || dl.reasoning
    if (typeof r === 'string' && r) reasoning += r
    if (Array.isArray(dl.tool_calls)) {
      for (const tc of dl.tool_calls) {
        if (!tc || typeof tc !== 'object') continue
        const idx = Number.isInteger(tc.index) ? tc.index : tcs.length
        let slot = tcs.find((x) => x.index === idx)
        if (!slot) { slot = { index: idx, name: '', args: '' }; tcs.push(slot) }
        if (tc.function && tc.function.name) slot.name = tc.function.name
        if (typeof tc.function?.arguments === 'string') slot.args += tc.function.arguments
      }
    }
  }
  if (!maybe || !chunks) return null
  return { content, reasoning, finish, usage, skipped, chunks,
           toolCalls: tcs.filter((x) => x.name || x.args) }
})
// 新写入口径：网关存的就是重组内容 JSON。直读，不再二次解析。
const jsonResp = computed(() => {
  const d = parsed.value
  if (!d || typeof d !== 'object' || Array.isArray(d) || Array.isArray(d.messages)) return null
  if (!('content' in d || 'reasoning' in d || 'tool_calls' in d || 'finish' in d || 'stream' in d)) return null
  return {
    content: typeof d.content === 'string' ? d.content : '',
    reasoning: typeof d.reasoning === 'string' ? d.reasoning : '',
    toolCalls: (Array.isArray(d.tool_calls) ? d.tool_calls : [])
      .map((t) => ({ name: (t && t.name) || '', args: (t && t.arguments) || '' }))
      .filter((t) => t.name || t.args),
    finish: d.finish != null ? String(d.finish) : '',
    chunks: Number.isInteger(d.chunks) ? d.chunks : 0,
    skipped: Number.isInteger(d.bad_frames) ? d.bad_frames : 0,
  }
})
const view = computed(() => sse.value || jsonResp.value)
const showRaw = ref(false)

const chars = computed(() => {
  if (view.value) return view.value.content.length + view.value.reasoning.length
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
  if (sse.value) return `流式响应 · ${size} 字（已重组）`
  if (jsonResp.value) return `模型响应 · ${size} 字`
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
// 网关 req 侧脱基：大 data:URI 已换成 [image: …] 元数据，只有真内联/外链才渲染 <img>
function mediaUrl(u) { return typeof u === 'string' && (u.startsWith('data:') || /^https?:/i.test(u)) }

// 新口径纯文本 req：[image: image/png 4.2MB sha256:xxxx] 段 → 取压缩重编码图渲染
const IMG_META_RE = /\[(image|audio|media): ([^\]]*?sha256:([0-9a-f]{16}))\]/g
const textSegs = computed(() => {
  if (view.value || parsed.value) return null
  const src = props.raw
  if (!src || src.length > 20000 || !src.includes('sha256:')) return null
  const segs = []
  let last = 0, hit = false
  IMG_META_RE.lastIndex = 0
  let m
  while ((m = IMG_META_RE.exec(src))) {
    hit = true
    if (m.index > last) segs.push({ t: 'text', s: src.slice(last, m.index) })
    segs.push({ t: 'img', label: '[' + m[2] + ']', sha: m[3] })
    last = m.index + m[0].length
  }
  if (!hit) return null
  if (last < src.length) segs.push({ t: 'text', s: src.slice(last) })
  return segs
})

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
.pv-btn.on { color: var(--cyan); border-color: var(--cyan); }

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
.pv-imgwrap { margin: 6px 0; }
</style>
