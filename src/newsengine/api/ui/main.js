// @ts-check
// The terminal page.

import { start } from "./api.js";
import { drawChart, mountChart } from "./chart.js";
import { watchRows } from "./digest.js";
import { byId } from "./dom.js";
import { mountActions, pick } from "./keys.js";
import { mountPill } from "./pill.js";
import { announceAlerts, say } from "./say.js";
import { onChange, seeShown, showWhy, state } from "./store.js";
import { drawHeader, drawHelp, drawNews, drawStock, drawWatchlist } from "./terminal.js";

const query = new URLSearchParams(location.search);
state.sel = query.get("s") ?? "";
state.story = query.get("story");
if (query.has("alert")) showWhy(query.get("alert"));

const pill = mountPill(byId("pill"), {
  notch: false,
  open: (a) => pick((a.members?.length ? a.members : a.tickers)[0], a.story_id, a.id),
});
mountActions({ press: pill.press });
mountChart(byId("chart"));

onChange(() => {
  document.body.dataset.conn = state.conn;
  drawHeader();
  drawWatchlist();
  drawStock();
  seeShown();
  drawChart(byId("chart"));
  drawNews();
  drawHelp();
  pill.draw();
  watchRows();
  announceAlerts();
});

start({ host: "terminal", say });
