// @ts-check
// The pill: one black shape at the top. It rests, grows once for a real interrupt, leaves a
// mark when that was missed, and opens into the digest. Used in the terminal page and alone
// in pill.html, where the shape sits around the camera of a MacBook.

import { digest } from "./digest.js";
import { h, update } from "./dom.js";
import { clock, dot, facts, move, num, sep, sr, toldWith } from "./parts.js";
import * as store from "./store.js";
import * as t from "./text.js";
import { state } from "./store.js";

const OPEN_MS = 7000;
const OPEN_MS_STILL = 10000; // with reduced motion there is less to catch the eye
const GROW = 300;
const SHRINK = 220;
const still = matchMedia("(prefers-reduced-motion: reduce)");

// ------------------------------------------------------------------ what it says
/** The one state to show, in order of importance. A missed alert keeps its name whatever else
 * is wrong; the trouble is then a "!" beside it. */
function current() {
  if (state.layer === "digest" && !store.inTab()) return "digest";
  if (state.popup && state.alerts.has(state.popup.id)) return "alert";
  if (store.unread().marks.length) return "missed";
  return trouble() || "rest";
}

function trouble() {
  if (state.conn === "offline") return "offline";
  if (store.noInternet()) return "nonet";
  return store.allStale() ? "stale" : "";
}

/** The same trouble as plain words, beside a missed alert. @param {string} kind */
const troubleText = (kind) =>
  ends(kind, false).flat().map((x) => (x instanceof Node ? x.textContent : x)).join(" "); // "prices old 16:20"

/** @param {string} kind @param {boolean} notch @returns {[any[], any[]]} left and right of the camera */
function ends(kind, notch) {
  const now = store.clock.now();
  const { marks, waiting } = store.unread();
  const mark = marks.length ? [dot("unread"), sr(`${t.plural(marks.length, "unread alert")}.`)] : [];
  switch (kind) {
    case "offline":
      return [["offline"], [clock(state.health?.now)]];
    case "nonet":
      return [["no internet"], [clock(state.health?.network?.offline_since ?? now)]];
    case "stale":
      return [["prices old"], [clock(store.lastPriceAt())]];
    case "missed": {
      const wrong = trouble() || (store.onHold() ? "hold" : "");
      const what = wrong === "hold" ? "price alerts on hold" : wrong ? troubleText(wrong) : ""; // "prices old 16:20"
      const bang = wrong ? [h("b", { class: "bang", title: what }, "!"), sr(what)] : [];
      // Two or more: the one that matters most by name, and how many wait behind it.
      const a = marks[0];
      const m = t.alertMove(a, now);
      // This mark can stand for hours, so it shows the move of now, or of the day the prices are
      // from. For a group, a later day or an old price only the alert's own number is known: then
      // its time stands beside it.
      const live = store.liveMove(a);
      const k = store.ticker(t.symbols(a)[0]);
      const right = store.causeFound(a)
        ? "cause found"
        : live !== null
          ? [move(live), store.isEarlier(k) ? h("span", { class: "then" }, t.nyWeekday(k.as_of).slice(0, 3)) : null]
          : m.value === null
            ? m.unit
            : [move(m.value, t.upTo(a), true), h("span", { class: "then" }, clock(a.created_at))];
      const others = marks.length > 1 ? [h("span", {}, num(`+${marks.length - 1}`), t.symbols(a).length > 1 ? " more" : "")] : [];
      return [[...mark, h("b", { class: "sym" }, t.shortSymbols(a))], [right, others, bang].flat().filter(Boolean)];
    }
    default: {
      const hold = store.onHold();
      const right = [];
      if (hold) right.push(h("b", { class: "bang" }, notch ? "!" : "! on hold"));
      if (hold && notch) right.push(sr("price alerts on hold"));
      if (waiting) right.push(dot("ring"), num(String(waiting)), notch ? null : " in digest");
      if (waiting && notch) right.push(sr("in the digest"));
      if (!right.length) {
        const starting = state.conn === "starting";
        right.push(dot("calm"), notch ? sr(starting ? "starting" : "quiet") : starting ? "starting" : "quiet");
      }
      return [[], right];
    }
  }
}

/** The open alert. `line`: one line in the header of the terminal, where nothing may cover the
 * price or the chart. @param {boolean} notch @param {boolean} line */
