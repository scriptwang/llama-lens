<template>
  <header class="topbar">
    <router-link to="/" class="back">← 主机</router-link>
    <div class="host-info">
      <!-- 主机名即切换器（点击展开）：省去「回门户再点进来」的往返（2026-11-16 用户） -->
      <el-dropdown trigger="click" @command="switchHost" @visible-change="onSwitchOpen">
        <span class="host-switch">
          <span class="dot" :class="dotClass"></span>
          <span class="hostname" :title="hostName">{{ hostName }}</span>
          <el-icon class="caret"><ArrowDown /></el-icon>
        </span>
        <template #dropdown>
          <el-dropdown-menu class="host-switch-menu">
            <el-dropdown-item v-for="h in switchHosts" :key="h.id" :command="h.id"
                              :disabled="h.id === hostId">
              <span class="sw-dot" :class="swDotClass(h)"></span>
              <span class="sw-name" :class="{ cur: h.id === hostId }">{{ h.name || h.id }}</span>
              <span v-if="h.engine_name" class="sw-eng mono">{{ h.engine_name }}</span>
            </el-dropdown-item>
            <li v-if="!switchHosts.length" class="sw-empty dim">加载中…</li>
          </el-dropdown-menu>
        </template>
      </el-dropdown>
      <span v-if="modelName" class="model mono dim" :title="modelTitle">· {{ modelName }}</span>
    </div>

    <div v-if="stats" class="stats">
      <!-- 顶栏只留：引擎类型 / decode / prefill / 上下文。GPU、内存、CPU、MTP 一律去【监控】页看，
           这里塞五个芯片会把主机名和 Tab 名挤成一团（2026-11-09 用户明确要求精简） -->
      <!-- 引擎类型放最左：一台主机一个端口一个引擎，先说明"这里跑的是什么"，再谈速度 -->
      <span class="stat eng" :class="{ unknown: engineUnknown }" :title="engineTip">
        <span class="v">{{ engineLabel }}</span>
      </span>
      <span class="stat" :class="speedLevel" :title="decodeTip">
        <span class="k">decode</span><span class="v mono">{{ decodeText }}</span>
      </span>
      <span class="stat" :class="speedLevel" :title="prefillTip">
        <span class="k">prefill</span><span class="v mono">{{ prefillText }}</span>
      </span>
      <span class="stat" :class="ctxLevel" :title="ctxTip">
        <span class="k">{{ ctxLabel }}</span><span class="v mono">{{ ctxText }}</span>
      </span>
    </div>

    <div class="right">
      <button class="diag-btn" title="聚合系统/GPU/服务/API/事件/错误日志，生成诊断报告" @click="diagVisible = true">
        <el-icon style="margin-right:3px"><FirstAidKit /></el-icon>体检
      </button>

      <!-- 电源操作：与【功耗】页同一套接口与审计链，只是入口提到顶栏（功耗页原样保留） -->
      <div class="pwr-group" :title="pwrGroupTip">
        <button class="pwr-btn wake" :class="{ busy: pwrBusy === 'wake' }" :disabled="!canWake || pwrBusy !== ''"
                :title="wakeTitle" @click="wake">
          <span v-if="pwrBusy === 'wake'" class="spin"></span>
          <el-icon v-else style="margin-right:3px"><Lightning /></el-icon>{{ pwrBusy === 'wake' ? '唤醒中…' : '唤醒' }}
        </button>
        <button class="pwr-btn suspend" :class="{ busy: pwrBusy === 'suspend' }" :disabled="!canSuspend || pwrBusy !== ''"
                :title="suspendTitle" @click="doAction('suspend')">
          <span v-if="pwrBusy === 'suspend'" class="spin"></span>
          <el-icon v-else style="margin-right:3px"><Moon /></el-icon>{{ pwrBusy === 'suspend' ? '挂起中…' : '挂起' }}
        </button>
        <button class="pwr-btn off" :class="{ busy: pwrBusy === 'poweroff' }" :disabled="!canPoweroff || pwrBusy !== ''"
                :title="poweroffTitle" @click="poweroff">
          <span v-if="pwrBusy === 'poweroff'" class="spin"></span>
          <el-icon v-else style="margin-right:3px"><SwitchButton /></el-icon>{{ pwrBusy === 'poweroff' ? '关机中…' : '关机' }}
        </button>
      </div>
      <button v-if="pwr && !pwr.actions_allowed" class="pwr-auth"
              title="该主机未开启【允许自动动作】：挂起/关机（功耗审计路径）被拦截。点此可在此处直接授权"
              @click="grantAuth">未授权自动动作</button>

      <ThemeSwitcher />
      <AccountMenu />
      <!-- 徽章阶梯（用户实报「离线徽章陈旧」旧账）：主机不可达优先于引擎判词——
           SSH 断了引擎无从探知，不该喊「引擎离线」；引擎离线降为琥珀（主机活着，
           是可修复的服务问题）；auto 探测认不出引擎的纯监控主机（pve/dev）显示
           「无引擎」而非红色「未识别离线」；「未识别」不能当「无引擎」用——真引擎
           宕机无端口自证时同样是「未识别」，故按「无引擎」措辞不判死刑。 -->
      <span v-if="!sshOk" class="badge danger" :title="`${hostName || hostId} SSH 不可达：引擎状态无从探知`">主机不可达</span>
      <span v-else-if="!engineOnline && engineDisplay === '未识别'" class="badge warn"
            title="端口自动探测未识别到推理引擎：对无引擎主机属正常；若该主机应有引擎在跑，请检查进程与端口">无引擎</span>
      <span v-else-if="!engineOnline" class="badge warn">{{ offlineText }}</span>
      <span v-else class="badge ok">在线</span>
      <LiveClock />

      <span class="mode-indicator" :class="modeDotClass" title="数据通道"></span>
      <select :value="mode" class="mode-select mono" @change="onModeChange">
        <option value="ws">实时 (WS)</option>
        <option value="1s">1s</option>
        <option value="2s">2s</option>
        <option value="5s">5s</option>
        <option value="paused">暂停</option>
      </select>
      <span v-if="degraded" class="badge warn small">WS 断线 · 轮询中</span>
    </div>

    <DiagnosticDialog v-model="diagVisible" :host-id="hostId" :host-label="hostName" />
  </header>
