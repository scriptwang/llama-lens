<template>
  <el-drawer :model-value="modelValue" @update:model-value="$emit('update:modelValue', $event)" title="主机管理" size="640px" :teleported="false">
    <div class="toolbar">
      <el-button type="primary" size="small" @click="openCreate">
        <el-icon><Plus /></el-icon>新建主机
      </el-button>
    </div>
    <el-table :data="hosts" size="small">
      <el-table-column prop="alias" label="别名" width="90" />
      <el-table-column label="地址" min-width="140">
        <template #default="{ row }">{{ row.host }}:{{ row.port }}</template>
      </el-table-column>
      <el-table-column prop="username" label="用户" width="70" />
      <el-table-column label="浏览路径" min-width="120">
        <template #default="{ row }">
          <span v-if="row.browse_paths" class="bp">{{ row.browse_paths }}</span>
          <span v-else class="bp-empty">未配置</span>
        </template>
      </el-table-column>
      <el-table-column label="操作" width="280">
        <template #default="{ row }">
          <div class="row-ops">
            <el-button size="small" text type="primary" :loading="testingId === row.id" @click="test(row)">测试</el-button>
            <el-button size="small" text type="primary" :loading="connTestingId === row.id" @click="testConnectivity(row)">连通性</el-button>
            <el-button size="small" text type="primary" @click="openEdit(row)">编辑</el-button>
            <el-button size="small" text type="danger" @click="remove(row)">删除</el-button>
          </div>
        </template>
      </el-table-column>
    </el-table>
    <el-empty v-if="!hosts.length" description="暂无主机，点击右上角「新建主机」添加" />
    <div class="tip">提示：凭证以 Fernet 加密存储于本地 SQLite，接口永不回传明文。浏览路径是全站文件选择器（新建服务 / 可视化配置等）的快捷目录来源（逗号分隔，如 /share,/models；填 / 可浏览全部目录）。</div>

    <el-dialog v-model="showEdit" title="编辑主机" width="480px" append-to-body :teleported="false">
      <el-form label-position="top">
        <div class="form-grid">
          <el-form-item label="主机">
            <el-input v-model="editForm.host" placeholder="主机名或 IP，如 ai.lan" />
          </el-form-item>
          <el-form-item label="端口">
            <el-input-number v-model="editForm.port" :min="1" :max="65535" style="width: 100%" />
          </el-form-item>
        </div>
        <el-form-item label="用户名">
          <el-input v-model="editForm.username" placeholder="root" />
        </el-form-item>
        <el-form-item label="认证方式">
          <el-radio-group v-model="editForm.auth_type">
            <el-radio-button value="password">密码</el-radio-button>
            <el-radio-button value="key">私钥</el-radio-button>
          </el-radio-group>
        </el-form-item>
        <el-form-item v-if="editForm.auth_type === 'password'" label="密码（留空则不修改）">
          <el-input v-model="editForm.password" type="password" show-password placeholder="留空保持原密码" />
        </el-form-item>
        <template v-else>
          <el-form-item label="私钥（留空则不修改）">
            <el-input v-model="editForm.key_data" type="textarea" :rows="3" placeholder="留空保持原私钥" />
          </el-form-item>
          <el-form-item label="密钥口令（留空则不修改）">
            <el-input v-model="editForm.key_passphrase" type="password" show-password placeholder="可选" />
          </el-form-item>
        </template>
        <el-divider content-position="left">其他</el-divider>
        <el-form-item label="别名">
          <el-input v-model="editForm.alias" placeholder="可选" />
        </el-form-item>
        <el-divider content-position="left">推理引擎</el-divider>
        <div class="hint">
          类型按端口探测：一个端口只跑一个引擎，8080 跑 ninfer、8081 跑 Strata 就登记两条主机。
          端口填 0 = 用该引擎默认端口；地址留空 = 跟随主机地址。
        </div>
        <div class="form-grid">
          <el-form-item label="引擎地址">
            <el-input v-model="editForm.engine_host" placeholder="留空 = 跟随主机地址" />
          </el-form-item>
          <el-form-item label="引擎端口">
            <el-input-number v-model="editForm.engine_port" :min="0" :max="65535" style="width: 100%" />
          </el-form-item>
        </div>
        <div class="form-grid">
          <el-form-item label="引擎类型">
            <div class="etype-row">
              <el-select v-model="editForm.engine_type" style="flex: 1" placeholder="自动检测（按端口识别）">
                <el-option v-for="e in engineOptions" :key="e.type"
                           :label="e.display" :value="e.type" />
              </el-select>
              <el-button size="small" :loading="detecting" @click="probeEngine">检测</el-button>
            </div>
          </el-form-item>
          <el-form-item label="API Key">
            <el-input v-model="editForm.engine_api_key" type="password" show-password
                      :placeholder="editForm.has_api_key ? '已设置 Key（不回显）；留空保持不变，输入新 Key 覆盖' : '部分引擎需要'" />
            <span v-if="editForm.has_api_key" class="hk-set">已设置</span>
          </el-form-item>
        </div>
        <div v-if="detectText" class="detect-result">
          该端口识别为 <b>{{ detectText }}</b><span v-if="detectEvidence"> · {{ detectEvidence }}</span>
        </div>
        <div class="form-grid">
          <el-form-item label="快采样间隔（秒）">
            <el-input-number v-model="editForm.engine_interval" :min="0.2" :step="0.5" style="width: 100%" />
          </el-form-item>
          <el-form-item label="慢采样间隔（秒）">
            <el-input-number v-model="editForm.engine_slow_interval" :min="1" :step="5" style="width: 100%" />
          </el-form-item>
        </div>
        <el-divider content-position="left">告警推送</el-divider>
        <el-form-item label="启用告警推送（webhook）">
          <el-switch v-model="editForm.notify_enabled" />
        </el-form-item>
        <div v-if="editForm.notify_enabled" class="notify-grid">
          <el-form-item label="渠道">
            <el-select v-model="editForm.notify_type" style="width: 100%">
              <el-option label="企业微信" value="wecom" />
              <el-option label="钉钉" value="dingtalk" />
              <el-option label="飞书" value="feishu" />
              <el-option label="Bark（iOS 推送）" value="bark" />
              <el-option label="通用 JSON" value="generic" />
            </el-select>
          </el-form-item>
          <el-form-item label="Webhook 地址">
            <el-input v-model="editForm.notify_url" placeholder="如 https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=..." />
          </el-form-item>
        </div>
        <div v-if="editForm.notify_enabled && editForm.notify_url.trim()" class="notify-test">
          <el-button size="small" :loading="testingNotify" @click="testNotify">发送测试消息</el-button>
          <span class="notify-tip">按当前填写的配置发送（无需先保存）</span>
        </div>
      </el-form>
      <template #footer>
        <el-button @click="showEdit = false">取消</el-button>
        <el-button type="primary" :loading="savingEdit" @click="saveEdit">保存</el-button>
      </template>
    </el-dialog>

    <el-dialog v-model="showCreate" title="新建主机" width="480px" append-to-body :teleported="false">
      <el-form label-position="top">
        <div class="form-grid">
          <el-form-item label="别名">
            <el-input v-model="createForm.alias" placeholder="可选，如 GPU-01" />
          </el-form-item>
          <el-form-item label="端口">
            <el-input-number v-model="createForm.port" :min="1" :max="65535" style="width: 100%" />
          </el-form-item>
        </div>
        <el-form-item label="主机">
          <el-input v-model="createForm.host" placeholder="主机名或 IP，如 ai.lan" />
        </el-form-item>
        <el-form-item label="用户名">
          <el-input v-model="createForm.username" placeholder="root" />
        </el-form-item>
        <el-form-item label="认证方式">
          <el-radio-group v-model="createForm.auth_type">
            <el-radio-button value="password">密码</el-radio-button>
            <el-radio-button value="key">私钥</el-radio-button>
          </el-radio-group>
        </el-form-item>
        <el-form-item v-if="createForm.auth_type === 'password'" label="密码">
          <el-input v-model="createForm.password" type="password" show-password />
        </el-form-item>
        <template v-else>
          <el-form-item label="私钥">
            <el-input
              v-model="createForm.key_data"
              type="textarea"
              :rows="3"
              placeholder="-----BEGIN OPENSSH PRIVATE KEY-----"
            />
          </el-form-item>
          <el-form-item label="密钥口令">
            <el-input v-model="createForm.key_passphrase" type="password" show-password placeholder="可选" />
          </el-form-item>
        </template>
      </el-form>
      <template #footer>
        <el-button @click="showCreate = false">取消</el-button>
        <el-button type="primary" :loading="savingCreate" @click="submitCreate">连接并保存</el-button>
      </template>
    </el-dialog>
  </el-drawer>
