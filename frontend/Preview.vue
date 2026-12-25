<script setup lang="ts">
import { computed, onMounted, onUnmounted, ref, watch } from "vue";
import { ArrowLeft, ChevronRight, Ellipsis, Eye, EyeOff, Folder, Heart, Maximize, Minimize, Play, X } from "@lucide/vue";
import Artwork from "./Artwork.vue";
import { basename, displayName, favorite, orders, primaryFile, quality, results, saveWork, saving,
  shortMeta, sizeLabel, sort, stamp, state, type Work } from "./library";
import { openWork } from "./dialogs";

const props = defineProps<{ work: Work; index: number; label: string; position: number }>();
const emit = defineEmits<{ close: []; select: [number]; play: []; privacy: [] }>();
const screen = ref<HTMLElement>();
const file = computed(() => primaryFile(props.work));
const quick = computed(() => file.value?.online && props.work.files.length===1);
const folder = computed(() => {
  const path = file.value?.path?.replaceAll("\\","/");
  const root = state.roots.find(r => path?.startsWith(r.path.replaceAll("\\","/").replace(/\/$/, "") + "/"));
  return root && basename(root.path);
});
const start = computed(() => Math.max(0,Math.min(props.index-3,results.value.length-7)));
const fullscreen = ref(!!document.fullscreenElement);
async function toggleFullscreen() {
  if (document.fullscreenElement) await document.exitFullscreen();
  else await document.documentElement.requestFullscreen();
}
function close() {
  emit("close");
}
function time(seconds: number) {
  const minutes = Math.floor(seconds/60);
  if (!minutes) return Math.floor(seconds)+" 秒";
  return (minutes>=60 ? Math.floor(minutes/60)+" 小时 " : "") + (minutes%60)+" 分钟";
}
function changed() { fullscreen.value = !!document.fullscreenElement; }
function alignStrip() {
  const rail = screen.value?.querySelector(".rail");
  if (rail && rail.scrollWidth > rail.clientWidth) {
    rail.querySelector('[aria-current="true"]')?.scrollIntoView({block:"nearest",inline:"center"});
  }
}
watch(() => props.index, alignStrip, {flush:"post"});
onMounted(() => {
  screen.value?.focus({preventScroll:true});
  alignStrip();
  document.addEventListener("fullscreenchange",changed);
});
onUnmounted(() => {
  document.removeEventListener("fullscreenchange",changed);
  if (document.fullscreenElement) void document.exitFullscreen();
});
</script>

<template>
  <section class="preview" role="dialog" aria-modal="true" aria-label="沉浸预览"
    ref="screen" tabindex="-1" @keydown.esc.prevent.stop="close">
    <Artwork :work="work" :key="work.id"/>
    <header>
      <button class="round" aria-label="返回片库" @click="close"><ArrowLeft/></button>
      <strong>{{ label }}</strong><ChevronRight/><span>预览</span>
      <div class="spacer"></div>
      <button class="square" :aria-label="state.hidden?'显示封面':'隐藏封面'" @click="emit('privacy')">
        <EyeOff v-if="state.hidden"/><Eye v-else/>
      </button>
      <button class="square" aria-label="切换全屏" @click="toggleFullscreen">
        <Minimize v-if="fullscreen"/><Maximize v-else/>
      </button>
      <button class="square" aria-label="关闭预览" @click="close"><X/></button>
    </header>
    <div class="feature">
      <div class="kicker">{{ (work.original_title && work.original_title !== work.title ? work.original_title : work.code) || "FRAMEPICK" }}</div>
      <h2 :class="{long:displayName(work).length>10}" :title="work.title">{{ displayName(work) }}</h2>
      <div class="specs" v-if="file">
        <strong v-if="file.height">{{ quality(file) }}</strong>
        <span v-if="file.duration">{{ time(file.duration) }}</span>
        <span>{{ file.name.split('.').pop()?.toUpperCase() }}</span>
        <span v-if="file.size">{{ sizeLabel(file.size) }}</span>
        <span v-if="folder"><Folder/>{{ folder }}</span>
      </div>
      <div v-else class="specs">{{ shortMeta(work) }}</div>
      <div v-if="position && file?.duration" class="resume">
        <progress :max="file.duration" :value="position" aria-label="播放进度"></progress>已看 {{ time(position) }}
      </div>
      <div class="feature-actions">
        <button class="primary" @click="emit('play')"><Play v-if="quick" fill="currentColor"/>
          {{ quick ? (position?"继续播放":"播放") : work.files.length>1?"选择版本":"查看详情" }}
        </button>
        <button v-if="file" class="round save" :aria-label="favorite(work)?'取消收藏':'收藏'" :aria-pressed="favorite(work)"
          :disabled="saving.has(work.id)" @click="saveWork(work)"><Heart/></button>
        <button class="round" aria-label="作品详情" @click="openWork(work)"><Ellipsis/></button>
      </div>
    </div>
    <footer>
      <div class="rail-title">
        <strong>{{ sort==="default" ? label : orders[sort] }}</strong>
        <span>{{ String(index+1).padStart(2,"0") }} / {{ results.length }}</span>
        <div class="spacer"></div><kbd>←</kbd><kbd>→</kbd>切换 <kbd>Esc</kbd>返回
      </div>
      <div class="rail">
        <button v-for="(item,i) in results.slice(start,start+7)" :key="item.id"
          :aria-current="item.id===work.id" @click="emit('select',start+i)">
          <Artwork :work="item"/><span>{{ displayName(item) }}</span>
        </button>
      </div>
    </footer>
  </section>
</template>
