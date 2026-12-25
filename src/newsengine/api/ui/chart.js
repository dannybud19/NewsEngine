// @ts-check
// One trading day as a line from the open, filled to the last close, with the news on it as
// numbered buttons in a lane of their own below.

import { byId, h, svg, update } from "./dom.js";
import { axisEnd, paint, range, scale, side, trace } from "./line.js";
import * as store from "./store.js";
import { state } from "./store.js";
import * as t from "./text.js";

const MIN = 60_000;
const RIGHT = 88; // price labels, and the margin of the panel
const MARGIN = 24; // the margin on the left: the line itself runs to the edge of the panel
const TOP = 28;
const LANE = 32; // the numbered news
const TIMES = 32;
const MARK = 24;
const IDLE_MS = 3000; // a mouse at rest takes its crosshair away

/** Round steps for an axis. @param {number} span @param {number} wanted @param {number[]} steps */
const step = (span, wanted, steps) => steps.find((s) => span / s <= wanted) ?? steps[steps.length - 1];
const PRICE_STEPS = [0.05, 0.1, 0.2, 0.5, 1, 2, 5, 10, 20, 50, 100, 200];
const TIME_STEPS = [5, 10, 15, 30, 60, 120, 180, 240].map((m) => m * MIN);

/** The drawn chart, kept for the crosshair. @type {any} */
let model = null;
let cursor = -1;
let byKey = false; // the crosshair is moved with the keyboard
/** @type {ReturnType<typeof setTimeout> | undefined} */
let idle;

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
  const edge = innerWidth <= 900 ? 16 : MARGIN;
  const bottom = height - LANE - TIMES;
  const first = line[0].t;
  const lastT = line[line.length - 1].t;
  const end = axisEnd(line, tick);
  const ref = tick?.ref_price ?? line[0].p;
  let [lo, hi] = range(line, ref);
  const room = (hi - lo) * 0.08;
  lo -= room;
  hi += room;
  const to = scale(line, end);
  const x = (/** @type {number} */ at) => to.x(at) * w;
  const y = (/** @type {number} */ p) => TOP + ((hi - p) / (hi - lo)) * (bottom - TOP);
  return { w, edge, to, bottom, first, end, lastT, ref, lo, hi, x, y, line, width, height };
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
      if (to - from > 120) {
        // The lowest place where its name touches neither the line nor the close.
        const taken = [y(m.ref), ...line.slice(i, j).map((p) => y(p.p))];
        let at = bottom - 12;
        while (at > TOP + 40 && taken.some((v) => v > at - 16 && v < at + 6)) at -= 8;
        const name = { pre: "Pre-market", post: "After hours" }[line[i].s] ?? "Closed";
        parts.push(svg("text", { class: "band-name", x: from + (from < m.edge ? m.edge : 12), y: at }, name));
      }
    }
    i = j;
  }

  // Prices: 3 or 4 round numbers, and never on top of the close or the last price.
  const last = line[line.length - 1].p;
  const refY = y(m.ref);
  const lastY = y(last); // always beside its dot
  const near = Math.abs(lastY - refY) < 36; // then the close is named inside the chart
  const s = step(m.hi - m.lo, 4.5, PRICE_STEPS);
  for (let p = Math.ceil(m.lo / s) * s; p <= m.hi; p += s) {
    const at = y(p);
    if (at > bottom - 8 || at < TOP + 4 || Math.abs(at - lastY) <= 20) continue;
    if (near ? Math.abs(at - refY) < 6 : at > refY - 18 && at < refY + 32) continue;
    parts.push(svg("line", { class: "grid", x1: 0, x2: w, y1: at, y2: at }));
    parts.push(svg("text", { class: "axis", x: w + 12, y: at + 4 }, t.price(p)));
  }

  // Times: whole quarters and hours.
  const every = step((m.to.close || m.end) - m.first, Math.max(2, Math.min(8, w / 110)), TIME_STEPS);
  const older = beforeOpen(m).length > 0;
  const start = older ? 190 : m.edge + 72;
  if (!older) parts.push(svg("text", { class: "axis", x: m.edge, y: bottom + LANE + 20 }, t.time(m.first)));
  let before = 0; // in the narrower evening only the hours that have room
  for (let at = Math.ceil(m.first / every) * every; at <= m.end; at += every) {
    const px = x(at);
    if (px < start || px > w - 18 || px - before < 60) continue;
    before = px;
    parts.push(svg("text", { class: "axis", x: px, y: bottom + LANE + 20, "text-anchor": "middle" }, t.time(at)));
  }
  parts.push(svg("line", { class: "floor", x1: 0, x2: w, y1: bottom, y2: bottom }));
  if (m.to.close) {
    // The scale changes here, so the axis is broken.
    const at = x(m.to.close);
    parts.push(svg("line", { class: "gap", x1: at - 3, x2: at + 3, y1: bottom, y2: bottom }));
    parts.push(svg("path", { class: "break", d: `M${at - 6} ${bottom + 5}l6 -10M${at} ${bottom + 5}l6 -10` }));
  }

  // Prices of another day say which one.
  const lineDay = t.nyDay(m.lastT);
  const earlier = lineDay !== t.nyDay(store.clock.now());
  const refDay = t.nyWeekday(tick?.ref_time).slice(0, 3);
  // There has been another close since, so it goes by its own day.
  const refName = !earlier ? "last close" : refDay ? `${refDay} close` : "prev. close";
  // The date stands where a date does: at the end of the time axis, on the margin of the panel.
  if (earlier) parts.push(svg("text", { class: "day", x: m.width - m.edge, y: bottom + LANE + 20, "text-anchor": "end" }, lineDay));

  // The last close, then the day itself.
  const ys = line.map((p) => y(p.p));
  const day = side(last, m.ref);
  parts.push(paint("day", day, Math.min(...ys), refY, Math.max(...ys)));
  if (tick?.ref_price) {
    parts.push(svg("line", { class: "close", x1: 0, x2: w, y1: refY, y2: refY }));
    if (near) {
      const { px, above } = clearPlace(m, refY);
      parts.push(svg("text", { class: "ref-in", x: px, y: refY + (above ? -9 : 18) },
        svg("tspan", {}, `${refName} `), svg("tspan", { class: "num" }, t.price(m.ref))));
    } else {
      parts.push(svg("text", { class: "axis ref", x: w + 12, y: refY + 4 }, t.price(m.ref)));
      parts.push(svg("text", { class: "ref-name", x: w + 12, y: refY + 19 }, refName));
    }
  }
  // Colour belongs to market hours. Other hours are grey, unless there is nothing else yet.
  const open = line.some((p) => p.s === "regular");
  const pieces = split(line, open);
  for (const { points, on } of pieces) {
    const d = trace(points, x, y, refY);
    if (on) parts.push(svg("path", { class: "area", d: d.area, fill: "url(#day)" }));
    parts.push(svg("path", { class: `line ${on ? day : "ext"}`, d: d.line }));
  }

  // Where an alert went out. Names that would touch go one line down.
  /** @type {number[][]} */
  const rows = [];
  for (const a of store.interrupts()) {
    const at = Date.parse(a.created_at);
    if (!t.symbols(a).includes(state.sel) || at < m.first || at > m.end) continue;
    const px = x(at);
    const wide = earlier ? 116 : 90;
    const flip = px > w - wide;
    const from = flip ? px - wide : px;
    let row = rows.findIndex((r) => r.every((x0) => Math.abs(x0 - from) > wide + 6));
    if (row < 0) row = rows.push([]) - 1;
    rows[row].push(from);
    const unread = store.isUnread(a) ? " unread" : "";
    parts.push(svg("line", { class: `alert-line${unread}`, x1: px, x2: px, y1: TOP - 14 + row * 18, y2: bottom }));
    parts.push(
      svg("text", { class: "alert-name", x: px + (flip ? -8 : 8), y: TOP - 5 + row * 18, "text-anchor": flip ? "end" : "start" },
        svg("tspan", {}, earlier ? `alert ${t.weekday(at)} ` : "alert "), svg("tspan", { class: "num" }, t.time(at))),
    );
  }

  // The price now: a dot on the line and its number on the axis.
  const lx = x(m.lastT);
  const ly = y(last);
  parts.push(svg("circle", { class: `halo ${day}`, cx: lx, cy: ly, r: 8 }), svg("circle", { class: `last-dot ${day}`, cx: lx, cy: ly, r: 3.5 }));
  parts.push(
    svg("rect", { class: "last-box", x: w + 4, y: lastY - 11, width: t.price(last).length * 7.2 + 16, height: 22, rx: 11 }),
    svg("text", { class: "last", x: w + 12, y: lastY + 4 }, t.price(last)),
  );
  return svg("svg", { width: m.width, height: m.height, "aria-hidden": "true", focusable: "false" }, parts);
}

