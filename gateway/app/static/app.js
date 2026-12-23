import { colored, columnChart, h, lineChart, totalLine } from "./charts.js";
import { icon } from "./icons.js";

const $ = (id) => document.getElementById(id);
let me = { can_edit: false, models: [] };

// ---- Talking to the gateway ----

async function call(path, body) {
  const response = await fetch(path, {
    method: body ? "POST" : "GET",
    headers: { Authorization: `Bearer ${sessionStorage.getItem("token")}` },
    body: body && JSON.stringify(body),
  });
  const data = await response.json().catch(() => ({}));
  if (!response.ok) {
    const error = new Error(data.error?.message || `The server answered ${response.status}.`);
    error.status = response.status;
    throw error;
  }
  return data;
}
const api = (path, body) => call(`/api/admin/${path}`, body);

// ---- Formatting ----

const ms = (v) => (v === null ? "–" : v >= 10000 ? `${(v / 1000).toFixed(1)} s` : `${Math.round(v).toLocaleString()} ms`);
const inr = (v) => (v === null ? "–" : v === 0 ? "₹0" : `₹${v < 1 ? v.toPrecision(2) : v.toFixed(2)}`);
const share = (part, whole) => (whole ? `${((100 * part) / whole).toFixed(1)}%` : "–");
const when = (t) => new Date(t).toLocaleString([], { day: "numeric", month: "short", hour: "2-digit", minute: "2-digit" });

function table(columns, rows, onOpen) {
  // columns: [title, row => value, "num" | "wrap"?]
  const cell = (tag, kind, value) => h(tag, { className: kind || "" }, value ?? "–");
  return h("div", { className: "scroll" }, h("table", {},
    h("thead", {}, h("tr", {}, columns.map(([title, , kind]) => cell("th", kind, title)))),
    h("tbody", {}, rows.map((row) => {
      const tr = h("tr", {}, columns.map(([, value, kind]) => cell("td", kind, value(row))));
      if (onOpen) {
        tr.className = "open";
        tr.tabIndex = 0;
        tr.addEventListener("click", () => onOpen(row, tr));
        tr.addEventListener("keydown", (e) => e.key === "Enter" && onOpen(row, tr));
      }
      return tr;
    })),
  ));
}
const card = (title, ...content) => h("section", { className: "card" }, h("h2", {}, title), content);
const note = (text) => h("p", { className: "note" }, text);

function select(label, options, value, onchange) {
  const box = h("select", { onchange: () => onchange?.(box.value) },
    options.map(([v, text]) => h("option", { value: v }, text)));
  box.value = value;
  return [h("label", {}, label, box), box];
}

// A button that shows what went wrong beside it.
function action(text, run) {
  const message = h("span", { role: "status" });
  const button = h("button", {
    type: "button",
    disabled: !me.can_edit,
    title: me.can_edit ? "" : "This login can only look",
    onclick: async () => {
      button.disabled = true;
      message.className = "note";
      message.textContent = "Working…";
      try {
        message.textContent = (await run()) || "Done.";
      } catch (error) {
        message.className = "error";
        message.textContent = error.message;
      }
      button.disabled = false;
    },
  }, text);
  return h("span", {}, button, " ", message);
}

// ---- Overview ----

let hours = 24;
const PERIODS = [[1, "Hour"], [24, "Day"], [168, "Week"], [720, "Month"]];
const COLORS = ["var(--series-2)", "var(--series-1)", "var(--series-3)"];
const ON_COLOR = ["#1a0a04", "#ffffff", "#101a02"];
const OTHER = "var(--series-4)";

// A few buttons where one is pressed.
const picks = (label, options, value, onpick) => h("div", { className: "picks", role: "group", ariaLabel: label },
  options.map(([v, text]) => h("button", { ariaPressed: String(v === value), onclick: () => onpick(v) }, text)));
const head = (title, about, side) => h("div", { className: "head" }, h("div", {}, h("h2", {}, title), about && note(about)), side);

