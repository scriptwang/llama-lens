<template>
  <div class="tab-pane ctl-scope">
    <div class="ctl-toolbar">
      <span class="mt-title">模型清单</span>
      <span v-if="memory" class="mt-mem">
        <template v-for="g in memory.gpus" :key="g.index">
          <el-tag size="small" effect="plain" class="mt-mem-tag">
            {{ g.name || `GPU${g.index}` }} 空闲 {{ fmtGib(g.free_mb) }} / {{ fmtGib(g.total_mb) }}
          </el-tag>
        </template>
        <el-tag v-if="memory.ram && memory.ram.total_mb" size="small" effect="plain" class="mt-mem-tag">
          内存可用 {{ fmtGib(memory.ram.available_mb) }} / {{ fmtGib(memory.ram.total_mb) }}
        </el-tag>
      </span>
      <span v-else class="mt-mem mt-mem-none">无内存数据（监控未启用且探测失败）</span>
      <span class="toolbar-spacer" />
      <span v-if="scan" class="mt-scan-meta" :class="{ busy: scan.running }">
        <template v-if="scan.running">扫描中…</template>
        <template v-else-if="scan.scanned_at">上次扫描 {{ fmtScanTime(scan.scanned_at) }}</template>
        <template v-else>未扫描</template>
        <el-tooltip v-if="scan.partial" content="扫描被行数上限或超时截断，清单可能不全——可在主机管理收窄路径或清理后重扫" placement="top">
          <span class="mt-scan-warn">⚠ 部分</span>
        </el-tooltip>
        <el-tooltip v-if="scan.skipped && scan.skipped.length" :content="`已跳过网络挂载（只扫本地盘）：${scan.skipped.join('、')}`" placement="top">
          <span class="mt-scan-skip">{{ scan.skipped.length }} 挂载已跳过</span>
        </el-tooltip>
      </span>
      <el-button size="small" plain :disabled="scan && scan.running" @click="rescanNow">重扫</el-button>
      <el-button type="primary" size="small" :loading="loading" @click="loadModels">
        <el-icon style="margin-right:4px"><Refresh /></el-icon>刷新
      </el-button>
    </div>
    <div class="ctl-toolbar mt-search-row">
      <span class="mt-filter-label">筛选</span>
      <el-input v-model="draft.name" size="small" class="mt-in" placeholder="模型名称" clearable @keyup.enter="applySearch">
        <template #prefix><el-icon><Search /></el-icon></template>
      </el-input>
      <el-input v-model="draft.path" size="small" class="mt-in" placeholder="路径关键词" clearable @keyup.enter="applySearch" />
      <span class="mt-filter-label">大小 GB</span>
      <div class="mt-size">
        <el-input-number v-model="draft.minGb" size="small" :min="0" :max="2048" :step="1" :precision="1" controls-position="right" placeholder="最小" class="mt-num" />
        <span class="mt-dash">—</span>
        <el-input-number v-model="draft.maxGb" size="small" :min="0" :max="4096" :step="1" :precision="1" controls-position="right" placeholder="最大" class="mt-num" />
      </div>
      <el-select v-model="draft.kind" size="small" class="mt-days">
        <el-option label="全部类型" value="" />
        <el-option label="GGUF" value="gguf" />
        <el-option label="HF 目录" value="hf" />
        <el-option label="散权重（全部）" value="weights" />
        <el-option-group v-if="weightCats.length" label="ComfyUI 类别">
          <el-option v-for="c in weightCats" :key="c" :label="c" :value="'cat:' + c" />
        </el-option-group>
      </el-select>
      <el-select v-model="draft.days" size="small" class="mt-days">
        <el-option label="全部时间" :value="0" />
        <el-option label="1 天内修改" :value="1" />
        <el-option label="7 天内修改" :value="7" />
        <el-option label="30 天内修改" :value="30" />
        <el-option label="90 天内修改" :value="90" />
        <el-option label="1 年内修改" :value="365" />
      </el-select>
      <el-button type="primary" size="small" @click="applySearch">
        <el-icon style="margin-right:4px"><Search /></el-icon>搜索
      </el-button>
      <el-button size="small" plain @click="resetFilters">重置</el-button>
    </div>

    <div v-if="models.length" class="mt-stats">
      <span class="mt-stat" :class="{ on: !applied.kind }" @click="pickKind('')" title="清除类型筛选">全部 {{ stats.total }}</span>
      <span class="mt-stat" :class="{ on: applied.kind === 'gguf' }" @click="pickKind('gguf')"
            :title="`GGUF 单文件，共 ${fmtBig(stats.gguf.size)}`">GGUF {{ stats.gguf.n }}</span>
      <span class="mt-stat" :class="{ on: applied.kind === 'hf' }" @click="pickKind('hf')"
            :title="`HuggingFace 目录，共 ${fmtBig(stats.hf.size)}`">HF 目录 {{ stats.hf.n }}</span>
      <span class="mt-stat" :class="{ on: applied.kind === 'weights' }" @click="pickKind('weights')"
            :title="`散权重，共 ${fmtBig(stats.weights.size)}`">散权重 {{ stats.weights.n }}</span>
      <span v-for="c in stats.topCats" :key="c.name" class="mt-stat mt-stat-cat"
            :class="{ on: applied.kind === 'cat:' + c.name }" @click="pickKind('cat:' + c.name)"
            :title="`类别 ${c.name}，共 ${fmtBig(c.size)}`">{{ c.name }} {{ c.n }}</span>
      <span class="mt-stat-sum">总占用 {{ fmtBig(stats.totalSize) }}<template v-if="filteredModels.length !== models.length"> · 筛选后 {{ filteredModels.length }} 项 {{ fmtBig(filteredSize) }}</template></span>
    </div>

    <el-empty v-if="!loading && !models.length" :description="emptyText" :image-size="60" />
    <el-empty v-else-if="!filteredModels.length" description="没有符合搜索条件的模型" :image-size="60">
      <el-button type="primary" plain size="small" @click="resetFilters">清空搜索</el-button>
    </el-empty>
    <el-table v-else :data="pagedModels" v-loading="loading" size="small" stripe @sort-change="onSort">
      <el-table-column label="模型" min-width="260" prop="name" sortable="custom">
        <template #default="{ row }">
          <div class="mt-name mt-jump" :title="row.name + '（点击在文件页定位）'" @click="jump(row)">{{ row.name }}
            <el-tag v-if="row.auxiliary" size="small" type="info" effect="plain" class="mt-aux"
                    :title="`附属文件（命中 ${row.auxiliary}）：可作为 --mmproj 等参数，不能作为主模型`">附属</el-tag>
          </div>
          <div class="mt-path mt-jump" :title="row.path + '（点击在文件页定位）'" @click="jump(row)">{{ row.path }}</div>
        </template>
      </el-table-column>
      <el-table-column label="类型" width="170" prop="kind" sortable="custom">
        <template #default="{ row }">
          <el-tag size="small" effect="plain"
                  :type="row.kind === 'hf' ? 'warning' : row.kind === 'weights' ? 'info' : 'success'">{{ kindLabel(row) }}</el-tag>
        </template>
      </el-table-column>
      <el-table-column label="大小" width="90" align="right" prop="size" sortable="custom">
        <template #default="{ row }">{{ fmtBytes(row.size) }}</template>
      </el-table-column>
      <el-table-column label="修改时间" width="100" align="right" prop="mtime" sortable="custom">
        <template #default="{ row }">{{ fmtDate(row.mtime) }}</template>
      </el-table-column>
      <el-table-column label="量化" width="180" prop="quant" sortable="custom">
        <template #default="{ row }">
          <el-tag v-if="row.quant" size="small" effect="plain" class="mt-quant" :title="row.quant">{{ row.quant }}</el-tag>
          <span v-else class="mt-muted">—</span>
        </template>
      </el-table-column>
      <el-table-column label="mmproj" min-width="180" prop="mmproj" sortable="custom">
        <template #default="{ row }">
          <template v-if="row.mmproj">
            <div class="mt-name" :title="row.mmproj_name">{{ row.mmproj_name }}</div>
            <div class="mt-path" :title="row.mmproj">{{ row.mmproj }}</div>
          </template>
          <span v-else class="mt-muted">—</span>
        </template>
      </el-table-column>
      <el-table-column label="占用服务" min-width="170" prop="used" sortable="custom">
        <template #default="{ row }">
          <!-- 单行：首个服务名（截断）+「+N」徽章，全量进 title——11 个实例竖排曾把行高撑到 285px -->
          <div v-if="row.used_by.length" class="mt-svc-cell">
            <el-tag size="small" type="success" effect="plain" class="mt-svc-tag" :title="row.used_by.join('、')">
              <span class="mt-svc-txt">{{ row.used_by[0] }}</span>
            </el-tag>
            <el-tag v-if="row.used_by.length > 1" size="small" type="success" effect="plain" class="mt-svc-more"
                    :title="row.used_by.join('、')">+{{ row.used_by.length - 1 }}</el-tag>
          </div>
          <span v-else class="mt-muted">—</span>
        </template>
      </el-table-column>
      <el-table-column label="适配预估" min-width="220" prop="fit" sortable="custom">
        <template #default="{ row }">
          <span v-if="row.kind === 'weights'" class="mt-muted">—</span>
          <template v-else>
            <el-tag :type="fitType(row.fit.level)" size="small">{{ fitLabel(row.fit.level) }}</el-tag>
            <div class="mt-fit-note">{{ row.fit.note }}</div>
          </template>
        </template>
      </el-table-column>
    </el-table>
    <div v-if="filteredModels.length" class="mt-pager-row">
      <el-pagination v-model:current-page="page" v-model:page-size="pageSize" :page-sizes="[10, 20, 50, 100, 200, 500]"
                     layout="total, sizes, prev, pager, next, jumper" :total="filteredModels.length"
                     size="small" background />
    </div>
  </div>
