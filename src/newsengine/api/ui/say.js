// @ts-check
// Words for a screen reader: one sentence per alert, once. Prices are never announced.

import { byId } from "./dom.js";
import { state, ticker } from "./store.js";
import { T, spoken, symbols } from "./text.js";

let last = "";

/** @param {string} text */
export function say(text) {
  byId("say").textContent = text === "back" ? T.reconnected : text;
}

export function announceAlerts() {
  const id = state.popup?.id ?? "";
  if (!id || id === last) return;
  const a = state.alerts.get(id);
  if (!a) return;
  last = id;
  const sym = symbols(a)[0];
  const company = String(ticker(sym)?.company ?? sym).split(/[\s.,]/)[0];
  say(spoken(a, company));
}
