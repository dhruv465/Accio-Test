import { colored, columnChart, h, lineChart, totalLine } from "./charts.js";
import { icon } from "./icons.js";

const $ = (id) => document.getElementById(id);
let me = { can_edit: false, playground: null, models: [] };
// The view-only login may change one team, the playground.
const mayChange = (team) => me.can_edit || (team !== null && team === me.playground);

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
    h("thead", {}, h("tr", {}, columns.map(([title, , kind]) => cell("th", kind, title)), onOpen && h("th"))),
    h("tbody", {}, rows.map((row) => {
      const tr = h("tr", {}, columns.map(([, value, kind]) => cell("td", kind, value(row))));
      if (onOpen) {
        // Pressing a row opens its details in a new row below it. Pressing again closes them.
        const toggle = async () => {
          if (tr.ariaExpanded === "true") tr.nextSibling.remove();
          else tr.after(h("tr", { className: "detail" }, h("td", { colSpan: columns.length + 1 }, await onOpen(row))));
          tr.ariaExpanded = String(tr.ariaExpanded !== "true");
        };
        Object.assign(tr, { className: "open", tabIndex: 0, ariaExpanded: "false" });
        tr.append(h("td", { className: "arrow" }, icon("down")));
        tr.addEventListener("click", toggle);
        tr.addEventListener("keydown", (e) => e.key === "Enter" && toggle());
      }
      return tr;
    })),
  ));
}
const card = (title, ...content) => h("section", { className: "card" }, h("h2", {}, title), content);
const note = (text) => h("p", { className: "note" }, text);
const empty = (text) => h("p", { className: "empty" }, icon("wait"), text);
const field = (label, control) => h("label", { className: "field" }, label, control);
// How something is doing: an icon and a word, so it never depends on colour alone.
const state = (kind, text) => h("span", { className: `state ${kind}` }, icon(kind), text);

function select(label, options, value, onchange) {
  const box = h("select", { onchange: () => onchange?.(box.value) },
    options.map(([v, text]) => h("option", { value: v }, text)));
  box.value = value;
  return [field(label, box), box];
}

// A button that shows what went wrong beside it.
function action(text, name, run, team = teamId) {
  const message = h("span", { role: "status" });
  const button = h("button", {
    type: "button",
    disabled: !mayChange(team),
    title: mayChange(team) ? "" : "This login can only change the playground team",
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
  }, icon(name), text);
  return h("span", { className: "action" }, button, message);
}

// ---- Overview ----

let hours = 24;
const PERIODS = [[1, "Hour"], [24, "Day"], [168, "Week"], [720, "Month"]];
// Blue, green and violet name things. Orange is kept for problems, so it always means one.
const COLORS = ["var(--series-1)", "var(--series-2)", "var(--series-3)"];
const ON_COLOR = ["#ffffff", "#101a02", "#ffffff"];
const OTHER = "var(--series-4)";
const PROBLEM = "var(--problem)";

// A few buttons where one is pressed.
const picks = (label, options, value, onpick) => h("div", { className: "picks", role: "group", ariaLabel: label },
  options.map(([v, text]) => h("button", { ariaPressed: String(v === value), onclick: () => onpick(v) }, text)));
const head = (title, about, side) => h("div", { className: "head" }, h("div", {}, h("h2", {}, title), about && note(about)), side);

const lastPeriod = () => `in the last ${{ 1: "hour", 24: "24 hours", 168: "7 days", 720: "30 days" }[hours]}`;

const PROVIDER_STATES = {
  working: ["ok", "Working"],
  unused: ["wait", "Not used in this period"],
  failing: ["problem", "Last call failed"],
  paused: ["paused", "Paused after repeated failures"],
  spent: ["paused", "Spending limit reached"],
};

