<script setup lang="ts">
import { computed } from "vue";
import { ChevronDown, Folder, FolderCog, Layers, PanelLeftClose, SlidersHorizontal } from "@lucide/vue";
import { actors, basename, browse, groups, primaryFile, scope, state, view } from "./library";
import { openDirectories } from "./dialogs";

defineProps<{ cast: boolean }>();
const emit = defineEmits<{ close: [] }>();
const facets = computed(() => groups.map(group => {
  const counts = group.labels.map(() => 0);
  for (const work of scope.value) counts[group.value(primaryFile(work))]++;
  return group.labels.map((label,i) => ({label,count:counts[i]}))
    .filter(item => item.count || view.value.criteria.includes(item.label));
}));
function reset() {
  view.value.criteria = [];
  view.value.actorFilter = "";
}
</script>

<template>
  <aside id="navigation" aria-label="片库导航">
    <div class="side-content">
      <div class="side-heading">本地目录
        <button class="square" id="manage" title="管理目录" aria-label="管理目录" @click="openDirectories()"><FolderCog/></button>
      </div>
      <button id="all-roots" class="root" :class="{active:!view.root && !view.section && !view.q}" @click="browse()">
        <Layers/> 全部目录 <b id="local-count" title="已索引文件数">{{ state.count }}</b>
      </button>
      <button v-for="root in state.roots" :key="root.id" :title="root.path" class="root"
        :class="{active:view.root===root.id}" @click="browse(root.id)">
        <Folder/><span>{{ basename(root.path) }}<small v-if="!root.online">硬盘未连接</small></span><b>{{ root.count }}</b>
      </button>
      <template v-if="!cast">
        <div class="filter-head"><SlidersHorizontal/>筛选<button @click="reset">重置</button></div>
        <template v-for="(group,i) in groups" :key="group.name">
          <details v-if="facets[i].length" :open="i<2">
            <summary>{{ group.name }}<ChevronDown/></summary>
            <label v-for="{label,count} in facets[i]" :key="label">
              <input type="checkbox" v-model="view.criteria" :value="label">{{ label }}<b>{{ count }}</b>
            </label>
          </details>
        </template>
        <details>
          <summary>演员<ChevronDown/></summary>
          <select aria-label="已关联演员" class="field-input" v-model="view.actorFilter" :disabled="!actors.length">
            <option value="">{{ actors.length ? "全部演员" : "暂无已关联演员" }}</option>
            <option v-for="[name] in actors" :key="name">{{ name }}</option>
          </select>
        </details>
      </template>
    </div>
    <button class="collapse" @click="emit('close')"><PanelLeftClose/>收起侧栏</button>
  </aside>
</template>
