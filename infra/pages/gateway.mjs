import { createServer, request } from "node:http";
import { randomBytes } from "node:crypto";

const domain = process.env.INAZINA_FUNNEL_HOST;
if (!/^[a-z0-9-]+\.[a-z0-9-]+\.ts\.net$/.test(domain ?? ""))
  throw Error("Set INAZINA_FUNNEL_HOST");
const pages = "https://winterliy.github.io";
const tickets = new Map();
const login = "/api/auth/oidc/login";
const callback = "/api/auth/oidc/callback";
const session = "inazina_session";
const headersFor = (req, host) => {
  const headers = {
    host,
    "x-forwarded-proto": "https",
    "x-forwarded-host": host,
  };
  for (const name of [
    "content-type",
    "content-length",
    "accept",
    "accept-language",
    "user-agent",
    "origin",
    "referer",
    "cookie",
  ]) {
    if (req.headers[name]) headers[name] = req.headers[name];
  }
  const addr = req.headers["x-forwarded-for"]?.split(",").pop()?.trim();
  if (addr) headers["x-forwarded-for"] = addr;
  return headers;
};
function listen(port, host, app) {
  const root = pages + "/INAZINA/" + app + "/";
  const cookie = "__Host-inazina_" + app;
  const partition = (line) =>
    line
      .replace(/^inazina_session=/, cookie + "=")
      .replace("SameSite=Lax", "SameSite=None; Partitioned");
  const server = createServer((req, res) => {
    const end = (status) => {
      res.writeHead(status, { "cache-control": "no-store" });
      res.end();
    };
    if (!req.url.startsWith("/") || req.url.startsWith("//")) return end(400);
    const path = req.url.split("?")[0];
    const headers = headersFor(req, host);
    const workspace = path.startsWith("/api/work/");
    if (
      workspace &&
      (app !== "console" || process.env.WORK_PAGES_ORIGIN !== pages)
    )
      return end(404);
    if (app) {
      if (path === "/") {
        res.writeHead(302, { location: root });
        return res.end();
      }
      if (
        !path.startsWith("/api/") ||
        path.startsWith("/api/internal") ||
        /%(?![89a-f][0-9a-f])|\\|\.\./i.test(path)
      )
        return end(404);
      if (path !== login && path !== callback) {
        if (req.headers.origin !== pages) return end(403);
        res.setHeader("access-control-allow-origin", pages);
        res.setHeader("access-control-allow-credentials", "true");
        res.setHeader("vary", "Origin");
        if (req.method === "OPTIONS") {
          res.setHeader(
            "access-control-allow-headers",
            workspace
              ? "Content-Type, X-Work-Request"
              : "Content-Type, X-Inazina-Ticket",
          );
          res.setHeader(
            "access-control-allow-methods",
            "GET, POST, PUT, PATCH, DELETE",
          );
          return end(204);
        }
        if (path === "/api/pages/session") {
          const key = req.headers["x-inazina-ticket"];
          const item = tickets.get(key);
          if (
            req.method !== "POST" ||
            item?.app !== app ||
            item.until < Date.now()
          )
            return end(401);
          tickets.delete(key);
          res.setHeader("set-cookie", partition(item.line));
          return end(204);
        }
        if (workspace) {
          res.setHeader("access-control-expose-headers", "Content-Disposition");
          if (req.headers["x-work-request"] === "1")
            headers["x-work-request"] = "1";
        }
        // Never forward a console session to Workspace, or a Workspace session to the game.
        const browserCookie = workspace ? "__Host-inazina_workspace" : cookie;
        const value = headers.cookie
          ?.split("; ")
          .find((x) => x.startsWith(browserCookie + "="));
        headers.cookie = value
          ? (workspace ? "work_session" : session) +
            value.slice(browserCookie.length)
          : "";
      } else if (req.method !== "GET") return end(405);
    } else if (!path.startsWith("/oidc/") && path !== "/oidc") return end(404);
    const upstream = request(
      {
        host: "127.0.0.1",
        port: workspace ? 4317 : 4312,
        path: req.url,
        method: req.method,
        headers,
      },
      (upstreamRes) => {
        const out = { ...upstreamRes.headers };
        if (workspace && out["set-cookie"]) {
          out["set-cookie"] = out["set-cookie"]
            .filter((line) => line.startsWith("work_session="))
            .map((line) =>
              line
                .replace(/^work_session=/, "__Host-inazina_workspace=")
                .replace("SameSite=Strict", "SameSite=None; Partitioned"),
            );
        } else if (app && out["set-cookie"]) {
          const cookies = out["set-cookie"];
          const line = cookies.find((x) => x.startsWith(session + "="));
          if (path === callback && line) {
            const target = new URL(out.location, pages);
            const state = target.searchParams.get("pages_state");
            if (
              target.origin !== pages ||
              target.pathname !== new URL(root).pathname ||
              !/^[a-f0-9]{48}$/.test(state || "")
            )
              return end(403);
            const key = randomBytes(32).toString("hex");
            tickets.set(key, { app, line, until: Date.now() + 60000 });
            setTimeout(() => tickets.delete(key), 60000).unref();
            target.searchParams.delete("pages_state");
            target.hash = "session=" + key + "&state=" + state;
            out.location = target.href;
            out["set-cookie"] = cookies.filter((x) => x !== line);
            out["referrer-policy"] = "no-referrer";
          } else {
            if (out.location?.startsWith("/?login_error="))
              out.location = root + out.location.slice(1);
            out["set-cookie"] = cookies.map((x) =>
              x.startsWith(session + "=") ? partition(x) : x,
            );
          }
        }
        res.writeHead(upstreamRes.statusCode, out);
        upstreamRes.pipe(res);
      },
    );
    upstream.on("error", () => (res.headersSent ? res.destroy() : end(502)));
    res.once("close", () => upstream.destroy());
    req.pipe(upstream);
  });
  server.on("upgrade", (req, socket, head) => {
    if (
      app !== "naru" ||
      req.headers.origin !== pages ||
      req.url !== "/api/market/stream"
    )
      return socket.destroy();
    const headers = headersFor(req, host);
    delete headers.cookie;
    Object.assign(headers, {
      origin: "https://" + host,
      connection: "Upgrade",
      upgrade: "websocket",
    });
    for (const name of ["sec-websocket-key", "sec-websocket-version"])
      if (req.headers[name]) headers[name] = req.headers[name];
    const ws = request({
      host: "127.0.0.1",
      port: 4312,
      path: req.url,
      headers,
    });
    ws.on("upgrade", (response, peer, extra) => {
      socket.write(
        "HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\nSec-WebSocket-Accept: " +
          response.headers["sec-websocket-accept"] +
          "\r\n\r\n",
      );
      if (head.length) peer.write(head);
      if (extra.length) socket.write(extra);
      socket.on("error", () => peer.destroy());
      peer.on("error", () => socket.destroy());
      peer.pipe(socket).pipe(peer);
    });
    ws.on("response", (r) => {
      r.resume();
      socket.destroy();
    });
    ws.on("error", () => socket.destroy());
    ws.end();
  });
  server.listen(port, "127.0.0.1");
}
listen(14312, domain, null);
listen(14311, domain + ":8443", "naru");
listen(14310, domain + ":10000", "console");
