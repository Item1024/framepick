"use strict";

const glyphs = {
  poster:"M5 3h14v18H5zM9 7h6M5 17l5-5 3 3 2-2 4 4",
  eye:"M2 12Q12 -3 22 12Q12 27 2 12ZM15 12a3 3 0 1 1-6 0 3 3 0 1 1 6 0",
  hiddenEye:"M3 3l18 18M9 5q7-2 13 7l-3 4M5 8l-3 4q6 9 13 7M9 10a3 3 0 0 0 5 5",
  library: "M5 3h14q2 0 2 2v14q0 2-2 2H5q-2 0-2-2V5q0-2 2-2ZM7 3v18M17 3v18M3 8h4m10 0h4M3 16h4m10 0h4M7 12h10",
  heart: "M12 21 3.8 13A5.8 5.8 0 0 1 12 4.9 5.8 5.8 0 0 1 20.2 13Z",
  clock: "M3 11a9 9 0 1 1 2 7M3 5v6h5m4-4v5l3 2",
  users: "M14 8a4 4 0 1 1-8 0 4 4 0 0 1 8 0ZM3 20a7 6 0 0 1 14 0M17 5a3.5 3.5 0 0 1 0 6.5M19 15q3 1 3 5",
  folder: "M3 7a2 2 0 0 1 2-2h5l2 2h7q2 0 2 2v9q0 2-2 2H5q-2 0-2-2ZM3 10h18",
  folderEdit: "M10 19H5q-2 0-2-2V6q0-2 2-2h5l2 2h7q2 0 2 2v2m-8 8 6-6 2 2-6 6h-2Z",
  copy: "M9 3h10q2 0 2 2v10q0 1-1 1M5 8h9q2 0 2 2v9q0 2-2 2H5q-2 0-2-2v-9q0-2 2-2Z",
  pulse: "M2 12h5l3-8 4 16 3-8h5",
  compress: "M3 4h18M3 20h18M3 12h6m-3-3 3 3-3 3m15-3h-6m3-3-3 3 3 3",
  split: "M9 4H5q-2 0-2 2v12q0 2 2 2h4m6 0h4q2 0 2-2V6q0-2-2-2h-4m-3-2v20",
  settings: "M4 7h7m4 0h5M4 17h3m4 0h9M15 7a2 2 0 1 1-4 0 2 2 0 0 1 4 0ZM11 17a2 2 0 1 1-4 0 2 2 0 0 1 4 0Z",
  search: "M17 10.5a6.8 6.8 0 1 1-13.6 0 6.8 6.8 0 0 1 13.6 0ZM15.5 15.5 21 21",
  filter: "M3 6h18M6 12h12M9 18h6", sort:"M5 4v16m-3-3 3 3 3-3M11 6h10m-10 6h7m-7 6h4",
  grid:"M4 4h6v6H4zM14 4h6v6h-6zM4 14h6v6H4zM14 14h6v6h-6z",
  list:"M4 5h1m4 0h12M4 12h1m4 0h12M4 19h1m4 0h12",
  plus:"M5 12h14M12 5v14", menu:"M3 5h18M3 12h18M3 19h18", close:"m6 6 12 12M6 18 18 6",
  play:"M7 4 20 12 7 20Z", chevron:"m8 6 6 6-6 6"
};
function icon(name) {
  const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
  const path = document.createElementNS(svg.namespaceURI, "path");
  svg.setAttribute("viewBox", "0 0 24 24");
  svg.setAttribute("aria-hidden", "true");
  svg.classList.add("icon", name);
  path.setAttribute("d", glyphs[name]);
  svg.append(path);
  return svg;
}
document.querySelectorAll("[data-icon]").forEach(n => n.prepend(icon(n.dataset.icon)));