</template>

<script setup>
import { computed, onBeforeUnmount, onMounted, watch } from 'vue'
import { fmtTokens, alertLevel } from '../utils'
import LiveClock from './LiveClock.vue'
import ThemeSwitcher from './ThemeSwitcher.vue'
import AccountMenu from './AccountMenu.vue'
import DiagnosticDialog from './DiagnosticDialog.vue'
import { ref } from 'vue'
import { ElMessage } from 'element-plus/es/components/message/index.mjs'
import { ElMessageBox } from 'element-plus/es/components/message-box/index.mjs'
import { ArrowDown } from '@element-plus/icons-vue'
import { useRoute, useRouter } from 'vue-router'
import http from '../api/client'
import { api } from '../api'
import { tabTitle } from '../speed'

const props = defineProps({
  hostId: { type: String, default: '' },
  hostName: { type: String, default: '' },
  modelName: { type: String, default: '' },
  modelTitle: { type: String, default: '' },
  engineOnline: { type: Boolean, default: false },
  engineDisplay: { type: String, default: '' },
  caps: { type: Array, default: () => [] },
  sshOk: { type: Boolean, default: false },
  stats: { type: Object, default: null },
  mode: { type: String, default: 'ws' },
  degraded: { type: Boolean, default: false },
  connected: { type: Boolean, default: false }
})
const emit = defineEmits(['update:mode'])

const diagVisible = ref(false)

// ---------------- 主机切换器（顶栏主机名下拉，2026-11-16 用户：不用回门户再点进来） ----------------
const router = useRouter()
const route = useRoute()
const switchHosts = ref([])
let switchLoaded = false

async function onSwitchOpen(open) {
  if (!open) return
  try {
    switchHosts.value = await api.hosts()   // 打开即刷新：状态点要当下真相，不缓存
  } catch { /* 未登录/网络抖动：保持旧列表，不清空 */ }
}

