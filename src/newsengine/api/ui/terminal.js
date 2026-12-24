// @ts-check
// The full-screen page: five stocks on the left, one stock in the middle, its news on the right.

import { notice } from "./digest.js";
import { GAP } from "./chart.js";
import { byId, h, svg, update } from "./dom.js";
import { dot, move, outletLinks, sr } from "./parts.js";
import * as store from "./store.js";
import { state } from "./store.js";
import * as t from "./text.js";

// ------------------------------------------------------------------ header
export function drawHeader() {
  const now = store.clock.now();
  const session = state.tickers[0]?.session;
  const known = Boolean(state.health);
  update(
    byId("market"),
    known
      ? [
          h("b", {}, t.SESSION[session] ?? ""),
          h("span", {}, `${t.time(now)} UK`),
          h("span", { class: "wide" }, `${t.nyTime(now)} New York`),
          store.isReplay() ? h("span", { class: "tag strong" }, `REPLAY ${t.day(now)}`) : null,
        ]
      : state.slow
        ? h("span", {}, t.T.starting)
        : null,
  );
  const words = { live: "live", starting: "connecting", offline: "offline" };
  update(byId("conn"), dot(state.conn === "live" ? "live" : "off"), words[state.conn]);
  const { marks } = store.unread();
  document.title = `${marks.length ? `(${marks.length}) ` : ""}NewsEngine`;
}

// ------------------------------------------------------------------ watchlist
/** @param {string} sym @param {number | null} ref */
function spark(sym, ref) {
  const line = state.prices[sym] ?? [];
  if (line.length < 2) return h("span", { class: "spark" });
  const every = Math.max(1, Math.floor(line.length / 90));
  // Both sides of a hole are always kept, so it shows here as it does on the big chart.
  const hole = (/** @type {number} */ i) => i > 0 && i < line.length && line[i].t - line[i - 1].t > GAP;
  const some = line.filter((_, i) => i % every === 0 || i === line.length - 1 || hole(i) || hole(i + 1));
  const base = ref ?? line[0].p;
  let lo = base * 0.99;
  let hi = base * 1.01;
  for (const { p } of some) {
    lo = Math.min(lo, p);
    hi = Math.max(hi, p);
  }
  const span = Math.max(1, line[line.length - 1].t - line[0].t);
  const x = (/** @type {number} */ at) => (((at - line[0].t) / span) * 100).toFixed(2);
  const holes = new Set(line.filter((p, i) => i && p.t - line[i - 1].t > GAP));
  const y = (/** @type {number} */ p) => (((hi - p) / (hi - lo)) * 24 + 2).toFixed(2);
  const d = some.map((p, i) => (i && !holes.has(p) ? `H${x(p.t)}V${y(p.p)}` : `M${x(p.t)} ${y(p.p)}`)).join("");
  return svg(
    "svg",
    { class: "spark", viewBox: "0 0 100 28", preserveAspectRatio: "none", "aria-hidden": "true" },
    svg("line", { class: "close", x1: 0, x2: 100, y1: y(base), y2: y(base) }),
    svg("path", { d }),
  );
}

/** `Microsoft` for `Microsoft Corporation`. @param {string} name */
const shortName = (name) => t.tidy(name).replace(/,?\s+(Corporation|Corp\.?|Inc\.?|Ltd\.?|plc)$/i, "");

export function drawWatchlist() {
  const now = store.clock.now();
  update(
    byId("watchlist"),
    state.tickers.map((k, i) => {
      const unread = store.unreadFor(k.symbol).length;
      const old = k.stale && k.price !== null;
      return h(
        "li",
        { "data-key": k.symbol },
        h(
          "button",
          {
            class: `stock${old ? " old" : ""}`,
            "data-act": "stock",
            "data-sym": k.symbol,
            "aria-current": k.symbol === state.sel ? "true" : "false",
          },
          h("span", { class: "key", "aria-hidden": "true" }, String(i + 1)),
          h("b", { class: "sym" }, k.symbol, unread ? [dot("unread"), sr(" unread alert")] : null),
          h("span", { class: "px" }, t.price(k.price)),
          h("span", { class: "dim co" }, shortName(k.company)),
          h("span", { class: "mv" }, move(k.move_day_pct)),
          spark(k.symbol, k.ref_price),
          old
            ? h("span", { class: "dim note" }, `old, ${t.when(k.as_of, now)}`)
            : k.price === null
              ? h("span", { class: "dim note" }, "no price yet")
              : null,
        ),
      );
    }),
  );
}

