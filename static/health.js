"use strict";

function stamp(seconds) {
  const n = Math.max(0, Math.floor(seconds));
  const pad = value => String(value).padStart(2, "0");
  return (n >= 3600 ? pad(Math.floor(n / 3600)) + ":" : "") + pad(Math.floor(n / 60) % 60) + ":" + pad(n % 60);
}

function openHealth(file = null) {
  const content = panel("视频体检");
  const gen = panelGeneration;
  const current = () => gen === panelGeneration && byId("panel").open;
  const box = el("section", "", "inspection");
  const scope = el("select", "", "field-input");
  scope.setAttribute("aria-label", "体检目录");
  for (const root of state.roots) {
    const option = new Option(root.path + (root.online ? "" : " · 离线"), root.id);
    option.disabled = !root.online;
    scope.add(option);
  }
  scope.value = state.roots.find(r => r.online)?.id ?? "";
  const mode = el("select", "", "field-input");
  mode.setAttribute("aria-label", "体检方式");
  mode.add(new Option("快速检查 · 读取轨道、章节与字幕", "quick"));
  mode.add(new Option("完整检查 · 逐帧解码画面和声音", "deep"));
  const night = el("input");
  night.type = "checkbox";
  const schedule = el("label");
  schedule.append(night, " 只在 00:00–07:00 开始下一部");
  const summary = el("div", "读取记录中…", "summary");
  summary.setAttribute("role", "status");
  const controls = el("div", "", "actions");
  const filters = el("div"), list = el("div");
  const selection = el("div");
  selection.append(file ? el("strong", file.name, "path") : scope, el("div", "", "actions"), mode);
  const force = el("input");
  force.type = "checkbox";
  if (file) {
    const label = el("label", "", "actions");
    label.append(force, "忽略缓存，重新检查这部影片");
    selection.append(label);
  }
  box.append(el("p", "只读检查。关闭此页面后任务继续，请保持启动窗口和硬盘连接。完整检查耗时较长，暂停后会从当前文件开头重查。", "hint"),
    selection, el("div", "", "actions"), schedule, controls, summary, filters, list);
  content.append(box);
  let snapshot, timer, filter = "all", limit = 40, request = 0;
  const labels = {ok: "未见异常", review: "待复核", failed: "检查失败"};

  function reports() {
    list.replaceChildren();
    filters.replaceChildren();
    const items = snapshot.items.filter(r => !file || r.id === file.id);
    const filtered = filter === "all" ? items : items.filter(r => r.state === filter);
    filters.append(el("h3", file ? "本片最近记录" : "全部目录 · 每部最近一次体检", "detail-heading"));
    for (const [id, title] of Object.entries({all: "全部", review: "待复核", failed: "失败", ok: "未见异常"})) {
      const count = id === "all" ? items.length : items.filter(r => r.state === id).length;
      const tab = button(title + " " + count, () => { filter = id; limit = 40; reports(); }, "pill");
      tab.setAttribute("aria-pressed", filter === id);
      filters.append(tab);
    }
    if (!filtered.length) list.append(el("p", "暂无对应的体检记录。", "hint"));
    for (const row of filtered.slice(0, limit)) {
      const record = el("div", "", "file-record");
      record.append(el("span", labels[row.state], "file-badge" + (row.state === "ok" ? "" : " offline")),
        el("strong", row.name), el("div", (row.mode === "quick" ? "快速" : "完整") + " · " + row.finished.replace("T", " "), "meta"),
        button("查看报告", () => action(async () => {
          const report = await api("health/detail", {file: row.id});
          if (current()) showReport(row, report, file);
        }, "读取报告…")));
      list.append(record);
    }
    if (filtered.length > limit) list.append(button("显示更多", () => { limit += 40; reports(); }));
  }

  async function update(operation = "status", args = {}) {
    clearTimeout(timer);
    const seq = ++request;
    for (const b of controls.children) b.disabled = true;
    try {
      const data = await api("health/" + operation, args);
      if (!current() || seq !== request) return;
      if (!snapshot && data.pending) night.checked = data.night;
      selection.hidden = !!data.pending || data.running;
      night.disabled = data.running;
      controls.replaceChildren();
      if (data.running) {
        controls.append(button("暂停体检", () => update("pause")));
      } else if (data.pending) {
        controls.append(button("继续体检", () => update("resume", {night: night.checked}), "primary"),
          button("取消待检查任务", () => {
            if (confirm("取消整个待检查队列？已保存的报告和原片都会保留。")) update("clear");
          }));
      } else {
        const start = button("开始体检", () => update("start", {mode: mode.value, night: night.checked,
          ...(file ? {file: file.id, force: force.checked} : {root: Number(scope.value)})}), "primary");
        start.disabled = !file && !scope.value;
        controls.append(start);
        if (!file) controls.append(el("span", "复用未变化文件的检查结果", "meta"));
      }
      const t = data.today;
      summary.replaceChildren(el("strong", data.message || (data.pending ? "上次任务已暂停" : "尚未开始新任务")),
        el("p", "全库剩余 " + data.pending + " 部　·　今日未见异常 " + (t.ok || 0) + "　待复核 " + (t.review || 0) + "　失败 " + (t.failed || 0)));
      if (data.current) {
        const n = data.progress;
        summary.append(el("div", data.current + " · " + (typeof n === "number" ? n + "%" : n), "path"));
        const bar = el("progress");
        bar.max = 100;
        if (typeof n === "number" && n) bar.value = n;
        summary.append(bar);
      }
      const changed = !snapshot || JSON.stringify(snapshot.items) !== JSON.stringify(data.items);
      snapshot = data;
      if (changed) reports();
      if (operation !== "status") byId("panel-status").textContent = "";
      if (data.running) timer = setTimeout(() => { if (current()) update(); }, 1500);
    } catch (error) {
      if (!current()) return;
      byId("panel-status").textContent = error.message;
      controls.replaceChildren(button("刷新状态", () => update()));
    }
  }
  update();
}

