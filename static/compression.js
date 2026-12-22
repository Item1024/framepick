"use strict";

function openCompression(file = null) {
  const content = panel(file ? "单片压缩" : "批量压缩");
  const gen = panelGeneration;
  const current = () => gen === panelGeneration && byId("panel").open;
  const box = el("section", "", "inspection compression");
  const scope = el("select", "", "field-input");
  scope.setAttribute("aria-label", "压缩目录");
  for (const root of state.roots) {
    const opt = new Option(root.path + " · " + root.count + " 部" + (root.online ? "" : " · 离线"), root.id);
    opt.disabled = !root.online || !root.count;
    scope.add(opt);
  }
  scope.value = state.roots.find(r => r.online && r.count)?.id ?? "";
  const target = file ? el("strong", file.name, "path") : scope;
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
    target, schedule, mode, folder, actions, summary, policy, tabs, list);
  content.append(box);
  let snapshot, timer, request = 0, filter = "all", limit = 30;
  const labels = {all: "全部", ok: "已完成", review: "待复核", skipped: "跳过", failed: "失败"};

  function destination(data) {
    folder.classList.toggle("error", replace.checked);
    folder.textContent = replace.checked
      ? "在原位置替换，无法撤销。失败或跳过时保留原片。"
      : "保留原片，副本保存到 " + data.folder;
  }
  replace.onchange = () => destination(snapshot);

  function reports() {
    const items = snapshot.items.filter(r => !file || r.id === file.id);
    tabs.replaceChildren(el("h3", file ? "本片记录" : "全部目录 · 每部最近一次结果", "detail-heading"));
    for (const [id, label] of Object.entries(labels)) {
      const count = id === "all" ? items.length : items.filter(r => r.state === id).length;
      const tab = button(label + " " + count, () => { filter = id; limit = 30; reports(); }, "pill");
      tab.setAttribute("aria-pressed", filter === id);
      tabs.append(tab);
    }
    list.replaceChildren();
    const rows = items.filter(r => filter === "all" || r.state === filter);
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
      } else record.append(el("div", r.reason, "path"));
      list.append(record);
    }
    if (rows.length > limit) list.append(button("显示更多", () => { limit += 30; reports(); }));
  }

  function render(data) {
    const busy = data.running || data.pending > 0;
    const jobs = data.active ?? (data.current ? [{name: data.current, stage: data.message, progress: data.progress}] : []);
    profile.textContent = data.active ? "GPU · H.265 NVENC  /  P6  /  CQ 33" : "H.265  /  CRF 27  /  medium";
    if (!snapshot && busy) night.checked = data.night;
    night.disabled = data.running;
    replace.disabled = busy;
    replace.checked = busy && data.replace;
    destination(data);
    target.hidden = busy;
    policy.textContent = data.pause_after ? "不再开始新文件。正在处理的文件全部结束后自动暂停，请保持映目运行。"
      : busy ? "此处控制整个队列。立即暂停或退出映目后，未完成的文件下次从头压缩。"
      : file ? "单片不限大小和时长，直接压缩整片。"
      : (data.active ? "最多同时处理 4 部。" : "") + "按现有索引处理。跳过小于 50 MB 或不足 5 分钟的视频。其余先试压三段，预计整片也要达到上述两项要求。";
    if (data.review_folder) {
      policy.textContent += " 连续 10 部失败会暂停。时间戳修复仅另存待复核副本，保留原片。";
      if (data.items.some(r => r.state === "review")) policy.append(el("span", "待复核目录 " + data.review_folder, "path"));
    }
    const changed = !snapshot || data.running !== snapshot.running || busy !== !!snapshot.pending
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
        const start = button(file ? "压缩这部" : "开始批量压缩", () => {
          const name = file ? file.name : scope.selectedOptions[0].text;
          if (replace.checked) {
            if (!confirm("确定压缩并替换原片？\n" + name +
              "\n\n整片校验通过、体积缩小至少 15% 且节省至少 10 MB 才会永久替换原片，无法撤销。失败或跳过的文件保持原样。")) return;
          } else if (!file && !confirm("将所选目录的已收录视频加入压缩队列？\n" +
            name + "\n原片保留，副本写入 " + data.folder)) return;
          update("start", {night: night.checked, replace: replace.checked,
            ...(file ? {files: [file.id]} : {root: Number(scope.value)})});
        }, "primary");
        start.disabled = !file && !scope.value;
        actions.append(start);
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

byId("compression").addEventListener("click", () => openCompression());
