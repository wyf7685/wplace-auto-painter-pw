import assert from "node:assert/strict";
import test from "node:test";
import { evaluate } from "./helpers.mts";

const verify = evaluate("module_verify");
const modulePath = "data:text/javascript," + encodeURIComponent(`
  export const painter = { paint() { throw new Error("unexpected call"); } };
  export function worker() { throw new Error("unexpected call"); }
  export const season = 0, negative = -1, fractional = 1.5, text = "2", unset = undefined;
  export const state = { get map() { throw new Error("not mounted"); } };
  export const inherited = new class { get map() { throw new Error("unexpected getter"); } };
  export const pending = { map: null };
  export const arrayStore = [], numeric = { map: 42 }, textMap = { map: "invalid" }, list = { map: [] };
  export const writeOnly = { set map(value) {} };
  class Camera {
    getCanvas() {} getZoom() {} isMoving() {} loaded() {} getSource() {} isSourceLoaded() {}
    project() {} jumpTo() { throw new Error("unexpected jump"); } on() {} off() {}
  }
  export const mounted = { map: new Camera() };
  export const incomplete = { map: Object.assign(new Camera(), { getSource: false }) };
  export const unsafe = { map: Object.defineProperty(new Camera(), "project", {
    get() { throw new Error("unexpected camera getter"); }
  }) };
`);
const ref = (exportName: string) => ({ modulePath, exportName });
const submit = { painter: ref("painter"), worker: ref("worker"), season: ref("season") };
const modules = { submit, mapState: ref("state") };

test("verification accepts season zero without invoking site functions", async () => {
  assert.deepEqual(await verify(modules), { failures: [] });
});

for (const name of ["pending", "inherited", "mounted"]) {
  test(`verification accepts ${name} without reading getters or calling camera methods`, async () => {
    assert.deepEqual(await verify({ submit, mapState: ref(name) }), { failures: [] });
  });
}

test("verification distinguishes import, export and type failures", async () => {
  const { failures } = await verify({
    submit: {
      painter: { modulePath: "data:text/javascript,export%20const", exportName: "painter" },
      worker: ref("missing"),
      season: ref("negative"),
    },
    mapState: ref("state"),
  });
  assert.deepEqual(Object.fromEntries(failures.map(({ role, kind }) => [role, kind])), {
    painter: "import", worker: "export", season: "type",
  });
});

const invalidExports: [keyof typeof submit | "mapState", string][] = [
  ["painter", "worker"],
  ["worker", "painter"],
  ["season", "fractional"],
  ["season", "text"],
  ["season", "unset"],
  ["mapState", "painter"],
  ["mapState", "arrayStore"],
  ["mapState", "numeric"],
  ["mapState", "textMap"],
  ["mapState", "list"],
  ["mapState", "writeOnly"],
  ["mapState", "incomplete"],
  ["mapState", "unsafe"],
];
for (const [role, name] of invalidExports) {
  test(`verification rejects ${name} as ${role}`, async () => {
    const input = role === "mapState"
      ? { submit, mapState: ref(name) }
      : { ...modules, submit: { ...submit, [role]: ref(name) } };
    const { failures } = await verify(input);
    assert.equal(failures.length, 1);
    assert.equal(failures[0].role, role);
    assert.equal(failures[0].kind, "type");
    assert.equal(failures[0].module_path, modulePath);
  });
}
