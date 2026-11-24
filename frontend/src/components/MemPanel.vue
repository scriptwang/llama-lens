<template>
  <div class="panel glass" :class="levelClass">
    <div class="panel-head">
      <span class="panel-title">内存</span>
      <span class="head-right">
        <span class="mono dim small">{{ fmtNum(totalMb, 0) }} MB 总量</span>
        <StressButton v-if="hostId" :host-id="hostId" kind="memspeed" :avail-mb="mem.available_mb || 0" />
      </span>
    </div>

    <div class="stack-bar">
      <i class="used" :style="{ width: usedPct + '%' }" :title="`已用 ${fmtNum(usedMb, 0)} MB`"></i>
      <i class="cache" :style="{ width: cachePct + '%' }" :title="`buff/cache ${fmtNum(cacheMb, 0)} MB`"></i>
    </div>
    <div class="legend small mono">
      <span><i class="sw used"></i>已用 {{ fmtNum(usedMb, 0) }} MB</span>
      <span><i class="sw cache"></i>buff/cache {{ fmtNum(cacheMb, 0) }} MB</span>
      <span><i class="sw free"></i>可用 {{ fmtNum(availMb, 0) }} MB</span>
    </div>

    <div class="kv-row">
      <div class="kv"><span class="k">使用率</span><span class="v mono" :class="levelClass">{{ usedPctText }}</span></div>
      <div class="kv"><span class="k">Swap</span><span class="v mono">{{ swapText }}</span></div>
    </div>

    <div class="kv-row">
      <div class="kv" :title="bwTitle">
        <span class="k">实时带宽</span>
        <span class="v mono" v-if="mem.bw_supported">读 {{ bwReadText }} · 写 {{ bwWriteText }}</span>
        <span class="v mono dim" v-else>不支持</span>
      </div>
      <div class="kv" v-if="mem.bw_supported && st && st.gbps != null" title="读带宽相对实测峰值：内存带宽吃满上限前系统不卡，逼近时说明在搬大数据">
        <span class="k">带宽占用</span>
        <span class="v mono">{{ bwLoadText }}</span>
      </div>
    </div>

    <template v-if="procs.length">
      <div class="proc-sum small mono" :class="{ open: procsOpen }" @click="procsOpen = !procsOpen"
           title="内存占用前几的进程（PSS=共享按比例去重的真实物理足迹）；点击展开/收起明细">
        <span class="tag">进程</span><span class="chev">{{ procsOpen ? '▾' : '▸' }}</span>
        <span class="psum">{{ procsSummary }}</span>
      </div>
      <div class="procs small mono" v-if="procsOpen">
        <div class="proc-line head"><span>进程（按 PSS）</span><span class="num">PSS</span><span class="num dim">RSS</span></div>
        <div v-for="p in procs" :key="p.pid" class="proc-line" :title="p.name + ' (pid ' + p.pid + ')'">
          <span class="pname" :class="{ hl: p.engine }">{{ p.name }}</span>
          <span class="num">{{ p.pss_mb != null ? fmtBytes(p.pss_mb * 1024 * 1024) : '—' }}</span>
          <span class="num dim">{{ fmtBytes(p.rss_mb * 1024 * 1024) }}</span>
        </div>
      </div>
    </template>

    <template v-if="dmi && dimms.length">
      <div class="kv-row dmi-row">
        <div class="kv"><span class="k">规格</span><span class="v mono">{{ specText }}</span></div>
        <div class="kv" title="实际运行档位 / SPD 额定档位；两者不同说明降档运行（部分 BIOS 会把额定档写成实际档，此时两值相同）"><span class="k">速度</span><span class="v mono" :class="{ warn: downclocked }">{{ speedText }}</span></div>
        <div class="kv" title="按实插条数推断（2 条=双通道 / 4 条=四通道），非严格检测"><span class="k">通道</span><span class="v mono">{{ channelText }}</span></div>
        <div class="kv" title="插槽占用情况（含空槽）"><span class="k">插槽</span><span class="v mono">{{ populated }}/{{ slotsTotal }}</span></div>
        <div class="kv" title="理论峰值 = 通道数 × 速度 × 位宽 ÷ 8，是硬件上限，实际达不到这个数"><span class="k">理论带宽</span><span class="v mono">{{ bwText }}</span></div>
        <div class="kv" :title="stTitle"><span class="k">实测带宽</span><span class="v mono" :class="{ dim: !st }">{{ stText }}</span></div>
      </div>
      <div class="dimms small mono">
        <div class="dimm-line head">
          <span>槽位</span><span>容量</span><span>品牌</span><span>型号</span><span>额定</span><span>实际</span><span>编号</span>
        </div>
        <div v-for="(d, i) in dimms" :key="i" class="dimm-line" :class="{ empty: d.empty }" :title="d.unnamed ? '此 BIOS 不上报空槽槽位名，合并为一行' : (d.empty ? '空槽（未插内存条）' : dimmTitle(d))">
          <template v-if="!d.empty">
            <span class="dim">{{ shortSlot(d, i) }}</span>
            <span>{{ d.size }}</span>
            <span>{{ d.manufacturer || '—' }}</span>
            <span class="part">{{ d.part || '—' }}</span>
            <span class="dim">{{ d.rated_mtps || spdNum(d.speed) }}</span>
            <span :class="{ warn: d.configured_speed && spdNum(d.configured_speed) < (d.rated_mtps || spdNum(d.speed)) }">{{ spdNum(d.configured_speed) }}</span>
            <span class="dim sn">{{ d.serial || '—' }}</span>
          </template>
          <template v-else-if="d.unnamed">
            <span class="dim">空槽 ×{{ d.count }}</span>
            <span class="no">未插</span><span></span><span></span><span></span><span></span><span></span>
          </template>
          <template v-else>
            <span class="dim">{{ shortSlot(d, i) }}</span>
            <span class="no">未插</span><span></span><span></span><span></span><span></span><span></span>
          </template>
        </div>
      </div>
    </template>
  </div>