</template>

<script setup>
import { ref, computed, watch, onMounted, onBeforeUnmount } from 'vue'
import http from '../api/client'
import { api } from '../api'


// 与 ServiceTab 同构：hostId=mid（路由用），内部解析 db_id 调管理 API。
const props = defineProps({
  hostId: { type: String, required: true },
  active: { type: Boolean, default: false },
  hostLabel: { type: String, default: '' },
  // 引擎块语义（快照 capabilities 派生）：非 .gguf 清单型引擎（Strata/Basalt/SGLang/vLLM）
  // 的模型由服务自身的 pack/config 启动参数决定，浏览路径扫不到也换不了。
  engineDisplay: { type: String, default: '' },
  inventory: { type: Boolean, default: true },
  currentModel: { type: String, default: '' },
})
// 点名称/路径 → 通知上层切到文件 Tab 并定位（isDir：HF 目录本身就是目录，其余是文件）
const emit = defineEmits(['reveal'])
function jump(row) {
  emit('reveal', { path: row.path, isDir: row.kind === 'hf' })
}

const ctlDbId = ref(0)
// 模型 Tab（P0-2）：纯查看视图——清单读后台扫描落库的快照 + 显存适配预估；切换模型去服务页改 ExecStart。
const models = ref([])
const scan = ref(null)          // 后端 scan 状态：scanned_at/running/partial/skipped
let pollTimer = null

