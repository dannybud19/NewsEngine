// @ts-check
// The rows of "while you were away": what was pushed, what was held back, then the quieter
// ones. One list. At the notch it opens inside the pill, in the terminal it is a tab.

import { h, link } from "./dom.js";
import { spark } from "./line.js";
import { clock, dot, facts, move, num, outletLinks, sr, toldWith } from "./parts.js";
import * as store from "./store.js";
import * as t from "./text.js";
import { state } from "./store.js";

const FIRST = 5; // quieter rows before "and N more"

/** @typedef {"" | "kept for the digest"} Part */

/** Everything a row says, whatever surface it is on. @param {store.Row} row @param {Part} part */
function read(row, part) {
  const a = row.alert;
  const item = row.item;
  const syms = a ? t.symbols(a) : item.ticker.split(/[^A-Z.]+/).filter(Boolean);
  const named = !a || t.mayName(a);
  const story = named ? store.storyById(a?.story_id ?? item?.story_id, syms) : undefined;
  const m = a ? t.alertMove(a, store.clock.now()) : { value: item.move_pct, unit: "", rest: "" };
  // Two stories about one event, joined by the engine: "A / B" in one row, two links.
  const paired = Array.isArray(item?.urls);
  const w = a
    ? toldWith(paired ? { ...a, reason: item.one_line, reason_text: null } : a, story)
    : { grade: "News", text: t.tidy(item.one_line), latest: "", claude: false,
        basis: item.unconfirmed ? t.outletCount(1, true) : "" };
  const found = a ? t.foundLater(a, story) : "";
  const moved = a ? store.movedOn(a) : null; // the row keeps the alert's number and says the latest
  const k = syms.length === 1 ? store.ticker(syms[0]) : undefined;
  return {
    id: row.id, a, item, syms, story, m, paired, w,
    unread: store.isUnread(a),
    open: state.expanded.has(row.id),
    name: syms.length > 3 ? t.shortSymbols({ tickers: syms }) : syms.join(" "),
    // The day of the alert needs no word: its time stands in the row. Everything else is said.
    unit: m.value !== null && ["today", "that day"].includes(m.unit) ? "" : m.unit,
    // The small line is one day, so it belongs only to an alert of that day.
    line: a && k && store.sameDay(a, k) ? k.symbol : "",
    basis: [
      moved === null ? "" : h("span", { class: "now" }, store.isEarlier(k) ? "last " : "now ", move(moved)),
      w.basis,
      w.claude ? "written by Claude" : "",
      a && store.causeFound(a) ? "cause found" : "",
      item?.critical ? "critical" : "",
      part && h("span", { class: "part" }, part),
      found,
    ],
    at: a ? clock(a.created_at) : null,
    sources: story?.sources?.length ? story.sources : (a?.sources ?? []),
  };
}

/** What an opened row adds: every outlet, and the way to the chart.
 * @param {ReturnType<typeof read>} r */
const more = (r) =>
  h(
    "div",
    { class: "more" },
    r.syms.length > 3 ? h("p", {}, t.list(r.syms)) : null,
    r.m.rest ? h("p", {}, r.m.rest.replace(/^\(|\)$/g, "")) : null,
    r.paired
      ? h("p", { class: "links" }, r.item.urls.map((/** @type {string} */ u, /** @type {number} */ i) =>
            link(u, [i ? "Second story" : "First story"], { class: "outlet" })))
      : r.sources.length
        ? h("p", { class: "links" }, outletLinks(r.sources, r.story?.outlets ?? [], true))
        : r.item?.url
          ? h("p", { class: "links" }, link(r.item.url, ["Open the story"], { class: "outlet" }))
          : null,
    store.inTab() ? null : h("button", { class: "btn", "data-act": "show", "data-id": r.id }, `Show ${r.syms[0]} on the chart`),
  );

