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

    <el-empty v-if="!loading && !models.length" :description="emptyText" :image-size="60" />
    <el-empty v-else-if="!filteredModels.length" description="没有符合搜索条件的模型" :image-size="60">
      <el-button type="primary" plain size="small" @click="resetFilters">清空搜索</el-button>
    </el-empty>
    <el-table v-else :data="filteredModels" v-loading="loading" size="small" stripe>
      <el-table-column label="模型" min-width="260" sortable :sort-method="(a, b) => a.name.localeCompare(b.name, 'zh-Hans-CN', { sensitivity: 'base' })">
        <template #default="{ row }">
          <div class="mt-name mt-jump" title="在文件页中定位" @click="jump(row)">{{ row.name }}
            <el-tag v-if="row.auxiliary" size="small" type="info" effect="plain" class="mt-aux"
                    :title="`附属文件（命中 ${row.auxiliary}）：可作为 --mmproj 等参数，不能作为主模型`">附属</el-tag>
          </div>
          <div class="mt-path mt-jump" title="在文件页中定位" @click="jump(row)">{{ row.path }}</div>
        </template>
      </el-table-column>
      <el-table-column label="类型" width="170" sortable :sort-method="(a, b) => kindLabel(a).localeCompare(kindLabel(b))">
        <template #default="{ row }">
          <el-tag size="small" effect="plain"
                  :type="row.kind === 'hf' ? 'warning' : row.kind === 'weights' ? 'info' : 'success'">{{ kindLabel(row) }}</el-tag>
        </template>
      </el-table-column>
      <el-table-column label="大小" width="90" align="right" sortable :sort-method="(a, b) => a.size - b.size">
        <template #default="{ row }">{{ fmtBytes(row.size) }}</template>
      </el-table-column>
      <el-table-column label="修改时间" width="100" align="right" sortable :sort-method="(a, b) => (a.mtime || 0) - (b.mtime || 0)">
        <template #default="{ row }">{{ fmtDate(row.mtime) }}</template>
      </el-table-column>
      <el-table-column label="量化" width="110" sortable :sort-method="(a, b) => (a.quant || 'zzz').localeCompare(b.quant || 'zzz')">
        <template #default="{ row }">
          <el-tag v-if="row.quant" size="small" effect="plain">{{ row.quant }}</el-tag>
          <span v-else class="mt-muted">—</span>
        </template>
      </el-table-column>
      <el-table-column label="mmproj" min-width="180" sortable :sort-method="(a, b) => (a.mmproj_name || 'zzz').localeCompare(b.mmproj_name || 'zzz', 'zh-Hans-CN', { sensitivity: 'base' })">
        <template #default="{ row }">
          <template v-if="row.mmproj">
            <div class="mt-name">{{ row.mmproj_name }}</div>
            <div class="mt-path">{{ row.mmproj }}</div>
          </template>
          <span v-else class="mt-muted">—</span>
        </template>
      </el-table-column>
      <el-table-column label="占用服务" min-width="150" sortable :sort-method="(a, b) => ((a.used_by && a.used_by.length) || 0) - ((b.used_by && b.used_by.length) || 0)">
        <template #default="{ row }">
          <el-tag v-for="s in row.used_by" :key="s" size="small" type="success" effect="plain" class="mt-svc-tag">{{ s }}</el-tag>
          <span v-if="!row.used_by.length" class="mt-muted">—</span>
        </template>
      </el-table-column>
      <el-table-column label="适配预估" min-width="220" sortable :sort-method="(a, b) => fitOrder(a.fit && a.fit.level) - fitOrder(b.fit && b.fit.level)">
        <template #default="{ row }">
          <span v-if="row.kind === 'weights'" class="mt-muted">—</span>
          <template v-else>
            <el-tag :type="fitType(row.fit.level)" size="small">{{ fitLabel(row.fit.level) }}</el-tag>
            <div class="mt-fit-note">{{ row.fit.note }}</div>
          </template>
        </template>
      </el-table-column>
    </el-table>
  </div>
</template>

<script setup>
import { ref, computed, onMounted } from 'vue'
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
// 模型 Tab（P0-2）：纯查看视图——清单 + 显存适配预估；切换模型去服务页改 ExecStart。
const models = ref([])

// 空态文案按引擎能力区分：清单型引擎（llama.cpp / NInfer）扫不到 .gguf 是「浏览路径不对」，
// 值得提示去改路径；pack/config 型引擎（Strata / Basalt / SGLang / vLLM）本来就扫不到、
// 也不在本页切换，提示改路径等于把人往死胡同里指。
const emptyText = computed(() => {
  if (props.inventory) return '浏览路径下未扫描到模型（.gguf / HF 目录 / 散权重均无；可在【主机管理】调整浏览路径）'
  const engName = props.engineDisplay || '该引擎'
  const cur = props.currentModel ? `；当前加载：${props.currentModel}` : ''
  return `${engName} 的模型由服务自身的 pack / config 启动参数决定，本页只列浏览路径扫到的模型清单${cur}`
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
}
function resetFilters() {
  draft.value = emptyFilter()
  applied.value = emptyFilter()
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
    memory.value = data.memory
  } catch (e) { /* client 已提示 */ } finally {
    loading.value = false
  }
}

onMounted(async () => {
  try {
    const hosts = await api.hosts()
    const h = hosts.find((x) => x.id === props.hostId)
    if (h) ctlDbId.value = h.db_id
  } catch (e) { /* 忽略，loadModels 会静默失败 */ }
  loadModels()
})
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
.mt-name { font-weight: 500; }
.mt-jump { cursor: pointer; }
.mt-jump:hover { color: var(--lc-primary, #409eff); text-decoration: underline; }
.mt-path {
  font-size: 11px;
  color: var(--text-dim, #888);
  font-family: var(--font-mono, monospace);
  word-break: break-all;
}
.mt-muted { color: var(--text-dim, #888); }
.mt-svc-tag { margin-right: 4px; }
.mt-fit-note { font-size: 11px; color: var(--text-dim, #888); margin-top: 3px; }
</style>