function switchHost(id) {
  // 带着当前 Tab 跳：文件页切主机，落地还是文件页（目标主机禁用该 Tab 时由页面回退兜底）
  if (id && id !== props.hostId) {
    const t = route.query.tab
    router.push({ path: `/host/${id}`, query: t ? { tab: String(t) } : {} })
  }
}

// 徽章阶梯与门户 HostCard/顶栏一致：不可达红 → 无引擎灰 → 引擎离线琥珀 → 在线绿
function swDotClass(h) {
  if (!h.ssh_ok) return 'danger'
  if (!h.online) return h.engine_name === '未识别' ? 'muted' : 'amber'
  return 'online'
}

// ---------------- 电源快捷入口（与功耗页同一套接口 + 审计链） ----------------
// pwr = /api/power/overview 里本主机那一条：state / suspended / mac / actions_allowed
const pwr = ref(null)
const pwrBusy = ref('')   // '' | 'wake' | 'suspend' | 'poweroff'
let pwrTimer = null

async function loadPwr() {
  if (!props.hostId) { pwr.value = null; return }
  try {
    const d = await api.powerOverview()
    const h = ((d && d.hosts) || []).find((x) => x.mid === props.hostId)
    pwr.value = h || null
  } catch { pwr.value = null }  // 功耗模块没数据 → 按钮按原因置灰，不自作主张放开
}

// 门控只认实时 sshOk（WS ~6s，poller 真的 exec 成功才算真）：
//   SSH 通 = 机器一定醒着 → 唤醒立刻置灰、挂起立刻点亮，不等功耗快照回血；
//   SSH 断 = 当下不可达   → 唤醒解禁、挂起禁用（快照说在线也不给挂，挂了也是失败）。
// 旧版用功耗快照（state/offline/suspended）参与门控的毛病：醒后 sshOk 先回真，
// 快照还背着旧值 →「机器醒了唤醒还亮着、挂起还是灰的」。快照只留给文案和 MAC。
const hostDown = computed(() => !props.sshOk)
const authorized = computed(() => !!pwr.value && !!pwr.value.actions_allowed)
const canWake = computed(() => hostDown.value && !!(pwr.value && pwr.value.mac))  // 离线/断开且有 MAC 才谈得上唤醒
const canSuspend = computed(() => authorized.value && !hostDown.value)            // 审计路径沿用主机级授权开关
const canPoweroff = computed(() => props.sshOk)                                   // 关机沿用 SSH 直连路径（行为不变）

const stateText = computed(() => {
  const s = (pwr.value || {}).state || '未知'
  return { busy: '在用', idle: '空闲', offline: '离线', suspended: '已挂起', unknown: '未知' }[s] || s
})
const pwrGroupTip = computed(() => pwr.value
  ? `电源状态 ${stateText.value} · MAC ${pwr.value.mac || '未配置'} · 自动动作${authorized.value ? '已授权' : '未授权'}`
  : '未取到功耗模块数据（该主机可能未接入空闲策略）')
const wakeTitle = computed(() => {
  if (!pwr.value) return '未取到功耗数据，无法判断能否唤醒'
  if (!hostDown.value) return `${props.hostName || props.hostId} 当前在线，无需唤醒`
  return pwr.value.mac
    ? `WOL 唤醒 ${props.hostName || props.hostId}（MAC ${pwr.value.mac} → ${pwr.value.broadcast || '10.0.0.255'}）`
    : `WOL 唤醒 ${props.hostName || props.hostId}（MAC 未配置：主机已离线时无法自动探测 MAC，唤醒会失败）`
})
const suspendTitle = computed(() => {
  if (!pwr.value) return '未取到功耗数据，无法挂起'
  if (hostDown.value) return '主机已离线或 SSH 已断开，无法挂起'
  if (!authorized.value) return '该主机未勾选【允许自动动作】，手动挂起同样被拦截（点旁边「未授权自动动作」授权）'
  return `挂起 ${props.hostName || props.hostId}：SSH/PVE suspend，SSH 随即断开，唤醒需 WOL 或 PVE`
})
const poweroffTitle = computed(() => props.sshOk
  ? `关机 ${props.hostName || props.hostId}：SSH 直接 systemctl poweroff（不经功耗模块授权开关，需输入主机名确认）`
  : 'SSH 断开，无法关机')

