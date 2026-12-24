// @ts-check
// One trading day as a step line, with the news on it as numbered buttons. Prices are asked
// for once a minute, so they are joined with steps and not slopes.

import { byId, h, svg, update } from "./dom.js";
import * as store from "./store.js";
import { state } from "./store.js";
import * as t from "./text.js";

const MIN = 60_000;
export const GAP = 10 * MIN; // no price for longer than this is a hole in the line
const RIGHT = 76; // price labels
const BOTTOM = 26; // time labels
const TOP = 26;
const ROOM = 48; // above the highest price, for a marker
const APART = 28; // markers closer than this become one
const MARK = 24;

/** Round steps for an axis. @param {number} span @param {number} wanted @param {number[]} steps */
const step = (span, wanted, steps) => steps.find((s) => span / s <= wanted) ?? steps[steps.length - 1];
const PRICE_STEPS = [0.05, 0.1, 0.2, 0.5, 1, 2, 5, 10, 20, 50, 100, 200];
const TIME_STEPS = [5, 10, 15, 30, 60, 120, 180, 240].map((m) => m * MIN);

/** The drawn chart, kept for the crosshair. @type {any} */
let model = null;
let cursor = -1;

/** The price at a moment. @param {{t: number, p: number}[]} line @param {number} at */
function priceAt(line, at) {
  let p = line[0].p;
  for (const point of line) {
    if (point.t > at) break;
    p = point.p;
  }
  return p;
}

/** @param {{t: number, p: number, s: string}[]} line */
function layout(line, /** @type {any} */ tick, /** @type {number} */ width, /** @type {number} */ height) {
  const w = width - RIGHT;
  const bottom = height - BOTTOM;
  const first = line[0].t;
  const lastT = line[line.length - 1].t;
  // While the market runs the axis reaches "now", so an old price shows as an empty end.
  const now = tick?.session === "closed" ? lastT : Math.max(lastT, Math.min(store.clock.now(), lastT + 6 * 60 * MIN));
  const end = Math.max(now, first + 60 * MIN);
  const ref = tick?.ref_price ?? line[0].p;
  // At least 1% each side of the close: a quiet day has to look quiet.
  let lo = ref * 0.99;
  let hi = ref * 1.01;
  for (const { p } of line) {
    lo = Math.min(lo, p);
    hi = Math.max(hi, p);
  }
  lo -= (hi - lo) * 0.1;
  hi += ((hi - lo) * ROOM) / Math.max(ROOM, bottom - TOP - ROOM);
  const x = (/** @type {number} */ at) => ((at - first) / (end - first)) * w;
  const y = (/** @type {number} */ p) => TOP + ((hi - p) / (hi - lo)) * (bottom - TOP);
  return { w, bottom, first, end, lastT, ref, lo, hi, x, y, line, width, height };
}

