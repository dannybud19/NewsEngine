// @ts-check
// The one place that holds state, and the one place for every value worked out from it.

import { causeRank, day, nyDay, symbols, weekday } from "./text.js";

/** @typedef {any} Alert */

const MIN = 60_000;
const HOUR = 60 * MIN;
const DAY = 24 * HOUR;

export const state = {
  /** @type {"terminal" | "pill"} */ host: "terminal",
  /** @type {"starting" | "live" | "offline"} */ conn: "starting",
  slow: false, // no answer 3 s after opening the page
  /** @type {any} */ health: null,
  /** @type {any[]} */ tickers: [],
  /** @type {Map<string, Alert>} */ alerts: new Map(),
  /** @type {any[]} */ digest: [],
  /** @type {Record<string, any[]>} */ stories: {},
  /** @type {any[]} */ recent: [], // news of every stock in the last 24 hours, newest first
  /** @type {Record<string, any>} */ detail: {},
  /** @type {Record<string, {t: number, p: number, s: string}[]>} */ prices: {},
  sel: "",
  /** @type {string | null} */ story: null,
  /** @type {string | null} */ why: null, // the alert he came for: it stays until he picks another stock
  /** @type {string | null} */ shown: null, // the alert whose sentence stands on the page now
  /** @type {null | "digest" | "help"} */ layer: null,
  /** @type {{ id: string, more: number } | null} */ popup: null, // the alert the pill is open for
  since: 0, // "While you were away since", fixed when the digest opens
  /** @type {Set<string>} */ expanded: new Set(), // digest rows opened in place
  allQuieter: false,
  table: false, // chart shown as a table
  pre: false, // the chart starts with pre-market
  letterKeys: true,
};

// ------------------------------------------------------------------ redraw
/** @type {(() => void)[]} */
const listeners = [];
let queued = false;

/** @param {() => void} fn */
export const onChange = (fn) => listeners.push(fn);

/** Ask for one redraw, however many changes came together. */
export function changed() {
  if (queued) return;
  queued = true;
  setTimeout(() => {
    queued = false;
    for (const fn of listeners) fn();
  }, 0);
}

/** @param {Partial<typeof state>} patch */
export function set(patch) {
  Object.assign(state, patch);
  changed();
}

const wide = globalThis.matchMedia?.("(min-width: 901px)");
wide?.addEventListener("change", changed);
/** In the terminal the list of alerts is a tab beside the news. At the notch, and on a phone,
 * the pill opens for it. */
export const inTab = () => state.host === "terminal" && wide.matches;

// ------------------------------------------------------------------ is he looking?
let touched = 0; // the last key or pointer, since the page opened

/** The page is on screen, has the focus, and he used it in the last minute. An open window on
 * an empty chair is not "read". */
export const isHere = () =>
  !document.hidden &&
  (state.host === "pill" || document.hasFocus()) && // the window at the notch never has the focus
  performance.now() - touched < MIN;

/** Nothing lies over the reason. */
const uncovered = () => !state.layer || (state.layer === "digest" && inTab());

/** An alert is read only once its sentence stood on screen in front of him. Choosing its stock
 * is not enough: the page may be showing something else there. */
export function seeShown() {
  if (!state.shown || !isHere() || !uncovered()) return;
  const box = document.querySelector("#why .reason")?.getBoundingClientRect();
  if (!box?.height || box.bottom < 48 || box.top > innerHeight) return;
  markRead(unread().marks.filter((a) => a.id === state.shown));
}
/** @type {(() => void)[]} */
const onTouch = [];
/** @param {() => void} fn */
export const whenTouched = (fn) => onTouch.push(fn);
export function touch() {
  touched = performance.now();
  seeShown();
  for (const fn of onTouch) fn();
}

/** The alerts there were when he came for that one. @type {Set<string> | null} */
let known = null;
/** Show this alert as the reason of its stock. @param {string | null | undefined} id */
export function showWhy(id) {
  state.why = id ?? null;
  known = null;
}

