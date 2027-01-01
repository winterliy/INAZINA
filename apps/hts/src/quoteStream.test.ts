import assert from "node:assert/strict";
import { test } from "node:test";
import { nextFeed, watchQuotes, withQuotes } from "./quoteStream";

test("preserve exact prices, remove delistings and reject gaps until a fresh snapshot", () => {
  const initial = JSON.stringify({ type: "snapshot", sequence: 15, quotes: [["X", "123456789123456789", "active", "KRW"]], removed: [] });
  const feed = nextFeed(null, initial);
  const rows = [{ code: "X", price: 1000, type: "stock", status: "active", name: "Exact" }];
  const priced = withQuotes(rows, feed);
  assert.equal(priced[0].price, "123456789123456789");
  assert.equal(withQuotes(priced, feed), priced);
  const delta = JSON.stringify({ type: "delta", sequence: 16, quotes: [["X", 100, "suspended", "KRW"]], removed: [] });
  assert.throws(() => nextFeed(null, delta));
  const halt = nextFeed(feed, delta);
  assert.equal(withQuotes(rows, halt)[0].status, "suspended");
  assert.throws(() => nextFeed(halt, delta));
  assert.throws(() => nextFeed(halt, JSON.stringify({ type: "delta", sequence: 18, quotes: [], removed: [] })));
  const gone = nextFeed(halt, JSON.stringify({ type: "delta", sequence: 17, quotes: [], removed: ["X"] }));
  assert.deepEqual(withQuotes(priced, gone), []);
  assert.equal(nextFeed(gone, initial).prices.size, 1);
});

test("a stalled stream enables HTTP recovery and waits for a fresh image after reconnect", (t) => {
  const sockets: Socket[] = [];
  class Socket {
    closed = false;
    onmessage?: (event: { data: string }) => void;
    constructor(public url: URL) { sockets.push(this); }
    close() { this.closed = true; }
    emit(sequence: number) {
      this.onmessage?.({ data: JSON.stringify({ type: "snapshot", sequence, quotes: [], removed: [] }) });
    }
  }
  const document = Object.assign(new EventTarget(), { hidden: false });
  const timer = new Map<number, () => void>();
  let id = 0;
  const window = {
    WebSocket: Socket,
    setTimeout: (callback: () => void) => { timer.set(++id, callback); return id; },
    clearTimeout: (n: number) => timer.delete(n),
  };
  for (const [key, value] of Object.entries({ window, document, WebSocket: Socket, location: { href: "https://example.org/" } })) {
    const descriptor = Object.getOwnPropertyDescriptor(globalThis, key);
    Object.defineProperty(globalThis, key, { value, configurable: true });
    t.after(() => { if (descriptor) Object.defineProperty(globalThis, key, descriptor); else Reflect.deleteProperty(globalThis, key); });
  }
  const messages: (number | null)[] = [];
  const stop = watchQuotes((feed) => messages.push(feed?.sequence ?? null));
  assert.equal(sockets[0].url.href, "wss://example.org/api/market/stream");
  sockets[0].emit(11);
  timer.get(id)!(); // watchdog
  assert.equal(sockets[0].closed, true);
  assert.deepEqual(messages, [11, null]);
  timer.get(id)!(); // retry
  sockets[0].emit(12); // late message on the closed socket
  sockets[1].emit(1);
  document.hidden = true;
  document.dispatchEvent(new Event("visibilitychange"));
  assert.equal(sockets[1].closed, true);
  assert.deepEqual(messages, [11, null, 1, null]);
  document.hidden = false;
  document.dispatchEvent(new Event("visibilitychange"));
  stop();
  assert.equal(sockets[2].closed, true);
});
