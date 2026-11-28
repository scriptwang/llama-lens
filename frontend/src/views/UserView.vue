<template>
  <div class="userview">
    <BrandBar :hosts="[]" :connected="null" />

    <main class="body">
      <section class="glass card">
        <div class="card-head">
          <h2>用户</h2>
          <span class="cnt">{{ users.length }}</span>
          <span class="dim hint-inline">勾选页面即授予该页读写边界；观测/归档/分析含全量报文，慎放。写操作与用户管理仅管理员。</span>
          <button class="btn" @click="openCreate">+ 新建用户</button>
        </div>
        <table class="users">
          <thead>
            <tr><th>用户名</th><th>角色</th><th>创建时间</th><th>授权</th><th class="ta-r">操作</th></tr>
          </thead>
          <tbody>
            <tr v-for="u in users" :key="u.id">
              <td class="u-cell">
                <span class="ava" :class="u.role">{{ (u.username || '?').slice(0, 1).toUpperCase() }}</span>
                <b>{{ u.username }}</b>
                <em v-if="u.username === auth.username" class="me-tag">当前</em>
              </td>
              <td><span class="role" :class="u.role">{{ u.role === 'admin' ? '管理员' : '普通用户' }}</span></td>
              <td class="dim mono">{{ (u.created_at || '').slice(0, 16) }}</td>
              <td class="grant-cell">
                <template v-if="u.role === 'admin'">
                  <span class="chip full">全部页面 · 含写操作</span>
                </template>
                <template v-else-if="grantChips(u).length">
                  <span v-for="c in grantChips(u)" :key="c.id" class="chip" :class="{ sens: SENSITIVE.includes(c.id) }">{{ c.label }}</span>
                  <span v-for="g in otherChips(u)" :key="g.kind + g.pattern" class="chip">{{ g.kind === 'host' ? '机器' : '模型' }} {{ g.pattern }}</span>
                </template>
                <span v-else class="dim none">无授权</span>
              </td>
              <td class="ops ta-r">
                <button v-if="u.role !== 'admin'" class="mini" @click="openGrants(u)">权限</button>
                <button class="mini" @click="toggleRole(u)">{{ u.role === 'admin' ? '降为普通' : '升为管理员' }}</button>
                <button class="mini" @click="resetPwd(u)">重置密码</button>
                <button class="mini danger" :disabled="u.username === auth.username || removing.has(u.username)" @click="remove(u)">删除</button>
              </td>
            </tr>
            <tr v-if="!users.length"><td colspan="5" class="empty">加载失败或无用户</td></tr>
          </tbody>
        </table>
      </section>
    </main>

    <!-- 新建用户：弹窗 -->
    <el-dialog v-model="creating" title="新建用户" width="620px" :close-on-click-modal="false">
      <div class="dlg-form">
        <div class="fld">
          <label>用户名</label>
          <input v-model.trim="nu.username" placeholder="2-32 位，字母数字._- 或中文" maxlength="32" />
        </div>
        <div class="fld">
          <label>密码</label>
          <input v-model="nu.password" type="password" placeholder="至少 6 位" />
        </div>
        <div class="fld wide">
          <label>角色</label>
          <div class="role-seg">
            <button :class="{ on: nu.role === 'user' }" @click="nu.role = 'user'">普通用户</button>
            <button :class="{ on: nu.role === 'admin' }" @click="nu.role = 'admin'">管理员</button>
          </div>
        </div>
      </div>
      <template v-if="nu.role === 'user'">
        <div class="perm-head">
          <span>页面权限</span>
          <span class="perm-quick">
            <button class="mini" @click="nuPages = ALL_PAGE_IDS.slice()">全选</button>
            <button class="mini" @click="nuPages = []">清空</button>
            <button class="mini" @click="nuPages = DEFAULT_USER_PAGE_IDS.slice()">消费者默认</button>
          </span>
        </div>
        <PermTree :groups="PAGE_GROUPS" v-model="nuPages" />
        <p class="dim tip">已按「网关消费者四件套」预勾；机器/模型可创建后点「权限」选用。</p>
      </template>
      <p v-else class="dim tip">管理员 = 全量权限，含写操作与用户管理。</p>
      <template #footer>
        <button class="mini ghost" @click="creating = false">取消</button>
        <button class="btn" :disabled="!nuValid || submitting" @click="createUser">{{ submitting ? '创建中…' : '创建' }}</button>
      </template>
    </el-dialog>

    <!-- 权限编辑：弹窗 -->
    <el-dialog v-model="grantOpen" :title="'权限 · ' + (grantUser?.username || '')" width="660px" :close-on-click-modal="false">
      <p class="dim tip top-tip">保存即整组替换。未勾选的页面对该用户不存在（菜单与接口同时不可见）。写操作/终端/用户管理永远是管理员的。</p>
      <div class="perm-head">
        <span>页面权限</span>
        <span class="perm-quick">
          <button class="mini" @click="pageChecked = ALL_PAGE_IDS.slice()">全选</button>
          <button class="mini" @click="pageChecked = []">清空</button>
        </span>
      </div>
      <PermTree :groups="PAGE_GROUPS" v-model="pageChecked" />
      <div class="pat-box">
        <div class="pat-head">可见机器<span class="dim">直接从列表勾选；也可输入通配（如 10.0.0.*）回车自建；留空 = 监控页无机器</span></div>
        <el-select v-model="hostPats" multiple filterable allow-create default-first-option
                   placeholder="勾选机器，或输入通配后回车" class="pat-select">
          <el-option v-for="h in allHosts" :key="h.id" :value="h.id"
                     :label="h.name + (h.host && h.host !== h.name ? ' · ' + h.host : '')" />
        </el-select>
      </div>
      <div class="pat-box">
        <div class="pat-head">建 Key 可选模型<span class="dim">从在用模型里勾选；也可输入通配（如 qwen*）；留空 = 不限</span></div>
        <el-select v-model="modelPats" multiple filterable allow-create default-first-option
                   placeholder="勾选模型，或输入通配后回车" class="pat-select">
          <el-option v-for="m in modelOpts" :key="m" :value="m" :label="m" />
        </el-select>
      </div>
      <template #footer>
        <button class="mini ghost" @click="grantOpen = false">取消</button>
        <button class="btn" :disabled="grantsSaving" @click="saveGrants">{{ grantsSaving ? '保存中…' : '保存权限' }}</button>
      </template>
    </el-dialog>
  </div>