function plate(data, timeLabel) {
  const t = data.total;
  let sum = 0;
  const adding = data.steps.map((x) => (sum += x.cost_inr));
  const each = t.requests ? t.cost_inr / t.requests : null;
  return h("section", { className: "plate wide" },
    h("p", {}, `Spent in the last ${{ 1: "hour", 24: "24 hours", 168: "7 days", 720: "30 days" }[hours]}`),
    h("div", { className: "figure" }, h("small", {}, "₹"), inr(t.cost_inr).slice(1)),
    h("p", {}, h("b", {}, t.requests.toLocaleString()), " requests, ", h("b", {}, inr(each)), " each on average"),
    h("p", {}, h("b", {}, t.tokens.toLocaleString()), " tokens"),
    totalLine({ times: data.steps.map((x) => x.start), values: adding, format: inr, timeLabel }));
}

// The busiest models as a stack of cards. Pressing one brings it to the front.
function modelCards(data) {
  const models = data.models.slice(0, 3);
  let order = models.map((_, i) => i).reverse();
  const cards = models.map((m, i) => {
    const button = colored("button", COLORS[i],
      h("span", { className: "name" }, h("span", {}, m.name.split("/").at(-1)), h("span", {}, `${m.requests.toLocaleString()} requests`)),
      h("span", { className: "figure" }, ms(m.p50_ms)),
      h("span", { className: "foot" }, `typical answer time · ${inr(m.cost_inr)} spent`));
    button.style.setProperty("--on-c", ON_COLOR[i]);
    button.addEventListener("click", () => {
      order = [...order.filter((x) => x !== i), i];
      place();
    });
    return button;
  });
  const place = () => order.forEach((i, at) => {
    cards[i].style.setProperty("--at", at);
    cards[i].style.setProperty("--behind", order.length - 1 - at);
    cards[i].style.zIndex = at;
    cards[i].ariaPressed = String(at === order.length - 1);
  });
  place();
  return h("section", { className: "card slim" },
    head("Models", models.length > 1 && "Press a card to bring it forward"),
    models.length ? h("div", { className: "stack" }, cards) : note("No answers in this period."),
    data.caps.map((c) => {
      const bar = h("i");
      bar.style.width = `${Math.min(100, (100 * c.spent_usd) / c.cap_usd)}%`;
      return h("div", {},
        h("div", { className: "between" }, h("span", {}, `Total spent on ${c.provider}`),
          h("span", {}, h("b", {}, `$${c.spent_usd.toFixed(c.spent_usd < 1 ? 4 : 2)}`), ` of $${c.cap_usd.toFixed(2)}`)),
        h("div", { className: "meter" }, bar));
    }));
}

function spendByTeam(teams) {
  const top = teams.slice(0, 3).map((x, i) => ({ ...x, color: COLORS[i] }));
  const rest = teams.slice(3);
  if (rest.length) {
    const sum = (key) => rest.reduce((total, x) => total + x[key], 0);
    top.push({ name: rest.length === 1 ? rest[0].name : `${rest.length} other teams`, color: OTHER, cost_inr: sum("cost_inr"), requests: sum("requests") });
  }
  const total = top.reduce((sum, x) => sum + x.cost_inr, 0);
  const bar = h("div", { className: "split" }, top.filter((x) => x.cost_inr).map((x) => {
    const part = colored("i", x.color);
    part.style.width = `${(100 * x.cost_inr) / total}%`;
    return part;
  }));
  const swatch = (color) => {
    const el = colored("i", color);
    el.className = "swatch";
    return el;
  };
  return h("section", { className: "card slim" }, h("h2", {}, "Spend by team"),
    h("p", { className: "figure big" }, inr(total)), bar,
    h("ul", { className: "list" }, top.map((x) => h("li", {}, swatch(x.color), h("span", { className: "grow", title: x.name }, x.name),
      note(`${x.requests.toLocaleString()} requests`), h("b", { className: "figure" }, inr(x.cost_inr))))),
    top.length === 0 && note("Nothing in this period."));
}

