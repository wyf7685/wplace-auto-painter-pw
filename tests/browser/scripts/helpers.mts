import { readFileSync } from "node:fs";

type Entries = {
  album_hold: typeof import("../../../scripts/browser/album_hold").default;
  chunk_discovery: typeof import("../../../scripts/browser/chunk_discovery").default;
  module_verify: typeof import("../../../scripts/browser/module_verify").default;
  position_map: typeof import("../../../scripts/browser/position_map").default;
  site_request: typeof import("../../../scripts/browser/site_request").default;
  submit_bridge: typeof import("../../../scripts/browser/submit_bridge").default;
};

export function script(name: keyof Entries | "page_init" | "paint_init") {
  const url = new URL(`../../../app/assets/js/${name}.js`, import.meta.url);
  return readFileSync(url, "utf8");
}

// Supply browser globals per invocation without mutating the Node environment.
export function evaluate<K extends keyof Entries>(
  name: K,
  globals: Record<string, unknown> = {},
): Entries[K] {
  const load = new Function(...Object.keys(globals), `return (${script(name)});`);
  return load(...Object.values(globals));
}