/** @param {ReturnType<typeof read>} r @param {any[]} children */
const line = (r, ...children) =>
  h(
    "li",
    { "data-key": r.id, "data-id": r.id, class: `row${r.unread ? " unread" : ""}${r.open ? " on" : ""}` },
    h("button", { class: "open", "data-act": "expand", "data-id": r.id, "aria-expanded": r.open ? "true" : "false" },
      dot(r.unread ? "unread" : "none"), children),
    r.open ? more(r) : null,
  );

/** The sentence of a row. With no cause there may be a headline, named as only the latest.
 * @param {ReturnType<typeof read>} r @param {string} clamp */
const sentence = (r, clamp) =>
  r.w.text || r.w.latest
    ? h("bdi", { class: `say ${r.open ? "" : clamp}` }, r.w.text || `Latest headline: ${r.w.latest}`)
    : null;

/** One event at the notch: symbol, move, its day, then the grade and the sentence.
 * @param {store.Row} row @param {Part} part */
function card(row, part) {
  const r = read(row, part);
  return line(
    r,
    h("span", { class: "head" }, r.unread ? sr("Unread. ") : null, h("b", { class: "sym" }, r.name),
      r.m.value === null ? null : move(r.m.value, r.a ? t.upTo(r.a) : ""),
      r.unit ? h("span", { class: "unit" }, r.unit) : null),
    r.line && !r.unit ? spark(r.line, "row") : h("span", { class: "spark" }),
    h("span", { class: "at" }, r.at),
    h("span", { class: "grade" }, h("b", {}, r.w.grade), facts(r.basis, true)),
    sentence(r, "clamp2"),
  );
}

/** The same event on one line, for the tab in the terminal.
 * @param {store.Row} row @param {Part} part */
function tabRow(row, part) {
  const r = read(row, part);
  // The names behind "+2", unless the sentence has them.
  const names = r.syms.length > 1 && !r.syms.every((/** @type {string} */ s) => r.w.text.includes(s)) ? t.list(r.syms) : "";
  return line(
    r,
    h("span", { class: "at" }, r.at),
    h("span", { class: "head" }, r.unread ? sr("Unread. ") : null, h("b", { class: "sym" }, r.syms.length > 1 ? t.shortSymbols({ tickers: r.syms }) : r.name),
      r.m.value === null ? null : move(r.m.value, r.a ? t.upTo(r.a) : "")),
    h("span", { class: "grade" }, h("b", {}, r.w.grade)),
    sentence(r, "clamp2") ?? h("span", { class: "say" }),
    h("span", { class: "basis" }, facts([r.unit, names, ...r.basis])),
  );
}

/** @param {(row: store.Row, part: Part) => any} draw */
function rows(draw) {
  const d = store.digestView();
  const shown = state.allQuieter ? d.quieter : d.quieter.slice(0, FIRST);
  const rest = d.quieter.length - shown.length;
  return [
    d.sent.map((r) => draw(r, "")),
    d.held.map((r) => draw(r, "kept for the digest")),
    shown.map((r) => draw(r, "")),
    rest > 0
      ? h("li", { "data-key": "rest", class: "rest" }, h("button", { class: "all", "data-act": "all" }, `and ${rest} more`))
      : null,
  ].flat();
}

export const alertCount = () => {
  const d = store.digestView();
  return d.sent.length + d.held.length + d.quieter.length;
};
/** @param {string[]} names */
const nothingFrom = (names) =>
  !names.length
    ? ""
    : names.length > 3 && names.length < state.tickers.length
      ? `Nothing from the other ${t.inWords(names.length)}`
      : `Nothing from ${t.list(names)}`;

/** `since Thu 16:21` */
export const since = () => ["since ", clock(store.awayFrom())];

/** The tab in the terminal. */
export function alertsTab() {
  const quiet = store.digestView().quiet;
  return alertCount()
    ? [...rows(tabRow), h("li", { "data-key": "quiet", class: "rest" }, nothingFrom(quiet))]
    : [h("li", { "data-key": "none", class: "rest" }, "No alerts, ", since())];
}

