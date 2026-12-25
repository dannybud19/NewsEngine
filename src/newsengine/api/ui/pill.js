// @ts-check
// The pill: one black shape at the top. It rests, grows once for a real interrupt, leaves a
// mark when that was missed, and opens into the digest. Used in the terminal page and alone
// in pill.html, where the shape sits around the camera of a MacBook.

import { digest } from "./digest.js";
import { h, update } from "./dom.js";
import { dot, move, sr } from "./parts.js";
import * as store from "./store.js";
import * as t from "./text.js";
import { state } from "./store.js";

const OPEN_MS = 7000;
const OPEN_MS_STILL = 10000; // with reduced motion there is less to catch the eye
const still = matchMedia("(prefers-reduced-motion: reduce)");

// ------------------------------------------------------------------ what it says
/** The one state to show, in order of importance. A missed alert keeps its name whatever else
 * is wrong; the trouble is then a "!" beside it. */
function current() {
  if (state.layer === "digest") return "digest";
  if (state.popup && state.alerts.has(state.popup.id)) return "alert";
  if (store.unread().marks.length) return "missed";
  return trouble() || "rest";
}

function trouble() {
  if (state.conn === "offline") return "offline";
  if (store.noInternet()) return "nonet";
  return store.allStale() ? "stale" : "";
}

/** @param {string} kind @param {boolean} notch @returns {[any[], any[]]} left and right of the camera */
function ends(kind, notch) {
  const now = store.clock.now();
  const { marks, waiting } = store.unread();
  const mark = marks.length ? [dot("unread"), sr(`${t.plural(marks.length, "unread alert")}.`)] : [];
  switch (kind) {
    case "offline":
      return [["offline"], [t.when(state.health?.now, now)]];
    case "nonet":
      return [["no internet"], [t.when(state.health?.network?.offline_since ?? now, now)]];
    case "stale":
      return [["prices old"], [t.when(store.lastPriceAt(), now)]];
    case "missed": {
      const wrong = trouble();
      const what = wrong ? ends(wrong, notch).flat().join(" ") : ""; // "prices old 16:20"
      const bang = wrong ? [h("b", { class: "bang", title: what }, "!"), sr(what)] : [];
      if (marks.length > 1) return [mark, [t.plural(marks.length, "alert"), ...bang]];
      const a = marks[0];
      const m = t.alertMove(a, store.clock.now());
      const right = store.causeFound(a) ? "cause found" : m.value === null ? m.unit : move(m.value, t.upTo(a));
      return [[...mark, h("b", {}, t.shortSymbols(a))], [right, ...bang]];
    }
    default: {
      const hold = store.onHold();
      const right = [];
      if (hold) right.push(h("b", { class: "bang" }, notch ? "!" : "! on hold"));
      if (hold && notch) right.push(sr("price alerts on hold"));
      if (waiting) right.push(dot("ring"), notch ? String(waiting) : `${waiting} in digest`);
      if (waiting && notch) right.push(sr("in the digest"));
      if (!right.length) {
        const starting = state.conn === "starting";
        right.push(dot("calm"), notch ? sr(starting ? "starting" : "quiet") : starting ? "starting" : "quiet");
      }
      return [[], right];
    }
  }
}

/** @param {boolean} notch */
function alertBody(notch) {
  const popup = /** @type {{ id: string, more: number }} */ (state.popup);
  const a = state.alerts.get(popup.id);
  const story = t.mayName(a) ? store.storyById(a.story_id, t.symbols(a)) : undefined;
  const m = t.alertMove(a, store.clock.now());
  const outlets = story?.outlets?.length ?? a.sources?.length ?? 0;
  const qualifier = [m.unit, m.rest].filter(Boolean).join(" ");
  const said = t.why(a).text;
  const group = t.symbols(a); // named below when the sentence only counts them
  const facts = [
    group.length > 1 && !group.every((s) => said.includes(s)) ? t.list(group) : "",
    notch ? qualifier : "",
    a.story_id && a.kind !== "market_wide" && t.mayName(a) && !t.countsOutlets(said)
      ? t.outletCount(outlets, story ? story.unconfirmed : a.corroboration === "single_source")
      : "",
    a.confidence === "low" ? "low confidence" : "",
    t.time(story && t.foundLater(a, story) ? story.first_seen : a.created_at),
    t.foundLater(a, story),
    popup.more ? `+${popup.more} more` : "",
  ].filter(Boolean);
  const top = [
    h("span", { class: "end left" }, dot("unread"), h("b", {}, t.shortSymbols(a))),
    h(
      "span",
      { class: "end right" },
      m.value === null ? m.unit : move(m.value, t.upTo(a)),
      notch ? null : h("span", { class: "dim unit" }, m.value === null ? m.rest : qualifier),
    ),
  ];
  return h(
    "button",
    { class: "face alert", "data-act": "pill", "data-key": "alert" },
    h("span", { class: "top" }, top),
    h("bdi", { class: "say clamp2" }, said),
    h("span", { class: "facts" }, facts.map((f, i) => h("span", {}, f, i < facts.length - 1 ? " ·" : ""))),
  );
}

