<template>
  <div class="detail">
    <TopBar
      :host-id="props.id"
      :host-name="hostName"
      :model-name="modelName"
      :model-title="modelTitle"
      :engine-online="engineOnline"
      :engine-display="engineDisplay"
      :caps="caps"
      :ssh-ok="sshOk"
      :stats="topStats"
      :mode="mode"
      :degraded="degraded"
      :connected="connected"
      @update:mode="setMode"
    />

    <!-- 唤醒入口已经在顶栏（TopBar 的【唤醒】），这里不再把人支使到功耗 Tab：
         横幅就在顶栏下面，跳 Tab 属于让人绕一圈回到原地 -->
    <div v-if="!sshOk" class="banner-danger">主机不可达（SSH 断开{{ engineDisplay && engineDisplay !== '未识别' ? `，${engineDisplay} 引擎状态未知` : '' }}）· 若已按空闲策略挂起/关机，用右上角【唤醒】发 WOL</div>

    <!-- 平级 Tab：监控 / 服务（?tab=service 可深链） -->
    <nav ref="tabsRef" class="tabs">
      <button v-for="t in visibleTabs" :key="t.key" :class="{ on: currentTab === t.key }" @click="switchTab(t.key)">{{ t.label }}</button>
    </nav>

    <main class="content">
      <!-- ============ 监控 Tab ============ -->
      <div v-show="currentTab === 'monitor'" class="tab-pane monitor-pane">
        <AutoBrowseBar ref="browseBarRef" :active="currentTab === 'monitor' && !!snap" :chrome="56 + tabsH" :default-enabled="uiCfg.auto_browse && uiCfg.auto_browse.enabled" />
        <!-- 左侧滚轮导航（iOS wheel picker）：极小、透明、贴屏幕最左侧；分区名排成 3D 圆柱，中间行选中高亮，上下弯向圆柱背面渐隐 -->
        <nav v-if="snap" class="wheel" aria-label="监控分区导航">
          <div class="wheel-mask">
            <div class="wheel-inner" :style="{ transform: 'rotateX(' + wheelAngle + 'deg)' }">
              <button v-for="(s, i) in secDefs" :key="s.id"
                      :class="['wheel-item', { on: secActive === s.id }]"
                      :style="{ transform: 'rotateX(' + (-(i * WHEEL_STEP)) + 'deg) translateZ(' + WHEEL_R + 'px)' }"
                      @click="scrollToSec(s.id)">{{ s.short }}</button>
            </div>
          </div>
        </nav>
        <!-- 首次加载骨架 -->
        <template v-if="!snap">
        <div class="skeleton" style="height: 120px; margin-bottom: 16px"></div>
        <div class="skeleton" style="height: 200px; margin-bottom: 16px"></div>
        <div class="skeleton" style="height: 300px"></div>
        </template>

        <template v-else>
        <!-- ============ 实时总览区 ============ -->
        <section id="sec-overview">
          <div class="section-title">实时总览</div>
          <div class="gauge-row">
            <BarCard
              title="Token 生成速度"
              :hint="speedNote"
              :value="engineOnline ? eng.gen_speed_tps : null"
              unit="tok/s"
              :spark="sparkGen"
              :sub="speedSub"
              :foot="genFoot"
            />
            <BarCard
              title="预填充速度"
              :hint="speedNote"
              :value="promptVal"
              unit="tok/s"
              :progress="prefillProgress"
              :spark="sparkPrompt"
              :sub="promptSub"
              :foot="promptFoot"
            />
            <BarCard
              :title="ctxKind === 'kv' ? 'KV 池 · 可用余量' : '上下文占用'"
              :value="ctxKind === 'kv' ? kvAvailVal : ctxUsedVal"
              :level="ctxLevel"
              :bar-max="ctxTotal"
              :spark="ctxKind === 'kv' ? sparkKvAvail : sparkCtx"
              :sub="ctxBarSub"
              :badge="ctxBadge"
              :segments="ctxSegments"
              :fmt="fmtCtxNum"
              :fmt-compact="fmtTokens"
            />
            <ModelInfoCard :model="model" />
          </div>
        </section>

        <!-- ============ GPU 区 ============ -->
        <section id="sec-gpu">
          <div class="section-title">GPU（按卡聚合）</div>
          <div v-if="sshOk" class="gpu-grid" :class="{ single: gpus.length <= 1 }">
            <GpuPanel v-for="g in gpus" :key="g.index" :gpu="g" :alerts="alerts" :host-id="id" />
          </div>
          <div v-else class="glass placeholder"><span class="icon">▣</span>数据不可用（SSH 断开）</div>
        </section>

        <!-- ============ 系统区（紧接 GPU：卡片/显存/温度 与 CPU/内存/磁盘 是同一轮
             "这台机器现在怎么样"的体检，中间插一段任务区要把两组数来回滚动对齐）============ -->
        <section id="sec-sys">
          <div class="section-title">系统资源</div>
          <template v-if="sshOk">
            <div class="sys-grid">
              <CpuPanel :cpu="cpu" :alerts="alerts" :host-id="id" />
              <MemPanel :mem="mem" :top="hostTop" :alerts="alerts" :host-id="id" />
            </div>
            <div class="sys-grid">
              <DiskPanel :disk="disk" :alerts="alerts" />
              <NetPanel :net="net" />
            </div>
          </template>
          <div v-else class="glass placeholder"><span class="icon">▣</span>数据不可用（SSH 断开）</div>
        </section>

        <!-- ============ 趋势区 ============ -->
        <section id="sec-trend">
          <div class="section-title">
            历史趋势
          </div>
          <!-- 时间带：样式/行为与功耗页统一；sticky 只在本 section 内生效——
               只管下方图表，滚过趋势区就交还，不去管上方实时卡（用户原话） -->
          <div class="time-bar">
            <span class="tb-label">时间范围</span>
            <span class="win-switch mono">
              <button v-for="w in windows" :key="w.s" :class="{ on: winS === w.s && !anchor && !isCustom }" @click="pickWindow(w.s)">{{ w.label }}</button>
              <button :class="{ on: anchor === 'today' }" @click="pickAnchor('today')">今日</button>
              <button :class="{ on: anchor === 'week' }" @click="pickAnchor('week')">本周</button>
              <button :class="{ on: anchor === 'month' }" @click="pickAnchor('month')">本月</button>
              <button :class="{ on: isCustom }" @click="toggleCustom">自定义</button>
            </span>
            <el-date-picker
              v-if="isCustom"
              v-model="customRange"
              type="datetimerange"
              size="small"
              class="trend-range"
              range-separator="~"
              start-placeholder="开始时间"
              end-placeholder="结束时间"
              value-format="x"
              :shortcuts="rangeShortcuts"
              :disabled-date="disabledDate"
            />
            <span class="dim mono tb-range">{{ trendRangeText }}</span>
          </div>
          <div class="trend-grid">
            <div class="trend-group">{{ engineDisplay }}</div>
            <TrendChart title="Token 生成速度" unit="tok/s" :series="chartGen" :span="isCustom ? customSpan : liveSpan" :x-min="xMin" :x-max="xMax" :height="170" />
            <TrendChart title="预填充速度" unit="tok/s" :series="chartPrompt" :span="isCustom ? customSpan : liveSpan" :x-min="xMin" :x-max="xMax" :height="170" />
            <TrendChart :title="ctxKind === 'kv' ? 'KV 池占用' : '上下文占用'" :unit="ctxKind === 'kv' ? '%' : 'tokens'" :series="chartCtx" :span="isCustom ? customSpan : liveSpan" :x-min="xMin" :x-max="xMax" :y-max="ctxKind === 'kv' ? 100 : (ctxTotal || null)" :height="170" />
            <TrendChart v-if="hasCacheHit" title="缓存命中率" unit="%" :series="chartCacheHit" :span="isCustom ? customSpan : liveSpan" :x-min="xMin" :x-max="xMax" :y-max="100" :height="170" />
            <div class="trend-group">GPU</div>
            <TrendChart title="GPU 利用率" unit="%" :series="chartGpuUtil" :span="isCustom ? customSpan : liveSpan" :x-min="xMin" :x-max="xMax" :height="170" :y-max="100" />
            <TrendChart title="GPU 显存" unit="MB" :series="chartGpuMem" :span="isCustom ? customSpan : liveSpan" :x-min="xMin" :x-max="xMax" :height="170" />
            <TrendChart title="GPU 温度" unit="°C" :series="chartGpuTemp" :span="isCustom ? customSpan : liveSpan" :x-min="xMin" :x-max="xMax" :height="170" />
            <TrendChart title="GPU 功耗" unit="W" :series="chartGpuPower" :span="isCustom ? customSpan : liveSpan" :x-min="xMin" :x-max="xMax" :height="170" />
            <div class="trend-group">系统</div>
            <TrendChart title="CPU" unit="%" :series="chartCpu" :span="isCustom ? customSpan : liveSpan" :x-min="xMin" :x-max="xMax" :height="170" :y-max="100" />
            <TrendChart v-if="hasCpuTemp" title="CPU 温度" unit="°C" :series="chartTemp" :span="isCustom ? customSpan : liveSpan" :x-min="xMin" :x-max="xMax" :height="170" />
            <TrendChart title="内存" unit="MB" :series="chartMem" :span="isCustom ? customSpan : liveSpan" :x-min="xMin" :x-max="xMax" :height="170" />
            <TrendChart v-if="bwSupported" title="内存带宽" unit="GB/s" :series="chartBW" :span="isCustom ? customSpan : liveSpan" :x-min="xMin" :x-max="xMax" :height="170" />
            <TrendChart title="网络" unit="MB/s" :series="chartNet" :span="isCustom ? customSpan : liveSpan" :x-min="xMin" :x-max="xMax" :height="170" />
            <TrendChart title="负载均值" unit="load" :series="chartLoad" :span="isCustom ? customSpan : liveSpan" :x-min="xMin" :x-max="xMax" :height="170" />
          </div>
        </section>

        <!-- ============ 效率统计区（P1-2：token 产出 + 耗电 + tokens/瓦；时间范围与历史趋势共用） ============ -->
        <section id="sec-eff">
          <div class="section-title">效率统计</div>
          <EfficiencyCard :host-id="props.id" :sel="timeSel" />
        </section>
        </template>
      </div>

      <!-- ============ 服务 Tab（LlamaCtl 能力，独立组件） ============ -->
      <ServiceTab
        v-show="currentTab === 'service'"
        :host-id="props.id"
        :active="currentTab === 'service'"
        :host-label="hostName"
        :engine="snap?.engine || {}"
        :identity="procIdentity"
        :process="process"
      />

      <!-- ============ 终端 Tab（xterm.js + WebSocket 交互 shell + 文件管理） ============ -->
      <TerminalTab
        v-show="currentTab === 'terminal'"
        :host-id="props.id"
        :active="currentTab === 'terminal'"
        :host-label="hostName"
        :max-sessions="uiCfg.terminal_max_sessions || 20"
      />

      <!-- ============ 文件 Tab（SFTP 文件管理：浏览 / 上传 / 下载 / 打包 / 属性 / 权限） ============ -->
      <div v-show="currentTab === 'files'" class="files-body">
        <FilePanel ref="fpPanelRef" :db-id="filesDbId" :active="currentTab === 'files'" :wide="true" />
      </div>

      <!-- ============ 模型 Tab（P0-2：纯查看清单 + 适配预估；点名称/路径跳文件页定位） ============ -->
      <ModelTab
        v-show="currentTab === 'model'"
        :host-id="props.id"
        :active="currentTab === 'model'"
        :host-label="hostName"
        :engine-display="engineDisplay"
        :inventory="caps.length ? hasCap('model_inventory') : true"
        :current-model="modelName"
        @reveal="modelReveal"
      />

      <!-- ============ Playground Tab（P1-1：聊天 + 性能指标） ============ -->
      <PlaygroundTab
        v-show="currentTab === 'playground'"
        :host-id="props.id"
        :active="currentTab === 'playground'"
        :host-label="hostName"
      />

      <!-- ============ 网关 Tab（该主机在统一网关里的状态 + 流量切片） ============ -->
      <GatewayTab
        v-show="currentTab === 'gateway'"
        :host-id="props.id"
        :active="currentTab === 'gateway'"
        :host-label="hostName"
        :snap="snap"
      />

      <!-- ============ 功耗 Tab（空闲策略 / 实时功耗 / WOL / 夜间报告） ============ -->
      <PowerTab
        v-show="currentTab === 'power'"
        :host-id="props.id"
        :active="currentTab === 'power'"
        :host-label="hostName"
      />
    </main>

    <div v-if="mode === 'paused' && currentTab === 'monitor'" class="paused-watermark"><span>已暂停</span></div>
  </div>
