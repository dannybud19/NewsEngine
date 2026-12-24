// @ts-check
// "While you were away": what was pushed, what was held back, then the quieter rows.

import { h, link } from "./dom.js";
import { dot, move, outletLinks, sr } from "./parts.js";
import * as store from "./store.js";
import * as t from "./text.js";
import { state } from "./store.js";

const FIRST = 5; // quieter rows before "and N more"

/** @param {store.Row} row @param {"sent" | "held" | "quiet"} part */
function digestRow(row, part) {
  const a = row.alert;
  const item = row.item;
  const now = store.clock.now();
  const syms = a ? t.symbols(a) : item.ticker.split(/[^A-Z.]+/).filter(Boolean);
  const named = !a || t.mayName(a);
  const story = named ? store.storyById(a?.story_id ?? item?.story_id, syms) : undefined;
  const unread = store.isUnread(a);
  const open = state.expanded.has(row.id);
  const found = a && store.causeFound(a);
  const m = a ? t.alertMove(a, now) : { value: item.move_pct, unit: "", rest: "" };
  // Two stories about one event, joined by the engine: "A / B" in one row, two links.
  const paired = Array.isArray(item?.urls);
  const text = !a ? t.tidy(item.one_line) : t.why(paired ? { ...a, reason: item.one_line } : a).text;
  const unconfirmed = item ? item.unconfirmed : a?.corroboration === "single_source";
  const event = named && a?.kind !== "market_wide" ? t.EVENT[item?.event_type ?? story?.event_type ?? ""] : "";
  const outlets = story?.outlets ?? [];
  const sources = story?.sources?.length ? story.sources : (a?.sources ?? []);
  const count = outlets.length || new Set(sources.map((/** @type {any} */ s) => s.outlet)).size;
  let outletFact = "";
  if (a && a.kind !== "market_wide" && count) outletFact = t.outletCount(count, unconfirmed);
  else if (named && unconfirmed) outletFact = t.outletCount(1, true);
  const facts = [
    t.countsOutlets(text) ? "" : outletFact,
    a ? t.foundLater(a, story) : "",
  ].filter(Boolean);
  const name = syms.length > 3 ? t.shortSymbols({ tickers: syms }) : syms.join(" ");
  return h(
    "li",
    { "data-key": row.id, "data-id": row.id, class: `row ${part}${unread ? " unread" : ""}` },
    h(
      "button",
      { class: "open", "data-act": "expand", "data-id": row.id, "aria-expanded": open ? "true" : "false" },
      dot(unread ? "unread" : "none"),
      h(
        "span",
        { class: "head" },
        unread ? sr("Unread. ") : null,
        h("b", {}, name),
        m.value === null ? null : move(m.value, a ? t.upTo(a) : ""),
        h("span", { class: "dim unit" }, m.unit),
        found ? h("span", { class: "tag strong" }, "cause found") : null,
        item?.critical ? h("span", { class: "tag strong" }, "critical") : null,
      ),
      h("span", { class: "dim at" }, a ? t.when(a.created_at, now) : ""),
      h("bdi", { class: `say ${open ? "" : "clamp2"}` }, text),
    ),
    facts.length || event
      ? h(
          "p",
          { class: "facts" },
          event ? h("span", { class: "tag" }, event) : null,
          facts.map((f) => h("span", {}, f)),
        )
      : null,
    open
      ? h(
          "div",
          { class: "more" },
          syms.length > 3 ? h("p", { class: "dim" }, t.list(syms)) : null,
          m.rest ? h("p", { class: "dim" }, m.rest.replace(/^\(|\)$/g, "")) : null,
          paired
            ? h("p", { class: "links" }, item.urls.map((/** @type {string} */ u, /** @type {number} */ i) =>
                  link(u, [i ? "Second story" : "First story"], { class: "outlet" })))
            : sources.length
              ? h("p", { class: "links" }, outletLinks(sources, outlets, true))
              : item?.url
                ? h("p", { class: "links" }, link(item.url, ["Open the story"], { class: "outlet" }))
                : null,
          h("button", { class: "btn", "data-act": "show", "data-id": row.id }, `Show ${syms[0]} on the chart`),
        )
      : null,
  );
}

/** @param {string} title @param {string} note @param {any[]} rows @param {any} [after] */
const part = (title, note, rows, after) =>
  rows.length
    ? h(
        "section",
        { "data-key": title, "aria-label": title },
        h("h3", {}, title, h("span", { class: "n" }, String(rows.length)), h("span", { class: "note" }, note)),
        h("ul", {}, rows),
        after,
      )
    : null;

/** @param {boolean} notch */
export function digest(notch) {
  const d = store.digestView();
  const now = store.clock.now();
  const shown = state.allQuieter ? d.quieter : d.quieter.slice(0, FIRST);
  const rest = d.quieter.length - shown.length;
  const empty = !d.sent.length && !d.held.length && !d.quieter.length;
  const problem = notice();
  return h(
    "div",
    { class: "digest", role: "dialog", "aria-label": t.T.awayTitle, "data-key": "digest" },
    notch ? h("div", { class: "camera" }) : null,
    h(
      "header",
      {},
      h("h2", { tabindex: "-1", id: "digest-title" }, t.T.awayTitle),
      h("span", { class: "dim" }, `since ${t.when(store.awayFrom(), now)} UK`),
      h("button", { class: "x", "data-act": "back", "aria-label": "Close the digest" }, "esc"),
    ),
    h(
      "div",
      { class: "scroll", "data-scroll": "" },
      problem ? h("p", { class: "notice" }, h("b", { "aria-hidden": "true" }, "!"), problem) : null,
      empty
        ? h("p", { class: "empty" }, state.conn === "starting" ? t.T.starting : t.T.nothing)
        : null,
      part("Alerts", "", d.sent.map((r) => digestRow(r, "sent"))),
      part("Held back", "outside work hours or over the limit", d.held.map((r) => digestRow(r, "held"))),
      part(
        "Quieter",
        "",
        shown.map((r) => digestRow(r, "quiet")),
        rest > 0 ? h("button", { class: "all", "data-act": "all" }, `and ${rest} more`) : null,
      ),
    ),
    h(
      "footer",
      {},
      h("span", { class: "dim quiet" }, d.quiet.length && !empty ? `Nothing from ${t.list(d.quiet)}` : ""),
      h("button", { class: "btn", "data-act": "readall", disabled: empty }, "Mark all read"),
      state.host === "pill" ? h("button", { class: "btn", "data-act": "terminal" }, "Terminal") : null,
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
/** @type {IntersectionObserver | null} */
let watcher = null;

/** Note which rows were really on screen, and mark them read when the digest closes, so the
 * dots stay while he reads. @param {HTMLElement} root */
export function watchRows(root) {
  const scroll = root.querySelector("[data-scroll]");
  if (!scroll) {
    if (watcher) {
      watcher.disconnect();
      watcher = null;
      store.markRead([...seen].map((id) => state.alerts.get(id)));
      seen.clear();
    }
    return;
  }
  watcher ??= new IntersectionObserver(
    (entries) => {
      for (const e of entries) {
        const id = /** @type {HTMLElement} */ (e.target).dataset.id;
        if (e.isIntersecting && id) seen.add(id);
      }
    },
    { root: scroll, threshold: 0.6 },
  );
  for (const row of scroll.querySelectorAll("li[data-id]")) watcher.observe(row);
}