// The plate answers the first question about a gateway: is everything working?
function health(data) {
  const { requests, refused, failed } = data.total;
  const asked = requests - refused;
  const count = (...states) => data.providers.filter((p) => states.includes(p.state)).length;
  const down = count("failing", "paused", "spent");
  const all = data.providers.length;
  const title = all === 0 ? "No provider is set up" : down === 0 ? (count("unused") ? "No provider has a problem" : "All providers are working") : `${down} of ${all} providers ${down === 1 ? "has" : "have"} a problem`;
  return h("section", { className: "plate wide" },
    h("p", { className: "now" }, state(down || !all ? "problem" : "ok", title)),
    h("div", { className: "figure" }, share(asked - failed, asked)),
    h("p", {}, asked ? `of ${asked.toLocaleString()} requests answered ${lastPeriod()}` : `No requests ${lastPeriod()}`),
    h("ul", { className: "providers" }, data.providers.map((p) => {
      const [kind, text] = PROVIDER_STATES[p.state];
      return h("li", {}, h("b", {}, p.name), state(kind, text),
        h("span", {}, p.calls ? `${share(p.calls - p.failed, p.calls)} of ${p.calls.toLocaleString()} calls worked` : ""),
        h("span", {}, p.p50_ms === null ? "" : `${ms(p.p50_ms)} typical`));
    })));
}

function spend(data, timeLabel) {
  const t = data.total;
  let sum = 0;
  const adding = data.steps.map((x) => (sum += x.cost_inr));
  return h("section", { className: "card slim spend" },
    head("Spend", lastPeriod().replace("in", "In")),
    h("p", { className: "figure big" }, inr(t.cost_inr)),
    note(`${inr(t.requests ? t.cost_inr / t.requests : null)} for each request, ${t.tokens.toLocaleString()} tokens`),
    totalLine({ times: data.steps.map((x) => x.start), values: adding, format: inr, timeLabel }),
    data.caps.map((c) => {
      const bar = h("i");
      bar.style.width = `${Math.min(100, (100 * c.spent_usd) / c.cap_usd)}%`;
      return h("div", {},
        h("div", { className: "between" }, h("span", {}, `Total spent on ${c.provider}`),
          h("span", {}, h("b", {}, `$${c.spent_usd.toFixed(c.spent_usd < 1 ? 4 : 2)}`), ` of $${c.cap_usd.toFixed(2)}`)),
        h("div", { className: "meter" }, bar));
    }));
}

// The busiest models side by side, with the same four numbers for each.
function modelCards(data) {
  const fact = (label, value) => h("div", {}, h("dt", {}, label), h("dd", {}, value));
  return h("section", { className: "card" }, head("Models", "The busiest three. The table below lists them all."),
    data.models.length === 0 && empty("No answers in this period."),
    h("div", { className: "models" }, data.models.slice(0, 3).map((m, i) => {
      const el = colored("article", COLORS[i],
        h("div", { className: "name" }, h("span", {}, m.name.split("/").at(-1)), h("span", {}, `${m.requests.toLocaleString()} requests`)),
        h("div", { className: "figure" }, ms(m.p50_ms)),
        h("div", {}, "typical answer time"),
        h("dl", {}, fact("Slowest 5%", ms(m.p95_ms)), fact("Error rate", share(m.failed, m.requests - m.refused)),
          fact("Per request", inr(m.requests ? m.cost_inr / m.requests : null))));
      el.style.setProperty("--on-c", ON_COLOR[i]);
      return el;
    })));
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
    top.length === 0 && empty("Nothing in this period."));
}