/** The alert that stands as the reason of a stock. One he has not read comes first and then stays,
 * whatever its day, until he picks another stock or a newer one arrives.
 * @param {string} sym @param {Alert | null | undefined} usual what the engine names for it */
export function whyOf(sym, usual) {
  const mine = state.alerts.get(state.why ?? "");
  if (mine && symbols(mine).includes(sym)) {
    known ??= new Set(state.alerts.keys());
    const fresh = [...unreadFor(sym), usual].find(
      (a) => a && !known?.has(a.id) && Date.parse(a.created_at) >= Date.parse(mine.created_at),
    );
    if (!fresh) return mine;
    showWhy(fresh.id);
    return fresh;
  }
  const waiting = unreadFor(sym)[0];
  showWhy(waiting?.id);
  return waiting ?? usual ?? null;
}

// ------------------------------------------------------------------ the engine's clock
// Never this computer's clock: the demo replays another day at 60 times the speed.
export const clock = {
  at: NaN,
  perf: 0,
  rate: 1,
  off: 0, // how far from this computer's clock, when the engine last answered
  /** @param {string} iso */
  sample(iso) {
    const at = Date.parse(iso);
    const perf = performance.now();
    if (Number.isFinite(this.at) && perf - this.perf > 400) {
      const rate = (at - this.at) / (perf - this.perf);
      // A laptop that slept, or a restarted demo, is a jump and not a speed.
      if (rate > 0 && rate < 200) this.rate = rate < 2 ? 1 : rate;
    }
    this.at = at;
    this.off = Math.abs(at - Date.now());
    this.perf = perf;
  },
  now() {
    return Number.isFinite(this.at) ? this.at + (performance.now() - this.perf) * this.rate : NaN;
  },
};

/** Replaying a recorded day, so nothing on screen may be mistaken for today. An engine that
 * stopped days ago is no replay. */
export const isReplay = () => clock.off > DAY;

// ------------------------------------------------------------------ read and unread
/** `at`: everything before it was marked read. `look`: when he last read anything.
 * `ids`: single alerts, `t` when the alert was made and `on` when he read it.
 * `open`: alerts that were waiting for him, and when they were made, so that the
 * page goes on asking for them.
 * @type {{ at: number, look?: number, open?: Record<string, number>, ids: Record<string, { r: number, u: boolean, t: number, on?: number }> }} */
let read = { at: 0, ids: {} };
let readKey = "";

function loadRead() {
  try {
    const saved = JSON.parse(localStorage.getItem(readKey) ?? "null");
    read = saved?.ids ? saved : { at: 0, ids: {} };
  } catch {
    read = { at: 0, ids: {} };
  }
}

function saveRead() {
  const old = clock.now() - 8 * DAY;
  for (const [id, at] of Object.entries(read.open ?? {})) if (read.ids[id] || at < old || at < read.at) delete read.open?.[id];
  for (const [id, mark] of Object.entries(read.ids)) if (mark.t < old) delete read.ids[id];
  try {
    localStorage.setItem(readKey, JSON.stringify(read));
  } catch {
    // Storage is blocked or full: marks last until the page closes.
  }
}

/** Remember what still waits. */
export function keepOpen() {
  const more = unread().marks.filter((a) => !read.ids[a.id] && !read.open?.[a.id]);
  if (!more.length) return;
  read.open = { ...read.open, ...Object.fromEntries(more.map((a) => [a.id, Date.parse(a.created_at)])) };
  saveRead();
}

/** A replayed day repeats the same alert ids, so its marks belong to one run of the engine. */
export function useMarksFor(/** @type {any} */ health) {
  const key = isReplay() ? `ne.read.replay.${health.started_at}` : "ne.read";
  if (key === readKey) return;
  try {
    for (const k of Object.keys(localStorage)) {
      if (k.startsWith("ne.read.replay.") && k !== key) localStorage.removeItem(k);
    }
  } catch {
    // As above.
  }
  readKey = key;
  grown.clear();
  loadRead();
}

