// @ts-check
// The full-screen page: five stocks on the left, one stock on the right with its reason above
// its chart, and its news below. The alerts are a tab beside the news.

import { alertCount, alertsTab, notice, since } from "./digest.js";
import { byId, h, update } from "./dom.js";
import { axisEnd, spark } from "./line.js";
import { clock, dot, facts, move, num, outletLinks, sep, sr, toldWith } from "./parts.js";
import * as store from "./store.js";
import { state } from "./store.js";
import * as t from "./text.js";

const ROWS = 9; // the most rows the news panel makes room for
const FEW = 6; // fewer stories than this leave room for those of the other stocks

// ------------------------------------------------------------------ header
export function drawHeader() {
  const now = store.clock.now();
  const session = state.tickers[0]?.session;
  const next = state.health?.next_session_change;
  const until = { pre: "opens", regular: "until", post: "until", closed: "until" }[/** @type {string} */ (session)];
  update(
    byId("market"),
    state.health
      ? [
          h("span", { class: "session" }, h("b", {}, t.SESSION[session] ?? ""),
            Date.parse(next) > now && until && !store.isReplay() ? [` ${until} `, clock(next)] : null),
          h("span", { class: "clock", title: `${t.nyTime(now)} in New York` },
            store.isEarlier(state.tickers[0]) ? `${t.weekday(now)} ` : null, num(t.time(now)), " UK"),
          store.isReplay() ? h("span", { class: "chip" }, `Replay ${t.day(now)}`) : null,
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
/** `Microsoft` for `Microsoft Corporation`. @param {string} name */
const shortName = (name) =>
  t.tidy(name).replace(/,?\s+(Corporation|Corp\.?|Inc\.?|Ltd\.?|plc)$/i, "").replace(/\.com$/i, "");

/** The alert a stock's reason comes from: the newest one that names it, from the day of the
 * prices on screen. @param {any} k */
const alertOf = (k) => store.alertsOfDay(k, k.symbol)[0];
/** The newest story, but never a listicle, a price comment or an insider form [O-80].
 * @param {string} sym */
const companyNews = (sym) => store.newsFor(sym).find((s) => !t.NEVER_QUOTED.includes(s.event_type));

/** One quiet line under a small chart. The sentence of the stock on screen stands beside it
 * in full, so here only its grade is said. @param {any} k */
function note(k) {
  if (k.price === null) return "No price yet";
  if (k.stale) return ["old, ", clock(k.as_of)];
  const a = alertOf(k);
  if (a) {
    const w = toldWith(a);
    // Said once: the same sentence under every stock of a group would read as several events.
    const text = a.kind === "market_wide" ? "" : w.text;
    if (k.symbol === state.sel) return h("b", {}, w.grade); // its time stands beside it
    return [h("b", {}, w.grade), ...(text ? [sep(), h("bdi", { class: "told" }, text)] : [" at ", clock(a.created_at)])];
  }
  const s = companyNews(k.symbol);
  if (!s) return store.newsFor(k.symbol).length ? "Only minor news" : "No news in 24 hours";
  if (k.symbol === state.sel) return ""; // it stands in the list
  return [clock(s.first_seen), h("bdi", {}, ` ${t.tidy(s.headline)}`)];
}

export function drawWatchlist() {
  update(
    byId("watchlist"),
    state.tickers.map((k) => {
      const unread = store.unreadFor(k.symbol).length;
      const on = k.symbol === state.sel;
      return h(
        "li",
        { "data-key": k.symbol },
        h(
          "button",
          {
            class: `stock${k.stale && k.price !== null ? " old" : ""}`,
            "data-act": "stock",
            "data-sym": k.symbol,
            "aria-current": on ? "true" : "false",
          },
          h("span", { class: "sym" }, h("b", {}, k.symbol), unread ? [dot("unread"), sr(" unread alert")] : null),
          h("span", { class: "px" }, t.price(k.price)),
          h("span", { class: "co" }, shortName(k.company)),
          h("span", { class: "mv" }, move(k.move_day_pct)),
          spark(k.symbol, "watch"),
          h("span", { class: "note" }, note(k)),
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
  update(byId("notice"), problem ? h("span", {}, problem) : null);
  byId("notice").hidden = !problem;
  const v = k && !k.stale ? (k.move_day_pct ?? 0) : 0;
  byId("main").dataset.day = Math.abs(v) < 1 ? "flat" : v > 0 ? "up" : "down";
  if (!k) {
    update(byId("hero"), h("p", { class: "name" }, "\u00a0"), h("p", { class: "price" }, state.slow || state.health ? "--" : "\u00a0"));
    state.shown = null;
    update(byId("why"), state.slow ? h("p", { class: "reason soft" }, t.T.starting) : null);
    return;
  }
  const at = k.as_of ? [clock(k.as_of), " UK"] : null;
  const today = t.nyDay(k.as_of ?? now) === t.nyDay(now) ? "today" : `on ${t.nyDay(k.as_of)}`;
  update(
    byId("hero"),
    h("p", { class: "name" }, h("span", {}, shortName(k.company)), h("b", { class: "sym" }, k.symbol)),
    h("p", { class: `price${k.stale ? " old" : ""}` }, bigPrice(k.price)),
    h("p", { class: `day${k.stale ? " old" : ""}` }, move(k.move_day_pct), h("span", {}, today)),
    h(
      "p",
      { class: "when" },
      facts([
        !at ? "no price yet" : k.session === "closed" ? h("span", {}, "Market closed · last price ", at) : k.stale ? h("span", {}, "old price, ", at) : h("span", {}, "at ", at),
        k.confidence === "low" && k.price !== null ? "low confidence" : "",
        k.ref_provisional ? "close not confirmed" : "",
      ]),
    ),
  );
  drawWhy(k, now);
}

/** A mono point leaves a hole at this size, so it stands closer. @param {number | null} p */
const bigPrice = (p) => {
  const [whole, cents] = t.price(p).split(".");
  return cents ? [whole, h("span", { class: "point" }, "."), cents] : whole;
};

/** Is the time of this alert written on the chart below? @param {any} a */
const onChart = (a) => {
  const line = store.dayLine(state.sel, state.pre);
  const at = Date.parse(a.created_at);
  return a.tier === "interrupt" && !state.table && line.length > 0 && at >= line[0].t &&
    at <= axisEnd(line, store.ticker(state.sel));
};

/** "All five are under 1%", when that is so. With prices of an earlier day it says which. */
function calm() {
  const all = state.tickers;
  if (all.length < 2 || all.some((k) => k.stale || typeof k.move_day_pct !== "number")) return "";
  const top = [...all].sort((a, b) => Math.abs(b.move_day_pct) - Math.abs(a.move_day_pct))[0];
  const then = store.isEarlier(top) ? t.nyWeekday(top.as_of) : "";
  if (then && all.some((k) => store.priceDay(k) !== store.priceDay(top))) return "";
  if (Math.abs(top.move_day_pct) >= 1) {
    return [`The largest move ${then ? `on ${then} was` : "is"} ${top.symbol} `, num(t.pct(top.move_day_pct))];
  }
  const who = all.length === 2 ? "Both" : `All ${t.inWords(all.length)}`;
  return then ? `${who} were under 1% on ${then}` : `${who} are under 1%`;
}

/** "No alerts today.", or of the day the prices are from. @param {any} k */
function noAlert(k) {
  const day = store.isEarlier(k) ? `on ${t.nyWeekday(k.as_of)}` : "today";
  if (!store.knowsDay(k)) return k.session === "closed" ? "Market closed." : t.T.noAlert;
  return store.alertsOfDay(k).length ? `No alert for ${shortName(k.company)} ${day}.` : `No alerts ${day}.`;
}

/** @param {any} k @param {number} now */
function drawWhy(k, now) {
  const d = state.detail[k.symbol];
  const box = byId("why");
  // The alert in the list is newer than the copy inside the detail answer.
  const last = d?.last_alert && (state.alerts.get(d.last_alert.id) ?? d.last_alert);
  const byAlert = last && (d.why_source === "alert" || last.reason_status === "pending");
  // The engine names an alert for 24 hours. While its prices still stand here on a Sunday, so
  // does their reason.
  const a = store.whyOf(k.symbol, byAlert ? last : store.isEarlier(k) ? alertOf(k) : null);
  state.shown = a?.id ?? null;
  if (!d && !a) {
    update(box);
    return;
  }
  box.dataset.kind = a ? "alert" : "quiet";
  if (!a) {
    // Its news stands in the list below and is not said twice.
    const minor = store.newsFor(k.symbol).length > 0 && !companyNews(k.symbol);
    update(
      box,
      h("p", { class: "grade" }, calm()),
      h("p", { class: "reason soft" }, noAlert(k)),
      minor ? h("p", { class: "latest" }, t.T.onlyMinor) : null,
    );
    return;
  }
  const story = t.mayName(a) ? store.storyById(a.story_id, t.symbols(a)) : undefined;
  const w = toldWith(a, story);
  // The number of a group alert is not this stock's: show its own move then, or none.
  const group = a.kind === "market_wide";
  const own = group ? store.ownMoveAt(k.symbol, Date.parse(a.created_at)) : null;
  const m = t.alertMove(a, now);
  const drift = !group && !a.price_stale && typeof a.move_prev_close_pct === "number" && typeof k.move_day_pct === "number";
  const was =
    drift && store.sameDay(a, k) && Math.abs(a.move_prev_close_pct - k.move_day_pct) >= 1
      ? ["was ", num(t.pct(a.move_prev_close_pct)), " at the alert"]
      : null;
  const elsewhere = t.otherDay(a.created_at, now) ? "" : t.company(t.symbols(a), state.tickers);
  const sources = story?.sources?.length ? story.sources : (a.sources ?? []);
  const said = w.text || elsewhere;
  update(
    box,
    h(
      "p",
      { class: "grade" },
      h("b", {}, said ? w.grade : "Price move"),
      facts(
        [
          w.basis,
          w.claude ? "written by Claude" : "",
          onChart(a) ? null : h("span", {}, "alert ", clock(a.created_at)),
          a.tier === "interrupt" ? "" : "kept for the digest",
        ],
        true,
      ),
    ),
    // Nothing to add to "no clear cause yet": then those words are the sentence.
    h("bdi", { class: "reason", title: said }, said || `${w.grade}.`),
    w.latest ? h("p", { class: "latest" }, h("span", {}, "Latest headline"), h("bdi", { class: "cut" }, w.latest)) : null,
    h(
      "p",
      { class: "facts" },
      facts([
        own === null ? null : h("span", {}, h("span", { class: "sym" }, k.symbol), " ", move(own), " at ", clock(a.created_at)),
        group && t.symbols(a).length && !t.symbols(a).every((s) => said.includes(s)) ? t.list(t.symbols(a)) : null,
        !group && m.value !== null && m.unit !== "today" && !(m.unit === "that day" && store.sameDay(a, k))
          ? h("span", {}, move(m.value), ` ${[m.unit, m.rest].filter(Boolean).join(" ")}`)
          : null,
        m.value === null ? [m.unit, m.rest].filter(Boolean).join(", ") : null,
        was && h("span", {}, was),
        group || !sources.length ? null : h("span", { class: "links" }, outletLinks(sources, story?.outlets).slice(0, 4)),
        w.basis ? null : w.count,
        group ? null : t.foundLater(a, story),
      ]),
    ),
  );
}

// ------------------------------------------------------------------ news
/** @param {any} s @param {boolean} on @param {any} tail @param {any} lead */
const newsRow = (s, on, lead, tail) => {
  const names = outletLinks(s.sources, s.outlets, on);
  const minor = t.NEVER_QUOTED.includes(s.event_type);
  const weight = minor ? " minor" : s.heavy || s.critical ? " heavy" : "";
  return h(
    "li",
    { "data-key": s.id, "data-id": s.id, "data-sym": s.ticker, "data-act": lead.act, class: `item${on ? " on" : ""}${weight}` },
    h("span", { class: lead.sym ? "sym" : "key", "aria-hidden": lead.sym ? null : "true" }, lead.text),
    h("span", { class: "at" }, clock(s.first_seen)),
    h(
      "button",
      { class: "headline", "data-act": lead.act, "data-id": s.id, "data-sym": s.ticker, "aria-current": on ? "true" : "false" },
      lead.sym ? null : sr(`${lead.text}. `),
      h("bdi", { class: on ? "" : "cut" }, t.tidy(s.headline)),
    ),
    h(
      "span",
      { class: "who" },
      tail
        ? h("span", {}, tail)
        : [
            // On a long list a warning on every row is no warning: only where it counts.
            s.unconfirmed && (s.heavy || s.critical) ? h("span", {}, "unconfirmed") : null,
            h("span", { class: "links" }, on ? names : names.slice(0, 3)),
            !on && names.length > 3 ? num(`+${names.length - 3}`) : null,
          ],
      tail && on ? h("span", { class: "links" }, names) : null,
    ),
  );
};

export function drawNews() {
  const tab = store.inTab() && state.layer === "digest";
  const news = store.newsFor(state.sel);
  const loaded = Boolean(state.stories[state.sel]);
  const { marks } = store.unread();
  const count = alertCount();
  update(
    byId("tabs"),
    h("button", { class: "tab", id: "tab-news", "data-act": "news", "aria-pressed": tab ? "false" : "true" },
      "News", h("span", { class: "n" }, loaded ? String(news.length) : "")),
    h("button", { class: "tab", id: "tab-alerts", "data-act": "alerts", "aria-pressed": tab ? "true" : "false" },
      "Alerts", h("span", { class: "n" }, String(count)), marks.length ? [dot("unread"), sr("unread")] : null),
    tab && count
      ? h("span", { class: "tail" }, h("span", {}, since()), h("button", { class: "btn", "data-act": "readall" }, "Mark all read"))
      : null,
  );
  // As high as the news of the day needs, and the chart takes the rest. Counted over all stocks,
  // so nothing moves when he looks at another one.
  const silent = state.tickers.some((k) => !store.newsFor(k.symbol).length) ? 1 : 0; // "No news" is a row too
  const rows = state.health ? Math.max(state.recent.length + silent, count) : ROWS;
  byId("app").style.setProperty("--rows", String(Math.min(ROWS, rows)));
  byId("news-list").hidden = tab;
  byId("alerts-list").hidden = !tab;
  update(byId("alerts-list"), tab ? alertsTab() : null);
  if (tab) return;

  const lead = state.detail[state.sel]?.last_alert;
  const a = lead && (state.alerts.get(lead.id) ?? lead);
  const above = a && t.mayName(a) && ["likely", "possible"].includes(a.cause) ? a.story_id : null;
  const others = news.length < FEW ? state.recent.filter((s) => s.ticker !== state.sel).slice(0, 30) : [];
  update(
    byId("news-list"),
    news.map((s, i) => newsRow(s, s.id === state.story, { act: "story", text: String(i + 1) }, s.id === above ? "cause, above" : null)),
    loaded && !news.length ? h("li", { "data-key": "none", class: "rest" }, t.T.noNews) : null,
    news.length >= 100 ? h("li", { class: "rest" }, t.T.newest) : null,
    others.length ? h("li", { "data-key": "others", class: "rest" }, "Other stocks") : null,
    others.map((s) => newsRow(s, false, { act: "other", text: s.ticker, sym: true }, null)),
  );
}

// ------------------------------------------------------------------ help
const KEYS = [
  ["1 to 5", "Pick a stock"],
  ["N", "Go to the news"],
  ["J  K", "Next and previous story"],
  ["O", "Open the story in a new tab"],
  ["D", "Alerts, and back to the news"],
  ["P", "Show or hide pre-market"],
  ["Esc", "Close, one step at a time"],
];
const LEGEND = [
  ["mk", "News. The number matches the list, 1 is the newest"],
  ["cl", "Last close. The line has one colour for the day: up or down from here"],
  ["al", "An alert went out. Amber until it is read"],
  ["bd", "Outside market hours. A flat evening is drawn narrower, after a break"],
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
      h("button", { class: "x", "data-act": "back", "aria-label": "Close help" }),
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
            const word = off ? "off" : bad ? "trouble" : p.last_ok ? ["ok ", clock(p.last_ok)] : "not used yet";
            return h(
              "li",
              {},
              dot(off ? "none" : bad ? "off" : "live"),
              h("span", {}, t.outlet(p.name.replace(/_news$/, ""))),
              h("span", { class: "dim" }, kind),
              h("span", { class: bad ? "bad" : "dim" }, word),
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
