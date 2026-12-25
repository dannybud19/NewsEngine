// @ts-check
// One line for a trading day, the same in the big chart and in the small ones: one colour for the
// day, and a fill that fades towards the last close.

import { h, svg } from "./dom.js";
import * as store from "./store.js";
import { arrow, nyDay } from "./text.js";

const MIN = 60_000;
const GAP = 10 * MIN; // no price for longer than this is a hole in the line
const CLOSE = 2.5 * MIN; // a price every minute may be joined. Sparser ones stay steps

/** @typedef {{t: number, p: number, s: string}} Point */

/**
 * @param {Point[]} line @param {(t: number) => number} x @param {(p: number) => number} y
 * @param {number} base where the last close is
 * @returns {{ line: string, area: string }}
 */
export function trace(line, x, y, base) {
  let d = "";
  let area = "";
  const f = (/** @type {number} */ n) => n.toFixed(2);
  for (let i = 0; i < line.length; ) {
    let j = i;
    let run = `${f(x(line[i].t))} ${f(y(line[i].p))}`;
    while (j + 1 < line.length && line[j + 1].t - line[j].t <= GAP) {
      const next = line[++j];
      run += next.t - line[j - 1].t > CLOSE ? `H${f(x(next.t))}V${f(y(next.p))}` : `L${f(x(next.t))} ${f(y(next.p))}`;
    }
    d += `M${run}${i === j ? "h2" : ""}`;
    if (j > i) area += `M${f(x(line[i].t))} ${f(base)}L${run}V${f(base)}Z`;
    i = j + 1;
  }
  return { line: d, area };
}

/** The colour of a day: the last price against the last close, as the percent says it.
 * @param {number} last @param {number} ref @returns {"up" | "down" | "flat"} */
export const side = (last, ref) => arrow((last / ref - 1) * 100);

/** The fill between the line and the last close, fading towards the close.
 * @param {string} id @param {string} side @param {number} top @param {number} base @param {number} bottom */
export function paint(id, side, top, base, bottom) {
  top = Math.min(top, base - 1);
  bottom = Math.max(bottom, base + 1);
  const at = ((base - top) / (bottom - top)).toFixed(4);
  const stop = (/** @type {number | string} */ offset, /** @type {number} */ o) =>
    svg("stop", { class: side, offset, "stop-opacity": o });
  return svg("defs", {}, svg("linearGradient",
    { id, gradientUnits: "userSpaceOnUse", x1: 0, x2: 0, y1: top, y2: bottom },
    stop(0, 0.3), stop(at, 0.02), stop(1, 0.3)));
}

/** Where the time axis ends. While the market runs that is now, so an old price shows as an empty
 * end. A line of an earlier day, or of a closed market, ends at its last price.
 * @param {Point[]} line @param {any} tick */
export function axisEnd(line, tick) {
  const last = line[line.length - 1].t;
  const now = store.clock.now();
  const over = tick?.session === "closed" || nyDay(last) !== nyDay(now);
  return Math.max(last, over ? 0 : Math.min(now, last + 6 * 60 * MIN), line[0].t + 60 * MIN);
}

/** What the box shows: the line and the last close in the middle, and never less than 2% from
 * top to bottom, so a quiet day looks quiet.
 * @param {Point[]} line @param {number} ref @returns {[number, number]} */
export function range(line, ref) {
  let lo = ref;
  let hi = ref;
  for (const { p } of line) {
    if (p < lo) lo = p;
    if (p > hi) hi = p;
  }
  const half = Math.max(hi - lo, ref * 0.02) / 2;
  return [(lo + hi) / 2 - half, (lo + hi) / 2 + half];
}

/** The small line of a stock, from the open. It fills its box.
 * @param {string} sym @param {string} place part of the id, one for each surface */
export function spark(sym, place) {
  const all = store.dayLine(sym);
  if (all.length < 2) return h("span", { class: "spark" });
  const ref = store.ticker(sym)?.ref_price ?? all[0].p;
  const [lo, hi] = range(all, ref);
  const from = all[0].t;
  const span = Math.max(60 * MIN, all[all.length - 1].t - from);
  const x = (/** @type {number} */ t) => ((t - from) / span) * 100;
  const y = (/** @type {number} */ p) => ((hi - p) / (hi - lo)) * 36 + 2;
  const base = y(ref);
  const d = trace(all, x, y, base);
  const ys = all.map((p) => y(p.p));
  const id = `${place}-${sym.replace(/\W/g, "")}`;
  // Under 1% there is nothing to see here, and the line says so.
  const last = all[all.length - 1].p;
  const day = Math.abs(last / ref - 1) < 0.01 ? "flat" : side(last, ref);
  return svg(
    "svg",
    { class: "spark", viewBox: "0 0 100 40", preserveAspectRatio: "none", "aria-hidden": "true" },
    day === "flat" ? null : paint(id, day, Math.min(...ys), base, Math.max(...ys)),
    day === "flat" ? null : svg("path", { class: "area", d: d.area, fill: `url(#${id})` }),
    svg("line", { class: "close", x1: 0, x2: 100, y1: base, y2: base }),
    svg("path", { class: `line ${day}`, d: d.line }),
  );
}
