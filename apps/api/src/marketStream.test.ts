import assert from "node:assert/strict";
import { once } from "node:events";
import { createServer } from "node:http";
import { test, type TestContext } from "node:test";
import { WebSocket } from "ws";
import { attachMarketStream } from "./marketStream.js";

async function serve(t: TestContext) {
  const server = createServer();
  let reads = 0;
  let status = 200;
  let quotes: unknown[][] = [["Q1", "9007199254740993", "active", "KRW"], ["Q2", 200, "active", null]];
  const stop = attachMarketStream(server, {
    address: () => "test", allow: () => true, interval: 50,
    read: async () => { reads++; return { status, body: { quotes } }; },
  });
  server.listen(0, "127.0.0.1");
  await once(server, "listening");
  t.after(() => { stop(); server.close(); });
  const address = server.address();
  assert(address && typeof address !== "string");
  const host = `127.0.0.1:${address.port}`;
  const connect = (origin = `http://${host}`) => new WebSocket(`ws://${host}/api/market/stream`, { origin });
  return { connect, reads: () => reads, set: (q: unknown[][]) => { quotes = q; }, fail: () => { status = 503; } };
}

async function message(client: WebSocket) {
  const [data] = await once(client, "message", { signal: AbortSignal.timeout(2000) });
  return JSON.parse(String(data));
}

test("one shared read, changes only, heartbeat, suspended quote, removed asset and idle shutdown", async (t) => {
  const feed = await serve(t);
  assert.equal(feed.reads(), 0);
  const a = feed.connect();
  const first = await message(a);
  assert.equal(first.type, "snapshot");
  assert.equal(first.quotes[0][1], "9007199254740993");
  const b = feed.connect();
  assert.deepEqual(await message(b), first);
  assert.equal(feed.reads(), 1);
  const update = [["Q1", 100, "suspended", "KRW"]];
  feed.set(update);
  const [left, right] = await Promise.all([message(a), message(b)]);
  assert.deepEqual(left, right);
  assert.deepEqual(left, { type: "delta", sequence: first.sequence + 1, quotes: update, removed: ["Q2"] });
  assert.equal(feed.reads(), 2);
  const heartbeat = await message(a);
  assert.deepEqual(heartbeat.quotes, []);
  assert.deepEqual(heartbeat.removed, []);
  feed.fail();
  await Promise.all([once(a, "close"), once(b, "close")]);
  const count = feed.reads();
  await new Promise((resolve) => setTimeout(resolve, 110));
  assert.equal(feed.reads(), count);
});

test("reject cross-origin upgrades before reading prices", async (t) => {
  const feed = await serve(t);
  const client = feed.connect("http://elsewhere.invalid");
  const [, response] = await once(client, "unexpected-response");
  assert.equal(response.statusCode, 403);
  response.resume();
  assert.equal(feed.reads(), 0);
});