</template>

<script setup>
import { computed, ref } from 'vue'
import { fmtNum, fmtBytes } from '../utils'
import StressButton from './StressButton.vue'

const props = defineProps({
  mem: { type: Object, default: () => ({}) },
  top: { type: Object, default: () => ({}) },
  alerts: { type: Array, default: () => [] },
  hostId: { type: String, default: '' }
})

const totalMb = computed(() => props.mem.total_mb || 0)
const usedMb = computed(() => props.mem.used_mb ?? 0)
const cacheMb = computed(() => props.mem.buff_cache_mb ?? 0)
const availMb = computed(() => props.mem.available_mb ?? 0)

const usedPct = computed(() => (totalMb.value ? (usedMb.value / totalMb.value) * 100 : 0))
const cachePct = computed(() => (totalMb.value ? (cacheMb.value / totalMb.value) * 100 : 0))
const usedPctText = computed(() => (totalMb.value ? usedPct.value.toFixed(1) + '%' : '—'))
const swapText = computed(() => {
  const st = props.mem.swap_total_mb || 0
  const su = props.mem.swap_used_mb ?? 0
  return st ? `${fmtNum(su, 0)} / ${fmtNum(st, 0)} MB` : '无'
})

// 实时内存带宽：IMC 硬件计数器（后端每采集周期 1s 窗口，MiB/s）→ GB/s（十进制，与【内存测速】同单位）
const gib2gb = (v) => (v == null ? null : (v * 1048576) / 1e9)
const bwReadText = computed(() => {
  const v = gib2gb(props.mem.bw_read_mib_s)
  return v == null ? '—' : (v >= 10 ? v.toFixed(1) : v.toFixed(2)) + ' GB/s'
})
const bwWriteText = computed(() => {
  const v = gib2gb(props.mem.bw_write_mib_s)
  return v == null ? '—' : (v >= 10 ? v.toFixed(1) : v.toFixed(2)) + ' GB/s'
})
const bwTitle = computed(() =>
  props.mem.bw_supported
    ? '内存控制器实测（IMC 硬件计数器，每采集周期 1 秒窗口）：CPU↔内存总线当前读/写速率，含 DMA（GPU/网卡走同一条总线）'
    : '此机型 CPU 无可用内存控制器计数器（AMD 或部分平台缺 IMC 事件），无法直读带宽')
const bwLoadText = computed(() => {
  const cap = st.value && st.value.gbps ? st.value.gbps : (dmi.value && dmi.value.bandwidth_gbps) || 0
  const cur = gib2gb(props.mem.bw_read_mib_s || 0) + gib2gb(props.mem.bw_write_mib_s || 0)
  if (!cap) return '—'
  const pct = (cur / cap) * 100
  return pct >= 1 ? Math.round(pct) + '%' : '<1%'
})

