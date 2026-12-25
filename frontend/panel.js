import { api, refreshState, restartView, sources, sourceNames, state, toast } from "./library";

export const dialog = document.querySelector('dialog');
export let panelGeneration = 0;
export const byId = id => document.getElementById(id);
export function el(tag, text = "", cls = "") {
  const node = document.createElement(tag);
  if (text !== "") node.textContent = text;
  if (cls) node.className = cls;
  return node;
}
export function button(label, run, cls = "small-btn") {
  const node = el("button", label, cls);
  node.type = "button";
  node.addEventListener("click", run);
  return node;
}
export function link(label, href) {
  const a = el("a", label);
  if (!/^https?:\/\//i.test(href)) return a;
  a.href = href; a.target = "_blank"; a.rel = "noopener noreferrer";
  a.referrerPolicy = "no-referrer";
  return a;
}
export function panel(title) {
  ++panelGeneration;
  byId("panel-title").textContent = title;
  const content = byId("panel-content");
  content.replaceChildren(); byId("panel-status").textContent = "";
  if (!dialog.open) dialog.showModal();
  return content;
}
export async function action(task, loadingText) {
  const gen = panelGeneration;
  const status = byId("panel-status");
  const content = byId("panel-content");
  const controls = [...content.querySelectorAll("input"), ...content.querySelectorAll("button")].filter(node => !node.disabled);
  controls.forEach(node => node.disabled = true);
  status.textContent = loadingText;
  try {
    await task();
    if (gen === panelGeneration && status.textContent === loadingText) status.textContent = "";
  } catch (e) {
    if (gen === panelGeneration && dialog.open) status.textContent = e.message;
    else toast(e.message);
  } finally { controls.forEach(node => node.disabled = false); }
}
export function closePanel() {
  dialog.close();
}
export function openSettings() {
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
        if (gen === panelGeneration && dialog.open) openSettings();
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
      if (gen === panelGeneration && dialog.open) closePanel();
      toast("资料源设置已保存"); await restartView();
    }, "正在保存…");
  });
  const credit = el("div", "", "credit");
  credit.append(link("TMDB", "https://www.themoviedb.org"),
    el("p", "This product uses the TMDB API but is not endorsed or certified by TMDB."));
  content.append(form, credit);
}
byId("close-panel").addEventListener("click", closePanel);
dialog.addEventListener("close", () => {
  if (dialog.open) return;
  ++panelGeneration; byId("panel-content").replaceChildren(); byId("panel-status").textContent = "";
});