/** `Market closes 21:00`. Half days come from the engine's calendar. */
export function nextChange() {
  const at = state.health?.next_session_change;
  const word = t.NEXT[state.tickers[0]?.session];
  return at && word ? [`${word} `, clock(at)] : null;
}

/** A calm day: all five stocks, a line each. */
const calmRow = (/** @type {any} */ k) => {
  const n = store.newsFor(k.symbol).length;
  return h(
    "li",
    { "data-key": k.symbol, class: "calm" },
    h("button", { class: "open", "data-act": "other", "data-sym": k.symbol },
      h("b", { class: "sym" }, k.symbol), move(k.move_day_pct), spark(k.symbol, "calm"),
      h("span", { class: "at" }, n ? t.plural(n, "story").replace("storys", "stories") : "no news")),
  );
};

/** The opened pill. @param {boolean} notch */
export function digest(notch) {
  const d = store.digestView();
  const empty = !alertCount();
  const problem = notice();
  const starting = state.conn === "starting" && !state.tickers.length;
  return h(
    "div",
    { class: "digest", role: "dialog", "aria-label": t.T.awayTitle, "data-key": "digest" },
    notch ? h("div", { class: "camera" }) : null,
    h(
      "header",
      {},
      h("h2", { tabindex: "-1", id: "digest-title" }, empty ? t.T.nothing : t.T.awayTitle),
      h("span", { class: "since" }, empty ? since() : ["since ", clock(state.since || store.awayFrom())]),
      h("button", { class: "x", "data-act": "back", "aria-label": "Close the digest" }),
    ),
    h(
      "div",
      { class: "scroll", "data-scroll": "" },
      problem ? h("p", { class: "notice" }, problem) : null,
      starting ? h("p", { class: "empty" }, t.T.starting) : null,
      h("ul", {}, empty ? state.tickers.map(calmRow) : rows(card)),
    ),
    h(
      "footer",
      {},
      h("span", { class: "quiet" }, empty ? nextChange() : nothingFrom(d.quiet)),
      empty ? null : h("button", { class: "btn", "data-act": "readall" }, "Mark all read"),
      state.host === "pill" ? h("button", { class: "btn", "data-act": "terminal" }, "Open NewsEngine") : null,
    ),
  );
}

/** The one line above the data when something is wrong, worst first. */
export function notice() {
  const now = store.clock.now();
  if (state.conn === "offline") return t.offlineText(state.health?.now, now);
  if (store.noInternet()) return t.noInternetText(state.health.network.offline_since ?? now, now);
  if (store.allStale()) return t.T.allStale;
  if (store.onHold()) return state.health?.price_alerts?.why ?? t.T.hold;
  return "";
}

// ------------------------------------------------------------------ read only what was seen
/** @type {Set<string>} */
const seen = new Set();
/** On screen now, in front of him or not. @type {Set<string>} */
const visible = new Set();
const look = () => {
  if (store.isHere()) for (const id of visible) seen.add(id);
};
store.whenTouched(look);
/** @type {IntersectionObserver | null} */
let watcher = null;

/** Note which rows were really on screen, and mark them read when the list closes, so the dots
 * stay while he reads. */
export function watchRows() {
  const scroll = document.querySelector("[data-scroll]:not([hidden])");
  if (!scroll) {
    if (watcher) {
      watcher.disconnect();
      watcher = null;
      store.markRead([...seen].map((id) => state.alerts.get(id)));
      seen.clear();
      visible.clear();
    }
    return;
  }
  watcher ??= new IntersectionObserver(
    (entries) => {
      for (const e of entries) {
        const id = /** @type {HTMLElement} */ (e.target).dataset.id;
        if (id) visible[e.isIntersecting ? "add" : "delete"](id);
      }
      look();
    },
    { root: scroll, threshold: 0.6 },
  );
  for (const row of scroll.querySelectorAll("li[data-id]")) watcher.observe(row);
}