function latest(traces) {
  return h("section", { className: "card wide" },
    head("Latest requests", "", h("a", { href: "#Requests", className: "note" }, "All requests")),
    h("ul", { className: "list" }, traces.slice(0, 6).map((t) => {
      const ok = t.status === "ok";
      const badge = colored("span", ok ? "var(--raised)" : "var(--series-2)", icon(ok ? (t.cache_hit ? "cached" : "ok") : "problem"));
      badge.className = "badge";
      badge.style.setProperty("--on-c", ok ? "var(--ink)" : "#1a0a04");
      const facts = [t.team, t.cache_hit && "from the cache", t.fell_back && "switched provider", when(t.created_at)];
      return h("li", {}, badge,
        h("span", { className: "grow" }, ok ? t.model.split("/").at(-1) : (t.error_code || "client left").replaceAll("_", " "), h("div", { className: "note" }, facts.filter(Boolean).join(" · "))),
        h("b", { className: "figure" }, ms(t.latency_ms)));
    })),
    traces.length === 0 && note("No requests yet."));
}

async function overview() {
  const [data, { traces }] = await Promise.all([api(`metrics?hours=${hours}`), api("traces")]);
  const t = data.total;
  const times = data.steps.map((x) => x.start);
  const timeLabel = hours <= 24 ? (x) => new Date(x).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" }) : when;
  const tile = (label, value, hint) => h("div", { className: "card" }, note(label), h("div", { className: "figure" }, value), note(hint));
  const parts = [
    { name: "Answered", color: "var(--series-1)", values: data.steps.map((x) => x.requests - x.refused - x.failed) },
    { name: "Refused", color: OTHER, values: data.steps.map((x) => x.refused) },
    { name: "Failed", color: "var(--series-2)", values: data.steps.map((x) => x.failed) },
  ];
  const keys = h("dl", { className: "keys" }, parts.map((part) => {
    const swatch = colored("i", part.color);
    swatch.className = "swatch";
    return h("div", {}, h("dt", {}, swatch, part.name), h("dd", { className: "figure" }, part.values.reduce((a, b) => a + b, 0).toLocaleString()));
  }));
  const columns = (first) => [
    [first, (x) => x.name],
    ["Requests", (x) => x.requests.toLocaleString(), "num"],
    ["Refused", (x) => x.refused.toLocaleString(), "num"],
    ["Error rate", (x) => share(x.failed, x.requests - x.refused), "num"],
    ["p50", (x) => ms(x.p50_ms), "num"],
    ["p95", (x) => ms(x.p95_ms), "num"],
    ["Tokens", (x) => x.tokens.toLocaleString(), "num"],
    ["Spend", (x) => inr(x.cost_inr), "num"],
  ];
  return [
    picks("Period", PERIODS, hours, (v) => {
      hours = v;
      show();
    }),
    h("div", { className: "pair" }, plate(data, timeLabel), modelCards(data)),
    h("div", { className: "tiles" },
      tile("Latency p50", ms(t.p50_ms), "half are faster"),
      tile("Latency p95", ms(t.p95_ms), "95% are faster"),
      tile("Error rate", share(t.failed, t.requests - t.refused), `${t.failed.toLocaleString()} failed`),
      tile("Cache hit rate", share(t.cache_hits, t.cache_lookups), `${t.cache_hits} of ${t.cache_lookups} lookups`),
      tile("Switched provider", t.fell_back.toLocaleString(), "saved by fallback"),
    ),
    h("div", { className: "pair" },
      h("section", { className: "card wide" }, head("Requests", "Refused means a limit or rule said no", keys), columnChart({ times, parts, timeLabel })),
      spendByTeam(data.teams)),
    h("div", { className: "pair" },
      latest(traces),
      lineChart({
        title: "Latency", times, timeLabel, format: ms, className: "slim", size: [400, 270],
        series: [
          { name: "p50", color: "var(--series-1)", values: data.steps.map((x) => x.p50_ms) },
          { name: "p95", color: "var(--series-2)", values: data.steps.map((x) => x.p95_ms) },
        ],
      })),
    card("All teams", table(columns("Team"), data.teams)),
    card("All models", table(columns("Model"), data.models)),
  ];
}

// ---- Requests ----