// 进程实际物理占用（PSS：共享库按映射进程数分摊，比 RSS 真实）；无 PSS 的内核退按 RSS。
// 默认收成一行摘要（前 3 名），点开看 6 行明细——内存卡里 DIMM 明细是主菜，别抢位
const procsOpen = ref(false)
const procs = computed(() => (props.top.mem || []).slice(0, 6))
const procsSummary = computed(() => procs.value.slice(0, 3).map((p) =>
  p.name + ' ' + (p.pss_mb != null ? fmtBytes(p.pss_mb * 1024 * 1024) : fmtBytes(p.rss_mb * 1024 * 1024))
).join(' · '))

// 内存条明细（后端 dmidecode 静态采集，mem.dmi = {dimms, channels, summary}）
const dmi = computed(() => props.mem.dmi || null)
const dimms = computed(() => (dmi.value ? dmi.value.dimms || [] : []))
// 空槽也在 dimms 里（展示全拓扑）；统计口径只算实插
const populated = computed(() => dimms.value.filter((d) => !d.empty).length)
const slotsTotal = computed(() => dimms.value.reduce((n, d) => n + (d.unnamed ? (d.count || 0) : 1), 0))
const popDimms = computed(() => dimms.value.filter((d) => !d.empty))
const specText = computed(() => {
  const types = [...new Set(popDimms.value.map((d) => d.type).filter((x) => x && x !== 'Unknown'))]
  return types.join(' / ') || '—'
})
// 速度：Configured=实际运行档位，额定=查表值优先（SMBIOS Speed 常被 BIOS 写成 Configured）；两值不同即「降频运行」
const downclocked = computed(() => popDimms.value.some((d) =>
  d.configured_speed && spdNum(d.configured_speed) < (d.rated_mtps || spdNum(d.speed))))
const speedText = computed(() => {
  const num = (s) => parseInt(s) || 0
  const best = (arr) => (arr.length ? arr.reduce((a, b) => (num(a) >= num(b) ? a : b)) : '')
  const cfg = best(popDimms.value.map((d) => d.configured_speed).filter((s) => spdNum(s) !== '—'))
  const rated = best(popDimms.value.map((d) => (d.rated_mtps ? String(d.rated_mtps) : d.speed)).filter((s) => spdNum(s) !== '—'))
  if (!cfg && !rated) return '—'
  if (!cfg || cfg === rated) return rated || cfg
  return `实际 ${cfg} / 额定 ${rated}`
})
const bwText = computed(() => {
  const bw = dmi.value ? dmi.value.bandwidth_gbps : null
  return bw != null ? '≈ ' + bw + ' GB/s' : '—'
})
// 实测带宽（右上角【内存测速】跑完写回，data/memspeed 持久，面板重启不丢）
const st = computed(() => props.mem.speed_test || null)
const stText = computed(() => (st.value && st.value.gbps != null ? st.value.gbps + ' GB/s' : '未测'))
const stTitle = computed(() => {
  if (!st.value || st.value.gbps == null) return '点右上角【内存测速】实测本机内存带宽（约 10 秒，免安装）'
  const t = new Date(st.value.at * 1000)
  const when = `${String(t.getMonth() + 1).padStart(2, '0')}-${String(t.getDate()).padStart(2, '0')} `
    + `${String(t.getHours()).padStart(2, '0')}:${String(t.getMinutes()).padStart(2, '0')}`
  return `python3 并发整块拷贝实测（${st.value.workers || '?'} 并发 × ${st.value.mb || '?'} MB，${st.value.duration || '?'}s，${when}）；理论值是硬件上限，实测通常为其 6-8 成`
})
const channelText = computed(() => {
  const c = dmi.value ? dmi.value.channels : null
  if (c === 1) return '单通道'
  if (c === 2) return '双通道'
  if (c === 4) return '四通道'
  return '—'
})
// 每根内存条的展示：槽位用短名（SMBIOS 原始名放悬停），频率额定/实际分列
const spdNum = (v) => {
  const n = parseInt(v)
  return n || '—'
}
const shortSlot = (d, i) => {
  const l = d.locator || ''
  let m = l.match(/^Controller(\d+)-Channel([A-Za-z]+)-DIMM(\d+)$/)
  if (m) return `Ch${m[1]}-${m[2]}${m[3]}`
  m = l.match(/^DIMM[_-]?(\w+)$/)
  if (m) return m[1]
  return l || '槽' + (i + 1)
}
const dimmTitle = (d) =>
  [d.locator && ('槽位 ' + d.locator), d.size, d.type,
   d.manufacturer && ('品牌 ' + d.manufacturer),
   d.part && ('型号 ' + d.part),
   d.rated_mtps && ('额定 ' + d.rated_mtps + '（厂标查表，BIOS 未上报 SPD 额定档）'),
   d.speed && ('SMBIOS 额定 ' + d.speed), d.configured_speed && ('实际 ' + d.configured_speed),
   d.serial && ('编号 ' + d.serial)].filter(Boolean).join(' · ')

