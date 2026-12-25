// @ts-check
// The pill alone, on a page with no background, for a native window at the notch.
// `?notch=0` draws the floating version. The window may set --notch-w and --notch-h, listens
// for `ne:rect` (the visible area) and may cancel `ne:open` to open the terminal itself.

import { start } from "./api.js";
import { watchRows } from "./digest.js";
import { byId } from "./dom.js";
import { back, mountActions } from "./keys.js";
import { mountPill } from "./pill.js";
import { announceAlerts, say } from "./say.js";
import { onChange, state } from "./store.js";
import { symbols } from "./text.js";

/** @param {string} sym @param {string | null} story @param {string | null} [alert] */
function goTo(sym, story, alert) {
  const q = new URLSearchParams();
  if (sym) q.set("s", sym);
  if (story) q.set("story", story);
  if (alert) q.set("alert", alert);
  const url = `/ui/${q.size ? `?${q}` : ""}`;
  const mine = dispatchEvent(new CustomEvent("ne:open", { detail: { url }, cancelable: true }));
  if (mine) window.open(url, "newsengine");
  if (state.layer) back();
}

const pill = mountPill(byId("pill"), {
  notch: new URLSearchParams(location.search).get("notch") !== "0",
  open: (a) => goTo(symbols(a)[0], a.story_id),
});
mountActions({ press: pill.press, goTo });

onChange(() => {
  pill.draw();
  watchRows();
  announceAlerts();
});

start({ host: "pill", say });