</template>

<script setup>
import { ref, computed, watch, nextTick, onMounted, onBeforeUnmount } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { api } from '../api'
import { prefGet, prefSet, loadPrefs } from '../prefs'
const LAST_TAB_KEY = 'llamalens.lastTab'
import { useHostStream } from '../stream'
import { totalSpeed as globalSpeed } from '../speed'
import { fmtNum, fmtClock, fmtTokens, fmtDuration, alertLevel, anchorStartMs, cacheHitTag, sparkBucket } from '../utils'
import { chartTheme } from '../theme'
import { useEngineCaps } from '../composables/useEngineCaps'
import TopBar from '../components/TopBar.vue'
import BarCard from '../components/BarCard.vue'
import GpuPanel from '../components/GpuPanel.vue'
import CpuPanel from '../components/CpuPanel.vue'
import MemPanel from '../components/MemPanel.vue'
import DiskPanel from '../components/DiskPanel.vue'
import NetPanel from '../components/NetPanel.vue'
import ModelInfoCard from '../components/ModelInfoCard.vue'
import TrendChart from '../components/TrendChart.vue'
import ServiceTab from '../components/ServiceTab.vue'
import TerminalTab from '../components/TerminalTab.vue'
import FilePanel from '../components/FilePanel.vue'
import ModelTab from '../components/ModelTab.vue'
import PlaygroundTab from '../components/PlaygroundTab.vue'
import GatewayTab from '../components/GatewayTab.vue'
import PowerTab from '../components/PowerTab.vue'
import EfficiencyCard from '../components/EfficiencyCard.vue'
import AutoBrowseBar from '../components/AutoBrowseBar.vue'
import { useAuthStore } from '../stores/auth'