const filter = { team: "", only: "all", find: "" };

const status = (t) => h("span", { className: `state${t.status === "ok" ? "" : " bad"}` }, t.status === "ok" ? "ok" : t.error_code || "client left");

function traceDetail(t) {
  const fact = (label, value) => h("div", { className: "field" }, label, h("span", {}, value ?? "–"));
  return h("div", { className: "card" },
    h("div", { className: "row" },
      fact("Trace id", t.id),
      fact("Routing policy", t.policy),
      fact("Asked for", t.requested_model),
      fact("First token", ms(t.first_token_ms)),
      fact("Prompt", t.prompt_name && `${t.prompt_name} v${t.prompt_version}`),
      fact("Hidden details", Object.entries(t.redactions).map(([k, n]) => `${n} ${k}`).join(", ") || "none"),
      fact("Token count", t.prompt_tokens === null ? null : t.usage_estimated ? "estimated" : "from the provider"),
    ),
    h("h2", {}, "Provider calls"),
    t.calls.length === 0 ? note(t.cache_hit ? "None. The answer came from the cache." : "None. The request was refused first.") : table([
      ["Purpose", (c) => c.purpose?.replace("_", " ") || "answer"],
      ["Provider", (c) => c.provider],
      ["Model", (c) => c.model],
      ["Time", (c) => ms(c.ms), "num"],
      ["Result", (c) => h("span", { className: `state${c.error ? " bad" : ""}` }, c.error || "ok")],
    ], t.calls),
  );
}

async function requests() {
  const [data, { teams }] = await Promise.all([api(`traces?${new URLSearchParams(filter)}`), api("teams")]);
  const set = (key) => (value) => {
    filter[key] = value;
    show();
  };
  const [team] = select("Team", [["", "All teams"], ...teams.map((t) => [t.name, t.name])], filter.team, set("team"));
  const only = picks("Show", [["all", "Everything"], ["problems", "Errors and refusals"], ["fell_back", "Switched provider"], ["cached", "Cache hits"]], filter.only, set("only"));
  const find = h("input", { value: filter.find, placeholder: "Paste an id", onchange: () => set("find")(find.value) });
  return [
    only,
    h("div", { className: "row" }, team, h("label", {}, "Trace id", find), h("button", { className: "quiet", onclick: show }, "Refresh")),
    card("Latest requests", note("Select a request to see each provider call. Prompts and replies are never stored."),
      data.traces.length === 0 ? note("No requests match.") : table([
        ["Time", (t) => when(t.created_at)],
        ["Team", (t) => t.team],
        ["Status", status],
        ["Model", (t) => t.model],
        ["Notes", (t) => [t.cache_hit && "cached", t.fell_back && "switched provider", t.streamed && "stream"].filter(Boolean).join(", ")],
        ["Tokens", (t) => t.prompt_tokens === null ? "–" : (t.prompt_tokens + t.completion_tokens).toLocaleString(), "num"],
        ["Cost", (t) => inr(t.cost_inr), "num"],
        ["Latency", (t) => ms(t.latency_ms), "num"],
      ], data.traces, (t, tr) => {
        const open = tr.nextSibling?.classList?.contains("detail");
        if (open) return tr.nextSibling.remove();
        tr.after(h("tr", { className: "detail" }, h("td", { colSpan: 8 }, traceDetail(t))));
      })),
  ];
}

// ---- Prompts and evals ----

let teamId = null;

async function teamPicker() {
  const { teams } = await api("teams");
  if (!teams.some((t) => t.id === teamId)) teamId = teams[0]?.id ?? null;
  const [picker] = select("Team", teams.map((t) => [t.id, t.name]), teamId, (v) => {
    teamId = Number(v);
    show();
  });
  return picker;
}