</template>

<script setup>
import { reactive, ref, watch } from 'vue'
import { ElMessage } from 'element-plus/es/components/message/index.mjs'
import { ElMessageBox } from 'element-plus/es/components/message-box/index.mjs'
import http from '../api/client'
import { useAuthStore } from '../stores/auth'

const props = defineProps({ modelValue: Boolean })
const emit = defineEmits(['update:modelValue', 'changed'])
const store = useAuthStore()
const hosts = ref([])
const testingId = ref(0)
const showEdit = ref(false)
const savingEdit = ref(false)
const engineOptions = ref([])
async function loadEngines() {
  if (engineOptions.value.length) return
  try {
    const r = await http.get('/hosts/engines')
    engineOptions.value = r.engines || []
  } catch (e) {
    engineOptions.value = []
  }
}
const editForm = reactive({ id: 0, host: '', port: 22, username: '', auth_type: 'password', password: '', key_data: '', key_passphrase: '', alias: '', browse_paths: '', notify_enabled: false, notify_type: 'wecom', notify_url: '', engine_type: '', engine_host: '', engine_port: 0, engine_interval: 1.0, engine_slow_interval: 30.0, process_cmdline: '', engine_api_key: '', has_api_key: false })
const showCreate = ref(false)
const savingCreate = ref(false)
const createForm = reactive({
  alias: '', host: '', port: 22, username: 'root',
  auth_type: 'password', password: '', key_data: '', key_passphrase: '',
})