const emptyText = computed(() => {
  if (scan.value && scan.value.running) return '后台正在扫描本机模型，稍后自动刷新…（只扫本地盘挂载，网络挂载按配置跳过）'
  if (scan.value && scan.value.never_scanned) return '尚未完成首次扫描'
  return '本地盘挂载下未扫描到模型（网络挂载不扫描；可点【重扫】或检查主机是否挂错了盘）'
})
// 搜索：draft=输入框草稿，applied=点“搜索”后生效（回车同效）
const emptyFilter = () => ({ name: '', path: '', kind: '', minGb: 0, maxGb: 0, days: 0 })
const draft = ref(emptyFilter())
const applied = ref(emptyFilter())
const GB = 1024 * 1024 * 1024
const filteredModels = computed(() => {
  let list = models.value
  const name = applied.value.name.trim().toLowerCase()
  const path = applied.value.path.trim().toLowerCase()
  if (name) list = list.filter((m) => m.name.toLowerCase().includes(name))
  if (path) list = list.filter((m) => m.path.toLowerCase().includes(path))
  const k = applied.value.kind
  if (k) {
    if (k.startsWith('cat:')) {
      const c = k.slice(4)
      list = list.filter((m) => m.kind === 'weights' && (m.category || '') === c)
    } else {
      list = list.filter((m) => m.kind === k)
    }
  }
  if (applied.value.minGb > 0) list = list.filter((m) => m.size >= applied.value.minGb * GB)
  if (applied.value.maxGb > 0) list = list.filter((m) => m.size <= applied.value.maxGb * GB)
  if (applied.value.days > 0) {
    const cutoff = Date.now() / 1000 - applied.value.days * 86400
    list = list.filter((m) => m.mtime && m.mtime >= cutoff)
  }
  return list
})
function applySearch() {
  applied.value = { ...draft.value }
  page.value = 1
}
function resetFilters() {
  draft.value = emptyFilter()
  applied.value = emptyFilter()
  page.value = 1
}

