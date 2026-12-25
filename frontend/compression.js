import { api, sizeLabel, state } from "./library";
import { action, button, byId, dialog, el, panel, panelGeneration } from "./panel";

export function openCompression(file = null) {
  const content = panel(file ? "单片压缩" : "批量压缩");
  const gen = panelGeneration;
  const current = () => gen === panelGeneration && dialog.open;
  const box = el("section", "", "inspection compression");
  const scope = el("select", "", "field-input");
  scope.setAttribute("aria-label", "压缩目录");
  for (const root of state.roots) {
    const opt = new Option(root.path + " · " + root.count + " 部" + (root.online ? "" : " · 离线"), String(root.id));
    opt.disabled = !root.online || !root.count;
    scope.add(opt);
  }
  scope.value = state.roots.find(r => r.online && r.count)?.id ?? "";
  const target = file ? el("strong", file.name, "path") : scope;
  const recovery = el("select", "", "field-input");
  recovery.setAttribute("aria-label", "处理范围");
  recovery.hidden = true;
  const night = el("input");
  night.type = "checkbox";
  const schedule = el("label", "", "encode-night");
  schedule.append(night, " 仅在 00:00–07:00 开始下一部");
  const replace = el("input");
  replace.type = "checkbox";
  replace.disabled = true;
  const mode = el("label", "", "encode-night");
  mode.append(replace, " 校验通过后替换原片");
  const folder = el("span", "", "path");
  const summary = el("div", "读取队列中…", "summary");
  summary.setAttribute("role", "status");
  const actions = el("div", "", "actions");
  const tabs = el("div"), list = el("div");
  const policy = el("p", "", "hint");
  const profile = el("div", "", "encode-profile");
  box.append(profile,
    el("p", "按开头尺寸输出，画面大小变化时等比缩放填边。复制音频，整片校验通过、缩小至少 15% 且节省至少 10 MB 才保存。", "hint"),
    target, recovery, schedule, mode, folder, actions, summary, policy, tabs, list);
  content.append(box);
  let snapshot, timer, request = 0, filter = "all", limit = 30;
  const labels = {all: "全部", ok: "已完成", review: "待复核", skipped: "跳过", failed: "失败"};
  const groups = {tail: "片尾丢弃包", edit: "编辑列表", end: "末帧时长", join: "时间轴接缝",
    h264: "H.264 解码", pilot: "已列入 H.264 定向重试", aac: "AAC 异常，需核对音源", manual: "请人工核对原片"};
  const manual = r => r.state === "failed" && ["aac", "manual"].includes(r.group);

  const isRecovery = () => !!recovery.value && recovery.value !== "all";

  function ranges(data) {
    const n = data.new_counts[scope.value] ?? 0;
    recovery.replaceChildren(new Option("仅压缩新增视频 · " + n + " 部", ""),
      new Option("普通批量压缩 · 整个目录", "all"));
    const failed = data.items.filter(r => r.root_id === Number(scope.value) && r.state === "failed");
    const count = (...types) => failed.filter(r => types.includes(r.group)).length;
    const add = (value, label, n) => {
      if (n) recovery.add(new Option("失败专项 · " + label + " · " + n + " 部", value));
    };
    add("pilot", "H.264 定向重试", count("pilot"));
    add("container", "封装与片尾", count("tail", "edit", "end"));
    if (count("h264") > 10) add("top10", "H.264 容错 · 最大", 10);
    add("h264", "H.264 容错", count("h264"));
    add("join", "时间轴接缝", count("join"));
    recovery.hidden = false;
  }

  function destination(data) {
    if (data.recovery || isRecovery()) {
      folder.classList.remove("error");
      folder.textContent = "仅另存待复核副本，保留原片。保存到 " + data.review_folder;
      return;
    }
    folder.classList.toggle("error", replace.checked);
    folder.textContent = replace.checked
      ? "在原位置替换，无法撤销。失败或跳过时保留原片。"
      : "保留原片，副本保存到 " + data.folder;
  }
  replace.onchange = () => destination(snapshot);
  scope.onchange = () => { if (snapshot) render(snapshot, true); };
  recovery.onchange = () => { if (snapshot) render(snapshot, true, true); };

  function reports() {
    const items = snapshot.items.filter(r => !file || r.id === file.id);
    tabs.replaceChildren(el("h3", file ? "本片记录" : "全部目录 · 每部最近一次结果", "detail-heading"));
    const visible = id => items.filter(r => id === "all" || (id === "manual" ? manual(r) : r.state === id));
    const filters = items.some(manual) ? {...labels, manual: "人工核对"} : labels;
    if (!(filter in filters)) filter = "all";
    for (const [id, label] of Object.entries(filters)) {
      const count = visible(id).length;
      const tab = button(label + " " + count, () => { filter = id; limit = 30; reports(); }, "pill");
      tab.setAttribute("aria-pressed", filter === id);
      tabs.append(tab);
    }
    list.replaceChildren();
    const rows = visible(filter);
    if (!rows.length) list.append(el("p", "暂无对应的压缩记录。", "hint"));
    for (const r of rows.slice(0, limit)) {
      const record = el("div", "", "file-record");
      const top = el("div", "", "source-line");
      top.append(el("span", r.replaced ? "已替换原片" : labels[r.state], "file-badge" + (r.state === "ok" ? "" : " offline")),
        el("span", r.finished.replace("T", " "), "meta"));
      record.append(top, el("strong", r.name));
      if (r.state === "ok" || r.state === "review") {
        if (r.state === "review") record.append(el("div", r.reason + " 请检查音画同步。", "path"));
        const numbers = el("div", "", "source-line");
        numbers.append(el("span", sizeLabel(r.size) + " → " + sizeLabel(r.output) + " · 缩小 " +
          ((1 - r.output / r.size) * 100).toFixed(1) + "%", "meta"),
          button(r.replaced ? "播放压缩后的视频" : r.state === "review" ? "播放待复核副本" : "播放副本",
            () => action(() => api("compression/play", {file: r.id}), "正在打开视频…")));
        record.append(numbers);
      } else {
        if (groups[r.group]) record.append(el("div", "#" + r.id + " · " + groups[r.group], "meta"));
        record.append(el("div", r.reason, "path"));
      }
      list.append(record);
    }
    if (rows.length > limit) list.append(button("显示更多", () => { limit += 30; reports(); }));
  }

  function render(data, selectionChanged = false, keepRange = false) {
    const busy = data.running || data.pending > 0;
    const selected = !busy && !file ? data.items.filter(r => r.root_id === Number(scope.value)
      && r.state === "failed" && r.group === "pilot") : [];
    const pilot = selected.length > 10 ? "清单中的 " + selected.length + " 部" : selected.map(r => "#" + r.id).join("、");
    const jobs = data.active ?? (data.current ? [{name: data.current, stage: data.message, progress: data.progress}] : []);
    profile.textContent = data.active ? "GPU · H.265 NVENC  /  P6  /  CQ 33" : "H.265  /  CRF 27  /  medium";
    if (!snapshot && busy) night.checked = data.night;
    night.disabled = data.running;
    if (busy) {
      recovery.value = "";
      recovery.hidden = true;
    } else if (!file && !keepRange) {
      ranges(data);
    }
    const newOnly = !busy && !file && !recovery.value;
    const noNew = newOnly && !data.new_counts[scope.value];
    replace.disabled = busy || isRecovery() || noNew;
    replace.checked = busy && data.replace;
    destination(data);
    target.hidden = busy;
    policy.textContent = data.pause_after ? "不再开始新文件。正在处理的文件全部结束后自动暂停，请保持帧选运行。"
      : busy ? "此处控制整个队列。立即暂停或退出帧选后，未完成的文件下次从头压缩。"
      : recovery.value === "pilot" ? "本次只重试" + pilot + "。逐帧定位告警，最多允许 16 处，每处跨度最多 0.5 秒。请按记录回看，确认是否花屏。"
      : isRecovery() ? "只处理所选失败项，直接整片核查和压缩。容错解码可能留下花屏，请按记录回看。副本会额外占用磁盘空间。"
      : file ? "单片不限大小和时长，直接压缩整片。"
      : noNew ? "该目录没有新增视频。添加文件后请先重新扫描，已有压缩记录的文件会自动排除。"
      : (newOnly ? "仅处理没有压缩记录的视频。" : "检查整个目录，包括以前失败和跳过的视频。") +
        "最多同时处理 4 部。跳过小于 50 MB 或不足 5 分钟的视频。其余先试压三段，预计整片也要达到上述两项要求。";
    if (data.review_folder) {
      policy.textContent += " 连续 10 部失败会暂停。时间戳修复仅另存待复核副本，保留原片。";
      if (data.items.some(r => r.state === "review")) policy.append(el("span", "待复核目录 " + data.review_folder, "path"));
    }
    const changed = selectionChanged || !snapshot || data.running !== snapshot.running || busy !== !!snapshot.pending
      || data.pause_after !== snapshot.pause_after || !!data.current !== !!snapshot.current;
    if (changed) {
      actions.replaceChildren();
      if (data.running) {
        actions.append(button("暂停压缩", () => update("pause")));
        if ("pause_after" in data) {
          const after = button(data.pause_after ? "已设为压完后暂停" : "压完当前后暂停", () => update("pause-after"));
          after.disabled = data.pause_after || !data.current;
          actions.append(after, button("终止全部任务", () => {
            if (confirm("确定终止全部压缩任务？\n\n将停止当前压缩并清空全部待办。已保存的副本和已完成的原片替换不会撤销。")) {
              update("terminate");
            }
          }, "small-btn error"));
        }
      } else if (data.pending) {
        actions.append(button("继续压缩", () => update("resume", {night: night.checked}), "primary"),
          button("取消待办", () => {
            if (confirm("取消全部待压缩任务？已完成的操作不会撤销。")) update("clear");
          }));
      } else {
        const start = button(file ? "压缩这部" : isRecovery() ? "开始专项处理" : "开始批量压缩", () => {
          const name = file ? file.name : scope.selectedOptions[0].text + "\n" + recovery.selectedOptions[0].text;
          if (isRecovery()) {
            if (confirm(name +
              (recovery.value === "pilot" ? "\n仅处理 " + pilot : "") +
              "\n\n仅为通过校验的文件生成待复核副本，原片全部保留。副本可能有花屏或时间偏差。\n保存到 " + data.review_folder)) {
              update("start", {night: night.checked, replace: false, root: Number(scope.value), recovery: recovery.value});
            }
            return;
          }
          if (replace.checked) {
            if (!confirm("确定压缩并替换原片？\n" + name +
              "\n\n整片校验通过、体积缩小至少 15% 且节省至少 10 MB 才会永久替换原片，无法撤销。失败或跳过的文件保持原样。")) return;
          } else if (!file && !confirm("按所选范围开始批量压缩？\n" +
            name + "\n原片保留，副本写入 " + data.folder)) return;
          update("start", {night: night.checked, replace: replace.checked,
            ...(file ? {files: [file.id]} : {root: Number(scope.value), new_only: newOnly})});
        }, "primary");
        start.disabled = !file && (!scope.value || noNew);
        actions.append(start);
        if (pilot && !recovery.value) {
          actions.append(button("选择 H.264 定向重试", () => {
            recovery.value = "pilot";
            recovery.onchange();
            recovery.focus();
          }));
        }
      }
    }
    const headline = el("div", "", "source-line");
    headline.append(el("strong", data.active && jobs.length ? "正在处理 " + jobs.length + " 部"
      : data.message || (data.pending ? "上次任务已暂停" : "准备就绪")),
      el("span", data.pending ? "已处理 " + (data.total - data.pending) + " / " + data.total : "待处理 0 部", "meta"));
    summary.replaceChildren(headline);
    for (const job of jobs) {
      const bar = el("progress");
      bar.max = 100;
      bar.value = job.progress;
      bar.setAttribute("aria-label", job.name + " · " + job.stage);
      summary.append(el("div", job.name + " · " + job.stage + " " + job.progress + "%", "path"), bar);
    }
    summary.append(el("p", "全部已完成文件比压缩前合计小 " + sizeLabel(data.saved), "meta"));
    const refresh = !snapshot || JSON.stringify(snapshot.items) !== JSON.stringify(data.items);
    snapshot = data;
    if (refresh) reports();
  }

  async function update(op = "status", args = {}) {
    clearTimeout(timer);
    const seq = ++request;
    if (op !== "status") for (const b of actions.children) b.disabled = true;
    try {
      const data = await api("compression/" + op, args);
      if (!current() || seq !== request) return;
      if (op !== "status") snapshot = null;
      render(data);
      byId("panel-status").textContent = "";
      if (data.running) timer = setTimeout(() => { if (current()) update(); }, 1500);
    } catch (error) {
      if (!current() || seq !== request) return;
      snapshot = null;
      replace.disabled = true;
      byId("panel-status").textContent = error.message;
      actions.replaceChildren(button("刷新状态", () => update()));
    }
  }
  update();
}
