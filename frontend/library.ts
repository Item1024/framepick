import { computed, reactive, ref, shallowRef } from "vue";

export interface MediaFile {
  id: number; name: string; path: string; online: boolean; size: number | null;
  duration: number | null; height: number | null; width: number | null;
  code: string; cover: boolean; art: string | null; favorite: boolean; played: number | null;
}
export interface Work {
  id: string; title: string; original_title: string; source: string; kind: string;
  date: string; code: string; poster?: string; people: string[]; files: MediaFile[];
  candidates?: MediaFile[];
}
interface Person { id: string; source: string; name: string }
interface Root { id: number; path: string; count: number; online: boolean }
interface State {
  roots: Root[]; count: number; configured: Record<string, boolean>; hidden: boolean; preview: string;
}
export const state = reactive<State>({ roots: [], count: 0, configured: {}, hidden: false, preview: "" });
export const sourceNames: Record<string, string> = { tmdb: "TMDB", tpdb: "ThePornDB" };
export const sources = Object.keys(sourceNames);
export const query = ref("");
export const sort = ref("default");
export const message = ref("");
let noticeTimer: number;
export function toast(text: string) {
  clearTimeout(noticeTimer);
  message.value = text;
  noticeTimer = window.setTimeout(() => message.value = "", 3500);
}

export async function api<T>(route: string, body: object = {}): Promise<T> {
  let response;
  try {
    response = await fetch("/api/" + route, {
      method: "POST", headers: {"Content-Type": "application/json", "X-Framepick-Client": "1"},
      body: JSON.stringify(body), cache: "no-store"
    });
  } catch {
    throw new Error("无法连接本机服务，请检查启动窗口后重试。");
  }
  const data = await response.json().catch(() => ({}));
  if (!response.ok) throw new Error(data.error || "请求失败（" + response.status + "）");
  return data;
}
export const refreshState = async () => Object.assign(state, await api<State>("state"));
export const basename = (path: string) => path.split(/[\\/]/).filter(Boolean).at(-1) || path;
export const displayName = (w: Work) => {
  const name = w.title || w.original_title || "未命名";
  return w.source === "local" ? name.replace(/(?:[-_ ]*看片视频)?[_-]\d{12,}(?:_\d+)?$/u, "").trim() || name : name;
};
export const primaryFile = (w: Work) => w.files.find(f => f.online) || w.files[0];
export const favorite = (w: Work) => w.files.some(f => f.favorite);
export const lastPlayed = (w: Work) => Math.max(0, ...w.files.map(f => f.played || 0));
export const shortMeta = (w: Work) => [w.code,w.date,w.kind === "local" ? "" : w.kind,sourceNames[w.source]].filter(Boolean).join(" · ");
export const sizeLabel = (bytes: number | null) => bytes == null ? "" :
  bytes >= 1e9 ? (bytes / 1e9).toFixed(2) + " GB" : (bytes / 1e6).toFixed(1) + " MB";
export const quality = (f: MediaFile) => !f.height ? "" : f.height === 2160 ? "4K" : f.height + "p";
export function stamp(seconds: number) {
  const n = Math.max(0, Math.floor(seconds));
  const pad = (value: number) => String(value).padStart(2, "0");
  return (n >= 3600 ? pad(Math.floor(n / 3600)) + ":" : "") + pad(Math.floor(n / 60) % 60) + ":" + pad(n % 60);
}
export async function playFile(f: MediaFile) {
  await api("play", {id:f.id});
  f.played = Date.now();
}
export const saving = reactive(new Set<string>());
export async function saveWork(w: Work) {
  if (!w.files.length || saving.has(w.id)) return;
  saving.add(w.id);
  try {
    const value = !favorite(w);
    for (const f of value ? [primaryFile(w)] : w.files.filter(f => f.favorite)) {
      await api("favorite", {id:f.id, value});
      f.favorite = value;
    }
  } catch (e) { toast((e as Error).message); }
  finally { saving.delete(w.id); }
}

