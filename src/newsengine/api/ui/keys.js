// @ts-check
// Everything he can do, by click or by key. One listener each, so a redraw never loses one.

import { loadDay, loadStock } from "./api.js";
import { byId, safeUrl } from "./dom.js";
import * as store from "./store.js";
import { state } from "./store.js";
import { symbols } from "./text.js";

/** Where the focus goes back to when a layer closes. @type {HTMLElement | null} */
let before = null;
let ringed = false; // he got there with Tab, so the ring comes back with the focus

/** @param {Element | null} el */
function leave(el) {
  before = /** @type {HTMLElement | null} */ (el);
  ringed = Boolean(before?.matches(":focus-visible")) && !("placed" in (before?.dataset ?? {}));
}

/** Focus that the page moves by itself, not he with Tab: it shows no ring.
 * @param {Element | null} el @param {boolean} [ring] */
function place(el, ring = false) {
  if (!(el instanceof HTMLElement)) return;
  if (ring) return el.focus({ preventScroll: true });
  el.dataset.placed = "";
  el.addEventListener("blur", () => delete el.dataset.placed, { once: true });
  el.focus({ preventScroll: true });
}

/** Keep the address in step, so a reload lands on the same stock and story. */
function remember() {
  const q = new URLSearchParams({ s: state.sel });
  if (state.story) q.set("story", state.story);
  history.replaceState(null, "", `?${q}`);
}

/** @param {string} sym @param {string | null} [story] @param {string | null} [alert] the one to show */
export function pick(sym, story = null, alert = null) {
  if (!store.ticker(sym)) return;
  // Its first unread alert, shown by name. It is read once it stands there, and not before.
  const next = alert ?? store.unreadFor(sym)[0]?.id;
  if (next || sym !== state.sel) store.showWhy(next);
  store.set({ sel: sym, story });
  remember();
  void loadStock(sym).then(() => reveal(false));
  reveal(false);
}

/** @param {string | null} id @param {boolean} [focus] */
export function choose(id, focus = false) {
  store.set({ story: id });
  remember();
  if (id) reveal(focus);
}

/** Bring the chosen row into view once it is drawn. @param {boolean} focus */
function reveal(focus) {
  setTimeout(() => {
    const row = byId("news-list")?.querySelector("li.on");
    row?.scrollIntoView({ block: "nearest" });
    if (focus) place(row?.querySelector("button") ?? null);
  }, 20);
}

/** Next or previous row of the list on screen. @param {number} by */
function step(by) {
  if (state.layer === "digest" && store.inTab()) {
    const rows = [.../** @type {NodeListOf<HTMLElement>} */ (document.querySelectorAll("#alerts-list .open"))];
    const at = rows.indexOf(/** @type {HTMLElement} */ (document.activeElement));
    rows[at < 0 ? 0 : Math.max(0, Math.min(rows.length - 1, at + by))]?.focus();
  } else stepStory(by);
}

/** @param {number} by */
function stepStory(by) {
  const news = store.newsFor(state.sel);
  if (!news.length) return;
  const at = news.findIndex((s) => s.id === state.story);
  const next = at < 0 ? 0 : Math.max(0, Math.min(news.length - 1, at + by));
  choose(news[next].id, true);
}

function openStory() {
  const s = store.storyById(state.story, [state.sel]);
  const url = s && safeUrl(s.url);
  if (url) window.open(url, "_blank", "noopener,noreferrer");
}

/** @param {"digest" | "help"} layer */
export function openLayer(layer) {
  if (!state.layer) leave(document.activeElement);
  if (layer === "digest") state.since = store.sinceRead();
  store.set({ layer, popup: null, allQuieter: false });
  if (layer === "digest") focusList();
}

/** The list has just opened, in the pill or in its tab. */
function focusList() {
  if (state.host === "pill") void loadDay();
  setTimeout(() => place(byId(store.inTab() ? "tab-alerts" : "digest-title")), 20);
}

/** One step back: help, then digest, then the chosen story. */
export function back() {
  if (state.layer) {
    store.set({ layer: null });
    state.expanded.clear();
    const to = before;
    const ring = ringed;
    before = null;
    setTimeout(() => {
      const tab = byId("tab-alerts");
      if (to?.isConnected && to !== document.body && to !== tab) place(to, ring);
      else if (tab && (to === tab || document.activeElement === tab)) place(byId("tab-news"), ring);
      else if (to !== document.body) place(document.querySelector(".pill button"));
    }, 20);
  } else if (state.popup) store.set({ popup: null });
  else if (state.story) choose(null);
}

