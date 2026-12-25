// @ts-check
// Small pieces that more than one surface uses.

import { h, link } from "./dom.js";
import * as store from "./store.js";
import * as t from "./text.js";

/** An arrow and a signed number in the colour of the direction. Never colour alone.
 * @param {number | null | undefined} v @param {string} [lead] words before the number
 * @param {boolean} [quietly] those words only as a title and for a screen reader */
export const move = (v, lead = "", quietly = false) =>
  typeof v === "number"
    ? h(
        "span",
        { class: `move ${t.arrow(v)}`, title: quietly && lead ? `${lead} ${t.pct(v)}` : null },
        h("i", { class: `arrow ${t.arrow(v)}`, "aria-hidden": "true" }),
        sr(t.arrow(v) === "flat" ? "flat " : `${t.arrow(v)} `),
        lead && h("span", { class: quietly ? "sr" : "lead" }, `${lead} `),
        t.pct(v),
      )
    : h("span", { class: "move flat" }, "--");

/** A time, price or key inside a sentence. @param {string} text */
export const num = (text) => h("span", { class: "num" }, text);

/** `16:03`, or `Fri 16:03` when it was another day. @param {any} at */
export const clock = (at) => {
  const [first, second] = t.when(at, store.clock.now()).split(" ");
  return second ? h("span", {}, `${first} `, num(second)) : num(first);
};

export const sep = () => h("i", { class: "sep", "aria-hidden": "true" }, "·");

/** Small facts on one line with a middle dot between them.
 * @param {any[]} list @param {boolean} [after] something stands before the first one */
export const facts = (list, after = false) =>
  list.filter(Boolean).map((f, i) => h("span", { class: "fact" }, i || after ? sep() : null, f));

/**
 * The grade of a reason and what it rests on, for the small line above it.
 * @param {any} a @param {any} [story] @returns {t.Told & { basis: string, count: string }}
 */
export function toldWith(a, story) {
  const w = t.told(a);
  const outlets = new Set((a.sources ?? []).map((/** @type {any} */ s) => s.outlet).filter(Boolean)).size;
  const count = w.outlets || (story?.outlets?.length ?? 0) || (a.outlet_count ?? outlets);
  const silent = a.kind === "market_wide" || !t.mayName(a) || !count;
  const alone = count === 1 && (story ? story.unconfirmed : a.corroboration === "single_source");
  const said = silent ? "" : t.outletCount(count, alone);
  // Beside "no clear cause" the outlets belong to the latest headline and not to the grade.
  return w.grade.startsWith("No clear") ? { ...w, basis: "", count: w.latest ? said : "" } : { ...w, basis: said, count: said };
}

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