export type Section = "" | "saved" | "history" | "cast";
function createView(q = "", root: number | null = null, section: Section = "", person?: Person) {
  return reactive({
    type: person ? "person" : q ? "search" : "browse", q, root, section, person, fromQuery: q,
    actor: "", works: [] as Work[], raw: new Map<string, Work>(), people: new Map<string, Person>(),
    pages: {} as Record<string, number | null>, errors: {} as Record<string, string>,
    loading: new Set<string>(), localOnly: false, limit: 75, mergeVersion: 0,
    criteria: [] as string[], actorFilter: "", artworkVersion: 0
  });
}
type View = ReturnType<typeof createView>;
export const view = shallowRef(createView());
function start(v: View) {
  view.value = v;
  query.value = v.q;
  window.scrollTo(0,0);
}
async function local(v: View) {
  v.loading.add("local");
  try { v.works = (await api<{works:Work[]}>("local", {q:v.q, root_id:v.root})).works; }
  catch (e) { v.errors.local = (e as Error).message; }
  finally { v.loading.delete("local"); }
}
export async function browse(root: number | null = null, section: Section = "") {
  const v = createView("", root, section);
  start(v);
  await local(v);
}
export async function search(term: string, person?: Person, fromQuery = "") {
  const q = term.trim();
  if (!q) return browse();
  const v = createView(q, null, "", person);
  v.fromQuery = fromQuery || q;
  start(v);
  if (!person) await local(v);
  if (view.value !== v) return;
  const selected = person ? [person.source] : sources.filter(source => state.configured[source]);
  for (const source of selected) void loadSource(v, source, 1);
}
export async function mergeItems(v: View) {
  const seq = ++v.mergeVersion;
  try {
    const data = await api<{works:Work[]}>("merge", {q:v.q, works:[...v.raw.values()], include_local:v.type !== "person"});
    if (seq === v.mergeVersion) {
      v.works = data.works;
      delete v.errors.merge;
    }
  } catch (e) { if (seq === v.mergeVersion) v.errors.merge = (e as Error).message; }
}
export async function loadSource(v: View, source: string, page: number) {
  if (v.loading.has(source)) return;
  v.loading.add(source);
  delete v.errors[source];
  try {
    const result = await api<{works:Work[],people:Person[],next_page:number|null}>("online",
      {source, q:v.q, page, person_id:v.person?.id});
    if (view.value !== v) return;
    for (const work of result.works) v.raw.set(work.id, work);
    for (const person of result.people) v.people.set(source + "/" + person.id, person);
    v.pages[source] = result.next_page;
    await mergeItems(v);
  } catch (e) {
    v.errors[source] = (e as Error).message;
    v.pages[source] = page;
  } finally { v.loading.delete(source); }
}
export function restartView() {
  const v = view.value;
  if (v.q) return search(v.q, v.person, v.fromQuery);
  return browse(state.roots.some(r => r.id === v.root) ? v.root : null, v.section);
}
export async function reloadPosters() {
  const v = view.value;
  if (v.type === "browse") await local(v);
  else await mergeItems(v);
  v.artworkVersion++;
}

export const groups = [
  {name:"清晰度", labels:["4K 及以上","1080p – 2159p","720p – 1079p","480p – 719p","低于 480p","清晰度未识别"],
    value:(f?: MediaFile) => !f?.height ? 5 : f.height >= 2160 ? 0 : f.height >= 1080 ? 1 : f.height >= 720 ? 2 : f.height >= 480 ? 3 : 4},
  {name:"时长", labels:["不足 30 分钟","30 分钟至 1 小时","1 至 2 小时","2 小时及以上","时长未知"],
    value:(f?: MediaFile) => !f?.duration ? 4 : f.duration < 1800 ? 0 : f.duration < 3600 ? 1 : f.duration < 7200 ? 2 : 3},
  {name:"文件大小", labels:["小于 300 MB","300 MB 至 1 GB","1 GB 及以上","大小未知"],
    value:(f?: MediaFile) => f?.size == null ? 3 : f.size < 3e8 ? 0 : f.size < 1e9 ? 1 : 2}
];
export const actors = computed(() => {
  const counts = new Map<string,number>();
  for (const w of view.value.works) for (const name of w.people || []) counts.set(name,(counts.get(name)||0)+1);
  return [...counts.entries()].sort((a,b) => b[1]-a[1]);
});
export const scope = computed(() => {
  const v = view.value;
  if (v.section === "saved") return v.works.filter(favorite);
  if (v.section === "history") return v.works.filter(lastPlayed);
  if (v.actor) return v.works.filter(w => w.people?.includes(v.actor));
  return v.localOnly ? v.works.filter(w => w.files.length) : v.works;
});
export const orders: Record<string,string> = { default:"默认排序", added:"最近添加", name:"片名顺序",
  size:"体积降序",duration:"时长降序",quality:"高清优先",actor:"演员姓名" };
const fields: Record<string, "id"|"size"|"height"|"duration"> = {added:"id",size:"size",quality:"height",duration:"duration"};
const collator = new Intl.Collator("zh-CN",{numeric:true});
export const results = computed(() => {
  const v = view.value;
  const active = groups.filter(group => group.labels.some(l => v.criteria.includes(l)));
  const works = scope.value.filter(w => (!v.actorFilter || w.people?.includes(v.actorFilter))
    && active.every(g => v.criteria.includes(g.labels[g.value(primaryFile(w))])));
  if (sort.value === "default") return v.section === "history" ? works.sort((a,b)=>lastPlayed(b)-lastPlayed(a)) : works;
  const field = fields[sort.value];
  if (field) return works.sort((a,b)=>(primaryFile(b)?.[field]||0)-(primaryFile(a)?.[field]||0));
  const key = (w:Work) => sort.value === "actor" ? w.people?.[0] || "\uffff" : displayName(w);
  return works.sort((a,b)=>collator.compare(key(a),key(b)));
});