// ---------------- 发指令后的「盯翻转」----------------
// 旧行为：请求一返回就清 busy，只弹「已发送」，然后页面装死，全靠 30s 快照自己慢慢翻 →
// 用户体感「发了唤醒半天没反应」「连不上了还能挂起」。
// 新行为：请求返回≠机器已变。用实时 sshOk（WS ~6s）当裁判：
//   唤醒 → 等 sshOk 变真（上线）；挂起/关机 → 等 sshOk 变假（下线）。
//   翻转即判定成功；超时才认输并给出可执行的下一步（换网卡后 Wake-on 关闭是头号嫌疑）。
const pwrPending = ref('')            // 'wake' | 'suspend' | 'poweroff'：正在等实时状态翻转
let pwrWatchdog = null

function clearPwrWatch() {
  if (pwrWatchdog) { clearTimeout(pwrWatchdog); pwrWatchdog = null }
  pwrPending.value = ''
  pwrBusy.value = ''
}

function armPwrWatch(action) {
  pwrPending.value = action
  const name = props.hostName || props.hostId
  const timeoutMs = action === 'wake' ? 120000 : 30000
  pwrWatchdog = setTimeout(() => {
    pwrWatchdog = null
    if (action === 'wake') {
      ElMessage.warning(
        `${name} 在 ${Math.round(timeoutMs / 1000)}s 内没有上线。最常见原因：网卡 Wake-on 开关是关的`
        + `（换网卡后尤其如此）——MAC 再对也叫不醒。去功耗页点【刷新 MAC】查看 WoL 开关；`
        + '若确实关闭，需先按电源键开机，再用面板开 WoL。')
    } else {
      ElMessage.warning(`${name} 未在下线窗口内断开，挂起/关机指令可能未生效，请确认。`)
    }
    loadPwr()
    pwrPending.value = ''
    pwrBusy.value = ''
  }, timeoutMs)
}

// 实时裁判：sshOk 一翻，立刻判定动作是否生效并收敛按钮
watch(() => props.sshOk, (ok) => {
  const a = pwrPending.value
  if (!a) return
  const name = props.hostName || props.hostId
  if (a === 'wake' && ok) {
    ElMessage.success(`${name} 已重新上线（唤醒成功）`)
    loadPwr(); clearPwrWatch()
  } else if ((a === 'suspend' || a === 'poweroff') && !ok) {
    ElMessage.success(`${name} 已下线（${a === 'suspend' ? '挂起' : '关机'} 生效）`)
    loadPwr(); clearPwrWatch()
  }
})

async function wake() {
  const name = props.hostName || props.hostId
  try {
    await ElMessageBox.confirm(
      `向局域网发送 WOL 魔法包唤醒「${name}」（MAC ${pwr.value?.mac || '未配置，将尝试自动探测'}）。`,
      '唤醒确认', { type: 'info', confirmButtonText: '发送 WOL', cancelButtonText: '取消' })
  } catch { return }
  pwrBusy.value = 'wake'
  try {
    const r = await api.powerWake(props.hostId)
    ElMessage.info(`WOL 已发送（MAC ${r.mac}，${r.broadcast_targets} 个广播目标），正在等待开机…`)
    armPwrWatch('wake')   // 不清 busy：盯 sshOk 翻真才报成功，超时给出 WoL 排查指引
  } catch (e) {
    ElMessage.error(`唤醒失败：${e && e.message ? e.message : e}`)
    pwrBusy.value = ''
  }
}

