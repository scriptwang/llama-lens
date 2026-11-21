<script setup>
/**
 * 文件管理面板（SFTP，主机级）：终端 Tab 右侧栏与「文件」Tab 共用同一组件。
 *
 * 设计约束：
 * - 全部走既有 /api/hosts/{dbId}/files* 接口，下载/打包用直链（浏览器原生流式写盘，不吃内存）。
 * - 排序/过滤在客户端做：后端一次返回整个目录，数据已在内存，不再加接口。
 * - 目录大小按需 du（点【计算大小】或属性框），结果缓存，绝不自动扫盘。
 * - 破坏性操作（删除/重命名移动/改权限）全部二次确认，重命名不覆盖已存在目标。
 */
import { computed, nextTick, onBeforeUnmount, onMounted, reactive, ref, watch } from 'vue'
import { ElMessage } from 'element-plus/es/components/message/index.mjs'
import { ElMessageBox } from 'element-plus/es/components/message-box/index.mjs'
import { Search, Star, Folder, Document, Close, Link, Fold, Expand } from '@element-plus/icons-vue'
import http from '../api/client'
import { mdToHtml, isMdName } from './mdlite.js'

const props = defineProps({
  dbId: { type: [String, Number], default: '' },
  active: { type: Boolean, default: true },
  // 窄侧栏默认紧凑行；整页「文件」Tab 传 wide → 默认详细表（含权限/属主）
  wide: { type: Boolean, default: false },
})

const fpPath = ref('/')
const fpCols = ref([])          // 列视图（Finder Columns）：每层一列 { path, entries, loading, err, sel }
let colsSeq = 0                 // 列加载代号：旧响应不许污染重建后的列
const fpActiveCol = ref(0)
const FP_COL_MAX = 500          // 单列渲染上限，超出提示用过滤，不堆几千行 DOM
const fpSideEntry = ref(null)   // 预览窗选中项 { entry, base }
const fpSideText = ref(null)
const fpMdView = ref(true)   // markdown 预览：true=渲染 false=源码（prefs 记忆）
const fpSideStat = ref(null)   // { busy, url, data }：预览窗属性行的数据源    // 文本预览状态 { busy, url, text, truncated, error }
const fpUploading = ref(0)
const fpUploadName = ref('')
const fpUploadProgress = ref(0)
const fpUploadPos = ref('')
const fileInput = ref(null)
const uploadTarget = ref('')     // 【上传到此目录】可指向非当前目录
const fpQuery = ref('')
const fpShowHidden = ref(false)

// 排序 / 显示偏好：按浏览器记忆（个人视图设置，不入库）
import DuTreemap from './DuTreemap.vue'
import CurveEditor from './CurveEditor.vue'
import { prefGet as lsGet, prefSet as lsSet, loadPrefs as prefsBoot } from '../prefs'
const PREF_KEY = 'llamalens.fpPrefs'
const fpSort = ref({ key: 'name', dir: 1 })
const fpDirFirst = ref(true)
const fpSideOn = ref(props.wide)   // 预览窗：整页 Tab 默认开，窄侧栏默认关
const FP_SIDE_MIN = 220
const sideMax = () => Math.max(FP_SIDE_MIN + 160, window.innerWidth - 460)   // 上限随屏：只给列区留 460px 底（2026-11-20 用户：640 拉不宽）
const fpSideW = ref(300)           // 预览窗宽度：拖分隔条可调，按浏览器记忆
const duCache = reactive({})     // path -> size(bytes)，本次会话内缓存

const FAVS_KEY = 'llama_favs'   // 旧版 localStorage 键：只做一次性迁移源

function loadPrefs() {
  try {
    const p = JSON.parse(lsGet(PREF_KEY, '{}') || '{}')
    if (p.sort && p.sort.key) fpSort.value = p.sort
    if (typeof p.dirFirst === 'boolean') fpDirFirst.value = p.dirFirst
    if (typeof p.showHidden === 'boolean') fpShowHidden.value = p.showHidden
    if (typeof p.sideOn === 'boolean') fpSideOn.value = p.sideOn
    if (typeof p.sideW === 'number') fpSideW.value = Math.min(sideMax(), Math.max(FP_SIDE_MIN, p.sideW))
    if (typeof p.sbOn === 'boolean') fpSbOn.value = p.sbOn
    if (typeof p.mdView === 'boolean') fpMdView.value = p.mdView
    if (typeof p.drawerH === 'number') fpDrawerH.value = Math.min(560, Math.max(120, p.drawerH))
    if (typeof p.lbWrap === 'boolean') lbWrap.value = p.lbWrap
    if (p.tocOn === false) tocOn.value = false
  } catch { /* 用默认 */ }
}
function savePrefs() {
  lsSet(PREF_KEY, JSON.stringify({
    sort: fpSort.value, dirFirst: fpDirFirst.value,
    showHidden: fpShowHidden.value, sideOn: fpSideOn.value, sideW: fpSideW.value, sbOn: fpSbOn.value,
    mdView: fpMdView.value, drawerH: fpDrawerH.value, lbWrap: lbWrap.value, tocOn: tocOn.value,
  }))
}
watch(fpMdView, savePrefs)
prefsBoot().then(() => loadPrefs())

// ---------------- 列表 ----------------
function colShown(col, applyQuery) {
  if (!col) return []
  const q = applyQuery ? fpQuery.value.trim().toLowerCase() : ''
  let list = col.entries
  if (!fpShowHidden.value) list = list.filter((e) => !e.name.startsWith('.'))
  if (q) list = list.filter((e) => e.name.toLowerCase().includes(q))
  const { key, dir } = fpSort.value
  const cmp = (a, b) => {
    if (fpDirFirst.value && a.is_dir !== b.is_dir) return a.is_dir ? -1 : 1
    if (key === 'size') return ((a.size || 0) - (b.size || 0)) * dir
    if (key === 'mtime') return ((a.mtime || 0) - (b.mtime || 0)) * dir
    return a.name.localeCompare(b.name, 'zh-CN', { numeric: true }) * dir
  }
  return [...list].sort(cmp)
}
const lastCol = computed(() => fpCols.value[fpCols.value.length - 1] || null)
const fpShownLast = computed(() => colShown(lastCol.value, true))

// 状态栏汇总：文件合计（目录要 du，不自动扫，所以单列提示）
const fpSummary = computed(() => {
  const all = fpShownLast.value
  const base = lastCol.value ? lastCol.value.path : '/'
  const dirs = all.filter((e) => e.is_dir).length
  const files = all.filter((e) => !e.is_dir)
  const cached = all.filter((e) => e.is_dir && duCache[fpJoin(base, e.name)] != null)
  const duBytes = cached.reduce((s, e) => s + duCache[fpJoin(base, e.name)], 0)
  return {
    total: all.length, dirs, fileCount: files.length,
    fileBytes: files.reduce((s, e) => s + (e.size || 0), 0),
    duCount: cached.length, duBytes,
  }
})

function fpJoin(base, name) {
  return base === '/' ? `/${name}` : `${base}/${name}`
}

async function loadColInto(col) {
  if (!col || !props.dbId) return
  const seq = ++colsSeq
  col._seq = seq
  col.loading = true
  col.err = ''
  try {
    const data = await http.get(`/hosts/${props.dbId}/files`, { params: { path: col.path } })
    if (col._seq !== seq) return                    // 列已被重建，旧响应作废
    col.entries = data.entries || []
    if (col.sel) col.sel = col.entries.find((e) => e.name === col.sel.name) || null
    if (flatJump && fpCols.value[fpCols.value.length - 1] === col) {
      // 索引必须在 colShown 结果上算——渲染 slice 的是它（zh-CN locale 排序+隐藏过滤），
      // col.entries 是后端 Python 排序，两个顺序不同源会把渲染窗锚错（2026-11-19 实测踩中）
      const shown = colShown(col, true)
      const idx = shown.findIndex((x) => x.name === flatJump.name)
      if (idx >= 0) {
        col.sel = shown[idx]
        col.win = idx >= FP_COL_MAX ? Math.max(0, idx - FP_COL_MAX + 120) : 0
        fpShowSide(shown[idx], col.path)
        // 高亮行可能在渲染窗深处：滚到当前列中部，让用户一眼看到文件在哪
        nextTick(() => document.querySelector('.fp-col.cur .fp-row.sel')?.scrollIntoView({ block: 'center' }))
      } else {
        const e = col.entries.find((x) => x.name === flatJump.name)  // 被过滤挡住的：状态选中，不强挪窗
        if (e) { col.sel = e; fpShowSide(e, col.path) }
      }
      flatJump = null
    }
  } catch {
    if (col._seq === seq) col.err = '读取失败（不存在或无权限）'
  } finally {
    if (col._seq === seq) col.loading = false
  }
}
// 列视图重建：路径链每层一列并行拉取；链上条目预高亮（Finder 进入路径的样子）
function fpColsScrollEnd() {
  // 列树基本功：开新列＝右端顶进视野（Finder 语义）。列区超宽后不自动滚，新列就
  // 被推出屏幕外（2026-11-20 用户实报：「点了不会顶出来，不要让我去下面移动」）。
  nextTick(() => { const el = listEl.value; if (el) el.scrollTo({ left: el.scrollWidth, behavior: 'smooth' }) })
}
function fpGoCols(path) {
  if (!props.dbId) return
  const p = path || '/'
  const segs = p.split('/').filter(Boolean)
  const cols = []
  for (let i = 0; i <= segs.length; i++) {
    cols.push({ path: i === 0 ? '/' : '/' + segs.slice(0, i).join('/'), entries: [], loading: true, err: '', sel: null })
  }
  for (let i = 0; i < segs.length; i++) cols[i].sel = { name: segs[i], is_dir: true }
  flatJump = null
  fpCols.value = cols
  fpPath.value = p
  fpActiveCol.value = cols.length - 1
  fpSideEntry.value = null
  // 必须走 fpCols.value 里的 proxy 元素：给局部裸对象写属性不触发重渲染（与文本预览同款坑）
  fpCols.value.forEach((c) => { loadColInto(c) })
  fpColsScrollEnd()
}
function fpReloadLast() { loadColInto(lastCol.value) }

// ---------------- 穿透文件夹（flatten）----------------
// 当前目录连子目录全部文件拉平一张表，默认最新在前——「看看当前目录下最新的文件是什么」一问到底。
const fpDuOn = ref(false)
function fpDuNav(p) {
  // du 视图钻取→文件列表同步（同值跳过防回环）
  if (p && p !== fpPath.value) { fpPath.value = p; fpGo(p) }
}
function duPreview(f) {
  // du 视图点文件：打开右侧属性/预览窗（列树不动）
  const dir = f.path.replace(/\/[^/]*$/, '/') || '/'
  fpSideEntry.value = null
  fpShowSide({ name: f.name, is_dir: false, size: f.kb * 1024 }, dir)
}
const fpFlat = ref(false)
const fpFlatData = ref({ path: '', items: [], limit: 400 })
const fpFlatBusy = ref(false)
const fpFlatErr = ref('')
const fpFlatSort = ref('time')   // time | size | rel
const fpFlatAsc = ref(false)     // 默认时间降序＝最新在前
const fpFlatSel = ref('')        // rel 即选中键
let flatSeq = 0
let flatJump = null              // 双击跳转后待选中的文件
function fpToggleFlat() {
  fpFlat.value = !fpFlat.value
  if (fpFlat.value) fpLoadFlat()
  else { fpFlatData.value = { path: '', items: [], limit: 400 }; fpFlatSel.value = ''; fpSearch.value = null; flatJump = null; fpColsScrollEnd() }
}
async function fpLoadFlat() {
  if (!props.dbId) return
  const seq = ++flatSeq
  fpFlatBusy.value = true
  fpFlatErr.value = ''
  try {
    const data = await http.get(`/hosts/${props.dbId}/files/flatten`, { params: { path: fpPath.value }, timeout: 30000 })
    if (seq !== flatSeq || !fpFlat.value) return   // 期间切了路径/关了模式，旧响应作废
    fpFlatData.value = { path: data.path || fpPath.value, items: data.items || [], limit: data.limit || 400 }
  } catch { if (seq === flatSeq) fpFlatErr.value = '穿透读取失败（目录不可读或耗时过长）' }
  finally { if (seq === flatSeq) fpFlatBusy.value = false }
}
const fpFlatSorted = computed(() => {
  const it = fpFlatData.value.items.slice()
  const dir = fpFlatAsc.value ? 1 : -1
  if (fpFlatSort.value === 'size') it.sort((a, b) => (a.size - b.size) * dir)
  else if (fpFlatSort.value === 'rel') it.sort((a, b) => a.rel.localeCompare(b.rel) * dir)
  else it.sort((a, b) => (a.mtime - b.mtime) * dir)
  return it
})
function fpFlatSortBy(k) {
  if (fpFlatSort.value === k) fpFlatAsc.value = !fpFlatAsc.value
  else { fpFlatSort.value = k; fpFlatAsc.value = (k === 'rel') }  // 大小/时间首点降序（大/新在前），名称首点升序
}
function dirOf(rel) { const i = rel.lastIndexOf('/'); return i < 0 ? '' : rel.slice(0, i) + '/' }
// flat/搜索行的绝对定位：dirOf(fpFlatData.path) 会丢 base 最后一段（历史 bug，嵌套文件 hover 路径与缩略图都错过）
function fpFlatBase(r) { const root = r.top || fpFlatData.value.path; const d = dirOf(r.rel); return d ? fpJoin(root, d.slice(0, -1)) : root }
function fpFlatFull(r) { const b = fpFlatBase(r); return (b === '/' ? '' : b) + '/' + baseOf(r.rel) }
const fpSearch = ref(null) // { q, root, t, partial } —— 非 null＝flat 表处于搜索结果态
async function fpRunSearch(root, t) {
  const q = (fpQuery.value || '').trim()
  if (!q) { ElMessage({ message: '先在过滤框输入文件名', type: 'warning' }); return }
  if (!props.dbId) return
  const T = t || 8
  fpFlat.value = true
  fpSearch.value = { q, root, t: T, partial: false }
  const seq = ++flatSeq
  fpFlatBusy.value = true; fpFlatErr.value = ''
  fpFlatData.value = { path: root, items: [], limit: 300 }
  try {
    const data = await http.get(`/hosts/${props.dbId}/files/search`, { params: { q, root, timeout_s: T }, timeout: (T + 16) * 1000 })
    if (seq !== flatSeq || !fpFlat.value) return
    fpFlatData.value = { path: data.path || root, items: data.items || [], limit: data.limit || 300 }
    fpSearch.value.partial = !!data.partial
  } catch { if (seq === flatSeq) fpFlatErr.value = '搜索失败（目录不可读或耗时过长）' }
  finally { if (seq === flatSeq) fpFlatBusy.value = false }
}
function baseOf(rel) { const i = rel.lastIndexOf('/'); return i < 0 ? rel : rel.slice(i + 1) }
const tShort = (t) => (t || '').replace(/^\d{4}-/, '').replace(/(\d\d:\d\d):\d\d(\s*[+-]\d{4})?/, '$1')   // 预览窗双栏：时间去年份去秒（06-08 19:36），完整串进 hover
function fpMarkGo(p, m) {
  // 收藏条目点击：文件（dir=0）必须进它【所在】目录并用 flatJump 选中它——
  // 直接把文件路径喂给 fpGoCols 会把最后一段当目录去列，后端回「目录不存在或不可读」
  // （2026-11-20 用户实报：点侧栏收藏的 json 弹红横幅）。目录照旧直进。
  if (m && m.dir === 0) { fpGoCols(p.slice(0, p.lastIndexOf('/')) || '/'); flatJump = { name: baseOf(p) } }
  else fpGoCols(p)
}
function fpFlatPick(row) {
  fpFlatSel.value = row.rel
  fpShowSide({ name: baseOf(row.rel), is_dir: false, size: row.size, mtime: row.mtime, mode: row.mode }, fpFlatBase(row))
}
function fpFlatOpen(row) {
  // 双击＝退出拉平、跳到该文件所在列并选中预览——从「哪个最新」无缝接回「它在哪」
  const base = fpFlatBase(row)
  fpFlat.value = false
  fpGoCols(base)
  flatJump = { name: baseOf(row.rel) }
}
watch([() => props.dbId, () => props.active], ([id, act]) => {
  if (id && act) fpGoCols(fpPath.value)
}, { immediate: true })
// 收藏是按主机存的：换主机必须重读，否则 A 主机的收藏会显示在 B 主机上。
// 注意：watch 必须注册在 fpMarks/loadMarks 定义之后——immediate 会同步调用，
// 放前面踩 TDZ「Cannot access 'fpMarks' before initialization」（2026-11-20 实测，:8000/:5173 同时炸）。

function clearOtherFileSel(keepIdx) {
  // 预览窗只装一个文件：其他列的「文件」选中必须清掉——否则两列青条打架，
  // 用户按最新点的那行看预览却对不上号（2026-11-19 用户实报红框）。路径上的目录选中保留（Finder 链高亮）。
  fpCols.value.forEach((c, i) => { if (i !== keepIdx && c.sel && !c.sel.is_dir) c.sel = null })
}
function expandCol(ci, e) {
  const col = fpCols.value[ci]
  if (!col) return
  const path = fpJoin(col.path, e.name)
  fpCols.value = fpCols.value.slice(0, ci + 1)
  fpColsScrollEnd()
  const next = { path, entries: [], loading: true, err: '', sel: null }
  fpCols.value.push(next)
  fpPath.value = path
  fpActiveCol.value = ci + 1
  loadColInto(fpCols.value[fpCols.value.length - 1])   // 同上：取 push 后的 proxy
}
// 单击 = 选中（Finder 语义）：目录向右开一列；文件进右栏就地预览（不再弹窗）
function fpPick(ci, e) {
  const col = fpCols.value[ci]
  if (!col) return
  col.sel = e
  fpActiveCol.value = ci
  if (e.is_dir) { expandCol(ci, e); fpShowSide(e, col.path) }   // 目录进预览窗：模板早就备了目录头部/打包按钮，此前无人填
  else if (isLinkOf(e)) fpPickLink(ci, e)
  else { fpPath.value = col.path; clearOtherFileSel(ci); fpShowSide(e, col.path) }
}
function fpActivate(ci, e) {   // 双击 / Enter：目录进、媒体全屏预览、其余下载
  const base = fpCols.value[ci] ? fpCols.value[ci].path : fpPath.value
  if (e.is_dir) return expandCol(ci, e)
  if (isLinkOf(e)) return fpPickLink(ci, e)
  if (mediaKind(e)) fpPreviewOf(e, base)
  else fpDownload(e, base)
}
async function fpPickLink(ci, e) {
  // 符号链接跟随：stat -L 查目标——目录链接开列；媒体链接预览；其余进预览窗（不自动下载）；断链退属性
  const col = fpCols.value[ci]
  const base = col ? col.path : fpPath.value
  const path = fpJoin(base, e.name)
  let info = null
  try { info = await http.get(`/hosts/${props.dbId}/files/stat`, { params: { path, follow: 1 } }) } catch { /* 断链等 */ }
  if (info && info.is_dir) return expandCol(ci, e)
  if (info && info.type && info.type !== 'symbolic link' && info.type !== 'directory') { clearOtherFileSel(ci); return fpShowSide(e, base) }
  fpProps(e, base)
}
function fpUp() {
  if (fpPath.value === '/') return
  const i = fpPath.value.lastIndexOf('/')
  fpGoCols(i <= 0 ? '/' : fpPath.value.slice(0, i))
}
function fpCdRoot() { fpGoCols('/') }
function fpCrumb() {
  const segs = fpPath.value.split('/').filter(Boolean)
  return segs.map((s, i) => ({ name: s, path: '/' + segs.slice(0, i + 1).join('/') }))
}
function fpGo(path) { fpGoCols(path) }

// ---------------- 排序 ----------------
function fpSetSort(key) {
  if (fpSort.value.key === key) fpSort.value = { key, dir: -fpSort.value.dir }
  else fpSort.value = { key, dir: 1 }
  savePrefs()
}
function fpToggleDirFirst() { fpDirFirst.value = !fpDirFirst.value; savePrefs() }
function fpToggleHidden() { fpShowHidden.value = !fpShowHidden.value; savePrefs() }

