// @ts-check
// Small pieces that more than one surface uses.

import { h, link } from "./dom.js";
import * as t from "./text.js";

/** An arrow in colour beside a white number. Never colour alone.
 * @param {number | null | undefined} v @param {string} [lead] words before the number */
export const move = (v, lead = "") =>
  typeof v === "number"
    ? h(
        "span",
        { class: "move" },
        h("i", { class: `arrow ${t.arrow(v)}`, "aria-hidden": "true" }),
        sr(t.arrow(v) === "flat" ? "flat " : `${t.arrow(v)} `),
        lead && `${lead} `,
        t.pct(v),
      )
    : h("span", { class: "move" }, "--");

/** @param {string} kind */
export const dot = (kind) => h("i", { class: `dot ${kind}`, "aria-hidden": "true" });
/** Words for screen readers only. @param {string} text */
export const sr = (text) => h("span", { class: "sr" }, text);

/** One link for each outlet that counts. A site that only carries a copy of the same text does
 * not count as an outlet: it is named as a copy, and only with `copies`.
 * @param {any[]} sources @param {string[]} [outlets] @param {boolean} [copies] */
export function outletLinks(sources, outlets = [], copies = false) {
  const seen = new Set();
  const out = [];
  for (const s of [...(sources ?? [])].sort((a, b) => Number(isCopy(a)) - Number(isCopy(b)))) {
    const key = s.outlet ?? s.url;
    if (seen.has(key) || (isCopy(s) && !copies)) continue;
    seen.add(key);
    const name = isCopy(s) ? `copy at ${t.outlet(s.outlet)}` : t.outlet(s.outlet);
    out.push(link(s.url, [name], { class: "outlet", title: t.tidy(s.headline) }));
  }
  for (const id of outlets) {
    if (!seen.has(id)) out.push(h("span", { class: "outlet" }, t.outlet(id)));
  }
  return out;

  /** @param {any} s */
  function isCopy(s) {
    return outlets.length > 0 && Boolean(s.outlet) && !outlets.includes(s.outlet);
  }
}
