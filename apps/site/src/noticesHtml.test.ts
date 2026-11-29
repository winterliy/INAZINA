import assert from "node:assert/strict";
import test from "node:test";
import { markChanges, pairLines, renderNoticeBar, renderNotices, renderFeed, type Notice } from "./noticesHtml.ts";

const base: Notice = {
  id: 12, document: "terms", title: "서비스 이용약관", status: "open", announcedEpoch: 1795000000, effectiveEpoch: 1797600000, unfavourable: true,
  changes: [{ section: "제10조 (탈퇴)", before: ["옛 문장 <b>"], after: ["새 문장", "추가 문장"] }],
};

test("a notice shows its state, dates, the before/after comparison and links to the full document; everything is escaped", () => {
  const html = renderNotices([base]);
  assert.match(html, /시행 예정/);
  assert.match(html, /서비스 이용약관 개정 안내/);
  assert.match(html, /제10조 \(탈퇴\)/);
  assert.match(html, /신구조문대비표/);
  assert.match(html, /현행/);
  assert.match(html, /개정\(안\)/);
  assert.match(html, /새 문장/);
  assert.match(html, /href="\.\.\/terms\/"/, "the notice page sits one level down, like the documents");
  assert.doesNotMatch(html, /<b>/, "document text is never markup");
  assert.match(html, /옛 문장 &lt;b&gt;/);
  assert.match(html, /id="notice-12"/);
});

test("only an unfavourable change asks for agreement; a plain one says continued use is agreement; a cancelled one asks for nothing", () => {
  assert.match(renderNotices([base]), /동의합니다/);
  assert.match(renderNotices([{ ...base, unfavourable: false }]), /계속 이용하면 동의한 것으로 봅니다/);
  const cancelled = renderNotices([{ ...base, status: "cancelled" }]);
  assert.match(cancelled, /취소됨/);
  assert.doesNotMatch(cancelled, /동의합니다/);
  assert.match(renderNotices([{ ...base, status: "applied" }]), /시행 중/);
});

test("an empty list says so", () => {
  assert.match(renderNotices([]), /아직 공지가 없습니다/);
});

test("the home page bar names the newest open announcement and links to the list; nothing open means no bar", () => {
  const bar = renderNoticeBar([{ ...base, id: 3, status: "applied" }, base], "notices/");
  assert.match(bar, /서비스 이용약관/);
  assert.match(bar, /href="notices\/"/);
  assert.equal(renderNoticeBar([{ ...base, status: "cancelled" }], "notices/"), "");
  assert.equal(renderNoticeBar([], "notices/"), "");
});

test("the feed has one entry per notice with a link to its place on the notice page", () => {
  const xml = renderFeed([base], "https://example.github.io/INAZINA/", 1795000000);
  assert.match(xml, /<feed xmlns="http:\/\/www\.w3\.org\/2005\/Atom">/);
  assert.match(xml, /https:\/\/example\.github\.io\/INAZINA\/notices\/#notice-12/);
  assert.match(xml, /서비스 이용약관/);
  assert.equal((xml.match(/<entry>/g) ?? []).length, 1);
});

test("the old and the new lines are set side by side the way a law's comparison table does", () => {
  const rows = pairLines(["제1조(목적)", "이 약관은 운영팀이 제공한다.", "삭제될 줄 하나입니다"], ["제1조(목적)", "이 약관은 회사가 제공한다.", "완전히 새로 생긴 조문의 내용"]);
  assert.deepEqual(rows[0], ["제1조(목적)", "제1조(목적)"]);
  assert.deepEqual(rows[1], ["이 약관은 운영팀이 제공한다.", "이 약관은 회사가 제공한다."]);
  assert.ok(rows.some(([before, after]) => before === "삭제될 줄 하나입니다" && after === null), "a line without a counterpart faces nothing");
  assert.ok(rows.some(([before, after]) => before === null && after === "완전히 새로 생긴 조문의 내용"));
});

test("only the words that differ are underlined, on both sides", () => {
  const [before, after] = markChanges("이 약관은 운영팀이 제공한다.", "이 약관은 회사가 제공한다.");
  assert.equal(before, '이 약관은 <u class="chg">운영팀이</u> 제공한다.');
  assert.equal(after, '이 약관은 <u class="chg">회사가</u> 제공한다.');
  assert.equal(markChanges("같은 줄", "같은 줄")[0], "같은 줄");
});

test("a new or removed article shows <신설> or <삭제>, and every section gets an anchor in the table of contents", () => {
  const html = renderNotices([{ ...base, changes: [{ section: "제5조(신설)", before: [], after: ["제5조(신설)", "① 새 항"] }, { section: "제6조(삭제)", before: ["옛 조문 한 줄"], after: [] }] }]);
  assert.match(html, /&lt;신설&gt;/);
  assert.match(html, /&lt;삭제&gt;/);
  assert.match(html, /href="#notice-12-s1"/);
  assert.match(html, /id="notice-12-s2"/);
  assert.match(html, /class="law-toc"/);
});