// ------------------------------------------------------------------ one stock
export function drawStock() {
  const k = store.ticker(state.sel);
  const now = store.clock.now();
  const problem = notice();
  update(byId("notice"), problem ? [h("b", { "aria-hidden": "true" }, "!"), h("span", {}, problem)] : null);
  byId("notice").hidden = !problem;
  if (!k) {
    update(
      byId("hero"),
      h("p", { class: "name" }, h("b", {}, "--")),
      h("p", { class: "big" }, h("strong", {}, "--")),
    );
    update(byId("why"), state.slow ? h("p", { class: "text dim" }, t.T.starting) : null);
    return;
  }
  const closed = k.session === "closed";
  const asOf = !k.as_of
    ? "no price yet"
    : closed
      ? `Market closed · last price ${t.when(k.as_of, now)} UK`
      : k.stale
        ? `old price, from ${t.when(k.as_of, now)} UK`
        : `at ${t.when(k.as_of, now)} UK`;
  update(
    byId("hero"),
    h("p", { class: "name" }, h("b", {}, k.symbol), h("span", { class: "dim" }, t.tidy(k.company))),
    h(
      "p",
      { class: `big${k.stale ? " old" : ""}` },
      h("strong", {}, t.price(k.price)),
      move(k.move_day_pct),
      h("span", { class: "dim" }, t.nyDay(k.as_of ?? now) === t.nyDay(now) ? "today" : `on ${t.nyDay(k.as_of)}`),
      h("span", { class: "dim at" }, asOf),
      k.confidence === "low" && k.price !== null ? h("span", { class: "tag" }, "low confidence") : null,
      k.ref_provisional ? h("span", { class: "tag" }, "close not confirmed") : null,
    ),
  );
  drawWhy(k, now);
}

/** @param {any} k @param {number} now */
function drawWhy(k, now) {
  const d = state.detail[k.symbol];
  const box = byId("why");
  if (!d) {
    update(box);
    return;
  }
  // The alert in the list is newer than the copy inside the detail answer.
  const a = d.last_alert && (state.alerts.get(d.last_alert.id) ?? d.last_alert);
  const byAlert = a && (d.why_source === "alert" || a.reason_status === "pending");
  box.dataset.kind = byAlert ? "alert" : "quiet";
  if (!byAlert) {
    // The newest story, but never a listicle, a price comment or an insider form [O-80].
    const news = store.newsFor(k.symbol);
    const story = news.find((s) => !t.NEVER_QUOTED.includes(s.event_type));
    const label = !story ? "QUIET" : story === news[0] ? "LATEST HEADLINE" : "LATEST COMPANY NEWS";
    update(
      box,
      h("p", { class: "label" }, label, story ? h("span", {}, t.when(story.first_seen, now)) : null),
      h("bdi", { class: "text clamp3" }, story ? t.tidy(story.headline) : news.length ? t.T.onlyMinor : t.T.noNews),
      story ? h("p", { class: "facts" }, facts(null, story)) : null,
    );
    return;
  }
  const w = t.why(a);
  const story = t.mayName(a) ? store.storyById(a.story_id, t.symbols(a)) : undefined;
  // The number of a group alert is not this stock's: show its own move then, or none.
  const group = a.kind === "market_wide";
  const own = group ? store.ownMoveAt(k.symbol, Date.parse(a.created_at)) : null;
  const m = t.alertMove(a, now);
  const drift = !group && !a.price_stale && typeof a.move_prev_close_pct === "number" && typeof k.move_day_pct === "number";
  const was =
    drift && !t.otherDay(a.created_at, now) && Math.abs(a.move_prev_close_pct - k.move_day_pct) >= 1
      ? `was ${t.pct(a.move_prev_close_pct)} at ${t.time(a.created_at)}`
      : "";
  const lead = m.value === null ? [m.unit, m.rest].filter(Boolean).join(", ") : "";
  update(
    box,
    h("p", { class: "label" }, w.label, h("span", {}, t.when(a.created_at, now)), a.tier === "interrupt" ? null : h("span", {}, "kept for the digest")),
    h("bdi", { class: "text clamp3" }, w.text),
    h(
      "p",
      { class: "facts" },
      own === null ? null : h("span", {}, `${k.symbol} `, move(own), ` at ${t.time(a.created_at)}`),
      !group && m.value !== null && m.unit !== "today"
        ? h("span", {}, move(m.value), ` ${[m.unit, m.rest].filter(Boolean).join(" ")}`)
        : null,
      lead ? h("span", {}, lead) : null,
      was ? h("span", {}, was) : null,
      group ? null : facts(a, story, t.countsOutlets(w.text)),
    ),
  );
}

/** Outlets with links, how well confirmed, and when it was found.
 * @param {any} a @param {any} story @param {boolean} [counted] the sentence says how many */
function facts(a, story, counted = false) {
  const sources = story?.sources?.length ? story.sources : (a?.sources ?? []);
  const outlets = story?.outlets ?? [];
  const count = outlets.length || sources.length;
  if (!count) return [];
  const unconfirmed = story ? story.unconfirmed : a?.corroboration === "single_source";
  const later = a ? t.foundLater(a, story) : "";
  const named = outletLinks(sources, outlets).slice(0, 4);
  return [
    h("span", { class: "links" }, named),
    counted ? null : h("span", { class: unconfirmed ? "tag" : "" }, t.outletCount(count, unconfirmed)),
    later ? h("span", {}, later) : null,
  ];
}

