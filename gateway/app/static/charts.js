// Two small SVG charts: lines over time, and bars. Every value is also in a table on the page.

export function h(tag, props = {}, ...children) {
  const el = document.createElement(tag);
  for (const [key, value] of Object.entries(props)) {
    if (key.startsWith("on")) el.addEventListener(key.slice(2), value);
    else if (key in el) el[key] = value;
    else el.setAttribute(key, value);
  }
  // Strings become text nodes, so names from the database can never run as HTML.
  el.append(...children.flat().filter((c) => c !== null && c !== undefined && c !== false));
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
export function lineChart({ title, times, series, format, timeLabel }) {
  const [W, H, left, right, top, bottom] = [560, 220, 68, 12, 12, 28];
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
  return h("section", { className: "card" }, h("h2", {}, title), legend, svg);
}

// rows: [{name, value, detail: [[value, label]]}]
export function barChart({ title, rows, format }) {
  const [W, left, right, band] = [560, 150, 80, 30];
  const max = Math.max(...rows.map((r) => r.value)) || 1;
  const height = rows.length * band;
  const svg = s("svg", { viewBox: `0 0 ${W} ${height}`, role: "img", "aria-label": title });
  svg.append(s("line", { x1: left, x2: left, y1: 0, y2: height, stroke: "var(--line)" }));
  rows.forEach((row, i) => {
    const width = Math.max(1, ((W - left - right) * row.value) / max);
    const top = i * band + 7;
    const r = Math.min(4, width);
    const end = left + width;
    const name = row.name.length > 20 ? `${row.name.slice(0, 19)}…` : row.name;
    const group = s("g", { tabindex: 0, "aria-label": `${row.name}: ${format(row.value)}` },
      s("rect", { x: 0, y: i * band, width: W, height: band, fill: "transparent" }),
      s("text", { x: left - 8, y: top + 12, "text-anchor": "end" }, name),
      s("path", {
        d: `M${left},${top}H${end - r}q${r},0 ${r},${r}V${top + 16 - r}q0,${r} ${-r},${r}H${left}Z`,
        fill: "var(--series-1)",
      }),
      s("text", { x: end + 8, y: top + 12, class: "value" }, format(row.value)),
    );
    for (const type of ["pointermove", "focus"]) {
      group.addEventListener(type, (event) => showTip(event, row.name, row.detail));
    }
    for (const type of ["pointerleave", "blur"]) group.addEventListener(type, hideTip);
    svg.append(group);
  });
  const empty = rows.length === 0 && h("p", { className: "note" }, "Nothing in this period.");
  return h("section", { className: "card" }, h("h2", {}, title), empty || h("div", { className: "bars" }, svg));
}
