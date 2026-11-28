<template>
  <div class="model glass">
    <div class="panel-head">
      <span class="panel-title">模型</span>
      <el-popover v-if="metaRows.length" trigger="hover" :width="460" popper-class="model-pop">
        <template #reference>
          <span class="meta-trigger mono">{{ metaRows.length }} 项 · 悬停查看</span>
        </template>
        <div class="pop-kv">
          <template v-for="[k, v] in metaRows" :key="k">
            <span class="pk">{{ k }}</span><span class="pv mono">{{ v }}</span>
          </template>
        </div>
      </el-popover>
    </div>

    <template v-if="hasData">
      <div class="model-name-row">
        <span class="mname">{{ model.name || '—' }}</span>
        <span v-if="model.ftype" class="badge dim mono">{{ model.ftype }}</span>
      </div>
      <div class="kv"><span class="k">路径</span><span class="v mono ellipsis" :title="model.path">{{ model.path || '—' }}</span></div>
      <div class="grid2">
        <div v-for="[k, v] in compactRows" :key="k" class="kv"><span class="k">{{ k }}</span><span class="v mono">{{ v }}</span></div>
      </div>
      <div class="kv mod-row">
        <span class="k">模态</span>
        <span class="v">
          <span class="tag" :class="{ on: modalities.vision }">vision</span>
          <span class="tag" :class="{ on: modalities.video }">video</span>
          <span class="tag" :class="{ on: modalities.audio }">audio</span>
        </span>
      </div>
    </template>
    <div v-else class="placeholder"><span class="icon">⌁</span>暂无模型数据</div>
  </div>
</template>

<script setup>
import { computed } from 'vue'
import { fmtNum, fmtBytes, fmtSize, fmtParams } from '../utils'

const props = defineProps({
  model: { type: Object, default: () => ({}) }
})

const hasData = computed(() => !!(props.model.name || props.model.path))
const modalities = computed(() => props.model.modalities || {})
const mmprojText = computed(() => {
  const p = props.model.mmproj_path
  if (!p) return null
  const s = props.model.mmproj_size ? ` · ${fmtSize(props.model.mmproj_size)}` : ''
  return p.split('/').pop() + s
})

// 常驻只留必有值；缺值行直接消失（不再一排横杠）
const compactRows = computed(() => {
  const m = props.model
  const rows = []
  if (m.n_params) rows.push(['参数量', fmtParams(m.n_params)])
  if (m.n_layers) rows.push(['层数', `${fmtNum(m.n_layers)} 层`])
  if (m.file_size) rows.push(['文件体积', fmtSize(m.file_size)])
  const ctxv = m.n_ctx ?? m.max_model_len
  if (ctxv) rows.push(['上下文', fmtNum(ctxv)])
  if (m.n_vocab) rows.push(['词表', fmtNum(m.n_vocab)])
  if (m.mtp_layers) rows.push(['MTP 头', `${m.mtp_layers} 层`])
  return rows
})

// 其余全量元数据进悬停（popper）——只列有值的行
const metaRows = computed(() => {
  const m = props.model
  const pairs = [
    ['路径', m.path],
    ['参数量', m.n_params ? `${fmtNum(m.n_params)} (${fmtParams(m.n_params)})` : null],
    ['文件体积', m.file_size ? fmtSize(m.file_size) : null],
    ['量化', m.quantization || m.ftype || null],
    ['嵌入维度', m.hidden_size != null ? fmtNum(m.hidden_size) : (m.n_embd != null ? fmtNum(m.n_embd) : null)],
    ['FFN 维度', m.intermediate_size != null ? fmtNum(m.intermediate_size) : null],
    ['注意力头', m.n_heads != null ? fmtNum(m.n_heads) : null],
    ['KV 头', m.n_kv_heads != null ? fmtNum(m.n_kv_heads) : null],
    ['MoE 专家', m.n_experts != null
      ? `${fmtNum(m.n_experts)}${m.n_experts_active != null ? `（每 token 激活 ${m.n_experts_active}）` : ''}`
      : null],
    ['MTP 头', m.mtp_layers != null ? `${m.mtp_layers} 层` : null],
    ['权重字节', m.weight_bytes != null ? fmtBytes(m.weight_bytes) : null],
    ['目录字节', m.dir_size != null ? fmtBytes(m.dir_size) : null],
    ['架构', m.arch || m.model_type || null],
    ['词表大小', m.n_vocab != null ? fmtNum(m.n_vocab) : null],
    ['vocab_type', m.vocab_type ?? null],
    ['n_ctx', m.n_ctx != null ? fmtNum(m.n_ctx) : null],
    ['最大上下文', m.max_model_len != null ? fmtNum(m.max_model_len) : null],
    ['n_ctx_train', m.n_ctx_train != null ? fmtNum(m.n_ctx_train) : null],
    ['KV 缓存', m.kv_cache_dtype ?? null],
    ['mmproj', mmprojText.value],
    ['能力', (m.capabilities || []).join(', ') || null],
    ['来源', m.owned_by ?? null],
  ]
  return pairs.filter(([, v]) => v !== null && v !== undefined && v !== '')
})
</script>

<style scoped>
.model { padding: 12px 16px; }
.panel-head { display: flex; align-items: center; justify-content: space-between; gap: 8px; margin-bottom: 8px; }
.panel-title { font-size: 11px; color: var(--text-dim); letter-spacing: 1px; white-space: nowrap; }
.model-name-row { display: flex; align-items: baseline; gap: 8px; margin-bottom: 6px; min-width: 0; }
.mname { font-size: 14px; font-weight: 600; color: var(--cyan); overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.kv { display: flex; gap: 8px; font-size: 12px; min-width: 0; margin-bottom: 5px; }
.k { color: var(--text-dim); flex: 0 0 66px; }
.v { color: var(--text); min-width: 0; word-break: break-all; }
.v.ellipsis { white-space: nowrap; overflow: hidden; text-overflow: ellipsis; word-break: normal; }
.grid2 { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); column-gap: 14px; }
.mod-row { margin-top: 2px; }
.meta-trigger {
  font-size: 10px; color: var(--cyan);
  border: 1px dashed rgba(0, 229, 255, 0.45); border-radius: 3px;
  padding: 2px 8px; cursor: default; white-space: nowrap;
}
.tag {
  display: inline-block;
  padding: 1px 8px;
  border-radius: 8px;
  font-size: 10px;
  margin-right: 6px;
  border: 1px solid rgba(143, 163, 200, 0.25);
  color: var(--text-faint);
}
.tag.on { color: var(--green); border-color: rgba(0, 255, 157, 0.4); background: rgba(0, 255, 157, 0.07); }
.placeholder { color: var(--text-faint); font-size: 12px; padding: 14px 2px; }
</style>
