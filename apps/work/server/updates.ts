import type { ServerResponse } from "node:http";
// No notification content goes over this stream. Clients re-fetch through the authenticated routes.
const listeners = new Map<number, Set<ServerResponse>>();
export function watch(id: number, res: ServerResponse) {
  const clients = listeners.get(id) ?? new Set<ServerResponse>();
  listeners.set(id, clients);
  clients.add(res);
  res.writeHead(200, {
    "Content-Type": "text/event-stream",
    "Cache-Control": "no-store",
    "X-Accel-Buffering": "no",
  });
  res.write(": ready\n\n");
  const heartbeat = setInterval(() => res.write(": ping\n\n"), 20000);
  const limit = setTimeout(() => res.end(), 300000);
  res.on("close", () => {
    clearInterval(heartbeat);
    clearTimeout(limit);
    clients.delete(res);
    if (!clients.size) listeners.delete(id);
  });
}
export function signal(targets: number[]) {
  for (const id of targets) for (const response of listeners.get(id) ?? []) response.write("data: refresh\n\n");
}