watch(
  () => props.modelValue,
  async (v) => {
    if (v) hosts.value = await store.fetchHosts()
  },
)

async function test(row) {
  testingId.value = row.db_id
  try {
    await http.post(`/hosts/${row.db_id}/test`)
    ElMessage.success('连接正常')
  } finally {
    testingId.value = 0
  }
}

const connTestingId = ref(0)
async function testConnectivity(row) {
  connTestingId.value = row.db_id
  try {
    const r = await http.post(`/hosts/${row.db_id}/connectivity-test`)
    const fmt = (label, x) => `${label}：${x.ok ? `正常 ${x.latency_ms}ms` : `失败${x.detail ? `（${x.detail}）` : ''}`}`
    const parts = [fmt('SSH', r.ssh), fmt('引擎', r.engine)]
    if (r.ok) ElMessage.success(parts.join('，'))
    else ElMessage.warning(parts.join('，'))
  } finally {
    connTestingId.value = 0
  }
}

// 引擎类型探测：判据与运行时 engine_type=auto 完全同源（backend/engine/detect.py），
// 所以这里显示的就是面板实际会采用的结论。
const detecting = ref(false)
const detectText = ref('')
const detectEvidence = ref('')
async function probeEngine() {
  const host = (editForm.engine_host || editForm.host || '').trim()
  const port = Number(editForm.engine_port) || 0
  if (!host) { ElMessage.warning('先填引擎地址或主机地址'); return }
  detecting.value = true
  try {
    const body = {
      engine_host: host,
      // 0 = 用默认端口（后端按引擎规格展开），不是"没填"
      engine_port: port,
      engine_type: editForm.engine_type || 'auto',
      host_id: editForm.id || null,
    }
    if (editForm.engine_api_key) body.engine_api_key = editForm.engine_api_key
    const r = await http.post('/hosts/detect', body)
    detectText.value = r.display || '未识别'
    detectEvidence.value = `${r.evidence}（${r.latency_ms}ms）`
    if (r.detected) {
      editForm.engine_type = r.detected
      ElMessage.success(`该端口是 ${r.display}，已按探测结果填好`)
    } else {
      ElMessage.warning('该端口认不出引擎类型：保持自动检测，面板会显示「未识别」并持续重探')
    }
  } finally {
    detecting.value = false
  }
}

function openEdit(row) {
  editForm.id = row.db_id
  editForm.host = row.host || ''
  editForm.port = row.port || 22
  editForm.username = row.username || ''
  editForm.auth_type = row.auth_type || 'password'
  editForm.password = ''
  editForm.key_data = ''
  editForm.key_passphrase = ''
  editForm.alias = row.alias || ''
  editForm.browse_paths = row.browse_paths || ''
  editForm.notify_enabled = !!row.notify_enabled
  editForm.notify_type = row.notify_type || 'wecom'
  editForm.notify_url = row.notify_url || ''
  loadEngines()
  editForm.engine_type = row.engine_type || 'auto'
  detectText.value = ''
  detectEvidence.value = ''
  editForm.engine_host = row.engine_host || ''
  editForm.engine_port = row.engine_port || 0
  editForm.engine_interval = row.engine_interval || 1.0
  editForm.engine_slow_interval = row.engine_slow_interval || 30.0
  editForm.process_cmdline = row.process_cmdline || ''
  editForm.engine_api_key = ''
  editForm.has_api_key = !!row.has_engine_api_key
  showEdit.value = true
}

