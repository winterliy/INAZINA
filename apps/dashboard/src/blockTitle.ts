/** A title for the list: the block's own name without the data that tags along ("최근 사건 타임라인 · 2026. 11. 19. ..." or
 *  "작업 히트맵 · 최근 7일 (불러온 120건 기준)" become the first part), and never longer than 22 characters. */
export function shortTitle(raw: string): string {
  let text = raw.replace(/\s+/g, " ").replace(/^\d+\s*\/\s*/, "").trim();
  const parts = text.split(" · ");
  if (parts.length > 1) {
    const keep = [parts[0]];
    for (const part of parts.slice(1)) { if (/\d/.test(part)) break; keep.push(part); } // a part with a number is data (date, count, period)
    text = keep.join(" · ");
  }
  text = text.replace(/\s*\([^)]*\d[^)]*\)\s*$/, "").trim() || raw.trim();
  const chars = [...text];
  return chars.length > 22 ? `${chars.slice(0, 21).join("").trimEnd()}…` : text;
}