async function doAction(action) {
  const name = props.hostName || props.hostId
  try {
    await ElMessageBox.confirm(
      `将【挂起】主机「${name}」（等同 systemctl suspend / PVE suspend）。挂起后 SSH 与采集立即断开，`
      + `唤醒需要 WOL（MAC ${pwr.value?.mac || '未配置'}）或 PVE。若该机没有可用的唤醒通道，可能叫不回来。`,
      '挂起确认', { type: 'warning', confirmButtonText: '确认挂起', cancelButtonText: '取消' })
  } catch { return }
  pwrBusy.value = action
  try {
    await api.powerHostAction(props.hostId, action)
    ElMessage.info(`已发送挂起指令，正在等待 ${name} 下线…`)
    armPwrWatch(action)   // 盯 sshOk 翻假；生效后挂起按钮自动置灰、唤醒按钮解禁
  } catch (e) {
    ElMessage.error(`挂起失败：${e && e.message ? e.message : e}`)
    pwrBusy.value = ''
  }
}

// 主机级安全开关：勾了它，空闲策略也就能自动挂起/关机这台，所以必须显式确认
async function grantAuth() {
  const name = props.hostName || props.hostId
  try {
    await ElMessageBox.confirm(
      `开启「${name}」的【允许自动动作】后：手动挂起/关机解禁，`
      + `同时全局空闲策略也会对这台生效（到点自动挂起/关机）。`,
      '授权确认', { type: 'warning', confirmButtonText: '开启授权', cancelButtonText: '取消' })
  } catch { return }
  try {
    await api.powerSaveHostConfig(props.hostId, { actions_allowed: true })
    ElMessage.success(`已开启 ${name} 的自动动作授权`)
    loadPwr()
  } catch (e) {
    ElMessage.error(`授权失败：${e && e.message ? e.message : e}`)
  }
}

const st = computed(() => props.stats || {})
const offlineText = computed(() => `${props.engineDisplay || '引擎'} 离线`)
const alerts = computed(() => st.value.alerts || [])
const num = (v) => (v === null || v === undefined || Number.isNaN(v) ? null : v)

// 顶栏只报两个速度：decode（生成）与 prefill（预填充）。旧「速度」芯片会在
// prompt>0 时偷偷显示 prefill 的值，同一位置两种含义，读数没法比对。
const speedText = (v) => (v === null || v <= 0 ? '—' : `${v.toFixed(1)} t/s`)
// 引擎类型徽章：值来自后端 engine.display。engine_type=auto 时它是端口探测出来的结论，
// 认不出时后端给的是「未识别」——我们不替它圆场。
const engineLabel = computed(() => st.value.display || '—')
const engineUnknown = computed(() => !!st.value.typeAuto && !st.value.detectedType)
const engineTip = computed(() => {
  if (st.value.typeAuto) {
    return st.value.detectedType
      ? `自动识别（按端口 ${st.value.detectEvidence || ''}）`
      : `自动识别：${st.value.detectEvidence || '尚未探测到引擎自证'}`
  }
  return `主机表单里手动指定的引擎类型（未开启自动检测）`
})

const decodeText = computed(() => speedText(num(st.value.gen)))
const prefillText = computed(() => speedText(num(st.value.prompt)))
const speedSourceTip = computed(() => {
  const s = st.value
  if (!s.online) return offlineText.value
  return s.speedSource ? ` · 来源 ${s.speedSource}` : ''
})
const decodeTip = computed(() => (st.value.online
  ? `decode ${num(st.value.gen) || 0} t/s${speedSourceTip.value}` : offlineText.value))
const prefillTip = computed(() => (st.value.online
  ? `prefill ${num(st.value.prompt) || 0} t/s${speedSourceTip.value}` : offlineText.value))
const speedLevel = computed(() => (st.value.online ? 'normal' : 'off'))

// 浏览器标签页标题要素：decode 速度、主机名、prefill 速度（拼串在 App.vue，
// 那里决定顺序与截断）。同时开多台主机时，标签页上能区分的只有「主机名 + 在跑多快」。
watch([() => props.hostName, () => st.value.gen, () => st.value.prompt], () => {
  tabTitle.value = { name: props.hostName || '', gen: num(st.value.gen), prompt: num(st.value.prompt) }
}, { immediate: true })
onBeforeUnmount(() => { tabTitle.value = null })   // 回门户：标题退回全局速度

