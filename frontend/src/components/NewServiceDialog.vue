<template>
  <el-dialog
    :model-value="modelValue"
    @update:model-value="$emit('update:modelValue', $event)"
    title="新建服务"
    width="720px"
    destroy-on-close
   :teleported="false">
    <el-alert
      type="info"
      :closable="false"
      class="mb12"
      title="将在目标主机的 /etc/systemd/system 下创建新的 .service 单元文件，创建后自动执行 daemon-reload。已存在的同名服务会被拒绝。"
    />
    <el-alert
      :type="hasIdentity ? 'success' : 'warning'"
      :closable="false"
      class="mb12"
      :title="sourceText"
      :description="sourceHint"
    />
    <el-alert
      v-if="secretNote"
      type="warning"
      :closable="false"
      class="mb12"
      :title="secretNote"
    />
    <el-form label-position="top">
      <div class="form-grid">
        <el-form-item label="服务名" required>
          <el-input v-model="form.name" :placeholder="suggestedName" @input="onNameInput">
            <template #append>.service</template>
          </el-input>
        </el-form-item>
        <el-form-item label="描述">
          <el-input v-model="form.description" placeholder="可选，如 Qwen3 27B 推理服务" />
        </el-form-item>
      </div>
      <el-form-item label="可执行文件路径" required>
        <el-input v-model="form.executable" :placeholder="exePlaceholder">
          <template #prefix><el-icon><Monitor /></el-icon></template>
          <template #append>
            <el-button @click="openBrowse('executable')">
              <el-icon style="margin-right: 4px"><Folder /></el-icon>浏览
            </el-button>
          </template>
        </el-input>
      </el-form-item>
      <div v-if="!isLlama" class="engine-note">
        <span>端口 {{ enginePort || '—' }} 上的引擎是 <b>{{ engineLabel || '未识别' }}</b>，
          它不认 llama.cpp 的 --ctx-size/--model 那套参数，启动参数照下面这行现命令行改。</span>
        <el-link type="primary" :underline="false" @click="llamaWizard = !llamaWizard">
          {{ llamaWizard ? '收起 llama.cpp 参数向导' : '这其实是 llama.cpp 服务，展开参数向导' }}
        </el-link>
      </div>
      <div v-if="showLlamaFields" class="form-grid">
        <el-form-item label="模型文件（.gguf）">
          <el-input v-model="form.model" placeholder="如 /share/models/Qwen3-27B-Q4_K_M.gguf">
            <template #append>
              <el-button @click="openBrowse('model')">
                <el-icon style="margin-right: 4px"><Folder /></el-icon>浏览
              </el-button>
            </template>
          </el-input>
        </el-form-item>
        <el-form-item label="mmproj 文件（视觉，可选）">
          <el-input v-model="form.mmproj" placeholder="如 /share/models/Qwen3-27B-mmproj.gguf">
            <template #append>
              <el-button @click="openBrowse('mmproj')">
                <el-icon style="margin-right: 4px"><Folder /></el-icon>浏览
              </el-button>
            </template>
          </el-input>
        </el-form-item>
        <el-form-item label="Chat 模板（.jinja，可选）">
          <el-input v-model="form.chatTemplate" placeholder="如 /share/templates/chat.jinja">
            <template #append>
              <el-button @click="openBrowse('chatTemplate')">
                <el-icon style="margin-right: 4px"><Folder /></el-icon>浏览
              </el-button>
            </template>
          </el-input>
        </el-form-item>
        <el-form-item label="LoRA 文件（.gguf，可选）">
          <el-input v-model="form.lora" placeholder="如 /share/lora/xxx.gguf">
            <template #append>
              <el-button @click="openBrowse('lora')">
                <el-icon style="margin-right: 4px"><Folder /></el-icon>浏览
              </el-button>
            </template>
          </el-input>
        </el-form-item>
      </div>
      <el-form-item label="其他启动参数（空格分隔，与命令行一致）">
        <el-input
          v-model="form.args"
          type="textarea"
          :rows="3"
          :placeholder="argsPlaceholder"
        />
        <div v-if="liveCmdline" class="live-cmd">
          <span class="lc-tag">现命令行（pid {{ identity.pid }}）</span>{{ liveCmdline }}
        </div>
      </el-form-item>
      <div class="form-grid">
        <el-form-item label="重启策略">
          <el-select v-model="form.restart" style="width: 100%">
            <el-option label="不重启（no）" value="no" />
            <el-option label="总是重启（always）" value="always" />
            <el-option label="失败时重启（on-failure）" value="on-failure" />
          </el-select>
        </el-form-item>
        <el-form-item label="开机自启">
          <el-switch v-model="form.enabled" active-text="是" inactive-text="否" />
        </el-form-item>
      </div>
    </el-form>

    <div class="preview-title">单元文件预览</div>
    <div class="preview-box">{{ preview }}</div>

    <FileBrowser
      v-if="browsing"
      :host-id="store.currentHostId"
      :roots="browseRoots"
      :initial-path="browseInitialPath"
      :initial-pattern="browsePattern"
      @select="onBrowseSelect"
      @close="browsing = false"
    />

    <template #footer>
      <el-button @click="$emit('update:modelValue', false)">取消</el-button>
      <el-button type="primary" :loading="saving" @click="create">创建并 daemon-reload</el-button>
    </template>
  </el-dialog>