const props = defineProps({ id: { type: String, required: true } })

const { snapshot, connected, degraded, mode, setMode } = useHostStream(props.id)
const snap = computed(() => snapshot.value)

// ---------------- 平级 Tab：监控 / 服务 ----------------
const route = useRoute()
const router = useRouter()
const TAB_DEFS = [
  { key: 'monitor', label: '监控' },
  { key: 'service', label: '服务' },
  { key: 'terminal', label: '终端' },
  { key: 'files', label: '文件' },
  { key: 'model', label: '模型' },
  { key: 'playground', label: '对话' },
  { key: 'gateway', label: '网关' },
  { key: 'power', label: '功耗' },
]
// 管理员独有页签（r4-G6）：终端后端 WS 只放 admin（权限页文案同款承诺）；
// 功耗接口组对普通用户整体 403——入口不隐藏就是"点开的坏页面"。
const ADMIN_ONLY_TABS = new Set(['terminal', 'power'])
const auth = useAuthStore()
// UI 功能开关（config.yaml ui 段）：TAB 显隐 + 自动浏览默认开关
const uiCfg = ref({ tabs: { monitor: true, service: true, terminal: true, files: true, model: true, playground: true, gateway: true, power: true }, auto_browse: { enabled: false } })
async function loadUiCfg() {
  try { uiCfg.value = await api.uiConfig() } catch (e) { /* 保持默认全显 */ }
}
// 文件 Tab：SFTP 接口按 ctl 的 db_id 走（与 TerminalTab 里同一解析方式），路由 id 是 mid
const filesDbId = ref(null)
const fpPanelRef = ref(null)
// 模型页→文件页联动：切到文件 Tab，等路由落地、FilePanel 因 active 变化的自重定位先跑完，
// 再 reveal——顺序反了 flatJump 会被那次自重扫清空（2026-11-23 e2e 实测：面包屑对了但目标行没选中）。
// HF 目录直进目录，权重/gguf 进所在目录并选中滚动（flatJump 机制）。
async function modelReveal({ path, isDir }) {
  if (currentTab.value !== 'files') {
    switchTab('files')
    await router.replace({ query: { tab: 'files' } })   // switchTab 已发起，这里等它真正生效（同参幂等）
  }
  await nextTick()
  fpPanelRef.value?.reveal(path, isDir)
}
async function resolveFilesDbId() {
  try {
    const hosts = await api.hosts()
    const h = hosts.find((x) => x.id === props.id)
    filesDbId.value = h?.db_id || null
  } catch { filesDbId.value = null }
}
const visibleTabs = computed(() => TAB_DEFS.filter((t) => uiCfg.value.tabs && uiCfg.value.tabs[t.key] !== false
  && (auth.isAdmin || !ADMIN_ONLY_TABS.has(t.key))))
const tab = computed(() => {
  // URL 直链也要过可见性：普通用户 ?tab=terminal 回落监控，不渲染必拒的入口
  const t = route.query.tab
  if (visibleTabs.value.some((x) => x.key === t)) return t
  return 'monitor'
})
// 当前 Tab：路由指定的 Tab 被配置隐藏时，回退到第一个可见 Tab
const currentTab = computed(() =>
  visibleTabs.value.some((t) => t.key === tab.value)
    ? tab.value
    : (visibleTabs.value[0] ? visibleTabs.value[0].key : 'monitor'))
function switchTab(t) {
  if (t === tab.value) return
  prefSet(LAST_TAB_KEY, t)   // 手动点监控也是用户意愿：不写就会让上一次的非 monitor 记忆复活（2026-11-23 用户：点监控再切主机又变终端）
  router.replace({ query: t === 'monitor' ? {} : { tab: t } })
}
// 记住最后用的 Tab（只写 URL 显式指定的：手动切、深链、切主机带 tab 都算；
// 配置回退出来的 monitor 不是用户意愿，不写）。下次进任何主机无 ?tab= 时落回它。
watch(tab, (t) => { if (typeof route.query.tab === 'string' && route.query.tab) prefSet(LAST_TAB_KEY, t) }, { immediate: true })

// 无 ?tab= 进入时应用记忆 Tab（prefs 可能晚到：visibleTabs 与 loadPrefs 两个触发口，各自幂等）
let lastTabApplied = false
function tryApplyLastTab() {
  if (lastTabApplied) return
  if (route.query.tab) { lastTabApplied = true; return }
  if (!visibleTabs.value.length) return
  const last = prefGet(LAST_TAB_KEY, '')
  if (last && last !== 'monitor' && visibleTabs.value.some((x) => x.key === last)) {
    lastTabApplied = true
    router.replace({ query: { tab: last } })
  }
}
watch(visibleTabs, tryApplyLastTab)
loadPrefs().then(tryApplyLastTab)

// ---------------- Tab 滚动位置记忆（2026-11-10 用户：切走再切回又在首页，趋势又要翻很久）----
// 根因：监控 Tab 用 v-show 留在 DOM，但 display:none 让文档高度塌缩，浏览器顺手把 scrollY 夹回 0，
// 切回来就“回到顶部”。所以离开前先把 y 存下来，回来在 DOM 复原后写回去。
// 存 sessionStorage 而不是内存：切主机、甚至刷新后都还认得每个 Tab 上次看到哪。
const scrollKey = (t) => `llmlens.scroll.${props.id}.${t}`
const ssGet = (k) => { try { return sessionStorage.getItem(k) } catch { return null } }
const ssSet = (k, v) => { try { sessionStorage.setItem(k, v) } catch { /* 无痕等存不进就算了，不该为它弹窗 */ } }

watch(currentTab, (to, from) => {
  if (!to || to === from) return
  if (from) ssSet(scrollKey(from), String(Math.round(window.scrollY)))
  // 目标 Tab 的内容可能比这一帧矮（图表/文件列表还没撑开），下一帧再补一次，
  // 否则会被浏览器夹到短内容的底端，位置照样丢。
  nextTick(() => restoreScroll(to))
  requestAnimationFrame(() => restoreScroll(to))
})

function restoreScroll(to) {
  const raw = ssGet(scrollKey(to))
  if (!raw) return
  const y = parseInt(raw, 10)
  if (!Number.isFinite(y) || y <= 0) return
  if (Math.abs(window.scrollY - y) > 2) window.scrollTo({ top: y, behavior: 'auto' })
}

// ---------------- 自动浏览条 sticky 定位（顶栏 56px + tabs 实测高度） ----------------
const tabsRef = ref(null)
const tabsH = ref(28)  // 实测值兜底，挂载后由 offsetHeight 覆盖
function measureTabs() {
  if (tabsRef.value) tabsH.value = tabsRef.value.offsetHeight
}