// ---------------- 标记体系（Finder 式：颜色标签+★收藏，存库共享）----------------
const TAG_COLORS = { red: '#ff3b30', orange: '#ff9500', yellow: '#ffcc00', green: '#28cd41', blue: '#007aff', purple: '#af52de', gray: '#8e8e93' }
const TAG_ORDER = ['red', 'orange', 'yellow', 'green', 'blue', 'purple', 'gray']
const TAG_LABEL = { red: '红色', orange: '橙色', yellow: '黄色', green: '绿色', blue: '蓝色', purple: '紫色', gray: '灰色' }
const fpMarks = ref({})            // path -> {color, starred, note}
const fpTagFilter = ref('')
const fpTagQ = ref('')
const fpDrawerH = ref(240)   // 标签抽屉高度（prefs 记忆）
let drawerDrag = null
function drawerDragStart(ev) {
  drawerDrag = { y: ev.clientY, h: fpDrawerH.value }
  const move = (e) => { fpDrawerH.value = Math.min(560, Math.max(120, drawerDrag.h + (drawerDrag.y - e.clientY))) }
  const end = () => { window.removeEventListener('mousemove', move); window.removeEventListener('mouseup', end)
    document.body.style.userSelect = ''; savePrefs() }
  window.addEventListener('mousemove', move); window.addEventListener('mouseup', end)
  document.body.style.userSelect = 'none'; ev.preventDefault()
} 
watch(fpTagFilter, () => { fpTagQ.value = '' })        // '' | 'star' | 颜色名：非空时列区换成标记浏览表
async function loadMarks() {
  if (!props.dbId) { fpMarks.value = {}; return }
  try {
    const d = await http.get(`/hosts/${props.dbId}/marks`)
    fpMarks.value = d.marks || {}
    migrateFavs()
  } catch { fpMarks.value = {} }
}
function migrateFavs() {
  // 旧版收藏在 localStorage：首次连上且库里没标记时整体迁成 ★，迁完删旧键
  try {
    const all = JSON.parse(localStorage.getItem('llama_favs') || '{}')
    const arr = Array.isArray(all[props.dbId]) ? all[props.dbId] : []
    if (!arr.length) {
      // 本主机无旧藏：清掉该键位；整包空了就删整个死键
      delete all[props.dbId]
      if (!Object.keys(all).length) localStorage.removeItem('llama_favs')
      else localStorage.setItem('llama_favs', JSON.stringify(all))
      return
    }
    if (Object.keys(fpMarks.value).length) return   // 库里已有标记：不重复合入
    arr.forEach((p) => markPut(p, { starred: 1, dir: 1 }))
    delete all[props.dbId]
    localStorage.setItem('llama_favs', JSON.stringify(all))
    ElMessage.success(`已把本机旧收藏 ${arr.length} 条迁入服务器`)
  } catch { /* 迁移失败不碍事 */ }
}
watch(() => props.dbId, () => { loadMarks() }, { immediate: true })
function markOf(path) { return fpMarks.value[path] }
function markPut(path, patch) {
  const cur = fpMarks.value[path] || { color: '', starred: 0, note: '', dir: -1 }
  const next = { color: cur.color, starred: cur.starred, note: cur.note, dir: cur.dir, ...patch }
  // 乐观更新：UI 立即变色；失败下轮主机切换重载自愈
  if (next.color || next.starred || next.note) fpMarks.value[path] = next
  else delete fpMarks.value[path]
  http.put(`/hosts/${props.dbId}/marks`, { path, color: next.color, starred: next.starred, note: next.note, dir: next.dir }).catch(() => {})
}
function markToggleStar(path, dir) {
  const cur = markOf(path)
  markPut(path, { starred: cur && cur.starred ? 0 : 1, ...(dir == null ? {} : { dir: dir ? 1 : 0 }) })
}
function markSetTag(path, color, dir) {
  // 点当前色＝去掉（Finder 勾选语义）
  const cur = markOf(path)
  markPut(path, { color: cur && cur.color === color ? '' : color, ...(dir == null ? {} : { dir: dir ? 1 : 0 }) })
}
const fpMarkedStar = computed(() => Object.entries(fpMarks.value).filter(([, m]) => m.starred).sort((a, b) => a[0].localeCompare(b[0])))
// 左侧栏（Finder 式常驻）：收藏按所在目录分组 + 即时搜索；数据多了也能一眼定位
const fpSbOn = ref(true)
const fpSbQ = ref('')
const fpSbHits = computed(() => {
  const q = fpSbQ.value.trim().toLowerCase()
  if (!q) return []
  return Object.entries(fpMarks.value).filter(([p]) => p.toLowerCase().includes(q)).slice(0, 200)
})
const fpMarkedByColor = computed(() => {
  const g = {}
  for (const [p, m] of Object.entries(fpMarks.value)) if (m.color) (g[m.color] = g[m.color] || []).push(p)
  return g
})
const fpTagUsed = computed(() => TAG_ORDER.filter((c) => (fpMarkedByColor.value[c] || []).length > 0))
const fpTagRows = computed(() => {   // 标签筛选浏览表的数据
  const f = fpTagFilter.value
  if (!f) return []
  const rows = []
  for (const [p, m] of Object.entries(fpMarks.value)) {
    if (f === 'star' ? m.starred : m.color === f) {
      const i = p.lastIndexOf('/')
      rows.push({ path: p, dir: i <= 0 ? '/' : p.slice(0, i), name: p.slice(i + 1), color: m.color, starred: m.starred, note: m.note })
    }
  }
  const q = fpTagQ.value.trim().toLowerCase()
  return (q ? rows.filter((r) => r.path.toLowerCase().includes(q)) : rows).sort((a, b) => a.path.localeCompare(b.path))
})
function fpTagGoPath(p) {
  const m = markOf(p)
  const i = p.lastIndexOf('/')
  const row = { path: p, dir: i <= 0 ? '/' : p.slice(0, i), name: p.slice(i + 1) }
  const isDir = m && m.dir >= 0 ? m.dir === 1 : !row.name.includes('.')
  if (isDir) fpGoCols(p)
  else { fpGoCols(row.dir); flatJump = { name: row.name } }
}
function fpTagGo(row) {
  // 标签浏览是底部抽屉：列树照常。点行＝把列树定位到该条所在处（目录进目录，文件进父列
  // 并选中），抽屉不关，方便连着跳。关抽屉走 Esc / ✕ / 双击把手。
  const m = markOf(row.path)
  const isDir = m && m.dir >= 0 ? m.dir === 1 : !row.name.includes('.')
  if (isDir) { fpGoCols(row.path) } else { fpGoCols(row.dir); flatJump = { name: row.name } }
}
const fpTagFilterLabel = computed(() => {
  const f = fpTagFilter.value
  if (!f) return ''
  return f === 'star' ? '★ 收藏' : `${TAG_LABEL[f]}标签`
})

// ---------------- 上传 ----------------
function pickFiles(target) {
  uploadTarget.value = target || fpPath.value || '/'
  fileInput.value?.click()
}
async function onFilesPicked(ev) {
  const files = [...(ev.target.files || [])]
  ev.target.value = ''
  const target = uploadTarget.value || fpPath.value || '/'
  if (!files.length) return
  let okCount = 0
  for (let i = 0; i < files.length; i++) {
    const f = files[i]
    fpUploading.value++
    fpUploadName.value = f.name
    fpUploadPos.value = files.length > 1 ? `${i + 1}/${files.length}` : ''
    fpUploadProgress.value = 0
    try {
      const fd = new FormData()
      fd.append('path', target)
      fd.append('file', f)
      // timeout:0 —— 大文件上传可能超过默认 120s，不能中途掐断
      await http.post(`/hosts/${props.dbId}/files/upload`, fd, {
        timeout: 0,
        onUploadProgress: (e) => {
          if (e.total) fpUploadProgress.value = Math.min(100, Math.round((e.loaded / e.total) * 100))
        },
      })
      fpUploadProgress.value = 100
      okCount++
    } catch { /* client 已提示 */ }
    finally { fpUploading.value-- }
  }
  if (okCount === files.length) ElMessage.success(`已上传 ${okCount} 个文件到 ${target}`)
  else if (okCount > 0) ElMessage.warning(`成功 ${okCount}/${files.length} 个文件，其余失败`)
  if (okCount > 0 && lastCol.value && target === lastCol.value.path) loadColInto(lastCol.value)
}

// ---------------- 新建目录 ----------------
async function fpMkdir() {
  let name
  try {
    const { value } = await ElMessageBox.prompt(`在 ${fpPath.value} 下新建目录`, '新建目录', {
      confirmButtonText: '创建', cancelButtonText: '取消',
      inputValidator: (v) => (!v || !v.trim() ? '请输入目录名' : true),
    })
    name = value.trim()
  } catch { return }
  try {
    await http.post(`/hosts/${props.dbId}/files/mkdir`, { path: fpJoin(fpPath.value, name) })
    fpReloadLast()
  } catch { /* client 已提示 */ }
}

// ---------------- 下载 / 打包 ----------------
function fpDownload(e, base) {
  // 直链 + token：浏览器原生下载管理器流式写盘（大文件不占内存、不阻塞页面）
  const p = fpJoin(base || fpPath.value, e.name)
  const a = document.createElement('a')
  a.href = `/api/hosts/${props.dbId}/files/download?path=${encodeURIComponent(p)}`
  a.download = e.name
  document.body.appendChild(a)
  a.click()
  a.remove()
}

// ---------------- 媒体预览（2026-11-19 用户点单）：媒体文件单击开预览，
// ←/→ 在当前目录媒体间切换，Esc 关；超大文件不自动加载只给下载 ----------------
const MEDIA_KIND = { png: 'image', jpg: 'image', jpeg: 'image', gif: 'image', webp: 'image', bmp: 'image',
  avif: 'image', svg: 'image', ico: 'image',
  mp4: 'video', webm: 'video', mov: 'video', mkv: 'video',
  mp3: 'audio', wav: 'audio', flac: 'audio', ogg: 'audio', m4a: 'audio', opus: 'audio',
  txt: 'text', md: 'text', log: 'text', json: 'text', yaml: 'text', yml: 'text', toml: 'text',
  ini: 'text', conf: 'text', env: 'text', csv: 'text', tsv: 'text',
  py: 'text', sh: 'text', bash: 'text', js: 'text', ts: 'text', css: 'text', vue: 'text',
  html: 'text', xml: 'text', sql: 'text', c: 'text', h: 'text', cpp: 'text', go: 'text', rs: 'text' }
const MEDIA_MAX = { image: 60 * 1024 * 1024, video: 400 * 1024 * 1024, audio: 400 * 1024 * 1024,
  text: 2 * 1024 * 1024 }
