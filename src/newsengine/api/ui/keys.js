// @ts-check
// Everything he can do, by click or by key. One listener each, so a redraw never loses one.

import { loadStock } from "./api.js";
import { byId, safeUrl } from "./dom.js";
import * as store from "./store.js";
import { state } from "./store.js";
import { symbols } from "./text.js";

/** Where the focus goes back to when a layer closes. @type {HTMLElement | null} */
let before = null;

/** Keep the address in step, so a reload lands on the same stock and story. */
function remember() {
  const q = new URLSearchParams({ s: state.sel });
  if (state.story) q.set("story", state.story);
  history.replaceState(null, "", `?${q}`);
}

/** @param {string} sym @param {string | null} [story] */
export function pick(sym, story = null) {
  if (!store.ticker(sym)) return;
  store.set({ sel: sym, story });
  remember();
  // The reason of its alert is on screen now, so the mark has done its job.
  store.markRead(store.unreadFor(sym));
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
    if (focus) /** @type {HTMLElement | null} */ (row?.querySelector("button"))?.focus({ preventScroll: true });
  }, 20);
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
  if (!state.layer) before = /** @type {HTMLElement | null} */ (document.activeElement);
  store.set({ layer, popup: null, allQuieter: false });
  if (layer === "digest") setTimeout(() => byId("digest-title")?.focus({ preventScroll: true }), 20);
}

/** One step back: help, then digest, then the chosen story. */
export function back() {
  if (state.layer) {
    store.set({ layer: null });
    state.expanded.clear();
    const to = before;
    before = null;
    setTimeout(() => {
      if (to === document.body) return;
      if (to?.isConnected) to.focus({ preventScroll: true });
      else /** @type {HTMLElement | null} */ (document.querySelector(".pill button"))?.focus({ preventScroll: true });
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
    if (!state.expanded.delete(id)) state.expanded.add(id);
    store.changed();
  },
  show: (el) => {
    const id = el.dataset.id ?? "";
    const a = state.alerts.get(id);
    const item = state.digest.find((i) => i.alert_id === id || i.story_id === id);
    goTo(a ? symbols(a)[0] : (item?.ticker ?? ""), a?.story_id ?? item?.story_id ?? null);
  },
  all: () => store.set({ allQuieter: true }),
  readall: () => store.markAllRead(),
  digest: () => (state.layer === "digest" ? back() : openLayer("digest")),
  help: () => openLayer("help"),
  letters: () => {
    store.set({ letterKeys: !state.letterKeys });
    try {
      localStorage.setItem("ne.letters", state.letterKeys ? "on" : "off");
    } catch {
      // Lasts until the page closes.
    }
  },
  table: () => store.set({ table: !state.table }),
  terminal: () => goTo("", null),
  back,
};

/** Show a stock and a story. The pill page replaces this: there it opens the terminal.
 * @type {(sym: string, story: string | null) => void} */
let goTo = (sym, story) => {
  if (state.layer) back();
  pick(sym, story);
};

/** @param {{ press: () => void, goTo?: typeof goTo }} options */
export function mountActions({ press, goTo: other }) {
  if (other) goTo = other;
  try {
    state.letterKeys = localStorage.getItem("ne.letters") !== "off";
  } catch {
    // Default.
  }
  document.addEventListener("click", (e) => {
    const target = /** @type {HTMLElement} */ (e.target);
    if (target.closest("a")) return;
    const el = /** @type {HTMLElement | null} */ (target.closest("[data-act]"));
    if (el?.dataset.act === "pill") {
      before = /** @type {HTMLElement} */ (el);
      press();
      if (state.layer === "digest") setTimeout(() => byId("digest-title")?.focus({ preventScroll: true }), 20);
    } else if (el) actions[el.dataset.act ?? ""]?.(el);
    if (state.layer === "digest" && target.isConnected && !target.closest(".pill, [data-act]")) back();
    if (state.layer === "help" && target.id === "help") back(); // the area around the panel
  });
  byId("help")?.addEventListener("cancel", (e) => {
    e.preventDefault();
    if (state.layer === "help") back();
  });
  document.addEventListener("keydown", onKey);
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
  const inNews = Boolean(target.closest?.("#news-list"));
  if (inNews && (e.key === "ArrowDown" || e.key === "ArrowUp") && !state.layer) {
    e.preventDefault();
    stepStory(e.key === "ArrowDown" ? 1 : -1);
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
  } else if (key === "j") stepStory(1);
  else if (key === "k") stepStory(-1);
  else if (key === "o") openStory();
  else return;
  e.preventDefault();
}
