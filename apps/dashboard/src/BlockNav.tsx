import { useCallback, useEffect, useRef, useState } from "react";
import "./blocknav.css";

/**
 * Every tab is a long run of blocks (cards, sections, wizards). This does three things for any tab, without each page knowing:
 *  - a small window "1  title" at the top left that follows the scroll (click a row: scroll there),
 *  - marks along the scroll edge at each block's place in the page; the mouse over them shows the titles (click: scroll there),
 *  - a ^ / > button on each block that folds it down to its title (the choice is kept per tab and title).
 * Blocks are found in the page's DOM (cards with a title, `.sec` sections, wizard tiles with a label), outermost only, so it follows
 * whatever a tab renders, including content that arrives late.
 */
type Item = { n: number; title: string };

const STORE = "inazina.foldedBlocks";
const BLOCKS = ".glass.card, .sec, .tile:has(> .tile-label):not(:has(.tile-value))";

const load = (): Set<string> => { try { return new Set(JSON.parse(localStorage.getItem(STORE) ?? "[]")); } catch { return new Set(); } };
const save = (folded: Set<string>) => { try { localStorage.setItem(STORE, JSON.stringify([...folded].slice(-400))); } catch { /* private mode */ } };

function titleOf(block: Element): string {
  const text = (selector: string) => block.querySelector(selector)?.textContent?.replace(/\s+/g, " ").trim() ?? "";
  const raw = block.matches(".glass.card") ? text(":scope > .card-head h2") : block.matches(".sec") ? text(":scope > .lab small") || text(":scope > .lab p") : text(":scope > .tile-label");
  return raw.replace(/^\d+\s*\/\s*/, "").slice(0, 60);
}
const keyOf = (title: string, seen: Map<string, number>) => {
  const page = location.hash.replace(/^#/, "").split("/")[0] || "home";
  const count = (seen.get(title) ?? 0) + 1;
  seen.set(title, count);
  return `${page}|${title}|${count}`;
};

/** `side` false (the account tab): no list or numbers at the edges, the fold buttons stay. */
export function BlockNav({ side = true }: { side?: boolean }) {
  const [items, setItems] = useState<Item[]>([]);
  const [active, setActive] = useState(1);
  const [marks, setMarks] = useState<number[]>([]);
  const folded = useRef<Set<string>>(load());
  const frame = useRef(0);

  const apply = (block: HTMLElement, isFolded: boolean) => {
    block.classList.toggle("blk-folded", isFolded);
    const button = block.querySelector<HTMLButtonElement>(":scope > .blk-toggle, :scope > .card-head > .blk-toggle, :scope > .lab > .blk-toggle");
    if (button) { button.setAttribute("aria-expanded", String(!isFolded)); button.title = isFolded ? "펴기" : "접기"; button.setAttribute("aria-label", `${block.dataset.title ?? "블록"} ${isFolded ? "펴기" : "접기"}`); }
  };

  const scan = useCallback(() => {
    frame.current = 0;
    const root = document.querySelector("main.content");
    if (!root) return;
    const found = [...root.querySelectorAll<HTMLElement>(BLOCKS)].filter((block) => !block.closest("[role=dialog]") && block.getClientRects().length > 0);
    const set = new Set(found);
    const outer = found.filter((block) => { for (let parent = block.parentElement; parent && parent !== root; parent = parent.parentElement) if (set.has(parent)) return false; return true; });
    const seen = new Map<string, number>();
    const list: Item[] = [];
    const kept = new Set<HTMLElement>();
    const placed: HTMLElement[] = [];
    for (const block of outer) {
      const title = titleOf(block);
      if (!title) continue;
      kept.add(block);
      const n = list.length + 1;
      list.push({ n, title });
      placed.push(block);
      if (block.dataset.blk !== String(n)) block.dataset.blk = String(n);
      block.dataset.title = title;
      block.dataset.foldKey = keyOf(title, seen);
      if (!block.querySelector(":scope > .blk-toggle, :scope > .card-head > .blk-toggle, :scope > .lab > .blk-toggle")) {
        const button = document.createElement("button");
        button.type = "button"; button.className = "blk-toggle";
        (block.querySelector(":scope > .card-head") ?? block.querySelector(":scope > .lab") ?? block).appendChild(button);
      }
      apply(block, folded.current.has(block.dataset.foldKey));
    }
    root.querySelectorAll<HTMLElement>("[data-blk]").forEach((block) => { // no longer a block (content changed): undo
      if (kept.has(block)) return;
      block.removeAttribute("data-blk"); block.removeAttribute("data-title"); block.removeAttribute("data-fold-key"); block.classList.remove("blk-folded");
      block.querySelectorAll(":scope > .blk-toggle, :scope > .card-head > .blk-toggle, :scope > .lab > .blk-toggle").forEach((button) => button.remove());
    });
    setItems((previous) => previous.length === list.length && previous.every((item, index) => item.title === list[index].title) ? previous : list);
    // where each block sits in the whole page (0..1), for the marks along the scroll edge
    const total = Math.max(document.documentElement.scrollHeight, 1);
    const next = placed.map((block) => Math.round(((block.getBoundingClientRect().top + window.scrollY) / total) * 1000) / 1000);
    setMarks((previous) => previous.length === next.length && previous.every((value, index) => value === next[index]) ? previous : next);
  }, []);

  const later = useCallback(() => { if (!frame.current) frame.current = requestAnimationFrame(scan); }, [scan]);

  useEffect(() => {
    const root = document.querySelector("main.content");
    if (!root) return;
    const watcher = new MutationObserver(later);
    watcher.observe(root, { childList: true, subtree: true, attributes: true, attributeFilter: ["class"] });
    window.addEventListener("hashchange", later);
    window.addEventListener("resize", later);
    const click = (event: MouseEvent) => {
      const button = (event.target as Element).closest?.(".blk-toggle");
      const block = button?.closest<HTMLElement>("[data-blk]");
      if (!button || !block?.dataset.foldKey) return;
      event.preventDefault();
      const key = block.dataset.foldKey;
      if (folded.current.has(key)) folded.current.delete(key); else folded.current.add(key);
      save(folded.current);
      apply(block, folded.current.has(key));
      later();
    };
    document.addEventListener("click", click);
    later();
    return () => {
      watcher.disconnect(); window.removeEventListener("hashchange", later); window.removeEventListener("resize", later); document.removeEventListener("click", click);
      // reset it too: React's StrictMode runs this effect twice, and a cancelled frame left in `frame` would stop every later scan
      if (frame.current) { cancelAnimationFrame(frame.current); frame.current = 0; }
    };
  }, [later]);

  useEffect(() => { // which block is at the top of the screen
    let pending = 0;
    const spy = () => {
      pending = 0;
      let current = 1;
      document.querySelectorAll<HTMLElement>("[data-blk]").forEach((block) => { if (block.getBoundingClientRect().top <= 140) current = Number(block.dataset.blk); });
      setActive(current);
    };
    const onScroll = () => { if (!pending) pending = requestAnimationFrame(spy); };
    window.addEventListener("scroll", onScroll, { passive: true });
    spy();
    return () => window.removeEventListener("scroll", onScroll);
  }, [items]);

  const go = (n: number) => {
    const block = document.querySelector<HTMLElement>(`[data-blk="${n}"]`);
    if (!block) return;
    if (block.dataset.foldKey && folded.current.delete(block.dataset.foldKey)) { save(folded.current); apply(block, false); }
    block.scrollIntoView({ behavior: matchMedia("(prefers-reduced-motion: reduce)").matches ? "auto" : "smooth", block: "start" });
  };
  if (!side || items.length < 2) return null;
  return <>
    <nav className="blk-toc" aria-label="이 탭의 목차">
      {items.map((item) => <button key={item.n} type="button" className="blk-row" aria-current={active === item.n ? "true" : undefined} onClick={() => go(item.n)} title={item.title}>
        <b>{item.n}</b><span>{item.title}</span></button>)}
    </nav>
    <div className="blk-scroll" aria-label="스크롤 위치별 블록">
      {items.map((item, index) => <button key={item.n} type="button" className="blk-tick" style={{ top: `${(marks[index] ?? 0) * 100}%` }} aria-current={active === item.n ? "true" : undefined}
        onClick={() => go(item.n)} aria-label={`${item.n}. ${item.title}`} />)}
      <div className="blk-pills">
        {items.map((item) => <button key={item.n} type="button" className="blk-pill" aria-current={active === item.n ? "true" : undefined} onClick={() => go(item.n)}><span>{item.n}. {item.title}</span><i aria-hidden="true" /></button>)}
      </div>
    </div>
  </>;
}