/** @param {ReturnType<typeof layout>} m */
function drawing(m, /** @type {any} */ tick) {
  const { w, bottom, x, y, line } = m;
  const parts = [];

  // Hours outside the regular session: a lighter band with its name.
  for (let i = 0; i < line.length; ) {
    let j = i;
    while (j < line.length && line[j].s === line[i].s) j++;
    if (line[i].s !== "regular") {
      const from = x(line[i].t);
      const to = j < line.length ? x(line[j].t) : x(m.lastT);
      parts.push(svg("rect", { class: "band", x: from, y: TOP, width: Math.max(0, to - from), height: bottom - TOP }));
      if (to - from > 90) {
        const name = { pre: "pre-market", post: "after hours" }[line[i].s] ?? "closed";
        parts.push(svg("text", { class: "band-name", x: from + 8, y: TOP + 16 }, name));
      }
    }
    i = j;
  }

  // Prices: 3 or 4 round numbers, and never on top of the close or the last price.
  const last = line[line.length - 1].p;
  const refY = y(m.ref);
  let lastY = y(last);
  // Below the close there is one more word to clear.
  if (lastY - refY < 34 && lastY >= refY) lastY = refY + 34;
  else if (refY - lastY < 22 && lastY < refY) lastY = refY - 22;
  const s = step(m.hi - m.lo, 4.5, PRICE_STEPS);
  for (let p = Math.ceil(m.lo / s) * s; p <= m.hi; p += s) {
    const at = y(p);
    if (at > bottom - 6 || at < TOP + 24) continue;
    parts.push(svg("line", { class: "grid", x1: 0, x2: w, y1: at, y2: at }));
    if ((at < refY - 16 || at > refY + 30) && Math.abs(at - lastY) > 18) {
      parts.push(svg("text", { class: "axis", x: w + 10, y: at + 4 }, t.price(p)));
    }
  }

  // Times: whole quarters and hours.
  const every = step(m.end - m.first, Math.max(2, Math.min(8, w / 90)), TIME_STEPS);
  for (let at = Math.ceil(m.first / every) * every; at <= m.end; at += every) {
    const px = x(at);
    if (px < 18 || px > w - 18) continue;
    parts.push(svg("line", { class: "tick", x1: px, x2: px, y1: bottom, y2: bottom + 5 }));
    parts.push(svg("text", { class: "axis", x: px, y: bottom + 19, "text-anchor": "middle" }, t.time(at)));
  }
  parts.push(svg("line", { class: "floor", x1: 0, x2: w, y1: bottom, y2: bottom }));

  // Prices of another day say which one.
  const lineDay = t.nyDay(m.lastT);
  if (lineDay !== t.nyDay(store.clock.now())) {
    parts.push(svg("text", { class: "day", x: 0, y: TOP - 10 }, `Prices from ${lineDay}`));
  }

  // Where an alert went out. Names that would touch go one line up.
  /** @type {number[][]} */
  const rows = [];
  for (const a of store.interrupts()) {
    const at = Date.parse(a.created_at);
    if (!t.symbols(a).includes(state.sel) || at < m.first || at > m.end) continue;
    const px = x(at);
    const flip = px > w - 90;
    const from = flip ? px - 90 : px;
    let row = rows.findIndex((r) => r.every((x0) => Math.abs(x0 - from) > 96));
    if (row < 0) row = rows.push([]) - 1;
    rows[row].push(from);
    parts.push(svg("line", { class: "alert-line", x1: px, x2: px, y1: TOP, y2: bottom }));
    parts.push(
      svg("text", { class: "alert-name", x: px + (flip ? -6 : 6), y: bottom - 8 - row * 16, "text-anchor": flip ? "end" : "start" }, `alert ${t.time(at)}`),
    );
  }

  // The previous close.
  if (tick?.ref_price) {
    parts.push(svg("line", { class: "close", x1: 0, x2: w, y1: refY, y2: refY }));
    parts.push(svg("text", { class: "axis ref", x: w + 10, y: refY + 4 }, t.price(m.ref)));
    parts.push(svg("text", { class: "ref-name", x: w + 10, y: refY + 17 }, "last close"));
  }

  // The line: a soft area under it, light in market hours and grey outside them.
  let area = "";
  /** @type {Record<string, string>} */
  const paths = { regular: "", other: "" };
  for (let i = 0; i < line.length; i++) {
    const a = line[i];
    const b = line[i + 1];
    const from = x(a.t);
    if (!b) {
      if (i === 0) paths[a.s === "regular" ? "regular" : "other"] += `M${from} ${y(a.p)}h3`;
      break;
    }
    if (b.t - a.t > GAP) {
      paths[a.s === "regular" ? "regular" : "other"] += `M${from} ${y(a.p)}h2`;
      continue;
    }
    const to = x(b.t);
    paths[a.s === "regular" ? "regular" : "other"] += `M${from} ${y(a.p)}H${to}V${y(b.p)}`;
    area += `M${from} ${y(a.p)}H${to}V${bottom}H${from}Z`;
  }
  parts.push(svg("path", { class: "area", d: area }));
  parts.push(svg("path", { class: "line ext", d: paths.other }), svg("path", { class: "line", d: paths.regular }));

  // The price now, on the axis.
  parts.push(svg("circle", { class: "last-dot", cx: x(m.lastT), cy: y(last), r: 3.5 }));
  parts.push(
    svg("rect", { class: "last-box", x: w + 4, y: lastY - 10, width: RIGHT - 6, height: 20, rx: 3 }),
    svg("text", { class: "last", x: w + 10, y: lastY + 4 }, t.price(last)),
  );
  return svg("svg", { width: m.width, height: m.height, "aria-hidden": "true", focusable: "false" }, parts);
}

/** Numbered buttons. Close ones share a button that steps through its stories.
 * @param {ReturnType<typeof layout>} m */
function markers(m) {
  const news = store.newsFor(state.sel);
  const before = news.filter((s) => Date.parse(s.first_seen) < m.first);
  const placed = news
    .map((s, i) => ({ s, n: i + 1, at: Date.parse(s.first_seen) }))
    .filter((o) => o.at >= m.first)
    .map((o) => ({ ...o, x: Math.max(MARK / 2, Math.min(m.w - MARK / 2, m.x(o.at))) }))
    .sort((a, b) => a.x - b.x);
  /** @type {{ x: number, all: typeof placed }[]} */
  const groups = [];
  for (const o of placed) {
    const g = groups[groups.length - 1];
    if (g && o.x - g.x < APART) g.all.push(o);
    else groups.push({ x: o.x, all: [o] });
  }
  const out = groups.map((g) => {
    const chosen = g.all.find((o) => o.s.id === state.story);
    const newest = g.all[g.all.length - 1];
    const on = m.y(priceAt(m.line, g.all[0].at));
    const label =
      g.all.length === 1
        ? `News ${newest.n}: ${t.tidy(newest.s.headline)}, ${t.time(newest.at)}`
        : `${g.all.length} stories, news ${newest.n} to ${g.all[0].n}${chosen ? `. Showing ${chosen.n}: ${t.tidy(chosen.s.headline)}` : ""}`;
    return h(
      "button",
      {
        class: `marker${g.all.length > 1 ? " many" : ""}`,
        "data-key": `m${g.all[0].s.id}`,
        "data-act": "marker",
        "data-ids": [...g.all].reverse().map((o) => o.s.id).join(" "),
        "aria-pressed": chosen ? "true" : "false",
        "aria-label": label,
        title: g.all.length === 1 ? t.tidy(newest.s.headline) : `${g.all.length} stories`,
        style: { left: `${g.x}px`, top: `${on - 40}px` },
      },
      chosen ? String(chosen.n) : g.all.length > 1 ? `+${g.all.length}` : String(newest.n),
    );
  });
  if (before.length) {
    out.push(
      h(
        "button",
        {
          class: "earlier",
          "data-key": "earlier",
          "data-act": "marker",
          "data-ids": before.map((s) => s.id).join(" "),
          "aria-pressed": before.some((s) => s.id === state.story) ? "true" : "false",
          title: "News from before the first price on this chart",
        },
        `${before.length} earlier`,
      ),
    );
  }
  return out;
}

