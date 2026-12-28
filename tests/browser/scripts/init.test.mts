import assert from "node:assert/strict";
import test from "node:test";
import { script } from "./helpers.mts";

function storage() {
  const values = new Map<string, string>();
  return { values, setItem: values.set.bind(values) };
}

test("page initialization sets audio and color preferences", () => {
  const local = storage();
  new Function("navigator", "localStorage", script("page_init"))({}, local);
  assert.equal(local.values.get("muted"), "1");
  assert.equal(local.values.get("selected-color"), "1");
  assert.equal(local.values.get("show-all-colors"), "true");
});

test("only the main frame initializes patch markers without overwriting location", () => {
  const source = script("paint_init").replace("{{patch_version}}", "1.2.3");
  const init = new Function("window", "localStorage", source);
  const local = storage();
  const main = { get top() { return this; } };
  init({ top: main }, local);
  assert.equal(local.values.size, 0);
  local.setItem("location", "saved-location");
  init(main, local);
  assert.equal(local.values.get("location"), "saved-location");
  assert.equal(local.values.get("last_seen_patch_version"), "1.2.3");
  assert.equal(local.values.get("last_shown_patch_version"), "1.2.3");
});