</template>

<script setup>
import { computed, onMounted, ref } from 'vue'
import { ElMessage, ElMessageBox } from 'element-plus'
import BrandBar from '../components/BrandBar.vue'
import PermTree from '../components/PermTree.vue'
import http from '../api/client'
import { useAuthStore } from '../stores/auth'

const auth = useAuthStore()
const users = ref([])

// 页面点枚举与后端 perm.PAGE_IDS 对齐（保存归一化为叶子点）
const PAGE_GROUPS = [
  { label: '主机监控', items: [
    { id: 'host', label: '监控页（只读；机器由通配决定）' },
  ] },
  { label: '网关', items: [
    { id: 'gateway/overview', label: '总览' },
    { id: 'gateway/access', label: '接入' },
    { id: 'gateway/test', label: '测试' },
    { id: 'gateway/keys', label: 'API Keys（自己的）' },
    { id: 'gateway/observe', label: '观测（全量报文）', sens: true },
    { id: 'gateway/archive', label: '归档（全量报文）', sens: true },
    { id: 'gateway/analytics', label: '分析与内容分析', sens: true },
  ] },
]
const ALL_PAGE_IDS = PAGE_GROUPS.flatMap((g) => g.items.map((i) => i.id))
const SENSITIVE = ['gateway/observe', 'gateway/archive', 'gateway/analytics']
const SHORT = { host: '监控', 'gateway/overview': '总览', 'gateway/access': '接入', 'gateway/test': '测试',
                'gateway/keys': 'Keys', 'gateway/observe': '观测', 'gateway/archive': '归档', 'gateway/analytics': '分析' }
