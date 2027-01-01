import { useState, useEffect, useRef } from "react";
import { api } from "../api";
export const rule = {
  success: 7000,
  breakChance: 100,
  drop: 0,
  pity: 0,
  step: 0,
  cost: 0,
  count: 0,
  window: 220,
};
export const blank = {
  id: "",
  version: "",
  name: "",
  category: "",
  mc: "PAPER",
  vanilla: false,
  description: "",
  seller: "",
  kind: "item",
  image: "",
  mode: "none",
  supply: "limited",
  stock: 1,
  restock: 1,
  interval: 1,
  price: 100,
  buyback: 0,
  target: 10,
  floor: 1,
  ceiling: 1000000000000,
  sensitivity: 0,
  tax: 0,
  bonus: "none",
  boost: 0,
  material: "",
  rules: [rule],
  announce: 1,
  area: 0,
  region: "",
  delivery: "both",
  active: true,
  deleted: false,
};
export type Product = typeof blank;
export type Asset = {
  id: string;
  level: number;
  misses: number;
  product: string;
  ask: number;
  state: string;
  mine: boolean;
  agency: string;
};
type View = {
  agencies: Record<string, string>;
  products: Product[];
  assets: Asset[];
  currency: string;
  day: number;
  sellers: { id: string; name: string; role: string }[];
  prefs: { publish: number; listen: number };
  news: string[];
  history: {
    action: string;
    product: string;
    amount: number;
    tax: number;
    stamp: number;
  }[];
};
export type Result = { message?: string; beat?: number };
export type Send = (
  action: string,
  fields?: Record<string, unknown>,
) => Promise<Result | undefined>;
const post = <T>(action: string, fields = {}) =>
  api<T>("/api/me/shop", {
    method: "POST",
    body: JSON.stringify({ ...fields, action, requestId: crypto.randomUUID() }),
  });
export function useShop() {
  const [view, set] = useState<View>(),
    [notice, msg] = useState(""),
    [busy, wait] = useState(false);
  const pending = useRef(false);
  const send: Send = async (action, fields) => {
    if (pending.current) return;
    pending.current = true;
    wait(true);
    try {
      const result =
        action === "view" ? {} : await post<Result>(action, fields);
      if (!result.beat) {
        msg(result.message || "");
        set(await post<View>("view"));
      }
      return result;
    } catch (e) {
      msg(e instanceof Error ? e.message : "요청을 처리하지 못했습니다.");
      if (action !== "view")
        await post<View>("view")
          .then(set)
          .catch(() => {});
    } finally {
      wait(false);
      pending.current = false;
    }
  };
  useEffect(() => {
    void send("view");
  }, []);
  return { view, send, notice, busy };
}
export const estate = (p: Product) => ["building", "land"].includes(p.kind);
export const money = (x: number) => x.toLocaleString("ko-KR");
