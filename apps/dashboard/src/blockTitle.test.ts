import assert from "node:assert/strict";
import test from "node:test";
import { shortTitle } from "./blockTitle.ts";

test("data that tags along with a title is dropped (dates, counts, periods)", () => {
  assert.equal(shortTitle("최근 사건 타임라인 · 2026. 11. 19. 오전 12:34:54 ~ 2026. 11. 26. 오전 12:34:54"), "최근 사건 타임라인");
  assert.equal(shortTitle("작업 히트맵 · 최근 7일 (불러온 120건 기준)"), "작업 히트맵");
  assert.equal(shortTitle("회계 마감 (2026년 11월)"), "회계 마감");
});

test("the section number is dropped and names without data are kept as they are", () => {
  assert.equal(shortTitle("01 / 오늘 확인할 일"), "오늘 확인할 일");
  assert.equal(shortTitle("종목 · 상품"), "종목 · 상품");
  assert.equal(shortTitle("DR 주주총회·의결권 관리"), "DR 주주총회·의결권 관리");
});

test("a long title is cut to 22 characters with an ellipsis", () => {
  const cut = shortTitle("대출별 공동차주·보증 지원 및 담보 회수순위 설정 안내문");
  assert.equal([...cut].length, 22);
  assert.ok(cut.endsWith("…"));
  assert.equal(shortTitle("가".repeat(22)), "가".repeat(22));
});