/** @type {Record<string, (el: HTMLElement) => void>} */
const actions = {
  stock: (el) => pick(el.dataset.sym ?? ""),
  story: (el) => choose(el.dataset.id ?? null),
  marker: (el) => {
    const ids = (el.dataset.ids ?? "").split(" ");
    choose(ids[(ids.indexOf(state.story ?? "") + 1) % ids.length]);
  },
  expand: (el) => {
    const id = el.dataset.id ?? "";
    const opens = !state.expanded.delete(id);
    if (store.inTab()) state.expanded.clear(); // the panel above shows one stock at a time
    if (opens) state.expanded.add(id);
    if (opens && store.inTab()) pick(...rowOf(el));
    store.changed();
  },
  show: (el) => goTo(...rowOf(el)),
  other: (el) => goTo(el.dataset.sym ?? "", el.dataset.id ?? null),
  news: () => (state.layer ? back() : undefined),
  alerts: () => (state.layer ? undefined : openLayer("digest")),
  pre: () => {
    store.set({ pre: !state.pre });
    keep("ne.pre", state.pre);
  },
  all: () => store.set({ allQuieter: true }),
  readall: () => store.markAllRead(),
  digest: () => (state.layer === "digest" ? back() : openLayer("digest")),
  help: () => openLayer("help"),
  letters: () => {
    store.set({ letterKeys: !state.letterKeys });
    keep("ne.letters", state.letterKeys);
  },
  table: () => store.set({ table: !state.table }),
  terminal: () => goTo("", null),
  back,
};

/** @param {string} key @param {boolean} on */
function keep(key, on) {
  try {
    localStorage.setItem(key, on ? "on" : "off");
  } catch {
    // Lasts until the page closes.
  }
}

/** The stock and the story of a digest row. @param {HTMLElement} el @returns {[string, string | null, string | null]} */
function rowOf(el) {
  const id = el.dataset.id ?? "";
  const a = state.alerts.get(id);
  const item = state.digest.find((i) => i.alert_id === id || i.story_id === id);
  return [a ? symbols(a)[0] : (item?.ticker ?? "").split(/[^A-Z.]+/)[0], a?.story_id ?? item?.story_id ?? null, a?.id ?? null];
}

/** Show a stock and a story. The pill page replaces this: there it opens the terminal.
 * @type {(sym: string, story: string | null, alert?: string | null) => void} */
let goTo = (sym, story, alert) => {
  if (state.layer) back();
  pick(sym, story, alert);
};

/** @param {{ press: () => void, goTo?: typeof goTo }} options */
export function mountActions({ press, goTo: other }) {
  if (other) goTo = other;
  try {
    state.letterKeys = localStorage.getItem("ne.letters") !== "off";
    state.pre = localStorage.getItem("ne.pre") === "on";
  } catch {
    // Default.
  }
  document.addEventListener("click", (e) => {
    const target = /** @type {HTMLElement} */ (e.target);
    if (target.closest("a")) return;
    const el = /** @type {HTMLElement | null} */ (target.closest("[data-act]"));
    if (el?.dataset.act === "pill") {
      leave(el);
      state.since = store.sinceRead();
      press();
      if (state.layer === "digest") focusList();
    } else if (el) actions[el.dataset.act ?? ""]?.(el);
    if (state.layer === "digest" && !store.inTab() && target.isConnected && !target.closest(".pill, [data-act]")) back();
    if (state.layer === "help" && target.id === "help") back(); // the area around the panel
  });
  byId("help")?.addEventListener("cancel", (e) => {
    e.preventDefault();
    if (state.layer === "help") back();
  });
  document.addEventListener("keydown", onKey);
  for (const kind of ["pointermove", "pointerdown", "keydown", "wheel"]) {
    document.addEventListener(kind, store.touch, { capture: true, passive: true });
  }
  addEventListener("focus", store.touch);
}

/** @param {KeyboardEvent} e */
function onKey(e) {
  if (e.metaKey || e.ctrlKey || e.altKey || e.isComposing) return;
  const target = /** @type {HTMLElement} */ (e.target);
  if (target.matches?.("textarea, select, [contenteditable], input:not([type=checkbox])")) return;
  if (e.key === "Escape") {
    e.preventDefault();
    back();
    return;
  }
  const inList = Boolean(target.closest?.("#news-list, #alerts-list"));
  if (inList && (e.key === "ArrowDown" || e.key === "ArrowUp")) {
    e.preventDefault();
    step(e.key === "ArrowDown" ? 1 : -1);
    return;
  }
  if (!state.letterKeys || e.repeat) {
    if (!(e.repeat && state.letterKeys && "jk".includes(e.key.toLowerCase()))) return;
  }
  const key = e.key.toLowerCase();
  if (key === "d") actions.digest(target);
  else if (state.host !== "terminal") return;
  else if (key === "?") state.layer === "help" ? back() : openLayer("help");
  else if (state.layer === "help") return;
  else if (key >= "1" && key <= "9") pick(state.tickers[Number(key) - 1]?.symbol ?? "");
  else if (key === "n") {
    if (state.layer) back();
    if (state.story) stepStory(0);
    else stepStory(1);
  } else if (key === "j") step(1);
  else if (key === "k") step(-1);
  else if (key === "p") actions.pre(target);
  else if (key === "o") openStory();
  else return;
  e.preventDefault();
}