// ---------------- 监控左侧分区导航（滚动定位，若隐若现） ----------------
const browseBarRef = ref(null)
const secDefs = [
  { id: 'sec-overview', label: '实时总览', short: '总览' },
  { id: 'sec-gpu', label: 'GPU（按卡聚合）', short: 'GPU' },
  { id: 'sec-sys', label: '系统资源', short: '系统' },
  { id: 'sec-trend', label: '历史趋势', short: '趋势' },
  { id: 'sec-eff', label: '效率统计', short: '效率' },
]
const secActive = ref('sec-overview')
const activeIndex = computed(() => secDefs.findIndex((s) => s.id === secActive.value))
// 滚轮（iOS wheel picker）：每分区 30°，圆柱半径 40px；当前分区转到正面中心
const WHEEL_STEP = 30
const WHEEL_R = 34
const wheelAngle = computed(() => activeIndex.value * WHEEL_STEP)
let secRaf = 0
// 顶部固定区高度：终端主题有 38px 窗口标题栏（--chrome-top），其余主题 0
function chromeTop() {
  return parseInt(getComputedStyle(document.documentElement).getPropertyValue('--chrome-top'), 10) || 0
}
function updateSecActive() {
  secRaf = 0
  if (currentTab.value !== 'monitor') return
  const threshold = chromeTop() + 56 + tabsH.value + 40
  let current = secDefs[0].id
  for (const s of secDefs) {
    const el = document.getElementById(s.id)
    if (el && el.getBoundingClientRect().top <= threshold) current = s.id
  }
  if (window.innerHeight + window.scrollY >= document.body.scrollHeight - 4) current = secDefs[secDefs.length - 1].id
  secActive.value = current
}
function onSecScroll() {
  if (!secRaf) secRaf = requestAnimationFrame(updateSecActive)
}
function scrollToSec(id) {
  const el = document.getElementById(id)
  if (!el) return
  browseBarRef.value?.pause() // 导航跳转视为用户操作：暂停自动浏览 5 秒，避免平滑滚动被自动滚动顶掉
  const top = el.getBoundingClientRect().top + window.scrollY - (chromeTop() + 56 + tabsH.value + 14)
  window.scrollTo({ top: Math.max(0, top), behavior: 'smooth' })
}

// ---------------- 基础字段 ----------------
const hostName = computed(() => (snap.value ? snap.value.host.name : props.id))
const hm = computed(() => (snap.value ? snap.value.host_metrics : {}))
const alerts = computed(() => (snap.value ? snap.value.alerts : []))
const events = computed(() => (snap.value ? snap.value.events : []))

const engineOnline = computed(() => !!(snap.value && snap.value.engine && snap.value.engine.online))
const sshOk = computed(() => !!(snap.value && snap.value.host_metrics.reachable))

// 引擎能力与语义（P3）：区块显隐与文案一律来自快照的 capabilities / display / kind，
// 前端不再比较引擎名；能力缺失 → 区块隐藏，不硬造数据。
const { eng, caps, hasCap, engineDisplay, ctxKind, processMatch, processMatchKind } =
  useEngineCaps(snap)

// 当前主机生成速度同步到全局：浏览器标签页标题（App.vue）与 Terminal 窗口标题栏
// （TerminalFrame.vue）据此展示，使详情页也能看到速度（BrandBar 只覆盖门户页）。
// snap 未就绪时为 null，不写入，避免切换视图瞬间标题闪回 0。
const hostSpeed = computed(() => (snap.value ? (eng.value.gen_speed_tps || 0) : null))
watch(hostSpeed, (v) => { if (v !== null) globalSpeed.value = v }, { immediate: true })
const model = computed(() => eng.value.model || {})
const modelName = computed(() => (model.value.name || model.value.path || '').split('/').pop())
const modelTitle = computed(() => model.value.name || model.value.path || '')
const offlineNote = computed(() =>
  snap.value && !engineOnline.value ? `数据截至 ${fmtClock(snap.value.ts)}` : ''
)

// ---------------- AI 核心 ----------------
const ctx = computed(() => eng.value.ctx || (eng.value.log && eng.value.log.context) || {})
const flags = computed(() => (hm.value.process && hm.value.process.flags) || {})

const ctxUsedVal = computed(() => {
  const u = ctx.value.used
  return u === null || u === undefined ? null : u
})
const ctxLevel = computed(() => alertLevel(alerts.value, 'ctx'))
const ctxBarSub = computed(() => {
  const c = ctx.value
  if (c.used === null || c.used === undefined) {
    // 「等待任务结束」只对 llama.cpp 有意义（占用从任务日志来）；其余引擎没上报就是没上报，
    // 不该统一甩一句等待任务结束。
    // 但「没上报 token 数」≠「没上报」：vLLM 只给 gpu_cache_usage_perc 这种百分比，
    // 顶栏已经退回百分比了，这里也不能装成什么都不知道。
    if (c.pct !== null && c.pct !== undefined) {
      return `占用 ${c.pct.toFixed(1)}%（该引擎只报百分比，不报 token 数）`
    }
    return eng.value.online ? '该引擎未上报占用' : '引擎离线'
  }
  if (c.kind === 'kv') {
    // KV 池语义（仿 free -h）：主数=可用余量；副行说清驻留性质、命中率与准入失败累计。
    // 空闲（running=0）时可断言驻留全是可回收缓存；运行中引擎不暴露活跃/缓存拆分，
    // 只说「含活跃」不造数。
    const parts = []
    const running = (eng.value.queue || {}).running
    if (running === 0) parts.push(`缓存 ${fmtTokens(c.used)} 可回收`)
    else parts.push(`驻留 ${fmtTokens(c.used)}（含活跃）`)
    const hit = eng.value.cache_hit_rate
    if (hit !== null && hit !== undefined) {
      const tag = cacheHitTag(eng.value.cache_hit_source)
      parts.push(`命中 ${(hit * 100).toFixed(1)}%${tag ? `（${tag}）` : ''}`)
    }
    const ex = c.exhausted_total
    parts.push(`准入失败 ${ex === null || ex === undefined ? '—' : ex}`)
    return parts.join(' · ')
  }
  if (c.pct === null || c.pct === undefined) return ''
  const parts = [`${c.pct.toFixed(1)}%`]
  if (c.remaining !== null && c.remaining !== undefined) parts.push(`剩 ${fmtTokens(c.remaining)}`)
  return parts.join(' · ')
})
// KV 池（kind=kv）：主数=可用（容量−驻留）；条为分段堆叠（驻留+可用），仿 MemPanel。
// 可用是下限：驻留里的缓存 LRU 随时可再腾出，硬约束看「准入失败」计数与排队告警。
const kvAvailVal = computed(() => {
  const c = ctx.value
  if (c.total === null || c.total === undefined || c.used === null || c.used === undefined) return null
  return Math.max(0, c.total - c.used)
})
const ctxSegments = computed(() => {
  if (ctxKind !== 'kv') return null
  const c = ctx.value
  if (c.total === null || c.total === undefined || c.used === null || c.used === undefined) return null
  const total = c.total
  const used = Math.min(c.used, total)
  const cacheAll = (eng.value.queue || {}).running === 0
  return [
    { pct: (used / total) * 100, cls: cacheAll ? 'cache' : 'used',
      title: `驻留 ${fmtNum(used, 0)} tokens${cacheAll ? '（全为缓存，可回收）' : '（含活跃请求 + 缓存）'}` },
    { pct: Math.max(0, ((total - used) / total) * 100), cls: 'free',
      title: `可用 ${fmtNum(total - used, 0)} tokens（缓存可再腾让）` }
  ]
})
// 可用余量的 60s spark：ctx_used 序列按容量取反
const sparkKvAvail = computed(() => {
  const t = ctxTotal.value
  if (t !== null && t !== undefined) return mapTail('ctx_used', (v) => Math.max(0, t - v))
  // vLLM 无 tokens 容量：可用余量 = 100 − kv_pct
  return mapTail('kv_pct', (v) => Math.max(0, 100 - v))
})
const fmtCtxNum = (v) => fmtNum(v, 0)
const ctxBadge = computed(() => (ctx.value.truncated ? '已截断' : ''))
// 原始值依赖：避免 chartCtx 随每秒 WS 快照（ctx 新对象）重算
const ctxTotal = computed(() => {
  const t = ctx.value.total
  return t === null || t === undefined ? null : t
})