function showReport(row, data, file) {
  const content = panel("体检报告");
  const box = el("section", "", "inspection");
  const duration = Number(data.format?.duration);
  box.append(el("strong", row.name), el("p", data.path, "path"),
    el("p", (row.mode === "deep" ? "完整检查" : "快速检查 · 未验证整片解码") + "　" + row.finished.replace("T", " "), "hint"));
  for (const issue of data.issues) box.append(el("p", issue, "path error"));
  if (!data.issues.length) box.append(el("p", "本次检查范围内未见异常。", "summary"));
  if (data.zero_packets?.length) {
    box.append(el("h3", "连续零值与媒体包重叠", "detail-heading"));
    for (const z of data.zero_packets) {
      box.append(el("p", "轨道 " + z.stream + " · " + z.start.toFixed(3) + "–" + z.end.toFixed(3) +
        " 秒 · " + z.count + " 个包 · 从字节 " + z.offset + " 起共 " + z.length + " 字节", "path"));
    }
    box.append(el("p", "这里只标出重叠区间，实际播放影响可能延续至后续关键帧。", "hint"));
  }
  if (data.format) box.append(el("h3", (duration ? stamp(duration) : "时长未知") + " · " +
    (data.chapters || []).length + " 章 · " + (data.subtitles?.join("、") || "未找到同名外挂字幕"), "detail-heading"));
  for (const s of data.streams || []) {
    box.append(el("p", ["轨道 " + s.index, s.codec_name, s.width && s.width + " × " + s.height, s.pix_fmt,
      s.channels && s.channels + " 声道", s.bit_rate && Math.round(s.bit_rate / 1000) + " kb/s",
      s.decoded != null && "解码 " + s.decoded + " 帧"].filter(Boolean).join(" · "), "path"));
  }
  box.append(button("返回体检", () => openHealth(file)));
  if (!file) box.append(button("单片体检", () => openHealth(row)));
  content.append(box);
}

async function openReview() {
  const content = panel("画质对比");
  const gen = panelGeneration;
  const box = el("section", "", "inspection");
  content.append(box);
  await action(async () => {
    const {pairs} = await api("review/list");
    if (gen !== panelGeneration) return;
    if (!pairs.length) box.append(el("p", "没有可与本地索引配对的成品检验报告。", "hint"));
    for (const pair of pairs) {
      const mb = bytes => (bytes / 1e6).toFixed(2) + " MB";
      const play = start => action(async () => {
        await api("review/play", {id: pair.id, start});
        toast("已启动本机 mpv 对比窗口");
      }, "正在打开对比窗口…");
      box.append(el("strong", pair.name), el("div", mb(pair.source_bytes) + " → " + mb(pair.output_bytes) +
        "　节省 " + pair.savings_pct + "%", "summary"),
        el("p", "请连接原片硬盘。左侧为原片，右侧为压缩副本，默认播放副本声音。", "hint"));
      const controls = el("div", "", "actions");
      controls.append(button("从头对比", () => play(0), "primary"), button("对比样片段 01:15", () => play(75)));
      box.append(controls);
      if (pair.video_gap_seconds) {
        const [start, end] = pair.video_gap_seconds;
        const jump = Math.max(0, Math.floor(start) - 4);
        const silence = pair.silence_seconds;
        box.append(el("h3", "单独复核修补处", "detail-heading"),
          el("p", "副本在 " + stamp(start) + " 附近停帧约 " + (end - start).toFixed(1) + " 秒" +
            (silence ? "，补静音约 " + (silence[1] - silence[0]).toFixed(2) + " 秒" : "") +
            "。原片此处损坏，请在其他片段判断清晰度。", "hint"),
          button("跳到 " + stamp(jump), () => play(jump)));
      }
    }
    if (pairs.length) {
      const keys = el("p", "", "hint");
      for (const [key, label] of [["1", "原片"], ["2", "副本"], ["3", "并排"], ["Z", "放大 / 还原"], ["空格", "暂停"], ["← →", "快退 / 快进"]]) {
        keys.append(el("kbd", key), " " + label + "　");
      }
      box.append(el("h3", "播放器快捷键", "detail-heading"), keys);
    }
  }, "读取检验记录…");
}

byId("health").addEventListener("click", () => openHealth());
byId("review").addEventListener("click", openReview);