function evalResult(run) {
  const columns = run.summary.map((x) => [x.version, x.model]);
  const items = [...new Set(run.results.map((r) => r.item))];
  const find = (item, [version, model]) => run.results.find((r) => r.item === item && r.version === version && r.model === model);
  return h("div", {},
    run.status === "failed" && h("p", { className: "error" }, "This run stopped before it finished."),
    table([
      ["Version", (x) => `v${x.version}`],
      ["Model", (x) => x.model],
      ["Accuracy", (x) => share(x.accuracy, 1), "num"],
      ["p50", (x) => ms(x.p50_ms), "num"],
      ["p95", (x) => ms(x.p95_ms), "num"],
      ["Cost", (x) => inr(x.cost_inr), "num"],
      ["Failed calls", (x) => x.errors, "num"],
    ], run.summary),
    h("details", {}, h("summary", {}, "Every answer"), table([
      ["Item", (item) => item + 1],
      ...columns.map((c) => [`v${c[0]} on ${c[1]}`, (item) => {
        const r = find(item, c);
        return r && h("span", { className: `state${r.passed ? "" : " bad"}` }, r.error || r.output);
      }, "wrap"]),
    ], items)),
  );
}

async function prompts() {
  const picker = await teamPicker();
  if (teamId === null) return [card("Prompts", note("Create a team first."))];
  const base = `teams/${teamId}`;
  const [{ prompts }, { datasets }, { evals }] = await Promise.all([api(`${base}/prompts`), api(`${base}/datasets`), api(`${base}/evals`)]);

  const name = h("input", { placeholder: "is-refund" });
  const system = h("textarea", { placeholder: "Optional system message" });
  const user = h("textarea", { placeholder: "Is this a refund request? {{text}}" });
  const why = h("input", { placeholder: "What changed" });
  const editor = h("details", { className: "card" }, h("summary", {}, "Write a new version"),
    note("Use {{name}} for a variable. The first version goes live at once. Later ones wait until you promote them."),
    h("div", { className: "row" }, h("label", {}, "Prompt name", name), h("label", {}, "Note", why)),
    h("label", { className: "field" }, "System message", system),
    h("label", { className: "field" }, "User message", user),
    action("Save version", async () => {
      const messages = [];
      if (system.value.trim()) messages.push({ role: "system", content: system.value });
      if (user.value.trim()) messages.push({ role: "user", content: user.value });
      await api(`${base}/prompts`, { name: name.value, messages, note: why.value });
      show();
    }));

  const cards = prompts.map((p) => card(p.name, table([
    ["Version", (v) => `v${v.version}`],
    ["", (v) => v.version === p.live_version
      ? h("span", { className: "state" }, "live")
      : action("Make live", async () => {
        await api(`${base}/prompts/${encodeURIComponent(p.name)}/promote`, { version: v.version });
        show();
      })],
    ["Messages", (v) => h("pre", {}, v.messages.map((m) => `${m.role}: ${m.content}`).join("\n")), "wrap"],
    ["Note", (v) => v.note, "wrap"],
    ["Saved", (v) => when(v.created_at)],
    ["", (v) => h("button", {
      className: "quiet",
      onclick: () => {
        const of = (role) => v.messages.find((m) => m.role === role)?.content || "";
        [name.value, system.value, user.value] = [p.name, of("system"), of("user")];
        editor.open = true;
        editor.scrollIntoView();
      },
    }, "Edit as new")],
  ], p.versions)));

  const evalCard = card("Compare versions", note("Every version answers every item on every model. A failed call counts as a wrong answer."));
  if (prompts.length && datasets.length) {
    const [promptLabel, promptBox] = select("Prompt", prompts.map((p) => [p.name, p.name]), prompts[0].name);
    const [dataLabel, dataBox] = select("Dataset", datasets.map((d) => [d.name, `${d.name} (${d.items.length} items, ${d.grader})`]), datasets[0].name);
    const versions = h("input", { value: "1, 2", size: 8 });
    const models = me.models.map((m) => h("input", { type: "checkbox", value: m, checked: true }));
    evalCard.append(h("div", { className: "row" }, promptLabel, dataLabel, h("label", {}, "Versions", versions),
      models.map((box) => h("span", {}, box, ` ${box.value}`)),
      action("Run", async () => {
        const { id } = await api(`${base}/evals`, {
          prompt: promptBox.value,
          dataset: dataBox.value,
          versions: versions.value.split(",").map(Number),
          models: models.filter((b) => b.checked).map((b) => b.value),
        });
        show();
        return `Run ${id} started.`;
      })));
  } else evalCard.append(note("You need a prompt and a dataset. Datasets are added through the API, as the README shows."));
  if (evals.length) {
    evalCard.append(table([
      ["Run", (e) => e.id],
      ["Prompt", (e) => `${e.prompt} ${e.versions.map((v) => `v${v}`).join(", ")}`],
      ["Dataset", (e) => e.dataset],
      ["Models", (e) => e.models.join(", "), "wrap"],
      ["Status", (e) => h("span", { className: `state${{ running: " wait", failed: " bad" }[e.status] || ""}` }, e.status)],
      ["Started", (e) => when(e.created_at)],
    ], evals, async (e, tr) => {
      if (tr.nextSibling?.classList?.contains("detail")) return tr.nextSibling.remove();
      const run = await api(`${base}/evals/${e.id}`);
      tr.after(h("tr", { className: "detail" }, h("td", { colSpan: 6 }, evalResult(run))));
    }));
  }
  return [h("div", { className: "row" }, picker), evalCard, ...cards, editor];
}

