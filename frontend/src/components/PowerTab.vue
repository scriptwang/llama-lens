<template>
  <div class="power-tab">
    <!-- ============ 本机实时功耗 + 趋势 ============ -->
    <section class="glass card">
      <div class="card-head">
        <h2>{{ hostLabel || hostId }} · 实时功耗</h2>
        <div class="hhead">
          <span class="badge" :class="stateBadge(h)">{{ stateText(h) }}</span>
          <span class="est mono">{{ h.est_w != null ? h.est_w + ' W' : '—' }}</span>
          <button class="mini" :disabled="waking || h.state !== 'offline'"
                  :title="h.state !== 'offline' ? '主机在线，无需唤醒' : '发送 WOL 魔法包唤醒'"
                  @click="wake()">
            {{ waking ? '发送中…' : '⚡ WOL 唤醒' }}
          </button>
        </div>
      </div>

      <div class="hgrid">
        <!-- 左：实时态 -->
        <div class="hstate">
          <div class="hrow">
            <span class="dim">估算功耗</span>
            <b class="mono">{{ h.est_w != null ? h.est_w + ' W' : '—' }}</b>
            <span class="dim">= base + CPU 模型 + Σ GPU 实测</span>
          </div>
          <div class="hrow" v-if="h.details">
            <span class="dim">CPU</span><span class="mono">{{ fmtPct(h.details.cpu_pct) }}</span>
            <span class="dim">GPU 合计</span><span class="mono">{{ h.gpu_total_w != null ? h.gpu_total_w + ' W' : '—' }}</span>
            <span class="dim">会话</span><span class="mono">{{ h.active_sessions ?? '—' }}</span>
          </div>
          <div class="cond" v-if="h.details">
            <span class="citem" :class="ok(h.details.gpu_ok)"><i></i>GPU 空闲</span>
            <span class="citem" :class="ok(h.details.cpu_ok)"><i></i>CPU 空闲</span>
            <span class="citem" :class="ok(h.details.sess_ok)"><i></i>无真人会话</span>
            <span class="citem err" v-if="h.details.gpu_error"><i></i>GPU 读数异常（按繁忙处理）</span>
          </div>
          <div class="hrow" v-if="h.idle_since">
            <span class="dim">空闲中</span>
            <b class="mono">{{ idleLeft() }}</b>
            <span class="dim">后触发动作（{{ policy.idle_minutes }} 分钟）</span>
          </div>
          <div class="hrow" v-else-if="h.last_action">
            <span class="dim">上次动作</span>
            <b>{{ actionText(h.last_action) }}</b>
            <span class="dim mono">{{ ts(h.last_action_ts) }}</span>
          </div>
          <div class="hrow" v-if="h.suspended">
            <span class="badge warn">已按计划挂起/关机</span>
            <span class="dim">需 WOL 唤醒后恢复监控</span>
          </div>
        </div>

        <!-- 右：功耗曲线 -->
        <div class="htrend">
          <div class="trend-head">
            <span class="dim">近 {{ winLabel }}</span>
            <div class="wbtns">
              <button v-for="w in WINDOWS" :key="w.s" :class="{ on: win === w.s }" @click="loadHistory(w.s)">{{ w.label }}</button>
            </div>
            <span class="dim mono" v-if="tier">数据层 {{ tier }}</span>
          </div>
          <TrendChart title="功耗趋势" unit="W" :series="series" :span="win" :height="170" />
        </div>
      </div>

      <!-- 主机级配置 -->
      <details class="cfg">
        <summary>主机级配置（WOL 与功耗模型参数）</summary>
        <div class="cfg-grid">
          <label>base W（整机底耗）<input type="number" step="1" min="0" v-model.number="cfg.base_w" /></label>
          <label>CPU 空闲 W<input type="number" step="1" min="0" v-model.number="cfg.cpu_idle_w" /></label>
          <label>CPU 满载 W<input type="number" step="1" min="0" v-model.number="cfg.cpu_max_w" /></label>
          <label>GPU 空闲阈值 W<input type="number" step="1" min="0" v-model.number="cfg.gpu_power_w" /></label>
          <label>GPU 空闲 util %<input type="number" step="1" min="0" v-model.number="cfg.gpu_util_pct" /></label>
          <label>CPU 空闲 %<input type="number" step="1" min="0" v-model.number="cfg.cpu_pct" /></label>
          <label>WOL MAC<input type="text" class="mono" placeholder="自动探测（留空）" v-model="cfg.mac" /></label>
          <label>WOL 广播地址<input type="text" class="mono" v-model="cfg.broadcast" /></label>
        </div>
        <div class="cfg-foot">
          <label class="pf-check">
            <input type="checkbox" v-model="cfg.actions_allowed" />
            <span><b>允许自动动作</b><em class="dim">未勾选：suspend/poweroff 自动降级为 log（只记审计），手动按钮同样不可用</em></span>
          </label>
          <div class="cfg-foot-btns">
            <button class="btn" :disabled="cfgSaving" @click="saveCfg">{{ cfgSaving ? '保存中…' : '保存主机配置' }}</button>
          </div>
        </div>
      </details>
    </section>

    <!-- ============ 空闲策略：时间表 + 是否生效 + 表单 ============ -->
    <section class="glass card">
      <div class="card-head">
        <h2>空闲策略</h2>
        <div class="hhead">
          <span class="badge" :class="policyStatus.cls">{{ policyStatus.text }}</span>
          <button class="btn" :disabled="policySaving" @click="savePolicy">{{ policySaving ? '保存中…' : '保存策略' }}</button>
        </div>
      </div>

      <!-- 一句话回答"现在到底生效没"：服务器时间 + 窗口/动作 + 本主机待遇 -->
      <p class="sum">
        <span class="mono">{{ nowLocal }}</span>
        <span>{{ policyStatus.why }}</span>
        <span class="dim" v-if="policy.enabled && inWin && nextFire">预计 <b class="mono">{{ nextFire }}</b></span>
      </p>

      <!-- 24 小时生效时间轴：一眼看出哪几个小时会检测、会挂起 -->
      <div class="tl-wrap">
        <div class="tl-title">
          <span>24 小时检测窗口：蓝=会检测并按策略动作 · 灰=不检测（累计清零） · 黄=窗口内但策略未启用</span>
          <span class="dim mono">{{ winText() }}</span>
        </div>
        <div class="tl" :class="{ paused: !policy.enabled }">
          <div v-for="i in 24" :key="i" class="cell" :class="{ on: hourOn(i - 1) }" :title="hourTip(i - 1)"></div>
          <div class="now" :style="{ left: `calc(3px + (100% - 6px) * ${nowFrac / 100})` }" :title="'现在 ' + nowHM"></div>
        </div>
        <div class="tl-x">
          <span v-for="t in ['00', '03', '06', '09', '12', '15', '18', '21', '24']" :key="t">{{ t }}</span>
        </div>
        <div class="tl-legend">
          <span class="dim">黄线 = 现在 {{ nowHM }}</span>
          <span class="dim" v-if="policy.enabled && inWin && !h.idle_since && policy.action !== 'log'">本机当前不空闲，空闲计时未启动</span>
        </div>
      </div>

      <!-- 预设：常见需求一键到位（含"全天"）-->
      <div class="presets">
        <span class="dim">窗口预设</span>
        <button v-for="p in WIN_PRESETS" :key="p.label" :class="{ on: isPreset(p) }" @click="applyWinPreset(p)">{{ p.label }}</button>
        <span class="dim sep">空闲时长</span>
        <button v-for="m in IDLE_PRESETS" :key="m" :class="{ on: policy.idle_minutes === m }" @click="policy.idle_minutes = m">{{ m }} 分</button>
      </div>

      <div class="pform">
        <div class="pf-grid">
          <label class="pf-check-inline">
            <input type="checkbox" v-model="policy.enabled" />
            <span><b>启用自动动作</b><em class="dim">停用＝只观察统计，不动手</em></span>
          </label>
          <label>检测窗口起
            <el-time-select v-model="policy.window_start" :disabled="allDay" start="00:00" step="00:15"
                            end="23:45" placeholder="00:00" arrow-control style="width: 100%" />
          </label>
          <label>检测窗口止
            <el-time-select v-model="policy.window_end" :disabled="allDay" start="00:15" step="00:15"
                            end="23:45" placeholder="09:00" arrow-control style="width: 100%" />
          </label>
          <label class="pf-check-inline">
            <input type="checkbox" v-model="allDay" />
            <span><b>全天检测</b><em class="dim">00:00 → 24:00</em></span>
          </label>
          <label>连续空闲（分钟）
            <input type="number" min="1" max="1440" v-model.number="policy.idle_minutes" />
          </label>
          <label>空闲动作
            <el-select v-model="policy.action" style="width: 100%">
              <el-option label="仅记录 log（不动手）" value="log" />
              <el-option label="挂起 suspend" value="suspend" />
              <el-option label="关机 poweroff" value="poweroff" />
            </el-select>
          </label>
        </div>
        <p class="pf-note warn-text" v-if="windowInvalid">{{ windowInvalid }}</p>
        <p class="pf-note dim" v-if="sch && sch.last_error">调度器异常：{{ sch.last_error }}</p>
      </div>

      <!-- 手动操作：与时间表无关，立刻执行；仍受主机级【允许自动动作】约束 -->
      <div class="manual">
        <span class="manual-label">
          <b>手动操作</b>
          <em class="dim">不等窗口、不等空闲累计，点了就执行；恢复用上方【⚡ WOL 唤醒】。未勾选【允许自动动作】的主机不可用</em>
        </span>
        <div class="manual-btns">
          <button class="btn warn-btn" :disabled="actBusy !== '' || !canManualAction || h.state === 'offline'"
                  :title="canManualAction ? '立即挂起本机（suspend，内存态保留，WOL/电源键恢复）' : suspendDisabledTip"
                  @click="manualAction('suspend')">
            {{ actBusy === 'suspend' ? '挂起中…' : '⏸ 立即挂起' }}
          </button>
          <button class="btn danger" :disabled="actBusy !== '' || !canManualAction || h.state === 'offline'"
                  :title="canManualAction ? '立即关机（poweroff，比挂起重，只能 WOL/电源键恢复）' : suspendDisabledTip"
                  @click="manualAction('poweroff')">
            {{ actBusy === 'poweroff' ? '关机中…' : '⏻ 立即关机' }}
          </button>
        </div>
      </div>

      <details class="cfg adv">
        <summary>判定口径与高级项（活跃会话 / 夜间报告时刻）</summary>
        <div class="pf-grid adv-grid">
          <label class="pf-check-inline">
            <input type="checkbox" v-model="policy.check_sessions" />
            <span><b>检查活跃会话</b><em class="dim">有真人登录/SSH 会话时不判空闲</em></span>
          </label>
          <label>报告时刻
            <el-time-select v-model="policy.report_at" start="00:00" step="00:05" end="23:55"
                            placeholder="09:05" arrow-control style="width: 100%" />
          </label>
        </div>
        <p class="pf-note dim">
          口径：窗口内连续空闲（CPU ≤ 阈值 且 各 GPU 功耗 &lt; 阈值，可选无真人会话）达到「连续空闲」时长即执行动作；
          未授权主机（未勾选「允许自动动作」）自动降级为 log。离开窗口或负载恢复会立即打断空闲累计。
          上面这张时间表对所有主机共用，会不会真动手由每台主机各自的【允许自动动作】决定（在上方「主机级配置」里）。
          夜间报告固定统计前一日 21:00 → 当日 09:30，到「报告时刻」自动生成，与策略启停无关。
        </p>
      </details>
    </section>

    <!-- ============ 夜间报告 ============ -->
    <section class="glass card">
      <div class="card-head">
        <h2>夜间报告</h2>
        <span class="dim">前一日 21:00 → 当日 09:30 · 估算能耗（下限值）</span>
      </div>
      <div class="rlist" v-if="reports.length">
        <div v-for="r in reports" :key="r.date" class="rrow" :class="{ on: reportDate === r.date }" @click="viewReport(r.date)">
          <span class="mono">{{ r.date }}</span>
          <span class="dim mono">{{ ts(r.generated_at) }}</span>
          <button class="mini" @click.stop="regen(r.date)">重新生成</button>
        </div>
      </div>
      <p v-else class="dim">暂无报告（到「报告时刻」自动生成，也可对任意日期手动重新生成）。</p>
      <pre v-if="reportContent" class="rmd mono">{{ reportContent }}</pre>
    </section>

    <!-- ============ 功耗审计（本机 · 服务端分页） ============ -->
    <section class="glass card">
      <div class="card-head">
        <h2>功耗审计（{{ hostLabel || hostId }}）</h2>
        <span class="dim">空闲开始 / 中断 / 动作 / 唤醒 / 报告</span>
      </div>
      <div class="aud-bar">
        <label class="aud-size">每页
          <select v-model.number="audLimit">
            <option :value="15">15</option>
            <option :value="25">25</option>
            <option :value="50">50</option>
            <option :value="100">100</option>
          </select> 条
        </label>
        <span class="dim">第 {{ audPage }} / {{ audPages }} 页 · 共 {{ audTotal }} 条</span>
        <span class="aud-nav">
          <button :disabled="audPage <= 1" @click="gotoAudPage(1)">最前</button>
          <button :disabled="audPage <= 1" @click="gotoAudPage(audPage - 1)">上一页</button>
          <button :disabled="audPage >= audPages" @click="gotoAudPage(audPage + 1)">下一页</button>
          <button :disabled="audPage >= audPages" @click="gotoAudPage(audPages)">最后</button>
        </span>
      </div>
      <table class="tbl" v-if="actions.length">
        <thead><tr><th>时间</th><th>事件</th><th>详情</th></tr></thead>
        <tbody>
          <tr v-for="(a, i) in actions" :key="audOffset + i">
            <td class="mono">{{ ts(a.ts) }}</td>
            <td><span class="badge" :class="actionBadge(a.action)">{{ actionText(a.action) }}</span></td>
            <td class="dim">{{ a.detail }}</td>
          </tr>
        </tbody>
      </table>
      <p v-else class="dim">暂无记录。</p>
    </section>
  </div>
