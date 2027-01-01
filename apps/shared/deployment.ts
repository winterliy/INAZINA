// Pages serves one index per app. Keep the HTS subroute in the query so a reload works without server rewrites.
const env = (import.meta as ImportMeta & { env?: Record<string, string> }).env;
const base = env?.BASE_URL || "/";
export const apiOrigin = env?.VITE_INAZINA_API_ORIGIN || "";
export function apiUrl(path: string) {
  if (!apiOrigin) return path;
  if (!path.startsWith("/api/")) throw new Error("Expected an API path");
  return apiOrigin + path;
}
export function routePath() {
  if (base === "/") return location.pathname;
  return new URLSearchParams(location.search).get("route") || "/";
}
export function routeUrl(path: string, root = base) {
  if (
    root === "/" ||
    !path.startsWith("/") ||
    path.startsWith("//") ||
    path.startsWith(root)
  )
    return path;
  const url = new URL(path, location.origin);
  if (url.pathname !== "/") url.searchParams.set("route", url.pathname);
  return root + url.search + url.hash;
}
export function sibling(app: "hts" | "dashboard", path: string) {
  if (base === "/")
    return `${location.protocol}//${location.hostname}:${app === "hts" ? 4311 : 4310}${path}`;
  const parent = new URL("../", location.origin + base);
  return routeUrl(
    path,
    parent.pathname + (app === "hts" ? "naru/" : "console/"),
  );
}

// Bind the short-lived handoff to the tab that started login. The session itself stays HTTP-only.
export function loginReturn(path: string) {
  if (!apiOrigin) return path;
  const state = Array.from(crypto.getRandomValues(new Uint8Array(24)), (b) =>
    b.toString(16).padStart(2, "0"),
  ).join("");
  sessionStorage.setItem("inazina.login." + base, state);
  const target = new URL(path, location.origin);
  target.searchParams.set("pages_state", state);
  return base + target.search;
}

export async function finishLogin() {
  if (!apiOrigin || !location.hash.startsWith("#session=")) return;
  const query = new URLSearchParams(location.hash.slice(1));
  history.replaceState(null, "", location.pathname + location.search);
  const name = "inazina.login." + base;
  const state = sessionStorage.getItem(name);
  sessionStorage.removeItem(name);
  try {
    if (!state || state !== query.get("state")) throw Error();
    const response = await fetch(apiUrl("/api/pages/session"), {
      method: "POST",
      credentials: "include",
      headers: { "X-Inazina-Ticket": query.get("session") || "" },
    });
    if (
      !response.ok ||
      !(
        await fetch(apiUrl("/api/me"), {
          credentials: "include",
          cache: "no-store",
        })
      ).ok
    )
      throw Error();
  } catch {
    const url = new URL(location.href);
    url.searchParams.set("login_error", "login_expired");
    history.replaceState(null, "", url);
  }
}
