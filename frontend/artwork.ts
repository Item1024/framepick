import { api, primaryFile, state, type Work } from "./library";

// Limit simultaneous video seeks. Off-screen cards never hold a decoder.
const pending = new Set<HTMLElement>();
const loaders = new Map<HTMLElement, (signal: AbortSignal) => Promise<void>>();
const active = new Map<HTMLElement, AbortController>();
let loading = 0;
function release(node: HTMLElement) {
  pending.delete(node);
  active.get(node)?.abort();
  active.delete(node);
  node.replaceChildren();
}
const observer = new IntersectionObserver(entries => {
  for (const entry of entries) {
    const node = entry.target as HTMLElement;
    if (entry.isIntersecting && loaders.has(node)) pending.add(node);
    else release(node);
  }
  drain();
});
function drain() {
  while (loading < 2 && pending.size) {
    const node = pending.values().next().value!;
    pending.delete(node);
    const load = loaders.get(node);
    if (!load || active.has(node) || state.hidden) continue;
    const controller = new AbortController();
    active.set(node,controller);
    loading++;
    load(controller.signal).finally(() => { loading--; drain(); });
  }
}
function frame(node: HTMLElement, url: string, signal: AbortSignal) {
  return new Promise<void>(resolve => {
    const video = document.createElement("video");
    video.preload = "metadata";
    video.muted = video.playsInline = video.hidden = true;
    const timeout = setTimeout(() => finish(false),10000);
    function finish(ok: boolean) {
      clearTimeout(timeout);
      video.onloadedmetadata = video.onseeked = video.onerror = null;
      if (ok) video.hidden = false;
      else {
        video.removeAttribute("src");
        video.load();
        video.remove();
      }
      resolve();
    }
    signal.addEventListener("abort", () => finish(false), {once:true});
    video.onloadedmetadata = () => { video.currentTime = Math.min(video.duration * .12,90); };
    video.onseeked = () => finish(true);
    video.onerror = () => finish(false);
    node.append(video);
    video.src = url;
  });
}
export function observe(node: HTMLElement, work: Work, remote: boolean) {
  const f = primaryFile(work);
  loaders.set(node,async signal => {
    const local = f?.art || (f?.cover && f.online);
    if (local || (work.poster && remote)) {
      try {
        const {url} = await (local ? api<{url:string}>("cover",{id:f.id})
          : api<{url:string}>("posters/preview",{url:work.poster}));
        if (signal.aborted) return;
        const image = new Image();
        image.alt = "";
        image.src = url;
        await image.decode();
        if (!signal.aborted) node.append(image);
        return;
      } catch { /* Fall back to a frame when a cover is unavailable. */ }
    }
    if (!signal.aborted && f?.online && state.preview && /\.(mp4|m4v|mov|webm)$/i.test(f.name)) {
      await frame(node,state.preview + f.id,signal);
    }
  });
  observer.observe(node);
  return () => {
    observer.unobserve(node);
    loaders.delete(node);
    release(node);
  };
}
