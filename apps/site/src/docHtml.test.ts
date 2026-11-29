import assert from "node:assert/strict";
import test from "node:test";
import { paragraphClass, renderDocumentHtml } from "./docHtml.ts";

test("항, 호 and 목 lines get a class so a statute-style text can be indented", () => {
  assert.equal(paragraphClass("① 이 규정은 시행한다."), ' class="hang"');
  assert.equal(paragraphClass("1. 이사회란 ..."), ' class="ho"');
  assert.equal(paragraphClass("가. 첫째 목"), ' class="mok"');
  assert.equal(paragraphClass("보통의 문단입니다."), "");
  assert.equal(paragraphClass("2026. 11. 28. 개정"), "");
});

test("chapters are h2, articles are h3, and the numbered lines keep their order", () => {
  const html = renderDocumentHtml("# 제목\n시행일: 2026년 12월 28일\n\n## 제1장 총칙\n### 제1조(목적)\n① 가나다\n1. 첫째\n가. 세부\n");
  assert.ok(html.includes("<h2>제1장 총칙</h2>"));
  assert.ok(html.includes("<h3>제1조(목적)</h3>"));
  assert.ok(html.indexOf('class="hang"') < html.indexOf('class="ho"') && html.indexOf('class="ho"') < html.indexOf('class="mok"'));
  assert.ok(!html.includes("<h1>"));
});

test("the text is escaped", () => {
  assert.ok(renderDocumentHtml("① <b>x</b> & y").includes("&lt;b&gt;x&lt;/b&gt; &amp; y"));
});
