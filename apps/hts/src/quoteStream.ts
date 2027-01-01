import { apiUrl } from "../../shared/deployment";
import type { Instrument } from "./types";

type Price = [string | number, string, string | null];
export type Feed = { sequence: number; prices: Map<string, Price> };

export function nextFeed(previous: Feed | null, message: string): Feed {
  const { type, sequence, quotes, removed } = JSON.parse(message);
  if (!Number.isSafeInteger(sequence) || !Array.isArray(quotes) || !Array.isArray(removed) ||
      !(type === "snapshot" || (type === "delta" && previous && sequence === previous.sequence + 1))) {
    throw new Error("missing market snapshot");
  }
  if (previous && type === "delta" && !quotes.length && !removed.length) return { sequence, prices: previous.prices };
  const prices = new Map<string, Price>(type === "snapshot" ? undefined : previous?.prices);
  for (const [code, price, status, currency] of quotes) {
    if (typeof code !== "string" || !(typeof price === "string" || Number.isFinite(price)) ||
        typeof status !== "string" || !(currency === null || typeof currency === "string")) throw new Error("invalid quote");
    prices.set(code, [price, status, currency]);
  }
  for (const code of removed) prices.delete(code);
  return { sequence, prices };
}

/** Retain metadata from HTTP, including warnings. An unlisted security cannot remain orderable. */
export function withQuotes(rows: Instrument[], feed: Feed): Instrument[] {
  let changed = false;
  const result: Instrument[] = [];
  for (const item of rows) {
    const fresh = feed.prices.get(item.code);
    if (!fresh) { changed = true; continue; }
    const [price, status, currency] = fresh;
    if (item.price === price && item.status === status && (item.quote_currency ?? null) === currency) {
      result.push(item);
    } else {
      result.push({ ...item, price, status, quote_currency: currency ?? undefined });
      changed = true;
    }
  }
  return changed ? result : rows;
}

/** A new connection always starts with a full snapshot. While stale or disconnected the caller polls HTTP. */
export function watchQuotes(publish: (feed: Feed | null) => void) {
  let socket: WebSocket | null = null;
  let retry: number | undefined;
  let watchdog: number | undefined;
  let delay = 1000;
  let feed: Feed | null = null;
  function stop() {
    window.clearTimeout(retry);
    window.clearTimeout(watchdog);
    const old = socket;
    socket = null;
    old?.close();
    if (feed) publish(null);
    feed = null;
  }
  function reconnect() {
    stop();
    if (document.hidden) return;
    retry = window.setTimeout(connect, delay + Math.random() * 300);
    delay = Math.min(delay * 2, 30000);
  }
  function connect() {
    if (document.hidden || !window.WebSocket || socket) return;
    const url = new URL(apiUrl("/api/market/stream"), location.href);
    url.protocol = url.protocol === "https:" ? "wss:" : "ws:";
    try {
      const client = socket = new WebSocket(url);
      watchdog = window.setTimeout(reconnect, 4000);
      client.onmessage = (event) => {
        if (client !== socket) return;
        try { feed = nextFeed(feed, event.data); } catch { reconnect(); return; }
        window.clearTimeout(watchdog);
        watchdog = window.setTimeout(reconnect, 3500);
        delay = 1000;
        publish(feed);
      };
      client.onclose = client.onerror = () => { if (client === socket) reconnect(); };
    } catch { reconnect(); }
  }
  const visibility = () => { if (document.hidden) stop(); else connect(); };
  document.addEventListener("visibilitychange", visibility);
  connect();
  return () => { document.removeEventListener("visibilitychange", visibility); stop(); };
}
