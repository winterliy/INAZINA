import { boardUrl } from "./appShared";
import { SERVICES } from "./services/ServiceKit";

/** Words people type for a menu besides its name. */
const ALIASES: Record<string, string[]> = {
  "/transfer": ["이체"], "/bank": ["예금", "적금", "대출", "통장"], "/invest": ["옵션", "선물"],
  "/casino": ["도박", "로또", "럭키베팅"], board: ["광장"],
};
const plain = (text: string) => text.toLocaleLowerCase().replace(/[\s·]/g, "");

/** Menus the search term names, best match first; `exact` lets Enter go there ahead of an instrument. */
export function menuShortcuts(term: string) {
  const query = plain(term);
  if (!query) return [];
  const menus = [
    ...SERVICES.map((item) => ({ key: item.path as string, href: item.path as string, label: item.label as string, description: item.description as string })),
    { key: "board", href: boardUrl(), label: "게시판", description: "광장 · 공지와 커뮤니티" },
  ];
  return menus.flatMap((menu) => {
    const names = [menu.label, ...(ALIASES[menu.key] ?? [])].map(plain);
    return names.some((name) => name.includes(query)) ? [{ ...menu, exact: names.includes(query) }] : [];
  }).sort((a, b) => Number(b.exact) - Number(a.exact));
}
