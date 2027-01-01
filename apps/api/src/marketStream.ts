import type { IncomingMessage, Server } from "node:http";
import { WebSocket, WebSocketServer } from "ws";

type Quote = [code: string, price: string | number, status: string, currency: string | null];
type Snapshot = Map<string, Quote>;
type Options = {
  read: () => Promise<{ status: number; body: unknown }>;
  address: (request: IncomingMessage) => string;
  allow: (address: string) => boolean;
  interval?: number;
};

function readSnapshot(body: unknown): Snapshot {
  const rows = (body as { quotes?: unknown })?.quotes;
  if (!Array.isArray(rows)) throw new Error("missing quotes");
  const next: Snapshot = new Map();
  for (const row of rows) {
    if (!Array.isArray(row) || row.length !== 4 || typeof row[0] !== "string" ||
        !(typeof row[1] === "string" || Number.isFinite(row[1])) || typeof row[2] !== "string" ||
        !(row[3] === null || typeof row[3] === "string") || next.has(row[0])) throw new Error("invalid quote");
    next.set(row[0], [row[0], row[1], row[2], row[3]]);
  }
  return next;
}

// A single producer serves all visitors, including signed-in visitors. No user
// identity or order data enters the feed. An empty delta is a freshness signal.
export function attachMarketStream(server: Server, options: Options) {
  const ws = new WebSocketServer({ noServer: true, perMessageDeflate: false, maxPayload: 128 });
  const addresses = new Map<string, number>();
  const waitingForPong = new Set<WebSocket>();
  const interval = options.interval ?? 1000;
  let timer: NodeJS.Timeout | undefined;
  let previous: Snapshot | undefined;
  let initial = "";
  let sequence = 0;
  let reading = false;
  let generation = 0;
  let lastUpdate = 0;

  function send(client: WebSocket, payload: string) {
    if (client.readyState !== WebSocket.OPEN) return;
    // A slow consumer must resubscribe for a full image. Never drop a delta silently.
    if (client.bufferedAmount > 512 * 1024) return client.terminate();
    client.send(payload);
  }

  async function tick() {
    if (reading || ws.clients.size === 0) return;
    reading = true;
    const current = generation;
    try {
      const result = await options.read();
      if (current !== generation) return;
      if (result.status !== 200) throw new Error("quotes unavailable");
      const next = readSnapshot(result.body);
      const changed: Quote[] = [];
      const removed: string[] = [];
      for (const [code, quote] of next) {
        const old = previous?.get(code);
        if (!old || old[1] !== quote[1] || old[2] !== quote[2] || old[3] !== quote[3]) changed.push(quote);
      }
      if (previous) for (const code of previous.keys()) if (!next.has(code)) removed.push(code);
      sequence++;
      const payload = JSON.stringify({ type: previous ? "delta" : "snapshot", sequence, quotes: changed, removed });
      previous = next;
      initial = "";
      lastUpdate = Date.now();
      for (const client of ws.clients) {
        if (sequence % 15 === 0) {
          if (waitingForPong.has(client)) { client.terminate(); continue; }
          waitingForPong.add(client);
          client.ping();
        }
        send(client, payload);
      }
    } catch {
      if (current !== generation) return;
      previous = undefined;
      initial = "";
      for (const client of ws.clients) client.terminate();
    } finally {
      reading = false;
    }
  }

  server.on("upgrade", (request, socket, head) => {
    const address = options.address(request);
    const origin = request.headers.origin;
    const host = request.headers.host;
    if (request.url !== "/api/market/stream" || !host ||
        (origin !== `https://${host}` && origin !== `http://${host}`) ||
        !options.allow(address) || ws.clients.size >= 1024 || (addresses.get(address) ?? 0) >= 12) {
      socket.end("HTTP/1.1 403 Forbidden\r\nConnection: close\r\n\r\n");
      return;
    }
    ws.handleUpgrade(request, socket, head, (client) => {
      addresses.set(address, (addresses.get(address) ?? 0) + 1);
      client.on("error", () => client.terminate());
      client.on("message", () => client.close(1008, "read only"));
      client.on("pong", () => waitingForPong.delete(client));
      client.on("close", () => {
        waitingForPong.delete(client);
        const remaining = (addresses.get(address) ?? 1) - 1;
        if (remaining) addresses.set(address, remaining);
        else addresses.delete(address);
        if (ws.clients.size === 0) {
          clearInterval(timer);
          timer = undefined;
          generation++;
          previous = undefined;
          initial = "";
        }
      });
      if (previous && Date.now() - lastUpdate < 2 * interval) {
        initial ||= JSON.stringify({ type: "snapshot", sequence, quotes: [...previous.values()], removed: [] });
        send(client, initial);
      } else if (previous) {
        // A late subscriber must never start in the middle of a delta sequence.
        client.terminate();
        return;
      }
      if (!timer) {
        timer = setInterval(() => void tick(), interval);
        void tick();
      }
    });
  });
  return () => {
    generation++;
    clearInterval(timer);
    for (const client of ws.clients) client.terminate();
    ws.close();
  };
}