// ---- Experiments ----

async function experiments() {
  const picker = await teamPicker();
  if (teamId === null) return [card("Experiments", note("Create a team first."))];
  const base = `teams/${teamId}/experiments`;
  const { experiments } = await api(base);
  const running = experiments.some((e) => !e.ended_at);

  const models = me.models.map((m) => [m, m]);
  const [kindLabel, kind] = select("Kind", [["ab", "A/B: split real answers"], ["shadow", "Shadow: copy in the background"]], "ab", (v) => (aLabel.hidden = v === "shadow"));
  const [aLabel, a] = select("Model A", models, me.models[0]);
  const [bLabel, b] = select("Model B", models, me.models[1] ?? me.models[0]);
  const percent = h("input", { type: "number", min: 1, max: 100, value: 50 });
  const start = card("New experiment",
    note("A/B gives some callers model B and the rest model A. Shadow sends everyone the normal answer, and only measures model B. The team pays for both. Requests that name a model do not take part."),
    running ? note("Stop the running experiment to start another.") : h("div", { className: "row" }, kindLabel, aLabel, bLabel, h("label", {}, "Percent to model B", percent),
      action("Start", async () => {
        await api(base, { kind: kind.value, model_a: a.value, model_b: b.value, percent: Number(percent.value) });
        show();
      })));

  const cards = experiments.map((e) => {
    const shadow = e.kind === "shadow";
    const few = e.results.length < 2 || e.results.some((r) => r.requests < 100);
    return card(shadow ? `Shadow: ${e.model_b}` : `A/B: ${e.model_a} or ${e.model_b}`,
      h("p", {}, h("span", { className: `state${e.ended_at ? " wait" : ""}` }, e.ended_at ? `ended ${when(e.ended_at)}` : "running"),
        ` · started ${when(e.created_at)} · ${e.percent}% ${shadow ? "copied to" : "sent to"} model B `,
        !e.ended_at && action("Stop", async () => {
          await api(`${base}/${e.id}/stop`, {});
          show();
        })),
      e.results.length === 0 ? note("No requests yet.") : table([
        ["Variant", (r) => (r.variant === "b" ? `B: ${e.model_b}` : shadow ? "A: normal routing" : `A: ${e.model_a}`)],
        ["Requests", (r) => r.requests.toLocaleString(), "num"],
        ["Error rate", (r) => share(r.failed, r.requests - r.refused), "num"],
        ["Switched provider", (r) => r.fell_back, "num"],
        ["p50", (r) => ms(r.p50_ms), "num"],
        ["p95", (r) => ms(r.p95_ms), "num"],
        ["Cost per answer", (r) => inr(r.cost_inr), "num"],
        shadow ? ["Similar to A", (r) => (r.similarity === null ? "–" : `${r.similarity.toFixed(2)} over ${r.compared}`), "num"]
          : ["Rated good", (r) => (r.ratings ? `${share(r.good, r.ratings)} of ${r.ratings}` : "–"), "num"],
      ], e.results),
      e.results.length > 0 && few && note("Fewer than 100 requests on a side, so a small difference may be chance."));
  });
  return [h("div", { className: "row" }, picker), start, ...cards];
}