function alertBody(notch, line) {
  const popup = /** @type {{ id: string, more: number }} */ (state.popup);
  const a = state.alerts.get(popup.id);
  const now = store.clock.now();
  const story = t.mayName(a) ? store.storyById(a.story_id, t.symbols(a)) : undefined;
  const m = t.alertMove(a, now);
  const w = toldWith(a, story);
  const said = w.text || t.company(t.symbols(a), state.tickers);
  const group = t.symbols(a); // named below when the sentence only counts them
  const names = group.length > 1 && !group.every((s) => said.includes(s)) ? t.list(group) : "";
  const later = t.foundLater(a, story);
  const symbol = h("b", { class: "sym" }, t.shortSymbols(a));
  const amount = m.value === null ? h("span", { class: "move" }, m.unit) : move(m.value, t.upTo(a));
  // "today" goes without saying. Anything else stands beside the time.
  const unit = m.value !== null && m.unit !== "today" ? m.unit : "";
  const more = popup.more ? h("span", {}, num(`+${popup.more}`), " more") : null;
  // Nothing to add to "no clear cause yet": then those words are the sentence.
  const grade = h("b", {}, said ? w.grade : "Price move");
  const sentence = said || `${w.grade}.`;
  if (line) {
    return h("button", { class: "face alert line", "data-act": "pill", "data-key": "alert" },
      h("span", { class: "end" }, dot("unread"), symbol, amount, unit ? h("span", { class: "unit" }, unit, sep()) : null),
      h("span", { class: "grade" }, grade), h("bdi", { class: "say cut" }, sentence), more);
  }
  return h(
    "button",
    { class: "face alert", "data-act": "pill", "data-key": "alert" },
    h("span", { class: "top" }, h("span", { class: "end left" }, symbol), h("span", { class: "end right" }, amount)),
    h(
      "span",
      { class: "body" },
      h("span", { class: "grade" }, grade, facts([w.basis, a.confidence === "low" ? "low confidence" : ""], true),
        h("span", { class: "at" }, facts([more, unit, num(t.time(later ? story.first_seen : a.created_at))]))),
      h("bdi", { class: "say clamp2" }, sentence),
      names || later || m.rest || w.latest
        ? h("span", { class: "facts" },
            facts([names, later, m.rest.replace(/^\(|\)$/g, ""), w.latest && `Latest headline: ${w.latest}`]))
        : null,
    ),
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
  // The shadow and the edge of an open pill, and the curved shoulders where it meets the top of
  // the screen. They stand outside the shape, so they are no part of what `ne:rect` reports.
  const frame = h("div", { class: "frame" }, h("i", { class: "shade" }), shape,
    h("i", { class: "rim" }), h("i", { class: "ear ear-l" }), h("i", { class: "ear ear-r" }));
  root.append(frame);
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
    const from = grows ? look() : null;
    const line = !notch && store.inTab();
    root.dataset.state = next;
    root.classList.toggle("bar", line);
    root.dataset.waiting = String(store.unread().waiting > 0);
    if (next === "digest") update(inner, digest(notch));
    else if (next === "alert") update(inner, alertBody(notch, line));
    else {
      const [a, b] = ends(next, notch);
      update(
        inner,
        h(
          "button",
          { class: "face", "data-act": "pill", "data-key": "bar" },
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

  /** Its size and its corners, now. */
  function look() {
    const { width, height } = shape.getBoundingClientRect();
    return { width, height, corners: getComputedStyle(shape).borderRadius };
  }

  /** One growth from the top edge, 300 ms, no bounce. The words are laid out at their final
   * width from the start and come in at the end, so they never slide or wrap on the way.
   * @param {ReturnType<typeof look>} from */
  function animate(from) {
    for (const a of [...shape.getAnimations(), ...inner.getAnimations()]) a.cancel();
    inner.style.width = "";
    if (still.matches) {
      inner.animate([{ opacity: 0 }, { opacity: 1 }], { duration: 120, easing: "ease-out" });
      return;
    }
    const to = look();
    const grows = to.width * to.height > from.width * from.height;
    const duration = grows ? GROW : SHRINK;
    inner.style.width = `${to.width}px`;
    inner.animate([{ opacity: 0 }, { opacity: 1 }], { duration: 150, delay: duration - 150, fill: "backwards", easing: "ease-out" });
    const change = shape.animate(
      [
        { width: `${from.width}px`, height: `${from.height}px`, borderRadius: from.corners },
        { width: `${to.width}px`, height: `${to.height}px`, borderRadius: to.corners },
      ],
      { duration, easing: grows ? "cubic-bezier(.2, .8, .2, 1)" : "ease-in" },
    );
    change.onfinish = () => (inner.style.width = "");
  }

  /** The visible rectangle, for a native window that lets clicks through everywhere else. */
  new ResizeObserver(() => {
    const { x, y, width, height } = shape.getBoundingClientRect();
    dispatchEvent(new CustomEvent("ne:rect", { detail: { x, y, width, height } }));
  }).observe(shape);

  /** Click or Enter on the pill. In the terminal a single mark leads straight to its stock. */
  function press() {
    const { marks } = store.unread();
    const only = store.inTab() && !state.layer && marks.length === 1 ? marks[0] : null;
    const a = (state.popup && state.alerts.get(state.popup.id)) || only;
    if (a) {
      // At the notch its sentence stood in the open pill. In the terminal it is read once it stands
      // on the page that opens now.
      if (state.host === "pill") store.markRead([a]);
      else store.set({ popup: null });
      open(a);
    } else store.set({ layer: "digest" });
  }

  return { draw, press };
}