globalThis.addEventListener?.("storage", (e) => {
  if (e.key !== readKey) return; // another tab or the pill page marked something
  loadRead();
  if (state.popup && !isUnread(state.alerts.get(state.popup.id))) state.popup = null;
  changed();
});

/** Read once already, and the engine has since found a better cause. The mark comes back one
 * time; a second improvement does not bring it back again. @param {Alert} a */
export const causeFound = (a) => {
  const mark = a && read.ids[a.id];
  return Boolean(mark) && !mark.u && causeRank(a) > mark.r;
};
/** @param {Alert | undefined} a */
export const isUnread = (a) => Boolean(a) && (!read.ids[a.id] || causeFound(a));

/** @param {(Alert | undefined)[]} alerts */
export function markRead(alerts) {
  let any = false;
  for (const a of alerts) {
    if (!a || !isUnread(a)) continue;
    read.ids[a.id] = { r: causeRank(a), u: causeFound(a), t: Date.parse(a.created_at), on: clock.now() };
    any = true;
    if (state.popup?.id === a.id) state.popup = null;
  }
  if (any) {
    read.look = clock.now();
    saveRead();
    changed();
  }
}

export function markAllRead() {
  markRead([...state.alerts.values()]);
  read.at = read.look = clock.now();
  saveRead();
  set({ popup: null, allQuieter: false });
  state.expanded.clear();
}

// ------------------------------------------------------------------ what grows the pill
/** @type {Set<string>} */
const grown = new Set();

/** Open the pill for a new interrupt. Once per alert, ever. @param {Alert} a */
export function grow(a) {
  if (a.tier !== "interrupt" || grown.has(a.id) || !isUnread(a) || causeFound(a)) return false;
  // Two minutes on the engine's clock, or five real seconds when a replay runs faster.
  if (clock.now() - Date.parse(a.created_at) > Math.max(2 * MIN, 5000 * clock.rate)) return false;
  grown.add(a.id);
  if (grown.size > 500) grown.delete(/** @type {string} */ (grown.values().next().value));
  if (state.layer === "digest") return false; // he is already looking at the list
  if (symbols(a).includes(state.sel) && isHere() && uncovered()) {
    showWhy(a.id); // it changes in place, right in front of him
    changed();
    return false;
  }
  const open = state.popup;
  set({ popup: { id: a.id, more: open ? open.more + 1 : 0 } });
  return true;
}

// ------------------------------------------------------------------ lists
/** How far the engine catches up after a sleep. Five minutes less, so that it can answer from
 * memory. */
const REACH = 72 * HOUR - 5 * MIN;

/** Where "while you were away" starts: when he last read, and at least as far back as the engine
 * catches up. The first time there is nothing to go by: a day, or since Friday on a Sunday and a
 * Monday. An alert he has never seen stays in reach for a week. */
export function awayFrom() {
  const now = clock.now();
  const open = Math.min(...Object.values(read.open ?? {}));
  const usual =
    !read.at && !Object.keys(read.ids).length
      ? now - (["Sun", "Mon"].includes(weekday(now)) ? 72 : 24) * HOUR
      : Math.min(read.look ?? now, now - REACH);
  return Math.max(read.at, now - 7 * DAY, Math.min(usual, open));
}
/** What the opened digest says: since he last read, or since the oldest row he has not read.
 * `awayFrom` reaches back for days to find late rows, which is not how long he was away. */
export function sinceRead() {
  if (!read.look) return awayFrom();
  const d = digestView();
  const waiting = [...d.sent, ...d.held, ...d.quieter]
    .filter((r) => isUnread(r.alert))
    .map((r) => Date.parse(r.alert.created_at));
  return Math.min(read.look, ...waiting);
}
/** What to ask the engine for: news of a sleep can be older than the last time he read. */
export const askFrom = () => Math.min(awayFrom(), clock.now() - REACH);