</template>

<script setup>
import { computed, reactive, ref, watch } from 'vue'
import { ElMessage } from 'element-plus/es/components/message/index.mjs'
import http from '../api/client'
import { useAuthStore } from '../stores/auth'
import FileBrowser from './FileBrowser.vue'

const props = defineProps({
  modelValue: Boolean,
  // 引擎与进程身份来自快照（HostDetailView 传入），不是本地写死的模板：
  //   engine   快照 engine 块：type / detected_type / display / port
  //   identity host_metrics.process_identity：pid / psrc / comm / argv0 / exe / unit
  //   process  host_metrics.process：cmdline（端口上那个进程正在用的命令行）
  engine: { type: Object, default: () => ({}) },
  identity: { type: Object, default: () => ({}) },
  process: { type: Object, default: () => ({}) },
  hostLabel: { type: String, default: '' },
})
const emit = defineEmits(['update:modelValue', 'created'])
const store = useAuthStore()
const saving = ref(false)
const browsing = ref(false)
const browseTarget = ref('')

// —— 默认值来源：引擎端口上那个活着的进程 ——
// exe 是 /proc/<pid>/exe 的绝对路径（argv[0] 可以相对、可以改名，这个不会），
// systemd 的 ExecStart 只认绝对路径，所以可执行文件取 exe、参数取它的命令行。
const engineType = computed(() => {
  const t = props.engine.detected_type || props.engine.type || ''
  return t === 'auto' ? '' : t
})
const engineLabel = computed(() => props.engine.display || engineType.value || '')
const isLlama = computed(() => engineType.value === 'llama_cpp')
const llamaWizard = ref(false)
const showLlamaFields = computed(() => isLlama.value || llamaWizard.value)
const enginePort = computed(() => Number(props.identity.port || props.engine.port || 0))
const hasIdentity = computed(() => !!props.identity.pid)
const identityExe = computed(() => (props.identity.exe || '').trim())
// 可执行文件优先照 argv[0]：venv/包装脚本启动时，argv[0] 是 .venv/bin/python（带环境），
// 而 /proc/pid/exe 已被内核解析成 /usr/bin/python3.12——写进 ExecStart 会丢 venv，服务起不来。
// argv[0] 是相对路径或被改名时才退回 exe（systemd 只认绝对路径）。
const wizardExe = computed(() => {
  const a = (props.identity.argv0 || '').trim()
  if (a.startsWith('/')) return a
  return identityExe.value
})
const exeNote = computed(() => {
  const a = (props.identity.argv0 || '').trim()
  const e = identityExe.value
  if (a.startsWith('/') && e && e !== a) {
    return `注意：argv[0] 是 ${a}，内核记录的真实解释器是 ${e}（符号链接解析后的结果）。`
      + '向导按 argv[0] 填，是为了保住 venv/包装脚本带的环境；照真实解释器填会丢环境。'
  }
  return ''
})
const liveCmdline = computed(() => (props.process.cmdline || '').trim())
const liveArgs = computed(() => {
  const toks = liveCmdline.value.split(/\s+/).filter(Boolean)
  return toks.length > 1 ? toks.slice(1).join(' ') : ''
})
const hostAlias = computed(
  () => store.currentHost?.name || props.hostLabel || String(store.currentHostId || 'engine'),
)
// 单元名用主机的 ASCII id（和 URL 里的 mid 一致），别把中文别名硬啃成半截拼音
const hostSlug = computed(() => String(store.currentHost?.id || hostAlias.value || 'engine'))
const PSRC_TEXT = { port: '按端口反查', name: '按进程名', cmdline: '按命令行', argv0: '按 argv[0]' }
const sourceText = computed(() => {
  if (!hasIdentity.value) {
    return `端口 ${enginePort.value || '—'} 上没有正在运行的进程：可执行文件与参数都要手填`
  }
  const how = PSRC_TEXT[props.identity.psrc] || '端口反查'
  return `默认值取自端口 ${enginePort.value || '—'} 上正在跑的 ${engineLabel.value || '进程'}（pid ${props.identity.pid}，${how}）`
})
const sourceHint = computed(() => {
  if (!hasIdentity.value) {
    return '引擎起来之后再开这个向导，可执行文件和参数会自动带入；现在也可以直接手填或用【浏览】选。'
  }
  const base = '可执行文件照该进程的 argv[0]，参数照抄它的命令行（引号不保留，创建前逐条核对）。要换模型、换端口，直接改。'
  return exeNote.value ? `${exeNote.value} ${base}` : base
})
const exePlaceholder = computed(() => wizardExe.value
  || '绝对路径（可用【浏览】选，如 /share/AI/.../bin/xxx）')