const TEXT_INLINE = 200000 // 正文超过 200KB 截断显示，全文走下载
function mediaKind(e) {
  if (!e || e.is_dir) return null // 链接名也按扩展名分媒体：下载/预览路由都跟随链接
  const i = e.name.lastIndexOf('.')
  return i < 0 ? null : (MEDIA_KIND[e.name.slice(i + 1).toLowerCase()] || null)
}
// 列/穿透视图行内缩略图：服务端能力集（PIL 图 + ffmpeg 视频帧）；svg/音频走图标
const THUMB_KIND = { jpg: 'i', jpeg: 'i', png: 'i', gif: 'i', bmp: 'i', webp: 'i', tiff: 'i', ico: 'i', mp4: 'v', webm: 'v', mov: 'v', mkv: 'v' }
const _THUMB_FAIL_I = "data:image/svg+xml," + encodeURIComponent('<svg xmlns="http://www.w3.org/2000/svg" width="30" height="30"><rect width="30" height="30" rx="3" fill="#161a24"/></svg>')
const _THUMB_FAIL_V = "data:image/svg+xml," + encodeURIComponent('<svg xmlns="http://www.w3.org/2000/svg" width="30" height="30"><rect width="30" height="30" rx="3" fill="#161a24"/><path d="M12 9l9 6-9 6z" fill="#39414f"/></svg>')
function thumbKindOf(name) { const i = (name || '').lastIndexOf('.'); return i > 0 ? (THUMB_KIND[name.slice(i + 1).toLowerCase()] || '') : '' }
function thumbFail(e) { return thumbKindOf(e.name) === 'v' ? _THUMB_FAIL_V : _THUMB_FAIL_I }
function thumbUrlRaw(name, base, mtime) {
  return `/api/hosts/${props.dbId}/files/thumb?path=${encodeURIComponent(fpJoin(base, name))}&v=${mtime || 0}`
}
const fpPreview = ref(null) // { kind, entry, url, tooBig, colPath }
// 灯箱按类型操作态：文本换行(prefs) / 播放倍速 / 图片缩放平移
const lbWrap = ref(true)
const lbRate = ref(1)
const lbFit = ref(true)
const lbZoom = ref(1)
const lbPan = ref({ x: 0, y: 0 })
let lbBgDown = false
watch(lbWrap, savePrefs)   // 必须跟在声明后：早于 const 就 TDZ（31批同款坑）
const tocOn = ref(true)          // md 目录显隐（prefs 持久）
watch(tocOn, savePrefs)
const fpLbText = ref(null)  // { busy, text, truncated, error } —— 仅文本类
const fpMediaList = computed(() => {
  // ←/→ 的媒体序列 = 预览所在那一列的媒体（不是「最后一列」：从旧列放大也能切）
  const p = fpPreview.value && fpPreview.value.colPath
  const col = p ? fpCols.value.find((c) => c.path === p) : null
  return col ? col.entries.filter((x) => mediaKind(x)) : []
})
const fpLbPos = computed(() => {
  if (!fpPreview.value) return ''
  const i = fpMediaList.value.findIndex((x) => x.name === fpPreview.value.entry.name)
  return i >= 0 ? (i + 1) + ' / ' + fpMediaList.value.length : ''
})
function mediaUrl(e, base) {
  return '/api/hosts/' + props.dbId + '/files/download?path=' + encodeURIComponent(fpJoin(base, e.name))
}
function fpPreviewOf(e, base) {
  const kind = mediaKind(e)
  if (!kind) return
  base = base || fpPath.value
  const url = mediaUrl(e, base)
  fpPreview.value = { kind, entry: e, url, tooBig: (e.size || 0) > MEDIA_MAX[kind], colPath: base }
  lbResetView()   // 翻页后缩放/平移归零，倍速保留（连续看片意图明确）
  if (lbEdit.value || lbOut.value) { lbEdit.value = false; lbEditReset(); lbOut.value = '' }   // 编辑半路翻页=作废，不串文件
  if (vidRot.value) vidRot.value = 0
  fpLbText.value = null
  if (kind !== 'text' || fpPreview.value.tooBig) return
  // 注意：必须整体替换 ref.value——直接改局部裸对象属性会绕过 Vue proxy，不触发重渲染
  // （2026-11-19 实弹抓出：正文已到手，UI 永远「加载中」）。url 对号防旧请求污染新灯箱。
  fpLbText.value = { busy: true, url, text: '', truncated: false, error: '' }
  fetch(url).then((r) => { if (!r.ok) throw new Error('HTTP ' + r.status); return r.text() })
    .then((t) => {
      if (!fpLbText.value || fpLbText.value.url !== url) return
      fpLbText.value = { busy: false, url, text: t.length > TEXT_INLINE ? t.slice(0, TEXT_INLINE) : t,
        truncated: t.length > TEXT_INLINE, error: '' }
    })
    .catch((err) => {
      if (!fpLbText.value || fpLbText.value.url !== url) return
      fpLbText.value = { busy: false, url, text: '', truncated: false, error: String(err && err.message ? err.message : err) }
    })
}
// ---------------- 预览窗（Finder Preview 侧栏）：点文件就地预览，点图放大进灯箱 ----------------
const sideKind = computed(() => (fpSideEntry.value && !fpSideEntry.value.entry.is_dir) ? mediaKind(fpSideEntry.value.entry) : null)
const fpLbIsMd = computed(() => fpPreview.value?.kind === 'text' && isMdName(fpPreview.value?.entry?.name))
const fpLbMdHtml = computed(() => {
  if (!fpLbIsMd.value) return undefined    // watch 追踪 computed 会强制求值：守卫必须内置，不能只靠模板 v-if（2026-11-21 log 预览炸穿教训）
  const t = fpLbText.value
  if (!t || t.busy || t.error || !t.text) return undefined
  return mdToHtml(t.text) + (t.truncated ? '<div class="dim">…（已截断至 200KB，全文用右上 ⬇ 下载）</div>' : '')
})
const sideUrl = computed(() => (fpSideEntry.value && sideKind.value) ? mediaUrl(fpSideEntry.value.entry, fpSideEntry.value.base) : '')
const fpSideBig = computed(() => {
  const s = fpSideEntry.value
  if (!s || !sideKind.value) return false
  return (s.entry.size || 0) > MEDIA_MAX[sideKind.value]
})
function fpShowSide(e, base) {
  fpSideEntry.value = { entry: e, base }
  fpSideText.value = null
  // 属性就地铺开：异步 stat(follow=0) 补访问时间/属主名/inode 等列表没有的字段
  const statUrl = fpJoin(base, e.name)
  fpSideStat.value = { busy: true, url: statUrl }
  http.get(`/hosts/${props.dbId}/files/stat`, { params: { path: statUrl, follow: 0 } })
    .then((d) => { if (fpSideStat.value && fpSideStat.value.url === statUrl) fpSideStat.value = { busy: false, url: statUrl, data: d } })
    .catch(() => { if (fpSideStat.value && fpSideStat.value.url === statUrl) fpSideStat.value = null })
  fpSideOn.value = true
  if (mediaKind(e) !== 'text' || (e.size || 0) > MEDIA_MAX.text) return
  // 整体替换 ref.value + url 对号：与灯箱同款教训（写裸对象不触发重渲染）
  const url = mediaUrl(e, base)
  fpSideText.value = { busy: true, url, text: '', truncated: false, error: '' }
  fetch(url).then((r) => { if (!r.ok) throw new Error('HTTP ' + r.status); return r.text() })
    .then((t) => {
      if (!fpSideText.value || fpSideText.value.url !== url) return
      fpSideText.value = { busy: false, url, text: t.length > TEXT_INLINE ? t.slice(0, TEXT_INLINE) : t,
        truncated: t.length > TEXT_INLINE, error: '' }
    })
    .catch((err) => {
      if (!fpSideText.value || fpSideText.value.url !== url) return
      fpSideText.value = { busy: false, url, text: '', truncated: false, error: String(err && err.message ? err.message : err) }
    })
}
function fmtMB(mb) { return fmtSize((mb || 0) * 1048576) }
// 预览文本轻高亮：先转义再单遍正则打标；颜色全走 --lc-* 变量，主题切换自动跟随（2026-11-20 用户点单）
function escHtml(s) { return s.replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;') }
function hlJson(s) {
  return s.replace(/("(?:[^"\\]|\\.)*")(\s*:)?|\b(-?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?)\b|\b(true|false|null)\b/g,
    (m, str, colon, num, kw) => {
      if (str) return `<span class="${colon ? 'hl-key' : 'hl-str'}">${str}</span>${colon || ''}`
      if (num) return `<span class="hl-num">${num}</span>`
      return `<span class="hl-kw">${kw}</span>`
    })
}
function hlCode(s, hashCmt) {
  // 字符串先藏成字母占位符（无数字，不被数字正则误缠），最后还原；旧版靠回看 30 字符防串内数字，脆
  const strs = []
  const enc = i => { let t = ''; do { t += String.fromCharCode(97 + i % 26); i = Math.floor(i / 26) } while (i); return t }
  const dec = t => { let n = 0; for (let i = t.length - 1; i >= 0; i--) n = n * 26 + (t.charCodeAt(i) - 97); return n }
  let out = s.replace(/("(?:[^"\\\n]|\\.)*"|'(?:[^'\\\n]|\\.)*')/g,
    (m) => { strs.push(m); return '\x01' + enc(strs.length - 1) + '\x02' })
  // 行首或空白后的 # 注释（旧版要求 # 前必须是非空白，行内注释全漏）
  if (hashCmt) out = out.replace(/(^|\s)(#[^\n]*)/gm, '$1<span class="hl-cmt">$2</span>')
  // key: 着色（注释后跑，行首 span 头不匹配 key 正则；py 的 else: 等着色无害）
  out = out.replace(/^([ \t]*)([A-Za-z_][\w.-]*)(:)(?=[ \t]|$)/gm, '$1<span class="hl-key">$2$3</span>')
  out = out.replace(/\b\d+(?:\.\d+)?\b/g, '<span class="hl-num">$1</span>')
  return out.replace(/\x01([a-z]+)\x02/g, (m, t) => `<span class="hl-str">${strs[dec(t)]}</span>`)
}
const fpSideIsMd = computed(() => sideKind.value === 'text' && isMdName(fpSideEntry.value?.entry?.name))
const fpSideMdHtml = computed(() => {
  if (!fpSideIsMd.value) return undefined
  const t = fpSideText.value
  if (!t || t.busy || t.error || !t.text) return undefined
  return mdToHtml(t.text) + (t.truncated ? '<div class="dim">…（已截断至 200KB，全文用下载）</div>' : '')
})
function hlRowHtml(ext, line) {
  if (ext === 'json') return hlJson(line)
  if (['py', 'sh', 'yml', 'yaml', 'toml', 'ini', 'conf', 'env', 'rb'].includes(ext)) return hlCode(line, true)
  if (['js', 'ts', 'css', 'java', 'c', 'cpp', 'go', 'rs'].includes(ext)) return hlCode(line, false)
  return line
}
function hlRowsExt(name, text) {
  const ext = ((name || '').split('.').pop() || '').toLowerCase()
  return text.split('\n').map((l) => l ? hlRowHtml(ext, escHtml(l)) : '')   // 行高由行号撑住，空行不带占位空格（拖选复制干净）
}
const fpSideRows = computed(() => {
  const t = fpSideText.value
  if (!t || t.busy || t.error || !t.text) return null
  return hlRowsExt(fpSideEntry.value?.entry?.name, t.text)
})
// 灯箱文本同款高亮；md 渲染态由 fp-md 分支自理
const fpLbRows = computed(() => {
  const t = fpLbText.value
  if (!t || t.busy || t.error || !t.text) return null
  if (fpLbIsMd.value && fpMdView.value) return null
  return hlRowsExt(fpPreview.value?.entry?.name, t.text)
})
// 预览窗分隔条拖拽：mousedown 起点基准，move 实时改宽（clamp），up 落盘记忆
let sideDrag = null
function sideDragStart(ev) {
  sideDrag = { x: ev.clientX, w: fpSideW.value }
  window.addEventListener('mousemove', sideDragMove)
  window.addEventListener('mouseup', sideDragEnd)
  document.body.style.userSelect = 'none'
  ev.preventDefault()
}
function sideDragMove(ev) {
  if (!sideDrag) return
  const w = sideDrag.w + (sideDrag.x - ev.clientX)   // 往左拖 = 预览窗变大
  fpSideW.value = Math.min(sideMax(), Math.max(FP_SIDE_MIN, w))
}
function sideDragEnd() {
  if (!sideDrag) return
  sideDrag = null
  window.removeEventListener('mousemove', sideDragMove)
  window.removeEventListener('mouseup', sideDragEnd)
  document.body.style.userSelect = ''
  savePrefs()
}
function modeText(e) {
  if (!e || e.mode == null) return '—'
  const t = isLinkOf(e) ? 'l' : (e.is_dir ? 'd' : '-')
  return t + (e.mode & 0o7777).toString(8).padStart(4, '0')
}

function fpPreviewStep(d) {
  const cur = fpPreview.value
  if (!cur) return
  const list = fpMediaList.value
  const i = list.findIndex((x) => x.name === cur.entry.name)
  const j = (i < 0 ? (d > 0 ? -1 : 0) : i) + d
  if (j < 0 || j >= list.length) return
  fpPreviewOf(list[j])
}

// ---------------- 灯箱按类型操作 ----------------
// ★收藏/复制路径（所有）· 复制全文/原行切换（文本）· 1:1·滚轮缩放·拖拽平移（图片）· 倍速（音视频）
const lbPath = computed(() => fpPreview.value ? fpJoin(fpPreview.value.colPath || fpPath.value, fpPreview.value.entry.name) : '')
const lbStarred = computed(() => !!(fpMarks.value[lbPath.value] && fpMarks.value[lbPath.value].starred))
function lbBgUp() { if (lbBgDown) fpPreview.value = null; lbBgDown = false }   // 按下与抬起都落在背景才算「点背景」，拖选文字不误关
function lbStar() { markToggleStar(lbPath.value, false) }
function lbCopyPath() { copyText(lbPath.value) }
async function lbCopyAll() {
  if (!fpPreview.value) return
  try {
    const r = await fetch(fpPreview.value.url); if (!r.ok) throw new Error('HTTP ' + r.status)
    await copyText(await r.text())
  } catch (err) { ElMessage.warning('复制失败：' + err.message) }
}
function lbResetView() { lbFit.value = true; lbZoom.value = 1; lbPan.value = { x: 0, y: 0 } }
function lbImgStyle() {
  const t = []
  if (!lbFit.value) t.push(`translate(${lbPan.value.x}px,${lbPan.value.y}px) scale(${lbZoom.value})`)
  if (lbAdj.rotate) t.push(`rotate(${lbAdj.rotate}deg)`)
  if (lbAdj.straighten) t.push(`rotate(${lbAdj.straighten}deg)`)
  if (lbAdj.flop) t.push('scaleX(-1)')
  if (lbAdj.flip) t.push('scaleY(-1)')
  const st = { cursor: lbFit.value ? 'zoom-in' : (lbDragOn ? 'grabbing' : 'grab') }
  if (t.length) st.transform = t.join(' ')
  const f = lbEditFilter() + lbLutCss.value
  if (f.trim()) st.filter = f.trim()
  return st
}
let lbDragOn = false
function lbToggle1to1() {
  if (!lbFit.value) { lbResetView(); return }
  const im = document.querySelector('.fp-lightbox img')
  const ratio = im && im.clientWidth ? (im.naturalWidth || im.clientWidth) / im.clientWidth : 2
  lbFit.value = false; lbZoom.value = Math.min(12, Math.max(0.2, ratio)); lbPan.value = { x: 0, y: 0 }
}
function lbWheel(ev) {
  ev.preventDefault()
  if (lbFit.value) lbFit.value = false
  lbZoom.value = Math.min(12, Math.max(0.2, lbZoom.value * (ev.deltaY < 0 ? 1.15 : 0.87)))
}
let lbDrag = null
function lbDragStart(ev) { if (lbFit.value) return; lbDrag = { x: ev.clientX, y: ev.clientY, px: lbPan.value.x, py: lbPan.value.y }; lbDragOn = true; ev.preventDefault() }
function lbDragMove(ev) { if (lbDrag) lbPan.value = { x: lbDrag.px + ev.clientX - lbDrag.x, y: lbDrag.py + ev.clientY - lbDrag.y } }
function lbDragEnd() { lbDrag = null; lbDragOn = false }
const vidRot = ref(0)   // 视频视图旋转（不写盘；写盘需 ffmpeg 转码，另议）
function vidRotCycle() { vidRot.value = (vidRot.value + 90) % 360 }
const LB_RATES = [1, 1.25, 1.5, 2, 0.75]
function lbRateCycle() {
  lbRate.value = LB_RATES[(LB_RATES.indexOf(lbRate.value) + 1) % LB_RATES.length]
  lbApplyRate()
}
function lbApplyRate() {
  const m = document.querySelector('.fp-lightbox video, .fp-lightbox audio')
  if (m) m.playbackRate = lbRate.value
}
// ---------------- 图片编辑（保存为新文件，原图永不动）----------------
// 能力对齐 Finder 预览基本操作：旋转/镜像/缩放/对比度/亮度/饱和度/gamma(曲线近似)/格式转换/质量压缩。
// 预览用 CSS filter/transform 近似（gamma 不映射，诚实标注）；保存走后端 PIL，所见=80% 所得。
const lbEdit = ref(false)
const lbAdj = reactive({ rotate: 0, flop: false, flip: false, straighten: 0, scale: 1, outW: 0, outH: 0,
  contrast: 1, brightness: 1, saturation: 1, gamma: 1, quality: 90, fmt: 'png', overwrite: false })
const lbCurve = ref(false)          // 曲线面板开合
const lbCurveLut = ref(null)        // [r,g,b] 三通道 256 点；null=恒等
const lbNat = reactive({ w: 0, h: 0 })   // 原图像素尺寸，尺寸框的基准
function lbNatFromImg() {
  const im = document.querySelector('.fp-lightbox img')
  lbNat.w = im?.naturalWidth || 0; lbNat.h = im?.naturalHeight || 0
  if (!lbAdj.outW) { lbAdj.outW = lbNat.w; lbAdj.outH = lbNat.h }   // 尺寸框初始=原图（PS 式），改动即重采样
}
function lbSizeSet(w, which) {      // PS 式：改一边另一边按原图比例联动
  if (!lbNat.w || !lbNat.h) return
  const side = which === 'w' ? lbNat.h / lbNat.w : lbNat.w / lbNat.h
  if (which === 'w') { lbAdj.outW = Math.max(1, Math.min(12000, Math.round(w) || 0)); lbAdj.outH = Math.round(lbAdj.outW * side) }
  else { lbAdj.outH = Math.max(1, Math.min(12000, Math.round(w) || 0)); lbAdj.outW = Math.round(lbAdj.outH * side) }
}
function lbSizeAuto() { lbAdj.outW = lbNat.w; lbAdj.outH = lbNat.h }
function lbCurveChange(lut) { lbCurveLut.value = lut }
function lbGammaLut() {
  const g = Math.max(0.2, Math.min(5, lbAdj.gamma))
  return Math.abs(g - 1) < 1e-3 ? null : Array.from({ length: 256 }, (_, i) => Math.min(255, Math.round(255 * Math.pow(i / 255, 1 / g))))
}
function lbPreviewLut() {           // 预览 = gamma 先、曲线后，与后端 PIL 次序一致
  const gl = lbGammaLut(), cl = lbCurveLut.value
  if (!gl && !cl) return null
  const out = [[], [], []]
  for (let c = 0; c < 3; c++) {
    const base = gl || Array.from({ length: 256 }, (_, i) => i)
    const cv2 = cl ? cl[c] : null
    out[c] = base.map(v => cv2 ? cv2[v] : v)
  }
  return out
}
const lbLutCss = computed(() => (lbPreviewLut() ? ' url(#lb-lutf)' : ''))
// SVG feFunc* 的 tableValues 是大小写敏感属性，Vue 模板绑不了（会 setAttribute 成 table-values）——手动喂
function lbLutApply() {
  const l = lbPreviewLut()
  const fs = document.querySelectorAll('#lb-lutf feFuncR, #lb-lutf feFuncG, #lb-lutf feFuncB')
  if (!l || fs.length !== 3) return
  ;[0, 1, 2].forEach(i => fs[i].setAttribute('tableValues', l[i].join(' ')))
}
watch(() => [lbAdj.gamma, lbCurveLut.value], () => nextTick(lbLutApply))
const lbOut = ref('')
const lbBusy = ref(false)
function lbEditReset() {
  Object.assign(lbAdj, { rotate: 0, flop: false, flip: false, straighten: 0, scale: 1, outW: 0, outH: 0,
    contrast: 1, brightness: 1, saturation: 1, gamma: 1, quality: 90, overwrite: false })
  lbCurveLut.value = null; lbCurve.value = false
}
function lbEditDefaultOut() {
  const name = fpPreview.value?.entry?.name || 'image'
  const dot = name.lastIndexOf('.')
  const stem = dot > 0 ? name.slice(0, dot) : name
  const ext = dot > 0 ? name.slice(dot + 1).toLowerCase() : 'png'
  lbAdj.fmt = ['jpg', 'jpeg', 'png', 'webp', 'bmp'].includes(ext) ? ext : 'png'
  lbOut.value = stem + '_edit.' + lbAdj.fmt
}
function lbEditOpen() { lbEdit.value = !lbEdit.value; if (lbEdit.value) { if (!lbOut.value) lbEditDefaultOut(); lbNatFromImg(); nextTick(lbLutApply) } }
function lbFmtChange() { const n = lbOut.value.trim(); const dot = n.lastIndexOf('.'); lbOut.value = (dot > 0 ? n.slice(0, dot) : n) + '.' + lbAdj.fmt }
function lbEditFilter() {
  const f = []
  if (Math.abs(lbAdj.contrast - 1) > 1e-3) f.push(`contrast(${lbAdj.contrast})`)
  if (Math.abs(lbAdj.brightness - 1) > 1e-3) f.push(`brightness(${lbAdj.brightness})`)
  if (Math.abs(lbAdj.saturation - 1) > 1e-3) f.push(`saturate(${lbAdj.saturation})`)
  return f.join(' ')
}
async function lbEditSave() {
  const pv = fpPreview.value
  if (!pv || lbBusy.value || !lbOut.value.trim()) return
  lbBusy.value = true
  try {
    const r = await http.post(`/hosts/${props.dbId}/files/edit_image`, {
      path: lbPath.value, out: fpJoin(pv.colPath || fpPath.value, lbOut.value.trim()),
      overwrite: lbAdj.overwrite, rotate: lbAdj.rotate, flop: lbAdj.flop, flip: lbAdj.flip,
      straighten: lbAdj.straighten, contrast: lbAdj.contrast, brightness: lbAdj.brightness,
      saturation: lbAdj.saturation, gamma: lbAdj.gamma, quality: lbAdj.quality,
      out_w: lbAdj.outW, out_h: lbAdj.outH, lut: lbCurveLut.value,
    })
    const d = r.data?.data
    ElMessage.success('已保存 ' + (d ? fmtSize(d.size) + ' → ' + d.path : ''))
    lbEdit.value = false; lbEditReset(); lbOut.value = ''
    fpReloadLast()
  } catch (e) { ElMessage.warning(e?.response?.data?.msg || '保存失败') }
  finally { lbBusy.value = false }
}

// 灯箱内右键菜单：选中→右键→复制 是肌肉记忆，不该让人去顶栏找按钮
const lbMenu = reactive({ open: false, x: 0, y: 0, sel: '' })
function lbContextMenu(ev) {
  if (!fpPreview.value) return
  lbBgDown = false   // 背景上右键：撤销「点背景关闭」的起手，松开不关灯箱
  const sel = window.getSelection()
  const host = ev.currentTarget
  lbMenu.sel = (sel && !sel.isCollapsed && sel.anchorNode && host.contains(sel.anchorNode) && host.contains(sel.focusNode)) ? sel.toString() : ''
  lbMenu.x = Math.min(ev.clientX + 2, window.innerWidth - 210)
  lbMenu.y = Math.min(ev.clientY + 2, window.innerHeight - 175)
  lbMenu.open = true
}
function closeLbMenu() { lbMenu.open = false }
function lbMenuCopySel() { closeLbMenu(); copyText(lbMenu.sel) }
// ---------------- md 渲染目录（侧窗与灯箱共用引擎）----------------
// 渲染后 DOM 后处理：mdlite 的标题是 .md-h1..6 div，取 1–4 级建目；id 现场盖，不改 mdlite
const mdToc = { side: reactive({ items: [], cur: '', collapsed: {} }), lb: reactive({ items: [], cur: '', collapsed: {} }) }
function tocBuild(root, store, key) {
  if (!root) { store.items = []; store.cur = ''; return }
  const hs = [...root.querySelectorAll('.md-h1,.md-h2,.md-h3,.md-h4')]
  store.items = hs.map((el, i) => {
    el.id = 'mtoh-' + key + '-' + i
    return { id: el.id, lvl: +(el.className.match(/md-h(\d)/) || [0, 4])[1], text: (el.textContent || '').trim().slice(0, 60) }
  })
  store.collapsed = {}; store.cur = store.items[0] ? store.items[0].id : ''
}
function tocShow(store) {  // 折叠：某项被收 → 其后连续更深级全部隐藏，直到同级或更浅
  const items = store.items; const res = []; let hideLvl = null
  for (let i = 0; i < items.length; i++) {
    const x = items[i]
    if (hideLvl != null && x.lvl > hideLvl) { res.push({ ...x, hidden: true, kids: false }); continue }
    hideLvl = null
    const kids = i + 1 < items.length && items[i + 1].lvl > x.lvl
    if (kids && store.collapsed[x.id]) hideLvl = x.lvl
    res.push({ ...x, hidden: false, kids })
  }
  return res
}
const lbTocShow = computed(() => tocShow(mdToc.lb))
const sideTocShow = computed(() => tocShow(mdToc.side))
function tocJump(store, it) { const el = document.getElementById(it.id); if (el) el.scrollIntoView({ behavior: 'smooth', block: 'start' }) }
function tocScroll(root, store) {
  if (!root || !store.items.length) return
  const top = root.getBoundingClientRect().top
  let cur = store.items[0].id
  for (const it of store.items) {
    const el = document.getElementById(it.id)
    if (el && el.getBoundingClientRect().top <= top + 80) cur = it.id; else break
  }
  store.cur = cur
}
const lbTocScroll = () => tocScroll(document.querySelector('.fp-lb-text'), mdToc.lb)
const sideTocScroll = () => tocScroll(document.querySelector('.fp-side-text'), mdToc.side)
watch([fpLbMdHtml, fpMdView, () => fpPreview.value?.entry?.name], () => nextTick(() => tocBuild(document.querySelector('.fp-md-lb'), mdToc.lb, 'lb')))
watch([fpSideMdHtml, fpMdView, () => fpSideEntry.value?.entry?.name], () => nextTick(() => tocBuild(document.querySelector('.fp-side .fp-md'), mdToc.side, 'sd')))

async function fpArchive(e, base) {
  const root = base || fpPath.value
  const p = e && e.name ? fpJoin(root, e.name) : root
  const name = e && e.name ? e.name : (p.split('/').filter(Boolean).pop() || 'root')
  // 打包是流式且无 Content-Length：先给估算大小，避免用户对着无进度条的下载发呆
  let est = duCache[p]
  if (est == null) { try { est = (await duOf(p)).size } catch { est = null } }
  const sizeNote = est == null ? '（大小未知）' : `（约 ${fmtSize(est)}）`
  try {
    await ElMessageBox.confirm(
      `将把 ${p}${sizeNote} 在主机上打包成 ${name}.tar.gz 并下载。`
      + '打包期间主机上会有 CPU 负载，大目录可能持续数分钟；浏览器下载管理器里看进度。',
      '打包下载', { type: 'warning', confirmButtonText: '开始打包', cancelButtonText: '取消' },
    )
  } catch { return }
  const a = document.createElement('a')
  a.href = `/api/hosts/${props.dbId}/files/archive?path=${encodeURIComponent(p)}`
  a.download = `${name}.tar.gz`
  document.body.appendChild(a)
  a.click()
  a.remove()
  if (est != null) duCache[p] = est
}

// ---------------- 目录大小 ----------------
async function duOf(p) {
  const data = await http.get(`/hosts/${props.dbId}/files/du`, { params: { path: p } })
  duCache[p] = data.size
  return data
}
async function fpDu(e, base) {
  const p = fpJoin(base || fpPath.value, e.name)
  try {
    const data = await duOf(p)
    ElMessage.success(`${e.name} = ${fmtSize(data.size)}（${data.size_kb} KB）`)
  } catch { /* client 已提示 */ }
}

// ---------------- 重命名 / 移动 ----------------
async function fpRename(e, base) {
  const src = fpJoin(base || fpPath.value, e.name)
  let dst
  try {
    const { value } = await ElMessageBox.prompt(
      '改成新名字（只填名字）或完整路径（= 移动到该目录）。目标已存在会被拒绝，不会覆盖。',
      `重命名 / 移动 ${e.name}`,
      { confirmButtonText: '执行', cancelButtonText: '取消', inputValue: src,
        inputValidator: (v) => {
          if (!v || !v.trim()) return '请输入新路径'
          if (!v.trim().startsWith('/')) return '必须是绝对路径（只填名字请写成 /当前目录/新名）'
          if (v.trim() === src) return '目标与源相同'
          return true
        } },
    )
    dst = value.trim()
  } catch { return }
  try {
    await http.post(`/hosts/${props.dbId}/files/rename`, { src, dst })
    ElMessage.success(`已改名/移动：${src} → ${dst}`)
    fpReloadLast()
  } catch { /* client 已提示 */ }
}

// ---------------- 删除 ----------------
async function fpDelete(e, base) {
  const p = fpJoin(base || fpPath.value, e.name)
  try {
    await ElMessageBox.confirm(`将永久删除 ${p}${e.is_dir ? '（含其中所有内容）' : ''}，此操作不可撤销。`, '删除', {
      type: 'warning', confirmButtonText: '删除', cancelButtonText: '取消',
    })
  } catch { return }
  try {
    await http.delete(`/hosts/${props.dbId}/files`, { params: { path: p } })
    ElMessage.success(`已删除 ${e.name}`)
    delete duCache[p]
    fpReloadLast()
  } catch { /* client 已提示 */ }
}

// ---------------- 属性 ----------------
const detail = reactive({ open: false, busy: false, info: null, du: null, duBusy: false, mode: '', modeBusy: false })
async function fpProps(e, base) {
  const p = fpJoin(base || fpPath.value, e.name)
  detail.open = true
  detail.busy = true
  detail.info = null
  detail.du = duCache[p]
  detail.mode = ''
  try {
    const info = await http.get(`/hosts/${props.dbId}/files/stat`, { params: { path: p } })
    detail.info = info
    detail.mode = String(info.mode_octal || '').padStart(4, '0')
  } catch { /* client 已提示 */ }
  finally { detail.busy = false }
}
async function fpPropsDu() {
  if (!detail.info) return
  detail.duBusy = true
  try { detail.du = (await duOf(detail.info.path)).size } catch { /* client 已提示 */ }
  finally { detail.duBusy = false }
}
async function fpApplyChmod() {
  if (!detail.info) return
  const m = detail.mode.trim()
  if (!/^[0-7]{3,4}$/.test(m)) { ElMessage.warning('权限需为 3–4 位八进制，例如 0755'); return }
  try {
    await ElMessageBox.confirm(`将把 ${detail.info.path} 的权限改为 ${m}。`, '改权限',
      { type: 'warning', confirmButtonText: '应用', cancelButtonText: '取消' })
  } catch { return }
  detail.modeBusy = true
  try {
    await http.post(`/hosts/${props.dbId}/files/chmod`, { path: detail.info.path, mode: m })
    ElMessage.success(`已改权限 ${detail.info.path} → ${m}`)
    const info = await http.get(`/hosts/${props.dbId}/files/stat`, { params: { path: detail.info.path } })
    detail.info = info
    fpReloadLast()
  } catch { /* client 已提示 */ }
  finally { detail.modeBusy = false }
}

// ---------------- 右键菜单 ----------------
const menu = reactive({ open: false, x: 0, y: 0, entry: null, colPath: '/' })
const MENU_H = 560
const menuItems = computed(() => {
  const e = menu.entry
  if (!e) {
    return [
      { k: 'refresh', label: '刷新' },
      { k: 'mkdir', label: '新建目录' },
      { k: 'upload', label: '上传到此目录' },
      { k: 'archive', label: '打包当前目录 (.tar.gz)' },
      { k: 'copyPath', label: '复制当前路径' },
      { sep: true },
      { k: 'hidden', label: fpShowHidden.value ? '隐藏隐藏文件' : '显示隐藏文件' },
      { k: 'side', label: fpSideOn.value ? '隐藏预览窗' : '显示预览窗' },
    ]
  }
  const items = e.is_dir
    ? [{ k: 'open', label: '进入' },
       { k: 'archive', label: '打包下载 (.tar.gz)' },
       { k: 'upload', label: '上传到此目录' },
       { k: 'du', label: '计算目录大小' }]
    : isLinkOf(e)
      ? [{ k: 'props', label: '查看链接目标' }]
      : (mediaKind(e)
        ? [{ k: 'preview', label: '全屏预览' }, { k: 'download', label: '下载' }]
        : [{ k: 'download', label: '下载' }])
  items.push({ k: 'rename', label: '重命名 / 移动' })
  items.push({ k: 'props', label: '属性' })
  items.push({ k: 'copyPath', label: '复制路径' })
  const mk = markOf(fpJoin(menu.colPath || fpPath.value, e.name))
  items.push({ sep: true })
  items.push({ k: 'star', label: mk && mk.starred ? '取消收藏' : '收藏', star: true })
  for (const c of TAG_ORDER) items.push({ k: 'tag', color: c, label: (mk && mk.color === c ? '✓ ' : '') + TAG_LABEL[c], dot: c })
  items.push({ k: 'tag', color: '', label: (mk && !mk.color ? '✓ ' : '') + '无标签' })
  items.push({ sep: true }, { k: 'delete', label: '删除', danger: true })
  return items
})
function openMenu(ev, entry, colPath) {
  ev.preventDefault()
  menu.entry = entry || null
  menu.colPath = colPath || fpPath.value || '/'
  const w = 250
  menu.x = Math.min(ev.clientX + 2, window.innerWidth - w - 8)
  menu.y = Math.min(ev.clientY + 2, window.innerHeight - MENU_H - 8)
  menu.open = true
}
function closeMenu() { menu.open = false }
async function runMenu(it) {
  const e = menu.entry
  const base = menu.colPath || fpPath.value
  const ci = Math.max(0, fpCols.value.findIndex((c) => c.path === base))
  closeMenu()
  switch (it.k) {
    case 'refresh': fpReloadLast(); break
    case 'mkdir': fpMkdir(); break
    case 'upload': pickFiles(e ? fpJoin(base, e.name) : fpPath.value); break
    case 'archive': fpArchive(e, e ? base : fpPath.value); break
    case 'open': if (e) fpActivate(ci, e); break
    case 'preview': if (e) fpPreviewOf(e, base); break
    case 'download': if (e) fpDownload(e, base); break
    case 'du': if (e && e.is_dir) fpDu(e, base); else if (e) fpProps(e, base); break
    case 'rename': if (e) fpRename(e, base); break
    case 'props': if (e) fpProps(e, base); break
    case 'delete': if (e) fpDelete(e, base); break
    case 'hidden': fpToggleHidden(); break
    case 'side': fpSideOn.value = !fpSideOn.value; savePrefs(); break
    case 'copyPath': await copyText(e ? fpJoin(base, e.name) : base); break
    case 'star': if (e) markToggleStar(fpJoin(base, e.name), e.is_dir); break
    case 'tag': if (e) markSetTag(fpJoin(base, e.name), it.color, e.is_dir); break
  }
}
async function copyText(t) {
  try {
    await navigator.clipboard.writeText(t); ElMessage.success('已复制到剪贴板')
  } catch {
    // http 非安全上下文没有 Clipboard API（dev.lan:5173 实测 navigator.clipboard=undefined）：
    // 走 textarea+execCommand 降级，内网 http 部署也能复制
    try {
      const ta = document.createElement('textarea')
      ta.value = t; ta.style.position = 'fixed'; ta.style.opacity = '0'
      document.body.appendChild(ta); ta.select()
      const ok = document.execCommand('copy'); ta.remove()
      ok ? ElMessage.success('已复制到剪贴板') : ElMessage.warning('复制失败，请手动选择')
    } catch { ElMessage.warning('浏览器不允许剪贴板写入，请手动复制') }
  }
}
function onGlobalKey(ev) {
  if (fpPreview.value) {
    if (ev.key === 'Escape') { if (lbMenu.open) { lbMenu.open = false; return } fpPreview.value = null }
    else if (ev.key === ' ' && !/^(VIDEO|AUDIO|INPUT|TEXTAREA)$/.test((ev.target && ev.target.tagName) || '') && !(ev.target && ev.target.isContentEditable)) {
      // 空格 = Quick Look 的对称开关：开→关。聚焦视频/音频时让位给原生播放暂停；
      // preventDefault 顺带掐掉 keyup 对按钮的再次触发（否则刚点过 ‹ 再按空格会倒退翻页）
      ev.preventDefault(); fpPreview.value = null
    }
    else if (ev.key === 'ArrowLeft') fpPreviewStep(-1)
    else if (ev.key === 'ArrowRight') fpPreviewStep(1)
    // Finder Quick Look 语义：↑↓ = 列表里换文件（文件内滚动交给滚轮）；视频/音频聚焦让位原生音量
    else if (ev.key === 'ArrowUp' || ev.key === 'ArrowDown') {
      if (!/^(VIDEO|AUDIO|INPUT|TEXTAREA)$/.test((ev.target && ev.target.tagName) || '') && !(ev.target && ev.target.isContentEditable)) {
        ev.preventDefault(); fpPreviewStep(ev.key === 'ArrowDown' ? 1 : -1)
      }
    }
    return
  }
  if (fpFlat.value) {
    // 拉平模式：列视图隐藏中，列导航键让路；Esc 退出拉平；空格 = 放大当前预览（与列模式对称）
    if (ev.key === 'Escape') { ev.stopPropagation(); fpToggleFlat() }
    else if (ev.key === ' ') {
      const se = fpSideEntry.value
      if (se && !se.entry.is_dir) { ev.preventDefault(); fpPreviewOf(se.entry, se.base) }
    }
    return
  }
  if (ev.key === 'Escape') {
    if (fpTagFilter.value) { fpTagFilter.value = ''; return }
    closeMenu(); if (detail.open) detail.open = false; return
  }
  if (menu.open || detail.open || !props.active || !props.dbId) return
  const t = ev.target
  if (t && (t.tagName === 'INPUT' || t.tagName === 'TEXTAREA' || t.isContentEditable)) return
  const ci = fpActiveCol.value
  const col = fpCols.value[ci]
  if (!col) return
  const shown = colShown(col, ci === fpCols.value.length - 1)
  if (ev.key === 'ArrowUp' || ev.key === 'ArrowDown') {
    if (!shown.length) return
    ev.preventDefault()
    const i = shown.findIndex((x) => col.sel && x.name === col.sel.name)
    const j = ev.key === 'ArrowDown' ? Math.min(shown.length - 1, i + 1) : Math.max(0, i < 0 ? 0 : i - 1)
    col.sel = shown[j]
    if (!col.sel.is_dir && !isLinkOf(col.sel)) { clearOtherFileSel(ci); fpShowSide(col.sel, col.path) }
    nextTick(() => {
      const el = document.querySelector('.fp-col.cur .fp-row.sel')
      if (el) el.scrollIntoView({ block: 'nearest' })
    })
  } else if (ev.key === 'ArrowRight') {
    if (col.sel && (col.sel.is_dir || isLinkOf(col.sel))) { ev.preventDefault(); fpActivate(ci, col.sel) }
  } else if (ev.key === 'ArrowLeft') {
    if (fpCols.value.length <= 1) return
    ev.preventDefault()
    const popped = fpCols.value.pop()
    const prev = fpCols.value[fpCols.value.length - 1]
    const nm = popped.path.split('/').filter(Boolean).pop()
    prev.sel = prev.entries.find((x) => x.name === nm) || { name: nm, is_dir: true }
    fpPath.value = prev.path
    fpActiveCol.value = fpCols.value.length - 1
  } else if (ev.key === 'Enter') {
    if (col.sel) { ev.preventDefault(); fpActivate(ci, col.sel) }
  } else if (ev.key === ' ') {
    // 空格 = Finder Quick Look（全屏预览）；输入框焦点已在前面挡掉
    // 预览窗当前对象优先：高亮↔预览已同步故通常等价，此为活动列无选中时的兜底
    const se = fpSideEntry.value
    if (se && !se.entry.is_dir) { ev.preventDefault(); fpPreviewOf(se.entry, se.base) }
    else if (col.sel && !col.sel.is_dir) { ev.preventDefault(); fpPreviewOf(col.sel, col.path) }
  }
}

// ---------------- 列表自检：行距 / 每屏行数 ----------------
// 现场出现过「同一份前端，别人一屏 24 行、你这里一屏 9 行」：行盒子被页面外的样式
// （扩展注入、无障碍/行距设置、残留样式）撑高，本机怎么都复现不出来。
// 与其继续猜，不如把实测读数钉在状态栏里 —— 一张截图就能定位，无需开控制台。
const listEl = ref(null)
const listBox = reactive({ rowH: 0, rows: 0, cells: '', bad: [], warn: '', report: '' })
// 行高异常时顺手把「谁干的」揪出来：遍历可访问样式表，找出匹配首行、且声明了 >=40px 的
// 尺寸/行距的规则（我们的规则是 27px，不会自证）。跨域表读不到 cssRules，记一行来源即可。
function sheetLabel(sheet) {
  if (sheet.href) return sheet.href
  const node = sheet.ownerNode
  const owner = node && node.ownerDocument && node.ownerDocument.defaultView
  return node && node.tagName ? `内联 <${node.tagName.toLowerCase()}>` : (owner ? owner.location.origin : '未知样式表')
}
function findRowStyleCulprits(row, boxH, pitch) {
  const hits = []
  if (pitch > boxH + 4) {
    // 行盒正常、行距却变大 → 容器在分配高度（grid 1fr / flex 伸展 / 行间距），报告计算样式
    const cs = getComputedStyle(row.parentElement)
    hits.push(`容器 .${row.parentElement.className} 计算样式 { display: ${cs.display}; grid-auto-rows: ${cs.gridAutoRows}; row-gap: ${cs.rowGap}; align-content: ${cs.alignContent} } —— 行盒只有 ${Math.round(boxH)}px，行距却 ${Math.round(pitch)}px`)
  }
  const walk = (rules) => {
    for (const r of rules) {
      if (r.cssRules) walk(r.cssRules)          // @media / @supports 里钻一层
      if (!r.style || !r.selectorText) continue
      let matched = false
      try { matched = row.matches(r.selectorText) } catch { /* 伪元素等选择器 matches 会抛，跳过 */ }
      if (!matched) continue
      for (const p of ['min-height', 'height', 'line-height', 'padding-top', 'padding-bottom', 'flex-grow']) {
        const v = r.style.getPropertyValue(p)
        if (!v) continue
        const num = parseFloat(v)
        const bad = p === 'flex-grow' ? num >= 1 : num >= 40
        if (bad) hits.push(`${sheetLabel(sheet)} → ${r.selectorText} { ${p}: ${v} }`)
      }
    }
  }
  let sheet = null
  for (sheet of document.styleSheets) {
    let rules = null
    try { rules = sheet.cssRules } catch { hits.push(`${sheetLabel(sheet)} →（跨域样式表，读不到规则）`) }
    if (rules) walk(rules)
  }
  return hits.slice(0, 4)
}
// 非应用自身的 <style>：dev 下我们的样式带 data-vite-dev-id，index.html 的开机底色块带
// data-llmlens，生产样式在 <link> 里，剩下的才是外部注入的（浏览器自带夜间/护眼/去广告、或扩展），
// 它们能改任何样式。上一版没给 index.html 那块打标记，报告里把它当成"注入样式"报了个假警。
function foreignStyles() {
  const out = []
  for (const s of document.querySelectorAll('style')) {
    if (s.hasAttribute('data-vite-dev-id') || s.hasAttribute('data-llmlens')) continue
    const txt = (s.textContent || '').trim().replace(/\s+/g, ' ')
    if (txt) out.push(txt.slice(0, 140))
  }
  return out
}

function fpCopySelfCheck() {
  measureList()
  const txt = listBox.report || '（无列表可自检）'
  console.warn('[FilePanel 自检]', txt)
  const done = () => ElMessage.success('自检报告已复制，直接粘贴给我')
  const fail = () => ElMessage.warning('剪贴板不可用，报告已打印到控制台（F12 → Console）')
  try {
    if (navigator.clipboard && navigator.clipboard.writeText) navigator.clipboard.writeText(txt).then(done, fail)
    else fail()
  } catch { fail() }
}

// 对照探针（2026-11-10 Cent Browser 现场）：自检报告一切正常（几何、颜色、遮挡、伪元素、
// 注入样式全干净）却看不见字，剩下的分界线只有两条——
//   ① 这个子树/合成层不出字；② 整个浏览器的文字光栅坏了。
// 所以在页面左上角放一块和列表毫无关系的元素（fixed + 全部内联样式 + 自己的 canvas fillText）：
// 看得见 → 问题只在列表子树；连它都看不见 → 浏览器级问题（显卡光栅/字体渲染路径）。
function fpControlProbe() {
  measureList()
  const old = document.getElementById('fp-control-probe')
  if (old) { old.remove(); ElMessage.info('对照探针已移除'); return }
  const rows = listEl.value ? [...listEl.value.querySelectorAll('.fp-row')] : []
  const first = rows[0] && rows[0].querySelector('.fp-name')
  const text = ((first && first.textContent) || '对照文字 control 123').trim()
  const box = document.createElement('div')
  box.id = 'fp-control-probe'
  box.setAttribute('data-llmlens', 'probe')
  // 全部写内联：不依赖任何 class、主题、CSS 变量，也不在组件样式树里
  box.style.cssText = 'position:fixed;left:10px;top:10px;z-index:2147483647;padding:10px 14px;'
    + 'background:#000;color:#fff;border:2px solid #fff;font-family:system-ui,sans-serif;'
    + 'font-size:16px;line-height:1.5;letter-spacing:normal;filter:none;opacity:1;'
  box.textContent = `对照 ${text}`
  const cv = document.createElement('canvas')
  cv.width = 300; cv.height = 32
  cv.style.cssText = 'display:block;margin-top:6px;width:300px;height:32px;background:#000;border:1px solid #fff'
  box.appendChild(cv)
  document.body.appendChild(box)
  let drawn = 'no-context'
  try {
    const x = cv.getContext('2d')
    if (x) {
      x.fillStyle = '#fff'; x.font = '16px system-ui, sans-serif'
      x.fillText('canvas fillText 对照', 6, 21)
      const d = x.getImageData(0, 0, cv.width, cv.height).data
      let lit = 0
      for (let i = 0; i < d.length; i += 4) if (d[i] > 128) lit++
      drawn = `${lit} 个亮像素`
    }
  } catch (e) { drawn = `读取失败：${e.message}` }
  const r = box.getBoundingClientRect()
  const txt = ['【对照探针】已放在页面左上角（黑底白字，内联样式，与文件列表无关）：',
    `  A. DOM 文字：${text}`,
    '  B. canvas fillText：canvas fillText 对照',
    `  canvas 像素检查：${drawn}`,
    `  探针尺寸：${Math.round(r.width)}x${Math.round(r.height)}，dpr ${window.devicePixelRatio}，缩放 ${(window.devicePixelRatio * 100).toFixed(0)}%`,
    `  UA：${navigator.userAgent.slice(0, 120)}`,
    '  请回答：A 和 B 你能看见吗？（都看不见 → 浏览器文字光栅整体坏了；能看见 → 问题只在文件列表这棵子树）',
    '',
    '—— 列表自检报告 ——',
    listBox.report || '（无列表可自检）'].join('\n')
  console.warn('[FilePanel 对照探针]', txt)
  const done = () => ElMessage.success('对照报告已复制；看完再点一次【对照】撤掉探针')
  const fail = () => ElMessage.warning('剪贴板不可用，报告已打印到控制台（F12 → Console）')
  try {
    if (navigator.clipboard && navigator.clipboard.writeText) navigator.clipboard.writeText(txt).then(done, fail)
    else fail()
  } catch { fail() }
}

// 字体对照样本串：canvas 与 DOM 各量一次同一段文字，谁被压窄一眼看出
const FP_SAMPLE = 'mmm iiiii 口口口'

function measureList() {
  const el = listEl.value
  // 行距只在同一列内量：跨列的两行是横向关系，量出来是列距不是行距
  const scroller = el ? el.querySelector('.fp-col-scroll') : null
  const rows = scroller ? [...scroller.querySelectorAll('.fp-row')] : []
  if (!rows.length) { listBox.rowH = 0; listBox.rows = 0; listBox.cells = ''; listBox.bad = []; listBox.warn = ''; return }
  const box = rows[0].getBoundingClientRect()
  if (!box.height) return              // 面板被 v-show 藏起来时没有尺寸，等显示后再量
  const next = rows[1] && rows[1].getBoundingClientRect()
  const pitch = next ? next.top - box.top : box.height   // 用户感知的是行距，不只是行盒高度
  listBox.rowH = Math.round(pitch * 10) / 10
  listBox.rows = Math.floor(scroller.getBoundingClientRect().height / pitch)

  // 内容自检：行盒在、里面却没东西也会「黑屏」（现场：28 个空行盒、只剩分隔线）。
  // 只看行距发现不了这类问题，所以把「每行几个单元格 / 有几个被隐藏」也量出来。
  const kids = [...rows[0].children]
  const want = rows[0].classList.contains('dir') ? 3 : 2
  listBox.cells = `${kids.length}/${want}`
  const hidden = kids.filter((c) => {
    const cs = getComputedStyle(c)
    return cs.display === 'none' || cs.visibility === 'hidden' || Number.parseFloat(cs.opacity) === 0 || !c.getClientRects().length
  }).map((c) => {
    const cs = getComputedStyle(c)
    const name = (typeof c.className === 'string' && c.className.trim().split(' ')[0]) || c.tagName
    return `${name}{display:${cs.display};visibility:${cs.visibility};opacity:${cs.opacity};w:${Math.round(c.getBoundingClientRect().width)};fs:${cs.fontSize}}`
  })

  // 绘制级自检（2026-11-10）：换个浏览器就「只剩分隔线」时，几何与单元格计数都是正常的，
  // 只有「文字有没有真的画出来」能分辨。三种成因分别钉死：
  //   ① 文本 run 宽度 0 → 字体没有字形/字体被拦；② 前景色 == 背景色 → 主题色算错；
  //   ③ -webkit-text-fill-color: transparent → 被谁（多为扩展或 background-clip 类规则）涂透明了。
  const nameEl = rows[0].querySelector('.fp-name')
  const paint = (() => {
    if (!nameEl) return null
    const cs = getComputedStyle(nameEl)
    const run = (() => {
      try {
        const r = document.createRange()
        r.selectNodeContents(nameEl)
        return r.getBoundingClientRect()
      } catch { return null }
    })()
    const cell = nameEl.getBoundingClientRect()
    let bg = 'rgba(0, 0, 0, 0)'
    for (let n = nameEl; n && bg === 'rgba(0, 0, 0, 0)'; n = n.parentElement) bg = getComputedStyle(n).backgroundColor
    // 字体到底能不能出字形：DOM 之外再用 canvas 量一次。两边都是 0，就不是这个组件的样式问题，
    // 是浏览器整体的字体光栅出问题（GPU/DirectWrite 那条路）。
    const fonts = (() => {
      try {
        const c = document.createElement('canvas')
        const x = c.getContext('2d')
        if (!x) return null
        x.font = `${cs.fontSize} ${cs.fontFamily}`
        const w = (s) => Math.round(x.measureText(s).width * 100) / 100
        return { latin: w('mmm'), cjk: w('口口口'), sample: w(FP_SAMPLE),
                 check: document.fonts ? document.fonts.check(`${cs.fontSize} ${cs.fontFamily}`) : 'n/a',
                 status: document.fonts ? document.fonts.status : 'n/a',
                 stretch: cs.fontStretch, feat: cs.fontFeatureSettings, var: cs.fontVariationSettings,
                 ws: cs.wordSpacing, weight: cs.fontWeight }
      } catch { return null }
    })()
    // 数字版对照：同一段样本串，用完全内联的样式（不继承任何 class/主题）在 DOM 里量一次。
    // 和 canvas 的 sample 一比就分开了：两边都窄 → 浏览器字体引擎/字体本身坏了；
    // canvas 正常而 DOM 窄 → 有 CSS 把字距压掉了（font-stretch、字体替换、扩展改字体）。
    const domSample = (() => {
      try {
        const s = document.createElement('span')
        s.setAttribute('data-llmlens', 'probe')
        s.style.cssText = 'position:fixed;left:-9999px;top:0;white-space:pre;font-family:system-ui,'
          + 'sans-serif;font-size:12px;font-stretch:normal;letter-spacing:normal;word-spacing:normal;'
          + 'font-feature-settings:normal;font-variation-settings:normal;transform:none;filter:none;opacity:1'
        s.textContent = FP_SAMPLE
        document.body.appendChild(s)
        const r = s.getBoundingClientRect()
        s.remove()
        return { w: Math.round(r.width * 100) / 100, h: Math.round(r.height * 100) / 100 }
      } catch (e) { return { err: String((e && e.message) || e) } }   // 探针自己坏了也要说，不能假装没这事
    })()
    return {
      runW: run ? Math.round(run.width) : -1,
      runH: run ? Math.round(run.height) : -1,
      cellW: Math.round(cell.width), cellH: Math.round(cell.height),
      // run 相对单元格裁剪框的位置：文字被行高/基线推出框外时，宽度、颜色全正常，只有这里看得见
      runTop: run ? Math.round(run.top - cell.top) : 0,
      runBottomGap: run ? Math.round(cell.bottom - run.bottom) : 0,
      lineH: cs.lineHeight, overflow: cs.overflow, cv: cs.contentVisibility || 'n/a',
      fonts, domSample,
      color: cs.color, fill: cs.webkitTextFillColor || cs.color, bg,
      fs: cs.fontSize, fam: cs.fontFamily.slice(0, 40),
      vis: cs.visibility, op: cs.opacity, blend: cs.mixBlendMode || 'normal',
      filter: cs.filter, clip: cs.clipPath, indent: cs.textIndent, ls: cs.letterSpacing,
    }
  })()
  // 遮挡探测（2026-11-10 Cent Browser 现场：单元格都在、颜色也对、run 有宽度，字就是看不见）。
  // elementsFromPoint 会把该点上所有元素按前→后列出；既不含本行、也不被本行包含、
  // 且自身有不透明背景的元素，就是盖在文字上面的东西（浏览器注入的遮罩多为此类）。
  const cover = (() => {
    const target = nameEl || rows[0]
    const r = target.getBoundingClientRect()
    if (!r.width || !r.height) return null
    const cx = Math.round(r.left + Math.min(r.width / 2, 40))
    const cy = Math.round(r.top + r.height / 2)
    if (cx < 0 || cy < 0 || cx > innerWidth || cy > innerHeight) return null
    const stack = (document.elementsFromPoint && document.elementsFromPoint(cx, cy)) || []
    for (const n of stack) {
      if (n === target || target.contains(n) || n.contains(rows[0])) continue
      const cs = getComputedStyle(n)
      if (!cs.backgroundColor || /rgba\(0, 0, 0, 0\)|transparent/.test(cs.backgroundColor)) continue
      if (Number.parseFloat(cs.opacity) < 0.05) continue   // 正在淡出的遮罩不算（自己的加载遮罩）
      if (cs.position === 'static' && cs.zIndex === 'auto') continue
      const cls = (typeof n.className === 'string' ? n.className : '').trim().slice(0, 60)
      return { tag: n.tagName.toLowerCase(), cls, bg: cs.backgroundColor,
               pos: cs.position, z: cs.zIndex, pe: cs.pointerEvents,
               size: `${Math.round(n.getBoundingClientRect().width)}x${Math.round(n.getBoundingClientRect().height)}` }
    }
    return null
  })()
  // 伪元素遮罩：夜间/护眼类注入常用 body::after 铺一层，elementsFromPoint 看不见伪元素，
  // 只能直接读伪元素的计算样式：定位脱离文档流 + 不透明背景 + 尺寸盖过半屏就算。
  const pseudoCover = (() => {
    for (const n of [document.documentElement, document.body, el, rows[0], nameEl].filter(Boolean)) {
      for (const pename of ['::before', '::after']) {
        const cs = getComputedStyle(n, pename)
        if (!cs || !cs.content || cs.content === 'none') continue
        if (/rgba\(0, 0, 0, 0\)|transparent/.test(cs.backgroundColor)) continue
        if (cs.position !== 'fixed' && cs.position !== 'absolute') continue
        const w = Number.parseFloat(cs.width) || 0
        const h = Number.parseFloat(cs.height) || 0
        if (w < innerWidth * 0.5 || h < innerHeight * 0.5) continue
        return { sel: `${(n.tagName || '').toLowerCase()}${pename}`, bg: cs.backgroundColor,
                 pos: cs.position, z: cs.zIndex, size: `${Math.round(w)}x${Math.round(h)}`,
                 content: cs.content.slice(0, 24) }
      }
    }
    return null
  })()

  // 祖先链上的绘制级属性：合成层（will-change/transform）、backdrop-filter、contain、
  // content-visibility 在某些显卡驱动上会「只画层不画字」。它们不在 .fp-name 上，
  // paint 看不见，只能一行行往上量。
  const ancestors = []
  for (let n = nameEl || rows[0]; n && n !== document.body; n = n.parentElement) {
    const a = getComputedStyle(n)
    const bits = []
    if (a.mixBlendMode && a.mixBlendMode !== 'normal') bits.push(`blend:${a.mixBlendMode}`)
    if (a.filter && a.filter !== 'none') bits.push(`filter:${a.filter}`)
    if (a.backdropFilter && a.backdropFilter !== 'none') bits.push(`backdrop:${a.backdropFilter}`)
    if (a.willChange && a.willChange !== 'auto') bits.push(`will-change:${a.willChange}`)
    if (a.contain && a.contain !== 'none') bits.push(`contain:${a.contain}`)
    if (a.contentVisibility && a.contentVisibility !== 'visible') bits.push(`content-visibility:${a.contentVisibility}`)
    if (a.transform && a.transform !== 'none') bits.push(`transform:${a.transform}`)
    if (Number.parseFloat(a.opacity) < 1) bits.push(`opacity:${a.opacity}`)
    if (a.visibility !== 'visible') bits.push(`visibility:${a.visibility}`)
    if (bits.length) {
      const cls = (typeof n.className === 'string' && n.className.trim().split(' ')[0]) || n.tagName.toLowerCase()
      ancestors.push(`${cls}{${bits.join(';')}}`)
    }
    if (ancestors.length >= 6) break
  }

  const bad = []
  const warn = []
  if (paint) {
    if (paint.runW === 0 && paint.cellW > 8) { warn.push('文字未绘制（run 宽度 0）'); bad.push(`字体 { font-size: ${paint.fs}; font-family: ${paint.fam} }`, `document.fonts.check: ${document.fonts && document.fonts.check ? document.fonts.check(paint.fs + ' ' + paint.fam) : 'n/a'}`) }
    if (paint.fill && paint.fill === paint.bg) { warn.push('文字颜色与背景色相同'); bad.push(`前景 ${paint.fill} == 背景 ${paint.bg}`) }
    if (/rgba\(0, 0, 0, 0\)|transparent/.test(paint.fill)) { warn.push('text-fill-color 透明'); bad.push(`-webkit-text-fill-color: ${paint.fill}; color: ${paint.color}`) }
  }
  if (paint) {
    if (paint.vis !== 'visible') { warn.push(`文字 visibility:${paint.vis}`); bad.push(`.fp-name { visibility: ${paint.vis} }`) }
    if (Number.parseFloat(paint.op) === 0) { warn.push('文字 opacity:0'); bad.push(`.fp-name { opacity: ${paint.op} }`) }
    if (paint.blend && paint.blend !== 'normal') { warn.push(`mix-blend-mode:${paint.blend}`); bad.push(`.fp-name { mix-blend-mode: ${paint.blend} }` + ` 背景 ${paint.bg}`) }
    if (paint.filter && paint.filter !== 'none') { warn.push(`filter:${paint.filter}`); bad.push(`.fp-name { filter: ${paint.filter} }`) }
    if (paint.clip && paint.clip !== 'none') { warn.push(`clip-path 裁掉了文字`); bad.push(`.fp-name { clip-path: ${paint.clip} }`) }
    if (/-[0-9]{3,}px/.test(paint.indent) || /-[0-9]/.test(paint.ls)) { warn.push('文字被 indent/letter-spacing 推出单元格'); bad.push(`.fp-name { text-indent: ${paint.indent}; letter-spacing: ${paint.ls} }`) }
    // 上一版只量了 run 的宽度：宽度正常、行高塌成 0 或被基线推出裁剪框，照样看不见字。
    if (paint.runH === 0) { warn.push('文字 run 高度 0（行高塌陷 / 字体没有字形）'); bad.push(`.fp-name { font-size: ${paint.fs}; line-height: ${paint.lineH}; runH: 0; cellH: ${paint.cellH} }`) }
    if (paint.runH > 0 && (paint.runBottomGap < -2 || paint.runTop > paint.cellH)) { warn.push('文字落在单元格裁剪框外'); bad.push(`.fp-name { overflow: ${paint.overflow}; line-height: ${paint.lineH}; cellH: ${paint.cellH}; runTop: ${paint.runTop}; runBottomGap: ${paint.runBottomGap} }`) }
    if (paint.cv && paint.cv !== 'visible' && paint.cv !== 'n/a') { warn.push(`content-visibility:${paint.cv}（会整块跳过绘制）`); bad.push(`.fp-name { content-visibility: ${paint.cv} }`) }
    if (paint.fonts && paint.fonts.latin === 0) { warn.push('canvas 也量不出文字宽度：浏览器字体光栅整体失效'); bad.push(`canvas measureText: ${JSON.stringify(paint.fonts)}`) }
    // 字被压窄（现场：同一行 runW 从 105 变成 25）：DOM 与 canvas 量同一段文字，谁窄一目了然
    if (paint.domSample && paint.domSample.err) { warn.push(`DOM 对照探针失败：${paint.domSample.err}`) }
    if (paint.fonts && paint.domSample && typeof paint.domSample.w === 'number') {
      const ratio = paint.fonts.sample ? Math.round((paint.domSample.w / paint.fonts.sample) * 100) / 100 : null
      if (ratio !== null && ratio < 0.6) {
        warn.push(`同一段文字 DOM 只有 canvas 的 ${Math.round(ratio * 100)}% 宽：字距被 CSS 压掉或字体被替换`)
        bad.push(`DOM 样本 { width: ${paint.domSample.w}, 内联样式, 12px system-ui }`,
                 `canvas 样本 { width: ${paint.fonts.sample} }`,
                 `.fp-name { font-stretch: ${paint.fonts.stretch}; font-feature-settings: ${paint.fonts.feat}; font-variation-settings: ${paint.fonts.var}; word-spacing: ${paint.fonts.ws}; font-weight: ${paint.fonts.weight}; font-family: ${paint.fam} }`)
      }
      if (paint.domSample.w < 12) { warn.push('连内联样式的对照文字都量不出宽度：浏览器字体渲染整体坏了'); bad.push(`内联对照样本 width: ${paint.domSample.w}（应为 ~60）`) }
    }
  }
  // 祖先上的 content-visibility / visibility 会让整棵子树不绘制，行盒却仍在（几何自检看不出来）
  if (ancestors.some((a) => /content-visibility|visibility:hidden/.test(a))) {
    warn.push('祖先上有跳过绘制的属性（content-visibility / visibility:hidden）')
    bad.push(...ancestors)
  }
  if (cover || pseudoCover) {
    warn.push(pseudoCover ? '有伪元素铺在页面文字上' : '有元素盖在列表文字上')
    if (pseudoCover) bad.push(`伪元素 ${pseudoCover.sel} { content: ${pseudoCover.content}; background: ${pseudoCover.bg}; position: ${pseudoCover.pos}; z-index: ${pseudoCover.z}; size: ${pseudoCover.size} }`)
  }
  if (cover) { bad.push(`覆盖层 <${cover.tag} class="${cover.cls}"> { background: ${cover.bg}; position: ${cover.pos}; z-index: ${cover.z}; pointer-events: ${cover.pe}; size: ${cover.size} }`) }
  if (pitch > 34) { bad.push(...findRowStyleCulprits(rows[0], box.height, pitch)); warn.push('行距被外部样式撑高') }
  if (kids.length < want) {
    warn.push(`行内单元格缺失 ${kids.length}/${want}`)
    bad.push(`首个行盒 HTML：${rows[0].outerHTML.slice(0, 200)}`)
  }
  if (hidden.length) { warn.push(`行内 ${hidden.length} 个单元格被隐藏`); bad.push(...hidden) }
  // 单元格都在、文本却是空的 → 不是样式问题，是数据字段缺失，把首条数据原样带出来。
  if (kids.length >= want && !rows[0].textContent.trim()) {
    warn.push('行内无文本（疑似数据字段缺失）')
    try { bad.push(`首条数据：${JSON.stringify(fpShownLast.value[0]).slice(0, 200)}`) } catch { bad.push('首条数据无法序列化') }
  }
  if (warn.length) {
    bad.push(`列表计算样式 { display: ${getComputedStyle(el).display}; visibility: ${getComputedStyle(el).visibility} }`, `行计算样式 { display: ${getComputedStyle(rows[0]).display}; visibility: ${getComputedStyle(rows[0]).visibility}; color: ${getComputedStyle(rows[0]).color}; font-size: ${getComputedStyle(rows[0]).fontSize} }`)
  }
  listBox.bad = bad.slice(0, 8)
  listBox.warn = warn.join('、')
  // 一键复制的完整现场报告：远程排障时「你截个图」不如「把这段贴我」
  listBox.report = JSON.stringify({
    t: new Date().toISOString(), mid: props.mid, path: fpPath.value,
    ua: navigator.userAgent.slice(0, 140), dpr: window.devicePixelRatio,
    items: fpShownLast.value.length,
    geo: { pitch: listBox.rowH, rows: listBox.rows, cells: listBox.cells },
    paint, ancestors, cover, pseudoCover, hidden, foreign: foreignStyles(),
    warn: listBox.warn || '（自检无异常：DOM/几何/颜色/绘制都正常）',
  }, null, 1)
  if (bad.length && console.warn) {
    const tag = `${kids.length}/${want}|${Math.round(pitch)}`
    if (tag !== lastBadTag) { lastBadTag = tag; console.warn('[FilePanel] 行渲染自检：', listBox.warn, '\n', rows[0]) }
  } else if (!bad.length) lastBadTag = ''
}
let lastBadTag = ''
let listRO = null
// 布局被动过也要重算：外部样式表 / 扩展注入 <style>、html 上的 class 变化都可能改行距，
// 而这些不会改变列表自身尺寸（例如 grid 1fr：行盒没变、行距变了），所以额外监听 head 与 html。
let listMO = null
let measureRAF = 0
const remeasure = () => {
  if (measureRAF) return
  measureRAF = requestAnimationFrame(() => { measureRAF = 0; measureList() })
}
watch([() => fpShownLast.value.length, () => props.active, fpShowHidden], () => nextTick(measureList))
onMounted(() => {
  loadPrefs()
  window.addEventListener('click', closeMenu)
  window.addEventListener('click', closeLbMenu)
  window.addEventListener('keydown', onGlobalKey)
  measureList()
  listRO = new ResizeObserver(remeasure)        // 窗口/分屏尺寸变化 → 每屏行数跟着变
  if (listEl.value) listRO.observe(listEl.value)
  listMO = new MutationObserver(remeasure)
  if (listEl.value) listMO.observe(listEl.value, { childList: true, subtree: true, attributeFilter: ['class', 'style'] })
  listMO.observe(document.head, { childList: true, subtree: true, characterData: true })
  listMO.observe(document.documentElement, { attributes: true, attributeFilter: ['class', 'style', 'lang', 'dir'] })
})
onBeforeUnmount(() => { listRO?.disconnect(); listMO?.disconnect(); if (measureRAF) cancelAnimationFrame(measureRAF) })

// ---------------- 格式化 ----------------
function fmtSize(n) {
  if (n == null) return ''
  if (n < 1024) return `${n} B`
  if (n < 1024 ** 2) return `${(n / 1024).toFixed(1)} KB`
  if (n < 1024 ** 3) return `${(n / 1024 ** 2).toFixed(1)} MB`
  if (n < 1024 ** 4) return `${(n / 1024 ** 3).toFixed(2)} GB`
  return `${(n / 1024 ** 4).toFixed(2)} TB`
}
function fmtTime(ts) {
  if (!ts) return ''
  const d = new Date(ts * 1000)
  const p = (x) => String(x).padStart(2, '0')
  return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())} ${p(d.getHours())}:${p(d.getMinutes())}`
}
const TYPE_CN = {
  directory: '目录', 'regular file': '普通文件', 'regular empty file': '空文件',
  'symbolic link': '符号链接', socket: '套接字', 'block special file': '块设备',
  'character special file': '字符设备', fifo: '命名管道',
}
function cnType(t) { return TYPE_CN[t] || t || '' }
// 后端 listdir_attr 走的是 lstat：符号链接的 size 是「链接串长度」（bin→usr/bin = 7 B），
// 直接显示会让人以为「这个文件只有 7 字节」。所以标记成链接，真实目标去属性里看。
function isLinkOf(e) { return ((e.mode || 0) & 0o170000) === 0o120000 }

function rowTitle(e) {
  if (isLinkOf(e)) return `${e.name}：符号链接${e.link_target ? ' → ' + e.link_target : ''}（点开跟随目标）；大小列的字节数是链接串本身，不是内容`
  return `${e.name}（${e.is_dir ? '目录' : '文件'}，右键更多操作）`
}


// 换主机时由父组件调用：路径/列表/缓存全部作废（du 缓存是按路径的，跨主机必然错）
function fpReset() {
  fpPath.value = '/'
  fpCols.value = []
  fpQuery.value = ''
  fpSideEntry.value = null
  for (const k of Object.keys(duCache)) delete duCache[k]
}

defineExpose({ reload: () => fpGoCols(fpPath.value), reset: fpReset, path: () => fpPath.value })
</script>

<template>
  <div class="fmp" :class="{ wide }" @contextmenu.prevent="openMenu($event, null)">
    <div class="fp-bar">
      <el-input v-model="fpPath" size="small" placeholder="/root" @keyup.enter="fpGo(fpPath)" />
      <el-button size="small" @click="fpUp" title="上一级目录">上级</el-button>
      <el-button size="small" @click="fpGo(fpPath)" title="跳转到输入框里的路径（或按回车）">进入</el-button>
      <el-button size="small" @click="fpReloadLast" title="重新读取当前列">刷新</el-button>
      <el-button size="small" :type="markOf(fpPath.value || '/')?.starred ? 'warning' : 'default'"
                 :plain="!markOf(fpPath.value || '/')?.starred"
                 @click="markToggleStar(fpPath.value || '/', 1)"
                 :title="(markOf(fpPath.value || '/')?.starred ? '取消收藏' : '收藏') + '当前目录（存服务器，跨设备共享）'">
        <el-icon><Star /></el-icon>
      </el-button>
    </div>
    <div class="fp-crumb">
      <button class="fp-crumb-seg" @click="fpCdRoot" title="根目录">/</button>
      <template v-for="(c, i) in fpCrumb()" :key="c.path">
        <span v-if="i > 0" class="fp-crumb-sep">/</span>
        <button class="fp-crumb-seg" @click="fpGo(c.path)">{{ c.name }}</button>
      </template>
      <span class="fp-crumb-sp" />
    </div>
    <div class="fp-search">
      <el-input v-model="fpQuery" size="small" clearable :prefix-icon="Search" placeholder="过滤当前列；回车＝递归搜本目录"
               @keyup.enter="fpRunSearch(fpPath)" />
      <el-button size="small" text class="fp-tb" :title="fpShowHidden ? '当前显示隐藏文件（以 . 开头）' : '当前隐藏以 . 开头的文件'"
                 @click="fpToggleHidden">{{ fpShowHidden ? '含隐藏' : '隐藏文件' }}</el-button>
      <el-button size="small" text class="fp-tb" title="显示/隐藏右侧预览窗（空格 = 全屏预览）"
                 @click="fpSideOn = !fpSideOn; savePrefs()">{{ fpSideOn ? '隐藏预览' : '预览窗' }}</el-button>
      <el-select v-model="fpTagFilter" size="small" class="fp-tag-filter" placeholder="标签筛选" clearable
                 title="按标签/收藏浏览该主机全部被标记的路径（查服务器库，不扫盘）">
        <el-option label="★ 收藏" value="star" />
        <el-option v-for="c in TAG_ORDER" :key="c" :value="c" :label="TAG_LABEL[c]" :disabled="!(fpMarkedByColor[c] || []).length">
          <i class="fp-mk-dot" :style="{ background: TAG_COLORS[c] }" style="margin-right:6px" />{{ TAG_LABEL[c] }}<span class="dim">{{ fpMarkedByColor[c] ? ' · ' + fpMarkedByColor[c].length : '' }}</span>
        </el-option>
      </el-select>
    </div>
    <div class="fp-actions">
      <el-button size="small" type="primary" plain :loading="fpUploading > 0" @click="pickFiles()">
        上传{{ fpUploading ? `（${fpUploading}）` : '' }}
      </el-button>
      <el-button size="small" @click="fpMkdir">新建目录</el-button>
      <el-button size="small" @click="fpArchive(null)">打包当前目录</el-button>
      <el-button size="small" @click="fpReloadLast">刷新列</el-button>
      <el-button size="small" :type="fpFlat ? 'primary' : 'default'" :plain="fpFlat"
                 title="把当前目录（含子目录）的全部文件拉平成一张表，默认按修改时间最新在前" @click="fpToggleFlat">穿透文件夹</el-button>
      <el-button size="small" title="在当前目录（含全部子目录）递归搜索文件名。远端 8s 硬超时、前 300 条封顶；扫不完会如实标注，可一键续搜 30s" @click="fpRunSearch(fpPath)">搜本目录</el-button>
      <el-button size="small" title="从 / 递归搜索文件名（含 /mnt/k 等网络挂载——实测 SMB 8 秒约 2.4 万条目，全盘大概率只出部分结果，会如实标注）" @click="fpRunSearch('/')">从根搜索</el-button>
      <el-button size="small" title="从 / 递归搜索文件名（含 /mnt/k 等网络挂载——实测 SMB 8 秒约 2.4 万条目，全盘大概率只出部分结果，会如实标注）" @click="fpRunSearch('/')">从根搜索</el-button>
      <el-button size="small" title="SpaceSniffer 式磁盘占用图：方块面积=大小，点块进目录，找大文件元凶" @click="fpDuOn = true">磁盘占用</el-button>
      <input ref="fileInput" type="file" multiple style="display:none" @change="onFilesPicked" />
    </div>
    <div v-if="fpUploading > 0" class="fp-up-progress">
      <span class="fp-up-label" :title="fpUploadName">{{ fpUploadPos ? `${fpUploadPos} · ` : '' }}{{ fpUploadName }}</span>
      <el-progress :percentage="fpUploadProgress" :stroke-width="8" class="fp-up-bar" />
    </div>

    <!-- Finder 列视图：点目录向右开列；单击文件右栏就地预览；双击/Enter 打开，空格全屏 -->
    <div class="fp-main">
      <!-- ============ 左侧栏：收藏与标签（Finder 常驻侧栏，可折叠记忆） ============ -->
      <div v-if="fpSbOn" class="fp-sb" @contextmenu.prevent="openMenu($event, null)">
        <div class="fp-sb-head">
          <span>收藏与标签</span>
          <el-icon class="fp-sb-fold" title="收起侧栏" @click="fpSbOn = false; savePrefs()"><Fold /></el-icon>
        </div>
        <el-input v-model="fpSbQ" size="small" class="fp-sb-q" clearable placeholder="搜标签与收藏…" :prefix-icon="Search" />
        <template v-if="!fpSbQ.trim()">
          <div v-if="fpMarkedStar.length" class="fpm-item tag" :class="{ on: fpTagFilter === 'star' }"
               @click="fpTagFilter = fpTagFilter === 'star' ? '' : 'star'">
            <i class="fpm-star-lead lead">★</i><span class="fpm-nm">收藏</span>
            <span class="fpm-n">{{ fpMarkedStar.length }}</span>
          </div>
          <div v-for="c in fpTagUsed" :key="c" class="fpm-item tag" :class="{ on: fpTagFilter === c }"
               @click="fpTagFilter = fpTagFilter === c ? '' : c">
            <i class="fpm-tagdot lead" :style="{ background: TAG_COLORS[c] }" />
            <span class="fpm-nm">{{ TAG_LABEL[c] }}</span>
            <span class="fpm-n">{{ fpMarkedByColor[c].length }}</span>
          </div>
          <div v-if="!fpMarkedStar.length && !fpTagUsed.length" class="fpm-empty">右键文件/目录 → 收藏或选颜色，即出现于此。★收藏也是一种标签</div>
        </template>
        <template v-else>
          <div v-for="[p, m] in fpSbHits" :key="p" class="fpm-item" :title="m.note ? p + ' · ' + m.note : p" @click="fpTagGoPath(p)">
            <i v-if="m.color" class="fpm-tagdot lead" :style="{ background: TAG_COLORS[m.color] }" />
            <i v-else-if="m.starred" class="fpm-star-lead lead">★</i>
            <span class="fpm-nm">{{ p === '/' ? '/' : baseOf(p) }}</span>
            <span class="fp-sb-loc dim mono" :title="p">{{ p.slice(0, p.lastIndexOf('/')) || '/' }}</span>
          </div>
          <div v-if="!fpSbHits.length" class="fpm-empty">标签与收藏里无匹配</div>
        </template>
      </div>
      <div v-else class="fp-sb-rail" title="展开收藏与标签侧栏" @click="fpSbOn = true; savePrefs()">
        <el-icon><Expand /></el-icon>
      </div>
      <div class="fp-stage">
      <DuTreemap v-if="fpDuOn" :db-id="props.dbId" :path="fpPath" @close="fpDuOn = false" @preview="duPreview" @nav="fpDuNav" />
      <div v-if="fpFlat && !fpDuOn" class="fp-flat">
        <div class="fp-flat-head">
          <span class="fp-flat-title" :title="fpSearch ? fpSearch.root : fpFlatData.path">
            {{ fpSearch ? '搜索「' + fpSearch.q + '」 · ' + (fpSearch.root === '/' ? '从根目录' : fpSearch.root) : '穿透 · ' + fpFlatData.path }}
          </span>
          <button class="fp-flat-sort" :class="{ on: fpFlatSort === 'rel' }" @click="fpFlatSortBy('rel')">名称{{ fpFlatSort === 'rel' ? (fpFlatAsc ? ' ↑' : ' ↓') : '' }}</button>
          <button class="fp-flat-sort" :class="{ on: fpFlatSort === 'size' }" @click="fpFlatSortBy('size')">大小{{ fpFlatSort === 'size' ? (fpFlatAsc ? ' ↑' : ' ↓') : '' }}</button>
          <button class="fp-flat-sort" :class="{ on: fpFlatSort === 'time' }" @click="fpFlatSortBy('time')">修改{{ fpFlatSort === 'time' ? (fpFlatAsc ? ' ↑' : ' ↓') : '' }}</button>
          <span class="fp-flat-sp" />
          <span v-if="!fpFlatBusy" class="fp-flat-count">
            {{ fpSearch && fpSearch.partial ? `前 ${fpFlatData.items.length} 条 · ${fpSearch.t}s 内未扫完（部分结果，可续搜或缩小范围）` : `共 ${fpFlatData.items.length} 个文件` }}
          </span>
          <el-button v-if="fpSearch && fpSearch.partial && fpSearch.t < 30" size="small" text :loading="fpFlatBusy" @click="fpRunSearch(fpSearch.root, 30)">继续搜索（30s）</el-button>
          <el-button size="small" text :loading="fpFlatBusy" @click="fpSearch ? fpRunSearch(fpSearch.root, fpSearch.t) : fpLoadFlat">{{ fpSearch ? '重新搜索' : '重新拉平' }}</el-button>
        </div>
        <div v-if="fpFlatBusy && !fpFlatData.items.length" class="fp-col-note dim">{{ fpSearch ? `正在搜索「${fpSearch.q}」（远端硬超时 ${fpSearch.t}s；网络挂载点慢，扫不完会标注部分）…` : '正在穿透目录（深目录需数秒，按时间取最新前 ' + fpFlatData.limit + ' 条）…' }}</div>
        <div v-if="fpFlatErr" class="fp-empty">{{ fpFlatErr }}</div>
        <div class="fp-flat-list">
          <div v-for="r in fpFlatSorted" :key="r.rel" class="fp-flat-row" :class="{ sel: fpFlatSel === r.rel }"
               :title="fpFlatFull(r)" @click="fpFlatPick(r)" @dblclick="fpFlatOpen(r)">
            <img v-if="thumbKindOf(baseOf(r.rel))" class="fp-thumb" loading="lazy" draggable="false"
                 :src="thumbUrlRaw(baseOf(r.rel), fpFlatBase(r), r.mtime)" @error="$event.target.src = thumbFail({ name: baseOf(r.rel) })" />
            <span class="fp-flat-nm"><i class="fp-flat-dir">{{ dirOf(r.rel) }}</i><b class="fp-flat-base">{{ baseOf(r.rel) }}</b></span>
            <span class="fp-flat-size">{{ fmtSize(r.size) }}</span>
            <span class="fp-flat-time">{{ fmtTime(r.mtime) }}</span>
          </div>
        </div>
        <div v-if="!fpFlatBusy && fpFlatData.items.length >= fpFlatData.limit" class="fp-col-note dim">
          仅显示按{{ fpFlatSort === 'time' ? '修改时间' : fpFlatSort === 'size' ? '大小' : '名称' }}排序的前 {{ fpFlatData.limit }} 条；进入子目录再穿透可缩小范围
        </div>
      </div>
      <div v-if="!fpFlat && !fpDuOn" class="fp-cols" ref="listEl">
        <div v-for="(col, ci) in fpCols" :key="col.path" class="fp-col" :class="{ cur: ci === fpActiveCol }">
          <div class="fp-col-scroll">
            <div v-if="col.loading && !col.entries.length" class="fp-col-note dim">加载中…</div>
            <div v-for="e in colShown(col, ci === fpCols.length - 1).slice(col.win || 0, (col.win || 0) + FP_COL_MAX)" :key="e.name" class="fp-row"
                 :class="{ dir: e.is_dir, link: isLinkOf(e), sel: col.sel && col.sel.name === e.name, ['t-' + (markOf(fpJoin(col.path, e.name))?.color || '')]: !!markOf(fpJoin(col.path, e.name))?.color }"
                 :title="rowTitle(e)" @click="fpPick(ci, e)" @dblclick="fpActivate(ci, e)"
                 @contextmenu.stop.prevent="openMenu($event, e, col.path)">
              <img v-if="thumbKindOf(e.name)" class="fp-thumb" :src="thumbUrlRaw(e.name, col.path, e.mtime)" loading="lazy" draggable="false"
                   :title="e.name" @error="$event.target.src = thumbFail(e)" />
              <el-icon v-else class="fp-ico"><Folder v-if="e.is_dir" /><Link v-else-if="isLinkOf(e)" /><Document v-else /></el-icon>
              <i v-if="markOf(fpJoin(col.path, e.name))?.starred" class="fp-star-mini">★</i>
              <span class="fp-name">{{ e.name }}</span>
              <i v-if="markOf(fpJoin(col.path, e.name))?.color" class="fp-dot" :style="{ background: TAG_COLORS[markOf(fpJoin(col.path, e.name)).color] }" />
              <i v-if="e.link_target" class="fp-link-to" :title="e.link_target">→ {{ e.link_target }}</i>
              <span v-if="e.is_dir" class="fp-chev">›</span>
            </div>
            <div v-if="col.err" class="fp-empty">{{ col.err }}</div>
            <div v-else-if="!col.loading && !colShown(col, ci === fpCols.length - 1).length" class="fp-empty">
              {{ ci === fpCols.length - 1 && fpQuery ? '无匹配（过滤只作用于当前列）' : '空目录（可能有隐藏文件）' }}
            </div>
            <div v-if="colShown(col, ci === fpCols.length - 1).length > FP_COL_MAX" class="fp-col-note dim">
              本列仅渲染前 {{ FP_COL_MAX }} 项 · 用过滤框收窄
            </div>
          </div>
        </div>
      </div>
      <div v-if="fpSideOn" class="fp-resizer" @mousedown="sideDragStart" @dblclick="fpSideW = 300; savePrefs()"
           title="拖动调整预览窗宽度（双击复位）"></div>
      <div v-if="fpTagFilter" class="fp-drawer" :style="{ height: fpDrawerH + 'px' }">
        <div class="fp-drawer-grip" title="拖动调高 · 双击关闭" @mousedown="drawerDragStart" @dblclick="fpTagFilter = ''"></div>
        <div class="fp-tagview">
        <div class="fp-tv-head">
          <b>标签浏览</b><span class="dim"> · {{ fpTagFilterLabel }} · 该主机共 {{ fpTagRows.length }} 项</span>
          <el-input v-model="fpTagQ" size="small" class="fp-tv-q" placeholder="标签内搜索…" clearable />
          <span class="fp-flat-sp" />
          <el-button size="small" text @click="fpTagFilter = ''">关闭</el-button>
        </div>
        <div v-if="!fpTagRows.length" class="fp-col-note dim">该标签下还没有标记：右键任意文件/目录 → 选颜色</div>
        <div class="fp-flat-list">
          <div v-for="r in fpTagRows" :key="r.path" class="fp-flat-row" :title="r.note || r.path" @click="fpTagGo(r)">
            <span class="fp-flat-nm">
              <i v-if="r.color" class="fp-mk-dot" :style="{ background: TAG_COLORS[r.color] }" />
              <b class="fp-flat-base">{{ r.name }}</b>
              <i v-if="r.starred" class="fp-star-mini">★</i>
            </span>
            <span class="fp-tv-loc dim mono" :title="r.dir">{{ r.dir }}</span>
            <span class="fp-flat-time">{{ r.note ? r.note.slice(0, 24) : '' }}</span>
          </div>
        </div>
      </div>
      </div>
      </div><!-- /fp-stage -->
      <div v-if="fpSideOn" class="fp-side" :style="{ flexBasis: fpSideW + 'px' }">
        <div v-if="!fpSideEntry" class="dim fp-side-empty">点选文件即在此预览<br />图片 / 视频 / 音频 / 文本就地显示，不再弹窗</div>
        <template v-else>
          <div class="fp-side-name" :title="fpSideEntry.entry.name">{{ fpSideEntry.entry.name }}</div>
          <div class="fp-side-meta dim mono">
            <template v-if="fpSideEntry.entry.is_dir">目录 · {{ fmtTime(fpSideEntry.entry.mtime) }}</template>
            <template v-else>{{ fmtSize(fpSideEntry.entry.size) }} · {{ fmtTime(fpSideEntry.entry.mtime) }}<template v-if="fpSideRows"> · {{ (fpSideText && fpSideText.truncated ? '≈' : '') + fpSideRows.length }} 行</template></template>
            <span v-if="isLinkOf(fpSideEntry.entry)"> · 符号链接（点开跟随）</span>
          </div>
          <div v-if="fpSideBig" class="dim">文件过大（{{ fmtSize(fpSideEntry.entry.size) }}），不自动加载 · 用下方下载</div>
          <div v-else-if="sideKind === 'image'" class="fp-side-imgwrap" title="点击放大" @click="fpPreviewOf(fpSideEntry.entry, fpSideEntry.base)">
            <img :src="sideUrl" :alt="fpSideEntry.entry.name" />
          </div>
          <video v-else-if="sideKind === 'video'" :src="sideUrl" controls muted />
          <audio v-else-if="sideKind === 'audio'" :src="sideUrl" controls />
          <div v-else-if="sideKind === 'text'" class="fp-side-text" @scroll.passive="sideTocScroll">
            <div v-if="fpSideText && fpSideText.busy" class="dim">读取中…</div>
            <div v-else-if="fpSideText && fpSideText.error" class="dim">读取失败：{{ fpSideText.error }}</div>
            <template v-else-if="fpSideText">
              <div v-if="fpSideIsMd" class="fp-mdseg">
                <button :class="{ on: fpMdView }" @click="fpMdView = true">渲染</button>
                <button :class="{ on: !fpMdView }" @click="fpMdView = false">源码</button>
                <button v-if="fpMdView" :class="{ on: tocOn }" title="目录显示/隐藏" @click="tocOn = !tocOn">☰</button>
              </div>
              <nav v-if="fpSideIsMd && fpMdView && tocOn && sideTocShow.length > 1" class="fp-toc">
                <div v-for="it in sideTocShow" :key="it.id" v-show="!it.hidden"
                     class="fp-toc-it" :class="{ cur: mdToc.side.cur === it.id }"
                     :style="{ paddingLeft: (it.lvl - 1) * 12 + 6 + 'px' }" @click="tocJump(mdToc.side, it)">
                  <span v-if="it.kids" class="fp-toc-ar" :class="{ col: mdToc.side.collapsed[it.id] }"
                        @click.stop="mdToc.side.collapsed[it.id] = !mdToc.side.collapsed[it.id]">▾</span>
                  <span v-else class="fp-toc-ar-ph"></span>
                  <span class="fp-toc-tx" :title="it.text">{{ it.text }}</span>
                </div>
              </nav>
              <div v-if="fpSideIsMd && fpMdView" class="fp-md" v-html="fpSideMdHtml"></div>
              <pre v-else class="fp-side-pre" :style="{ '--lww': (fpSideRows ? String(fpSideRows.length).length : 2) + 'ch' }"><span v-for="(row, i) in fpSideRows || []" :key="i" class="lrow"><span class="ln">{{ i + 1 }}</span><span class="lc" v-html="row || '<br>'"></span></span><span v-if="fpSideText && fpSideText.truncated" class="dim">…（截断至 200KB，全文用下载）</span></pre>
            </template>
          </div>
          <div v-else-if="fpSideEntry.entry.is_dir" class="dim">
            <template v-if="duCache[fpJoin(fpSideEntry.base, fpSideEntry.entry.name)] != null">占用 {{ fmtMB(duCache[fpJoin(fpSideEntry.base, fpSideEntry.entry.name)]) }}</template>
            <template v-else>目录：点开进入 · 右键可打包 / 计算大小</template>
          </div>
          <div v-else class="dim">此类型不提供内联预览</div>
          <div class="fp-side-info">
            <div><i>类型</i><span>{{ fpSideEntry.entry.is_dir ? '目录' : (isLinkOf(fpSideEntry.entry) ? '符号链接' : (sideKind || '文件')) }}</span></div>
            <div v-if="!fpSideEntry.entry.is_dir"><i>大小</i><span class="mono" :title="fpSideStat && fpSideStat.data && fpSideStat.data.size != null ? fpSideStat.data.size.toLocaleString() + ' B' : null">{{ fmtSize(fpSideEntry.entry.size) }}</span></div>
            <div v-if="fpSideEntry.entry.mtime"><i>修改</i><span class="mono" :title="fmtTime(fpSideEntry.entry.mtime)">{{ tShort(fmtTime(fpSideEntry.entry.mtime)) }}</span></div>
            <template v-if="!(fpSideStat && fpSideStat.data)">
              <div><i>权限</i><span class="mono">{{ modeText(fpSideEntry.entry) }}</span></div>
              <div v-if="fpSideEntry.entry.uid != null"><i>属主</i><span class="mono">{{ fpSideEntry.entry.uid }}/{{fpSideEntry.entry.gid }}</span></div>
            </template>
            <div v-if="markOf(fpJoin(fpSideEntry.base, fpSideEntry.entry.name))"><i>标签</i><span>
              <i v-if="markOf(fpJoin(fpSideEntry.base, fpSideEntry.entry.name)).color" class="fp-mk-dot"
                 :style="{ background: TAG_COLORS[markOf(fpJoin(fpSideEntry.base, fpSideEntry.entry.name)).color] }" />
              {{ markOf(fpJoin(fpSideEntry.base, fpSideEntry.entry.name)).color ? TAG_LABEL[markOf(fpJoin(fpSideEntry.base, fpSideEntry.entry.name)).color] : '' }}
              <template v-if="markOf(fpJoin(fpSideEntry.base, fpSideEntry.entry.name)).starred">★ 收藏</template>
              <template v-if="markOf(fpJoin(fpSideEntry.base, fpSideEntry.entry.name)).note"> · {{ markOf(fpJoin(fpSideEntry.base, fpSideEntry.entry.name)).note }}</template>
            </span></div>
            <div v-if="fpSideEntry.entry.link_target"><i>指向</i><span class="mono" style="word-break:break-all">{{ fpSideEntry.entry.link_target }}</span></div>
            <template v-if="fpSideStat && fpSideStat.data">
              <div v-if="fpSideStat.data.atime"><i>访问</i><span class="mono" :title="fpSideStat.data.atime">{{ tShort(fpSideStat.data.atime) }}</span></div>
              <div v-if="fpSideStat.data.ctime"><i>变更</i><span class="mono" :title="fpSideStat.data.ctime">{{ tShort(fpSideStat.data.ctime) }}</span></div>
              <div v-if="fpSideStat.data.mode_symbolic"><i>权限</i><span class="mono" :title="'八进制 ' + fpSideStat.data.mode_octal">{{ fpSideStat.data.mode_symbolic }}</span></div>
              <div v-if="fpSideStat.data.user || fpSideStat.data.group"><i>属主</i><span class="mono">{{ fpSideStat.data.user || fpSideStat.data.uid }} / {{ fpSideStat.data.group || fpSideStat.data.gid }}</span></div>
              <div v-if="fpSideStat.data.inode"><i>inode</i><span class="mono" :title="fpSideStat.data.nlink ? '硬链 ' + fpSideStat.data.nlink : null">{{ fpSideStat.data.inode }}</span></div>
              <div class="full"><i>路径</i><span class="mono" style="word-break:break-all">{{ fpSideStat.data.path }}</span></div>
            </template>
          </div>
          <div class="fp-side-ops">
            <el-button v-if="sideKind" size="small" @click="fpPreviewOf(fpSideEntry.entry, fpSideEntry.base)">⛶ 全屏</el-button>
            <el-button v-if="!fpSideEntry.entry.is_dir" size="small" @click="fpDownload(fpSideEntry.entry, fpSideEntry.base)">下载</el-button>
            <el-button v-if="fpSideEntry.entry.is_dir" size="small" @click="fpArchive(fpSideEntry.entry, fpSideEntry.base)">打包</el-button>
            <el-button size="small" @click="fpProps(fpSideEntry.entry, fpSideEntry.base)">完整属性</el-button>
          </div>
        </template>
      </div>
    </div>

    <div class="fp-pager">
      <span class="fp-pager-info">
        共 {{ fpSummary.total }} 项（目录 {{ fpSummary.dirs }} · 文件 {{ fpSummary.fileCount }}）
        · 文件合计 <b class="mono">{{ fmtSize(fpSummary.fileBytes) }}</b>
        <span class="dim">· 目录不计入（右键【计算大小】）</span>
        <template v-if="fpSummary.duCount"> · 已统计 {{ fpSummary.duCount }} 个目录 = <b class="mono">{{ fmtSize(fpSummary.duBytes) }}</b></template>
        <!-- 自检读数：行距、每屏行数、每行单元格数都摆在状态栏，一张截图就能定位问题 -->
        <span v-if="listBox.rowH" class="dim"> · 行距 {{ listBox.rowH }}px · 每屏约 {{ listBox.rows }} 行 · 单元格 {{ listBox.cells }}</span>
        <span v-if="listBox.bad.length" class="fp-warn" :title="listBox.bad.join('\n')"> · ⚠ {{ listBox.warn }}（悬停看详情）</span>
        <span class="fp-diag" title="把列表的实际渲染数据（几何/颜色/绘制/遮挡/注入样式）复制到剪贴板，贴给我排障用"
              @click="fpCopySelfCheck"> · 自检复制</span>
        <span class="fp-diag" title="在页面左上角放一块与文件列表无关的对照文字和 canvas 文字：看得见→问题只在列表；看不见→浏览器整体不画字。再点一次撤掉"
              @click="fpControlProbe"> · 对照</span>
      </span>
    </div>

    <!-- 右键菜单 -->
    <div v-if="menu.open" class="fcm" :style="{ left: menu.x + 'px', top: menu.y + 'px' }" @click.stop>
      <div class="fcm-title">{{ menu.entry ? menu.entry.name : (fpPath || '/') }}</div>
      <button v-for="(it, i) in menuItems" :key="it.k + (it.color || '') + i"
              :class="['fcm-item', { danger: it.danger, sep: it.sep }]"
              :disabled="!!it.sep" @click="it.sep ? null : runMenu(it)">
        <i v-if="it.dot" class="fcm-dot" :style="{ background: TAG_COLORS[it.dot] }" />
        <i v-else-if="it.star" class="fcm-star">★</i>{{ it.label }}</button>
    </div>

    <!-- 媒体预览灯箱：图像单击即开（右键菜单也有「预览」），←/→ 切相邻媒体，Esc/点背景关 -->
    <div v-if="fpPreview" class="fp-lightbox" @contextmenu.prevent.stop="lbContextMenu"
      @mousedown.self="lbBgDown = true" @mouseup.self="lbBgUp" @mouseleave="lbBgDown = false">
      <div class="fp-lb-bar">
        <span class="fp-lb-name" :title="fpPreview.entry.name">{{ fpPreview.entry.name }}</span>
        <span class="dim mono">{{ fmtSize(fpPreview.entry.size) }}<template v-if="fpLbRows"> · {{ (fpLbText && fpLbText.truncated ? '≈' : '') + fpLbRows.length }} 行</template><template v-if="fpLbPos"> · {{ fpLbPos }}</template></span>
        <span v-if="fpLbIsMd" class="fp-mdseg">
          <button :class="{ on: fpMdView }" @click="fpMdView = true">渲染</button>
          <button :class="{ on: !fpMdView }" @click="fpMdView = false">源码</button>
          <button v-if="fpMdView" :class="{ on: tocOn }" title="目录显示/隐藏" @click="tocOn = !tocOn">☰</button>
        </span>
        <span class="fp-lb-ops">
          <button class="fp-q" :class="{ on: lbStarred }" :title="lbStarred ? '取消收藏' : '收藏（★）'" @click="lbStar">★</button>
          <button class="fp-q" title="复制路径" @click="lbCopyPath">⧉</button>
          <button v-if="fpPreview.kind === 'text'" class="fp-q" title="复制全文" @click="lbCopyAll">⎘</button>
          <button v-if="fpPreview.kind === 'text'" class="fp-q" :class="{ on: !lbWrap }" title="软换行开/关（关=保持原行，横向滚动看长行）" @click="lbWrap = !lbWrap">↩</button>
          <button v-if="fpPreview.kind === 'image'" class="fp-q" :class="{ on: !lbFit }" title="原始尺寸/适配（双击图片、滚轮缩放亦可）" @click="lbToggle1to1">1:1</button>
          <button v-if="fpPreview.kind === 'image'" class="fp-q" :class="{ on: lbEdit }" title="编辑：曲线/调色/纠偏/尺寸/格式——另存新文件，原图不动" @click="lbEditOpen">✂</button>
          <button v-if="fpPreview.kind === 'video' || fpPreview.kind === 'audio'" class="fp-q" title="播放速度循环切换" @click="lbRateCycle">{{ lbRate }}x</button>
          <button v-if="fpPreview.kind === 'video'" class="fp-q" title="旋转视图 90°（不改文件；写盘旋转需转码）" @click="vidRotCycle">⟳</button>
        </span>
        <span class="fp-lb-nav">
          <button class="fp-q" title="上一个（← / ↑）" @click="fpPreviewStep(-1)">‹</button>
          <button class="fp-q" title="下一个（→ / ↓）" @click="fpPreviewStep(1)">›</button>
          <a class="fp-q" title="下载原文件" :href="fpPreview.url" :download="fpPreview.entry.name">⬇</a>
          <button class="fp-q" title="关闭（Esc）" @click="fpPreview = null">✕</button>
        </span>
      </div>
      <div class="fp-lb-body" @mousedown.self="lbBgDown = true" @mouseup.self="lbBgUp">
        <div v-if="fpPreview.tooBig" class="fp-lb-big">文件过大（{{ fmtSize(fpPreview.entry.size) }}），未加载预览 · 用右上 ⬇ 下载</div>
        <img v-else-if="fpPreview.kind === 'image'" :src="fpPreview.url" :alt="fpPreview.entry.name"
             :style="lbImgStyle()" @load="lbNatFromImg" @wheel.prevent="lbWheel" @dblclick="lbToggle1to1"
             @mousedown="lbDragStart" @mousemove="lbDragMove" @mouseup="lbDragEnd" @mouseleave="lbDragEnd" />
        <video v-else-if="fpPreview.kind === 'video'" :src="fpPreview.url" controls muted autoplay @loadedmetadata="lbApplyRate"
             :style="vidRot ? { transform: `rotate(${vidRot}deg)` } : null" />
        <audio v-else-if="fpPreview.kind === 'audio'" :src="fpPreview.url" controls autoplay @loadedmetadata="lbApplyRate" />
        <div v-else-if="fpPreview.kind === 'text'" class="fp-lb-text" :class="{ 'md-flex': !!fpLbText && fpLbIsMd && fpMdView }" @scroll.passive="lbTocScroll">
          <div v-if="fpLbText && fpLbText.busy" class="dim">加载中…</div>
          <div v-else-if="fpLbText && fpLbText.error" class="fp-lb-big">加载失败：{{ fpLbText.error }} · 可用右上 ⬇ 下载</div>
          <template v-else-if="fpLbText">
            <nav v-if="fpLbIsMd && fpMdView && tocOn && lbTocShow.length > 1" class="fp-toc">
              <div v-for="it in lbTocShow" :key="it.id" v-show="!it.hidden"
                   class="fp-toc-it" :class="{ cur: mdToc.lb.cur === it.id }"
                   :style="{ paddingLeft: (it.lvl - 1) * 12 + 6 + 'px' }" @click="tocJump(mdToc.lb, it)">
                <span v-if="it.kids" class="fp-toc-ar" :class="{ col: mdToc.lb.collapsed[it.id] }"
                      @click.stop="mdToc.lb.collapsed[it.id] = !mdToc.lb.collapsed[it.id]">▾</span>
                <span v-else class="fp-toc-ar-ph"></span>
                <span class="fp-toc-tx" :title="it.text">{{ it.text }}</span>
              </div>
            </nav>
            <div v-if="fpLbIsMd && fpMdView" class="fp-md fp-md-lb" v-html="fpLbMdHtml"></div>
            <pre v-else class="fp-lb-pre" :class="{ nowrap: !lbWrap }" :style="{ '--lww': (fpLbRows ? String(fpLbRows.length).length : 2) + 'ch' }"><span v-for="(row, i) in fpLbRows || []" :key="i" class="lrow"><span class="ln">{{ i + 1 }}</span><span class="lc" v-html="row || '<br>'"></span></span><span v-if="fpLbText && fpLbText.truncated" class="dim">…（截断至 200KB，全文用下载）</span></pre>
          </template>
        </div>
      </div>
      <div v-if="lbEdit && fpPreview.kind === 'image'" class="fp-lb-edit">
        <span class="fp-lb-edit-btns">
          <button class="fp-q" title="顺时针 90°" @click="lbAdj.rotate = (lbAdj.rotate + 90) % 360">⟳</button>
          <button class="fp-q" title="逆时针 90°" @click="lbAdj.rotate = (lbAdj.rotate + 270) % 360">⟲</button>
          <button class="fp-q" :class="{ on: lbAdj.flop }" title="左右镜像" @click="lbAdj.flop = !lbAdj.flop">⇋</button>
          <button class="fp-q" :class="{ on: lbAdj.flip }" title="上下镜像" @click="lbAdj.flip = !lbAdj.flip">⇅</button>
          <button class="fp-q" title="全部调回原样" @click="lbEditReset(); lbFmtChange()">清零</button>
          <button class="fp-q" :class="{ on: lbCurve }" title="曲线：RGB 主 + 分通道，所见即所得" @click="lbCurve = !lbCurve">曲线</button>
          <button class="fp-q" title="还原原图尺寸" @click="lbAdj.outW = lbAdj.outH = 0">原尺寸</button>
        </span>
        <label>对比度 <em>{{ lbAdj.contrast.toFixed(2) }}</em><input type="range" min="0" max="3" step="0.05" v-model.number="lbAdj.contrast"></label>
        <label>亮度 <em>{{ lbAdj.brightness.toFixed(2) }}</em><input type="range" min="0" max="3" step="0.05" v-model.number="lbAdj.brightness"></label>
        <label>饱和 <em>{{ lbAdj.saturation.toFixed(2) }}</em><input type="range" min="0" max="3" step="0.05" v-model.number="lbAdj.saturation"></label>
        <label>灰伽 <em>{{ lbAdj.gamma.toFixed(2) }}</em><input type="range" min="0.2" max="3" step="0.05" v-model.number="lbAdj.gamma" title="中间调曲线（预览不显示，保存后生效）"></label>
        <label>纠偏 <em>{{ lbAdj.straighten.toFixed(1) }}°</em><input type="range" min="-15" max="15" step="0.1" v-model.number="lbAdj.straighten"></label>
        <label class="fp-lb-edit-size"><em>尺寸 {{ lbNat.w }}×{{ lbNat.h }}</em>
          <span class="fp-lb-edit-sz"><input type="number" min="1" max="12000" v-model.number="lbAdj.outW" @change="lbSizeSet(lbAdj.outW, 'w')" placeholder="宽">
          × <input type="number" min="1" max="12000" v-model.number="lbAdj.outH" @change="lbSizeSet(lbAdj.outH, 'h')" placeholder="高"></span>
        </label>
        <label v-if="lbAdj.fmt !== 'png' && lbAdj.fmt !== 'bmp'">质量 <em>{{ lbAdj.quality }}</em><input type="range" min="10" max="95" step="1" v-model.number="lbAdj.quality"></label>
        <label>格式
          <select v-model="lbAdj.fmt" @change="lbFmtChange">
            <option value="jpg">jpg</option><option value="png">png</option><option value="webp">webp</option><option value="bmp">bmp</option>
          </select>
        </label>
        <input class="fp-lb-edit-out mono" v-model="lbOut" spellcheck="false" placeholder="另存为（新文件）">
        <label class="fp-lb-edit-ow"><input type="checkbox" v-model="lbAdj.overwrite">存在则覆盖</label>
        <button class="fp-q edit-save" :disabled="lbBusy || !lbOut.trim()" @click="lbEditSave">{{ lbBusy ? '保存中…' : '保存' }}</button>
        <div v-if="lbCurve" class="fp-lb-curve"><CurveEditor @change="lbCurveChange" /></div>
      </div>
      <svg width="0" height="0" style="position:absolute" aria-hidden="true">
        <filter id="lb-lutf" color-interpolation-filters="sRGB">
          <feComponentTransfer>
            <feFuncR type="table" tableValues="0 1" />
            <feFuncG type="table" tableValues="0 1" />
            <feFuncB type="table" tableValues="0 1" />
          </feComponentTransfer>
        </filter>
      </svg>
      <div v-if="lbMenu.open" class="fcm fcm-lb" :style="{ left: lbMenu.x + 'px', top: lbMenu.y + 'px' }" @click.stop @mousedown.stop>
        <div class="fcm-title">{{ fpPreview.entry.name }}</div>
        <button v-if="lbMenu.sel" class="fcm-item" @click="lbMenuCopySel">复制选中</button>
        <button v-if="fpPreview.kind === 'text'" class="fcm-item" :disabled="!!fpPreview.tooBig" @click="closeLbMenu(); lbCopyAll()">复制全文</button>
        <button class="fcm-item sep" disabled></button>
        <button v-if="fpPreview.kind === 'image' && !fpPreview.tooBig" class="fcm-item"
                @click="closeLbMenu(); if (!lbEdit) lbEditOpen(); else lbEdit.value = true">编辑（调色/曲线/尺寸/格式）</button>
        <button class="fcm-item" @click="closeLbMenu(); lbCopyPath()">复制路径</button>
        <a class="fcm-item" :href="fpPreview.url" :download="fpPreview.entry.name" @click="closeLbMenu()">下载</a>
      </div>
    </div>

    <!-- 属性对话框 -->
    <el-dialog v-model="detail.open" title="属性" width="520px" append-to-body>
      <div v-if="detail.busy" class="fp-d-busy">读取中…</div>
      <template v-else-if="detail.info">
        <table class="fp-d-tbl">
          <tbody>
          <tr><th>名称</th><td class="mono">{{ detail.info.name }}</td></tr>
          <tr><th>路径</th><td class="mono">{{ detail.info.path }}</td></tr>
          <tr><th>类型</th><td>{{ cnType(detail.info.type) }}<span class="dim" v-if="detail.info.symlink_target"> → {{ detail.info.symlink_target }}</span></td></tr>
          <tr><th>权限</th>
            <td>
              <span class="mono">{{ detail.info.mode_symbolic }} ({{ detail.info.mode_octal }})</span>
              <div class="fp-d-chmod">
                <el-input v-model="detail.mode" size="small" class="fp-d-mode" placeholder="0755" />
                <el-button size="small" :loading="detail.modeBusy" @click="fpApplyChmod">应用权限</el-button>
              </div>
            </td>
          </tr>
          <tr><th>属主</th><td>{{ detail.info.user || detail.info.uid }}<span v-if="detail.info.user"> (uid {{ detail.info.uid }})</span>
            · {{ detail.info.group || detail.info.gid }}<span v-if="detail.info.group"> (gid {{ detail.info.gid }})</span></td></tr>
          <tr><th>大小</th>
            <td>
              <span class="mono">{{ fmtSize(detail.info.size) }}</span>
              <span v-if="detail.info.is_dir"> · 占用 <b class="mono">{{ detail.du == null ? '未统计' : fmtSize(detail.du) }}</b>
                <el-button size="small" :loading="detail.duBusy" @click="fpPropsDu">计算目录大小</el-button>
              </span>
            </td>
          </tr>
          <tr v-if="detail.info.nlink"><th>链接数</th><td>{{ detail.info.nlink }}</td></tr>
          <tr v-if="detail.info.inode"><th>inode</th><td class="mono">{{ detail.info.inode }}</td></tr>
          <tr><th>修改时间</th><td class="mono">{{ detail.info.mtime }}</td></tr>
          <tr v-if="detail.info.atime"><th>访问时间</th><td class="mono">{{ detail.info.atime }}</td></tr>
          <tr v-if="detail.info.ctime"><th>状态变更</th><td class="mono">{{ detail.info.ctime }}</td></tr>
          <tr v-if="detail.info.stat_source === 'sftp'"><th>来源</th><td class="dim">主机 stat 不可用，属性来自 SFTP（无属主名 / ctime）</td></tr>
          </tbody>
        </table>
      </template>
      <template #footer>
        <el-button size="small" @click="detail.open = false">关闭</el-button>
        <el-button size="small" @click="copyText(detail.info && detail.info.path)">复制路径</el-button>
      </template>
    </el-dialog>
  </div>
</template>

<style scoped>
/* --fp-ops：窄侧栏只放 ⋯（30px）；整页「文件」Tab 才给 下载/删除 留位（118px） */
.fmp { display: flex; flex-direction: column; height: 100%; min-height: 0; position: relative; min-width: 0; --fp-ops: 30px; }
.fmp.wide { --fp-ops: 76px; border: 1px solid var(--lc-border, #333); border-radius: 10px; background: var(--lc-bg, #fff); overflow: hidden; }
.fp-tb { white-space: nowrap; flex: none; }
.dim { color: var(--lc-text-muted, #888); font-weight: 400; }
.fp-bar { display: flex; gap: 6px; padding: 8px 8px 6px; }
.fp-bar .el-input { flex: 1; }
.fp-crumb { display: flex; align-items: center; gap: 2px; padding: 0 8px 6px; flex-wrap: wrap; }
.fp-crumb-seg { background: none; border: none; color: var(--lc-primary, #409eff); font: inherit; font-size: 12px; cursor: pointer; padding: 1px 3px; border-radius: 4px; }
.fp-crumb-seg:hover { background: color-mix(in srgb, var(--lc-primary, #409eff) 12%, transparent); }
.fp-crumb-sep { color: var(--lc-text-muted, #888); font-size: 12px; }
.fp-crumb-sp { flex: 1; }
.fp-search { display: flex; gap: 4px; align-items: center; padding: 0 8px 6px; flex-wrap: wrap; }
.fp-search .el-input { flex: 1; min-width: 80px; }
.fp-actions { display: flex; gap: 6px; padding: 0 8px 8px; flex-wrap: wrap; }
.fp-up-progress { display: flex; align-items: center; gap: 8px; padding: 6px 8px; border-bottom: 1px solid var(--lc-border, #eee); background: color-mix(in srgb, var(--lc-primary, #409eff) 6%, transparent); }
.fp-up-label { font-size: 12px; color: var(--lc-text-muted, #666); max-width: 150px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.fp-up-bar { flex: 1; }

/* Finder 列视图（2026-11-19 用户点单重构）：每层一列横向排开，右侧预览窗就地显示。
   .fp-col-scroll 沿用旧 .fp-list 的防线：外部样式（扩展/残留）把列表变 flex/grid 并用 1fr 行轨道
   时，24 行会被摊满整个高度（现场 ~106px/行）。!important + align-content/grid-auto-rows 双保险。 */
.fp-main { flex: 1; display: flex; min-height: 0; min-width: 0; }
.fp-cols { flex: 1 1 auto; display: flex; overflow-x: auto; overflow-y: hidden; min-width: 0; min-height: 0; align-items: stretch; }
.fp-col { flex: 0 0 196px; width: 196px; display: flex; flex-direction: column; min-height: 0;
  border-right: 1px solid color-mix(in srgb, var(--lc-border, #eee) 70%, transparent); }
.fmp.wide .fp-col { flex-basis: 236px; width: 236px; }
.fp-col:last-child { border-right: none; }
.fp-col.cur { background: color-mix(in srgb, var(--lc-primary, #409eff) 4%, transparent); }
.fp-col-scroll { display: block !important; flex: 1; overflow-y: auto; min-height: 0; align-content: flex-start; grid-auto-rows: min-content; line-height: normal; }
/* 行盒子钉死（现场教训不变）：height+max-height 双向夹外部撑高，line-height 1.2 阻断继承的绝对行距，overflow 最后闸 */
.fp-row { display: flex; align-items: center; gap: 7px; padding: 1px 10px; height: 34px; max-height: 34px; min-height: 0;
  line-height: 1.2; overflow: hidden; cursor: pointer; }
.fp-row:hover { background: color-mix(in srgb, var(--lc-primary, #409eff) 10%, transparent); }
/* 选中态：纯 primary 实底会把白字洗成一片青（2026-11-19 用户点名「文字看不清」）。
   半透明底 + 左侧实色条：既一眼定位，文字又保持本色 */
.fp-row.sel { background: color-mix(in srgb, var(--lc-primary, #409eff) 24%, transparent);
  box-shadow: inset 2px 0 0 var(--lc-primary, #409eff); }
.fp-link-to { font-style: normal; flex: 0 1 auto; min-width: 0; overflow: hidden; text-overflow: ellipsis;
  white-space: nowrap; color: var(--lc-text-muted, #888); font-size: 11px; margin-left: 6px; opacity: 0.85; }
.fp-chev { margin-left: auto; color: var(--lc-text-muted, #999); font-size: 15px; line-height: 1; }
.fp-col-note { font-size: 11px; padding: 5px 10px; }
.fp-ico { color: var(--lc-text-muted, #999); }
.fp-row.dir .fp-ico { color: #e0b34c; }
.fp-row.link .fp-ico { color: var(--lc-primary, #409eff); }
.fp-row.dir .fp-name { color: var(--lc-text, #ddd); font-weight: 600; }
.fp-name { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; font-size: 12px; }
/* 快捷操作做成图标按钮（带 title）：文字按钮在窄列里会换行，一行变两行，
   整个列表 8 行就把屏幕吃满了（2026-11-09 用户反馈「文件展示这么高？」） */
.fp-q { display: inline-flex; align-items: center; justify-content: center; width: 22px; height: 22px;
  border: none; background: none; border-radius: 4px; cursor: pointer; color: var(--lc-text-muted, #888); }
.fp-q:hover { background: color-mix(in srgb, var(--lc-primary, #409eff) 16%, transparent); color: var(--lc-text, #ddd); }
.fp-q.danger:hover { background: color-mix(in srgb, #f56c6c 18%, transparent); color: #f56c6c; }
.fp-empty { padding: 18px 10px; text-align: center; color: var(--lc-text-muted, #888); font-size: 12px; }
.fp-pager { display: flex; align-items: center; gap: 6px; padding: 6px 8px; border-top: 1px solid var(--lc-border, #eee); }
.fp-pager-info { flex: 1; font-size: 11px; color: var(--lc-text-muted, #888); line-height: 1.5; }
.fp-warn { color: #e6a23c; cursor: help; }
.fp-diag { color: var(--lc-text-secondary); cursor: pointer; }
.fp-diag:hover { color: var(--cyan); }
.fp-pager { flex-wrap: wrap; }
.mono { font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace; }
.dim { color: var(--lc-text-muted, #888); }

.fcm { position: fixed; z-index: 3000; width: 248px; background: var(--lc-bg, #1b1e28); border: 1px solid var(--lc-border, #333); border-radius: 8px; box-shadow: 0 10px 30px rgba(0,0,0,.35); padding: 4px; overflow: hidden; }
.fcm-title { font-size: 11px; color: var(--lc-text-muted, #888); padding: 4px 8px 6px; border-bottom: 1px solid var(--lc-border, #333); overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
/* Finder 式标签：行名染色+行尾色点+★，调色盘同 Finder label */
.fp-row.t-red .fp-name { color: #ff6961; } .fp-row.t-orange .fp-name { color: #ffab5e; }
.fp-row.t-yellow .fp-name { color: #e3c64a; } .fp-row.t-green .fp-name { color: #5fd07a; }
.fp-row.t-blue .fp-name { color: #5aa7ff; } .fp-row.t-purple .fp-name { color: #c77dff; }
.fp-row.t-gray .fp-name { color: #a6a6ad; }
html:not(.dark) .fp-row.t-red .fp-name { color: #cf222e; }
html:not(.dark) .fp-row.t-orange .fp-name { color: #bc4c00; }
html:not(.dark) .fp-row.t-yellow .fp-name { color: #7a5901; }
html:not(.dark) .fp-row.t-green .fp-name { color: #1a7f37; }
html:not(.dark) .fp-row.t-blue .fp-name { color: #0969da; }
html:not(.dark) .fp-row.t-purple .fp-name { color: #8250df; }
html:not(.dark) .fp-row.t-gray .fp-name { color: #57606a; }
.fp-dot { width: 8px; height: 8px; border-radius: 50%; flex: none; box-shadow: 0 0 0 1px rgba(0,0,0,.25); }
.fp-star-mini { font-style: normal; color: var(--lc-warning, #e6a23c); font-size: 11px; margin-right: 2px; flex: none; }
.fcm-dot { display: inline-block; width: 9px; height: 9px; border-radius: 50%; margin-right: 7px; vertical-align: middle; }
.fcm-star { font-style: normal; color: var(--lc-warning, #e6a23c); margin-right: 7px; }
.fp-tag-filter { width: 110px; margin-left: 8px; }
.fp-stage { flex: 1 1 auto; display: flex; flex-direction: column; min-width: 0; min-height: 0; }
.fp-drawer { flex: none; display: flex; flex-direction: column; min-height: 0;
  border-top: 1px solid var(--lc-border, #2c3340); background: var(--inset-bg-strong, rgba(13, 16, 23, .5)); }
.fp-drawer-grip { height: 7px; flex: none; cursor: ns-resize; }
.fp-drawer-grip:hover { background: rgba(77, 159, 255, .18); }
.fp-tagview { flex: 1 1 auto; min-height: 0; overflow-y: auto; padding: 2px 14px 8px; }
.fp-tv-q { width: 200px; margin-left: 10px; }
.fp-tv-loc { flex: 0 1 46%; min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap;
  font-size: 11px; color: var(--lc-text-muted, #7d8595); text-align: right; }
.fp-tv-head { display: flex; align-items: center; gap: 4px; font-size: 12px; padding: 4px 0 8px; position: sticky; top: 0; background: inherit; }
.fp-tv-head b { font-weight: 600; }
.fp-mk-dot { display: inline-block; width: 9px; height: 9px; border-radius: 50%; margin-right: 7px; vertical-align: middle; flex: none; }
.fcm-item { display: block; width: 100%; text-align: left; background: none; border: none; color: var(--lc-text, #ddd); font: inherit; font-size: 12px; padding: 6px 8px; border-radius: 5px; cursor: pointer; }
.fcm-item:hover:not(:disabled) { background: color-mix(in srgb, var(--lc-primary, #409eff) 14%, transparent); }
.fcm-item.danger { color: #f56c6c; }
.fcm-item.sep { height: 1px; padding: 0; margin: 4px 0; background: var(--lc-border, #333); cursor: default; }
.fcm-lb { width: 200px; }   /* 灯箱内右键菜单：在 .fp-lightbox 层内后置，天然在最上 */
a.fcm-item { text-decoration: none; }
.fp-lb-edit { display: flex; align-items: center; gap: 10px; flex-wrap: wrap; padding: 9px 14px;
  border-top: 1px solid var(--lc-border, #2a3040); background: var(--lc-surface-solid, #12151d); font-size: 12px; color: var(--lc-text-muted, #9aa3b2); }
.fp-lb-edit-btns { display: inline-flex; gap: 4px; }
.fp-lb-edit label { display: inline-flex; flex-direction: column; gap: 2px; }
.fp-lb-edit input[type="range"] { width: 92px; }
.fp-lb-edit em { font-style: normal; color: var(--lc-text, #cfd4dd); }
.fp-lb-edit select { background: var(--lc-ctrl-bg, #0d1017); border: 1px solid var(--lc-border, #2a3040); border-radius: 5px; color: var(--lc-text, #ddd); padding: 3px 6px; }
.fp-lb-edit-out { width: 240px; background: var(--lc-ctrl-bg, #0d1017); border: 1px solid var(--lc-border, #2a3040); border-radius: 5px; color: var(--lc-text, #ddd); padding: 5px 8px; font-size: 12px; }
.fp-lb-edit-ow { flex-direction: row; align-items: center; gap: 4px; }
.fp-lb-edit { position: relative; }
.fp-lb-edit input[type="number"] { width: 66px; background: var(--lc-ctrl-bg, #0d1017); border: 1px solid var(--lc-border, #2a3040);
  border-radius: 5px; color: var(--lc-text, #ddd); padding: 3px 6px; font-size: 12px; }
.fp-lb-edit-sz { display: inline-flex; align-items: center; gap: 4px; }
.fp-lb-curve { position: absolute; right: 12px; bottom: calc(100% + 8px); padding: 10px 12px;
  background: var(--lc-panel, rgba(16,20,28,.97)); border: 1px solid var(--lc-border, #2a3040); border-radius: 9px;
  box-shadow: 0 10px 34px rgba(0,0,0,.5); z-index: 5; }
.fp-lb-edit .edit-save { padding: 5px 14px; border: 1px solid var(--lc-primary, #4d9fff); border-radius: 5px; color: var(--lc-primary, #4d9fff); cursor: pointer; white-space: nowrap; }
.fp-lb-edit .fp-q { white-space: nowrap; width: auto; min-width: 26px; padding: 0 7px; }
.fp-lb-edit .edit-save:disabled { opacity: .5; cursor: default; }

.fp-d-tbl { width: 100%; border-collapse: collapse; font-size: 12px; }
.fp-d-tbl th { text-align: left; color: var(--lc-text-muted, #888); font-weight: 500; padding: 5px 8px 5px 0; width: 88px; vertical-align: top; }
.fp-d-tbl td { padding: 5px 0; word-break: break-all; }
.fp-d-chmod { display: flex; gap: 6px; align-items: center; margin-top: 6px; }
.fp-d-mode { width: 92px; }
.fp-d-busy { padding: 20px; text-align: center; color: var(--lc-text-muted, #888); }
/* 左侧栏：Finder 常驻侧栏（收藏树+搜索+标签），右上 dropdown 已废 */
.fp-sb { flex: 0 0 216px; overflow-y: auto; padding: 4px 8px 14px; border-right: 1px solid var(--lc-border, #2c3340); display: flex; flex-direction: column; min-height: 0; }
.fp-sb-head { display: flex; align-items: center; gap: 6px; padding: 8px 6px 4px; font-size: 11px; font-weight: 600; letter-spacing: 2px; color: var(--lc-text-muted, #8b93a3); }
.fp-sb-head.pad { margin-top: 8px; border-top: 1px solid var(--lc-border, #2c3340); }
.fp-sb-fold { margin-left: auto; cursor: pointer; opacity: .6; }
.fp-sb-fold:hover { opacity: 1; color: var(--lc-primary, #409eff); }
.fp-sb-q { margin: 2px 2px 6px; }
.fp-sb-grp-h { display: flex; align-items: center; gap: 8px; margin: 3px 6px 0; padding: 4px 8px; border-radius: 6px; cursor: pointer; font-size: 11px; color: var(--lc-text-muted, #96a0b0); }
.fp-sb-grp-h:hover { background: color-mix(in srgb, var(--lc-primary, #409eff) 10%, transparent); color: var(--lc-text, #cfd6e0); }
.fp-sb .fpm-item.sub { padding-left: 20px; }
.fp-sb-rail { flex: 0 0 30px; border-right: 1px solid var(--lc-border, #2c3340); display: flex; justify-content: center; padding-top: 12px; cursor: pointer; color: var(--lc-text-muted, #8b93a3); }
.fp-sb-rail:hover { color: var(--lc-primary, #409eff); background: color-mix(in srgb, var(--lc-primary, #409eff) 8%, transparent); }
.fpm-empty { padding: 4px 14px 6px; font-size: 12px; color: var(--lc-text-muted, #7d8595); }
.fpm-item { display: flex; align-items: center; gap: 8px; margin: 1px 6px; padding: 5px 8px; border-radius: 6px; cursor: pointer; color: var(--lc-text, #dfe3ea); font-size: 12.5px; }
.fpm-item:hover { background: color-mix(in srgb, var(--lc-primary, #409eff) 14%, transparent); }
.fpm-ico { font-size: 15px; flex: none; }
.fpm-ico.fold { color: #7caddd; }
.fpm-ico.file { color: var(--lc-text-muted, #98a1b0); }
.fpm-nm { flex: 1; min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.fpm-tagdot { width: 9px; height: 9px; border-radius: 50%; flex: none; box-shadow: 0 0 0 1px rgba(0,0,0,.3); }
.fpm-tagdot.lead { margin: 0 3px; }
.fpm-star-lead { font-style: normal; color: #d9a441; font-size: 12px; }
.fpm-item.tag.on { background: rgba(77, 159, 255, .13); border-radius: 5px; }
.fp-sb-loc { flex: 1; min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap;
  text-align: right; font-size: 10.5px; color: var(--lc-text-muted, #667) !important; opacity: .75; }
.fpm-x { flex: none; opacity: 0; font-size: 12px; color: var(--lc-text-muted, #8b93a3); border-radius: 4px; transition: opacity .12s; }
.fpm-item:hover .fpm-x { opacity: 1; }
.fpm-x:hover { color: #f56c6c; background: rgba(245,108,108,.12); }
.fpm-n { flex: none; font-size: 12px; color: var(--lc-text-muted, #8b93a3); }
.fpm-item.tag.zero { opacity: .5; }
.fpm-empty { padding: 2px 14px 6px; font-size: 12px; color: var(--lc-text-muted, #7d8595); }

/* 右侧预览窗（Finder Preview）：点文件就地显示，点图才放大进灯箱 */
.fp-side { flex: 0 0 300px; overflow-y: auto; padding: 12px 14px; display: flex; flex-direction: column; gap: 10px; } /* 宽度由 fpSideW（拖分隔条）控制 */
/* 可拖分隔条（2026-11-19 用户点单「往左拖变大变小」）：视觉上像条缝，hover 起意 */
.fp-resizer { flex: 0 0 6px; cursor: col-resize; background: transparent;
  border-left: 1px solid var(--lc-border, #eee); }
.fp-resizer:hover { background: color-mix(in srgb, var(--lc-primary, #409eff) 40%, transparent); }
/* 穿透文件夹（flatten）面板：替换列区，预览窗照常 */
.fp-flat { flex: 1; min-width: 0; display: flex; flex-direction: column; overflow: hidden; }
.fp-flat-head { display: flex; align-items: center; gap: 10px; padding: 5px 12px; font-size: 12px;
  border-bottom: 1px solid var(--lc-border, #eee); }
.fp-flat-title { color: var(--lc-text-muted, #888); max-width: 42%; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.fp-flat-sort { border: none; background: transparent; color: inherit; cursor: pointer; font-size: 12px;
  padding: 2px 7px; border-radius: 4px; }
.fp-flat-sort:hover { background: color-mix(in srgb, var(--lc-primary, #409eff) 14%, transparent); }
.fp-flat-sort.on { color: var(--lc-primary, #409eff); font-weight: 600; }
.fp-flat-sp { flex: 1; }
.fp-flat-count { color: var(--lc-text-muted, #888); font-size: 11.5px; }
.fp-flat-list { flex: 1; overflow: auto; }
.fp-flat-row { display: flex; align-items: center; gap: 14px; height: 34px; padding: 0 12px; cursor: pointer; font-size: 12.5px; }
.fp-thumb { flex: 0 0 30px; width: 30px; height: 30px; object-fit: cover; border-radius: 3px; background: var(--inset-bg); border: 1px solid var(--lc-border); }
.fp-flat-row:hover { background: color-mix(in srgb, var(--lc-primary, #409eff) 9%, transparent); }
.fp-flat-row.sel { background: color-mix(in srgb, var(--lc-primary, #409eff) 24%, transparent);
  box-shadow: inset 2px 0 0 var(--lc-primary, #409eff); }
.fp-flat-nm { flex: 1; min-width: 0; display: flex; overflow: hidden; white-space: nowrap; }
.fp-flat-dir { font-style: normal; color: var(--lc-text-muted, #888); min-width: 0; overflow: hidden; text-overflow: ellipsis; }
.fp-flat-base { font-weight: 400; white-space: nowrap; flex-shrink: 0; }
.fp-flat-size { flex: 0 0 84px; text-align: right; font-variant-numeric: tabular-nums; }
.fp-flat-time { flex: 0 0 120px; color: var(--lc-text-muted, #888); font-variant-numeric: tabular-nums; }
.fp-side-empty { margin: auto; text-align: center; line-height: 1.9; }
.fp-side-name { font-weight: 600; font-size: 13px; word-break: break-all; }
.fp-side-meta { font-size: 11px; }
.fp-side-imgwrap { cursor: zoom-in; text-align: center; }
.fp-side img { max-width: 100%; max-height: min(64vh, 640px); border-radius: 6px; object-fit: contain; }
.fp-side video { width: 100%; max-height: min(64vh, 640px); border-radius: 6px; background: #000; } /* 竖屏视频不加 max-height 会按宽度等比撑到窗格外（2026-11-19 用户红框：展示不完整） */
.fp-side audio { width: 100%; }
.fp-side-text { border: 1px solid var(--lc-border, #eee); border-radius: 6px; padding: 10px; max-height: 62vh; overflow: auto; }
/* v-html 注入的节点不吃 scoped 选择器——必须 :deep()（实测颜色曾全被吞成默认色） */
/* 行号列：flex 两列=换行不错位；ln sticky+user-select:none=横滚不跑、拖选复制不带行号 */
.fp-lb-pre .lrow, .fp-side-pre .lrow { display: flex; }
.fp-lb-pre .ln, .fp-side-pre .ln { flex: 0 0 calc(var(--lww, 3ch) + 12px); text-align: right; padding-right: 12px;
  color: var(--lc-text-muted, #667); user-select: none; position: sticky; left: 0; }
.fp-lb-pre .ln { background: var(--lc-surface-solid, #10131b); }
.fp-side-pre .ln { background: var(--lc-bg, #1b1e28); }
.fp-lb-pre .lc, .fp-side-pre .lc { flex: 1 1 auto; min-width: 0; }
.fp-side-pre :deep(.hl-key) { color: var(--lc-primary, #409eff); }
.fp-side-pre :deep(.hl-str) { color: var(--lc-success, #2eaa5e); }
.fp-side-pre :deep(.hl-num) { color: var(--lc-warning, #e6a23c); }
.fp-side-pre :deep(.hl-kw) { color: var(--lc-danger, #f56c6c); font-weight: 600; }
.fp-side-pre :deep(.hl-cmt) { color: var(--lc-text-muted, #888); font-style: italic; }
.fp-side-pre { margin: 0; white-space: pre-wrap; word-break: break-word; font-size: 12px; line-height: 1.5;
  font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace; }
.fp-side-ops { display: flex; gap: 6px; flex-wrap: wrap; margin-top: auto; padding-top: 8px; }
.fp-side-info { display: grid; grid-template-columns: auto minmax(0,1fr) auto minmax(0,1fr); column-gap: 12px; row-gap: 4px; align-items: baseline; font-size: 11.5px;
  border-top: 1px solid var(--lc-border, #eee); padding-top: 10px; }
.fp-side-info > div { display: contents; }
.fp-side-info > div.full span { grid-column: 2 / -1; }
.fp-side-info i { font-style: normal; color: var(--lc-text-muted, #888); }
.fp-side-info span { min-width: 0; }
.fp-side-info span { word-break: break-all; }

/* 媒体预览灯箱（z 高于右键菜单 3000） */
.fp-lightbox { position: fixed; inset: 0; z-index: 3100; background: var(--lb-mask, rgba(6, 8, 12, 0.88));
  display: flex; flex-direction: column; }
.fp-lb-bar { display: flex; align-items: center; gap: 14px; padding: 12px 18px; color: var(--lb-fg, #dfe6f3); }
.fp-lb-name { font-weight: 600; font-size: 14px; white-space: nowrap; overflow: hidden;
  text-overflow: ellipsis; max-width: 58vw; }
.fp-lb-nav { margin-left: auto; display: flex; align-items: center; gap: 8px; }
.fp-lb-nav .fp-q { font-size: 16px; color: inherit; text-decoration: none; }
.fp-lb-ops { display: inline-flex; gap: 4px; align-items: center; }
.fp-lb-ops .fp-q { font-size: 13px; color: inherit; }
.fp-lb-ops .fp-q.on { color: var(--lc-primary, #409eff); background: color-mix(in srgb, var(--lc-primary, #409eff) 15%, transparent); }
.fp-lb-pre.nowrap { white-space: pre; word-break: normal; }
.fp-lb-text:has(.fp-lb-pre.nowrap) { overflow-x: auto; }
.fp-lb-pre :deep(.hl-key) { color: var(--lc-primary, #409eff); }
.fp-lb-pre :deep(.hl-str) { color: var(--lc-success, #2eaa5e); }
.fp-lb-pre :deep(.hl-num) { color: var(--lc-warning, #e6a23c); }
.fp-lb-pre :deep(.hl-kw) { color: var(--lc-danger, #f56c6c); font-weight: 600; }
.fp-lb-pre :deep(.hl-cmt) { color: var(--lc-text-muted, #888); font-style: italic; }
.fp-lb-body img { user-select: none; }
.fp-lb-body { flex: 1; display: flex; align-items: center; justify-content: center;
  min-height: 0; padding: 0 28px 28px; }
.fp-lb-body img { max-width: 94%; max-height: 100%; object-fit: contain; border-radius: 6px;
  box-shadow: 0 8px 40px rgba(0, 0, 0, 0.55); }
.fp-lb-body video { max-width: 94%; max-height: 100%; border-radius: 6px; background: #000; }
.fp-lb-body audio { width: min(560px, 90%); }
.fp-lb-big { color: var(--lc-text-muted, #8b93a3); font-size: 14px; }
.fp-lb-text { width: min(1100px, 94%); height: 100%; overflow: auto; background: var(--lc-surface-solid, #10131b);
  border: 1px solid var(--lc-border, #2a3040); border-radius: 6px; padding: 14px 16px; }
.fp-lb-pre { margin: 0; white-space: pre-wrap; word-break: break-word; font-size: 12.5px;
  line-height: 1.55; color: var(--lc-text, #d5dce9); font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace; }

/* markdown 阅读模式：渲染/源码切换 + 渲染排版（v-html 内容需 :deep） */
.fp-mdseg { display: inline-flex; gap: 4px; margin: 0 8px 6px 0; }
.fp-mdseg button { font-size: 11px; padding: 2px 10px; border-radius: 5px; cursor: pointer;
  border: 1px solid var(--lc-border, #33383f); background: none; color: var(--lc-text-muted, #8a93a3); }
.fp-mdseg button.on { color: var(--lc-primary, #4d9fff); border-color: var(--lc-primary, #4d9fff); }
:deep(.fp-md) { font-size: 13px; line-height: 1.7; color: var(--lc-text, #cfd4dd); word-break: break-word; }
:deep(.fp-md .md-h) { font-weight: 600; margin: 12px 0 6px; }
:deep(.fp-md .md-h1) { font-size: 17px; } :deep(.fp-md .md-h2) { font-size: 15px; }
:deep(.fp-md .md-h3) { font-size: 14px; } :deep(.fp-md .md-h4), :deep(.fp-md .md-h5), :deep(.fp-md .md-h6) { font-size: 13px; }
:deep(.fp-md p) { margin: 6px 0; }
:deep(.fp-md ul), :deep(.fp-md ol) { margin: 6px 0; padding-left: 22px; }
:deep(.fp-md li) { margin: 2px 0; }
:deep(.fp-md blockquote) { margin: 8px 0; padding: 6px 12px; border-left: 3px solid var(--lc-primary, #4d9fff);
  background: rgba(77, 159, 255, .07); border-radius: 0 4px 4px 0; color: var(--lc-text-muted, #a8b0bd); }
:deep(.fp-md .md-blk) { background: var(--inset-bg, #0d1017); border: 1px solid var(--lc-border, #2c3340); border-radius: 6px;
  padding: 10px 12px; overflow-x: auto; white-space: pre-wrap; word-break: break-word;
  font-family: ui-monospace, Menlo, Consolas, monospace; font-size: 12px; line-height: 1.55; }
:deep(.fp-md .md-ic) { background: rgba(110, 160, 255, .14); padding: 1px 5px; border-radius: 4px;
  font-family: ui-monospace, Menlo, Consolas, monospace; font-size: 12px; }
:deep(.fp-md .md-tbl) { border-collapse: collapse; margin: 8px 0; font-size: 12px; }
:deep(.fp-md .md-tbl th), :deep(.fp-md .md-tbl td) { border: 1px solid var(--lc-border, #2c3340); padding: 4px 9px; }
:deep(.fp-md .md-tbl th) { background: var(--chip-inset, rgba(255, 255, 255, .05)); }
:deep(.fp-md hr) { border: none; border-top: 1px solid var(--lc-border, #3a4150); margin: 12px 0; }
:deep(.fp-md a) { color: var(--lc-primary, #4d9fff); }
.fp-md-lb { max-width: 860px; margin: 0 auto; padding: 26px 10px 70px; }
/* md 目录：灯箱=左侧 sticky 列；侧窗=顶部黏附块（窄，自带滚动） */
.fp-lb-text.md-flex { display: flex; gap: 14px; align-items: flex-start; }
.fp-lb-text.md-flex .fp-md-lb { flex: 1; min-width: 0; margin: 0 auto; }
.fp-toc { flex: 0 0 216px; position: sticky; top: 0; align-self: flex-start; max-height: 100%; overflow: auto;
  background: var(--inset-bg, #0d1017); border: 1px solid var(--lc-border, #2a3040); border-radius: 6px; padding: 8px 4px; font-size: 12px; }
.fp-side .fp-toc { flex: 0 0 auto; top: 0; max-height: 38vh; }
.fp-toc-it { display: flex; align-items: center; gap: 3px; padding: 3px 4px; border-radius: 4px; cursor: pointer;
  color: var(--lc-text-muted, #9aa3b2); }
.fp-toc-it:hover { background: rgba(110, 160, 255, 0.10); color: var(--lc-text, #cfd4dd); }
.fp-toc-it.cur { color: var(--lc-primary, #4d9fff); }
.fp-toc-ar { flex: 0 0 12px; width: 12px; text-align: center; font-size: 10px; cursor: pointer; transition: transform .15s; }
.fp-toc-ar.col { transform: rotate(-90deg); }
.fp-toc-ar-ph { flex: 0 0 12px; }
.fp-toc-tx { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
</style>