/** The first place from the left, above or below the close, where the line leaves room for the
 * name of the close. @param {ReturnType<typeof layout>} m @param {number} refY */
function clearPlace(m, refY) {
  const WIDE = 112;
  const dots = m.line.map((p) => [m.x(p.t), m.y(p.p) - refY]);
  let best = { px: m.edge, above: true, hits: Infinity };
  for (let px = m.edge; px < m.w - WIDE - 40; px += 24) {
    for (const above of [true, false]) {
      const [from, to] = above ? [-24, -4] : [4, 24];
      const hits = dots.filter(([x, y], i) => {
        const [x0, y0] = dots[i - 1] ?? [x, y];
        return x > px - 4 && x0 < px + WIDE && Math.max(y, y0) > from && Math.min(y, y0) < to;
      }).length;
      if (hits < best.hits) best = { px, above, hits };
      if (!hits) return best;
    }
  }
  return best;
}

/** Market hours and the rest, each piece with the point where the next one starts.
 * @param {{t: number, p: number, s: string}[]} line @param {boolean} open */
function split(line, open) {
  /** @type {{ points: typeof line, on: boolean }[]} */
  const out = [];
  const on = (/** @type {{ s: string }} */ p) => !open || p.s === "regular";
  for (let i = 0; i < line.length; ) {
    let j = i;
    while (j < line.length && on(line[j]) === on(line[i])) j++;
    out.push({ points: line.slice(i, Math.min(line.length, j + 1)), on: on(line[i]) });
    i = j;
  }
  return out;
}

