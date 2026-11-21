<template>
  <div class="ce">
    <div class="ce-head">
      <span class="ce-chs">
        <button v-for="c in CHS" :key="c.k" :class="{ on: ch === c.k }" :style="{ '--cec': c.c }"
                @click="ch = c.k">{{ c.n }}</button>
      </span>
      <button class="ce-reset" title="复位当前通道" @click="resetCh">复位</button>
    </div>
    <canvas ref="cv" class="ce-cv" width="200" height="200"
            @pointerdown="pd" @dblclick="addPt" @contextmenu.prevent="delPt"></canvas>
    <div class="ce-tip">双击加点 · 拖动改点 · 右键删点</div>
  </div>
</template>

<script setup>
// PS 式曲线编辑器：主通道 + R/G/B 分通道，控制点 → 单调三次插值 → 每通道 256 点查找表。
// 合成语义（与后端 PIL 一致）：先主曲线、再分通道曲线。恒等时 emit(null)。
import { ref, reactive, watch, onMounted, nextTick } from 'vue'

const CHS = [{ k: 'm', n: 'RGB', c: '#cfd4dd' }, { k: 'r', n: 'R', c: '#e07b6a' },
             { k: 'g', n: 'G', c: '#6fbf6a' }, { k: 'b', n: 'B', c: '#6a9de0' }]
const LIN = () => [[0, 0], [255, 255]]    // 深拷贝：四通道各自持有点，不共享引用
const emit = defineEmits(['change'])
const cv = ref(null)
const ch = ref('m')
const pts = reactive({ m: LIN(), r: LIN(), g: LIN(), b: LIN() })
const P = () => pts[ch.value]
const COL = () => CHS.find(c => c.k === ch.value).c

// 单调三次插值（Fritsch–Carlson）：过所有控制点、无过冲——曲线拖动不产生假波纹
function lutOf(p) {
  const a = [...p].sort((u, v) => u[0] - v[0] || u[1] - v[1])
  const n = a.length, lut = new Array(256)
  if (n < 2) return Array.from({ length: 256 }, (_, i) => i)
  const xs = a.map(q => q[0]), ys = a.map(q => q[1])
  const d = [], m = [0]
  for (let i = 0; i < n - 1; i++) d.push((ys[i + 1] - ys[i]) / (xs[i + 1] - xs[i] || 1e-6))
  m[0] = d[0]
  for (let i = 1; i < n - 1; i++) m[i] = (d[i - 1] * d[i] <= 0) ? 0 : (d[i - 1] + d[i]) / 2
  m[n - 1] = d[n - 2]
  for (let i = 0; i < n - 1; i++) {           // 保单调：割线斜率钳制
    if (d[i] === 0) { m[i] = 0; m[i + 1] = 0; continue }
    const a3 = m[i] / d[i], b3 = m[i + 1] / d[i], h = Math.hypot(a3, b3)
    if (h > 3) { m[i] = 3 * d[i] * a3 / h; m[i + 1] = 3 * d[i] * b3 / h }
  }
  let seg = 0
  for (let x = 0; x < 256; x++) {
    while (seg < n - 2 && x > xs[seg + 1]) seg++
    if (x <= xs[0]) { lut[x] = Math.round(ys[0]); continue }
    if (x >= xs[n - 1]) { lut[x] = Math.round(ys[n - 1]); continue }
    const h = xs[seg + 1] - xs[seg] || 1e-6, t = (x - xs[seg]) / h
    const t2 = t * t, t3 = t2 * t
    const v = (2 * t3 - 3 * t2 + 1) * ys[seg] + (t3 - 2 * t2 + t) * h * m[seg]
            + (-2 * t3 + 3 * t2) * ys[seg + 1] + (t3 - t2) * h * m[seg + 1]
    lut[x] = Math.max(0, Math.min(255, Math.round(v)))
  }
  return lut
}
const IDENT = Array.from({ length: 256 }, (_, i) => i)
function compose() {
  const g = lutOf(pts.m)
  if (g.every((v, i) => v === i) && lutOf(pts.r).every((v, i) => v === i)
      && lutOf(pts.g).every((v, i) => v === i) && lutOf(pts.b).every((v, i) => v === i)) return null
  const out = [g, null, null, null]
  for (const [k, idx] of [['r', 1], ['g', 2], ['b', 3]]) {
    const cl = lutOf(pts[k])
    out[idx] = cl.map((_, i) => cl[g[i]])      // 主曲线先行，与后端 gamma→lut 次序同理
  }
  return [out[1], out[2], out[3]]              // 后端签名：[r,g,b]
}
function emitChange() { emit('change', compose()) }
watch(pts, () => { draw(); emitChange() }, { deep: true })
function resetCh() { pts[ch.value] = LIN() }

