import { createApp } from "vue";
import App from "./App.vue";
import { browse, refreshState, view, toast } from "./library";

createApp(App).mount("#app");
window.addEventListener("playback-error", () => {
  const error = "mpv 播放失败，请检查文件或硬盘连接。";
  if (document.querySelector<HTMLDialogElement>("#panel")?.open) {
    document.getElementById("panel-status")!.textContent = error;
  } else toast(error);
});

const starting = view.value;
refreshState().then(() => {
  if (starting === view.value) return browse();
}).catch(error => { view.value.errors.local = error.message; });