</template>

<script setup>
import { computed, onBeforeUnmount, onMounted, reactive, ref, watch } from 'vue'
import TrendChart from './TrendChart.vue'
import { api } from '../api.js'

const props = defineProps({
  hostId: { type: String, required: true },
  active: { type: Boolean, default: false },
  hostLabel: { type: String, default: '' }
})

// 近端 5/15/30 分钟用于看引擎起停时的分钟级形状（走后端内存环形缓冲，零额外开销）
const WINDOWS = [
  { s: 300, label: '5m' },
  { s: 900, label: '15m' },
  { s: 1800, label: '30m' },
  { s: 3600, label: '1h' },
  { s: 86400, label: '24h' },
  { s: 604800, label: '7d' },
  { s: 2592000, label: '30d' }
]

// 常见需求一键设窗（全天用 24:00 作为止点，否则 HH:MM 表达不了整天）
const WIN_PRESETS = [
  { label: '全天', start: '00:00', end: '24:00' },
  { label: '仅夜间 00:00–09:00', start: '00:00', end: '09:00' },
  { label: '跨午夜 22:00–06:00', start: '22:00', end: '06:00' },
  { label: '白天 09:00–21:00', start: '09:00', end: '21:00' }
]
const IDLE_PRESETS = [15, 30, 60, 120, 180]