// ------------------------------------------------------------------ the shape
/**
 * @param {HTMLElement} root
 * @param {{ notch: boolean, open: (a: any) => void }} options `open`: show an alert in the terminal
 */
export function mountPill(root, { notch, open }) {
  const shape = h("div", { class: "shape" });
  const inner = h("div", { class: "inner" });
  shape.append(inner);
  root.append(shape);
  root.classList.add("pill", notch ? "notch" : "float");

  let kind = "";
  let left = 0; // time the open alert has left, in ms
  let since = 0; // when it started running, 0 while paused
  /** @type {ReturnType<typeof setTimeout> | undefined} */
  let timer;
  let over = false; // the pointer is on it. Not `:hover`: in the notch window that can stay stuck
  let held = false; // the pointer or the focus is on it

  const run = () => {
    clearTimeout(timer);
    since = 0;
    if (!state.popup || held) return;
    since = performance.now();
    timer = setTimeout(() => store.set({ popup: null }), left);
  };
  const pause = (/** @type {boolean} */ on) => {
    if (on === held) return;
    held = on;
    if (on && since) left = Math.max(1500, left - (performance.now() - since));
    run();
  };
  shape.addEventListener("pointerenter", () => pause((over = true)));
  shape.addEventListener("pointerleave", () => {
    over = false;
    pause(shape.matches(":focus-within"));
  });
  shape.addEventListener("focusin", () => pause(true));
  shape.addEventListener("focusout", () => pause(over));

  let shown = "";
  function draw() {
    const next = current();
    const popupKey = state.popup ? `${state.popup.id}/${state.popup.more}` : "";
    if (popupKey !== shown) {
      shown = popupKey;
      left = still.matches ? OPEN_MS_STILL : OPEN_MS;
      // Focus left on the closed pill must not hold a new alert open for ever.
      held = over;
      run();
    }
    const grows = kind !== "" && next !== kind;
    const from = grows ? shape.getBoundingClientRect() : null;
    root.dataset.state = next;
    root.dataset.waiting = String(store.unread().waiting > 0);
    if (next === "digest") update(inner, digest(notch));
    else if (next === "alert") update(inner, alertBody(notch));
    else {
      const [a, b] = ends(next, notch);
      update(
        inner,
        h(
          "button",
          { class: "face", "data-act": "pill", "data-key": "bar", title: "Open the digest" },
          h(
            "span",
            { class: "top" },
            h("span", { class: "end left" }, a),
            h("span", { class: "end right" }, b),
          ),
        ),
      );
    }
    kind = next;
    if (from) animate(from);
  }

  /** One growth from the top edge, 300 ms. No bounce. @param {DOMRect} from */
  function animate(from) {
    for (const a of [...shape.getAnimations(), ...inner.getAnimations()]) a.cancel();
    inner.animate([{ opacity: 0 }, { opacity: 1 }], { duration: still.matches ? 120 : 220, easing: "ease-out" });
    if (still.matches) return;
    const to = shape.getBoundingClientRect();
    shape.animate(
      [
        { width: `${from.width}px`, height: `${from.height}px` },
        { width: `${to.width}px`, height: `${to.height}px` },
      ],
      { duration: 300, easing: "cubic-bezier(.2, .8, .2, 1)" },
    );
  }

  /** The visible rectangle, for a native window that lets clicks through everywhere else. */
  new ResizeObserver(() => {
    const { x, y, width, height } = shape.getBoundingClientRect();
    dispatchEvent(new CustomEvent("ne:rect", { detail: { x, y, width, height } }));
  }).observe(shape);

  /** Click or Enter on the pill. */
  function press() {
    const a = state.popup && state.alerts.get(state.popup.id);
    if (a) {
      store.markRead([a]);
      open(a);
    } else store.set({ layer: "digest" });
  }

  return { draw, press };
}