async function saveEdit() {
  savingEdit.value = true
  try {
    await http.put(`/hosts/${editForm.id}`, {
      host: editForm.host.trim(),
      port: editForm.port,
      username: editForm.username.trim(),
      auth_type: editForm.auth_type,
      password: editForm.password || null,
      key_data: editForm.key_data || null,
      key_passphrase: editForm.key_passphrase || null,
      alias: editForm.alias,
      browse_paths: editForm.browse_paths,
      engine_type: editForm.engine_type,
      engine_host: editForm.engine_host,
      engine_port: editForm.engine_port,
      engine_interval: editForm.engine_interval,
      engine_slow_interval: editForm.engine_slow_interval,
      process_cmdline: editForm.process_cmdline,
      engine_api_key: editForm.engine_api_key || null,
      notify_enabled: editForm.notify_enabled,
      notify_type: editForm.notify_type,
      notify_url: editForm.notify_url.trim(),
    })
    ElMessage.success('已保存')
    showEdit.value = false
    hosts.value = await store.fetchHosts()
  } finally {
    savingEdit.value = false
  }
}

const testingNotify = ref(false)
async function testNotify() {
  testingNotify.value = true
  try {
    await http.post(`/hosts/${editForm.id}/notify-test`, {
      notify_type: editForm.notify_type,
      notify_url: editForm.notify_url.trim(),
    })
    ElMessage.success('测试消息已发送，请查看接收端')
  } finally {
    testingNotify.value = false
  }
}
async function remove(row) {
  // 取消不是错误：ElMessageBox 用 reject 表达「取消」，不接住就是一屏
  // 「Unhandled error during execution of component event handler」（2026-11-10 用户 console 截图）
  try {
    await ElMessageBox.confirm(`确定删除主机 ${row.alias || row.host} 吗？`, '删除确认', { type: 'warning' })
  } catch { return }
  await http.delete(`/hosts/${row.db_id}`)
  ElMessage.success('已删除')
  hosts.value = await store.fetchHosts()
}

function openCreate() {
  createForm.alias = ''
  createForm.host = ''
  createForm.port = 22
  createForm.username = 'root'
  createForm.auth_type = 'password'
  createForm.password = ''
  createForm.key_data = ''
  createForm.key_passphrase = ''
  showCreate.value = true
}

async function submitCreate() {
  if (!createForm.host || !createForm.username) {
    ElMessage.warning('请填写主机和用户名')
    return
  }
  if (createForm.auth_type === 'password' && !createForm.password) {
    ElMessage.warning('请填写密码')
    return
  }
  if (createForm.auth_type === 'key' && !createForm.key_data) {
    ElMessage.warning('请填写私钥内容')
    return
  }
  savingCreate.value = true
  try {
    const data = await http.post('/hosts/connect', { ...createForm })
    ElMessage.success('连接成功，凭证已加密保存')
    showCreate.value = false
    hosts.value = await store.fetchHosts()
    store.setCurrentHost(data.host_id)
    emit('changed')
  } finally {
    savingCreate.value = false
  }
}
</script>

<style scoped>
.row-ops { display: flex; align-items: center; white-space: nowrap; }
.row-ops .el-button + .el-button { margin-left: 0; }
.row-ops .el-button { padding-left: 6px; padding-right: 6px; }
.notify-grid { display: grid; grid-template-columns: 1fr 1.6fr; gap: 0 14px; }
.notify-test { display: flex; align-items: center; gap: 10px; margin-top: -6px; }
.notify-tip { font-size: 12px; color: var(--el-text-color-secondary); }
.tip { margin-top: 12px; font-size: 12px; color: var(--lc-text-muted); }
.toolbar { margin-bottom: 12px; display: flex; justify-content: flex-end; }
.form-grid { display: grid; grid-template-columns: 1fr 1fr; gap: 0 14px; }
.hint {
  color: var(--lc-text-secondary);
  font-size: 12px;
  line-height: 1.5;
  margin: -10px 0 12px;
}
.detect-result b { color: var(--lc-text); }
.etype-row { display: flex; gap: 8px; width: 100%; align-items: center; }
.detect-result {
  font-size: 12px;
  color: var(--lc-text);
  background: var(--lc-surface);
  border-left: 3px solid var(--lc-primary);
  padding: 6px 10px;
  margin-bottom: 12px;
}
.bp { font-family: ui-monospace, Menlo, Consolas, monospace; font-size: 12px; color: var(--lc-text-secondary); word-break: break-all; }
.bp-empty { font-size: 12px; color: var(--lc-text-muted); }
.hk-set { margin-left: 8px; font-size: 12px; color: var(--lc-success); white-space: nowrap; }
</style>
