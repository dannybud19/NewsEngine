// @ts-check
// One line for a trading day, the same in the big chart and in the small ones: green above the
// last close, red below it, with a fill that fades towards the close.

import { h, svg } from "./dom.js";
import * as store from "./store.js";

const MIN = 60_000;
export const GAP = 10 * MIN; // no price for longer than this is a hole in the line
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

/** The two gradients, with a hard edge at the last close.
 * @param {string} id @param {number} top @param {number} base @param {number} bottom */
export function paints(id, top, base, bottom) {
  top = Math.min(top, base - 1);
  bottom = Math.max(bottom, base + 1);
  const at = (base - top) / (bottom - top);
  const box = { gradientUnits: "userSpaceOnUse", x1: 0, x2: 0, y1: top, y2: bottom };
  const stop = (/** @type {string} */ side, /** @type {number} */ offset, /** @type {number} */ o) =>
    svg("stop", { class: side, offset: offset.toFixed(4), "stop-opacity": o });
  return svg(
    "defs",
    {},
    svg("linearGradient", { id: `${id}-line`, ...box }, stop("up", at, 1), stop("down", at, 1)),
    svg("linearGradient", { id: `${id}-fill`, ...box },
      stop("up", 0, 0.3), stop("up", at, 0.02), stop("down", at, 0.02), stop("down", 1, 0.3)),
  );
}

/** At least 1% each side of the close, so a quiet day looks quiet.
 * @param {Point[]} line @param {number} ref @returns {[number, number]} */
export function range(line, ref) {
  let lo = ref * 0.99;
  let hi = ref * 1.01;
  for (const { p } of line) {
    if (p < lo) lo = p;
    if (p > hi) hi = p;
  }
  return [lo, hi];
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
  return svg(
    "svg",
    { class: "spark", viewBox: "0 0 100 40", preserveAspectRatio: "none", "aria-hidden": "true" },
    paints(id, Math.min(...ys), base, Math.max(...ys)),
    svg("path", { class: "area", d: d.area, fill: `url(#${id}-fill)` }),
    svg("line", { class: "close", x1: 0, x2: 100, y1: base, y2: base }),
    svg("path", { class: "line", d: d.line, stroke: `url(#${id}-line)` }),
  );
}
