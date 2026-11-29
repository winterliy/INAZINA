import { escapeHtml, paragraphClass } from "./docHtml";

/** One announced change to a document, as the server writes it to public/links/notices.json (nothing about who saved it). */
export type Notice = {
  id: number;
  document: string;
  title: string;
  status: "open" | "applied" | "cancelled" | string;
  announcedEpoch: number;
  effectiveEpoch: number;
  unfavourable: boolean;
  changes: { section: string; before: string[]; after: string[] }[];
};

const day = (epoch: number) => new Intl.DateTimeFormat("ko-KR", { dateStyle: "long", timeZone: "Asia/Seoul" }).format(epoch * 1000);
const STATE: Record<string, string> = { open: "시행 예정", applied: "시행 중", cancelled: "취소됨" };
const CONSENT = "이용자에게 불리하거나 중요한 변경입니다. Discord DM으로 보내 드린 개정안의 '동의합니다' 버튼을 눌러야 시행일 이후에도 서비스를 계속 이용할 수 있습니다.";
const PLAIN = "일반 변경입니다. 시행일 이후에도 계속 이용하면 동의한 것으로 봅니다.";
// ---- the 신구조문대비표 (old/new comparison table) of the law reader --------------------------------------------------------------
const tokens = (text: string) => text.split(/\s+/).filter(Boolean);

/** 0..1: how much two lines share (words in common). */
export function similarity(a: string, b: string): number {
  const x = tokens(a), y = tokens(b);
  if (!x.length || !y.length) return 0;
  const seen = new Set(x);
  let common = 0;
  for (const word of y) if (seen.has(word)) common++;
  return (2 * common) / (x.length + y.length);
}

/**
 * Put the old and the new lines side by side the way a comparison table of a law does: a line goes beside the line of the other side
 * it resembles most (in order), a line without a counterpart faces nothing (<삭제> on the new side, <신설> on the old side).
 */
export function pairLines(before: string[], after: string[], minimum = 0.5): [string | null, string | null][] {
  const n = before.length, m = after.length;
  const score = (i: number, j: number) => { const value = similarity(before[i], after[j]); return value >= minimum ? value : -1; };
  const best = Array.from({ length: n + 1 }, () => new Array<number>(m + 1).fill(0));
  for (let i = n - 1; i >= 0; i--) {
    for (let j = m - 1; j >= 0; j--) {
      const skip = Math.max(best[i + 1][j], best[i][j + 1]);
      const pair = score(i, j);
      best[i][j] = pair >= 0 ? Math.max(skip, pair + best[i + 1][j + 1]) : skip;
    }
  }
  const rows: [string | null, string | null][] = [];
  let i = 0, j = 0;
  while (i < n || j < m) {
    if (i < n && j < m) {
      const pair = score(i, j);
      if (pair >= 0 && Math.abs(best[i][j] - (pair + best[i + 1][j + 1])) < 1e-9) { rows.push([before[i], after[j]]); i++; j++; continue; }
    }
    if (i < n && (j >= m || Math.abs(best[i][j] - best[i + 1][j]) < 1e-9)) { rows.push([before[i], null]); i++; } else { rows.push([null, after[j]]); j++; }
  }
  return rows;
}

/** The two lines as HTML with the words that differ underlined (as the comparison tables of laws underline what changed). */
export function markChanges(oldLine: string, newLine: string): [string, string] {
  const a = tokens(oldLine), b = tokens(newLine);
  const table = Array.from({ length: a.length + 1 }, () => new Array<number>(b.length + 1).fill(0));
  for (let i = a.length - 1; i >= 0; i--) for (let j = b.length - 1; j >= 0; j--) table[i][j] = a[i] === b[j] ? table[i + 1][j + 1] + 1 : Math.max(table[i + 1][j], table[i][j + 1]);
  const oldKept = new Array<boolean>(a.length).fill(false), newKept = new Array<boolean>(b.length).fill(false);
  for (let i = 0, j = 0; i < a.length && j < b.length;) {
    if (a[i] === b[j]) { oldKept[i] = newKept[j] = true; i++; j++; } else if (table[i + 1][j] >= table[i][j + 1]) i++; else j++;
  }
  const render = (words: string[], kept: boolean[]) => {
    const out: string[] = [];
    for (let k = 0; k < words.length;) {
      if (kept[k]) { out.push(escapeHtml(words[k])); k++; continue; }
      let end = k;
      while (end < words.length && !kept[end]) end++;
      out.push(`<u class="chg">${words.slice(k, end).map(escapeHtml).join(" ")}</u>`);
      k = end;
    }
    return out.join(" ");
  };
  return [render(a, oldKept), render(b, newKept)];
}

