import { api, reloadPosters, shortMeta, sourceNames, state, toast } from "./library";
import { action, button, dialog, closePanel, el, openSettings, panel, panelGeneration } from "./panel";

function posterPanel(title) {
  const content = panel(title);
  if (!state.hidden) return content;
  content.append(el("p","已隐藏封面和预览。请先点击主窗口顶部的眼睛图标恢复显示。","hint"));
}
export function managePoster(f) {
  const content = posterPanel("管理封面");
  if (!content) return;
  const gen = panelGeneration;
  const save = async (route, body) => {
    await api("posters/"+route, {id:f.id, ...body});
    await reloadPosters();
    if (gen === panelGeneration) closePanel();
    toast(route === "reset" ? "已恢复默认封面" : "封面已保存到本机片库");
  };
  const picker = el("input");
  picker.hidden = true;
  picker.type = "file";
  picker.accept = "image/jpeg,image/png,image/webp";
  picker.onchange = () => {
    const file = picker.files[0];
    picker.value = "";
    if (!file) return;
    action(async () => {
      if (file.size > 8*1024*1024) throw new Error("请选择不超过 8 MB 的图片。");
      const image = await new Promise((resolve,reject) => {
        const reader = new FileReader();
        reader.onload = () => resolve(reader.result);
        reader.onerror = () => reject(new Error("图片读取失败。"));
        reader.readAsDataURL(file);
      });
      const img = new Image();
      img.src = image;
      try { await img.decode(); } catch { throw new Error("无法读取这张图片。"); }
      await save("upload",{image});
    },"正在保存封面…");
  };
  const controls = el("div","","actions");
  controls.append(picker, button("选择本地图片", () => picker.click(), "primary"));
  if (f.art) controls.append(button("恢复默认", () => action(() => save("reset"),"正在恢复…")));
  content.append(el("strong",f.name),controls,
    el("p","支持 JPG、PNG、WebP，最大 8 MB。只保存到帧选，不改动原文件。","hint"),
    el("h3","在线查找海报","detail-heading"));
  const enabled = ["tpdb","tmdb"].filter(s => state.configured[s]);
  if (!enabled.length) {
    content.append(el("p","配置资料源后，可按番号或片名查找并确认海报。","hint"),
      button("设置资料源",openSettings));
    return;
  }
  const form = el("form","","input-row"), source = el("select","","small-btn");
  source.setAttribute("aria-label","海报来源");
  for (const s of enabled) source.add(new Option(sourceNames[s],s));
  const query = el("input");
  query.placeholder = "输入番号或片名";
  query.setAttribute("aria-label",query.placeholder);
  query.maxLength = 200;
  query.required = true;
  query.value = f.code || "";
  const results = el("div");
  form.append(source, query, el("button","查找","small-btn"));
  content.append(form,el("p","仅将输入的搜索词发送给所选资料源。","hint"),results);
  form.onsubmit = e => {
    e.preventDefault();
    results.replaceChildren();
    action(async () => {
      const {works} = await api("online",{source:source.value,q:query.value.trim()});
      if (gen !== panelGeneration) return;
      const choices = works.filter(w => w.poster);
      if (!choices.length) results.append(el("p","没有找到海报，请换个搜索词。","hint"));
      for (const work of choices) {
        const row = el("div","","poster-result"), details = el("div");
        const preview = el("div","加载中…","candidate-image");
        const use = button("使用这张海报", () => action(() => save("select",{work}),"正在保存…"));
        use.disabled = true;
        details.append(el("strong",work.title),el("p",shortMeta(work),"hint"),
          el("p",work.people?.join("、"),"hint"),use);
        row.append(preview,details);
        results.append(row);
        const observer = new IntersectionObserver(async entries => {
          if (!entries.some(entry => entry.isIntersecting)) return;
          observer.disconnect();
          try {
            const image = new Image();
            image.alt = work.title;
            image.src = (await api("posters/preview",{url:work.poster})).url;
            await image.decode();
            preview.replaceChildren(image);
            use.disabled = false;
          } catch { preview.textContent = "图片不可用"; }
        });
        observer.observe(preview);
      }
    },"正在查找海报…");
  };
}

export function openPosters() {
  const content = posterPanel("封面管理");
  if (!content) return;
  const gen = panelGeneration;
  const current = () => gen === panelGeneration && dialog.open;
  action(async () => {
    const {eligible,repeated,total,covered} = await api("posters/plan");
    if (!current()) return;
    const stats = el("div","","poster-stats");
    for (const [label,n] of [["已有图片",covered],["可按番号查找",eligible.length],
      ["番号重复",repeated.length],["无番号",total-covered-eligible.length-repeated.length]]) {
      const item = el("div");
      item.append(el("strong",n),el("span",label));
      stats.append(item);
    }
    const status = el("p","","hint"), review = el("div");
    status.setAttribute("role","status");
    function addReview(f) {
      const row = el("div","","poster-review");
      row.append(el("span", f.name), button("手动选择",()=>managePoster(f)));
      review.append(row);
    }
    repeated.forEach(addReview);
    const start = button("开始按番号匹配",run,"primary");
    start.disabled = !state.configured.tpdb || !eligible.length;
    const controls = el("div","","actions");
    controls.append(start);
    if (!state.configured.tpdb) controls.append(button("配置 ThePornDB", openSettings));
    content.append(stats,el("p","缺少图片时，卡片会尝试显示片中预览。点片名 → 管理封面，可单独选图。","hint"),
      el("h3","批量匹配海报","detail-heading"),
      el("p","开始后只向 ThePornDB 发送不重复的番号，逐个查询。仅保存唯一且番号一致的结果，保留已有图片。关闭窗口后停止后续查询。","hint"),
      controls,status,el("h3","需手动确认","detail-heading"),review);
    if (!repeated.length) review.append(el("p","暂无待确认作品","hint"));
    async function run() {
      start.disabled = true;
      let saved = 0, done = 0;
      try {
        for (const f of eligible) {
          if (!current()) return;
          status.textContent = "正在查询 " + (done+1) + " / " + eligible.length + " · 已保存 " + saved;
          const result = await api("posters/auto",{id:f.id});
          if (result.saved) saved++;
          else {
            review.querySelector(".hint")?.remove();
            addReview(f);
          }
          done++;
          if (done < eligible.length && current()) await new Promise(r => setTimeout(r, 800));
        }
        status.textContent = "已查询 " + done + " 部，保存 " + saved + " 张，其余请手动确认。";
      } catch (e) { status.textContent = "已暂停，已保存 " + saved + " 张。" + e.message; }
      finally {
        if (current()) controls.replaceChildren(button("重新统计",openPosters));
        if (saved) await reloadPosters().catch(e=>toast(e.message));
      }
    }
  },"正在统计片库…");
}
