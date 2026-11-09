<template>
  <!-- Element Plus 全局中文（日期面板星期/今天/确定、表格空态、对话框按钮等） -->
  <el-config-provider :locale="zhCn">
    <TerminalFrame>
      <!-- :key 按主机 id 强制重建：切换主机时重置 WS 流 / 历史 / 服务管理等全部组件状态 -->
      <router-view :key="$route.params.id" />
    </TerminalFrame>
  </el-config-provider>
</template>

<script setup>
import { watch } from 'vue'
import zhCn from 'element-plus/es/locale/lang/zh-cn'
import TerminalFrame from './components/TerminalFrame.vue'
import { tabTitle, totalSpeed } from './speed'

// 动态标题（全局监听，门户/详情页都生效；数据源见 BrandBar / TopBar → speed.js）。
// 主机页固定顺序（2026-11-09 用户要求「decode放到最前面 然后是主机 然后是prefill放到后面
// 不要有子字母」）：decode 速度 → 主机名 → prefill 速度。不加 D/P 前缀（字母得猜），
// 也不加 ⚡（挨着标签页图标挤成一坨）。单位只在末尾写一次，拼超长就砍掉单位——
// 被截掉的必须是单位，不能是读数。品牌名放最后同理。
const BASE_TITLE = 'LLMLens · LLM 推理服务实时监控'
const TAB_TITLE_MAX = 30                 // 标签页约 25–30 字开始截断
const fmtSpd = (v) => (v >= 100 ? String(Math.round(v)) : v.toFixed(1))
watch([totalSpeed, tabTitle], () => {
  const t = tabTitle.value
  if (t && t.name) {
    const parts = []
    const hasSpd = t.gen > 0 || t.prompt > 0
    if (t.gen > 0) parts.push(fmtSpd(t.gen))
    parts.push(t.name)
    if (t.prompt > 0) parts.push(fmtSpd(t.prompt))
    const base = hasSpd ? parts.join(' · ') : `${t.name} · LLMLens`
    const full = `${base} tok/s`
    document.title = hasSpd && full.length <= TAB_TITLE_MAX ? full : base
    return
  }
  const speed = totalSpeed.value
  document.title = speed > 0 ? `${speed.toFixed(1)} tok/s · ${BASE_TITLE}` : BASE_TITLE
}, { immediate: true })
</script>
