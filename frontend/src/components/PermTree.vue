<template>
  <div class="pt">
    <div class="pt-group" v-for="grp in groups" :key="grp.label" :class="{ dense: grp.items.length > 4 }">
      <div class="pt-head">
        <span>{{ grp.label }}</span>
        <span class="pt-quick">
          <button class="q" @click="setGroup(grp, true)">全选</button>
          <button class="q" @click="setGroup(grp, false)">清空</button>
        </span>
      </div>
      <div class="pt-items">
        <label v-for="it in grp.items" :key="it.id" class="pt-item" :class="{ on: modelValue.includes(it.id), sens: it.sens }">
          <input type="checkbox" :value="it.id" :checked="modelValue.includes(it.id)"
                 @change="toggle(it.id, $event.target.checked)" />
          <span>{{ it.label }}</span>
        </label>
      </div>
    </div>
  </div>
</template>

<script setup>
const props = defineProps({
  groups: { type: Array, required: true },
  modelValue: { type: Array, required: true },
})
const emit = defineEmits(['update:modelValue'])

function toggle(id, on) {
  const rest = props.modelValue.filter((p) => p !== id)
  emit('update:modelValue', on ? [...rest, id] : rest)
}
function setGroup(grp, on) {
  const ids = grp.items.map((i) => i.id)
  const rest = props.modelValue.filter((p) => !ids.includes(p))
  emit('update:modelValue', on ? [...rest, ...ids] : rest)
}
</script>

<style scoped>
.pt { display: grid; grid-template-columns: minmax(200px, 260px) 1fr; gap: 14px; }
@media (max-width: 720px) { .pt { grid-template-columns: 1fr; } }
.pt-group { border: 1px solid var(--card-border); border-radius: 8px; padding: 10px 12px; background: rgba(255, 255, 255, 0.02); }
.pt-head { display: flex; align-items: center; font-size: 12px; color: var(--text-dim); margin-bottom: 8px; }
.pt-head > span:first-child { flex: 1; font-weight: 600; color: var(--text); }
.pt-quick { display: flex; gap: 4px; }
.q { background: transparent; color: var(--text-dim); border: 1px solid var(--card-border); border-radius: 4px;
     font-size: 11px; padding: 1px 7px; cursor: pointer; font-family: inherit; }
.q:hover { color: var(--cyan); }
.pt-items { display: flex; flex-direction: column; }
.dense .pt-items { display: grid; grid-template-columns: 1fr 1fr; column-gap: 4px; }
@media (max-width: 560px) { .dense .pt-items { grid-template-columns: 1fr; } }
.pt-item { display: flex; align-items: center; gap: 8px; font-size: 13px; padding: 5px 8px; margin: 0 -4px;
           border-radius: 6px; cursor: pointer; color: var(--text-dim); }
.pt-item:hover { background: rgba(255, 255, 255, 0.03); }
.pt-item.on { color: var(--text); }
.pt-item.sens.on { color: #e8b04b; }
.pt-item input { accent-color: var(--cyan); width: 14px; height: 14px; }
</style>
