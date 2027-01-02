import assert from "node:assert/strict";
import test from "node:test";
import { script } from "./helpers.mts";

function storage() {
  const values = new Map<string, string>();
  const writes: string[] = [];
  return {
    values,
    writes,
    getItem: (key: string) => values.get(key) ?? null,
    setItem(key: string, value: string) {
      writes.push(key);
      values.set(key, value);
    },
  };
}

function mainFrame(origin = "https://wplace.live") {
  return { location: { origin }, get top() { return this; } };
}

const initPage = new Function("window", "navigator", "localStorage", script("page_init"));
const initPaint = new Function(
  "window",
  "localStorage",
  "sessionStorage",
  script("paint_init").replace("{{patch_version}}", "1.2.3"),
);

test("page initialization only updates changed audio and palette preferences", () => {
  const local = storage();
  local.values.set("theme", "dark");
  local.values.set("selected-color", "7");
  local.values.set("show-paint-more-than-one-pixel-msg", "true");
  local.values.set("muted", "0");
  const navigator = Object.create({ webdriver: true });
  const main = mainFrame();
  initPage(main, navigator, local);
  assert.deepEqual(Object.fromEntries(local.values), {
    theme: "dark",
    "selected-color": "7",
    "show-paint-more-than-one-pixel-msg": "false",
    muted: "1",
    "show-all-colors": "true",
  });
  assert.equal(navigator.webdriver, undefined);
  local.writes.length = 0;
  initPage(main, {}, local);
  assert.deepEqual(local.writes, []);
  local.values.set("show-all-colors", "false");
  initPage(main, {}, local);
  assert.deepEqual(local.writes, ["show-all-colors"]);
});

const parent = mainFrame();
for (const [name, frame] of Object.entries({
  "same-origin child": { top: parent, location: parent.location },
  "third-party child": { top: parent, location: { origin: "https://other.test" } },
  "backend page": mainFrame("https://backend.wplace.live"),
  "unrelated page": mainFrame("https://wplace.live.example.org"),
  "HTTP page": mainFrame("http://wplace.live"),
  "non-default port": mainFrame("https://wplace.live:8443"),
})) {
  test(`both initializers leave storage untouched on ${name}`, () => {
    const local = storage();
    local.getItem = () => assert.fail("Unexpected storage read");
    const navigator = Object.create({ webdriver: true });
    initPage(frame, navigator, local);
    assert.equal(navigator.webdriver, undefined);
    initPaint(frame, local);
    assert.deepEqual(local.writes, []);
  });
}

test("the WPlace main frame initializes both patch markers without overwriting location", () => {
  const local = storage();
  local.values.set("location", "saved-location");
  const tab = storage();
  initPaint(mainFrame(), local, tab);
  assert.equal(local.values.get("location"), "saved-location");
  assert.equal(local.values.get("last_seen_patch_version"), "1.2.3");
  assert.equal(local.values.get("last_shown_patch_version"), "1.2.3");
  tab.setItem("wap:patch", "1.2.4");
  initPaint(mainFrame(), local, tab);
  assert.equal(local.values.get("last_seen_patch_version"), "1.2.4");
  assert.equal(local.values.get("last_shown_patch_version"), "1.2.4");
});