const speedSub = computed(() => {
  const src = snap.value && eng.value.speed_source ? `来源 ${eng.value.speed_source}` : ''
  return [src, offlineNote.value].filter(Boolean).join(' · ')
})
const genFoot = computed(() => {
  const st = eng.value.log && eng.value.log.state
  if (st && st.tg_tps !== null && st.tg_tps !== undefined) return `任务均速 ${st.tg_tps.toFixed(1)}`
  return ''
})
// 预填充速度：预填充中显示实时速度，停止后归 0（最近一次预填充信息保留在 sub/foot）
const lastPrefill = computed(() => {
  const log = eng.value.log
  return (log && log.last_prefill) || null
})
const promptVal = computed(() => {
  if (!engineOnline.value) return null
  // 无任务日志能力的引擎：直接取引擎上报的预填充速度
  if (!hasCap('task_log')) {
    const v = eng.value.prompt_speed_tps
    return v === null || v === undefined ? 0 : v
  }
  const st = eng.value.log && eng.value.log.state
  if (st && st.phase === 'prompt_processing') {
    const v = snap.value && eng.value ? eng.value.prompt_speed_tps : null
    return v === null || v === undefined ? null : v
  }
  return 0
})
const promptSub = computed(() => {
  if (!hasCap('task_log')) return speedSub.value
  const st = eng.value.log && eng.value.log.state
  if (engineOnline.value && st && st.phase === 'prompt_processing') return speedSub.value
  const lp = lastPrefill.value
  if (lp && lp.ts) return `上次 ${fmtClock(lp.ts)}`
  return speedSub.value
})
const prefillEta = computed(() => {
  const st = eng.value.log && eng.value.log.state
  if (!st || st.phase !== 'prompt_processing') return null
  const p = st.prompt_progress
  const total = st.prompt_total_tokens
  const speed = st.prompt_speed_tps
  if (p === null || p === undefined || !total || !speed || speed <= 0) return null
  return Math.max(0, (1 - p) * total / speed)
})
const prefillProgress = computed(() => {
  const st = eng.value.log && eng.value.log.state
  if (!st || st.phase !== 'prompt_processing') return null
  const p = st.prompt_progress
  return p === null || p === undefined ? null : p
})
const promptFoot = computed(() => {
  if (!hasCap('task_log')) return ''
  const st = eng.value.log && eng.value.log.state
  if (st && st.phase === 'prompt_processing') {
    const parts = []
    if (st.prompt_progress !== null && st.prompt_progress !== undefined) {
      parts.push(`进度 ${(st.prompt_progress * 100).toFixed(0)}%`)
    }
    if (prefillEta.value !== null) parts.push(`预计剩余 ${fmtDuration(prefillEta.value)}`)
    return parts.join(' · ')
  }
  const lp = lastPrefill.value
  if (lp) {
    const parts = []
    if (lp.n_tokens) parts.push(`${fmtTokens(lp.n_tokens)} tokens`)
    if (lp.progress !== null && lp.progress !== undefined) parts.push(`进度 ${(lp.progress * 100).toFixed(0)}%`)
    return parts.join(' · ')
  }
  return ''
})

// ---------------- 系统数据 ----------------
const gpus = computed(() => hm.value.gpus || [])
const cpu = computed(() => hm.value.cpu || {})
const mem = computed(() => hm.value.mem || {})
const hostTop = computed(() => hm.value.top || {})
const disk = computed(() => hm.value.disk || {})
const net = computed(() => hm.value.net || {})
const process = computed(() => hm.value.process || {})
// 进程身份来源（后端按引擎端口在 OS 侧反查）：pid/comm/unit/怎么找到的
const procIdentity = computed(() => hm.value.process_identity || {})

const topStats = computed(() => {
  const s = snap.value
  if (!s) return null
  const en = s.engine || {}
  const hm = s.host_metrics || {}
  const log = en.log || {}
  const ctx = en.ctx || log.context || {}
  const mem = hm.mem || {}
  const cpu = hm.cpu || {}
  return {
    online: !!en.online,
    gen: en.gen_speed_tps,
    prompt: en.prompt_speed_tps,
    speedSource: en.speed_source || '',
    display: en.display || '',
    // 引擎类型徽章（decode 左边）：auto 主机带探测证据，手动指定的没有这几个键
    typeAuto: !!en.type_auto,
    detectedType: en.detected_type === undefined ? null : en.detected_type,
    detectEvidence: en.detect_evidence || '',
    caps: en.capabilities || [],
    ctxUsed: ctx.used,
    ctxRemain: ctx.remaining,
    ctxTotal: ctx.total,
    ctxPct: ctx.pct,
    ctxKind: ctx.kind || '',
    gpus: (hm.gpus || []).map((g) => ({
      idx: g.index,
      util: g.util_pct,
      temp: g.temp_c,
      power: g.power_w,
      memUsed: g.mem_used_mb,
      memTotal: g.mem_total_mb
    })),
    memUsed: mem.used_mb,
    memTotal: mem.total_mb,
    cpu: cpu.usage_pct,
    alerts: s.alerts || []
  }
})


// ---------------- 总览 60s spark ----------------
function mapTail(name, fn) {
  const s = history.value && history.value.series ? history.value.series[name] : null
  if (!s || !s.ts.length) return []
  const now = s.ts[s.ts.length - 1]
  const pts = []
  for (let i = 0; i < s.ts.length; i++) {
    if (now - s.ts[i] > 60) continue
    const v = s.values[i]
    pts.push([s.ts[i], v === null || v === undefined ? null : fn(v)])
  }
  return sparkBucket(pts, 2)
}

const sparkCtx = computed(() => mapTail('ctx_used', (v) => v))

// ---------------- 趋势图 ----------------
const windows = [
  { s: 300, label: '5m' },
  { s: 900, label: '15m' },
  { s: 3600, label: '1h' },
  { s: 14400, label: '4h' },
  { s: 86400, label: '24h' },
  { s: 604800, label: '7d' },
  { s: 7776000, label: '90d' }
]
const winS = ref(300)
const anchor = ref(null)      // 'today' | 'week' | 'month'（锚点实时窗口：起点固定、终点=现在）
const customRange = ref(null) // [startMs, endMs]（静态自定义范围）
const history = ref(null)
let histTimer = null

