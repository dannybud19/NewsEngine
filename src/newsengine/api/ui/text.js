// @ts-check
// Every sentence the page can show. The engine owns the reason of a move
// (newsengine/wording.py): when an alert carries `cause`, its text is printed as it is.
// The move helpers below mirror wording.py and tests/ui compares the two.

import { clean } from "./dom.js";

export const tidy = clean;

/** @typedef {any} Alert */
/** @typedef {any} Story */

const UK = "Europe/London";
const clockFmt = new Intl.DateTimeFormat("en-GB", { timeZone: UK, hour: "2-digit", minute: "2-digit" });
const nyFmt = new Intl.DateTimeFormat("en-GB", {
  timeZone: "America/New_York",
  hour: "2-digit",
  minute: "2-digit",
});
const dayFmt = new Intl.DateTimeFormat("en-GB", { timeZone: UK, day: "numeric", month: "short" });
const nyDayFmt = new Intl.DateTimeFormat("en-GB", {
  timeZone: "America/New_York",
  weekday: "short",
  day: "numeric",
  month: "short",
});
const nyWeekdayFmt = new Intl.DateTimeFormat("en-GB", { timeZone: "America/New_York", weekday: "long" });
const weekdayFmt = new Intl.DateTimeFormat("en-GB", { timeZone: UK, weekday: "short" });

/** @param {any} t */
const ms = (t) => (t === null || t === undefined ? NaN : typeof t === "number" ? t : Date.parse(t));

/** `16:03` in the UK. @param {any} t */
export const time = (t) => (Number.isFinite(ms(t)) ? clockFmt.format(ms(t)) : "--:--");
/** @param {any} t */
export const nyTime = (t) => (Number.isFinite(ms(t)) ? nyFmt.format(ms(t)) : "--:--");
/** @param {any} t */
export const day = (t) => (Number.isFinite(ms(t)) ? dayFmt.format(ms(t)) : "");
/** @param {any} t */
export const weekday = (t) => (Number.isFinite(ms(t)) ? weekdayFmt.format(ms(t)) : "");
/** `16:03`, or `Fri 16:03` when it was another day. @param {any} t @param {any} now */
export const when = (t, now) =>
  Number.isFinite(ms(t)) && day(t) !== day(now) ? `${weekday(t)} ${time(t)}` : time(t);

/** Is `t` a day other than the one on the clock, here or in New York? @param {any} t @param {any} now */
export const otherDay = (t, now) => day(t) !== day(now) || nyDay(t) !== nyDay(now);
/** The trading day in New York: `Wed 16 Dec`. @param {any} t */
export const nyDay = (t) => (Number.isFinite(ms(t)) ? nyDayFmt.format(ms(t)).replace(",", "") : "");

/** Its weekday in full: `Wednesday`. @param {any} t */
export const nyWeekday = (t) => (Number.isFinite(ms(t)) ? nyWeekdayFmt.format(ms(t)) : "");

const WORDS = ["none", "one", "two", "three", "four", "five", "six", "seven", "eight", "nine"];
/** @param {number} n */
export const inWords = (n) => WORDS[n] ?? String(n);
/** @param {number} n @param {string} word */
export const plural = (n, word) => `${n} ${word}${n === 1 ? "" : "s"}`;
/** @param {string[]} names */
export const list = (names) =>
  names.length < 2 ? names.join("") : `${names.slice(0, -1).join(", ")} and ${names.at(-1)}`;