const h = reactive({
  state: '', raw_state: '', online: false, suspended: false,
  est_w: null, gpu_total_w: null, active_sessions: null,
  details: null, idle_since: null, idle_sec: 0,
  last_action: null, last_action_ts: null
})
const cfg = reactive({
  base_w: 40, cpu_idle_w: 45, cpu_max_w: 135, gpu_power_w: 25,
  gpu_util_pct: 10, cpu_pct: 5, mac: '', broadcast: '10.0.0.255', actions_allowed: false
})
const policy = reactive({
  enabled: 0, window_start: '00:00', window_end: '09:00',
  idle_minutes: 180, action: 'log', check_sessions: 1, report_at: '09:05'
})
const inWin = ref(false)
const nowHM = ref('')
const nowLocal = ref('—')
const nowFrac = ref(0)          // 当前时刻在 24 小时轴上的位置
const sch = ref(null)
const win = ref(3600)
const series = ref([])
const tier = ref('')
const actions = ref([])
// 审计日志走服务端分页：以前是「全局拉 100 条再按主机过滤」，
// 别的机器刷屏时这台的历史直接被挤出窗口，翻都翻不到。
const audLimit = ref(25)
const audPage = ref(1)
const audTotal = ref(0)
const audPages = computed(() => Math.max(1, Math.ceil(audTotal.value / audLimit.value)))
const audOffset = computed(() => (audPage.value - 1) * audLimit.value)