// ── 受控排序 + 分页 ──
// 教训：el-table 原生 sortable 只排「传进去的行」；分页后表里只有当页数据，
// 跨页排序必坏——故排序上移到 computed（全量排完再切页），表头用 sortable="custom"。
const sortState = ref(null)   // { key, desc }
const COMPARATORS = {
  name: (a, b) => a.name.localeCompare(b.name, 'zh-Hans-CN', { sensitivity: 'base' }),
  kind: (a, b) => kindLabel(a).localeCompare(kindLabel(b)),
  size: (a, b) => a.size - b.size,
  mtime: (a, b) => (a.mtime || 0) - (b.mtime || 0),
  quant: (a, b) => (a.quant || 'zzz').localeCompare(b.quant || 'zzz'),
  mmproj: (a, b) => (a.mmproj_name || 'zzz').localeCompare(b.mmproj_name || 'zzz', 'zh-Hans-CN', { sensitivity: 'base' }),
  used: (a, b) => ((a.used_by && a.used_by.length) || 0) - ((b.used_by && b.used_by.length) || 0),
  fit: (a, b) => fitOrder(a.fit && a.fit.level) - fitOrder(b.fit && b.fit.level),
}
function onSort({ prop, order }) {
  sortState.value = prop && order ? { key: prop, desc: order === 'descending' } : null
  page.value = 1
}
const sortedModels = computed(() => {
  const list = filteredModels.value
  const s = sortState.value
  if (!s) return list
  const cmp = COMPARATORS[s.key]
  if (!cmp) return list
  return [...list].sort((a, b) => (s.desc ? -1 : 1) * cmp(a, b))
})
const page = ref(1)
const pageSize = ref(10)
const totalPages = computed(() => Math.max(1, Math.ceil(sortedModels.value.length / pageSize.value)))
// 轮询刷新后行数变少可能越界：钳回最后一页，防空页
watch(page, (v) => { if (v > totalPages.value) page.value = totalPages.value })
const pagedModels = computed(() => {
  const start = (Math.min(page.value, totalPages.value) - 1) * pageSize.value
  return sortedModels.value.slice(start, start + pageSize.value)
})

