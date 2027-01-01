import assert from "node:assert/strict";
import test from "node:test";
import { readFileSync, readdirSync } from "node:fs";
import { routeUrl } from "../../shared/deployment.ts";

test("Pages links keep the app base, subroute, query and fragment in a new tab", (t) => {
  const origin = "https://winterliy.github.io";
  const base = "/INAZINA/naru/";
  Object.defineProperty(globalThis, "location", { value: { origin }, configurable: true });
  t.after(() => { Reflect.deleteProperty(globalThis, "location"); });
  for (const path of ["/", "/heatmap?exchange=SCCEX", "/board?asset=A%26B", "/portfolio#pf-1", "/shop", "/payouts/1", "/commands/송금"]) {
    const href = routeUrl(path, base);
    const url = new URL(href, origin);
    const expected = new URL(path, origin);
    assert.equal(url.pathname, base);
    assert.equal(url.searchParams.get("route") || "/", expected.pathname);
    url.searchParams.delete("route");
    assert.equal(url.search, expected.search);
    assert.equal(url.hash, expected.hash);
    assert.equal(routeUrl(href, base), href);
    assert.equal(routeUrl(path, "/"), path);
  }
});

test("Naru JSX does not link directly to the domain root", () => {
  const root = new URL("./", import.meta.url);
  for (const file of readdirSync(root, {recursive:true}).filter(f => f.endsWith(".tsx"))) {
    assert.doesNotMatch(readFileSync(new URL(file, root), "utf8"), /href\s*=\s*\{?["'`]\//, file);
  }
});
