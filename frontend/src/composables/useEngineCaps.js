/**
 * 引擎能力与语义读取（P3）。
 *
 * 前端不再比较引擎名字符串，一律读快照里的：
 *   engine.capabilities        能力清单（决定区块显隐）
 *   engine.display             引擎显示名（标题、离线文案）
 *   engine.ctx.kind            上下文语义：ctx 占用 / kv 池占用
 *   engine.speculative.kind    投机解码形态：mtp 接受率 / accept_length 接受长度
 *   engine.process_match(_kind) 进程卡片标题与匹配方式：配置写死了就用配置，
 *     留空则由后端按引擎端口反查真实进程名（kind=port/name/cmdline/argv0）
 * 能力缺失 → 区块隐藏或置灰，绝不硬造数据。
 */
import { computed } from 'vue'

export function useEngineCaps(snapRef) {
  const eng = computed(() => (snapRef.value && snapRef.value.engine) || {})
  const caps = computed(() => eng.value.capabilities || [])
  const hasCap = (c) => caps.value.indexOf(c) >= 0
  const engineDisplay = computed(() => eng.value.display || eng.value.type || '引擎')
  const ctxKind = computed(() => (eng.value.ctx || {}).kind || 'ctx')
  const specKind = computed(() => (eng.value.speculative || {}).kind || '')
  const processMatch = computed(() => eng.value.process_match || '')
  const processMatchKind = computed(() => eng.value.process_match_kind || 'comm')
  return { eng, caps, hasCap, engineDisplay, ctxKind, specKind, processMatch, processMatchKind }
}
