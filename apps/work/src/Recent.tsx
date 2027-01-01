import { useEffect, useState } from "react";
type Visit = { path: string; label: string };
export function remember(path: string, label: string) {
  window.dispatchEvent(new CustomEvent("workspace-open", { detail: { path, label } }));
}
export function Recent({ uid, home }: { uid: number; home: boolean }) {
  const key = "workspace-recent-" + uid;
  const [items, set] = useState<Visit[]>(() => JSON.parse(sessionStorage.getItem(key) ?? "[]"));
  useEffect(() => {
    const save = (event: Event) => {
      const next = (event as CustomEvent<Visit>).detail;
      set((list) => [next, ...list.filter((x) => x.path !== next.path)].slice(0, 6));
    };
    window.addEventListener("workspace-open", save);
    return () => window.removeEventListener("workspace-open", save);
  }, []);
  useEffect(() => {
    sessionStorage.setItem(key, JSON.stringify(items));
  }, [items, key]);
  if (!home || !items.length) return null;
  return (
    <div className="card">
      <h3>
        최근 열어본 항목
        <button className="ghost" onClick={() => set([])}>
          목록 지우기
        </button>
      </h3>
      {items.map((v) => (
        <a key={v.path} className="result" href={"#" + v.path}>
          {v.label}
        </a>
      ))}
    </div>
  );
}