// 与后端 perm.DEFAULT_USER_PAGES 对齐：新建用户默认 = 网关消费者四件套
const DEFAULT_USER_PAGE_IDS = ['gateway/overview', 'gateway/access', 'gateway/test', 'gateway/keys']

const creating = ref(false)
const submitting = ref(false)
const nu = ref({ username: '', password: '', role: 'user' })
const nuPages = ref([...DEFAULT_USER_PAGE_IDS])
const nuValid = computed(() =>
  /^[A-Za-z0-9_.\-\u4e00-\u9fff]{2,32}$/.test(nu.value.username) && (nu.value.password || '').length >= 6)
function openCreate() {
  nu.value = { username: '', password: '', role: 'user' }
  nuPages.value = [...DEFAULT_USER_PAGE_IDS]
  creating.value = true
}

const grantOpen = ref(false)
const grantUser = ref(null)
const pageChecked = ref([])
const hostPats = ref([])
const modelPats = ref([])
const allHosts = ref([])
const modelOpts = computed(() => [...new Set(allHosts.value.map((h) => h.model_name).filter(Boolean))])

function grantChips(u) {
  const pats = (u.grants || []).filter((g) => g.kind === 'page').map((g) => g.pattern)
  if (pats.includes('gateway')) return ALL_PAGE_IDS.filter((id) => id.startsWith('gateway/')).map((id) => ({ id, label: SHORT[id] }))
  return pats.map((p) => ({ id: p, label: SHORT[p] || p }))
}
function otherChips(u) { return (u.grants || []).filter((g) => g.kind === 'host' || g.kind === 'model') }

async function load() { users.value = await http.get('/auth/users') }
onMounted(async () => {
  load()
  try { allHosts.value = await http.get('/hosts') } catch (e) { /* 下拉退化为纯输入，不影响保存 */ }
})

async function createUser() {
  // 入口同步判在飞：disabled 要等重渲染才生效，双击的两击都在渲染前入队（r4-G2）
  if (!nuValid.value || submitting.value) return
  submitting.value = true
  try {
    const body = { ...nu.value }
    if (body.role === 'user') body.grants = nuPages.value.map((p) => ({ kind: 'page', pattern: p }))
    await http.post('/auth/users', body)
    ElMessage.success('已创建')
    creating.value = false
    load()
  } catch { /* 拦截器已提示 */ } finally { submitting.value = false }
}

async function toggleRole(u) {
  const next = u.role === 'admin' ? 'user' : 'admin'
  await http.put(`/auth/users/${encodeURIComponent(u.username)}/role`, { role: next })
  load()
}

const removing = ref(new Set())   // 在飞删除：双击会叠两个确认框→2 发 DELETE（r4-G2 同族）
async function remove(u) {
  if (removing.value.has(u.username)) return
  removing.value.add(u.username)
  try {
    await ElMessageBox.confirm(`删除用户 ${u.username}？其授权一并清除`, '确认', { type: 'warning' })
    await http.delete(`/auth/users/${encodeURIComponent(u.username)}`)
    load()
  } catch { /* 取消 = reject；请求失败拦截器已提示 */ } finally { removing.value.delete(u.username) }
}

async function resetPwd(u) {
  let r
  try {
    r = await ElMessageBox.prompt(`为 ${u.username} 设置新密码（至少 6 位）`, '重置密码', {
      inputType: 'password',
      inputValidator: (v) => (v || '').length >= 6 || '至少 6 位',
    })
  } catch { return }  // 取消不是错误：不吞成 unhandled rejection
  try {
    await http.put(`/auth/users/${encodeURIComponent(u.username)}/password`, { new_password: r.value })
    ElMessage.success('已重置')
  } catch { /* 拦截器已提示 */ }
}

