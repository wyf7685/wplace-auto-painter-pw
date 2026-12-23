import assert from "node:assert/strict";
import test from "node:test";
import { script } from "./helpers.mjs";

function storage() {
  /** @type {Map<string, string>} */
  const values = new Map();
  return { values, setItem: values.set.bind(values) };
}

test("page initialization sets audio and color preferences", () => {
  const local = storage();
  new Function("navigator", "localStorage", script("page_init"))({}, local);
  assert.equal(local.values.get("muted"), "1");
  assert.equal(local.values.get("selected-color"), "1");
  assert.equal(local.values.get("show-all-colors"), "true");
});

test("only the main frame initializes location and both patch markers", () => {
  const data = {
    channelId: "sample",
    patchVersion: "1.2.3",
    location: { lat: 10, lng: 20, zoom: 12 },
    paintArgs: [],
    modules: {},
  };
  const source = script("paint_btn").replace("{{script_data}}", btoa(JSON.stringify(data)));
  const init = new Function("window", "document", "localStorage", "console", source);
  const local = storage();
  /** @type {string[]} */
  const messages = [];
  const output = { log: messages.push.bind(messages) };
  const document = new EventTarget();
  const main = {};
  main.top = main;
  init({ top: main }, document, local, output);
  assert.equal(local.values.size, 0);
  init(main, document, local, output);
  const location = local.values.get("location");
  assert.ok(location);
  assert.deepEqual(JSON.parse(location), data.location);
  assert.equal(local.values.get("last_seen_patch_version"), data.patchVersion);
  assert.equal(local.values.get("last_shown_patch_version"), data.patchVersion);
  assert.deepEqual(messages, ["sample version 1.2.3"]);
});