async function loadActions() {
  try {
    const r = await api.powerActions({
      mid: props.hostId, limit: audLimit.value, offset: audOffset.value
    })
    actions.value = r.rows || []
    audTotal.value = r.total || 0
    const pages = Math.max(1, Math.ceil(audTotal.value / audLimit.value))
    if (audPage.value > pages) { audPage.value = pages; await loadActions() }
  } catch (e) { console.error('[power] 审计日志加载失败', e) }
}

function gotoAudPage(p) {
  const next = Math.min(Math.max(1, p), audPages.value)
  if (next === audPage.value) return
  audPage.value = next
  loadActions()
}

watch([audLimit, () => props.hostId], () => {
  audPage.value = 1
  loadActions()
})
const reports = ref([])
const reportDate = ref('')
const reportContent = ref('')
const policySaving = ref(false)
const cfgSaving = ref(false)
const waking = ref(false)
const actBusy = ref('')
let timer = null

const winLabel = computed(() =>
  win.value >= 86400 ? (win.value / 86400).toFixed(win.value % 86400 ? 1 : 0) + ' 天'
    : Math.round(win.value / 60) + ' 分钟')

// ---------------- 窗口/生效状态（回答"策略到底生效没"）----------------

const allDay = computed({
  get: () => policy.window_start === '00:00' && policy.window_end === '24:00',
  set: (v) => {
    if (v) { policy.window_start = '00:00'; policy.window_end = '24:00' }
    else if (allDay.value) { policy.window_start = '00:00'; policy.window_end = '09:00' }
  }
})

function hmMin(v) {
  const m = /^(\d{1,2}):(\d{2})$/.exec(String(v || '').trim())
  if (!m) return null
  return Number(m[1]) * 60 + Number(m[2])
}

function winEndMin() {
  return policy.window_end === '24:00' ? 1440 : hmMin(policy.window_end)
}

function hourOn(hour) {
  // 用小时中点判定，避免 00:00 / 09:00 这类边界在 24 格里产生歧义
  const s = hmMin(policy.window_start), e = winEndMin()
  if (s == null || e == null) return false
  const m = hour * 60 + 30
  if (s <= e) return s <= m && m < e
  return m >= s || m < e
}

function hourTip(hour) {
  const lbl = `${String(hour).padStart(2, '0')}:00–${String((hour + 1) % 24).padStart(2, '0')}:00`
  if (!policy.enabled) return `${lbl}：窗口时段，但策略未启用 → 不会动作`
  return `${lbl}：${hourOn(hour) ? '检测中，达标会' + actionText(policy.action) : '不检测（空闲累计会被清零）'}`
}

function winText() {
  const s = policy.window_start || '?', e = policy.window_end || '?'
  if (allDay.value) return '全天 00:00 → 24:00'
  const sMin = hmMin(s), eMin = winEndMin()
  const cross = sMin != null && eMin != null && sMin > eMin
  return `${s} → ${e}${cross ? '（跨午夜）' : ''}`
}

const windowInvalid = computed(() => {
  const s = hmMin(policy.window_start), e = winEndMin()
  if (s == null || e == null) return '窗口时间格式非法（应为 HH:MM，止点可为 24:00）。'
  if (s === e) return `起止相同（${policy.window_start}→${policy.window_end}）等于永不检测；要全天请勾「全天检测」。`
  return ''
})

