// @ts-check
// The notch window's side of pill.html. Notch.swift runs this before the page's own scripts;
// a normal browser never sees it.
(() => {
  // @ts-ignore: only there inside the window
  const tell = (/** @type {object} */ m) => window.webkit.messageHandlers.ne.postMessage(m);

  addEventListener("ne:rect", (e) => {
    const { x, y, width, height } = /** @type {CustomEvent} */ (e).detail;
    tell({ rect: [x, y, width, height] });
  });
  addEventListener("ne:open", (e) => {
    e.preventDefault(); // the default browser opens it, not this window
    tell({ open: /** @type {CustomEvent} */ (e).detail.url });
  });

  Object.assign(window, {
    neNotch: {
      /** The camera's size on this Mac. @param {number} w @param {number} h */
      size(w, h) {
        document.documentElement.style.setProperty("--notch-w", `${w}px`);
        document.documentElement.style.setProperty("--notch-h", `${h}px`);
        document.documentElement.style.setProperty("--bar-h", `${h}px`); // h covers the menu bar
      },
      /** The pointer came or left: WebKit does not say so in a window without the keyboard.
       * @param {boolean} on */
      hover(on) {
        const kind = on ? "pointerenter" : "pointerleave";
        document.querySelector(".shape")?.dispatchEvent(new PointerEvent(kind));
      },
      /** A click somewhere else. The window never has the keyboard, so Esc cannot close it. */
      outside() {
        if (document.getElementById("pill")?.dataset.state !== "digest") return;
        document.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape", cancelable: true }));
      },
    },
  });
})();
