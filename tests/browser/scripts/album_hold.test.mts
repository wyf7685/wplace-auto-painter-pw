import assert from "node:assert/strict";
import test from "node:test";
import { evaluate } from "./helpers.mts";

class House extends EventTarget {
  matches(selector: string) {
    return selector === ".mine .building";
  }
  getRootNode() {
    return this;
  }
  querySelector() {
    return null;
  }
}

function fixture() {
  const window = new House();
  const observe = evaluate("album_hold", {
    window,
    Element: House,
  });
  const monitor = observe(window as unknown as Element);
  function send(type: string, x = 10, y = 20) {
    window.dispatchEvent(Object.assign(new Event(type), { clientX: x, clientY: y, button: 0 }));
  }
  send("pointerdown");
  return { monitor, send };
}

test("movement is measured from the press, not the previous move", () => {
  const { monitor, send } = fixture();
  send("pointermove", 13, 24);
  assert.equal(monitor.status(), "");
  send("pointermove", 16, 20);
  send("pointermove");
  assert.equal(monitor.status(), "pointermove");
  monitor.dispose();
});

for (const reason of ["pointercancel", "pointerup", "blur"]) {
  test(`${reason} interrupts until the next press`, () => {
    const { monitor, send } = fixture();
    send(reason);
    send("focus");
    assert.equal(monitor.status(), reason);
    send("pointerdown");
    assert.equal(monitor.status(), "");
    monitor.dispose();
    send(reason);
    assert.equal(monitor.status(), "");
  });
}
