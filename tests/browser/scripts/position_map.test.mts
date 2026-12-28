import assert from "node:assert/strict";
import test from "node:test";
import { evaluate } from "./helpers.mts";

const position = evaluate("position_map", { window: { innerWidth: 1200, innerHeight: 820 } });
const location = { lat: 35.68135, lng: 139.7678, zoom: 15 };

async function camera(name: string) {
  // Each case imports a distinct module so its camera is shared only with the evaluated script.
  const modulePath = "data:text/javascript," + encodeURIComponent(`
    export const state = { map: null };
    export const name = ${JSON.stringify(name)};
  `);
  const { state } = await import(modulePath);
  const idle = new Set<() => void>();
  const map = {
    zoom: 15,
    offset: 0,
    loaded: () => true,
    isMoving: () => false,
    getZoom: () => map.zoom,
    getSource: (id: string) => id === "pixel-art-layer",
    isSourceLoaded: () => true,
    getCanvas: () => ({ getBoundingClientRect: () => ({ left: 0, top: 0 }) }),
    project: () => ({ x: 600 + map.offset, y: 410 }),
    on: (event: string, fn: () => void) => { if (event === "idle") idle.add(fn); },
    off: (event: string, fn: () => void) => { if (event === "idle") idle.delete(fn); },
    jumpTo: (_options: { center: number[]; zoom: number }): void => { throw new Error("Unexpected jump"); },
  };
  state.map = map;
  const request = { mapState: { modulePath, exportName: "state" }, location, jump: false, timeoutMs: 1000 };
  return { idle, map, request, state };
}

test("initial navigation checks the projected target without jumping or requiring another idle", async () => {
  const { map, request } = await camera("initial");
  await position(request);
  map.offset = 8.192;
  await assert.rejects(position(request), /viewport center/);
  map.offset = 0;
  map.zoom = 13;
  await assert.rejects(position(request), /camera/);
});

test("a jump subscribes before moving and checks the destination only after idle", async () => {
  const { map, request, idle } = await camera("jump");
  let jumps = 0;
  map.jumpTo = ({ center, zoom }) => {
    assert.equal(idle.size, 1);
    assert.deepEqual(center, [location.lng, location.lat]);
    assert.equal(zoom, 15);
    jumps++;
    map.offset = 8.192;
    setImmediate(() => {
      map.offset = 0;
      for (const fn of idle) fn();
    });
  };
  await position({ ...request, jump: true });
  await position({ ...request, jump: true });
  assert.equal(jumps, 2);
  assert.equal(idle.size, 0);
});

test("missing map, timeout and jump failure abort without retaining idle listeners", async () => {
  const { map, request, idle, state } = await camera("failure");
  await assert.rejects(position({ ...request, jump: true }), /Unexpected jump/);
  assert.equal(idle.size, 0);
  map.loaded = () => false;
  await assert.rejects(position({ ...request, timeoutMs: 0 }), /idle timed out/);
  assert.equal(idle.size, 0);
  state.map = null;
  await assert.rejects(position({ ...request, timeoutMs: 0 }), /initialization timed out/);
});

test("a missing destination layer or a replaced map cannot authorize input", async () => {
  const { map, request, idle, state } = await camera("stale");
  map.jumpTo = () => {
    map.isSourceLoaded = () => false;
    for (const fn of idle) fn();
  };
  await assert.rejects(position({ ...request, jump: true }), /pixel source/);
  map.isSourceLoaded = () => true;
  map.jumpTo = () => {
    state.map = null;
    for (const fn of idle) fn();
  };
  await assert.rejects(position({ ...request, jump: true }), /camera/);
  assert.equal(idle.size, 0);
});