// ------------------------------------------------------------------ news
export function drawNews() {
  const news = store.newsFor(state.sel);
  const loaded = Boolean(state.stories[state.sel]);
  const now = store.clock.now();
  const alerted = new Set(store.interrupts().map((a) => a.story_id));
  update(byId("news-title"), "News ", h("b", {}, state.sel), h("span", { class: "n" }, loaded ? String(news.length) : ""));
  update(
    byId("news-list"),
    news.map((s, i) => {
      const on = s.id === state.story;
      const names = outletLinks(s.sources, s.outlets, on);
      const extra = names.length - 3;
      return h(
        "li",
        { "data-key": s.id, "data-id": s.id, "data-act": "story", class: on ? "on" : "" },
        h("span", { class: "key", "aria-hidden": "true" }, String(i + 1)),
        h(
          "button",
          { class: "headline", "data-act": "story", "data-id": s.id, "aria-current": on ? "true" : "false" },
          sr(`${i + 1}. `),
          h("bdi", { class: on ? "" : "clamp2" }, t.tidy(s.headline)),
        ),
        h(
          "p",
          { class: "facts" },
          h("span", {}, t.when(s.first_seen, now)),
          h("span", { class: "links" }, on ? names : names.slice(0, 3)),
          !on && extra > 0 ? h("span", {}, `+${extra}`) : null,
          s.unconfirmed ? h("span", { class: "tag" }, t.outletCount(1, true)) : null,
          alerted.has(s.id) ? h("span", { class: "tag strong" }, "alerted") : null,
        ),
      );
    }),
    loaded && !news.length ? h("li", { class: "empty" }, t.T.noNews) : null,
    news.length >= 100 ? h("li", { class: "empty" }, t.T.newest) : null,
  );
}

// ------------------------------------------------------------------ help
const KEYS = [
  ["1 to 5", "Pick a stock"],
  ["N", "Go to the news"],
  ["J  K", "Next and previous story"],
  ["O", "Open the story in a new tab"],
  ["D", "Open or close the digest"],
  ["Esc", "Close, one step at a time"],
];
const LEGEND = [
  ["mk", "News. The number matches the list, 1 is the newest"],
  ["cl", "Previous close"],
  ["al", "An alert went out"],
  ["bd", "Outside market hours"],
];

export function drawHelp() {
  const box = /** @type {HTMLDialogElement} */ (byId("help"));
  if (state.layer !== "help") {
    if (box.open) box.close();
    return;
  }
  const now = store.clock.now();
  const providers = state.health?.providers ?? [];
  update(
    box,
    h(
      "header",
      {},
      h("h2", {}, "Keys and sources"),
      h("button", { class: "x", "data-act": "back", "aria-label": "Close help" }, "esc"),
    ),
    h("div", { class: "cols" },
      h(
        "section",
        {},
        h("h3", {}, "Keys"),
        h("dl", { class: "keys" }, KEYS.flatMap(([k, v]) => [h("dt", {}, h("kbd", {}, k)), h("dd", {}, v)])),
        h("label", {}, h("input", { type: "checkbox", "data-act": "letters", checked: state.letterKeys }), "Single letter keys"),
        h("label", {}, h("input", { type: "checkbox", "data-act": "table", checked: state.table }), "Show the chart as a table"),
      ),
      h(
        "section",
        {},
        h("h3", {}, "On the chart"),
        h("dl", { class: "legend" }, LEGEND.flatMap(([k, v]) => [h("dt", {}, h("i", { class: `lg ${k}`, "aria-hidden": "true" }, k === "mk" ? "1" : "")), h("dd", {}, v)])),
        h("h3", {}, "Sources"),
        h(
          "ul",
          { class: "sources" },
          providers.map((/** @type {any} */ p) => {
            const off = p.enabled === false;
            const bad = !off && ((p.breaker && p.breaker !== "closed") || p.consecutive_failures > 0);
            const kind = p.kind === "price" ? "prices" : p.kind === "enricher" ? "lookups" : "news";
            const word = off ? "off" : bad ? "trouble" : p.last_ok ? `ok ${t.when(p.last_ok, now)}` : "not used yet";
            return h(
              "li",
              {},
              dot(off ? "none" : bad ? "off" : "live"),
              h("span", {}, t.outlet(p.name.replace(/_news$/, ""))),
              h("span", { class: "dim" }, kind),
              h("span", { class: bad ? "tag" : "dim" }, word),
              bad && p.last_error ? h("p", { class: "dim" }, t.tidy(p.last_error)) : null,
            );
          }),
        ),
        state.health && !state.health.summariser?.enabled ? h("p", { class: "dim" }, t.T.noClaude) : null,
      ),
    ),
  );
  if (!box.open) box.showModal();
}