// ---- Teams ----

async function teams() {
  const data = await api("teams");
  const limit = (v, unit) => (v === null ? "none" : `${v.toLocaleString()}${unit}`);
  const input = (label, props) => {
    const box = h("input", props);
    return [h("label", {}, label, box), box];
  };
  const [nameLabel, name] = input("Name", { required: true });
  const [rpmLabel, rpm] = input("Requests per minute", { type: "number", min: 1 });
  const [budgetLabel, budget] = input("Monthly budget in ₹", { type: "number", min: 0, step: "any" });
  const [topicsLabel, topics] = input("Blocked topics, with commas", {});
  const [policyLabel, policy] = select("Routing", [["cheapest", "Cheapest"], ["fastest", "Fastest"], ["best_quality", "Best quality"]], "cheapest");
  const key = h("p", {});
  return [
    card("Teams", table([
      ["Name", (t) => t.name],
      ["Routing", (t) => t.routing_policy.replace("_", " ")],
      ["Requests per minute", (t) => limit(t.rpm, ""), "num"],
      ["Monthly budget", (t) => (t.budget_inr === null ? "none" : inr(t.budget_inr)), "num"],
      ["Token budget", (t) => limit(t.token_budget, ""), "num"],
      ["Blocked topics", (t) => t.blocked_topics.join(", ") || "none", "wrap"],
      ["Cache", (t) => (t.cache_ttl_seconds ? `${t.cache_threshold.toFixed(2)} for ${t.cache_ttl_seconds / 60} min` : "off")],
    ], data.teams), note("Test teams made through /api/eval/team are not listed.")),
    card("New team", h("div", { className: "row" }, nameLabel, policyLabel, rpmLabel, budgetLabel, topicsLabel),
      h("p", {}), action("Create team", async () => {
        const created = await api("teams", {
          name: name.value,
          routing_policy: policy.value,
          rpm: rpm.value ? Number(rpm.value) : null,
          budget_inr: budget.value ? Number(budget.value) : null,
          blocked_topics: topics.value.split(",").map((t) => t.trim()).filter(Boolean),
        });
        key.replaceChildren("API key, shown only once: ", h("code", {}, created.api_key));
      }), key),
  ];
}

// ---- Refund agent ----

const chat = { session: null, turns: [] };

async function agent() {
  const { orders } = await call("/api/agent/orders");
  const box = h("input", { placeholder: "My biryani came cold. Order ORD-1001", size: 50, required: true });
  const send = h("button", {}, "Send");
  const problem = h("span", { className: "error", role: "alert" });
  const log = h("div", { className: "chat" });
  const draw = () => log.replaceChildren(...chat.turns.flatMap((t) => [
    h("div", { className: "me" }, t.message),
    h("div", { className: "them" },
      t.steps.map((x) => note(`${x.tool.replace("_", " ")} ${JSON.stringify(x.arguments)} → ${JSON.stringify(x.result)}`)),
      h("p", {}, t.reply),
      h("div", { className: "note" }, "Model calls: ", t.model_calls.map((c, i) => [i ? ", " : "", h("a", {
        href: "#Requests",
        onclick: () => Object.assign(filter, { team: "", only: "all", find: c.trace_id }),
      }, `${c.provider} ${c.trace_id.slice(0, 8)}`)]).flat())),
  ]));
  draw();
  const form = h("form", {
    className: "row",
    onsubmit: async (event) => {
      event.preventDefault();
      send.disabled = true;
      send.textContent = "Thinking…";
      problem.textContent = "";
      try {
        const message = box.value;
        const answer = await call("/api/agent/refund", { message, session_id: chat.session });
        chat.session = answer.session_id;
        chat.turns.push({ message, ...answer });
        box.value = "";
        draw();
      } catch (error) {
        problem.textContent = error.message;
      }
      send.disabled = false;
      send.textContent = "Send";
    },
  }, box, send, h("button", {
    type: "button", className: "quiet",
    onclick: () => {
      Object.assign(chat, { session: null, turns: [] });
      draw();
    },
  }, "Start again"), problem);
  return [
    card("Refund agent", note("Ask for a refund on one of the orders below. The rules are checked in code, not by the model."), log, form),
    card("Mock orders", table([
      ["Order", (o) => o.id],
      ["Customer", (o) => o.customer],
      ["Items", (o) => o.items, "wrap"],
      ["Paid", (o) => `₹${o.amount_inr.toLocaleString()}`, "num"],
      ["Status", (o) => o.status + (o.delivered_days_ago === null ? "" : ` ${["today", "yesterday"][o.delivered_days_ago] ?? `${o.delivered_days_ago} days ago`}`)],
    ], orders)),
  ];
}