/** What he read stays listed for the rest of that day. @param {Alert} a */
function inWindow(a) {
  if (causeFound(a)) return true;
  const mark = read.ids[a.id];
  const from = awayFrom();
  if (Date.parse(a.created_at) >= from) return !mark || day(mark.on ?? mark.t) === day(clock.now());
  // Its own time is earlier, but a digest brought it after he last read.
  return !mark && Date.parse(a.delivered?.digest ?? "") >= from;
}
/** @param {Alert} a @param {Alert} b */
const newestFirst = (a, b) => Date.parse(b.created_at) - Date.parse(a.created_at);

const size = (/** @type {Alert} */ a) => (a.price_stale ? 0 : Math.abs(a.move_pct ?? 0));
/** @param {Alert} a @param {Alert} b */
const largestFirst = (a, b) => size(b) - size(a) || newestFirst(a, b);

/** Every alert that was pushed today, read or not. */
export const interrupts = () =>
  [...state.alerts.values()].filter((a) => a.tier === "interrupt").sort(newestFirst);

/** `/digest` repeats a stock that a group alert already named. @param {any} item @param {Alert} a */
function toldByGroup(item, a) {
  if (item.story_id || !a) return false;
  return [...state.alerts.values()].some(
    (g) =>
      g.kind === "market_wide" &&
      g.tier === "interrupt" &&
      symbols(g).includes(item.ticker) &&
      g.direction === a.direction &&
      Math.abs(Date.parse(g.created_at) - Date.parse(a.created_at)) <= 15 * MIN,
  );
}

/** @typedef {{ id: string, alert: Alert | undefined, item: any }} Row */

/** The three parts of the digest. */
export function digestView() {
  const sent = interrupts().filter(inWindow);
  const sentIds = new Set(sent.map((a) => a.id));
  /** @type {Row[]} */
  const rows = state.digest
    .map((item) => ({ id: item.alert_id ?? item.story_id, item, alert: state.alerts.get(item.alert_id) }))
    .filter((r) => r.id && !sentIds.has(r.id))
    .filter((r) => (r.alert ? inWindow(r.alert) && !toldByGroup(r.item, r.alert) : !read.at));
  const held = rows.filter((r) => r.item.tier === "digest_priority");
  const quieter = rows.filter((r) => r.item.tier !== "digest_priority");
  const named = new Set([...sent.flatMap(symbols), ...rows.flatMap((r) => r.item.ticker.split(/[^A-Z.]+/))]);
  return {
    sent: sent.map((a) => ({ id: a.id, alert: a, item: null })),
    held,
    quieter,
    quiet: state.tickers.map((t) => t.symbol).filter((s) => !named.has(s)),
  };
}

/** What the closed pill has to say: marks to show by name, and the number waiting quietly. */
export function unread() {
  const d = digestView();
  // Held back at work: shown by name at once. Held back overnight: by name once a digest
  // has delivered it at the start of work, and only counted until then.
  const named = (/** @type {Row} */ r) =>
    r.alert && isUnread(r.alert) && (!r.alert.deferred || Boolean(r.alert.delivered?.digest));
  // The one that leads: pushed before held back, then the largest move.
  const marks = [
    ...d.sent.map((r) => r.alert).filter(isUnread).sort(largestFirst),
    ...d.held.filter(named).map((r) => r.alert).sort(largestFirst),
  ];
  const waiting = [...d.held, ...d.quieter].filter((r) => isUnread(r.alert) && !marks.includes(r.alert));
  return { marks, waiting: waiting.length };
}

/** Unread alerts that name one stock. @param {string} sym */
export const unreadFor = (sym) => unread().marks.filter((a) => symbols(a).includes(sym));

// ------------------------------------------------------------------ conditions
/** The engine says so itself, and why. An engine without that field only shows the signs. */
export const onHold = () =>
  state.health?.price_alerts?.on_hold ??
  (state.tickers.some((t) => t.ref_provisional) ||
    Object.keys(state.health?.held_moves ?? {}).length > 0);
export const noInternet = () => Boolean(state.health?.network?.offline);
export const allStale = () =>
  state.tickers.every((t) => t.stale) && state.tickers.some((t) => t.price !== null);