// ---- 绘制：网格 + 45° 参考 + 其他通道虚线 + 当前曲线 + 控制点 ----
const SZ = 200, PAD = 6
const tx = x => PAD + x / 255 * (SZ - 2 * PAD)
const ty = y => SZ - PAD - y / 255 * (SZ - 2 * PAD)
function draw() {
  const c = cv.value; if (!c) return
  const g = c.getContext('2d')
  const dpr = window.devicePixelRatio || 1
  if (c.width !== SZ * dpr) { c.width = c.height = SZ * dpr }
  g.setTransform(dpr, 0, 0, dpr, 0, 0)
  g.clearRect(0, 0, SZ, SZ)
  g.strokeStyle = 'rgba(128,140,160,.18)'; g.lineWidth = 1
  for (let i = 1; i < 4; i++) {
    const u = PAD + i / 4 * (SZ - 2 * PAD)
    g.beginPath(); g.moveTo(u, PAD); g.lineTo(u, SZ - PAD); g.stroke()
    g.beginPath(); g.moveTo(PAD, u); g.lineTo(SZ - PAD, u); g.stroke()
  }
  g.strokeStyle = 'rgba(128,140,160,.35)'; g.setLineDash([3, 3])
  g.beginPath(); g.moveTo(tx(0), ty(0)); g.lineTo(tx(255), ty(255)); g.stroke(); g.setLineDash([])
  for (const k of ['m', 'r', 'g', 'b']) {    // 非当前通道：淡显参考
    if (k === ch.value) continue
    const p = pts[k]
    if (p.length === 2 && p[0][1] === 0 && p[1][1] === 255) continue
    strokePts(g, p, CHS.find(c2 => c2.k === k).c, 1, .35)
  }
  strokePts(g, P(), COL(), 1.8, 1)
  P().forEach(q => {
    g.fillStyle = COL(); g.strokeStyle = 'rgba(10,14,20,.9)'; g.lineWidth = 1
    g.beginPath(); g.rect(tx(q[0]) - 3, ty(q[1]) - 3, 6, 6); g.fill(); g.stroke()
  })
}
function strokePts(g, p, col, lw, al) {
  const a = [...p].sort((u, v) => u[0] - v[0])
  const lut = lutOf(a)
  g.strokeStyle = col; g.lineWidth = lw; g.globalAlpha = al
  g.beginPath(); g.moveTo(tx(0), ty(lut[0]))
  for (let x = 1; x < 256; x++) g.lineTo(tx(x), ty(lut[x]))
  g.stroke(); g.globalAlpha = 1
}
// ---- 交互 ----
function toXY(ev) {
  const r = cv.value.getBoundingClientRect()
  const x = Math.max(0, Math.min(255, Math.round((ev.clientX - r.left - PAD) / (r.width - 2 * PAD) * 255)))
  const y = Math.max(0, Math.min(255, Math.round((r.height - ev.clientY + r.top - PAD) / (r.height - 2 * PAD) * 255)))
  return [x, y]
}
function near(p, ev) {
  const [x, y] = toXY(ev)
  let best = -1, bd = 1e9
  p.forEach((q, i) => { const d = Math.hypot(q[0] - x, q[1] - y); if (d < bd) { bd = d; best = i } })
  return bd <= 12 ? best : -1
}
let dragI = -1
function pd(ev) {
  const p = P(), i = near(p, ev)
  if (i < 0) return
  dragI = i
  cv.value.setPointerCapture(ev.pointerId)
  const mv = e => {
    const [x, y] = toXY(e), q = p[i], end = i === 0 || i === p.length - 1
    q[1] = y
    if (!end) q[0] = Math.max(p[i - 1][0] + 1, Math.min(p[i + 1][0] - 1, x))
  }
  const up = () => {
    cv.value.removeEventListener('pointermove', mv); cv.value.removeEventListener('pointerup', up)
    dragI = -1
  }
  cv.value.addEventListener('pointermove', mv); cv.value.addEventListener('pointerup', up)
}
function addPt(ev) {
  const [x, y] = toXY(ev), p = P()
  if (x <= 1 || x >= 254) return
  p.push([x, y]); p.sort((a, b) => a[0] - b[0])
}
function delPt(ev) {
  const i = near(P(), ev), p = P()
  if (i > 0 && i < p.length - 1) p.splice(i, 1)
}
onMounted(() => nextTick(draw))
defineExpose({ resetAll() { pts.m = LIN(); pts.r = LIN(); pts.g = LIN(); pts.b = LIN() } })
</script>

<style scoped>
.ce { display: flex; flex-direction: column; gap: 6px; }
.ce-head { display: flex; align-items: center; justify-content: space-between; }
.ce-chs { display: inline-flex; gap: 3px; }
.ce-chs button, .ce-reset { font-size: 11px; padding: 2px 8px; border-radius: 4px; cursor: pointer;
  border: 1px solid var(--lc-border, #2a3040); background: var(--lc-ctrl-bg, #0d1017); color: var(--lc-text, #cfd4dd); }
.ce-chs button.on { border-color: var(--cec, var(--lc-primary, #4d9fff)); color: var(--cec, var(--lc-primary, #4d9fff)); font-weight: 600; }
.ce-cv { width: 200px; height: 200px; border: 1px solid var(--lc-border, #2a3040); border-radius: 6px;
  background: var(--lc-ctrl-bg, #0b0e14); cursor: crosshair; touch-action: none; }
.ce-tip { font-size: 10.5px; color: var(--lc-dim, #8a93a3); }
</style>
