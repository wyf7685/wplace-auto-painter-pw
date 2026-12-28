import assert from "node:assert/strict";
import test from "node:test";
import { setImmediate as nextTurn } from "node:timers/promises";
import { evaluate } from "./helpers.mts";

interface Bridge {
  id: string;
  runSubmit: () => void;
  parentElement?: object;
}

test("panel remounts and duplicate clicks cannot replay a batch on a reused page", async () => {
  const modulePath = "data:text/javascript," + encodeURIComponent(`
    export const painted = [], previews = [], season = 3;
    export const painter = { async paint(pixels) { painted.push(pixels); return { chargesRecovered: 1 }; } };
    export async function worker(pixels) { previews.push(pixels); }
  `);
  const ref = (exportName: string) => ({ modulePath, exportName });
  const modules = { painter: ref("painter"), worker: ref("worker"), season: ref("season"), mapState: ref("state") };
  const timers = new Set<() => void>();
  const messages: string[] = [];
  let attached: Bridge | undefined;
  const parent = {
    appendChild(bridge: Bridge) {
      attached = bridge;
      bridge.parentElement = this;
    },
  };
  const button = { getClientRects: () => [1], parentElement: parent };
  const install = evaluate("paint_btn", {
    document: {
      createElement: () => ({ setAttribute() {}, remove() { attached = undefined; } }),
      querySelectorAll: () => [button],
    },
    window: {
      getComputedStyle: () => ({ visibility: "visible" }),
      setInterval(fn: () => void) { timers.add(fn); return fn; },
      clearInterval: (fn: () => void) => timers.delete(fn),
    },
    console: { log: (message: string) => messages.push(message) },
  });
  // Import the same runtime module to inspect the two independently delivered payloads.
  const { painted, previews } = await import(modulePath);
  let previous: Bridge | undefined;
  for (const color of [1, 2]) {
    install({ channelId: `test-${color}`, paintArgs: [[[1, 2], [3, 4], color]], modules });
    for (const tick of timers) tick();
    assert.ok(attached);
    assert.equal(attached.id, `bridge-test-${color}`);
    const bridge: Bridge = attached;
    button.parentElement = { ...parent };
    for (const tick of timers) tick();
    assert.equal(attached.parentElement, button.parentElement);
    previous?.runSubmit();
    bridge.runSubmit();
    bridge.runSubmit();
    await nextTurn();
    assert.equal(attached, undefined);
    assert.equal(timers.size, 0);
    previous = bridge;
  }
  assert.deepEqual(painted, [1, 2].map(colorIdx => [{ tile: [1, 2], pixel: [3, 4], colorIdx, season: 3 }]));
  assert.deepEqual(previews, painted);
  assert.deepEqual(messages, ["test-1 submit-success 1", "test-2 submit-success 1"]);
});