const ARTICLE = /^제\d+(장|조)(의\d+)?(\(|\s|$)/;
const line = (text: string, markup = escapeHtml(text)) => `<p${ARTICLE.test(text) ? ' class="art"' : paragraphClass(text)}>${markup}</p>`;

function compareRows(change: Notice["changes"][number]): string {
  return pairLines(change.before, change.after).map(([before, after]) => {
    if (before !== null && after !== null) {
      const [oldHtml, newHtml] = before === after ? [escapeHtml(before), escapeHtml(after)] : markChanges(before, after);
      return `<tr><td>${line(before, oldHtml)}</td><td>${line(after, newHtml)}</td></tr>`;
    }
    if (before !== null) return `<tr><td>${line(before, `<u class="chg">${escapeHtml(before)}</u>`)}</td><td><p class="mark">&lt;삭제&gt;</p></td></tr>`;
    return `<tr><td><p class="mark">&lt;신설&gt;</p></td><td>${line(after ?? "", `<u class="chg">${escapeHtml(after ?? "")}</u>`)}</td></tr>`;
  }).join("");
}

const anchor = (notice: Notice, index: number) => `notice-${notice.id}-s${index + 1}`;

function renderNotice(notice: Notice): string {
  const state = STATE[notice.status] ?? notice.status;
  const consent = notice.status === "cancelled" ? "" : `<p class="notice-consent${notice.unfavourable ? " must" : ""}">${notice.unfavourable ? CONSENT : PLAIN}</p>`;
  const compare = notice.changes.length
    ? `<h3 class="law-compare-title">신구조문대비표</h3><div class="law-scroll"><table class="law-compare"><colgroup><col><col></colgroup><thead><tr><th scope="col">현행</th><th scope="col">개정(안)</th></tr></thead>${
      notice.changes.map((change, index) => `<tbody id="${anchor(notice, index)}"><tr class="sec"><th colspan="2" scope="colgroup">${escapeHtml(change.section)}</th></tr>${compareRows(change)}</tbody>`).join("")}</table></div>`
    : `<p class="none">문구는 바뀌지 않았고 날짜와 개정 안내만 바뀌었습니다.</p>`;
  return `<article class="notice law-doc" id="notice-${notice.id}">
<header><span class="badge ${escapeHtml(notice.status)}">${escapeHtml(state)}</span><h2>${escapeHtml(notice.title)} 개정 안내</h2>
<dl class="law-meta"><div><dt>시행</dt><dd>${day(notice.effectiveEpoch)}</dd></div><div><dt>공지</dt><dd>${day(notice.announcedEpoch)}</dd></div><div><dt>구분</dt><dd>${notice.unfavourable ? "이용자에게 불리하거나 중요한 변경" : "일반 변경"}</dd></div><div><dt>전문</dt><dd><a href="../${escapeHtml(notice.document)}/">${escapeHtml(notice.title)} 전문 보기</a></dd></div></dl></header>
${consent}
${notice.status === "cancelled" ? "<p>예고했던 개정이 취소되어 지금 적용 중인 문서가 계속 적용됩니다.</p>" : compare}
</article>`;
}

/** The left column of the law reader: every announcement and, under it, the sections it changes. */
function renderToc(notices: Notice[]): string {
  return `<nav class="law-toc" aria-label="개정 안내 목차"><p class="law-toc-title">개정 안내 목차</p><ol>${notices.map((notice) => `<li><a class="doc" href="#notice-${notice.id}"><span class="badge ${escapeHtml(notice.status)}">${escapeHtml(STATE[notice.status] ?? notice.status)}</span>${escapeHtml(notice.title)}</a>${
    notice.status !== "cancelled" && notice.changes.length ? `<ul>${notice.changes.map((change, index) => `<li><a href="#${anchor(notice, index)}">${escapeHtml(change.section)}</a></li>`).join("")}</ul>` : ""}</li>`).join("")}</ol></nav>`;
}

export function renderNotices(notices: Notice[]): string {
  if (!notices.length) return `<p class="none">아직 공지가 없습니다.</p>`;
  return `<div class="law-reader">${renderToc(notices)}<div class="law-body">${notices.map(renderNotice).join("\n")}</div></div>`;
}

/** A line on the home page while a change is announced and not yet in force (the newest one). */
export function renderNoticeBar(notices: Notice[], href: string): string {
  const open = notices.filter((notice) => notice.status === "open").sort((a, b) => b.announcedEpoch - a.announcedEpoch)[0];
  if (!open) return "";
  return `<aside class="announce-bar"><p>📢 <b>${escapeHtml(open.title)}</b> 개정 예정 — ${day(open.effectiveEpoch)} 시행</p><a href="${escapeHtml(href)}">변경 내용 보기</a></aside>`;
}

/** An Atom feed of the notices (one entry each, linking to its place on the notice page). */
export function renderFeed(notices: Notice[], site: string, updated: number): string {
  const iso = (epoch: number) => new Date(epoch * 1000).toISOString();
  const entries = notices.map((notice) => `  <entry>
    <title>${escapeHtml(notice.title)} 개정 안내 (${escapeHtml(STATE[notice.status] ?? notice.status)})</title>
    <link href="${escapeHtml(site)}notices/#notice-${notice.id}"/>
    <id>${escapeHtml(site)}notices/#notice-${notice.id}</id>
    <updated>${iso(notice.announcedEpoch)}</updated>
    <summary>시행 ${day(notice.effectiveEpoch)}${notice.unfavourable ? " · 이용자에게 불리하거나 중요한 변경" : ""}</summary>
  </entry>`).join("\n");
  return `<?xml version="1.0" encoding="UTF-8"?>\n<feed xmlns="http://www.w3.org/2005/Atom">\n  <title>INAZINA 공지</title>\n  <link href="${escapeHtml(site)}notices/"/>\n  <id>${escapeHtml(site)}notices/</id>\n  <updated>${iso(updated)}</updated>\n${entries}\n</feed>\n`;
}