const canManualAction = computed(() => !!cfg.actions_allowed)
const suspendDisabledTip = computed(() => {
  if (!cfg.actions_allowed) return '该主机未勾选【允许自动动作】，手动挂起/关机同样被拦截（先在下方勾选并保存）'
  if (h.state === 'offline') return '主机已离线，无需挂起（要恢复用 WOL 唤醒）'
  return ''
})

const policyStatus = computed(() => {
  if (!policy.enabled) {
    return { cls: 'dim', text: '未启用', why: '策略未启用：只观察与统计，不会挂起/关机' }
  }
  if (!inWin.value) {
    return { cls: 'dim', text: '现在不检测', why: `不在检测窗口（${winText()}）：空闲累计清零，进入窗口后重新计时` }
  }
  if (policy.action === 'log') {
    return { cls: 'warn', text: '窗口内 · 只记录', why: '在窗口内，但空闲动作设为 log：达标只写审计，不动手' }
  }
  if (!cfg.actions_allowed) {
    return { cls: 'warn', text: '窗口内 · 本机不会动', why: '在窗口内，但本机未勾选【允许自动动作】：达标只写审计（降级 log）' }
  }
  return { cls: 'ok', text: '窗口内 · 生效中', why: `在窗口内：本机连续空闲 ≥ ${policy.idle_minutes} 分钟 → ${actionText(policy.action)}` }
})

const nextFire = computed(() => {
  if (!policy.enabled || !inWin.value || !cfg.actions_allowed || policy.action === 'log') return ''
  if (!h.idle_since) return ''
  const left = policy.idle_minutes * 60 - (h.idle_sec || 0)
  if (left <= 0) return '条件已满足（下一个 tick 执行）'
  const t = new Date(Date.now() + left * 1000)
  return `${String(t.getHours()).padStart(2, '0')}:${String(t.getMinutes()).padStart(2, '0')} 左右`
})

function isPreset(p) {
  return policy.window_start === p.start && policy.window_end === p.end
}
function applyWinPreset(p) {
  policy.window_start = p.start
  policy.window_end = p.end
}

function stateBadge(x) {
  if (x.suspended) return 'warn'
  if (x.state === 'idle') return 'ok'
  if (x.state === 'busy') return 'warn'
  return 'dim'
}
function stateText(x) {
  if (x.suspended) return '已挂起'
  const t = { idle: '空闲', busy: '繁忙', offline: '离线', unknown: '待判定' }[x.state] || x.state || '—'
  // state 为迟滞后的稳定态；与即时判定不一致 = 正在阈值抖动，尚未切换
  return (x.raw_state && x.raw_state !== x.state) ? t + '（抖动中）' : t
}
function actionBadge(a) {
  if (a === 'poweroff' || a === 'action_error' || a === 'wake_error') return 'danger'
  if (a === 'suspend' || a === 'idle_start') return 'warn'
  return 'ok'
}
function actionText(a) {
  return {
    idle_start: '空闲开始', idle_break: '空闲中断', log: '记录 log', suspend: '挂起',
    poweroff: '关机', wake: 'WOL 唤醒', mac_corrected: 'MAC 纠正',
    action_error: '动作失败', wake_error: '唤醒失败', idle_break_offline: '离线重置'
  }[a] || a
}
function ok(v) { return v ? 'y' : 'n' }
function fmtPct(v) { return v == null ? '—' : v.toFixed(1) + '%' }
function ts(t) {
  if (!t) return '—'
  return new Date(t * 1000).toLocaleString('zh-CN', { hour12: false })
}
function idleLeft() {
  const left = Math.max(0, policy.idle_minutes * 60 - (h.idle_sec || 0))
  return `${Math.floor(left / 60)}:${String(Math.floor(left % 60)).padStart(2, '0')} 剩余`
}

function bindOverview(o) {
  sch.value = o.scheduler
  inWin.value = !!o.in_window
  const d = o.now ? new Date(o.now * 1000) : new Date()
  nowHM.value = `${String(d.getHours()).padStart(2, '0')}:${String(d.getMinutes()).padStart(2, '0')}`
  nowLocal.value = o.now_local || nowHM.value
  nowFrac.value = (d.getHours() * 60 + d.getMinutes()) / 1440 * 100
  const s = (o.hosts || []).find((x) => x.mid === props.hostId)
  if (!s) return
  h.state = s.state
  h.raw_state = s.raw_state
  h.online = s.state !== 'offline'
  h.suspended = !!s.suspended
  h.est_w = s.est_w
  h.gpu_total_w = s.gpu_total_w
  h.active_sessions = s.active_sessions
  h.details = s.details
  h.idle_since = s.idle_since
  h.idle_sec = s.idle_sec
  h.last_action = s.last_action
  h.last_action_ts = s.last_action_ts
}

async function loadAll() {
  try {
    const [o, p, rp] = await Promise.all([
      api.powerOverview(), api.powerPolicy(), api.powerReports()
    ])
    bindOverview(o)
    Object.assign(policy, p)
    reports.value = rp
  } catch (e) { console.error('[power] 加载失败', e) }
  loadActions()
}