// 上下文芯片：语义跟着 kind 走，标签不许说谎。
// kind=ctx（llama.cpp/Strata/Basalt 槽位、NInfer 会话）：used=会话占用 → 「上下文 占/总」。
// kind=kv（SGLang/VLLM 池）：used=KV 池驻留（含可回收热缓存），叫「上下文」就是假账
//   → 「KV 池 驻/容」；VLLM 只报百分比时退回百分比。
// （2026-11-13 两轮事故：0/174k 被读成占用 0；sglang 的 128k 驻留被当会话占用。）
const ctxLabel = computed(() => (st.value.ctxKind === 'kv' ? 'KV 池' : '上下文'))
const ctxText = computed(() => {
  const s = st.value
  const u = num(s.ctxUsed)
  const t = num(s.ctxTotal)
  if (u !== null && t !== null) return `${fmtTokens(u)}/${fmtTokens(t)}`
  const r = num(s.ctxRemain)
  if (r !== null && t !== null) return `${fmtTokens(r)}/${fmtTokens(t)}`
  const p = num(s.ctxPct)
  if (p !== null) return `${p}%`
  return '—'
})
const ctxTip = computed(() => {
  const s = st.value
  const u = num(s.ctxUsed)
  const t = num(s.ctxTotal)
  const r = num(s.ctxRemain)
  const p = num(s.ctxPct)
  if (s.ctxKind === 'kv') {
    if (u !== null && t !== null) {
      return `KV 池驻留 ${fmtTokens(u)}/${fmtTokens(t)} (${p === null ? '—' : p}%) · 空闲 ${fmtTokens(Math.max(0, t - u))}（驻留含 LRU 可回收缓存，非会话占用）`
    }
    if (p !== null) return `KV 池占用 ${p}% —— 该引擎只报百分比，不报 token 数（vLLM 的 gpu_cache_usage_perc）`
    return s.online ? '该引擎未上报上下文占用' : offlineText.value
  }
  if (u !== null && t !== null) {
    return `已用 ${fmtTokens(u)}/${fmtTokens(t)} (${p === null ? '—' : p}%) · 剩 ${fmtTokens(Math.max(0, t - u))}`
  }
  if (r !== null && t !== null) {
    return `剩余 ${fmtTokens(r)}/${fmtTokens(t)} · 已用 ${fmtTokens(s.ctxUsed)} (${p === null ? '—' : p}%)`
  }
  return s.online ? '该引擎未上报上下文占用' : offlineText.value
})
const ctxLevel = computed(() => (num(st.value.ctxUsed) === null && num(st.value.ctxRemain) === null && num(st.value.ctxPct) === null
  ? 'off' : alertLevel(alerts.value, 'ctx')))

const dotClass = computed(() => {
  if (props.engineOnline && props.sshOk) return 'online'
  if (props.sshOk) return 'warn'
  return 'offline'
})
const modeDotClass = computed(() => {
  if (props.mode === 'paused') return 'gray'
  if (props.mode === 'ws') return props.connected ? 'green' : 'amber'
  return 'amber'
})

function onModeChange(e) {
  emit('update:mode', e.target.value)
}

async function poweroff() {
  if (!props.hostId) return
  let dbId = null
  try {
    const hosts = await api.hosts()
    const h = (hosts || []).find((x) => x.id === props.hostId)
    dbId = h && h.db_id ? h.db_id : null
  } catch { /* ignore */ }
  if (!dbId) { ElMessage.error('无法解析主机 ID，无法关机'); return }
  const name = props.hostName || props.hostId
  try {
    await ElMessageBox.prompt(
      `将【关机】主机「${name}」。关机后 SSH 立即断开，需手动或带外（IPMI/WOL）重新开机。请输入主机名「${name}」以确认：`,
      '关机确认',
      {
        type: 'warning',
        confirmButtonText: '确认关机',
        cancelButtonText: '取消',
        inputPlaceholder: `输入 ${name} 以确认`,
        inputValidator: (v) => (v === name ? true : '主机名不匹配，无法关机'),
      }
    )
  } catch { return }
  pwrBusy.value = 'poweroff'
  try {
    await http.post(`/hosts/${dbId}/poweroff`)
    ElMessage.info(`已发送关机指令，正在等待 ${name} 下线…`)
  } catch {
    // HTTP 失败常见于 SSH 已随关机中断，不代表指令没生效 —— 交给 sshOk 裁判确认
    ElMessage.info('关机指令已发出（连接中断属正常现象），正在确认下线…')
  }
  armPwrWatch('poweroff')   // 不清 busy：盯 sshOk 翻假才判定关机生效
}

