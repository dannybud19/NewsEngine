// @ts-check
// Talks to the engine: REST for data, one event stream for news of a change, and a check that
// the engine is really alive. The stream alone is not enough: after a restart it says nothing
// about what was missed, so every (re)connect reads everything again.

import { askFrom, changed, clock, firstStock, grow, seeSelected, set, state, useMarksFor } from "./store.js";
import { symbols } from "./text.js";

const EVENTS = "snapshot,ticker,alert,alert_updated,alert_deferred,digest,status";
const NY_DAY = new Intl.DateTimeFormat("en-CA", { timeZone: "America/New_York" });

/** @param {string} path @param {number} [timeout] */
async function get(path, timeout = 8000) {
  const r = await fetch(path, { signal: AbortSignal.timeout(timeout) });
  if (!r.ok) throw new Error(`${path}: ${r.status}`);
  return r.json();
}

/** Answers can overtake each other. Only one asked later than what is on screen may replace it.
 * @type {Record<string, { asked: number, used: number }>} */
const turns = {};
/** @param {string} what @returns {() => boolean} call it with the answer in hand */
function turn(what) {
  const seen = (turns[what] ??= { asked: 0, used: 0 });
  const mine = ++seen.asked;
  return () => {
    if (mine < seen.used) return false;
    seen.used = mine;
    return true;
  };
}

/** Several readings at once. One that fails leaves the old data on screen. */
const all = (/** @type {Promise<void>[]} */ ...jobs) => Promise.allSettled(jobs);

// ------------------------------------------------------------------ readings
async function readHealth() {
  const current = turn("health");
  const health = await get("/health");
  if (!current()) return;
  clock.sample(health.now);
  state.health = health;
  useMarksFor(health);
  changed();
}

async function readTickers() {
  const current = turn("tickers");
  const tickers = await get("/tickers");
  if (!current()) return;
  if (state.sel && !tickers.some((/** @type {any} */ t) => t.symbol === state.sel)) state.sel = "";
  set({ tickers });
}

/** Alerts that came over the stream, so a slower answer cannot drop them. @type {Map<string, any>} */
const recent = new Map();

const since = () => encodeURIComponent(new Date(askFrom()).toISOString());

async function readAlerts() {
  const current = turn("alerts");
  const asked = performance.now();
  const from = since();
  const [page, digest] = await Promise.all([
    get(`/alerts?limit=1000&since=${from}`),
    get(`/digest?since=${from}`),
  ]);
  if (!current()) return;
  const alerts = new Map(page.items.map((/** @type {any} */ a) => [a.id, a]));
  for (const [id, { alert, at }] of recent) {
    if (at >= asked) alerts.set(id, alert);
    else recent.delete(id);
  }
  set({ alerts, digest: digest.items });
  seeSelected();
}

const newest = (/** @type {any} */ a, /** @type {any} */ b) =>
  Date.parse(b.first_seen) - Date.parse(a.first_seen) || (a.id < b.id ? -1 : 1);

/** News of all stocks together: for the line under each stock and the quiet lists. */
async function readRecent() {
  const current = turn("recent");
  const stories = await get("/stories?limit=300");
  if (!current()) return;
  set({ recent: stories.items.sort(newest) });
}

/** @param {string} sym */
async function readStock(sym) {
  if (!sym) return;
  const current = turn(`stock ${sym}`);
  const [detail, stories] = await Promise.all([
    get(`/tickers/${encodeURIComponent(sym)}`),
    get(`/stories?limit=100&ticker=${encodeURIComponent(sym)}`),
  ]);
  if (!current()) return;
  stories.items.sort(newest);
  state.detail[sym] = detail;
  state.stories[sym] = stories.items;
  changed();
}

/** Stocks whose whole line has to be read again: after a restart a replay is back at an earlier
 * hour, and asking only for newer prices would keep the old line. @type {Set<string>} */
const reread = new Set();

/** The last price of each line that came from the prices themselves. The stream sends only larger
 * changes, so what it added does not say how far the line was read. @type {Record<string, number>} */
const readTo = {};

/** The latest trading day only, and after the first time only what is new. @param {string} sym */
async function readPrices(sym) {
  const current = turn(`prices ${sym}`);
  const have = reread.has(sym) ? [] : (state.prices[sym] ?? []);
  const query = have.length && readTo[sym] ? `?since=${encodeURIComponent(new Date(readTo[sym]).toISOString())}` : "";
  const answer = await get(`/tickers/${encodeURIComponent(sym)}/prices${query}`);
  if (!current()) return;
  reread.delete(sym);
  const points = answer.points.map((/** @type {any} */ p) => ({ t: Date.parse(p.t), p: p.p, s: p.s }));
  const end = points.at(-1)?.t;
  if (end) readTo[sym] = end;
  const all = end ? [...have.filter((p) => p.t < points[0].t), ...points, ...have.filter((p) => p.t > end)] : have;
  const today = all.length ? NY_DAY.format(all[all.length - 1].t) : "";
  state.prices[sym] = all.filter((p) => NY_DAY.format(p.t) === today);
  changed();
}

const symbolsNow = () => state.tickers.map((t) => t.symbol);