async function loadHistory(w) {
  win.value = w
  try {
    const b = await api.powerHistory(props.hostId, { window: w })
    tier.value = b.tier || ''
    const s = b.series || {}
    series.value = [
      { name: '估算功耗', ts: (s.power_est || {}).ts || [], values: (s.power_est || {}).values || [], color: '#00e5ff', area: true },
      { name: 'GPU 合计', ts: (s.gpu_power || {}).ts || [], values: (s.gpu_power || {}).values || [], color: '#00ff9d', step: true },
      { name: 'CPU %', ts: (s.cpu || {}).ts || [], values: (s.cpu || {}).values || [], color: '#ff9d00' }
    ]
  } catch (e) {
    console.error('[power] 历史加载失败', props.hostId, e)
    series.value = []
  }
}

async function loadCfg() {
  try {
    const c = await api.powerHostConfig(props.hostId)
    Object.assign(cfg, c)
  } catch (e) { console.error('[power] 主机配置加载失败', props.hostId, e) }
}

async function savePolicy() {
  if (windowInvalid.value) { alert(windowInvalid.value); return }
  policySaving.value = true
  try {
    await api.powerSavePolicy({ ...policy })
    await loadAll()
  } catch (e) { alert('策略保存失败：' + e.message) } finally { policySaving.value = false }
}

async function saveCfg() {
  cfgSaving.value = true
  try {
    await api.powerSaveHostConfig(props.hostId, { ...cfg })
    await loadCfg()
  } catch (e) { alert('主机配置保存失败：' + e.message) } finally { cfgSaving.value = false }
}

async function wake() {
  if (!confirm(`向 ${props.hostLabel || props.hostId} 发送 WOL 魔法包？\n（MAC 未配置时将自动 SSH 探测并纠正）`)) return
  waking.value = true
  try {
    const r = await api.powerWake(props.hostId)
    alert(`WOL 已发送（MAC ${r.mac}，${r.broadcast_targets} 个广播目标）`)
    cfg.mac = r.mac
    await loadAll()
  } catch (e) { alert('WOL 失败：' + e.message) } finally { waking.value = false }
}

// 手动挂起/关机：不等窗口、不等空闲累计，但走后端同一条授权 + 审计路径
async function manualAction(action) {
  const name = props.hostLabel || props.hostId
  const label = action === 'suspend' ? '挂起（suspend）' : '关机（poweroff）'
  const impact = `当前状态 ${stateText(h)} · GPU 合计 ${h.gpu_total_w ?? '—'} W · 活跃会话 ${h.active_sessions ?? '—'} · 估算 ${h.est_w ?? '—'} W`
  const recover = action === 'suspend'
    ? '挂起后该主机上正在跑的推理请求与任务会被中断；恢复需在功耗页点【⚡ WOL 唤醒】（前提：该主机网卡/BIOS 已开 Wake-on-LAN），或按电源键。'
    : '关机比挂起更重：内存态全部丢失，只能 WOL 或按电源键恢复，引擎不会自启的话要手动拉起。'
  const first = `确认对 ${name} 立即${label}？\n\n影响面：${impact}\n\n${recover}`
  if (!confirm(first)) return
  if (action === 'poweroff' && !confirm(`再确认一次：${name} 真的要现在${label}吗？此操作不可撤销。`)) return
  actBusy.value = action
  try {
    await api.powerHostAction(props.hostId, action)
    await loadAll()
  } catch (e) {
    alert(`${label} 失败：${e.message}`)
  } finally {
    actBusy.value = ''
  }
}

async function viewReport(date) {
  reportDate.value = date
  try {
    const r = await api.powerReport(date)
    reportContent.value = r.content
  } catch (e) { reportContent.value = '加载失败：' + e.message }
}

async function regen(date) {
  try {
    await api.powerRegenerateReport(date)
    await loadAll()
    viewReport(date)
  } catch (e) { alert('重新生成失败：' + e.message) }
}

function startPolling() {
  if (timer) return
  timer = setInterval(loadAll, 15000)
}
function stopPolling() { if (timer) { clearInterval(timer); timer = null } }

async function load() {
  await Promise.all([loadAll(), loadCfg(), loadHistory(3600)])
}

watch(() => props.active, (v) => {
  if (v) { load(); startPolling() } else { stopPolling(); reportContent.value = ''; reportDate.value = '' }
})
onMounted(() => { if (props.active) load() })
onBeforeUnmount(stopPolling)
</script>

<style scoped>
.power-tab { display: flex; flex-direction: column; gap: 16px; }
.card { padding: 18px 20px; transition: border-color .2s; }
.card:hover { border-color: var(--card-border-hover); }
.card h2 {
  font-size: 15px; margin: 0; color: var(--text);
  display: flex; align-items: center; gap: 8px;
}
.card h2::before {
  content: ''; width: 3px; height: 14px; background: var(--cyan);
  box-shadow: 0 0 6px var(--cyan); border-radius: 2px; flex: none;
}
.card-head { display: flex; justify-content: space-between; align-items: center; margin-bottom: 14px; gap: 12px; flex-wrap: wrap; }
.dim { color: var(--text-faint); font-size: 12px; }
.mono { font-family: var(--mono, ui-monospace, monospace); }