onMounted(() => {
  loadPwr()
  pwrTimer = setInterval(loadPwr, 15000)   // 只刷文案/MAC/授权（门控走实时 sshOk），15s 够用
})
onBeforeUnmount(() => { if (pwrTimer) clearInterval(pwrTimer); if (pwrWatchdog) clearTimeout(pwrWatchdog) })
watch(() => props.hostId, loadPwr)
</script>

<style scoped>
.diag-btn {
  display: inline-flex;
  align-items: center;
  flex: none;
  white-space: nowrap;
  background: transparent;
  border: 1px solid var(--card-border);
  color: var(--text-dim);
  font-size: 12px;
  font-weight: 500;
  padding: 4px 10px;
  border-radius: 12px;
  cursor: pointer;
  transition: color .15s, border-color .15s, background .15s;
}
.diag-btn:hover {
  color: var(--cyan);
  border-color: rgba(0, 229, 255, 0.5);
  background: rgba(0, 229, 255, 0.08);
}
/* 电源快捷入口：唤醒(青) / 挂起(琥珀) / 关机(红)，灰掉时 title 说明原因 */
.pwr-group {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  flex: none;
  padding-left: 10px;
  border-left: 1px solid var(--card-border);
}
.pwr-btn {
  display: inline-flex;
  align-items: center;
  flex: none;
  white-space: nowrap;
  background: transparent;
  border: 1px solid var(--card-border);
  color: var(--text-dim);
  font-size: 12px;
  font-weight: 500;
  padding: 4px 9px;
  border-radius: 12px;
  cursor: pointer;
  transition: color .15s, border-color .15s, background .15s;
}
.pwr-btn.wake:hover:not(:disabled) { color: var(--cyan); border-color: rgba(0, 229, 255, 0.5); background: rgba(0, 229, 255, 0.08); }
.pwr-btn.suspend:hover:not(:disabled) { color: var(--amber); border-color: rgba(255, 197, 61, 0.5); background: rgba(255, 197, 61, 0.08); }
.pwr-btn.off:hover:not(:disabled) { color: var(--red); border-color: rgba(255, 77, 79, 0.5); background: rgba(255, 77, 79, 0.08); }
.pwr-btn:disabled { opacity: 0.38; cursor: not-allowed; }
/* 发指令后的进行中态：菊花转 + 各自主题色高亮。busy 不许变淡——淡掉的菊花像卡死 */
.pwr-btn .spin {
  display: inline-block;
  flex: none;
  width: 11px;
  height: 11px;
  margin-right: 4px;
  border: 1.5px solid currentColor;
  border-right-color: transparent;
  border-radius: 50%;
  animation: pwr-spin 0.8s linear infinite;
}
.pwr-btn.busy, .pwr-btn.busy:disabled { opacity: 1; cursor: progress; }
.pwr-btn.wake.busy { color: var(--cyan); border-color: rgba(0, 229, 255, 0.55); background: rgba(0, 229, 255, 0.10); }
.pwr-btn.suspend.busy { color: var(--amber); border-color: rgba(255, 197, 61, 0.55); background: rgba(255, 197, 61, 0.10); }
.pwr-btn.off.busy { color: var(--red); border-color: rgba(255, 77, 79, 0.55); background: rgba(255, 77, 79, 0.10); }
@keyframes pwr-spin { to { transform: rotate(360deg); } }
.pwr-auth {
  flex: none;
  white-space: nowrap;
  background: rgba(255, 197, 61, 0.1);
  border: 1px dashed rgba(255, 197, 61, 0.55);
  color: var(--amber);
  font-size: 11px;
  padding: 3px 8px;
  border-radius: 10px;
  cursor: pointer;
}
.pwr-auth:hover { background: rgba(255, 197, 61, 0.2); }
.topbar {
  /* 高度由 HostDetailView 的 --tb-h 定义（Tab 条 sticky 偏移与工作区高度都按它推），
     这里的兜底值必须和 --tb-h 一致 */
  height: var(--tb-h, 56px);
  display: flex;
  align-items: center;
  gap: 20px;
  padding: 0 24px;
  border-bottom: 1px solid rgba(0, 229, 255, 0.12);
  background: rgba(10, 14, 23, 0.6);
  backdrop-filter: blur(12px);
  position: sticky;
  top: var(--chrome-top, 0px);
  z-index: 20;
}
.back { color: var(--text-dim); font-size: 13px; flex: none; }
.back:hover { color: var(--cyan); text-decoration: none; }
.host-info { display: flex; align-items: center; gap: 10px; min-width: 0; }
.host-switch { display: inline-flex; align-items: center; gap: 8px; min-width: 0; cursor: pointer; outline: none; }
.host-switch:hover .hostname { color: var(--cyan); }
.host-switch .caret { font-size: 12px; color: var(--text-faint); }
.host-switch:hover .caret { color: var(--cyan); }
.hostname { font-size: 15px; font-weight: 600; min-width: 96px; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
.model { color: var(--text-dim); font-size: 12px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.stats { display: flex; align-items: center; gap: 6px; min-width: 0; overflow-x: auto; scrollbar-width: none; }
.stats::-webkit-scrollbar { display: none; }
.stat {
  flex: none;
  display: inline-flex;
  align-items: baseline;
  gap: 6px;
  padding: 3px 9px;
  border: 1px solid var(--card-border);
  border-radius: 6px;
  background: rgba(16, 24, 40, 0.55);
  white-space: nowrap;
}
.stat.eng { align-items: center; }
.stat.eng .v { font-size: 12px; font-weight: 600; letter-spacing: .3px; color: var(--cyan); }
.stat.eng.unknown .v { color: var(--text-faint); font-weight: 400; }
.stat .k { font-size: 10px; color: var(--text-faint); }
.stat .v { font-size: 12px; color: var(--text); }
.stat.warn .v { color: var(--amber); }
.stat.danger .v { color: var(--red); }
.stat.off .v { color: var(--text-faint); }
/* 操作区常态即「可收缩+内滚动」：其内容自然宽 ≈902px，901–1027px 视口带（iPad 横屏/
   半屏窗口）整页会横向滚动（r4-G1）。宽屏无溢出时 auto 不出滚动条，行为不变；
   900 断点救不到该带，故不再依赖 media。 */
.right { margin-left: auto; display: flex; align-items: center; gap: 8px;
         flex: 1 1 auto; min-width: 0; overflow-x: auto; scrollbar-width: none; }
.right::-webkit-scrollbar { display: none; }
.mode-indicator { width: 8px; height: 8px; border-radius: 50%; }
.mode-indicator.green { background: var(--green); box-shadow: 0 0 6px var(--green); }
.mode-indicator.amber { background: var(--amber); box-shadow: 0 0 6px var(--amber); }
.mode-indicator.gray { background: var(--text-faint); }
.mode-select {
  background: rgba(16, 24, 40, 0.9);
  color: var(--text);
  border: 1px solid var(--card-border);
  border-radius: 6px;
  font-size: 12px;
  padding: 4px 6px;
  outline: none;
  cursor: pointer;
}
.mode-select:hover { border-color: var(--card-border-hover); }

@media (max-width: 900px) {
  /* 窄屏只收紧间距；.right 的可收缩+内滚动已是常态样式（见上） */
  .topbar { gap: 10px; padding: 0 10px; }
  .right { gap: 6px; }
}
</style>