/** The newest price time on screen. */
export const lastPriceAt = () =>
  Math.max(...state.tickers.map((t) => (t.as_of ? Date.parse(t.as_of) : 0)), 0);
export const ticker = (/** @type {string} */ sym) => state.tickers.find((t) => t.symbol === sym);

/** The trading day a stock's price is from. On a weekend that is Friday, and its move, its line
 * and its alerts belong together. @param {any} k */
export const priceDay = (k) => nyDay(k?.as_of ?? clock.now());
/** The prices are of an earlier day than today. @param {any} k */
export const isEarlier = (k) => Boolean(k?.as_of) && priceDay(k) !== nyDay(clock.now());
/** @param {Alert} a @param {any} k */
export const sameDay = (a, k) => nyDay(a.created_at) === priceDay(k);
/** The alerts of that day which name a stock, or any stock, newest first. @param {any} k
 * @param {string} [sym] */
export const alertsOfDay = (k, sym) =>
  [...state.alerts.values()]
    .filter((a) => a.tier !== "ambient" && !a.delivered?.superseded && sameDay(a, k))
    .filter((a) => !sym || symbols(a).includes(sym))
    .sort(newestFirst);
/** Were all alerts of that day asked for? After a long weekend they were not.  @param {any} k */
export const knowsDay = (k) => !isEarlier(k) || askFrom() <= Date.parse(k.as_of) - 16 * HOUR;

/** The latest move of an alert's stock on the day of the alert. Null for a group, once the price
 * is of a later day, and without a live price or a running engine: then only the alert's own
 * number is known. @param {Alert} a */
export function liveMove(a) {
  const k = symbols(a).length === 1 ? ticker(symbols(a)[0]) : null;
  if (!k || k.stale || state.conn === "offline" || a.price_stale || typeof k.move_day_pct !== "number") return null;
  return sameDay(a, k) ? k.move_day_pct : null;
}
/** The same, when it is a point or more away from what the alert said. @param {Alert} a */
export function movedOn(a) {
  const now = liveMove(a);
  const then = a.move_prev_close_pct;
  return now !== null && typeof then === "number" && Math.abs(then - now) >= 1 ? now : null;
}

/** The move of one stock against the previous close at a moment of the current trading day, from
 * its own prices. Null when there is no price within ten minutes before.
 * @param {string} sym @param {number} at @returns {number | null} */
export function ownMoveAt(sym, at) {
  const ref = ticker(sym)?.ref_price;
  const p = (state.prices[sym] ?? []).findLast((x) => x.t <= at);
  if (!ref || !p || at - p.t > 10 * MIN || nyDay(at) !== priceDay(ticker(sym))) return null;
  return (p.p / ref - 1) * 100;
}

/** The day as the chart and the small lines show it: from the open, once there was one.
 * @param {string} sym @param {boolean} [pre] with pre-market */
export function dayLine(sym, pre = false) {
  const line = state.prices[sym] ?? [];
  const open = pre ? 0 : line.findIndex((p) => p.s === "regular");
  return open > 0 ? line.slice(open) : line;
}

/** The stock to open with: the unread alert the pill leads with, else the biggest mover. */
export function firstStock() {
  const lead = unread().marks[0];
  const known = (/** @type {string} */ s) => state.tickers.some((k) => k.symbol === s);
  const named = lead && symbols(lead).find(known);
  const by = (/** @type {any} */ k) => (k.stale ? -1 : Math.abs(k.move_day_pct ?? -1));
  return named || [...state.tickers].sort((a, b) => by(b) - by(a))[0]?.symbol || "";
}

/** News for one stock, newest first: the order the numbers follow. @param {string} sym */
export const newsFor = (sym) => state.stories[sym] ?? state.recent.filter((s) => s.ticker === sym);
/** @param {string | null | undefined} id @param {string[]} syms */
export const storyById = (id, syms) =>
  id ? syms.flatMap(newsFor).find((s) => s.id === id) : undefined;