/* 按钮 */
.btn {
  background: rgba(0, 229, 255, 0.12); color: var(--cyan); border: 1px solid var(--card-border);
  border-radius: 6px; font-size: 12px; padding: 6px 14px; cursor: pointer; font-family: inherit;
}
.btn:hover:not(:disabled) { background: rgba(0, 229, 255, 0.2); }
.btn:disabled { opacity: .5; cursor: default; }
.mini {
  background: transparent; color: var(--text-dim); border: 1px solid var(--card-border);
  border-radius: 5px; font-size: 11px; padding: 3px 9px; cursor: pointer; font-family: inherit;
}
.mini:hover:not(:disabled) { color: var(--cyan); border-color: var(--card-border-hover); }
.mini:disabled { opacity: .5; cursor: default; }

/* 主机卡 */
.hhead { display: flex; align-items: center; gap: 10px; flex-wrap: wrap; }
.est { font-size: 16px; font-weight: 700; color: var(--cyan); }
.hgrid { display: grid; grid-template-columns: minmax(280px, 1fr) 2fr; gap: 18px; }
@media (max-width: 900px) { .hgrid { grid-template-columns: 1fr; } }
.hstate { display: flex; flex-direction: column; gap: 10px; }
.hrow { display: flex; align-items: baseline; gap: 8px; flex-wrap: wrap; font-size: 13px; color: var(--text-dim); }
.hrow b { color: var(--text); }
.cond { display: flex; flex-wrap: wrap; gap: 8px; }
.citem {
  display: inline-flex; align-items: center; gap: 5px; font-size: 11px;
  border: 1px solid var(--card-border); border-radius: 10px; padding: 2px 9px; color: var(--text-dim);
}
.citem i { width: 6px; height: 6px; border-radius: 50%; background: var(--text-faint); }
.citem.y { color: var(--green); border-color: rgba(0, 255, 157, 0.3); }
.citem.y i { background: var(--green); box-shadow: 0 0 5px var(--green); }
.citem.err { color: var(--amber); border-color: rgba(255, 197, 61, 0.4); }
.citem.err i { background: var(--amber); }

/* 趋势 */
.htrend { display: flex; flex-direction: column; gap: 6px; }
.trend-head { display: flex; align-items: center; gap: 10px; flex-wrap: wrap; }
.wbtns { display: flex; gap: 4px; flex-wrap: wrap; }
.wbtns button {
  background: transparent; color: var(--text-dim); border: 1px solid transparent;
  border-radius: 5px; font-size: 11px; padding: 2px 9px; cursor: pointer; font-family: inherit;
}
.wbtns button:hover { color: var(--text); }
.wbtns button.on { color: var(--cyan); border-color: var(--card-border); background: rgba(0, 229, 255, 0.08); }

/* 一句话生效说明 */
.sum {
  display: flex; align-items: baseline; gap: 10px; flex-wrap: wrap;
  margin: 0 0 12px; font-size: 13px; color: var(--text-dim);
}
.sum .mono { color: var(--text); }
.sum b { color: var(--amber); }

/* 24 小时生效时间轴 */
.tl-wrap { display: flex; flex-direction: column; gap: 5px; margin-bottom: 14px; }
.tl-title { display: flex; justify-content: space-between; gap: 10px; font-size: 12px; color: var(--text-dim); flex-wrap: wrap; }
.tl {
  display: flex; gap: 2px; height: 30px; padding: 3px; position: relative;
  background: var(--inset-bg); border: 1px solid var(--card-border); border-radius: 7px;
}
.tl .cell { flex: 1; border-radius: 3px; background: rgba(143, 163, 200, 0.10); }
.tl .cell.on { background: rgba(0, 229, 255, 0.30); box-shadow: inset 0 0 0 1px rgba(0, 229, 255, 0.5); }
.tl.paused .cell.on { background: rgba(255, 197, 61, 0.22); box-shadow: inset 0 0 0 1px rgba(255, 197, 61, 0.4); }
.tl .now {
  position: absolute; top: 1px; bottom: 1px; width: 2px;
  background: var(--amber); box-shadow: 0 0 7px var(--amber); pointer-events: none;
}
.tl-x { display: flex; justify-content: space-between; font-size: 10px; color: var(--text-faint); }
.tl-legend { display: flex; gap: 14px; flex-wrap: wrap; }
.tl-legend b { color: var(--amber); }

/* 预设 */
.presets { display: flex; align-items: center; gap: 6px; flex-wrap: wrap; margin-bottom: 12px; }
.presets button {
  background: transparent; color: var(--text-dim); border: 1px solid var(--card-border);
  border-radius: 5px; font-size: 11px; padding: 3px 10px; cursor: pointer; font-family: inherit;
}
.presets button:hover { color: var(--text); border-color: var(--card-border-hover); }
.presets button.on { color: var(--cyan); border-color: rgba(0, 229, 255, 0.5); background: rgba(0, 229, 255, 0.1); }
.presets .sep { margin-left: 10px; }

