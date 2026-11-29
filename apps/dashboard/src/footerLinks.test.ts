import assert from "node:assert/strict";
import { existsSync, readFileSync, readdirSync } from "node:fs";
import test from "node:test";
import { CHARTER_PATH, DOC_SLUGS, footerBar, footerColumns } from "./footerLinks.ts";

const links = new URL("../../site/public/links/", import.meta.url);
const site = new URL("../../site/", import.meta.url);
const all = () => [...footerColumns("http://naru/", "http://naru/board").flatMap((column) => column.links), ...footerBar()];

test("every document the footer links to exists as a public document", () => {
  for (const slug of DOC_SLUGS) assert.ok(existsSync(new URL(`${slug}.txt`, links)), `${slug}.txt is missing`);
});

test("document links point at the official site's page for that document", () => {
  const docs = all().filter((link) => DOC_SLUGS.some((slug) => link.href.endsWith(`/${slug}/`)));
  assert.ok(docs.length >= DOC_SLUGS.length, "each document is linked at least once");
  assert.ok(docs.every((link) => link.href.startsWith("https://")));
});

test("the support links open a mail with a subject so the operators can sort them", () => {
  const mails = all().filter((link) => link.href.startsWith("mailto:"));
  assert.ok(mails.length >= 2);
  assert.ok(mails.every((link) => link.href.includes("subject=")));
});

test("the policy row names the privacy policy and the terms", () => {
  const labels = footerBar().map((link) => link.label);
  for (const wanted of ["Contact", "개인정보 처리방침", "이용약관", "운영규칙"]) assert.ok(labels.includes(wanted), wanted);
});

test("the app links use the addresses passed in, so they follow the console's host", () => {
  const columns = footerColumns("http://example:4311/", "http://example:4311/board");
  const hrefs = columns.flatMap((column) => column.links.map((link) => link.href));
  assert.ok(hrefs.includes("http://example:4311/"));
  assert.ok(hrefs.includes("http://example:4311/board"));
});

test("terms and policies are one column, and no footer text speaks of a 'virtual economy'", () => {
  const columns = footerColumns("http://naru/", "http://naru/board");
  assert.deepEqual(columns.map((column) => column.title), ["서비스", "지원", "약관 · 정책"]);
  const policy = columns.find((column) => column.title === "약관 · 정책")!;
  assert.deepEqual(policy.links.map((link) => link.label), ["이용약관", "개인정보 처리방침", "서비스 운영규칙", "서비스 내부규칙", "이사회 규정"]);
  const text = JSON.stringify([columns, footerBar()]);
  assert.ok(!/가상 ?경제|경제/.test(text));
});

test("the board charter is linked in the terms and policies column, and its PDF exists", () => {
  const policy = footerColumns("http://naru/", "http://naru/board").find((column) => column.title === "약관 · 정책")!;
  const charter = policy.links.find((link) => link.label === "이사회 규정");
  assert.ok(charter, "the column lists the charter");
  assert.ok(charter.href.endsWith(CHARTER_PATH));
  assert.ok(existsSync(new URL(`public/${CHARTER_PATH}`, site)), "the PDF is published with the site");
});

test("no page of the official site links to the charter: only the address opens it", () => {
  const folder = CHARTER_PATH.split("/").slice(0, 2).join("/");
  const pages = ["index.html", ...["terms", "privacy", "operations", "internal", "help", "notices", "display"].map((name) => `${name}/index.html`)];
  for (const file of pages) if (existsSync(new URL(file, site))) assert.ok(!readFileSync(new URL(file, site), "utf8").includes(folder), `${file} must not link to the charter`);
  for (const name of readdirSync(new URL("src/", site))) {
    if (/\.(ts|css|html)$/.test(name)) assert.ok(!readFileSync(new URL(`src/${name}`, site), "utf8").includes(folder), `src/${name} must not link to the charter`);
  }
  const sitemap = new URL("public/sitemap.xml", site);
  if (existsSync(sitemap)) assert.ok(!readFileSync(sitemap, "utf8").includes(folder));
});