// ── 统计条：按快照全量算（全景不随筛选变），chips 点击=切类型筛选 ──
const stats = computed(() => {
  const g = { n: 0, size: 0 }, h = { n: 0, size: 0 }, w = { n: 0, size: 0 }
  const cats = new Map()
  let totalSize = 0
  for (const m of models.value) {
    totalSize += m.size || 0
    const b = m.kind === 'gguf' ? g : m.kind === 'hf' ? h : w
    b.n += 1; b.size += m.size || 0
    if (m.kind === 'weights' && m.category) {
      const c = cats.get(m.category) || { n: 0, size: 0 }
      c.n += 1; c.size += m.size || 0
      cats.set(m.category, c)
    }
  }
  const topCats = [...cats.entries()]
    .sort((a, b) => b[1].n - a[1].n || a[0].localeCompare(b[0]))
    .slice(0, 8).map(e => ({ name: e[0], n: e[1].n, size: e[1].size }))
  return { total: models.value.length, gguf: g, hf: h, weights: w, topCats, totalSize }
})
const filteredSize = computed(() => filteredModels.value.reduce((s, m) => s + (m.size || 0), 0))
function pickKind(k) {
  const next = applied.value.kind === k ? '' : k   // 再点一次=取消
  draft.value = { ...draft.value, kind: next }
  applied.value = { ...draft.value }
  page.value = 1
}
function fmtBig(bytes) {
  if (bytes == null) return '—'
  if (bytes >= 1024 ** 4) return (bytes / 1024 ** 4).toFixed(2) + ' TiB'
  return (bytes / 1024 ** 3).toFixed(1) + ' GiB'
}
const memory = ref(null)
const loading = ref(false)