/* 策略表单 */
.pform { display: flex; flex-direction: column; gap: 12px; }
.pf-check { display: flex; align-items: flex-start; gap: 10px; cursor: pointer; font-size: 13px; color: var(--text); }
.pf-check input { margin-top: 2px; }
.pf-check em { display: block; font-style: normal; font-size: 11px; margin-top: 2px; }
.pf-check-inline em { display: block; font-style: normal; font-size: 11px; margin-top: 2px; }
.pf-grid { display: grid; grid-template-columns: repeat(auto-fill, minmax(190px, 1fr)); gap: 10px 16px; }
.pf-grid label { display: flex; flex-direction: column; gap: 4px; font-size: 12px; color: var(--text-dim); }
.pf-grid label.pf-check-inline { justify-content: center; }
input[type='number'], input[type='text'] {
  background: var(--inset-bg); border: 1px solid var(--card-border); border-radius: 6px;
  padding: 6px 8px; font-size: 13px; color: var(--text); font-family: inherit;
}
input:focus { outline: none; border-color: var(--card-border-hover); }
.pf-note { font-size: 11px; line-height: 1.7; margin: 0; }
.warn-text { color: var(--amber); }

/* EP 控件在本主题下的贴合（EP 变量已由 ctl-theme.css 统一，这里只调尺寸） */
.pf-grid :deep(.el-select), .pf-grid :deep(.el-time-select) { width: 100%; }
.pf-grid :deep(.el-input__wrapper) { background: var(--inset-bg); box-shadow: 0 0 0 1px var(--card-border) inset; }

/* 手动操作：紧贴策略卡，避免"按钮在哪"的寻宝游戏 */
.manual {
  display: flex; align-items: center; justify-content: space-between; gap: 14px; flex-wrap: wrap;
  margin-top: 16px; padding-top: 12px; border-top: 1px dashed var(--card-border);
}
.manual-label { display: flex; flex-direction: column; gap: 3px; font-size: 13px; color: var(--text); }
.manual-label em { font-style: normal; max-width: 620px; line-height: 1.6; }
.manual-btns { display: flex; gap: 8px; flex: none; }
.btn.warn-btn { background: rgba(255, 197, 61, 0.12); color: var(--amber); }
.btn.warn-btn:hover:not(:disabled) { background: rgba(255, 197, 61, 0.2); }
.btn.danger { background: rgba(255, 93, 93, 0.12); color: var(--red, #ff5d5d); border-color: rgba(255, 93, 93, 0.35); }
.btn.danger:hover:not(:disabled) { background: rgba(255, 93, 93, 0.2); color: #ff8585; }

/* 高级项折叠 */
.adv-grid { margin-top: 12px; }

/* 主机级配置 */
.cfg { margin-top: 14px; border-top: 1px dashed var(--card-border); padding-top: 10px; }
.cfg summary { font-size: 12px; color: var(--text-dim); cursor: pointer; user-select: none; }
.cfg summary:hover { color: var(--cyan); }
.cfg-grid { display: grid; grid-template-columns: repeat(auto-fill, minmax(180px, 1fr)); gap: 10px 16px; margin-top: 12px; }
.cfg-grid label { display: flex; flex-direction: column; gap: 4px; font-size: 12px; color: var(--text-dim); }
.cfg-foot { display: flex; justify-content: space-between; align-items: center; gap: 12px; margin-top: 14px; flex-wrap: wrap; }
.cfg-foot-btns { display: flex; gap: 8px; align-items: center; }

/* 报告 */
.rlist { display: flex; flex-direction: column; }
.rrow {
  display: flex; align-items: center; gap: 16px; padding: 8px 10px;
  border-bottom: 1px solid var(--card-border); font-size: 13px; cursor: pointer;
}
.rrow:hover, .rrow.on { background: var(--card-inset); }
.rrow .mini { margin-left: auto; }
.rmd {
  background: var(--inset-bg); border: 1px solid var(--card-border); border-radius: 8px;
  padding: 14px 16px; font-size: 12px; line-height: 1.7; color: var(--text-dim);
  white-space: pre-wrap; word-break: break-all; max-height: 420px; overflow: auto; margin: 12px 0 0;
}

/* 审计表 */
.aud-bar { display: flex; align-items: center; gap: 12px; flex-wrap: wrap; margin: 0 0 8px; font-size: 12px; }
.aud-size { display: inline-flex; align-items: center; gap: 4px; color: var(--text-dim); }
.aud-size select {
  background: var(--card-inset); color: var(--text); border: 1px solid var(--border);
  border-radius: 4px; padding: 2px 4px; font: inherit;
}
.aud-nav { display: inline-flex; gap: 4px; margin-left: auto; }
.aud-nav button {
  background: var(--card-inset); color: var(--text); border: 1px solid var(--border);
  border-radius: 4px; padding: 3px 8px; font: inherit; cursor: pointer;
}
.aud-nav button:hover:not(:disabled) { border-color: var(--accent); color: var(--accent); }
.aud-nav button:disabled { opacity: .4; cursor: default; }
.tbl { width: 100%; border-collapse: collapse; font-size: 12px; }
.tbl th {
  text-align: left; color: var(--text-faint); font-weight: 500; padding: 6px 10px;
  border-bottom: 1px solid var(--card-border);
}
.tbl td { padding: 6px 10px; border-bottom: 1px solid rgba(143, 163, 200, 0.08); color: var(--text-dim); }
.tbl tr:hover td { background: var(--card-inset); }
</style>