function latest(traces) {
  return h("section", { className: "card wide" },
    head("Latest requests", "", h("a", { href: "#Requests", className: "note" }, "All requests")),
    h("ul", { className: "list" }, traces.slice(0, 6).map((t) => {
      const ok = t.status === "ok";
      const fine = ok || t.refused;
      const badge = colored("span", fine ? "var(--raised)" : PROBLEM, icon(ok ? (t.cache_hit ? "cached" : "ok") : t.refused ? "refused" : "problem"));
      badge.className = "badge";
      badge.style.setProperty("--on-c", fine ? "var(--ink)" : "#1a0a04");
      const facts = [t.team, t.cache_hit && "from the cache", t.fell_back && "switched provider", when(t.created_at)];
      return h("li", {}, badge,
        h("span", { className: "grow" }, ok ? t.model.split("/").at(-1) : (t.error_code || "client left").replaceAll("_", " "), h("div", { className: "note" }, facts.filter(Boolean).join(" · "))),
        h("b", { className: "figure" }, ms(t.latency_ms)));
    })),
    traces.length === 0 && empty("No requests yet."));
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
    { name: "Failed", color: PROBLEM, values: data.steps.map((x) => x.failed) },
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
    h("div", { className: "pair" }, health(data), spend(data, timeLabel)),
    h("div", { className: "tiles" },
      tile("Latency p50", ms(t.p50_ms), "half are faster"),
      tile("Latency p95", ms(t.p95_ms), "95% are faster"),
      tile("Error rate", share(t.failed, t.requests - t.refused), `${t.failed.toLocaleString()} failed`),
      tile("Cache hit rate", share(t.cache_hits, t.cache_lookups), `${t.cache_hits} of ${t.cache_lookups} lookups`),
      tile("Switched provider", t.fell_back.toLocaleString(), "saved by fallback"),
    ),
    modelCards(data),
    h("div", { className: "pair" },
      h("section", { className: "card wide" }, head("Requests", "Refused means a limit or rule said no", keys), columnChart({ times, parts, timeLabel })),
      spendByTeam(data.teams)),
    h("div", { className: "pair" },
      latest(traces),
      lineChart({
        title: "Latency", times, timeLabel, format: ms, className: "slim", size: [400, 270],
        series: [
          { name: "p50", color: "var(--series-1)", values: data.steps.map((x) => x.p50_ms) },
          { name: "p95", color: "var(--ink)", values: data.steps.map((x) => x.p95_ms) },
        ],
      })),
    card("All teams", table(columns("Team"), data.teams)),
    card("All models", table(columns("Model"), data.models)),
  ];
}

// ---- Requests ----

const filter = { team: "", only: "all", find: "" };

const status = (t) => (t.status === "ok" ? state("ok", "ok") : state(t.refused ? "refused" : "problem", (t.error_code || "client left").replaceAll("_", " ")));

