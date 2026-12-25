// @ts-check
// Small helpers to build and update elements. Text always becomes a text node, never markup.

const SVG = "http://www.w3.org/2000/svg";
const PROPS = new Set(["value", "checked", "hidden", "disabled"]);

/** @typedef {Node | string | number | null | undefined | false} Child */

/**
 * @param {Element} el
 * @param {Record<string, any>} attrs
 * @param {(Child | Child[])[]} children
 */
function fill(el, attrs, children) {
  for (const [name, value] of Object.entries(attrs)) {
    if (value === null || value === undefined || value === false) continue;
    if (name === "style") {
      // The page policy blocks style attributes, so positions go through the style object.
      for (const [k, v] of Object.entries(value)) {
        /** @type {HTMLElement} */ (el).style.setProperty(k, String(v));
      }
    } else if (PROPS.has(name)) {
      /** @type {any} */ (el)[name] = value;
    } else {
      el.setAttribute(name, value === true ? "" : String(value));
    }
  }
  for (const child of children.flat()) {
    if (child === null || child === undefined || child === false) continue;
    el.append(child instanceof Node ? child : document.createTextNode(String(child)));
  }
  return el;
}

/** @param {string} tag @param {Record<string, any>} [attrs] @param {...(Child | Child[])} children */
export const h = (tag, attrs = {}, ...children) =>
  /** @type {HTMLElement} */ (fill(document.createElement(tag), attrs, children));

/** @param {string} tag @param {Record<string, any>} [attrs] @param {...(Child | Child[])} children */
export const svg = (tag, attrs = {}, ...children) =>
  fill(document.createElementNS(SVG, tag), attrs, children);

/** @param {string} id */
export const byId = (id) => /** @type {HTMLElement} */ (document.getElementById(id));

/** @param {Node} node */
const keyOf = (node) => (node instanceof Element ? node.getAttribute("data-key") : null);

/** @param {Element} old @param {Element} next */
function patch(old, next) {
  for (const { name } of [...old.attributes]) {
    if (name !== "style" && name !== "data-placed" && !next.hasAttribute(name)) old.removeAttribute(name);
  }
  for (const { name, value } of [...next.attributes]) {
    if (name !== "style" && old.getAttribute(name) !== value) old.setAttribute(name, value);
  }
  const a = /** @type {any} */ (old);
  const b = /** @type {any} */ (next);
  if (a.style && a.style.cssText !== b.style.cssText) a.style.cssText = b.style.cssText;
  if (a.tagName === "INPUT" && a.checked !== b.checked) a.checked = b.checked;
  update(old, [...next.childNodes]);
}

/**
 * Make the children of `el` match `children`, reusing what is there. Focus, hover, scrolling
 * and a click in progress survive a redraw. Children with `data-key` are matched by key.
 * @param {Element} el
 * @param {(Child | Child[])[]} children
 */
export function update(el, ...children) {
  const wanted = /** @type {Node[]} */ (
    children
      .flat(2)
      .filter((c) => c !== null && c !== undefined && c !== false)
      .map((c) => (c instanceof Node ? c : document.createTextNode(String(c))))
  );
  const keep = new Set(wanted.map(keyOf).filter(Boolean));
  /** @type {Map<string, Node>} */
  const keyed = new Map();
  for (const node of [...el.childNodes]) {
    const key = keyOf(node);
    if (key && keep.has(key) && !keyed.has(key)) keyed.set(key, node);
    else if (key) node.remove();
  }
  let at = el.firstChild;
  for (const next of wanted) {
    const key = keyOf(next);
    const same = (/** @type {Node | null | undefined} */ n) =>
      n && n.nodeName === next.nodeName && keyOf(n) === key;
    let node = key ? keyed.get(key) : at;
    if (!same(node)) {
      el.insertBefore(next, at);
      continue;
    }
    node = /** @type {Node} */ (node);
    if (node !== at) el.insertBefore(node, at);
    if (node instanceof Element) patch(node, /** @type {Element} */ (next));
    else if (node.nodeValue !== next.nodeValue) node.nodeValue = next.nodeValue;
    at = node.nextSibling;
  }
  while (at) {
    const gone = at;
    at = at.nextSibling;
    gone.parentNode?.removeChild(gone);
  }
}

// Control characters, and the ones that reverse or reorder text around them.
const UNSAFE = /[\p{Cc}\u200b-\u200f\u202a-\u202e\u2060-\u2069\ufeff]/gu;

/** Text from outside, ready to show. @param {unknown} text */
export const clean = (text) =>
  String(text ?? "")
    .replace(UNSAFE, " ")
    .replace(/\s+/g, " ")
    .trim();

/** Only http and https. Anything else is not a link. @param {unknown} url @returns {string | null} */
export function safeUrl(url) {
  try {
    const u = new URL(String(url));
    return u.protocol === "http:" || u.protocol === "https:" ? u.href : null;
  } catch {
    return null;
  }
}

/** @param {unknown} url @param {Child[]} children @param {Record<string, any>} [attrs] */
export function link(url, children, attrs = {}) {
  const href = safeUrl(url);
  return href
    ? h("a", { ...attrs, href, target: "_blank", rel: "noopener noreferrer" }, children)
    : h("span", attrs, children);
}
