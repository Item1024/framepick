<script setup lang="ts">
import { computed, nextTick, onMounted, onUnmounted, ref, watch } from "vue";
import { ArrowDownWideNarrow, ChevronDown, Copy, Eye, EyeOff, FolderPlus, GalleryHorizontal,
  Image, LayoutGrid, List, PanelLeftOpen, Scan, Search, Settings, SlidersHorizontal, Users,
  Activity, Archive, Columns2, X } from "@lucide/vue";
import Sidebar from "./Sidebar.vue";
import Card from "./Card.vue";
import Preview from "./Preview.vue";
import { actors, api, basename, browse, loadSource, mergeItems, message, orders, playFile, primaryFile, query, scope,
  refreshState, restartView, results, search, sort, sourceNames, sources, state, toast, view, type Work } from "./library";
import { openDirectories, openDuplicates, openWork } from "./dialogs";
import { openSettings } from "./panel";
import { openHealth, openReview } from "./health";
import { openCompression } from "./compression";
import { openPosters } from "./posters";

const sections = { "":"片库", saved:"收藏", history:"播放历史", cast:"演员库" };
const tools = [
  ["posters","封面管理",Image,openPosters], ["duplicates","重复检查",Copy,openDuplicates],
  ["health","视频体检",Activity,openHealth], ["compression","批量压缩",Archive,openCompression],
  ["review","画质对比",Columns2,openReview]
] as const;
const modes = [["grid","网格",LayoutGrid],["poster","海报",GalleryHorizontal],["list","列表",List]] as const;
const layout = ref(localStorage.getItem("layout") || "grid");
const menu = ref(false);
const toolMenu = ref<HTMLElement>();
const small = matchMedia("(max-width: 920px)");
const sidebar = ref(!small.matches);
const grid = ref<HTMLElement>();
const input = ref<HTMLInputElement>();
const preview = ref(false);
const selected = ref("");
const cast = computed(() => view.value.section === "cast" && !view.value.actor);
const title = computed(() => {
  const v = view.value, root = state.roots.find(r => r.id === v.root);
  return v.person ? v.person.name + " · 出演作品" : v.q ? "检索结果" : root ? basename(root.path)
    : v.actor || (!v.section ? "我的片库" : v.section === "saved" ? "我的收藏" : sections[v.section]);
});
const index = computed(() => Math.max(0, results.value.findIndex(w => w.id === selected.value)));
const current = computed(() => cast.value ? undefined : results.value[index.value]);
const position = ref(0);
const returned = ref(0);
const connected = computed(() => sources.filter(s => state.configured[s]));
const filtered = computed(() => view.value.criteria.length || view.value.actorFilter);
const count = computed(() => cast.value ? actors.value.length : results.value.length);
const page = computed(() => results.value.slice(0, view.value.limit));

