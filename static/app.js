"use strict";

const byId = id => document.getElementById(id);
const sourceNames = {tmdb: "TMDB", tpdb: "ThePornDB"};
const sources = Object.keys(sourceNames);
let state = {roots: [], configured: {}, count: 0};
let view;
let panelGeneration = 0;
let noticeTimer;

function el(tag, text = "", cls = "") {
  const node = document.createElement(tag);
  if (text !== "") node.textContent = text;
  if (cls) node.className = cls;
  return node;
}
function button(label, run, cls = "small-btn") {
  const node = el("button", label, cls);
  node.type = "button";
  node.addEventListener("click", run);
  return node;
}
function link(label, href) {
  const a = el("a", label);
  if (!/^https?:\/\//i.test(href)) return a;
  a.href = href; a.target = "_blank"; a.rel = "noopener noreferrer";
  a.referrerPolicy = "no-referrer";
  return a;
}
async function api(route, body = {}) {
  let response;
  try {
    response = await fetch("/api/" + route, {
      method: "POST", headers: {"Content-Type": "application/json", "X-Shelf-Client": "1"},
      body: JSON.stringify(body), cache: "no-store"
    });
  } catch {
    throw new Error("无法连接本机服务，请检查启动窗口后重试。");
  }
  const data = await response.json().catch(() => ({}));
  if (!response.ok) throw new Error(data.error || "请求失败（" + response.status + "）");
  return data;
}
function toast(message) {
  clearTimeout(noticeTimer);
  byId("toast").textContent = message;
  noticeTimer = setTimeout(() => byId("toast").textContent = "", 3500);
}
function basename(path) {
  const parts = path.split(/[\\/]/).filter(Boolean);
  return parts.at(-1) || path;
}
async function refreshState() {
  state = await api("state");
  renderRoots();
}
function renderRoots() {
  syncPrivacy();
  byId("local-count").textContent = state.count;
  byId("local-count").title = "已索引 " + state.count + " 个文件，同一作品可能有多个版本";
  const n = sources.filter(s => state.configured[s]).length;
  byId("source-count").textContent = n ? "在线资料源 " + n + " / " + sources.length : "仅本地搜索";
  byId("source-shortcut").classList.toggle("enabled",!!n);
  for (const section of ["saved","history","cast"]) byId(section).classList.toggle("active",view?.section===section);
  byId("root-list").hidden = !state.roots.length;
  byId("all-roots").classList.toggle("active", view?.type === "browse" && view.root == null && !view.section);
  byId("root-list").replaceChildren(...state.roots.map(root => {
    const row = button("", () => browse(root.id), "root");
    row.title = root.path;
    row.classList.toggle("active", view?.type === "browse" && view.root === root.id);
    const label = el("span", basename(root.path), "root-label");
    if (!root.online) label.append(el("small", "硬盘未连接"));
    row.append(icon("folder"), label, el("b", root.count));
    return row;
  }));
}
function newView(type, q, root, person, section = "") {
  window.scrollTo(0,0);
  view = {type, q, root, person, section, criteria:{}, works: [], raw: new Map(), people: new Map(),
    pages: {}, errors: {}, loading: new Set(), filter: "all", limit: 75, mergeVersion: 0};
  byId("query").value = q;
  renderRoots();
  return view;
}
async function browse(root = null, section = "") {
  const v = newView("browse", "", root, null, section);
  v.loading.add("local"); render(v);
  try {
    const body = root == null ? {} : {root_id: root};
    const data = await api("local", body);
    v.works = data.works;
  } catch (e) { v.errors.local = e.message; }
  finally { v.loading.delete("local"); render(v); }
}
async function search(term, person = null, fromQuery = "") {
  const q = term.trim();
  if (!q) return browse();
  const v = newView(person ? "person" : "search", q, null, person);
  v.fromQuery = fromQuery || q;
  if (!person) {
    v.loading.add("local"); render(v);
    try { v.works = (await api("local", {q})).works; }
    catch (e) { v.errors.local = e.message; }
    finally { v.loading.delete("local"); }
  }
  if (view !== v) return;
  const selected = person ? [person.source] : sources.filter(source => state.configured[source]);
  for (const source of selected) loadSource(v, source, 1);
  render(v);
}
function restartView() {
  if (view?.type === "person") return search(view.q, view.person, view.fromQuery);
  if (view?.type === "search") return search(view.q);
  return browse(state.roots.some(r => r.id === view?.root) ? view.root : null,view?.section);
}
async function mergeItems(v) {
  const seq = ++v.mergeVersion;
  try {
    const result = await api("merge", {q: v.q, works: [...v.raw.values()], include_local: v.type !== "person"});
    if (view === v && seq === v.mergeVersion) {
      v.works = result.works;
      delete v.errors.merge;
    }
  } catch (e) {
    if (seq === v.mergeVersion) v.errors.merge = e.message;
  }
}
async function loadSource(v, source, page) {
  if (v.loading.has(source)) return;
  v.loading.add(source); delete v.errors[source]; render(v);
  try {
    const body = {source, q: v.q, page};
    if (v.person) body.person_id = v.person.id;
    const result = await api("online", body);
    if (view !== v) return;
    for (const work of result.works) v.raw.set(work.id, work);
    for (const person of result.people) v.people.set(source + "/" + person.id, person);
    v.pages[source] = result.next_page;
    await mergeItems(v);
  } catch (e) {
    v.errors[source] = e.message;
    v.pages[source] = page;
  } finally { v.loading.delete(source); render(v); }
}
function renderMessages(v) {
  const messages = byId("messages");
  messages.replaceChildren();
  for (const [key, message] of Object.entries(v.errors)) {
    const row = el("div", (sourceNames[key] ? sourceNames[key] + " · " : "") + message, "notice error");
    const retry = sources.includes(key) ? () => loadSource(v, key, v.pages[key] || 1)
      : key === "merge" ? async () => { await mergeItems(v); render(v); } : restartView;
    row.append(button("重试", retry, "text-link")); messages.append(row);
  }
  if (v.loading.size) {
    const names = [...v.loading].map(s => sourceNames[s] || "本地索引");
    messages.append(el("p", "正在查询 " + names.join("、") + "…", "notice"));
  }
  if (v.type === "search" && !sources.some(s => state.configured[s])) {
    const row = el("div", "配置在线资料源后可同时查询网上作品。", "notice");
    row.append(button("设置资料源", openSettings, "text-link"));
    messages.append(row);
  }
}
function empty(v) {
  const box = el("div", "", "empty");
  let title, description, action;
  if (v.loading.size) { title = "正在整理结果…"; description = ""; }
  else if (Object.values(v.criteria).some(Boolean)) {
    title="没有符合筛选条件的作品";description="试试调整清晰度、时长或演员。";action=button("清除筛选",resetFilters);
  } else if (v.section === "history" || v.section === "saved") {
    title=v.section==="history"?"还没有播放历史":"还没有收藏";
    description=v.section==="history"?"从片库播放的作品会出现在这里。":"点击作品旁的心形按钮，方便下次找到它。";
    action=button("浏览片库",()=>browse());
  } else if (v.type === "browse" && !state.roots.length) {
    title = "添加第一个作品目录"; description = "选择硬盘中的文件夹，在这里按片名、演员或番号检索。";
    action = button("＋ 添加目录", openDirectories, "primary");
  } else if (v.filter === "local") {
    title = "当前结果中还没有本地作品"; description = "可以切回全部作品查看在线资料。";
    action = button("显示全部作品", () => setFilter("all"));
  } else if (v.type === "browse") {
    title = "目录中还没有已索引的作品"; description = "放入视频后，在目录管理中重新扫描。";
    action = button("管理目录", openDirectories);
  } else if (v.people.size) {
    title = "选择上方演员查看片单"; description = "演员的电影、剧集或其他作品会显示在这里。";
  } else { title = "没有匹配的作品"; description = "试试原名、别名、其他片名或完整番号。"; }
  box.append(icon("library"), el("h3", title));
  if (description) box.append(el("p", description));
  if (action) box.append(action);
  return box;
}

function shortMeta(w) {
  return [w.code, w.date, w.kind === "local" ? "" : w.kind, sourceNames[w.source]].filter(Boolean).join(" · ");
}
function displayName(w) {
  const name = w.title || w.original_title || "未命名";
  if (w.source !== "local") return name;
  return name.replace(/(?:[-_ ]*看片视频)?[_-]\d{12,}(?:_\d+)?$/u, "").trim() || name;
}
function sizeLabel(bytes) {
  if (bytes == null) return "";
  return bytes >= 1e9 ? (bytes / 1e9).toFixed(2) + " GB" : (bytes / 1e6).toFixed(1) + " MB";
}
function primaryFile(w) {
  return w.files?.find(f => f.online) || w.files?.[0];
}
function lastPlayed(w) {
  return Math.max(0, ...(w.files || []).map(f => f.played || 0));
}
function favorite(w) {
  return w.files?.some(f => f.favorite);
}
function accessibleButton(label, glyph, cls, run) {
  const b = button("", run, cls);
  b.title = label; b.setAttribute("aria-label", label);
  b.append(icon(glyph));
  return b;
}
async function playFile(f) {
  await api("play", {id:f.id});
  f.played = Date.now();
}
function updateSaveButton(b,w) {
  const saved = !!favorite(w);
  b.setAttribute("aria-pressed", String(saved));
  b.title = saved ? "取消收藏" : "收藏";
  b.setAttribute("aria-label", b.title + " · " + displayName(w));
}
async function saveWork(w,b) {
  b.disabled = true;
  try {
    const value = !favorite(w);
    const targets = value ? [primaryFile(w)] : w.files.filter(f=>f.favorite);
    for (const f of targets) {
      await api("favorite", {id:f.id, value});
      f.favorite = value;
    }
    updateSaveButton(b,w);
    if (view.section === "saved") render(view);
  } catch(e) { toast(e.message); }
  finally { b.disabled = false; }
}

function workRow(w) {
  const f = primaryFile(w), name = displayName(w);
  const card = el("article","","card");
  const quick = f?.online && w.files.length === 1;
  const cover = button("", async () => {
    if (!quick) return openWork(w);
    cover.disabled = true;
    try { await playFile(f); } catch (e) { toast(e.message); }
    finally { cover.disabled = false; }
  }, "cover" + (quick ? " quick-play" : ""));
  const label = (quick ? "播放" : "查看详情") + " · " + name;
  cover.setAttribute("aria-label", label);
  attachPreview(cover, w, f, label);
  const status = !f ? (w.candidates?.length ? "待关联" : "在线") : !f.online ? "硬盘离线"
    : w.files.length > 1 ? w.files.length + " 个文件" : view.type !== "browse" ? "本地已有" : "";
  if (status) cover.append(el("span", status, "tag"));
  if (f?.duration) cover.append(el("span", stamp(f.duration),"duration"));
  if (quick) {
    const play = el("span","","play-symbol"); play.append(icon("play")); cover.append(play);
  }
  const info = button("", () => openWork(w), "work");
  info.title = "查看详情 · " + (w.title || name);
  info.setAttribute("aria-label","查看详情 · " + name);
  info.append(el("span",name,"work-title"));
  const meta = el("span","","meta");
  if (f) {
    const format = f.name.split(".").pop().toUpperCase();
    if (f.height) {
      const quality = el("span",f.height + "p","quality");
      quality.title = f.width + " × " + f.height;
      cover.append(quality.cloneNode(true));
      meta.append(quality);
    }
    meta.append(el("span",format,"format"), el("span",sizeLabel(f.size),"file-size"));
    if (f.duration) meta.append(el("span", stamp(f.duration), "list-time"));
    if (view.section === "history") meta.append(el("span",new Date(lastPlayed(w)).toLocaleDateString(),"played"));
    else if (w.people?.length) meta.append(el("span",w.people[0],"actor-name"));
  } else meta.textContent = shortMeta(w);
  info.append(meta);
  card.append(cover,info);
  if(f) {
    const save = accessibleButton("收藏","heart","save square",()=>saveWork(w,save));
    updateSaveButton(save,w);
    card.append(save);
  }
  return card;
}

const filterOptions={
  quality:[["","不限"],["1080","1080p 及以上"],["720","720p – 1079p"],["480","480p – 719p"],["low","低于 480p"],["unknown","清晰度未识别"]],
  length:[["","不限"],["short","不足 30 分钟"],["mid","30 分钟至 1 小时"],["long","1 至 2 小时"],["extra","2 小时及以上"]],
  volume:[["","不限"],["small","小于 300 MB"],["medium","300 MB 至 1 GB"],["large","1 GB 及以上"]]
};
function openFilters(){
  const content=panel("筛选作品"), fields=el("div","","filter-fields");
  const v=view;
  function choice(id,label,options){
    const field=el("label",label,"field"), select=el("select","","field-input");
    field.htmlFor=select.id=id;
    for(const [value,text] of options) select.add(new Option(text,value));
    select.value=v.criteria[id] || "";
    field.append(select);
    fields.append(field);
    return select;
  }
  const quality=choice("quality","清晰度",filterOptions.quality);
  const length=choice("length","时长",filterOptions.length);
  const volume=choice("volume","文件大小",filterOptions.volume);
  const names=[...new Set(v.works.flatMap(w=>w.people||[]))].sort((a,b)=>a.localeCompare(b));
  const person=choice("person","已关联演员",[["",names.length?"全部演员":"暂无已关联演员"],...names.map(n=>[n,n])]);
  person.disabled=!names.length;
  const actions=el("div","","actions");
  const apply=button("应用筛选",()=>{
    v.criteria={quality:quality.value,length:length.value,volume:volume.value,person:person.value};
    closePanel();refreshResults();
  },"primary");
  apply.id="apply-filter";
  actions.append(apply,button("重置",()=>{ closePanel(); resetFilters(); }));
  content.append(fields,actions);
}
function refreshResults(){
  view.limit=75;
  window.scrollTo(0,0);
  render(view);
}
function resetFilters(){ view.criteria={};refreshResults(); }
function renderCriteria(v){
  const bar=byId("active-filters");
  bar.replaceChildren();
  const active=Object.entries(v.criteria).filter(([,value])=>value);
  byId("filter-button").classList.toggle("active",active.length>0);
  for(const [key,value] of active){
    const label=key==="person" ? value : filterOptions[key].find(([id])=>id===value)[1];
    const chip=button("",()=>{
      delete v.criteria[key];
      refreshResults();
      byId("filter-button").focus();
    },"chip");
    chip.setAttribute("aria-label","移除筛选 · "+label);
    chip.append(el("span",label),icon("close"));
    bar.append(chip);
  }
  if(active.length>1) bar.append(button("全部清除",resetFilters,"text-link"));
}
function matches(w,c) {
  const file=primaryFile(w), h=file?.height, s=file?.duration;
  const volume=file?.size==null?"unknown":file.size<3e8?"small":file.size<1e9?"medium":"large";
  const quality=!h?"unknown":h>=1080?"1080":h>=720?"720":h>=480?"480":"low";
  const length=!s?"unknown":s<1800?"short":s<3600?"mid":s<7200?"long":"extra";
  return (!c.quality||c.quality===quality) && (!c.length||c.length===length)
    && (!c.volume||c.volume===volume) && (!c.person||w.people?.includes(c.person));
}
function sorted(works,v){
  const order=byId("sort").value;
  if(order==="default") return v.section==="history" ? works.sort((a,b)=>lastPlayed(b)-lastPlayed(a)) : works;
  const field={added:"id",size:"size",quality:"height",duration:"duration"}[order];
  if(field)return works.sort((a,b)=>(primaryFile(b)?.[field]||0)-(primaryFile(a)?.[field]||0));
  const collator=new Intl.Collator("zh-CN",{numeric:true});
  const key=w=>order==="actor"?w.people?.[0]||"\uffff":displayName(w);
  return works.sort((a,b)=>collator.compare(key(a),key(b)));
}
function setFilter(value) {
  view.filter = value; view.limit = 75; render(view);
}
function showTiles(v){
  if(v.section==="saved")return v.works.filter(favorite);
  if(v.section==="history")return v.works.filter(lastPlayed);
  if(v.section==="cast" && v.actor)return v.works.filter(w=>w.people?.includes(v.actor));
  return v.filter==="local" ? v.works.filter(w=>w.files?.length) : v.works;
}
function renderCast(v){
  const names = new Map();
  for(const w of v.works) for(const name of w.people||[]) names.set(name,(names.get(name)||0)+1);
  byId("total").textContent=names.size+" 人";
  const grid=byId("works");
  for(const [name,count] of [...names].sort((a,b)=>b[1]-a[1])){
    const person=button("",()=>{v.actor=name;render(v);},"actor");
    person.append(icon("users"),el("strong",name),el("span",count+" 部","meta"));
    grid.append(person);
  }
  if(!names.size && !v.loading.size) {
    const box=el("div","","empty");
    box.append(icon("users"),el("h3","暂无已关联演员"),el("p","关联在线作品后，这里会按演员汇总本地片单。"),button("资料源设置", openSettings));
    grid.append(box);
  }
}

function render(v) {
  if (view !== v) return;
  const root = state.roots.find(r => r.id === v.root);
  const sectionName={saved:"我的收藏",history:"播放历史",cast:"演员库"}[v.section];
  const title = v.type === "browse" ? (root ? basename(root.path) : v.actor || sectionName || "我的片库")
    : v.person ? v.person.name + " · 出演作品" : "检索结果";
  byId("view-title").textContent = title;
  byId("view-title").title = title;
  byId("view-back").replaceChildren();
  byId("clear-history").hidden=v.section!=="history" || !v.works.some(lastPlayed);
  if(v.actor) byId("view-back").append(button("← 返回演员库",()=>{v.actor=null;v.criteria={};render(v);},"text-link"));
  if (v.person) byId("view-back").append(button("← 返回搜索结果", () => search(v.fromQuery), "text-link"));
  byId("total").textContent = v.works.length + " 部";
  renderMessages(v);
  const actors = byId("people"); actors.replaceChildren();
  if (v.people.size && !v.person) {
    actors.append(el("h3", "相关演员", "people-heading"));
    for (const p of v.people.values()) actors.append(button(p.name + " · " + sourceNames[p.source] + " ↗",
      () => search(p.name, p, v.q), "chip"));
  }
  byId("filters").hidden = v.type === "browse";
  for (const b of byId("filters").querySelectorAll("[data-filter]")) {
    const local = b.dataset.filter === "local";
    b.setAttribute("aria-pressed", String(b.dataset.filter === v.filter));
    b.textContent = (local ? "本地已有 " : "全部作品 ") + (local ? v.works.filter(w => w.files?.length).length : v.works.length);
  }
  const grid=byId("works");
  grid.setAttribute("aria-busy", String(v.loading.size > 0));
  clearPreviews();
  grid.replaceChildren();
  const pages = byId("pagination"); pages.replaceChildren();
  const cast = v.section==="cast" && !v.actor;
  document.querySelector(".tools").hidden=cast;
  renderCriteria(v);
  if(cast) return renderCast(v);
  const works=sorted(showTiles(v).filter(w=>matches(w,v.criteria)),v);
  byId("total").textContent=works.length+" 部";
  grid.replaceChildren(...(works.length ? works.slice(0, v.limit).map(workRow) : [empty(v)]));
  if (works.length > v.limit) pages.append(button("显示更多已载入的作品", () => { v.limit += 75; render(v); }));
  for (const [source, page] of Object.entries(v.pages)) {
    if (!v.errors[source] && page && !v.loading.has(source)) pages.append(button("更多 " + sourceNames[source] + " 结果", () => loadSource(v, source, page)));
  }
}

function panel(title) {
  toggleNav(false);
  ++panelGeneration;
  byId("panel-title").textContent = title;
  const content = byId("panel-content");
  content.replaceChildren(); byId("panel-status").textContent = "";
  if (!byId("panel").open) byId("panel").showModal();
  return content;
}
async function action(task, loadingText) {
  const gen = panelGeneration;
  const status = byId("panel-status");
  const content = byId("panel-content");
  const controls = [...content.querySelectorAll("input,button")].filter(node => !node.disabled);
  controls.forEach(node => node.disabled = true);
  status.textContent = loadingText;
  try {
    await task();
    if (gen === panelGeneration && status.textContent === loadingText) status.textContent = "";
  } catch (e) {
    if (gen === panelGeneration && byId("panel").open) status.textContent = e.message;
    else toast(e.message);
  } finally { controls.forEach(node => node.disabled = false); }
}
function closePanel() {
  byId("panel").close();
}
async function libraryChanged(gen) {
  await refreshState();
  if (gen === panelGeneration && byId("panel").open) openDirectories();
  // Keep the same online result set when a disk is added or rescanned.
  if (view.type === "browse") await restartView();
  else {
    const v = view;
    await mergeItems(v);
    render(v);
  }
}
function openDirectories() {
  const content = panel("目录管理");
  const gen = panelGeneration;
  const form = el("form");
  const label = el("label", "添加作品文件夹", "field");
  label.htmlFor = "folder-path";
  const field = el("input");
  field.id = "folder-path"; field.type = "text"; field.required = true;
  field.autocomplete = "off"; field.placeholder = "例如 D:\\影视收藏";
  const picker = button("浏览…", () => action(async () => {
    const result = await api("pick");
    if (result.path) field.value = result.path;
  }, "请选择文件夹…"));
  const row = el("div", "", "input-row"); row.append(field, picker);
  const submit = el("button", "添加并扫描", "primary"); submit.type = "submit";
  const actions = el("div", "", "actions"); actions.append(submit);
  form.append(label, row, el("p", "扫描选定目录及其子目录中的视频文件，索引保存在本机。", "hint"), actions);
  form.addEventListener("submit", event => {
    event.preventDefault();
    const path = field.value.trim();
    if (!path) { field.focus(); return; }
    action(async () => {
      await api("roots/add", {path});
      await libraryChanged(gen);
      toast("目录已扫描");
    }, "正在扫描目录，大型媒体库可能需要一些时间…");
  });
  content.append(form);
  if (!state.roots.length) return;
  content.append(el("h3", "已收录目录", "detail-heading"));
  for (const r of state.roots) {
    const entry = el("div", "", "dir-record");
    entry.append(el("strong", r.path, "path"), el("span", (r.online ? "已连接" : "硬盘未连接") + " · " + r.count + " 个文件", "meta"));
    const scan = button("重新扫描", () => action(async () => {
      await api("roots/scan", {id: r.id}); await libraryChanged(gen); toast("目录已更新");
    }, "正在重新扫描目录…"));
    const remove = button("移出作品库", () => {
      if (!window.confirm("从作品库移除此目录的索引？硬盘中的文件会保留。\n" + r.path)) return;
      action(async () => {
        await api("roots/remove", {id: r.id}); await libraryChanged(gen); toast("目录已移出");
      }, "正在移出目录…");
    });
    entry.append(scan, remove); content.append(entry);
  }
}
function openSettings() {
  const content = panel("在线资料源");
  const gen = panelGeneration;
  content.append(el("p", "填写个人访问令牌后，提交搜索会同时查询已启用的资料源。", "hint"));
  const form = el("form"); form.autocomplete = "off";
  const fields = {};
  const settings = {
    tmdb: {url: "https://www.themoviedb.org/settings/api", label: "影视与剧集", token: "API Read Access Token"},
    tpdb: {url: "https://theporndb.net/user/api-tokens", label: "成人作品与演员", token: "个人访问令牌"}
  };
  for (const s of sources) {
    const config = settings[s];
    const section = el("div", "", "source-record");
    const line = el("div", "", "source-line");
    const label = el("label", sourceNames[s] + " · " + config.label, "field");
    label.htmlFor = "token-" + s;
    line.append(label, link("获取令牌 ↗", config.url));
    const input = el("input", "", "field-input"); fields[s] = input;
    input.id = label.htmlFor; input.type = "password"; input.autocomplete = "new-password"; input.spellcheck = false;
    input.placeholder = state.configured[s] ? "已配置，输入新令牌可替换" : config.token;
    section.append(line, el("p", state.configured[s] ? "已配置" : "尚未配置", "hint"), input);
    if (state.configured[s]) section.append(button("清除令牌", () => {
      if (!window.confirm("清除已保存的 " + sourceNames[s] + " 令牌？")) return;
      action(async () => {
        await api("settings", {[s]: ""});
        await refreshState();
        if (gen === panelGeneration && byId("panel").open) openSettings();
        await restartView();
      }, "正在清除…");
    }, "text-link"));
    form.append(section);
  }
  const actions = el("div", "", "actions");
  const save = el("button", "保存设置", "primary"); save.type = "submit"; actions.append(save);
  form.append(actions);
  form.addEventListener("submit", e => {
    e.preventDefault();
    const values = {};
    for (const s of sources) {
      const token = fields[s].value.trim();
      if (token) values[s] = token;
    }
    if (!Object.keys(values).length) { closePanel(); return; }
    action(async () => {
      await api("settings", values);
      for (const field of Object.values(fields)) field.value = "";
      await refreshState();
      if (gen === panelGeneration && byId("panel").open) closePanel();
      toast("资料源设置已保存"); await restartView();
    }, "正在保存…");
  });
  const credit = el("div", "", "credit");
  credit.append(link("TMDB", "https://www.themoviedb.org"),
    el("p", "This product uses the TMDB API but is not endorsed or certified by TMDB."));
  content.append(form, credit);
}
function duplicateResults(report) {
  const result = el("div");
  const scanned = new Date(report.finished).toLocaleString("zh-CN");
  const scope = report.offline ? " · 跳过 " + report.offline + " 个未连接目录" : "";
  result.append(el("h3", "上次扫描", "detail-heading"),
    el("p", scanned + " · " + report.count + " 个已索引视频" + scope, "hint"));
  if (report.unsupported) {
    result.append(el("p", "跳过 " + report.unsupported + " 个 ISO 光盘映像。", "hint"));
  }
  if (report.warnings.length) {
    result.append(el("p", "扫描日志有 " + report.warnings.length + " 条提示，详见 data/duplicates/scan.log。", "hint"));
  }
  if (!report.groups.length) {
    result.append(el("p", "没有找到疑似重复。", "hint"));
    return result;
  }
  result.append(el("p", "共 " + report.groups.length + " 组候选。请对照片段和音轨后再决定保留哪份。", "hint"));
  report.groups.forEach((items, index) => {
    const group = el("section", "", "duplicate-group");
    group.append(el("h4", "候选组 " + (index + 1)));
    for (const item of items) {
      const file = el("div", "", "file-record");
      const flags = String(item.flags ?? "");
      const match = flags.includes("PartialClip") ? "片段匹配" : flags.includes("AiMatched") ? "画面特征匹配" : "";
      const offset = match === "片段匹配" && item.offset ? "片段偏移约 " + item.offset : "";
      const meta = [item.duration, item.frame, item.audio, match, offset,
        typeof item.similarity === "number" ? "相似度 " + item.similarity.toFixed(1) + "%" : ""].filter(Boolean);
      file.append(el("strong", item.name), el("div", item.path, "path"),
        el("div", meta.join(" · "), "meta"),
        button("用 mpv 播放", () => action(() => playFile(item), "正在打开文件…")));
      group.append(file);
    }
    result.append(group);
  });
  return result;
}
function openDuplicates() {
  const content = panel("重复检查");
  const gen = panelGeneration;
  const status = el("p", "正在读取扫描状态…", "hint");
  status.setAttribute("role", "status");
  const results = el("div");
  let lastReport = null;
  const current = () => gen === panelGeneration && byId("panel").open;
  const start = button("开始深扫", async () => {
    start.disabled = true;
    status.textContent = "正在启动深扫…";
    try {
      await poll(await api("duplicates/start"));
    } catch (e) {
      if (current()) { status.textContent = e.message; start.disabled = false; }
    }
  }, "primary");
  start.disabled = true;
  const actions = el("div", "", "actions");
  actions.append(start);
  content.append(el("p", "把新视频放进已收录目录，再开始深扫。映目会按画面和音频比对已连接的目录，并复用上次的指纹。", "hint"),
    actions, status, results);

  async function poll(snapshot) {
    if (!current()) return;
    try {
      const data = snapshot || await api("duplicates/status");
      if (!current()) return;
      start.disabled = data.running;
      const message = data.error || (data.running ? data.stage + "…" : data.report ? "深扫已结束" : "还没有扫描记录");
      if (status.textContent !== message) status.textContent = message;
      if (data.report && data.report.finished !== lastReport) {
        lastReport = data.report.finished;
        results.replaceChildren(duplicateResults(data.report));
        if (!data.running && !data.error) await libraryChanged();
      }
      if (data.running) window.setTimeout(poll, 2000);
    } catch (e) {
      if (current()) { status.textContent = e.message; start.disabled = false; }
    }
  }
  poll();
}
function openWork(w) {
  const content = panel(w.title || w.original_title);
  const gen = panelGeneration;
  if (w.original_title && w.original_title !== w.title) content.append(el("p", w.original_title, "hint"));
  const meta = shortMeta(w);
  if (meta) content.append(el("div", meta, "eyeline"));
  if (w.studio) content.append(el("p", w.studio, "hint"));
  if (w.tags?.length) content.append(el("p", w.tags.join(" · "), "hint"));
  if (w.people?.length) content.append(el("h3", "出演", "detail-heading"), el("p", w.people.join("、")));
  if (w.url) content.append(link("查看" + (sourceNames[w.source] || "来源") + "资料 ↗", w.url));
  if (w.files?.length) content.append(el("h3", "本地文件", "detail-heading"));
  for (const f of w.files || []) {
    const row = el("div", "", "file-record");
    row.append(el("span", f.path || f.name, "path"));
    const stats=[f.height && f.width+" × "+f.height, f.duration && stamp(f.duration),sizeLabel(f.size)].filter(Boolean);
    if(stats.length) row.append(el("span",stats.join(" · "),"meta"));
    const play = button(f.online ? "用 mpv 播放" : "硬盘未连接",
      () => action(() => playFile(f), "正在打开文件…"), "primary");
    play.prepend(icon("play"));
    play.disabled = !f.online;
    const inspect = button("单片体检", () => openHealth(f));
    inspect.disabled = !f.online;
    const buttons = el("div","","actions");
    const compress = button("单片压缩", () => openCompression(f));
    compress.disabled = !f.online;
    buttons.append(play, inspect, compress, button("管理封面", () => managePoster(f)));
    row.append(buttons); content.append(row);
  }
  if (w.candidates?.length) content.append(el("h3", "可能对应的本地文件", "detail-heading"), el("p", "核对片名和文件路径后，可将文件关联到这部作品。", "hint"));
  for (const f of w.candidates || []) {
    const row = el("div", "", "file-record");
    row.append(el("span", f.path || f.name, "path"), button("确认关联", () => action(async () => {
      const v = view;
      const {files, candidates, ...metadata} = w;
      await api("link", {file_id: f.id, work: metadata});
      if (view !== v) return;
      if (v.type === "browse") await restartView();
      else { await mergeItems(v); render(v); }
      if (gen === panelGeneration && byId("panel").open) {
        const updated = view.works.find(item => item.id === w.id);
        if (updated) openWork(updated);
        else closePanel();
      }
      toast("文件已关联");
    }, "正在保存关联…")));
    content.append(row);
  }
}

function toggleNav(open) {
  document.body.classList.toggle("nav-open",open);
  byId("menu").setAttribute("aria-expanded",String(open));
  byId("scrim").hidden=!open;
  byId("navigation").inert = !open && matchMedia("(max-width: 820px)").matches;
}
function layoutMode(mode) {
  const grid=byId("works");
  const edge=document.querySelector(".index-heading").getBoundingClientRect().bottom;
  const first=window.scrollY>0 && [...grid.children].find(card=>{
    const rect=card.getBoundingClientRect();
    return rect.top+rect.height/2>edge;
  });
  grid.classList.toggle("list-view", mode==="list");
  grid.classList.toggle("poster-view", mode==="poster");
  for(const id of ["list","grid","poster"]) byId(id+"-mode").setAttribute("aria-pressed",String(mode===id));
  localStorage.setItem("layout",mode);
  if(first) first.scrollIntoView({block:"start"});
}
layoutMode(localStorage.getItem("layout") || "grid");
byId("privacy").onclick=togglePrivacy;
byId("posters").onclick=openPosters;
byId("poster-mode").onclick=()=>layoutMode("poster");
toggleNav(false);
matchMedia("(max-width: 820px)").addEventListener("change",()=>toggleNav(false));
byId("menu").onclick=()=>toggleNav(!document.body.classList.contains("nav-open"));
byId("scrim").onclick=()=>toggleNav(false);
byId("navigation").addEventListener("click",e=>{if(e.target.closest("button"))toggleNav(false);});
document.addEventListener("keydown",e=>{
  if(byId("panel").open) return;
  if(e.key==="Escape") toggleNav(false);
  if(e.key==="/"&&document.activeElement!==byId("query")){e.preventDefault();byId("query").focus();}
});
for(const section of ["saved","history","cast"]) byId(section).onclick=()=>browse(null,section);
byId("clear-history").onclick=async()=>{
  if(!confirm("清空播放历史？视频文件和续播位置都会保留。"))return;
  try {await api("history/clear");await browse(null,"history");} catch(e){toast(e.message);}
};
byId("sort").onchange=()=>{window.scrollTo(0,0);render(view);};
byId("filter-button").onclick=openFilters;
byId("grid-mode").onclick=()=>layoutMode("grid");
byId("list-mode").onclick=()=>layoutMode("list");
byId("query").addEventListener("search",()=>{if(!byId("query").value) browse();});
byId("panel").addEventListener("close", () => {
  if (byId("panel").open) return;
  ++panelGeneration; byId("panel-content").replaceChildren(); byId("panel-status").textContent = "";
});
byId("close-panel").addEventListener("click", closePanel);
byId("add-small").addEventListener("click", openDirectories);
byId("manage").addEventListener("click", openDirectories);
byId("duplicates").addEventListener("click", openDuplicates);
byId("settings-button").addEventListener("click", openSettings);
byId("source-shortcut").addEventListener("click", openSettings);
byId("all-roots").addEventListener("click", () => browse());
byId("search-form").addEventListener("submit", event => {
  event.preventDefault(); search(byId("query").value);
});
for (const b of byId("filters").querySelectorAll("[data-filter]")) b.addEventListener("click", () => setFilter(b.dataset.filter));
(async () => {
  const starting = view;
  try {
    await refreshState();
    if (view === starting) await browse();
  } catch (error) {
    const v = view || newView("browse", "", null, null);
    v.errors.local = error.message; render(v);
  }
})();