function openGrants(u) {
  grantUser.value = u
  const pats = (u.grants || []).filter((g) => g.kind === 'page').map((g) => g.pattern)
  // 展示映射：授过父点 gateway 视为七子点全选；保存时归一化为叶子点
  const gatewayAll = pats.includes('gateway')
  pageChecked.value = ALL_PAGE_IDS.filter((id) => gatewayAll && id.startsWith('gateway/'))
    .concat(pats.filter((p) => ALL_PAGE_IDS.includes(p)))
  hostPats.value = (u.grants || []).filter((g) => g.kind === 'host').map((g) => g.pattern)
  modelPats.value = (u.grants || []).filter((g) => g.kind === 'model').map((g) => g.pattern)
  grantOpen.value = true
}

const grantsSaving = ref(false)
async function saveGrants() {
  if (grantsSaving.value) return
  grantsSaving.value = true
  try {
    const rows = [
      ...pageChecked.value.map((p) => ({ kind: 'page', pattern: p })),
      ...hostPats.value.filter(Boolean).map((p) => ({ kind: 'host', pattern: p })),
      ...modelPats.value.filter(Boolean).map((p) => ({ kind: 'model', pattern: p })),
    ]
    await http.put(`/auth/users/${encodeURIComponent(grantUser.value.username)}/grants`, { grants: rows })
    ElMessage.success('已保存')
    grantOpen.value = false
    load()
  } catch { /* 拦截器已提示 */ } finally { grantsSaving.value = false }
}
</script>

<style scoped>
.userview { min-height: 100vh; display: flex; flex-direction: column; }
.body { flex: 1; padding: 18px 22px; max-width: 1180px; width: 100%; margin: 0 auto; }
.card { padding: 16px 20px; margin-bottom: 16px; }
.card-head { display: flex; align-items: center; gap: 12px; margin-bottom: 12px; }
.card-head h2 { font-size: 16px; margin: 0; }
.cnt { font-size: 11px; color: var(--cyan); background: rgba(0, 229, 255, 0.1); border-radius: 10px; padding: 1px 8px; }
.hint-inline { font-size: 12px; flex: 1; }

table.users { width: 100%; border-collapse: collapse; font-size: 13px; }
table.users th, table.users td { text-align: left; padding: 10px 12px; border-bottom: 1px solid var(--card-border); vertical-align: middle; }
table.users th { color: var(--text-dim); font-weight: 500; font-size: 12px; }
table.users tbody tr:hover { background: rgba(255, 255, 255, 0.025); }
.ta-r { text-align: right; }
.u-cell { display: flex; align-items: center; gap: 8px; }
.ava { width: 26px; height: 26px; border-radius: 50%; display: inline-flex; align-items: center; justify-content: center;
       font-size: 12px; font-weight: 600; flex: none; }
.ava.admin { color: var(--cyan); background: rgba(0, 229, 255, 0.12); border: 1px solid rgba(0, 229, 255, 0.35); }
.ava.user { color: var(--text-dim); background: rgba(160, 170, 190, 0.1); border: 1px solid var(--card-border); }
.me-tag { font-style: normal; font-size: 11px; color: var(--cyan); border: 1px solid var(--card-border); border-radius: 4px; padding: 0 5px; }
.role { font-size: 12px; padding: 2px 9px; border-radius: 10px; white-space: nowrap; }
.role.admin { color: var(--cyan); background: rgba(0, 229, 255, 0.08); }
.role.user { color: var(--text-dim); background: rgba(160, 170, 190, 0.1); }
.grant-cell { max-width: 400px; }
.chip { display: inline-block; font-size: 11px; margin: 2px 4px 2px 0; padding: 2px 8px; border-radius: 10px;
        border: 1px solid var(--card-border); color: var(--text-dim); }
