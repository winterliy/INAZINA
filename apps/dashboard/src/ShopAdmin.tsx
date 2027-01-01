import { useState } from "react";
import {
  blank,
  rule,
  estate,
  useShop,
  money,
  type Product,
} from "../../shared/shop/model";
import { confirmDialog } from "../../shared/dialogs";
import "../../shared/shop/shop.css";

export function ShopAdmin() {
  const [country, setCountry] = useState(""),
    [company, setCompany] = useState("");
  const { view, send, notice, busy } = useShop();
  const [p, set] = useState<Product>(blank),
    [query, search] = useState("");
  if (!view) return <p>{notice || "상품 불러오는 중…"}</p>;
  const field = (k: keyof Product, title: string, choices?: string[][]) => (
    <label key={k}>
      {title}
      {choices ? (
        <select
          value={String(p[k])}
          onChange={(e) => set({ ...p, [k]: e.target.value })}
        >
          <option value="" disabled={k !== "material"}>
            {k === "material" ? "없음" : "선택"}
          </option>
          {choices.map(([v, t]) => (
            <option key={v} value={v}>
              {t}
            </option>
          ))}
        </select>
      ) : (
        <input
          type={typeof p[k] === "number" ? "number" : "text"}
          value={String(p[k])}
          onChange={(e) =>
            set({
              ...p,
              [k]:
                typeof p[k] === "number"
                  ? Number(e.target.value)
                  : e.target.value,
            })
          }
        />
      )}
    </label>
  );
  const open = (x: Product) =>
    set({ ...x, rules: x.rules.length ? x.rules : [rule] });
  return (
    <section className="iz-admin">
      <aside>
        <details>
          <summary>사망 물품 재판매 설정</summary>
          <select
            value={country}
            onChange={(e) => {
              setCountry(e.target.value);
              setCompany(view.agencies[e.target.value] || "");
            }}
          >
            <option value="">정부 선택</option>
            {view.sellers
              .filter((s) => s.role === "nation")
              .map((s) => (
                <option key={s.id} value={s.id}>
                  {s.name}
                </option>
              ))}
          </select>
          <select value={company} onChange={(e) => setCompany(e.target.value)}>
            <option value="">공기업 선택</option>
            {view.sellers
              .filter((s) => s.role === "company")
              .map((s) => (
                <option key={s.id} value={s.id}>
                  {s.name}
                </option>
              ))}
          </select>
          <button
            disabled={!country || !company || busy}
            onClick={() => send("agency", { treasury: country, company })}
          >
            공기업 지정
          </button>
        </details>
        <button onClick={() => open(blank)}>＋ 상품 등록</button>
        <input
          placeholder="상품명 검색"
          value={query}
          onChange={(e) => search(e.target.value)}
        />
        {view.products
          .filter((x) => !x.deleted && x.name.includes(query))
          .map((x) => (
            <button
              key={x.id}
              aria-pressed={x.id === p.id}
              onClick={() => open(x)}
            >
              {x.name} · {x.active ? money(x.price) : "판매 중지"}
            </button>
          ))}
      </aside>
      <form
        onSubmit={async (e) => {
          e.preventDefault();
          if (await send("save", { product: p })) open(blank);
        }}
      >
        <h3>
          {p.id ? "상품 수정" : "새 상품"} · {view.currency}
        </h3>
        <div className="iz-fields">
          {field("kind", "상품 종류", [
            ["item", "아이템"],
            ["web", "웹 전용"],
            ["land", "토지"],
            ["building", "건물"],
          ])}
          {field("name", "상품명")}
          {field("category", "카테고리")}
          {field(
            "seller",
            "판매 주체",
            view.sellers
              .filter((s) => !estate(p) || s.role === "nation")
              .map((s) => [
                s.id,
                (s.role === "company" ? "기업 · " : "정부 · ") + s.name,
              ]),
          )}
          {p.kind === "item" && (
            <>
              {field("mc", "게임 아이템 코드")}
              <label>
                <input
                  type="checkbox"
                  checked={p.vanilla}
                  onChange={(e) => set({ ...p, vanilla: e.target.checked })}
                />
                같은 종류의 바닐라 아이템 매입 기준
              </label>
            </>
          )}
          {field("image", "이미지 URL (HTTPS)")}
          {field("description", "상세 설명 · 성능")}
          {field("price", "판매가")}
          {field("buyback", estate(p) ? "정부 매입가" : "사망 매입가")}
          {field("tax", "세율 (bp)")}
          {estate(p) ? (
            <>
              {field("region", "지역 · 주소")}
              {field("area", "면적 (㎡)")}
            </>
          ) : (
            <>
              {field("supply", "재고", [
                ["unlimited", "무제한"],
                ["limited", "한정"],
                ["auto", "자동 입고"],
              ])}
              {p.supply !== "unlimited" && field("stock", "현재 수량")}
              {p.supply === "auto" && (
                <>
                  {field("restock", "입고 수량")}
                  {field("interval", "주기 (게임 일)")}
                </>
              )}
              {field("floor", "최저가")}
              {field("ceiling", "최고가")}
              {field("target", "하루 목표 판매량")}
              {field("sensitivity", "하루 최대 변동폭 (bp)")}
              {p.kind === "item" &&
                field("delivery", "게임 수령", [
                  ["both", "모두"],
                  ["locker", "보관함"],
                  ["npc", "NPC"],
                ])}
              {field("bonus", "보조 효과", [
                ["none", "없음"],
                ["protect", "파괴 방지"],
                ["add", "성공률 가산"],
                ["multiply", "성공률 비례 증가"],
              ])}
              {["add", "multiply"].includes(p.bonus) &&
                field("boost", "증가량 (bp)")}
              {field("mode", "강화 방식", [
                ["none", "불가"],
                ["normal", "일반 · 모루"],
                ["rhythm", "박자 맞추기"],
              ])}
              {p.mode !== "none" && (
                <>
                  {field(
                    "material",
                    "강화 재료",
                    view.products
                      .filter((x) => !estate(x) && !x.deleted)
                      .map((x) => [x.id, x.name]),
                  )}
                  {field("announce", "공지 시작 단계")}
                </>
              )}
            </>
          )}
        </div>
        <p>
          100 bp = 1% · 매입가 0은 무상 회수입니다. 부동산은 매입가가 0이면
          매각할 수 없습니다.
        </p>
        {!estate(p) && p.mode !== "none" && (
          <>
            {p.rules.map((r, i) => (
              <fieldset key={i}>
                <legend>
                  +{i} → +{i + 1}
                </legend>
                <div className="iz-fields">
                  {(Object.keys(rule) as (keyof typeof rule)[])
                    .filter((k) =>
                      p.mode === "normal"
                        ? k !== "window"
                        : !["pity", "step", "success"].includes(k),
                    )
                    .map((k) => (
                      <label key={k}>
                        {
                          {
                            cost: "강화 비용",
                            count: "재료 수량",
                            success: "성공 (bp)",
                            breakChance:
                              p.mode === "rhythm"
                                ? "실패 시 파괴 (bp)"
                                : "파괴 (bp)",
                            pity: "확정 시도 (0 끔)",
                            step: "실패당 보정 (bp)",
                            window: "허용 오차 ±ms",
                            drop: "하락 폭 (0 유지)",
                          }[k]
                        }
                        <input
                          type="number"
                          min="0"
                          value={r[k]}
                          onChange={(e) =>
                            set({
                              ...p,
                              rules: p.rules.map((a, j) =>
                                i === j
                                  ? { ...a, [k]: Number(e.target.value) }
                                  : a,
                              ),
                            })
                          }
                        />
                      </label>
                    ))}
                </div>
              </fieldset>
            ))}
            <button
              type="button"
              onClick={() =>
                set({ ...p, rules: [...p.rules, p.rules[p.rules.length - 1]] })
              }
            >
              단계 추가
            </button>
            <button
              type="button"
              disabled={p.rules.length === 1}
              onClick={() => set({ ...p, rules: p.rules.slice(0, -1) })}
            >
              마지막 단계 삭제
            </button>
          </>
        )}
        <footer>
          <label>
            <input
              type="checkbox"
              checked={p.active}
              onChange={(e) => set({ ...p, active: e.target.checked })}
            />{" "}
            판매 중
          </label>
          <button disabled={busy || !p.seller}>저장</button>
          {p.id && (
            <button
              type="button"
              disabled={busy}
              onClick={async () => {
                if (
                  (await confirmDialog(
                    "상품을 삭제할까요? 이미 보유한 아이템은 유지됩니다.",
                  )) &&
                  (await send("delete", p))
                )
                  open(blank);
              }}
            >
              삭제
            </button>
          )}
          <span role="status">{notice}</span>
        </footer>
      </form>
    </section>
  );
}