async function readSlow() {
  if (state.host === "pill") {
    await all(readAlerts(), state.layer ? loadDay() : Promise.resolve());
    return;
  }
  const alerts = all(readAlerts());
  if (!state.sel) {
    await alerts; // they decide which stock to open with
    set({ sel: firstStock() });
    seeSelected();
  }
  await all(readStock(state.sel), ...symbolsNow().map((s) => readPrices(s)));
  await alerts;
}

/** What the small lines need. The pill asks only when it opens. @returns {Promise<any>} */
export const loadDay = () => all(readRecent(), ...symbolsNow().map((s) => readPrices(s)));

async function readEverything() {
  // The clock first: the other questions need a time. The news of the day decides the layout.
  await all(readHealth(), readTickers(), ...(state.host === "terminal" ? [readRecent()] : []));
  for (const s of symbolsNow()) reread.add(s);
  await readSlow();
  if (state.host === "terminal") {
    await all(...symbolsNow().filter((s) => s !== state.sel).map(readStock));
  }
}

/** @param {string} sym */
export const loadStock = (sym) => all(readStock(sym), readPrices(sym));

// ------------------------------------------------------------------ connection
let opened = false; // the stream is open
let healthy = true; // and the engine behind it is moving
let errors = 0;
/** @type {EventSource | null} */
let source = null;
/** @type {(text: string) => void} */
let announce = () => {};

function showConnection() {
  const was = state.conn;
  const conn = opened && healthy ? "live" : errors >= 2 || !healthy ? "offline" : was;
  if (conn === was) return;
  set({ conn });
  if (was === "offline" && conn === "live") announce("back");
}

/** @param {any} a */
async function alertCame(a, /** @type {boolean} */ isNew) {
  recent.set(a.id, { alert: a, at: performance.now() });
  // What time is it for the engine, right now? Asked before anything is drawn, so the pill
  // grows at once and does not show the mark of a missed alert first.
  if (isNew) await Promise.race([all(readHealth()), new Promise((r) => setTimeout(r, 1000))]);
  if (recent.get(a.id)?.alert === a || !state.alerts.has(a.id)) state.alerts.set(a.id, a);
  if (isNew) grow(a);
  changed();
  const mine = state.host === "pill" ? symbols(a).slice(0, 1) : symbols(a);
  await all(
    readAlerts(),
    ...mine.map(readStock),
    ...(state.host === "terminal" ? [readRecent()] : []),
  );
}

function connect() {
  source?.close();
  const es = new EventSource(`/stream?types=${EVENTS}`);
  source = es;
  es.onopen = () => {
    opened = true;
    healthy = true;
    errors = 0;
    showConnection();
    void readEverything();
  };
  es.onerror = () => {
    opened = false;
    errors += 1;
    showConnection();
    // The browser gives up for good on some answers. Start again ourselves.
    if (es.readyState === EventSource.CLOSED) setTimeout(connect, 3000);
  };
  /** @param {string} type @param {(data: any) => void} fn */
  const on = (type, fn) =>
    es.addEventListener(type, (e) => fn(JSON.parse(/** @type {MessageEvent} */ (e).data)));
  on("snapshot", (d) => set({ tickers: d.tickers }));
  on("ticker", (t) => {
    set({ tickers: state.tickers.map((old) => (old.symbol === t.symbol ? t : old)) });
    const line = state.prices[t.symbol];
    const at = Date.parse(t.as_of);
    if (!line?.length || !(at > line[line.length - 1].t)) return;
    if (NY_DAY.format(at) !== NY_DAY.format(line[line.length - 1].t)) line.length = 0; // a new day
    line.push({ t: at, p: t.price, s: t.session });
  });
  on("alert", (a) => void alertCame(a, true));
  on("alert_updated", (a) => void alertCame(a, false));
  on("alert_deferred", (a) => void alertCame(a, false));
  on("digest", () => void all(readAlerts()));
  on("status", () => void all(readHealth(), readTickers()));
  on("resync", () => void readEverything());
}

/** The stream's own keep-alive is invisible to the page, so ask the engine if it still beats. */
async function checkAlive() {
  if (!opened) return;
  let ok = true;
  try {
    await get("/healthz", 5000);
  } catch {
    ok = false;
  }
  if (!opened || ok === healthy) return;
  healthy = ok;
  showConnection();
  if (ok) void readEverything();
}

/** Repeat on the engine's clock, so a fast replay moves on screen too.
 * @param {number} every @param {() => Promise<unknown>} job */
function repeat(every, job) {
  const next = async () => {
    const paused = state.host === "terminal" && document.hidden;
    if (!paused && opened) await job();
    setTimeout(next, Math.max(2500, every / clock.rate));
  };
  // Soon after opening, because the second reading of the clock tells how fast it runs.
  setTimeout(next, 2500);
}

/** @param {{ host: "terminal" | "pill", say: (text: string) => void }} options */
export function start({ host, say }) {
  state.host = host;
  announce = say;
  connect();
  setTimeout(() => state.health || set({ slow: true }), 3000);
  repeat(30_000, () => all(checkAlive(), readHealth(), readTickers()));
  repeat(60_000, readSlow);
  if (host === "terminal") repeat(300_000, () => all(readRecent()));
  document.addEventListener("visibilitychange", () => {
    if (!document.hidden && opened) void readEverything();
  });
}