.chip.sens { color: #e8b04b; border-color: rgba(232, 176, 75, 0.4); }
.chip.full { color: var(--cyan); border-color: rgba(0, 229, 255, 0.35); }
.grant-cell .none { font-size: 12px; }
.ops { white-space: nowrap; }
.btn { background: rgba(0, 229, 255, 0.14); color: var(--cyan); border: 1px solid var(--card-border-hover); border-radius: 6px;
       padding: 5px 16px; cursor: pointer; font-family: inherit; font-size: 13px; }
.btn:disabled { opacity: 0.4; cursor: not-allowed; }
.mini { background: transparent; color: var(--text-dim); border: 1px solid var(--card-border); border-radius: 5px;
        padding: 3px 9px; cursor: pointer; font-size: 12px; font-family: inherit; margin-left: 4px; }
.mini:hover { color: var(--text); }
.mini.danger:hover { color: #ff5b5b; }
.mini:disabled { opacity: 0.35; cursor: not-allowed; }
.mini.ghost { margin: 0 6px 0 0; padding: 5px 14px; }

/* 弹窗表单 */
.dlg-form { display: grid; grid-template-columns: 1fr 1fr; gap: 12px 16px; }
.fld { display: flex; flex-direction: column; gap: 5px; }
.fld.wide { grid-column: 1 / -1; }
.fld label { font-size: 12px; color: var(--text-dim); }
.fld input { background: rgba(16, 24, 40, 0.55); color: var(--text); border: 1px solid var(--card-border);
             border-radius: 6px; padding: 7px 10px; font-family: inherit; font-size: 13px; }
.fld input:focus { outline: none; border-color: var(--cyan); }
.role-seg { display: inline-flex; border: 1px solid var(--card-border); border-radius: 6px; overflow: hidden; width: max-content; }
.role-seg button { background: transparent; color: var(--text-dim); border: 0; padding: 6px 18px; cursor: pointer;
                   font-family: inherit; font-size: 13px; }
.role-seg button.on { background: rgba(0, 229, 255, 0.14); color: var(--cyan); }
.perm-head { display: flex; align-items: center; gap: 8px; font-size: 12px; color: var(--text-dim); margin: 14px 0 8px; }
.perm-head > span:first-child { font-weight: 600; color: var(--text); }
.perm-quick { display: flex; gap: 2px; margin-left: auto; }
.perm-quick .mini { margin: 0; }
.tip { font-size: 12px; margin: 10px 0 0; }
.top-tip { margin: 0 0 4px; }

/* 通配符编辑：chip 行 + 回车追加 */
.pat-box { margin-top: 14px; }
.pat-head { font-size: 12px; margin-bottom: 6px; }
.pat-head .dim { margin-left: 8px; }
.pat-select { width: 100%; margin-top: 6px; }
.pat-chips { display: flex; flex-wrap: wrap; gap: 6px; align-items: center; }
.pat-chip { display: inline-flex; align-items: center; gap: 6px; font-size: 12px; font-family: var(--mono, monospace);
            border: 1px solid var(--card-border); border-radius: 12px; padding: 3px 10px; color: var(--text); }
.pat-chip b { cursor: pointer; color: var(--text-dim); font-weight: 400; }
.pat-chip b:hover { color: #ff5b5b; }
.pat-chips input { background: rgba(16, 24, 40, 0.55); color: var(--text); border: 1px dashed var(--card-border);
                   border-radius: 12px; padding: 3px 10px; font-family: inherit; font-size: 12px; width: 190px; }
.pat-chips input:focus { outline: none; border-color: var(--cyan); border-style: solid; }
.empty { text-align: center; color: var(--text-dim); padding: 18px 0 !important; }
.mono { font-family: var(--mono, ui-monospace, monospace); }
.dim { color: var(--text-dim); }
</style>