/** News from before the first price on the chart. @param {ReturnType<typeof layout>} m */
const beforeOpen = (m) => store.newsFor(state.sel).filter((s) => Date.parse(s.first_seen) < m.first);

/** Numbered buttons. Close ones share a button that steps through its stories.
 * @param {ReturnType<typeof layout>} m */
function markers(m) {
  const news = store.newsFor(state.sel);
  const before = beforeOpen(m);
  /** @typedef {{ s: any, n: number, at: number, x: number }} Placed */
  /** @type {{ x: number, all: Placed[] }[]} */
  const groups = [];
  const label = (/** @type {{ all: Placed[] }} */ g) =>
    g.all.length > 1 ? `${g.all[g.all.length - 1].n}-${g.all[0].n}` : String(g.all[0].n);
  const wide = (/** @type {{ all: Placed[] }} */ g) => Math.max(MARK, label(g).length * 7.5 + 14);
  const placed = news
    .map((s, i) => ({ s, n: i + 1, at: Date.parse(s.first_seen), x: 0 }))
    .filter((o) => o.at >= m.first)
    .map((o) => ({ ...o, x: Math.max(m.edge + MARK / 2, Math.min(m.w - MARK / 2, m.x(o.at))) }))
    .sort((a, b) => a.x - b.x);
  for (const o of placed) {
    let g = { x: o.x, all: [o] };
    // A wider label can reach the one before it, so join until nothing touches.
    for (let last = groups.at(-1); last && g.x - last.x < (wide(g) + wide(last)) / 2 + 4; last = groups.at(-1)) {
      groups.pop();
      g = { x: last.x, all: [...last.all, ...g.all] };
    }
    groups.push(g);
  }
  const out = groups.map((g) => {
    const chosen = g.all.find((o) => o.s.id === state.story);
    const newest = g.all[g.all.length - 1];
    const on = m.y(priceAt(m.line, g.all[0].at));
    const many = g.all.length > 1;
    return h(
      "button",
      {
        class: `marker${many ? " many" : ""}`,
        "data-key": `m${g.all[0].s.id}`,
        "data-act": "marker",
        "data-ids": [...g.all].reverse().map((o) => o.s.id).join(" "),
        "aria-pressed": chosen ? "true" : "false",
        "aria-label": many
          ? `${g.all.length} stories, news ${newest.n} to ${g.all[0].n}${chosen ? `. Showing ${chosen.n}: ${t.tidy(chosen.s.headline)}` : ""}`
          : `News ${newest.n}: ${t.tidy(newest.s.headline)}, ${t.time(newest.at)}`,
        title: many ? `${g.all.length} stories` : t.tidy(newest.s.headline),
        style: { left: `${g.x}px`, top: `${m.bottom + LANE / 2}px`, "--up": `${m.bottom + LANE / 2 - MARK / 2 - on}px` },
      },
      label(g),
    );
  });
  if (before.length) {
    const open = m.line[0].s === "regular";
    out.push(
      h(
        "button",
        {
          class: "earlier",
          "data-key": "earlier",
          "data-act": "marker",
          "data-ids": before.map((s) => s.id).join(" "),
          "aria-pressed": before.some((s) => s.id === state.story) ? "true" : "false",
          style: { left: `${m.edge - 12}px`, top: `${m.bottom + LANE + 4}px` },
        },
        h("span", { class: "num" }, String(before.length)),
        open ? " before the open" : " earlier",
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
    clearTimeout(idle);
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
  const flip = px > model.w - 200;
  cross.classList.toggle("flip", flip);
  const ref = store.ticker(state.sel)?.ref_price;
  byId("cross-text").textContent = [t.time(p.t), t.price(p.p), ref ? t.pct((p.p / ref - 1) * 100) : ""].join("  ").trim();
  byId("slider").setAttribute("aria-valuenow", String(cursor));
  byId("slider").setAttribute("aria-valuetext", `${t.time(p.t)}, ${t.price(p.p)}`);
}

/** @param {HTMLElement} box */
export function mountChart(box) {
  const slider = byId("slider");
  const leave = () => {
    byKey = false;
    point(-1);
  };
  box.addEventListener("pointermove", (e) => {
    if (!model || state.table) return;
    const { left, top } = box.getBoundingClientRect();
    const px = e.clientX - left;
    byKey = false;
    if (px > model.w || e.clientY - top > model.bottom) return point(-1);
    const at = model.to.t(px / model.w);
    let best = 0;
    for (let i = 0; i < model.line.length && model.line[i].t <= at; i++) best = i;
    point(best);
    clearTimeout(idle);
    idle = setTimeout(leave, IDLE_MS);
  });
  box.addEventListener("pointerleave", leave);
  // A click must not leave the focus, and with it the crosshair, on the hidden slider.
  slider.addEventListener("pointerdown", (e) => e.preventDefault());
  slider.addEventListener("focus", () => {
    if (!model) return;
    byKey = true;
    point(cursor < 0 ? model.line.length - 1 : cursor);
  });
  slider.addEventListener("blur", leave);
  slider.addEventListener("keydown", (e) => {
    const by = { ArrowLeft: -1, ArrowRight: 1, PageUp: -30, PageDown: 30, Home: -1e6, End: 1e6 }[e.key];
    if (!by || !model || e.metaKey || e.ctrlKey || e.altKey) return;
    e.preventDefault();
    byKey = true;
    point(Math.max(0, (cursor < 0 ? model.line.length - 1 : cursor) + by));
  });
  new ResizeObserver(() => drawChart(box)).observe(box);
}

/** @param {HTMLElement} box */
export function drawChart(box) {
  const line = store.dayLine(state.sel, state.pre);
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
  slider.style.height = `${model.bottom}px`;
  byId("cross").style.height = `${model.bottom - TOP}px`;
  if (state.layer && !byKey) point(-1);
  else if (cursor >= 0) point(cursor);
}

