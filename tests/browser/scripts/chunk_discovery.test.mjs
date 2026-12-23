import assert from "node:assert/strict";
import test from "node:test";
import { evaluate } from "./helpers.mjs";

const location = new URL("https://app.example.test/");
const root = new URL("/_app/immutable/", location);
const first = new URL("nodes/a.js", root).href;

/** @param {(url: URL) => Response | Promise<Response>} fetch */
function discover(fetch) {
  const document = {
    querySelectorAll: () => [
      { href: first },
      { href: first + "?v=2" },
      { href: "https://other.test/_app/immutable/chunks/x.js" },
      { href: new URL("chunks/nested/x.js", root).href },
    ],
  };
  return evaluate("chunk_discovery", { location, document, fetch })();
}

test("discovery filters invalid links and visits each cyclic dependency once", async () => {
  /** @type {string[]} */
  const visited = [];
  const result = await discover(async (url) => {
    const path = url.href.slice(root.href.length);
    if (visited.includes(path)) throw new Error("Repeated fetch");
    visited.push(path);
    return new Response(path === "nodes/a.js"
      ? 'import "../nodes/b.js";'
      : 'import "../nodes/a.js"; import "../chunks/lib.js";');
  });
  assert.deepEqual(visited, ["nodes/a.js", "nodes/b.js"]);
  assert.deepEqual(result.chunk_names.sort(), ["chunks/lib.js", "nodes/a.js", "nodes/b.js"]);
});

test("discovery discards partial results and preserves retry metadata", async () => {
  const result = await discover(() => new Response(null, {
    status: 429,
    headers: { "Retry-After": "60" },
  }));
  assert.deepEqual(result, { chunk_names: [], resource: first, status: 429, retry_after: "60" });
});

test("transport failures identify the unavailable node", async () => {
  const result = await discover(() => Promise.reject(new TypeError("offline")));
  assert.deepEqual(result, { chunk_names: [], resource: first });
});
