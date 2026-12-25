<script setup lang="ts">
import { computed } from "vue";
import { Heart, Play } from "@lucide/vue";
import Artwork from "./Artwork.vue";
import { displayName, favorite, lastPlayed, primaryFile, quality, saveWork, saving,
  shortMeta, sizeLabel, stamp, view, type Work } from "./library";
import { openWork } from "./dialogs";

const props = defineProps<{work: Work; selected: boolean; position: number}>();
defineEmits<{ select: []; play: [] }>();
const file = computed(() => primaryFile(props.work));
const name = computed(() => displayName(props.work));
const quick = computed(() => file.value?.online && props.work.files.length === 1);
const status = computed(() => !file.value ? (props.work.candidates?.length ? "待关联" : "在线")
  : !file.value.online ? "硬盘离线" : props.work.files.length > 1 ? props.work.files.length + " 个文件"
  : view.value.q ? "本地已有" : "");
</script>

<template>
  <article class="card" :class="{selected}" @pointermove="$emit('select')" @focusin="$emit('select')">
    <button class="cover" @click="$emit('play')" :aria-label="(quick?'播放':'查看详情')+' · '+name">
      <Artwork :work="work"/>
      <span v-if="status" class="tag">{{ status }}</span>
      <span v-else-if="file?.height" class="badge">{{ quality(file) }}</span>
      <span v-if="quick" class="play-symbol"><Play fill="currentColor"/></span>
      <span v-if="file?.duration" class="duration">{{ stamp(file.duration) }}</span>
      <progress v-if="selected && position && file?.duration" :max="file.duration" :value="position" aria-label="播放进度"></progress>
    </button>
    <button class="work" :title="'查看详情 · '+(work.title || name)" :aria-label="'查看详情 · '+name" @click="openWork(work)">
      <span class="work-title">{{ name }}</span>
      <span class="meta" v-if="file">
        <span>{{ quality(file) }}</span><span>{{ file.name.split('.').pop()?.toUpperCase() }}</span>
        <span>{{ sizeLabel(file.size) }}</span><span v-if="file.duration">{{ stamp(file.duration) }}</span>
        <span v-if="view.section==='history'">{{ new Date(lastPlayed(work)).toLocaleDateString() }}</span>
        <span v-else>{{ work.people?.[0] }}</span>
      </span>
      <span v-else class="meta">{{ shortMeta(work) }}</span>
    </button>
    <button v-if="file" class="square save" :aria-pressed="favorite(work)" :disabled="saving.has(work.id)"
      :aria-label="(favorite(work)?'取消收藏':'收藏')+' · '+name" @click="saveWork(work)"><Heart/></button>
  </article>
</template>
