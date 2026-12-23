// Two small SVG charts: lines over time, and bars. Every value is also in a table on the page.

export function h(tag, props = {}, ...children) {
  const el = document.createElement(tag);
  for (const [key, value] of Object.entries(props)) {
    if (key.startsWith("on")) el.addEventListener(key.slice(2), value);
    else if (key in el) el[key] = value;
    else el.setAttribute(key, value);
  }
  // Strings become text nodes, so names from the database can never run as HTML.
  el.append(...children.flat(Infinity).filter((c) => c !== null && c !== undefined && c !== false));
  return el;
}

function s(tag, props = {}, ...children) {
  const el = document.createElementNS("http://www.w3.org/2000/svg", tag);
  for (const [key, value] of Object.entries(props)) el.setAttribute(key, value);
  el.append(...children);
  return el;
}

const tip = document.getElementById("tip");

function showTip(event, title, rows) {
  tip.replaceChildren(
    h("div", { className: "note" }, title),
    ...rows.map(([value, label]) => h("div", {}, h("b", {}, value), label)),
  );
  tip.hidden = false;
  const box = event.currentTarget.getBoundingClientRect();
  const x = event.clientX || box.left + box.width / 2;
  const y = event.clientY || box.top;
  tip.style.left = `${Math.min(x + 12, innerWidth - tip.offsetWidth - 8)}px`;
  tip.style.top = `${Math.max(8, y - tip.offsetHeight - 12)}px`;
}
const hideTip = () => (tip.hidden = true);

function niceMax(value) {
  if (value <= 0) return 1;
  const unit = 10 ** Math.floor(Math.log10(value));
  return [1, 2, 4, 5, 10].map((n) => n * unit).find((n) => n >= value);
}

// series: [{name, color, values}], one value per time. null leaves a gap in the line.
export function lineChart({ title, times, series, format, timeLabel, className = "", size = [560, 220] }) {
  const [W, H] = size;
  const [left, right, top, bottom] = [68, 12, 12, 28];
  const max = niceMax(Math.max(0, ...series.flatMap((x) => x.values.map((v) => v ?? 0))));
  const x = (i) => left + ((W - left - right) * i) / Math.max(1, times.length - 1);
  const y = (v) => H - bottom - ((H - top - bottom) * v) / max;
  const svg = s("svg", { viewBox: `0 0 ${W} ${H}`, role: "img", "aria-label": title });
  for (const part of [0, 0.5, 1]) {
    const v = max * part;
    svg.append(
      s("line", { x1: left, x2: W - right, y1: y(v), y2: y(v), stroke: "var(--line)" }),
      s("text", { x: left - 8, y: y(v) + 4, "text-anchor": "end" }, format(v)),
    );
  }
  for (const i of [0, Math.floor(times.length / 2), times.length - 1]) {
    const anchor = i === 0 ? "start" : i === times.length - 1 ? "end" : "middle";
    svg.append(s("text", { x: x(i), y: H - 8, "text-anchor": anchor }, timeLabel(times[i])));
  }
  for (const { values, color } of series) {
    let path = "";
    values.forEach((v, i) => {
      if (v === null) return;
      const joined = i > 0 && values[i - 1] !== null;
      path += `${joined ? "L" : "M"}${x(i)},${y(v)}`;
      const alone = !joined && (values[i + 1] ?? null) === null;
      if (alone) svg.append(s("circle", { cx: x(i), cy: y(v), r: 4, fill: color }));
    });
    svg.append(
      s("path", { d: path, fill: "none", stroke: color, "stroke-width": 2, "stroke-linejoin": "round" }),
    );
  }
  const hair = s("line", { y1: top, y2: H - bottom, stroke: "var(--ink-2)", visibility: "hidden" });
  svg.append(hair);
  const step = (W - left - right) / Math.max(1, times.length - 1);
  times.forEach((time, i) => {
    const rows = series.map((x) => [x.values[i] === null ? "no data" : format(x.values[i]), x.name]);
    const area = s("rect", {
      x: x(i) - step / 2, y: top, width: step, height: H - top - bottom, fill: "transparent",
    });
    area.addEventListener("pointermove", (event) => {
      hair.setAttribute("x1", x(i));
      hair.setAttribute("x2", x(i));
      hair.setAttribute("visibility", "visible");
      showTip(event, timeLabel(time), rows);
    });
    area.addEventListener("pointerleave", () => {
      hair.setAttribute("visibility", "hidden");
      hideTip();
    });
    svg.append(area);
  });
  const legend = series.length > 1 && h("div", { className: "legend" }, series.map((x) => {
    const key = h("i");
    key.style.background = x.color;
    return h("span", {}, key, x.name);
  }));
  return h("section", { className: `card ${className}` }, h("h2", {}, title), legend, svg);
}

// One column per time, made of parts stacked from the bottom up.
// parts: [{name, color, values}], in the order they are listed in the tooltip.
export function columnChart({ times, parts, timeLabel }) {
  const totals = times.map((_, i) => parts.reduce((sum, part) => sum + part.values[i], 0));
  const max = Math.max(1, ...totals);
  const columns = times.map((time, i) => {
    const column = h("div", { tabIndex: 0, role: "img", ariaLabel: `${timeLabel(time)}: ${totals[i]}` },
      [...parts].reverse().filter((part) => part.values[i]).map((part) => {
        const bar = colored("i", part.color);
        bar.style.height = `${(100 * part.values[i]) / max}%`;
        return bar;
      }));
    const rows = parts.map((part) => [part.values[i].toLocaleString(), part.name]);
    for (const type of ["pointermove", "focus"]) column.addEventListener(type, (event) => showTip(event, timeLabel(time), rows));
    for (const type of ["pointerleave", "blur"]) column.addEventListener(type, hideTip);
    return column;
  });
  return h("div", {}, h("div", { className: "columns" }, columns),
    h("div", { className: "ends" }, [0, Math.floor(times.length / 2), times.length - 1].map((i) => h("span", {}, timeLabel(times[i])))));
}

// Spend adding up. It only goes up, because it adds up what was spent.
export function totalLine({ times, values, format, timeLabel }) {
  const [W, H] = [600, 120];
  const max = values.at(-1) || 1;
  const x = (i) => 6 + ((W - 14) * i) / (values.length - 1);
  const y = (v) => H - 18 - ((H - 32) * v) / max;
  const path = values.map((v, i) => (i ? `H${x(i)}V${y(v)}` : `M${x(0)},${y(v)}`)).join("");
  const svg = s("svg", { viewBox: `0 0 ${W} ${H}`, preserveAspectRatio: "none", role: "img", "aria-label": "Spend adding up over time" },
    s("path", { d: path, fill: "none", stroke: "currentColor", "stroke-width": 2, "vector-effect": "non-scaling-stroke" }),
    // A dot at the end: a line of no length with round ends, so stretching the chart keeps it round.
    s("path", { d: `M${x(values.length - 1)},${y(values.at(-1))}h0`, stroke: "currentColor", "stroke-width": 12, "stroke-linecap": "round", "vector-effect": "non-scaling-stroke" }));
  svg.addEventListener("pointermove", (event) => {
    const box = svg.getBoundingClientRect();
    const i = Math.round(((event.clientX - box.left) / box.width) * (values.length - 1));
    const at = Math.min(values.length - 1, Math.max(0, i));
    showTip(event, `By ${timeLabel(times[at])}`, [[format(values[at]), "spent"]]);
  });
  svg.addEventListener("pointerleave", hideTip);
  return svg;
}

export function colored(tag, color, ...children) {
  const el = h(tag, {}, ...children);
  el.style.setProperty("--c", color);
  return el;
}