const argsPlaceholder = computed(() => {
  if (isLlama.value) return '--n-gpu-layers 99 --ctx-size 8192 --port 8080 --host 0.0.0.0'
  if (liveArgs.value) return '照上面的现命令行改'
  return `按 ${engineLabel.value || '该引擎'}自己的参数格式填（空格分隔）`
})
const suggestedName = computed(() => {
  const base = `${engineType.value || 'engine'}-${hostSlug.value}`
  return base.replace(/[^A-Za-z0-9._@-]/g, '-').replace(/-+/g, '-').replace(/^[-.]+|[-.]+$/g, '')
})
// 照抄命令行有个副作用：密钥也在命令行里，抄完就落进 /etc/systemd/system 的明文文件
const SECRET_FLAG_RE = /--(api-key|api-key-file|auth-token|secret|password|token)\b/i
const secretNote = computed(() => {
  if (!SECRET_FLAG_RE.test(liveArgs.value)) return ''
  return '现命令行里有密钥参数，照抄会把它写进 /etc/systemd/system 下的明文单元文件。'
    + '建议改用 EnvironmentFile=（环境变量）或密钥文件，而不是命令行明文——命令行全局可读（ps、/proc）。'
})
const suggestedDesc = computed(() => {
  const who = engineLabel.value || '推理引擎'
  return enginePort.value ? `${who} @ ${hostAlias.value}:${enginePort.value}` : `${who} @ ${hostAlias.value}`
})

// llama.cpp 的文件参数有专门的选择框，从现命令行里拆出来，避免 ExecStart 里重复 --model
const FILE_FLAGS = {
  '--model': 'model', '-m': 'model', '--mmproj': 'mmproj',
  '--chat-template': 'chatTemplate', '--chat-template-file': 'chatTemplate', '--lora': 'lora',
}
function takeFileFlags(argstr) {
  const toks = argstr.split(/\s+/).filter(Boolean)
  const files = {}
  const rest = []
  for (let i = 0; i < toks.length; i++) {
    const key = FILE_FLAGS[toks[i]]
    if (key && i + 1 < toks.length) { files[key] = toks[++i]; continue }
    rest.push(toks[i])
  }
  return { files, rest: rest.join(' ') }
}


const BROWSE_META = {
  executable: { pattern: '' },
  model: { pattern: '*.gguf' },
  mmproj: { pattern: '*mmproj*' },
  chatTemplate: { pattern: '*.jinja' },
  lora: { pattern: '*.gguf' },
}

const browseRoots = computed(() => {
  const roots = (store.currentHost?.browse_paths || '')
    .split(',')
    .map((s) => s.trim())
    .filter(Boolean)
  return roots.length ? roots : ['/']
})

const browsePattern = computed(() => BROWSE_META[browseTarget.value]?.pattern || '')

const browseInitialPath = computed(() => {
  const s = (form[browseTarget.value] || '').replace(/\/+$/, '')
  if (!s || s === '/') return '/'
  return s.slice(0, s.lastIndexOf('/')) || '/'
})

