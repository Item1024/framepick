import { api, mergeItems, playFile, refreshState, restartView, shortMeta, sizeLabel, sourceNames, stamp, state, toast, view } from "./library";
import { action, button, dialog, closePanel, el, link, panel, panelGeneration } from "./panel";
import { openHealth } from "./health";
import { openCompression } from "./compression";
import { managePoster } from "./posters";
async function libraryChanged(gen) {
  await refreshState();
  if (gen === panelGeneration && dialog.open) openDirectories();
  // Keep the same online result set when a disk is added or rescanned.
  if (view.value.type === "browse") await restartView();
  else await mergeItems(view.value);
}
export function openDirectories() {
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
export function openDuplicates() {
  const content = panel("重复检查");
  const gen = panelGeneration;
  const status = el("p", "正在读取扫描状态…", "hint");
  status.setAttribute("role", "status");
  const results = el("div");
  let lastReport = null;
  const current = () => gen === panelGeneration && dialog.open;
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
  content.append(el("p", "把新视频放进已收录目录，再开始深扫。帧选会按画面和音频比对已连接的目录，并复用上次的指纹。", "hint"),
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
export function openWork(w) {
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
      const v = view.value;
      const {files, candidates, ...metadata} = w;
      await api("link", {file_id: f.id, work: metadata});
      if (view.value !== v) return;
      if (v.type === "browse") await restartView();
      else { await mergeItems(v); }
      if (gen === panelGeneration && dialog.open) {
        const updated = view.value.works.find(item => item.id === w.id);
        if (updated) openWork(updated);
        else closePanel();
      }
      toast("文件已关联");
    }, "正在保存关联…")));
    content.append(row);
  }
}