// ---- Pages and sign-in ----

const PAGES = { Overview: overview, Requests: requests, Prompts: prompts, Experiments: experiments, Teams: teams, "Refund agent": agent };
const ABOUT = {
  Overview: "Spend, speed and errors across every team",
  Requests: "Each request and every provider call behind it",
  Prompts: "Saved prompt versions and how they score",
  Experiments: "Two models compared on real traffic",
  Teams: "Budgets, limits and rules",
  "Refund agent": "A support agent that uses this gateway",
};
let newest = 0;
let shown = "";

async function show() {
  const wanted = decodeURIComponent(location.hash.slice(1));
  const name = wanted in PAGES ? wanted : "Overview";
  $("tabs").replaceChildren(...Object.keys(PAGES).map((page) => {
    const tab = h("button", { onclick: () => (location.hash = page) }, icon(page), h("span", { className: "label" }, page));
    if (page === name) tab.setAttribute("aria-current", "page");
    return tab;
  }));
  $("title").textContent = name;
  $("subtitle").textContent = ABOUT[name];
  $("page").classList.add("stale"); // the old content stays until the new one is ready
  const turn = ++newest;
  let content;
  try {
    content = await PAGES[name]();
  } catch (error) {
    if (error.status === 401) return signOut("Please sign in again.");
    content = [card("This page could not load", h("p", { className: "error" }, error.message))];
  }
  if (turn !== newest) return; // a newer page was opened meanwhile
  $("page").replaceChildren(...content);
  $("page").classList.remove("stale");
  $("page").classList.toggle("enter", name !== shown); // panels move only when the page changes
  if (name !== shown) scrollTo(0, 0);
  shown = name;
}

function signOut(message = "") {
  sessionStorage.removeItem("token");
  $("app").hidden = true;
  $("login").hidden = false;
  $("login-error").textContent = message;
}

async function start() {
  if (!sessionStorage.getItem("token")) return signOut();
  try {
    me = await api("me");
  } catch (error) {
    return signOut(error.status === 401 ? "That token is not right." : error.message);
  }
  $("login").hidden = true;
  $("app").hidden = false;
  $("who").replaceChildren(h("b", {}, me.can_edit ? "Admin" : "View only"), me.can_edit ? "Can change everything" : "Can look at everything");
  show();
}

$("login").addEventListener("submit", (event) => {
  event.preventDefault();
  sessionStorage.setItem("token", $("token").value.trim());
  $("token").value = "";
  start();
});
$("sign-out").append(icon("out"), h("span", { className: "label" }, "Sign out"));
$("sign-out").addEventListener("click", () => signOut());

// The look follows the device until someone picks one here.
const root = document.documentElement;
root.dataset.theme = localStorage.getItem("theme") ?? "";
$("theme").append(icon("theme"));
$("theme").addEventListener("click", () => {
  const dark = root.dataset.theme ? root.dataset.theme === "dark" : matchMedia("(prefers-color-scheme: dark)").matches;
  root.dataset.theme = dark ? "light" : "dark";
  localStorage.setItem("theme", root.dataset.theme);
});
addEventListener("hashchange", show);
start();