/** @param {number | null | undefined} p */
export const price = (p) =>
  typeof p === "number"
    ? p.toLocaleString("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 2 })
    : "--";

// ------------------------------------------------------------------ the move (wording.py)
/** `-2.1%`, `+1.2%`, `0.0%`. Exact halves go to the even digit, as Python does. @param {number} v */
export function pct(v) {
  const a = Math.abs(v);
  let text = a.toFixed(1);
  if ((a * 4) % 2 === 1) {
    const low = Math.floor(a * 10);
    text = ((low % 2 ? low + 1 : low) / 10).toFixed(1);
  }
  return text === "0.0" ? "0.0%" : `${v > 0 ? "+" : "-"}${text}%`;
}

/**
 * The number an alert leads with, and what it is measured from.
 * @param {number | null | undefined} dayMove
 * @param {number | null | undefined} sinceNews
 * @param {boolean} early
 * @returns {{ value: number | null, unit: string, rest: string }}
 */
export function moveParts(dayMove, sinceNews, early) {
  const d = dayMove ?? null;
  const n = sinceNews ?? null;
  if (n !== null && (early || (d !== null && d * n < 0))) {
    return { value: n, unit: "since the news", rest: d === null ? "" : `(${pct(d)} today)` };
  }
  return { value: d, unit: "today", rest: "" };
}

/** @param {number | null | undefined} v @returns {"up" | "down" | "flat"} */
export const arrow = (v) =>
  typeof v !== "number" || pct(v) === "0.0%" ? "flat" : v > 0 ? "up" : "down";

/** A step of the price ladder: about the move of the day. @param {Alert} a */
const isStep = (a) => typeof a.ladder_level === "number";

/** A group alert carries the largest move among its stocks, so the number belongs to none of
 * them by name. @param {Alert} a */
export const upTo = (a) => (a.kind === "market_wide" ? "up to" : "");

/** The move of an alert, in the words of the day it is read: "today" only on that day.
 * @param {Alert} a @param {any} now */
export function alertMove(a, now) {
  const m = moveOnItsDay(a);
  if (a.price_stale || !otherDay(a.created_at, now)) return m;
  const then = (/** @type {string} */ s) => s.replace("today's", "that day's").replace("today", "that day");
  return { ...m, unit: then(m.unit), rest: then(m.rest) };
}

/** @param {Alert} a */
function moveOnItsDay(a) {
  if (a.price_stale) {
    return { value: null, unit: "no live price", rest: a.price ? `last ${price(a.price)}` : "" };
  }
  const afterClose = a.reference_type === "session_close";
  const today = afterClose ? a.move_prev_close_pct : a.move_pct;
  const m = moveParts(today, isStep(a) ? null : a.move_since_news_pct, a.kind === "early_move");
  if (m.unit === "today" && afterClose && typeof a.move_pct === "number") {
    return {
      value: a.move_pct,
      unit: "since today's close",
      rest: typeof today === "number" ? `(${pct(today)} today)` : "",
    };
  }
  return m;
}

/** @param {Alert} a @returns {string[]} */
export const symbols = (a) => (a.members?.length ? a.members : a.tickers) ?? [];
/** `AAPL`, or `AAPL +2` for a group. @param {Alert} a */
export const shortSymbols = (a) => {
  const s = symbols(a);
  return s.length > 1 ? `${s[0]} +${s.length - 1}` : (s[0] ?? "");
};

// ------------------------------------------------------------------ the reason
export const NO_CAUSE = "No clear cause yet."; // only weak stories
export const NO_STORY = "No clear news yet."; // no story at all [O-92]
const ENGINE_TEXT = /^(Likely cause:|Possible cause \(|No clear (cause|news|catalyst)|Market-wide)/;

/**
 * Label and text of the reason line. A headline is never presented as the cause unless the
 * engine graded it.
 * @param {Alert} a
 * @returns {{ label: string, text: string }}
 */
export function why(a) {
  const reason = clean(a.reason);
  const by = a.reason_status === "summarised" ? "WHY · written by Claude" : "WHY";
  if (a.cause || ENGINE_TEXT.test(reason)) return { label: by, text: reason || (a.story_id ? NO_CAUSE : NO_STORY) };
  if (a.kind === "market_wide") {
    const verb = a.direction === "up" ? "rose" : "fell";
    return { label: "WHY", text: `Market-wide: ${list(symbols(a))} ${verb} together.` };
  }
  if (a.reason_status === "pending") return { label: "CHECKING", text: "Looking for the cause." };
  // No price step: the news is the event itself. Its own words are shown, not as a cause.
  if (a.story_id && !isStep(a) && reason) return { label: by.replace("WHY", "NEWS"), text: reason };
  // Below: price steps from before the engine graded causes.
  if (a.reason_status === "summarised") return { label: by, text: reason };
  if (!a.story_id) return { label: "WHY", text: NO_STORY };
  if (a.reason_status === "no_catalyst" || !reason) return { label: "WHY", text: NO_CAUSE };
  return { label: "WHY", text: `${NO_CAUSE} Latest headline: ${reason}` };
}

/** What each engine sentence starts with, and what is left for the line below it. */
const GRADED = /^(Likely cause|Possible cause)(?: \((\d+) outlets?\))?: /;
const NONE = /^(No clear (?:cause|news|catalyst)[^.]*)\.\s*(?:Latest headline: (.*))?$/;
const GROUP = /^Market-wide(?: move)?(?: \([^)]*\))?: /;

/** @typedef {{ grade: string, text: string, latest: string, outlets: number, claude: boolean }} Told */

/**
 * The same reason in parts, for a surface that sets the grade on its own line above the
 * headline. The headline alone is never shown: `grade` always goes with it.
 * `text` is empty when the engine found no cause. `latest` is a headline that is not the cause.
 * @param {Alert} a @returns {Told}
 */
export function told(a) {
  const w = why(a);
  const base = { text: w.text, latest: "", outlets: 0, claude: a.reason_status === "summarised" };
  const graded = GRADED.exec(w.text);
  if (graded) {
    const text = clean(a.reason_text) || w.text.slice(graded[0].length);
    return { ...base, grade: graded[1], outlets: Number(graded[2] ?? 0), text: GRADED.test(text) ? w.text.slice(graded[0].length) : text };
  }
  const none = NONE.exec(w.text);
  if (none) return { ...base, grade: none[1], text: "", latest: none[2] ?? "" };
  if (a.kind === "market_wide") {
    const text = w.text.replace(GROUP, "");
    return { ...base, grade: "Market-wide", text: text.charAt(0).toUpperCase() + text.slice(1) };
  }
  if (w.label === "CHECKING") return { ...base, grade: "Checking" };
  if (a.cause === "likely") return { ...base, grade: "Likely cause" };
  if (a.cause === "possible") return { ...base, grade: "Possible cause" };
  // The news is the event itself. Beside a price step it is only the latest headline.
  if (!isStep(a)) return { ...base, grade: "News" };
  if (a.cause === "none") return { ...base, grade: NO_CAUSE.slice(0, -1), text: "", latest: w.text };
  return { ...base, grade: "Reason" }; // written before the engine graded causes
}

/** "Only AMZN is moving. The other four are under 1%." True now, so only for an alert of today
 * and only with live prices. @param {string[]} own @param {any[]} tickers */
export function company(own, tickers) {
  const move = (/** @type {any} */ k) => k.move_day_pct;
  if (tickers.length < 3 || tickers.some((k) => k.stale || typeof move(k) !== "number")) return "";
  const others = tickers.filter((k) => !own.includes(k.symbol));
  const moving = others.filter((k) => Math.abs(move(k)) >= 1);
  if (moving.length) {
    const names = list(moving.map((k) => `${k.symbol} ${pct(move(k))}`));
    return `${names} ${moving.length > 1 ? "are" : "is"} moving too.`;
  }
  if (own.length !== 1 || !(Math.abs(move(tickers.find((k) => k.symbol === own[0]) ?? {})) >= 1)) return "";
  const n = inWords(others.length);
  return `Only ${own[0]} is moving. The other ${n} ${others.length > 1 ? "are" : "is"} under 1%.`;
}

/** False when the engine took the links off a move: the attached story is an opinion piece or
 * the like, and beside a move even its outlet would read like a cause. @param {Alert} a */
export const mayName = (a) => a.cause !== "none" || Boolean(a.sources?.length);

const RANK = { none: 0, possible: 1, likely: 2 };
/** How sure the engine is, as a number that only grows when the cause improves. @param {Alert} a */
export const causeRank = (a) => RANK[/** @type {keyof typeof RANK} */ (a.cause)] ?? 0;

/** "found 17 min after the move", when the story came later. @param {Alert} a @param {Story} [s] */
export function foundLater(a, s) {
  const after = Math.round((ms(s?.first_seen) - ms(a.created_at)) / 60000);
  if (!(after >= 1) || a.kind === "market_wide") return "";
  return after < 120
    ? `found ${after} min after the move`
    : `found ${Math.round(after / 60)} h after the move`;
}

// ------------------------------------------------------------------ outlets
/** @type {Record<string, string>} */
const OUTLETS = {
  ap: "AP",
  barrons: "Barron's",
  benzinga: "Benzinga",
  bloomberg: "Bloomberg",
  businessinsider: "Business Insider",
  businesswire: "Business Wire",
  accesswire: "Accesswire",
  alpaca: "Alpaca",
  edgar: "SEC EDGAR",
  yfinance: "Yahoo",
  cnbc: "CNBC",
  finnhub: "Finnhub",
  fool: "Motley Fool",
  fortune: "Fortune",
  ft: "FT",
  globenewswire: "GlobeNewswire",
  googlenews: "Google News",
  investing: "Investing.com",
  investorplace: "InvestorPlace",
  marketaux: "Marketaux",
  marketwatch: "MarketWatch",
  msn: "MSN",
  prnewswire: "PR Newswire",
  reuters: "Reuters",
  sec: "SEC filing",
  seekingalpha: "Seeking Alpha",
  techcrunch: "TechCrunch",
  theverge: "The Verge",
  wsj: "WSJ",
  yahoo: "Yahoo",
  zacks: "Zacks",
};
/** @param {string | null | undefined} id */
export const outlet = (id) => OUTLETS[id ?? ""] ?? (clean(id) || "source");

/** `1 outlet, unconfirmed` or `3 outlets`. @param {number} n @param {boolean} unconfirmed */
export const outletCount = (n, unconfirmed) =>
  `${plural(Math.max(1, n), "outlet")}${unconfirmed ? ", unconfirmed" : ""}`;

// ------------------------------------------------------------------ states
/** @type {Record<string, string>} */
export const SESSION = {
  pre: "Pre-market",
  regular: "Market open",
  post: "After hours",
  closed: "Market closed",
};
/** Never shown as a stock's headline: talk about the stock, and routine forms [O-80]. */
export const NEVER_QUOTED = ["opinion", "price_explainer", "insider"];
/** @type {Record<string, string>} */
export const EVENT = {
  takeover_target: "takeover",
  gov_action: "government action",
  guidance: "guidance",
  exec_exit: "executive exit",
  earnings: "earnings",
  major_legal: "legal",
  ma_acquirer: "acquisition",
  security_incident: "security or outage",
  exec_change_planned: "executive change",
  big_deal: "deal",
  capital_action: "capital",
  analyst: "analyst",
  product: "product",
  legal_minor: "legal",
  insider: "insider trade",
  price_explainer: "price comment",
  opinion: "opinion",
  other: "",
};
/** What the next session change is, in words. The time follows. @type {Record<string, string>} */
export const NEXT = {
  pre: "Market opens",
  regular: "Market closes",
  post: "After hours end",
  closed: "Pre-market starts",
};
export const T = {
  awayTitle: "While you were away",
  nothing: "No alerts",
  noAlert: "No alerts today.",
  noNews: "No news in the last 24 hours.",
  onlyMinor: "Nothing important in the last 24 hours. Minor stories are in the news list.",
  noPrice: "No price yet",
  hold: "Price alerts on hold: previous close not confirmed yet. News alerts still work.",
  allStale: "All prices are old. Move alerts wait until a price comes in.",
  starting: "Starting. Waiting for the engine.",
  noClaude: "Reasons are headlines. Add a Claude key for written reasons.",
  reconnected: "Reconnected.",
  newest: "Showing the newest 100",
};
/** @param {any} t @param {any} now */
export const offlineText = (t, now) =>
  `Engine not running since ${when(t, now)}. Retrying. Showing the last data.`;
/** @param {any} t @param {any} now */
export const noInternetText = (t, now) =>
  `No internet since ${when(t, now)}. Showing saved data.`;

/** One sentence for screen readers. @param {Alert} a @param {string} name */
export function spoken(a, name) {
  const m = moveOnItsDay(a); // spoken when it arrives
  const w = why(a);
  const who = symbols(a).length > 1 ? list(symbols(a)) : name;
  if (m.value === null) return `${who}, ${m.unit}. ${w.text}`;
  const dir = arrow(m.value) === "flat" ? "flat" : `${arrow(m.value)} ${upTo(a) && "up to "}${pct(m.value).slice(1, -1)} percent`;
  return `${who} ${dir} ${m.unit}. ${w.text}`;
}