function openBrowse(key) {
  browseTarget.value = key
  browsing.value = true
}

function onBrowseSelect(path) {
  form[browseTarget.value] = path
  browsing.value = false
}

const form = reactive({
  name: '',
  description: '',
  executable: '',
  model: '',
  mmproj: '',
  chatTemplate: '',
  lora: '',
  args: '',
  restart: 'no',
  enabled: false,
})

watch(() => props.modelValue, (v) => {
  if (!v) return
  // 每次打开都按"当前端口上跑的是什么"重填，不保留上一次的引擎
  llamaWizard.value = false
  form.name = suggestedName.value
  form.description = suggestedDesc.value
  form.executable = wizardExe.value
  form.model = ''
  form.mmproj = ''
  form.chatTemplate = ''
  form.lora = ''
  if (isLlama.value) {
    const split = takeFileFlags(liveArgs.value)
    Object.assign(form, split.files)
    form.args = split.rest
  } else {
    form.args = liveArgs.value
  }
  form.restart = 'no'
  form.enabled = false
})

function onNameInput(v) {
  form.name = v.replace(/\.service$/i, '').replace(/[^A-Za-z0-9._@-]/g, '')
}

const fullName = computed(() => (form.name ? `${form.name}.service` : ''))

const preview = computed(() => {
  const lines = ['[Unit]']
  lines.push(`Description=${form.description || suggestedDesc.value || fullName.value}`)
  lines.push('After=network.target')
  lines.push('')
  lines.push('[Service]')
  lines.push('Type=simple')
  const q = (v) => (/\s/.test(v) ? `"${v}"` : v)
  const fileArgs = [
    form.model && `--model ${q(form.model)}`,
    form.mmproj && `--mmproj ${q(form.mmproj)}`,
    form.chatTemplate && `--chat-template ${q(form.chatTemplate)}`,
    form.lora && `--lora ${q(form.lora)}`,
  ].filter(Boolean)
  const cmd = [form.executable, form.args.trim(), ...fileArgs].filter(Boolean).join(' ')
  lines.push(`ExecStart=${cmd}`)
  lines.push(`Restart=${form.restart}`)
  lines.push('')
  if (form.enabled) {
    lines.push('[Install]')
    lines.push('WantedBy=multi-user.target')
    lines.push('')
  }
  return lines.join('\n').trimEnd()
})

async function create() {
  if (!fullName.value) {
    ElMessage.warning('请填写服务名')
    return
  }
  if (!form.executable.trim()) {
    ElMessage.warning('请填写可执行文件路径')
    return
  }
  // systemd 的 ExecStart 只认绝对路径：argv[0] 那种 ./foo 写进去服务根本起不来
  if (!form.executable.trim().startsWith('/')) {
    ElMessage.warning('可执行文件必须是绝对路径（systemd ExecStart 不认相对路径）')
    return
  }
  saving.value = true
  try {
    const data = await http.post(
      '/services',
      { name: fullName.value, content: preview.value },
      { params: { host_id: store.currentHostId } },
    )
    ElMessage.success(`已创建 ${data.created} 并 daemon-reload`)
    emit('update:modelValue', false)
    emit('created')
  } finally {
    saving.value = false
  }
}
</script>

<style scoped>
.mb12 { margin-bottom: 12px; }
.form-grid { display: grid; grid-template-columns: 1fr 1fr; gap: 0 14px; }
.engine-note {
  display: flex; align-items: center; justify-content: space-between; gap: 12px;
  margin: 0 0 12px; padding: 6px 10px; font-size: 12px;
  border: 1px solid var(--lc-border, #2a3550); border-radius: 6px;
  background: var(--lc-bg-soft, rgba(255, 255, 255, 0.03)); color: var(--lc-text-dim, #93a3c0);
}
.live-cmd {
  margin-top: 6px; padding: 5px 8px; font-size: 11px; line-height: 1.5;
  font-family: var(--lc-mono, ui-monospace, monospace); word-break: break-all;
  border-radius: 5px; background: rgba(0, 0, 0, 0.25); color: var(--lc-text-dim, #8fa0bd);
}
.live-cmd .lc-tag {
  margin-right: 8px; padding: 0 5px; border-radius: 3px; font-size: 10px;
  background: rgba(90, 160, 255, 0.16); color: var(--lc-accent, #7fb2ff);
}
</style>