function traceDetail(t) {
  const fact = (label, value) => h("div", { className: "field" }, label, h("span", {}, value ?? "–"));
  return h("div", { className: "inset" },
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
      ["Result", (c) => state(c.skipped ? "paused" : c.error ? "problem" : "ok", c.error || "ok")],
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
  const find = h("input", { type: "search", value: filter.find, placeholder: "Paste an id", onchange: () => set("find")(find.value) });
  return [
    only,
    h("div", { className: "row" }, team, field("Trace id", find), h("button", { className: "quiet", onclick: show }, icon("refresh"), "Refresh")),
    card("Latest requests", note("Select a request to see each provider call. Prompts and replies are never stored."),
      data.traces.length === 0 ? empty("No requests match.") : table([
        ["Time", (t) => when(t.created_at)],
        ["Team", (t) => t.team],
        ["Status", status],
        ["Model", (t) => t.model],
        ["Notes", (t) => [t.cache_hit && "cached", t.fell_back && "switched provider", t.streamed && "stream"].filter(Boolean).join(", ")],
        ["Tokens", (t) => t.prompt_tokens === null ? "–" : (t.prompt_tokens + t.completion_tokens).toLocaleString(), "num"],
        ["Cost", (t) => inr(t.cost_inr), "num"],
        ["Latency", (t) => ms(t.latency_ms), "num"],
      ], data.traces, traceDetail)),
  ];
}

// ---- Prompts and evals ----

let teamId = null;

async function teamPicker() {
  const { teams } = await api("teams");
  if (!teams.some((t) => t.id === teamId)) teamId = teams.find((t) => t.id === me.playground && !me.can_edit)?.id ?? teams[0]?.id ?? null;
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
  return h("div", { className: "inset" },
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
    h("details", {}, h("summary", {}, icon("down"), "Every answer"), table([
      ["Item", (item) => item + 1],
      ...columns.map((c) => [`v${c[0]} on ${c[1]}`, (item) => {
        const r = find(item, c);
        return r && state(r.passed ? "ok" : "problem", r.error || r.output);
      }, "wrap"]),
    ], items)),
  );
}

async function prompts() {
  const picker = await teamPicker();
  if (teamId === null) return [card("Prompts", empty("Create a team first."))];
  const base = `teams/${teamId}`;
  const [{ prompts }, { datasets }, { evals }] = await Promise.all([api(`${base}/prompts`), api(`${base}/datasets`), api(`${base}/evals`)]);

  const name = h("input", { placeholder: "is-refund" });
  const system = h("textarea", { placeholder: "Optional system message" });
  const user = h("textarea", { placeholder: "Is this a refund request? {{text}}" });
  const why = h("input", { placeholder: "What changed" });
  const editor = h("details", { className: "card" }, h("summary", {}, icon("down"), "Write a new version"),
    note("Use {{name}} for a variable. The first version goes live at once. Later ones wait until you promote them."),
    h("div", { className: "form" }, field("Prompt name", name), field("Note", why)),
    h("div", { className: "form two" }, field("System message", system), field("User message", user)),
    action("Save version", "ok", async () => {
      const messages = [];
      if (system.value.trim()) messages.push({ role: "system", content: system.value });
      if (user.value.trim()) messages.push({ role: "user", content: user.value });
      await api(`${base}/prompts`, { name: name.value, messages, note: why.value });
      show();
    }));

  const cards = prompts.map((p) => card(p.name, table([
    ["Version", (v) => `v${v.version}`],
    ["", (v) => v.version === p.live_version
      ? state("ok", "live")
      : action("Make live", "send", async () => {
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
    }, icon("edit"), "Edit as new")],
  ], p.versions)));

  const evalCard = card("Compare versions", note("Every version answers every item on every model. A failed call counts as a wrong answer."));
  if (prompts.length && datasets.length) {
    const [promptLabel, promptBox] = select("Prompt", prompts.map((p) => [p.name, p.name]), prompts[0].name);
    const [dataLabel, dataBox] = select("Dataset", datasets.map((d) => [d.name, `${d.name} (${d.items.length} items, ${d.grader})`]), datasets[0].name);
    const versions = h("input", { value: "1, 2", placeholder: "1, 2" });
    const models = me.models.map((m) => h("input", { type: "checkbox", value: m, checked: true }));
    evalCard.append(h("div", { className: "form" }, promptLabel, dataLabel, field("Versions", versions)),
      h("div", { className: "field", role: "group", ariaLabel: "Models" }, "Models",
        h("div", { className: "chips" }, models.map((box) => h("label", {}, box, box.value)))),
      action("Run", "run", async () => {
        const { id } = await api(`${base}/evals`, {
          prompt: promptBox.value,
          dataset: dataBox.value,
          versions: versions.value.split(",").map(Number),
          models: models.filter((b) => b.checked).map((b) => b.value),
        });
        show();
        return `Run ${id} started.`;
      }));
  } else evalCard.append(empty("You need a prompt and a dataset. Datasets are added through the API, as the README shows."));
  if (evals.length) {
    evalCard.append(table([
      ["Run", (e) => e.id],
      ["Prompt", (e) => `${e.prompt} ${e.versions.map((v) => `v${v}`).join(", ")}`],
      ["Dataset", (e) => e.dataset],
      ["Models", (e) => e.models.join(", "), "wrap"],
      ["Status", (e) => state({ running: "wait", failed: "problem" }[e.status] ?? "ok", e.status)],
      ["Started", (e) => when(e.created_at)],
    ], evals, async (e) => evalResult(await api(`${base}/evals/${e.id}`))));
  }
  return [h("div", { className: "row" }, picker), evalCard, ...cards, editor];
}

// ---- Experiments ----

async function experiments() {
  const picker = await teamPicker();
  if (teamId === null) return [card("Experiments", empty("Create a team first."))];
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
    running ? empty("Stop the running experiment to start another.") : [
      h("div", { className: "form" }, kindLabel, aLabel, bLabel, field("Percent to model B", percent)),
      action("Start", "run", async () => {
        await api(base, { kind: kind.value, model_a: a.value, model_b: b.value, percent: Number(percent.value) });
        show();
      })]);

  const cards = experiments.map((e) => {
    const shadow = e.kind === "shadow";
    const few = e.results.length < 2 || e.results.some((r) => r.requests < 100);
    const about = `Started ${when(e.created_at)}${e.ended_at ? `, ended ${when(e.ended_at)}` : ""}. ${e.percent}% ${shadow ? "copied to" : "sent to"} model B.`;
    return h("section", { className: "card" },
      head(shadow ? `Shadow: ${e.model_b}` : `A/B: ${e.model_a} or ${e.model_b}`, about,
        e.ended_at ? state("wait", "ended") : h("div", { className: "row" }, state("ok", "running"), action("Stop", "stop", async () => {
          await api(`${base}/${e.id}/stop`, {});
          show();
        }))),
      e.results.length === 0 ? empty("No requests yet.") : table([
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

// The settings of a team, for a new one or an existing one.
function teamForm(t = {}) {
  const box = (value, props) => h("input", { value: value ?? "", ...props });
  const [policyLabel, policy] = select("Routing", [["cheapest", "Cheapest"], ["fastest", "Fastest"], ["best_quality", "Best quality"]], t.routing_policy ?? "cheapest");
  const rpm = box(t.rpm, { type: "number", min: 1 });
  const budget = box(t.budget_inr, { type: "number", min: 0, step: "any" });
  const tokens = box(t.token_budget, { type: "number", min: 0 });
  const topics = box(t.blocked_topics?.join(", "));
  const people = h("input", { type: "checkbox", checked: Boolean(t.hide_people) });
  const optional = (input) => (input.value ? Number(input.value) : null);
  return {
    fields: [policyLabel, field("Requests per minute, per key", rpm), field("Monthly budget in ₹", budget), field("Monthly token budget", tokens), field("Blocked topics, with commas", topics)],
    people: [
      h("div", { className: "chips" }, h("label", {}, people, "Hide names and postal addresses")),
      note("Phone numbers, emails, Aadhaar and PAN are always hidden. Hiding names too means the assistant cannot use the customer's name. An empty limit means no limit."),
    ],
    read: () => ({
      routing_policy: policy.value,
      rpm: optional(rpm),
      budget_inr: optional(budget),
      token_budget: optional(tokens),
      blocked_topics: topics.value.split(",").map((x) => x.trim()).filter(Boolean),
      hide_people: people.checked,
    }),
  };
}

const newKey = () => h("p", { className: "secret", hidden: true });
function showKey(place, key) {
  place.replaceChildren("API key, shown only once", h("code", {}, key));
  place.hidden = false;
}

async function teamDetails(t) {
  const form = teamForm(t);
  const place = newKey();
  const keys = h("div");
  const draw = async () => keys.replaceChildren(table([
    ["Key", (k) => `${k.key_prefix}…`],
    ["Made", (k) => when(k.created_at)],
    ["", (k) => (k.revoked_at ? state("wait", `revoked ${when(k.revoked_at)}`) : action("Revoke", "stop", async () => {
      await api(`teams/${t.id}/keys/${k.id}/revoke`, {});
      await draw();
    }, t.id))],
  ], (await api(`teams/${t.id}/keys`)).keys));
  await draw();
  return h("div", { className: "inset settings" },
    h("div", { className: "form" }, form.fields), form.people,
    action("Save settings", "ok", async () => {
      await api(`teams/${t.id}`, form.read());
      return "Saved. The next request uses these settings.";
    }, t.id),
    keys, action("Add a key", "plus", async () => {
      showKey(place, (await api(`teams/${t.id}/keys`, {})).api_key);
      await draw();
    }, t.id), place);
}

async function teams() {
  const data = await api("teams");
  const limit = (v) => (v === null ? "none" : v.toLocaleString());
  const name = h("input", { required: true });
  const form = teamForm();
  const place = newKey();
  return [
    card("Teams", note("Open a team to change its settings and keys."), table([
      ["Name", (t) => t.name],
      ["Routing", (t) => t.routing_policy.replace("_", " ")],
      ["Requests per minute", (t) => limit(t.rpm), "num"],
      ["Monthly budget", (t) => (t.budget_inr === null ? "none" : inr(t.budget_inr)), "num"],
      ["Token budget", (t) => limit(t.token_budget), "num"],
      ["Blocked topics", (t) => t.blocked_topics.join(", ") || "none", "wrap"],
      ["Names", (t) => (t.hide_people ? "hidden" : "kept")],
      ["Cache", (t) => (t.cache_ttl_seconds ? `${t.cache_threshold.toFixed(2)} for ${t.cache_ttl_seconds / 60} min` : "off")],
    ], data.teams, teamDetails), note("Test teams made through /api/eval/team are not listed.")),
    card("New team", h("div", { className: "form" }, field("Name", name), form.fields), form.people,
      action("Create team", "plus", async () => {
        showKey(place, (await api("teams", { name: name.value, ...form.read() })).api_key);
      }, null), place),
  ];
}

// ---- Refund agent ----

const chat = { session: null, turns: [] };

async function agent() {
  const { orders } = await call("/api/agent/orders");
  const box = h("input", { placeholder: "My biryani came cold. Order ORD-1001", required: true, ariaLabel: "Your message" });
  const send = h("button", {}, icon("send"), "Send");
  const problem = h("span", { className: "error", role: "alert" });
  const log = h("div", { className: "chat" });
  const draw = () => log.replaceChildren(...chat.turns.flatMap((t) => [
    h("div", { className: "me" }, t.message),
    h("div", { className: "them" },
      t.steps.map((x) => h("div", { className: "step" }, state(x.result.error ? "refused" : "ok", x.tool.replace("_", " ")),
        h("code", {}, `${JSON.stringify(x.arguments)} → ${JSON.stringify(x.result)}`))),
      h("p", {}, t.reply),
      h("div", { className: "note" }, "Model calls: ", t.model_calls.map((c, i) => [i ? ", " : "", h("a", {
        href: "#Requests",
        onclick: () => Object.assign(filter, { team: "", only: "all", find: c.trace_id }),
      }, `${c.provider} ${c.trace_id.slice(0, 8)}`)]).flat())),
  ]));
  draw();
  const form = h("form", {
    className: "row say",
    onsubmit: async (event) => {
      event.preventDefault();
      send.disabled = true;
      send.lastChild.textContent = "Thinking…";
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
      send.lastChild.textContent = "Send";
    },
  }, box, send, h("button", {
    type: "button", className: "quiet",
    onclick: () => {
      Object.assign(chat, { session: null, turns: [] });
      draw();
    },
  }, icon("refresh"), "Start again"), problem);
  return [
    card("Chat", note("Ask for a refund on one of the orders below. The rules are checked in code, not by the model."), log, form),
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
  Overview: "Health, speed and spend across every team",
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
  $("who").replaceChildren(h("b", {}, me.can_edit ? "Admin" : "Visitor"), me.can_edit ? "Can change everything" : "Can look at everything, and change the playground team");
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