const level = computed(() => {
  const a = (props.alerts || []).find((x) => x.metric === 'mem')
  return a ? a.level : 'normal'
})
const levelClass = computed(() => (level.value === 'danger' ? 'lv-danger' : level.value === 'warn' ? 'lv-warn' : ''))
</script>

<style scoped>
.panel { padding: 12px 16px; display: flex; flex-direction: column; }
.panel-head { display: flex; align-items: baseline; justify-content: space-between; margin-bottom: 8px; }
.head-right { display: inline-flex; align-items: center; gap: 8px; }
.panel-title { font-size: 11px; color: var(--text-dim); letter-spacing: 1px; }
.stack-bar {
  display: flex;
  height: 10px;
  border-radius: 5px;
  overflow: hidden;
  background: rgba(143, 163, 200, 0.12);
  margin-bottom: 6px;
}
.stack-bar i { display: block; height: 100%; transition: width 0.3s ease; }
.stack-bar .used { background: var(--cyan); box-shadow: 0 0 6px rgba(0, 229, 255, 0.5); }
.stack-bar .cache { background: rgba(0, 255, 157, 0.55); }
.legend { display: flex; gap: 14px; color: var(--text-dim); margin-bottom: 8px; }
.legend .sw { display: inline-block; width: 8px; height: 8px; border-radius: 2px; margin-right: 4px; }
.legend .sw.used { background: var(--cyan); }
.legend .sw.cache { background: rgba(0, 255, 157, 0.55); }
.legend .sw.free { background: rgba(143, 163, 200, 0.25); }
.kv-row { display: grid; grid-template-columns: 1fr 1fr; gap: 0 18px; }
.kv .v.warn { color: var(--amber); }
/* 内存条明细与 CPU 指令集滚动区成对策略：flex:1 吃掉卡片剩余高度、底边贴卡片底部；
   行距 minmax(19px,1fr)——行数少摊开填满（不留底部空白），行数多固定 19px 出滚动条 */
.dimms { margin-top: 10px; display: grid; grid-auto-rows: minmax(19px, 1fr); gap: 1px; flex: 1; min-height: 100px; overflow-y: auto; }
.dimm-line {
  align-items: center;
  display: grid;
  grid-template-columns: 66px 52px 84px minmax(0, 1fr) 58px 58px 82px;
  gap: 0 10px;
  padding: 1px 0;
  color: var(--text);
  white-space: nowrap;
}
.dimm-line > span { overflow: hidden; text-overflow: ellipsis; }
.dimm-line.head { font-size: 9px; letter-spacing: 0.5px; color: var(--text-dim); opacity: 0.7; }
.dimm-line .dim { color: var(--text-dim); }
.dimm-line .part { color: var(--cyan); }
.dimm-line .warn { color: var(--amber); }
.dimm-line.empty { opacity: 0.5; }
.dimm-line .no { color: var(--text-faint); }
/* 进程物理占用清单：与 dimm-line 同款行式，行数少时自然收缩（不设 flex:1，DIMM 明细优先占剩余高度） */
.proc-sum {
  margin-top: 10px;
  display: flex;
  align-items: baseline;
  gap: 6px;
  height: 20px;
  cursor: pointer;
  user-select: none;
  color: var(--text-dim);
}
.proc-sum:hover { color: var(--text); }
.proc-sum .tag { font-size: 9px; letter-spacing: 0.5px; opacity: 0.7; flex: none; }
.proc-sum .chev { font-size: 10px; opacity: 0.7; flex: none; }
.proc-sum .psum { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; color: var(--text); }
.procs { margin-top: 2px; display: grid; grid-auto-rows: 19px; gap: 1px; }
.proc-line {
  align-items: center;
  display: grid;
  grid-template-columns: minmax(0, 1fr) 76px 76px;
  gap: 0 10px;
  padding: 1px 0;
  color: var(--text);
  white-space: nowrap;
}
.proc-line > span { overflow: hidden; text-overflow: ellipsis; }
.proc-line .num { text-align: right; }
.proc-line.head { font-size: 9px; letter-spacing: 0.5px; color: var(--text-dim); opacity: 0.7; }
.proc-line .dim { color: var(--text-dim); }
.proc-line .hl { color: var(--cyan); font-weight: 600; }
</style>
