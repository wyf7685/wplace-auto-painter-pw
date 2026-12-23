import { readFileSync } from "node:fs";

/**
 * @typedef {{
 *   chunk_discovery: typeof import("../../../scripts/browser/chunk_discovery").default,
 *   module_verify: typeof import("../../../scripts/browser/module_verify").default,
 *   purchase: typeof import("../../../scripts/browser/purchase").default
 * }} Entries
 */

/** @param {keyof Entries | "page_init" | "paint_btn"} name */
export function script(name) {
  const url = new URL(`../../../app/assets/js/${name}.js`, import.meta.url);
  return readFileSync(url, "utf8");
}

// Supply browser globals per invocation without mutating the Node environment.
/**
 * @template {keyof Entries} K
 * @param {K} name
 * @param {Record<string, unknown>} [globals]
 * @returns {Entries[K]}
 */
export function evaluate(name, globals = {}) {
  const load = new Function(...Object.keys(globals), `return (${script(name)});`);
  return load(...Object.values(globals));
}
