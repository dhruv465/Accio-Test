// Small line icons, drawn on a 24 by 24 grid.
import { h } from "./charts.js";

const SHAPES = {
  Overview: '<path d="M4 11 12 4l8 7v9h-5v-6H9v6H4z"/>',
  Requests: '<path d="M4 8h15l-4-4M20 16H5l4 4"/>',
  Prompts: '<path d="M5 4h14v12H11l-4 4v-4H5zM9 9h6M9 12h4"/>',
  Experiments: '<path d="M12 21v-7M12 14 5 7M12 14l7-7M5 12V7h5M14 7h5v5"/>',
  Teams: '<circle cx="9" cy="8" r="3.5"/><path d="M3 20c0-4 2.500-6 6-6s6 2 6 6M16 5a3.500 3.500 0 0 1 0 6.500M18 14.500c2 .8 3 2.700 3 5.500"/>',
  "Refund agent": '<path d="M9 14 4 9l5-5M4 9h10a6 6 0 0 1 0 12h-3"/>',
  ok: '<path d="m5 12.500 4.500 4.500L19 7.500"/>',
  cached: '<path d="M13 3 5 14h6l-1 7 9-12h-6.500z"/>',
  problem: '<path d="M12 6v7M12 17.500v.1"/>',
  refused: '<path d="M6 12h12"/>',
  wait: '<circle cx="12" cy="12" r="8"/><path d="M12 8v4l3 2"/>',
  paused: '<path d="M9 7v10M15 7v10"/>',
  down: '<path d="m7 10 5 5 5-5"/>',
  refresh: '<path d="M19 12a7 7 0 1 1-2-5l2 2M19 4v5h-5"/>',
  search: '<circle cx="11" cy="11" r="6"/><path d="m16 16 4 4"/>',
  run: '<path d="M8 5v14l11-7z"/>',
  stop: '<path d="M7 7h10v10H7z"/>',
  plus: '<path d="M12 5v14M5 12h14"/>',
  edit: '<path d="M5 19v-4L15 5l4 4L9 19z"/>',
  send: '<path d="M12 19V5M6 11l6-6 6 6"/>',
  theme: '<circle cx="12" cy="12" r="8"/><path d="M12 4a8 8 0 0 1 0 16z" fill="currentColor"/>',
  out: '<path d="M10 4H5v16h5M15 8l4 4-4 4M19 12H9"/>',
};

export const icon = (name) => h("span", {
  className: "icon",
  ariaHidden: "true",
  innerHTML: `<svg viewBox="0 0 24 24">${SHAPES[name]}</svg>`, // fixed text from this file only
});