/** The same prices as a table, one row for each half hour. @param {{t: number, p: number}[]} line */
function table(line) {
  const rows = new Map();
  for (const point of line) rows.set(Math.floor(point.t / (30 * MIN)), point);
  const ref = store.ticker(state.sel)?.ref_price;
  return h(
    "table",
    {},
    h("caption", { class: "sr" }, `${state.sel} prices every 30 minutes`),
    h("thead", {}, h("tr", {}, h("th", {}, "Time (UK)"), h("th", {}, "Price"), h("th", {}, "Against the close"))),
    h(
      "tbody",
      {},
      [...rows.values()]
        .reverse()
        .map((r) =>
          h(
            "tr",
            {},
            h("td", {}, t.time(r.t)),
            h("td", {}, t.price(r.p)),
            h("td", {}, ref ? t.pct((r.p / ref - 1) * 100) : "--"),
          ),
        ),
    ),
  );
}

/** Show the price at one point of the line. @param {number} i */
function point(i) {
  const cross = byId("cross");
  if (!model || i < 0) {
    cursor = -1;
    cross.hidden = true;
    return;
  }
  cursor = Math.min(i, model.line.length - 1);
  const p = model.line[cursor];
  const px = model.x(p.t);
  cross.hidden = false;
  cross.style.left = `${px}px`;
  cross.style.setProperty("--y", `${model.y(p.p)}px`);
  const flip = px > model.w - 150;
  cross.classList.toggle("flip", flip);
  byId("cross-text").textContent = `${t.time(p.t)}  ${t.price(p.p)}`;
  byId("slider").setAttribute("aria-valuenow", String(cursor));
  byId("slider").setAttribute("aria-valuetext", `${t.time(p.t)}, ${t.price(p.p)}`);
}

/** @param {HTMLElement} box */
export function mountChart(box) {
  const slider = byId("slider");
  box.addEventListener("pointermove", (e) => {
    if (!model || state.table) return;
    const at = model.first + ((e.clientX - box.getBoundingClientRect().left) / model.w) * (model.end - model.first);
    let best = 0;
    for (let i = 0; i < model.line.length && model.line[i].t <= at; i++) best = i;
    point(e.clientX - box.getBoundingClientRect().left > model.w ? -1 : best);
  });
  box.addEventListener("pointerleave", () => document.activeElement !== slider && point(-1));
  slider.addEventListener("focus", () => model && point(cursor < 0 ? model.line.length - 1 : cursor));
  slider.addEventListener("blur", () => point(-1));
  slider.addEventListener("keydown", (e) => {
    const by = { ArrowLeft: -1, ArrowRight: 1, PageUp: -30, PageDown: 30, Home: -1e6, End: 1e6 }[e.key];
    if (!by || !model || e.metaKey || e.ctrlKey || e.altKey) return;
    e.preventDefault();
    point(Math.max(0, cursor + by));
  });
  new ResizeObserver(() => drawChart(box)).observe(box);
}

/** @param {HTMLElement} box */
export function drawChart(box) {
  const line = state.prices[state.sel] ?? [];
  const tick = store.ticker(state.sel);
  const plot = byId("plot");
  const slider = byId("slider");
  const width = box.clientWidth;
  const height = box.clientHeight;
  const plain = !line.length || state.table || width < 120 || height < 80;
  slider.hidden = plain;
  box.classList.toggle("as-table", state.table && line.length > 0);
  if (plain) {
    model = null;
    point(-1);
    update(byId("markers"));
    const text = !state.health || !state.prices[state.sel] ? "" : t.T.noPrice;
    update(plot, line.length ? (state.table ? table(line) : null) : h("p", { class: "empty" }, text));
    return;
  }
  model = layout(line, tick, width, height);
  update(plot, drawing(model, tick));
  update(byId("markers"), markers(model));
  slider.setAttribute("aria-valuemax", String(line.length - 1));
  slider.setAttribute("aria-label", `${state.sel} price over the day`);
  slider.style.width = `${model.w}px`;
  if (cursor >= 0) point(cursor);
}