watch([current,returned], ([work],_,cleanup) => {
  position.value = 0;
  const f = work && primaryFile(work);
  if (!f?.online || !f.duration || work?.files.length !== 1) return;
  let stale = false;
  const waiter = setTimeout(async () => {
    try {
      const {seconds} = await api<{seconds:number}>("resume",{id:f.id});
      if (!stale && seconds>0 && seconds<f.duration!) position.value = seconds;
    } catch { /* Playback can still open a file without a saved position. */ }
  },150);
  cleanup(() => { stale=true; clearTimeout(waiter); });
});
watch(view, () => {
  preview.value = false;
  menu.value = false;
  if (small.matches) sidebar.value = false;
});
watch(() => [view.value,view.value.actor,view.value.actorFilter,...view.value.criteria,view.value.localOnly,sort.value], () => {
  selected.value = "";
  view.value.limit = 75;
  window.scrollTo(0,0);
});
watch(current, work => {
  if (!work) preview.value = false;
  else if (preview.value) selected.value = work.id;
});
function tile(i: number) { return grid.value?.querySelectorAll<HTMLElement>(".card")[i]; }
async function reveal(focus = false) {
  view.value.limit = Math.max(view.value.limit,index.value+1);
  await nextTick();
  const card = tile(index.value);
  if (focus) card?.querySelector("button")?.focus({preventScroll:true});
  card?.scrollIntoView({block:"nearest"});
}
function select(i: number) {
  if (!results.value[i]) return;
  selected.value = results.value[i].id;
  if (!preview.value) void reveal(true);
}
function showPreview() {
  if (!current.value) return;
  menu.value = false;
  selected.value = current.value.id;
  preview.value = true;
}
function closePreview() {
  preview.value = false;
  void reveal(true);
}
async function changeMode(mode: string) {
  const edge = document.querySelector(".index-heading")!.getBoundingClientRect().bottom;
  const first = Array.from(grid.value!.children).find(card => card.getBoundingClientRect().bottom>edge);
  layout.value = mode;
  localStorage.setItem("layout",mode);
  await nextTick();
  if (window.scrollY && first) first.scrollIntoView({block:"start"});
}
const playing = ref(false);
async function play(work?: Work) {
  if (!work || playing.value) return;
  const file = primaryFile(work);
  if (!file?.online || work.files.length !== 1) return openWork(work);
  playing.value = true;
  try { await playFile(file); }
  catch (e) { toast((e as Error).message); }
  finally { playing.value = false; }
}
const privacyBusy = ref(false);
async function privacy() {
  if (privacyBusy.value) return;
  privacyBusy.value = true;
  try {
    state.hidden = (await api<{hidden:boolean}>("posters/privacy",{hidden:!state.hidden})).hidden;
    toast(state.hidden ? "已隐藏封面和片中预览" : "已显示封面");
  } catch (e) { toast((e as Error).message); }
  finally { privacyBusy.value = false; }
}
async function clearHistory() {
  if (!confirm("清空播放历史？视频文件和续播位置都会保留。")) return;
  try { await api("history/clear"); await browse(null,"history"); }
  catch (e) { toast((e as Error).message); }
}
async function retry(key: string) {
  if (sources.includes(key)) return loadSource(view.value,key,view.value.pages[key] || 1);
  if (key === "merge") return mergeItems(view.value);
  try { await refreshState(); await restartView(); }
  catch (e) { toast((e as Error).message); }
}

function keys(e: KeyboardEvent) {
  if (e.defaultPrevented || e.isComposing || e.ctrlKey || e.metaKey || e.altKey || document.querySelector("#panel[open]")) return;
  const target = e.target as HTMLElement;
  if (e.key==="Escape") {
    menu.value = false;
    if (small.matches) sidebar.value = false;
    if (preview.value) closePreview();
    return;
  }
  if (target.matches("input,select,textarea")) return;
  if (!preview.value && e.key==="/") { e.preventDefault(); input.value?.focus(); return; }
  if (!current.value || menu.value || (small.matches && sidebar.value)) return;
  const arrows = ["ArrowRight","ArrowLeft","ArrowDown","ArrowUp"];
  if (arrows.includes(e.key)) {
    if (!preview.value && !target.closest("#works") && target !== document.body) return;
    const cols = preview.value || layout.value==="list" ? 1 :
      getComputedStyle(grid.value!).gridTemplateColumns.split(" ").length;
    e.preventDefault();
    select(index.value + [1,-1,cols,-cols][arrows.indexOf(e.key)]);
  } else if (target===document.body || target.matches(".cover") || (preview.value && target.matches(".preview,.rail button"))) {
    if (e.key===" " && !preview.value) { e.preventDefault(); showPreview(); }
    if (e.key==="Enter") { e.preventDefault(); if (!e.repeat) void play(current.value); }
  }
}
function resize() { sidebar.value = !small.matches; }
function outside(e: Event) { if (!toolMenu.value?.contains(e.target as Node)) menu.value = false; }
function playbackEnd() { returned.value++; }
onMounted(() => {
  document.addEventListener("keydown",keys);
  document.addEventListener("click",outside);
  small.addEventListener("change",resize);
  window.addEventListener("playback-end",playbackEnd);
});
onUnmounted(() => {
  document.removeEventListener("keydown",keys);
  document.removeEventListener("click",outside);
  small.removeEventListener("change",resize);
  window.removeEventListener("playback-end",playbackEnd);
});
</script>