const isCustom = computed(() => customRange.value != null)
// 时间选择描述符（趋势 + 效率统计共用）：window / anchor / custom
const timeSel = computed(() => {
  if (isCustom.value) {
    return { type: 'custom', start: Math.floor(customRange.value[0] / 1000), end: Math.floor(customRange.value[1] / 1000) }
  }
  if (anchor.value) return { type: 'anchor', a: anchor.value }
  return { type: 'window', s: winS.value }
})
// 实时窗口长度（秒），每次轮询更新；供 x 轴范围与刻度格式使用
const liveSpan = ref(300)
const xMin = computed(() => (isCustom.value ? customRange.value[0] : null))
const xMax = computed(() => (isCustom.value ? customRange.value[1] : null))
const customSpan = computed(() => (isCustom.value ? (customRange.value[1] - customRange.value[0]) / 1000 : null))

function pickWindow(s) {
  anchor.value = null
  customRange.value = null
  winS.value = s
}

function pickAnchor(a) {
  customRange.value = null
  anchor.value = (anchor.value === a) ? null : a  // 再点同一锚点退回窗口模式
}

function toggleCustom() {
  if (isCustom.value) {
    customRange.value = null  // 退回之前的选择（窗口/锚点）
    return
  }
  anchor.value = null
  customRange.value = [Date.now() - 3600 * 1000, Date.now()]  // 默认最近 1 小时
}

// 当前时间范围 [startSec, endSec]（实时窗口终点=现在，调用时计算，避免 computed 缓存导致 end 过期）
function currentRangeSec() {
  const nowS = Math.floor(Date.now() / 1000)
  if (isCustom.value) return [Math.floor(customRange.value[0] / 1000), Math.floor(customRange.value[1] / 1000)]
  if (anchor.value) return [Math.floor(anchorStartMs(anchor.value) / 1000), nowS]
  return [nowS - winS.value, nowS]
}

// 历史保留期：原始 7 天 / 1 分钟聚合 90 天 → 选择器最多允许 90 天，且不允许未来
function disabledDate(d) {
  return d.getTime() < Date.now() - 90 * 86400 * 1000 || d.getTime() > Date.now()
}

// 自定义面板内的快捷区间（Grafana 式 quick ranges 收进日历面板左侧，chip 行不必再堆）
const rangeShortcuts = [
  { text: '最近 1 小时', value: () => { const e = new Date(); return [new Date(e.getTime() - 3600e3), e] } },
  { text: '最近 6 小时', value: () => { const e = new Date(); return [new Date(e.getTime() - 6 * 3600e3), e] } },
  { text: '今日', value: () => { const s = new Date(); s.setHours(0, 0, 0, 0); return [s, new Date()] } },
  { text: '昨日', value: () => { const e = new Date(); e.setHours(0, 0, 0, 0); return [new Date(e.getTime() - 86400e3), e] } },
  { text: '最近 7 天', value: () => { const e = new Date(); return [new Date(e.getTime() - 7 * 86400e3), e] } },
  { text: '最近 30 天', value: () => { const e = new Date(); return [new Date(e.getTime() - 30 * 86400e3), e] } },
]

// 时间带右侧回显：具体起止 + 跨度（轮询刷新 history 时跟着走）
function fmtRangeSec(ts) {
  const d = new Date(ts * 1000)
  const p = (n) => String(n).padStart(2, '0')
  return `${p(d.getMonth() + 1)}-${p(d.getDate())} ${p(d.getHours())}:${p(d.getMinutes())}`
}
const trendRangeText = computed(() => {
  history.value // 轮询更新 → 实时窗口回显跟着现在走
  const [s, e] = currentRangeSec()
  const span = e - s
  const dTxt = span >= 86400 ? ` · ${(span / 86400).toFixed(span >= 864000 ? 0 : 1)}d`
    : span >= 3600 ? ` · ${(span / 3600).toFixed(1)}h` : ` · ${Math.round(span / 60)}m`
  return `${fmtRangeSec(s)} ~ ${fmtRangeSec(e)}${dTxt}`
})

async function loadHistory() {
  // 标签页隐藏时跳过轮询（省 CPU/带宽）；回到前台由 visibilitychange 立即补刷
  if (typeof document !== 'undefined' && document.hidden) return
  const [s, e] = currentRangeSec()
  liveSpan.value = e - s
  try {
    if (!isCustom.value && !anchor.value && winS.value <= 3600) {
      history.value = await api.history(props.id, winS.value)  // 短窗口走内存环形缓冲（不依赖历史存储）
    } else {
      history.value = await api.history(props.id, null, s, e)
    }
  } catch (err) { /* ignore */ }
}

function onVisibilityChange() {
  if (typeof document !== 'undefined' && !document.hidden) loadHistory()
}

function seriesOf(name, opts = {}) {
  const s = history.value && history.value.series ? history.value.series[name] : null
  if (!s) return null
  return { name: opts.name || name, ts: s.ts, values: s.values, color: opts.color, step: opts.step, area: opts.area, stack: opts.stack, markLine: opts.markLine, connectNulls: opts.connectNulls }
}

// 队列 gauge 仍在快照里（req_* 序列照采），但「请求队列」图已撤——单机低并发时
// 它就是一条 0 线加偶发台阶，没有信息量（2026-11-16 用户「不要这个展示」）。
const hasQueue = computed(() => !!eng.value.queue)
// 缓存命中率（十三批，接替第 4 图位）：序列口径 0–1 比值，显示 ×100 转 %。
// 来源口径：vLLM = prefix_cache 计数 ~10s 窗差分（无流量留洞不画假 0）；
// SGLang/Strata = 引擎自报 gauge 的采样均值（与状态卡「缓存命中」同一来源）。
const hasCacheHit = computed(() => hasCap('cache_hit'))
const chartCacheHit = computed(() => {
  const s = seriesOf('cache_hit')
  if (!s) return []
  return [{ ...s, name: '命中率', color: chartTheme().cyan, area: true,
            values: s.values.map((v) => (v == null ? null : Math.round(v * 1000) / 10)) }]
})
// 聚合吞吐口径：vLLM 类批量引擎的速度是全并发之和，与 llama.cpp 单流数值不可直接比
const speedNote = computed(() => hasQueue.value
  ? '口径：所有并发请求的 token 之和（批量吞吐），非单请求速度；当前并发见状态卡'
  : '')

