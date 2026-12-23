import assert from "node:assert/strict";
import test from "node:test";
import { evaluate } from "./helpers.mts";

const url = "https://api.example.test/purchase";
const product = { id: 70, amount: 3 };

test("purchase requests credentials without forcing a content type and returns challenge details", async () => {
  const purchase = evaluate("purchase", {
    fetch: async (target: string, options: RequestInit) => {
      assert.equal(target, url);
      assert.equal(options.method, "POST");
      assert.equal(options.credentials, "include");
      assert.equal(new Headers(options.headers).has("content-type"), false);
      assert.ok(typeof options.body === "string");
      assert.deepEqual(JSON.parse(options.body), { product });
      return new Response("blocked", { status: 403, headers: { "cf-mitigated": "challenge" } });
    },
  });
  assert.deepEqual(await purchase({ url, product }), {
    status: 403, body: "blocked", cfMitigated: "challenge",
  });
});

test("purchase propagates request timeouts", async () => {
  const error = new DOMException("expired", "TimeoutError");
  const purchase = evaluate("purchase", {
    AbortSignal: { timeout: () => AbortSignal.abort(error) },
    fetch: async (_: string, { signal }: RequestInit) => {
      assert.ok(signal);
      signal.throwIfAborted();
    },
  });
  await assert.rejects(purchase({ url, product }), { name: "TimeoutError" });
});
