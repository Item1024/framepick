<script setup lang="ts">
import { ref, watch } from "vue";
import { EyeOff, ImageOff } from "@lucide/vue";
import { displayName, state, view, type Work } from "./library";
import { observe } from "./artwork";

const props = defineProps<{ work: Work }>();
const media = ref<HTMLElement>();
watch(() => [media.value, props.work, state.hidden, view.value.artworkVersion, view.value.raw.has(props.work.id)],
  (_, __, cleanup) => {
    if (media.value && !state.hidden) cleanup(observe(media.value, props.work, view.value.raw.has(props.work.id)));
  }, {flush:"post"});
</script>
<template>
  <span class="art" aria-hidden="true">
    <span class="media" ref="media"></span>
    <span class="fallback">
      <EyeOff v-if="state.hidden"/><ImageOff v-else/>
      <span>{{ displayName(work) }}</span>
    </span>
  </span>
</template>