const chartGen = computed(() => {
  const s = seriesOf('gen_speed', { name: 'gen', color: chartTheme().cyan, area: true })
  return s ? [s] : []
})
const chartPrompt = computed(() => {
  const s = seriesOf('prompt_speed', { name: 'prompt', color: chartTheme().green, area: true })
  return s ? [s] : []
})
const chartGpuUtil = computed(() => {
  const colors = [chartTheme().cyan, chartTheme().green, chartTheme().amber, chartTheme().red]
  const out = []
  for (let i = 0; i < 8; i++) {
    const s = seriesOf(`gpu_util_${i}`, { name: `GPU${i}`, color: colors[i % colors.length] })
    if (s) out.push(s)
  }
  return out
})
const chartGpuMem = computed(() => {
  const colors = [chartTheme().cyan, chartTheme().green, chartTheme().amber, chartTheme().red]
  const out = []
  for (let i = 0; i < 8; i++) {
    const s = seriesOf(`gpu_mem_${i}`, { name: `GPU${i}`, color: colors[i % colors.length] })
    if (s) out.push(s)
  }
  return out
})
const chartGpuTemp = computed(() => {
  const colors = [chartTheme().cyan, chartTheme().green, chartTheme().amber, chartTheme().red]
  const out = []
  for (let i = 0; i < 8; i++) {
    const s = seriesOf(`gpu_temp_${i}`, { name: `GPU${i}`, color: colors[i % colors.length] })
    if (s) out.push(s)
  }
  return out
})
const chartGpuPower = computed(() => {
  const colors = [chartTheme().cyan, chartTheme().green, chartTheme().amber, chartTheme().red]
  const out = []
  for (let i = 0; i < 8; i++) {
    const s = seriesOf(`gpu_power_${i}`, { name: `GPU${i}`, color: colors[i % colors.length] })
    if (s) out.push(s)
  }
  return out
})
const chartCpu = computed(() => {
  const s = seriesOf('cpu', { name: 'CPU', color: chartTheme().cyan, area: true })
  return s ? [s] : []
})
// CPU 温度（coretemp package）：无传感器平台（AMD/虚机）不出图，不画假线
const hasCpuTemp = computed(() => cpu.value.temp_c != null)
const chartTemp = computed(() => {
  const s = seriesOf('cpu_temp', { name: '温度', color: chartTheme().amber, area: true })
  return s ? [s] : []
})
const chartMem = computed(() => {
  const out = []
  const u = seriesOf('mem_used', { name: '已用', color: chartTheme().cyan, area: true, stack: 'mem' })
  const c = seriesOf('mem_buff_cache', { name: 'buff/cache', color: chartTheme().green, area: true, stack: 'mem' })
  if (u) out.push(u)
  if (c) out.push(c)
  return out
})
// 内存带宽（IMC 硬件计数器直读）：后端 MiB/s → 显示 GB/s（十进制，与【内存测速】同口径）。
// 无计数器的机器（AMD 等）不渲染此图，不画假线。
const bwSupported = computed(() => !!mem.value.bw_supported)
const chartBW = computed(() => {
  const out = []
  const g = (v) => (v == null ? null : Math.round((v * 1048576) / 1e6) / 1000)
  const r = seriesOf('bw_read')
  const w = seriesOf('bw_write')
  if (r) out.push({ ...r, name: '读', color: chartTheme().cyan, values: r.values.map(g) })
  if (w) out.push({ ...w, name: '写', color: chartTheme().amber, values: w.values.map(g) })
  return out
})
const chartNet = computed(() => {
  const out = []
  const r = seriesOf('net_rx', { name: '下行', color: chartTheme().cyan })
  const t = seriesOf('net_tx', { name: '上行', color: chartTheme().green })
  if (r) out.push(r)
  if (t) out.push(t)
  return out
})
const chartLoad = computed(() => {
  const out = []
  const l1 = seriesOf('load_1', { name: '1m', color: chartTheme().cyan })
  const l5 = seriesOf('load_5', { name: '5m', color: chartTheme().green })
  const l15 = seriesOf('load_15', { name: '15m', color: chartTheme().amber })
  if (l1) out.push(l1)
  if (l5) out.push(l5)
  if (l15) out.push(l15)
  return out
})
const chartCtx = computed(() => {
  if (ctxKind === 'kv') {
    const p = seriesOf('kv_pct', { name: 'kv%', color: chartTheme().cyan, area: true })
    return p ? [p] : []
  }
  const s = seriesOf('ctx_used', { name: 'n_tokens', color: chartTheme().cyan })
  if (!s) return []
  const total = ctxTotal.value
  if (total) {
    s.markLine = {
      silent: true,
      symbol: 'none',
      lineStyle: { color: chartTheme().red, type: 'dashed', width: 1 },
      label: { color: chartTheme().red, fontSize: 10, position: 'insideEndTop',
               formatter: `n_ctx ${fmtNum(total)}` },
      data: [{ yAxis: total }]
    }
  }
  return [s]
})

// 速度卡 60s spark（取自历史序列尾部）
const sparkGen = computed(() => mapTail('gen_speed', (v) => v))
const sparkPrompt = computed(() => mapTail('prompt_speed', (v) => v))

onMounted(() => {
  loadHistory()
  loadUiCfg()
  resolveFilesDbId()
  // 自定义范围是静态历史时段不轮询；非监控子页/页面隐藏也不拉——
  // 一次 history 200KB+，人在终端页每 5s 解析一次纯属白烧 CPU（2026-11-13 性能）
  histTimer = setInterval(() => {
    if (!isCustom.value && currentTab.value === 'monitor' && !document.hidden) loadHistory()
  }, 5000)
  document.addEventListener('visibilitychange', onVisibilityChange)
  measureTabs()
  window.addEventListener('resize', measureTabs)
  window.addEventListener('scroll', onSecScroll, { passive: true })
  updateSecActive()
})

watch([winS, anchor, customRange], loadHistory)
watch(() => props.id, resolveFilesDbId)   // 顶栏切主机：文件面板的 db_id 跟着换
onBeforeUnmount(() => {
  if (histTimer) clearInterval(histTimer)
  document.removeEventListener('visibilitychange', onVisibilityChange)
  window.removeEventListener('resize', measureTabs)
  window.removeEventListener('scroll', onSecScroll)
  if (secRaf) cancelAnimationFrame(secRaf)
})
</script>

<style scoped>
/* 页面竖向 chrome 的唯一出处：顶栏 56 + Tab 条 28 + content 上内边距 10。
   TopBar 的高度、Tab 条的 sticky 偏移、终端 / 文件工作区的高度都由这三个变量推出来，
   改一处全联动（JS 里 AutoBrowseBar 的 chrome 与滚动锚点仍用同名常量，改动时同步）。 */
.detail {
  --tb-h: 56px;
  --tabs-h: 28px;
  --pad-top: 10px;
}
.content {
  padding: var(--pad-top, 10px) 24px 40px;
  display: flex;
  flex-direction: column;
  gap: 22px;
}
/* 文件 Tab：与终端 Tab 同一档高度，内部自己滚。chrome 部分走 .detail 的变量，末尾 66 是文件 Tab
   自己的工具栏 + 间距（实测工作区 top=94 + 面板头 ~40 + 间距 ~26） */
.files-body {
  height: calc(100vh - var(--chrome-top, 0px) - var(--tb-h, 56px) - var(--tabs-h, 28px) - var(--pad-top, 10px) - 66px);
  min-height: 420px;
}
/* 顶部 Tab 条：紧凑档。实测整条 48 → 28px（1920 宽下 navBottom 106 → 84），八个 Tab 单行排开
   （缩到 1024 宽仍单行，最右只到 x=430）；sticky 偏移不变，监控页滚动锚点/自动浏览不用改 */