function fmtGib(mb) {
  if (mb == null) return '—'
  return (mb / 1024).toFixed(2) + ' GiB'
}
function kindLabel(row) {
  if (row.kind === 'hf') return 'HF 目录'
  if (row.kind === 'weights') return row.category || '权重'
  return 'GGUF'
}
const weightCats = computed(() => {
  const cnt = new Map()
  for (const m of models.value) {
    if (m.kind === 'weights' && m.category) cnt.set(m.category, (cnt.get(m.category) || 0) + 1)
  }
  return [...cnt.entries()].sort((a, b) => b[1] - a[1] || a[0].localeCompare(b[0])).map(e => e[0])
})
function fmtBytes(bytes) {
  if (bytes == null) return '—'
  return (bytes / 1024 / 1024 / 1024).toFixed(2) + ' GiB'
}
function fmtDate(ts) {
  if (!ts) return '—'
  const d = new Date(ts * 1000)
  const p = (n) => String(n).padStart(2, '0')
  return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())}`
}
function fitType(level) {
  return { ok: 'success', tight: 'warning', no: 'danger' }[level] || 'info'
}
function fitLabel(level) {
  return { ok: '装得下', tight: '紧张', no: '装不下', unknown: '未知' }[level] || level
}
function fitOrder(level) {
  return { ok: 0, tight: 1, no: 2, unknown: 3 }[level] ?? 4
}

async function loadModels() {
  if (!ctlDbId.value) return
  loading.value = true
  try {
    const data = await http.get(`/hosts/${ctlDbId.value}/models`)
    models.value = data.models || []
    scan.value = data.scan || null
    memory.value = data.memory
    // 后台在扫：3s 后自动再来一次（上限 ~2min，防永续轮询）
    if (scan.value && scan.value.running) {
      if (pollTimer) clearTimeout(pollTimer)
      if ((pollCount += 1) <= 40) pollTimer = setTimeout(() => loadModels(), 3000)
    } else if (pollTimer) {
      clearTimeout(pollTimer); pollTimer = null; pollCount = 0
    }
  } catch (e) { /* client 已提示 */ } finally {
    loading.value = false
  }
}
let pollCount = 0

function fmtScanTime(ts) {
  const d = new Date(ts * 1000)
  const p = (n) => String(n).padStart(2, '0')
  return `${p(d.getMonth() + 1)}-${p(d.getDate())} ${p(d.getHours())}:${p(d.getMinutes())}`
}

async function rescanNow() {
  // 乐观置 running：GET /models 要 ~1s（SSH 现算 used_by），
  // 不抢先标记则点击后 1 秒内指示不亮，用户以为没反应。
  scan.value = { ...(scan.value || {}), running: true }
  try {
    await http.post(`/hosts/${ctlDbId.value}/models/rescan`)
    pollCount = 0
    loadModels()
  } catch (e) { /* client 已提示 */ loadModels() }
}

onMounted(async () => {
  try {
    const hosts = await api.hosts()
    const h = hosts.find((x) => x.id === props.hostId)
    if (h) ctlDbId.value = h.db_id
  } catch (e) { /* 忽略，loadModels 会静默失败 */ }
  loadModels()
})
// v-show 不重挂：切回模型 Tab 时后台扫描可能已完成，重新拉一次清单（同对话页修法）
watch(() => props.active, (v) => { if (v) loadModels() })
onBeforeUnmount(() => { if (pollTimer) clearTimeout(pollTimer) })
</script>

<style scoped>
.ctl-toolbar { display: flex; flex-wrap: wrap; align-items: center; gap: 10px; }
.mt-title { font-weight: 600; }
.mt-search-row { flex-wrap: wrap; margin-top: 10px; }
.mt-filter-label { font-size: 12px; color: var(--text-dim, #888); white-space: nowrap; }
.mt-in { width: 190px; }
.mt-size { display: inline-flex; align-items: center; gap: 4px; }
.mt-num { width: 88px; }
.mt-dash { color: var(--text-dim, #888); }
.mt-days { width: 130px; }
.mt-mem { display: inline-flex; gap: 6px; align-items: center; flex-wrap: wrap; }
.mt-mem-tag { font-family: var(--font-mono, monospace); }
.mt-mem-none { color: var(--text-dim, #888); font-size: 12px; }
/* 名称/路径单行截断（用户「这里展示有问题」：长哈希名/深路径 break-all 折 4-6 行，
   行高被撑到 147px+；完整值进 title 悬停） */
.mt-name { font-weight: 500; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
.mt-jump { cursor: pointer; }
.mt-jump:hover { color: var(--lc-primary, #409eff); text-decoration: underline; }
.mt-path {
  font-size: 11px;
  color: var(--text-dim, #888);
  font-family: var(--font-mono, monospace);
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}
.mt-quant { max-width: 100%; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; vertical-align: middle; }
.mt-muted { color: var(--text-dim, #888); }
.mt-scan-meta { font-size: 12px; color: var(--text-dim, #888); white-space: nowrap; }
.mt-scan-meta.busy { color: var(--lc-primary, #409eff); animation: mt-breathe 1.6s ease-in-out infinite; }
@keyframes mt-breathe { 50% { opacity: 0.45; } }
.mt-scan-warn { color: #e6a23c; margin-left: 6px; cursor: help; }
.mt-scan-skip { margin-left: 6px; cursor: help; opacity: 0.75; }
.mt-svc-cell { display: flex; align-items: center; gap: 4px; min-width: 0; }
.mt-svc-tag { min-width: 0; overflow: hidden; }
.mt-svc-txt { display: block; max-width: 150px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.mt-svc-more { flex: none; }
.mt-fit-note { font-size: 11px; color: var(--text-dim, #888); margin-top: 3px; }
.mt-stats { display: flex; flex-wrap: wrap; align-items: center; gap: 6px; margin-top: 10px; }
.mt-stat {
  font-size: 12px;
  padding: 2px 9px;
  border-radius: 10px;
  border: 1px solid transparent;
  background: var(--inset-bg, rgba(255, 255, 255, 0.05));
  color: var(--text-dim, #999);
  cursor: pointer;
  user-select: none;
  white-space: nowrap;
}
.mt-stat:hover { color: var(--lc-primary, #409eff); }
.mt-stat.on {
  color: var(--lc-primary, #409eff);
  border-color: var(--lc-primary, #409eff);
  background: rgba(64, 158, 255, 0.12);
}
.mt-stat-cat { opacity: 0.85; }
.mt-stat-sum { font-size: 12px; color: var(--text-dim, #888); margin-left: 8px; font-family: var(--font-mono, monospace); }
.mt-pager-row { display: flex; justify-content: center; margin-top: 10px; }
</style>
