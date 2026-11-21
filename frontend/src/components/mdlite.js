// 轻量 Markdown → HTML 渲染器（无依赖）。
// 安全：所有文本先 esc，再只产出本文件白名单标签；链接做协议白名单（http/https/mailto/相对），
// javascript: 等一律剥成纯文本。v-html 注入安全的前提就是这条转义链，改这里必须保持。
const esc = (s) => String(s).replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;').replace(/"/g, '&quot;')

function inline(s) {
  // 先抠出行内码段，避免其中的 * [ 被后续标记语法吞掉
  const codes = []
  s = String(s).replace(/`([^`\n]+)`/g, (m, c) => { codes.push(c); return `\x00${codes.length - 1}\x00` })
  s = esc(s)
  s = s.replace(/\*\*([^*\n]+)\*\*/g, '<strong>$1</strong>')
  s = s.replace(/(^|[^*<])\*([^*\n]+)\*(?!\*)/g, '$1<em>$2</em>')
  s = s.replace(/\[([^\]\n]+)\]\(([^)\s]+)\)/g, (m, t, u) =>
    (/^(https?:|mailto:)/i.test(u) || u.startsWith('/'))
      ? `<a href="${u}" target="_blank" rel="noopener noreferrer">${t}</a>` : t)
  s = s.replace(/\x00(\d+)\x00/g, (m, i) => `<code class="md-ic">${esc(codes[+i])}</code>`)
  return s
}

const isMdName = (n) => /\.(md|markdown|mdown|mkd)$/i.test(String(n || ''))

function mdToHtml(src) {
  const lines = String(src).replace(/\r\n/g, '\n').split('\n')
  const out = []
  let i = 0
  const tableSep = (l) => /\|/.test(l) && /^\s*\|?[\s:|-]*-[\s:|-]*\|?\s*$/.test(l)
  while (i < lines.length) {
    const l = lines[i]
    if (!l.trim()) { i++; continue }
    if (/^```/.test(l)) {                       // 围栏代码块
      const buf = []; i++
      while (i < lines.length && !/^```/.test(lines[i])) { buf.push(lines[i]); i++ }
      i++
      out.push(`<pre class="md-blk">${esc(buf.join('\n'))}</pre>`)
      continue
    }
    const h = l.match(/^(#{1,6})\s+(.*)$/)
    if (h) { out.push(`<div class="md-h md-h${h[1].length}">${inline(h[2])}</div>`); i++; continue }
    if (/^\s*([-*_])\s*(?:\1\s*){2,}$/.test(l)) { out.push('<hr>'); i++; continue }
    if (/^\s*>/.test(l)) {                      // 引用块
      const buf = []
      while (i < lines.length && /^\s*>/.test(lines[i])) { buf.push(lines[i].replace(/^\s*>\s?/, '')); i++ }
      out.push(`<blockquote>${buf.map(inline).join('<br>')}</blockquote>`)
      continue
    }
    if (/^\s*\|.*\|\s*$/.test(l) && i + 1 < lines.length && tableSep(lines[i + 1])) {   // 表格
      const cells = (r) => r.trim().replace(/^\|/, '').replace(/\|\s*$/, '').split('|').map((c) => inline(c.trim()))
      const head = cells(l); i += 2
      const rows = []
      while (i < lines.length && lines[i].includes('|') && lines[i].trim()) { rows.push(cells(lines[i])); i++ }
      out.push(`<table class="md-tbl"><thead><tr>${head.map((c) => `<th>${c}</th>`).join('')}</tr></thead>` +
        `<tbody>${rows.map((r) => `<tr>${r.map((c) => `<td>${c}</td>`).join('')}</tr>`).join('')}</tbody></table>`)
      continue
    }
    const li = l.match(/^\s*([-*+]|\d+[.)])\s+(.*)$/)
    if (li) {                                   // 列表
      const tag = /\d/.test(li[1]) ? 'ol' : 'ul'
      const items = []
      while (i < lines.length) {
        const m2 = lines[i].match(/^\s*([-*+]|\d+[.)])\s+(.*)$/)
        if (!m2) break
        items.push(`<li>${inline(m2[2])}</li>`); i++
      }
      out.push(`<${tag}>${items.join('')}</${tag}>`)
      continue
    }
    const pbuf = []                             // 段落
    while (i < lines.length && lines[i].trim() &&
      !/^(#{1,6}\s|```|\s*>|\s*[-*+]\s|\s*\d+[.)]\s|\s*\|)/.test(lines[i])) { pbuf.push(lines[i]); i++ }
    if (!pbuf.length) { out.push(`<p>${inline(l)}</p>`); i++; continue }  // 以 | 开头等非表格却不被任何分支认领的行：按普通行消耗，防空转死循环（2026-11-21 gcc 日志实测）
    out.push(`<p>${pbuf.map(inline).join('<br>')}</p>`)
  }
  return out.join('')
}

export { mdToHtml, isMdName }