<template>
  <div v-show="!preview" :class="{'with-side':sidebar}" class="shell">
    <header class="mast">
      <button v-if="!sidebar" class="square" title="展开侧栏" aria-label="展开侧栏" @click="sidebar=true"><PanelLeftOpen/></button>
      <button class="brand" aria-label="帧选首页" @click="browse()">
        <svg width="34" height="28" viewBox="0 0 34 28" fill="currentColor" aria-hidden="true">
          <path d="M0 0h11v5H5v18h6v5H0zM12 5l13 9-13 9zM23 0h11v28H23v-5h6V5h-6z"/>
        </svg><span>帧选<small>Framepick</small></span>
      </button>
      <nav>
        <button v-for="(label,key) in sections" :key="key" :id="key || 'library'" :class="{active:view.section===key&&!view.q}"
          @click="browse(null,key)">{{ label }}</button>
        <div ref="toolMenu" class="tool-menu">
          <button :aria-expanded="menu" @click="menu=!menu">视频工具<ChevronDown/></button>
          <div v-if="menu" class="popover">
            <button v-for="[id,name,icon,run] in tools" :id="id" :key="id" @click="menu=false;run()">
              <component :is="icon"/>{{ name }}</button>
          </div>
        </div>
      </nav>
      <form id="search-form" role="search" @submit.prevent="search(query)">
        <button class="square" aria-label="搜索"><Search/></button>
        <input ref="input" type="search" id="query" v-model="query" autocomplete="off" maxlength="200"
          aria-label="搜索片名、演员或番号" placeholder="搜索片名、演员或番号" @search="!query && browse()">
        <kbd>/</kbd>
      </form>
      <button class="square" id="privacy" :disabled="privacyBusy" :aria-label="state.hidden?'显示封面':'隐藏封面'"
        :title="state.hidden?'显示封面':'隐藏封面'" @click="privacy"><EyeOff v-if="state.hidden"/><Eye v-else/></button>
      <button class="square" id="settings-button" aria-label="资料源设置" :title="'资料源设置 · '+(connected.length?connected.length+' 个已启用':'仅本地搜索')" @click="openSettings()"><Settings/></button>
      <button class="primary" id="add-small" aria-label="添加目录" @click="openDirectories()"><FolderPlus/><span>添加目录</span></button>
    </header>
    <button v-if="sidebar" id="scrim" aria-label="收起导航" @click="sidebar=false"></button>
    <Sidebar v-if="sidebar" :cast="cast" @close="sidebar=false"/>
    <main>
      <div v-if="view.actor || view.person" class="back">
        <button class="text-link" @click="view.actor?view.actor='':search(view.fromQuery)">← 返回{{ view.actor?'演员库':'搜索结果' }}</button>
      </div>
      <header class="index-heading">
        <h1 :title="title">{{ title }}</h1><span class="total">{{ count }} {{ cast?'人':'部' }}</span>
        <button v-if="view.section==='history' && scope.length" class="quiet" @click="clearHistory">清空历史</button>
        <div v-if="!cast" class="tools">
          <button v-if="!sidebar" class="quiet" @click="sidebar=true"><SlidersHorizontal/>筛选</button>
          <label class="sort"><ArrowDownWideNarrow/>
            <select v-model="sort" id="sort" aria-label="排序"><option v-for="(label,key) in orders" :key="key" :value="key">{{ label }}</option></select>
            <ChevronDown/>
          </label>
          <div class="switcher" role="group" aria-label="显示方式">
            <button v-for="[mode,label,icon] in modes" :key="mode" :id="mode+'-mode'" class="square" :title="label+'视图'"
              :aria-label="label+'视图'" :aria-pressed="layout===mode" @click="changeMode(mode)"><component :is="icon"/></button>
          </div>
          <button class="quiet" id="preview" :disabled="!current" @click="showPreview"><Scan/>预览</button>
        </div>
      </header>
      <div v-if="filtered && !cast" id="active-filters">
        <button v-for="label in view.criteria" :key="label" class="chip" @click="view.criteria=view.criteria.filter(l=>l!==label)">{{ label }}<X/></button>
        <button v-if="view.actorFilter" class="chip" @click="view.actorFilter=''">{{ view.actorFilter }}<X/></button>
        <button class="text-link" @click="view.criteria=[];view.actorFilter=''">全部清除</button>
      </div>
      <div role="status">
        <div class="notice error" v-for="(error,key) in view.errors" :key="key">{{ sourceNames[key] }} {{ error }} <button class="text-link" @click="retry(key)">重试</button></div>
        <p v-if="view.loading.size" class="notice">正在查询 {{ [...view.loading].map(s=>sourceNames[s] || "本地索引").join("、") }}…</p>
        <div class="notice" v-if="view.type==='search' && !connected.length">仅搜索本地作品 <button class="text-link" @click="openSettings()">设置资料源</button></div>
      </div>
      <div v-if="view.people.size">
        <button v-for="[id,p] in view.people" :key="id" class="chip" @click="search(p.name,p,view.q)">{{ p.name }} · {{ sourceNames[p.source] }} ↗</button>
      </div>
      <div v-if="view.type==='search'" id="filters">
        <button class="pill" :aria-pressed="!view.localOnly" @click="view.localOnly=false">全部作品 {{ view.works.length }}</button>
        <button class="pill" :aria-pressed="view.localOnly" @click="view.localOnly=true">本地已有 {{ view.works.filter(w=>w.files.length).length }}</button>
      </div>
      <section id="works" ref="grid" :aria-busy="!!view.loading.size" :class="cast?'actors':layout+'-view'" aria-label="作品列表">
        <template v-if="cast">
          <button class="actor" v-for="[name,n] in actors" :key="name" @click="view.actor=name"><Users/>{{ name }}<small>{{ n }} 部</small></button>
        </template>
        <Card v-else v-for="work in page" :key="work.id" :work="work" :selected="current?.id===work.id" :position="position"
          @select="selected=work.id" @play="play(work)"/>
      </section>
      <div v-if="!count && !view.loading.size && !Object.keys(view.errors).length" class="empty">
        <template v-if="cast">暂无已关联演员<button class="small-btn" @click="openSettings()">资料源设置</button></template>
        <template v-else-if="filtered">没有符合筛选条件的作品<button class="small-btn" @click="view.criteria=[];view.actorFilter=''">清除筛选</button></template>
        <template v-else-if="view.localOnly">没有本地作品<button class="small-btn" @click="view.localOnly=false">显示全部作品</button></template>
        <template v-else-if="view.q">{{ view.people.size?'选择上方演员查看片单':'没有匹配的作品，请尝试其他片名或番号' }}</template>
        <template v-else-if="view.section">暂无{{ title }}<button class="small-btn" @click="browse()">浏览片库</button></template>
        <template v-else><FolderPlus/><h2>{{ state.roots.length?'目录中还没有作品':'添加第一个作品目录' }}</h2>
          <button class="primary" @click="openDirectories()">{{ state.roots.length?'管理目录':'添加目录' }}</button></template>
      </div>
      <div id="pagination">
        <button class="small-btn" v-if="!cast && count>view.limit" @click="view.limit+=75">显示更多已载入的作品</button>
        <template v-for="(num,key) in view.pages" :key="key">
          <button class="small-btn" v-if="num && !view.errors[key] && !view.loading.has(key)" @click="loadSource(view,key,num)">更多 {{ sourceNames[key] }} 结果</button>
        </template>
      </div>
      <footer v-if="current" class="hints"><kbd>Space</kbd>预览 <kbd>Enter</kbd>播放<div class="spacer"></div>{{ String(index+1).padStart(2,"0") }} / {{ count }}</footer>
    </main>
  </div>
  <Preview v-if="preview && current" :work="current" :index="index" :label="title" :position="position"
    @close="closePreview" @select="select" @privacy="privacy" @play="play(current)"/>
  <div id="toast" role="status">{{ message }}</div>
</template>