.tabs {
  position: sticky;
  top: calc(var(--chrome-top, 0px) + var(--tb-h, 56px));
  z-index: 19;
  display: flex;
  gap: 2px;
  padding: 4px 16px 0;
  background: color-mix(in srgb, var(--bg) 85%, transparent);
  backdrop-filter: blur(12px);
}
.tabs button {
  padding: 3px 12px;
  font-size: 12px;
  font-weight: 500;
  line-height: 1.4;
  color: var(--text-dim);
  background: transparent;
  border: 1px solid transparent;
  border-bottom: none;
  border-radius: 6px 6px 0 0;
  cursor: pointer;
  transition: color .15s, background .15s;
}
.tabs button:hover { color: var(--text); }
.tabs button.on {
  color: var(--cyan);
  background: var(--card-bg);
  border-color: var(--card-border);
}
.tab-pane { display: flex; flex-direction: column; gap: 22px; }
/* 监控页左侧滚轮导航（iOS wheel picker）：极小、透明、贴屏幕最左侧；分区名排成 3D 圆柱，
   中间行选中高亮，上下弯向圆柱背面渐隐，滚动时整列像滚轮一样转动 */
.wheel {
  position: fixed;
  left: 0;
  top: 50%;
  transform: translateY(-50%);
  width: 20px;
  height: 64px;
  z-index: 16;
}
/* 可视窗口：3D 透视 + 上下渐隐（无背景，透明） */
.wheel-mask {
  position: absolute;
  inset: 0;
  overflow: hidden;
  perspective: 150px;
  -webkit-mask-image: linear-gradient(to bottom, transparent 0%, #000 30%, #000 70%, transparent 100%);
  mask-image: linear-gradient(to bottom, transparent 0%, #000 30%, #000 70%, transparent 100%);
}
/* 圆柱（随滚动旋转） */
.wheel-inner {
  position: absolute;
  inset: 0;
  transform-style: preserve-3d;
  transition: transform .45s cubic-bezier(.22, .61, .36, 1);
}
/* 单个分区行：贴在圆柱面上 rotateX(角度) translateZ(半径) */
.wheel-item {
  position: absolute;
  left: 0;
  top: 50%;
  width: 100%;
  height: 20px;
  margin-top: -10px;
  line-height: 20px;
  text-align: center;
  font-family: 'JetBrains Mono', 'Roboto Mono', Consolas, monospace;
  font-size: 7px;
  font-weight: 500;
  color: rgba(150, 215, 235, 0.55);
  background: none;
  border: none;
  cursor: pointer;
  transform-origin: 50% 50%;
  backface-visibility: hidden;
  text-shadow: 0 0 3px rgba(0, 229, 255, 0.25);
  transition: color .2s;
}
.wheel-item:hover { color: rgba(200, 248, 255, 0.9); }
.wheel-item.on {
  color: #eafcff;
  font-weight: 600;
  text-shadow: 0 0 4px rgba(0, 229, 255, 0.95), 0 0 9px rgba(0, 229, 255, 0.55);
}
.banner-danger {
  margin: 14px 24px 0;
  padding: 10px 16px;
  border-radius: 8px;
  background: rgba(255, 59, 92, 0.12);
  border: 1px solid rgba(255, 59, 92, 0.5);
  color: var(--red);
  font-weight: 600;
  text-align: center;
  animation: dangerPulse 1.2s infinite;
}

.gauge-row {
  display: grid;
  grid-template-columns: repeat(4, 1fr);
  gap: 12px;
}
/* grid item 的 auto 最小尺寸 = min-content：模型卡长路径/标签会撑爆 1fr 等分，
   把邻列挤窄。min-width:0 让列严格四等分，卡内自带 ellipsis/break-all 兜底。 */
.gauge-row > * { min-width: 0; }
.task-row {
  display: grid;
  grid-template-columns: minmax(0, 640px) minmax(0, 1fr);
  gap: 12px;
}
.task-row > * { height: 320px; }
.gpu-grid {
  display: grid;
  grid-template-columns: repeat(2, 1fr);
  gap: 12px;
}
.gpu-grid.single { grid-template-columns: 1fr; }
.sys-grid {
  display: grid;
  grid-template-columns: repeat(2, 1fr);
  gap: 12px;
  margin-bottom: 12px;
}
/* 子面板允许收缩：CPU 核心多时最小内容宽度大，不收缩会把右侧内存面板挤出视口 */
.sys-grid > * { min-width: 0; }
.sys-grid:last-child { margin-bottom: 0; }
/* 时间带：与功耗页 .time-bar 同款（两处 scoped 副本，改一处记得另一处同步）。
   sticky top 走 .detail 的 chrome 变量梯子；sticky 以本 section 为界——
   只在趋势区滚动期间悬浮贴 Tab 条下沿，出区即交还 */
.time-bar {
  position: sticky;
  top: calc(var(--chrome-top, 0px) + var(--tb-h, 56px) + var(--tabs-h, 28px));
  z-index: 15;
  display: flex; align-items: center; gap: 10px; flex-wrap: wrap;
  margin: 0 0 12px; padding: 8px 12px;
  border: 1px solid var(--card-border); border-radius: 9px;
  background: color-mix(in srgb, var(--bg) 85%, transparent);
  backdrop-filter: blur(12px);
}
.tb-label { font-size: 11px; letter-spacing: 2px; color: var(--text-faint); }
.tb-range { font-size: 11px; margin-left: auto; }
.time-bar .win-switch { margin-left: 0; }
.win-switch { display: inline-flex; gap: 4px; margin-left: auto; }
.win-switch button {
  background: transparent;
  border: 1px solid var(--card-border);
  color: var(--text-dim);
  font-size: 11px;
  padding: 2px 10px;
  border-radius: 12px;
  cursor: pointer;
}
.win-switch button.on {
  color: var(--cyan);
  border-color: rgba(0, 229, 255, 0.5);
  background: rgba(0, 229, 255, 0.08);
}
/* el-date-picker 根节点是 tooltip 触发器（fragment 渲染），父组件 scoped 属性不会落到它身上，
   直接写 .trend-range[data-v] 永远匹配不到，必须用 :deep() 从带 scoped 属性的父级穿透 */
.time-bar :deep(.el-date-editor--datetimerange) { flex: none; width: 300px; max-width: 300px; --el-date-editor-width: 300px; }
.time-bar :deep(.el-range-input) { font-size: 12px; }
.trend-grid {
  display: grid;
  grid-template-columns: repeat(2, 1fr);
  gap: 12px;
}
.trend-group {
  grid-column: 1 / -1;
  font-size: 10px;
  letter-spacing: 2px;
  color: var(--text-faint);
  padding: 0 4px;
  border-bottom: 1px solid rgba(143, 163, 200, 0.12);
}
.trend-group:first-child { margin-top: -4px; }
@media (max-width: 1500px) {
  .gpu-grid { grid-template-columns: 1fr; }
  .gauge-row { grid-template-columns: repeat(2, 1fr); }
  .task-row { grid-template-columns: 1fr; }
}
@media (max-width: 1100px) {
  .sys-grid { grid-template-columns: 1fr; }
  .trend-grid { grid-template-columns: 1fr; }
}
@media (max-width: 640px) {
  .gauge-row { grid-template-columns: 1fr; }
}

@media (max-width: 900px) {
  /* 窄屏 Tab 不等宽挤压（字竖排），改横向滚动保证全部页签可达 */
  .tabs { padding: 4px 8px 0; overflow-x: auto; scrollbar-width: thin; }
  .tabs button { flex: 0 0 auto; }
}
</style>
