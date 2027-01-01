import { useState, useEffect, useRef } from "react";
import {
  estate,
  money,
  useShop,
  type Product,
  type Asset,
  type Send,
} from "../../shared/shop/model";
import "../../shared/shop/shop.css";

function Art({ p }: { p: Product }) {
  return (
    <div className={"iz-art " + p.kind}>
      {p.image ? (
        <img
          referrerPolicy="no-referrer"
          loading="lazy"
          src={p.image}
          alt={p.name}
        />
      ) : (
        <svg
          width="80"
          height="80"
          viewBox="0 0 64 64"
          fill="none"
          stroke="currentColor"
          strokeWidth="3"
          strokeLinejoin="round"
        >
          {estate(p) ? (
            <path d="M5 32 32 9 59 32M12 27V55H52V27M26 55V36H38V55M41 10H51V24" />
          ) : (
            <path d="M6 19 32 6 58 19V45L32 58 6 45ZM6 19 32 32 58 19M32 32V58M19 13 45 26V37" />
          )}
        </svg>
      )}
    </div>
  );
}

function Forge({
  a,
  p,
  assets,
  lookup,
  send,
  busy,
}: {
  a: Asset;
  p: Product;
  assets: Asset[];
  lookup: (id: string) => Product;
  send: Send;
  busy: boolean;
}) {
  const [extra, choose] = useState(""),
    [beat, next] = useState(0);
  const start = useRef(0);
  const r = p.rules[a.level],
    rhythm = p.mode === "rhythm";
  const bonus = assets.find(
    (x) => x.mine && x.state === "stored" && x.id === extra,
  );
  const b = bonus && lookup(bonus.product);
  if (!r) return <p>최대 강화 단계입니다.</p>;
  let chance = r.success + r.step * a.misses;
  if (b?.bonus === "add") chance += b.boost;
  if (b?.bonus === "multiply")
    chance = Math.floor((chance * (10000 + b.boost)) / 10000);
  chance =
    r.pity && a.misses + 1 >= r.pity
      ? 10000
      : Math.min(chance, 10000 - r.breakChance);
  const broken =
    (chance === 10000 && !rhythm) || b?.bonus === "protect" ? 0 : r.breakChance;
  async function hit() {
    if (busy) return;
    if (!beat) start.current = performance.now();
    const result = await send(rhythm && !beat ? "start" : "enhance", {
      id: a.id,
      version: p.version,
      level: a.level,
      bonus: bonus?.id,
    });
    next(result?.beat || 0);
  }
  return (
    <div className="iz-forge">
      <h3>
        +{a.level} → +{a.level + 1} · {rhythm ? "박자 맞추기" : "모루 강화"}
      </h3>
      <p>
        비용 {money(r.cost)}{" "}
        {r.count > 0 &&
          " · " + (lookup(p.material)?.name || "재료") + " × " + r.count}{" "}
        · 실패 시 {r.drop ? r.drop + "단계 하락" : "유지"}
      </p>
      <select
        disabled={!!beat}
        value={bonus?.id || ""}
        onChange={(e) => choose(e.target.value)}
      >
        <option value="">보조 아이템 없이 시도</option>
        {assets
          .filter(
            (x) =>
              x.id !== a.id &&
              x.mine &&
              x.state === "stored" &&
              (rhythm ? ["protect"] : ["protect", "add", "multiply"]).includes(
                lookup(x.product).bonus,
              ),
          )
          .map((x) => (
            <option key={x.id} value={x.id}>
              {lookup(x.product).name}
            </option>
          ))}
      </select>
      {rhythm ? (
        <>
          <p>
            1초마다 4회 · 허용 오차 ±{r.window}ms · 실패 시 기본 파괴{" "}
            {r.breakChance / 100}% · 적용 {broken / 100}%
          </p>
          {beat > 0 && (
            <div className="iz-track">
              <i
                style={{
                  animationDelay:
                    "-" + (performance.now() - start.current) + "ms",
                }}
                key={beat}
              />
            </div>
          )}
        </>
      ) : (
        <>
          <p>
            기본 성공 {r.success / 100}% · 실패{" "}
            {(10000 - r.success - r.breakChance) / 100}% · 파괴{" "}
            {r.breakChance / 100}%
          </p>
          <strong>
            적용 성공 {chance / 100}% · 실패 {(10000 - chance - broken) / 100}%
            · 파괴 {broken / 100}%
          </strong>
          <p>
            연속 실패 {a.misses}회{" "}
            {r.pity > 0 && " · " + r.pity + "번째 확정 성공"}
          </p>
        </>
      )}
      <button className="primary" disabled={busy} onClick={hit}>
        {rhythm
          ? beat
            ? "중앙에서 누르기 " + beat + "/4"
            : "시작"
          : "모루 두드리기"}
      </button>
    </div>
  );
}

const tabs = ["상점", "부동산", "거래소", "보관함", "강화", "내역 · 설정"];
export function ShopPage() {
  const { view, send, notice, busy } = useShop();
  const [tab, go] = useState(0),
    [query, search] = useState(""),
    [cat, filter] = useState(""),
    [max, limit] = useState(""),
    [sort, order] = useState(""),
    [selected, pick] = useState("");
  const dialog = useRef<HTMLDialogElement>(null);
  useEffect(() => {
    if (selected) dialog.current?.showModal();
    else dialog.current?.close();
  }, [selected]);
  if (!view)
    return (
      <main className="iz-shop">
        <p>{notice || "상점을 여는 중…"}</p>
        <button onClick={() => send("view")}>다시 불러오기</button>
      </main>
    );
  const { products, assets, prefs, currency } = view;
  function lookup(id: string) {
    return products.find((p) => p.id === id)!;
  }
  const items: { p: Product; a?: Asset; id: string; price: number }[] =
    tab < 2
      ? products
          .filter((p) => p.active && estate(p) === (tab === 1))
          .map((p) => ({ p, id: p.id, price: p.price }))
      : assets
          .filter((a) =>
            tab === 2
              ? a.state === "listed"
              : a.mine &&
                (tab === 3 ||
                  (a.state === "stored" && lookup(a.product).mode !== "none")),
          )
          .map((a) => ({
            a,
            p: lookup(a.product),
            id: a.id,
            price: a.ask || lookup(a.product).price,
          }));
  const visible = items.filter(
    ({ p, price }) =>
      (!cat || p.category === cat) &&
      (!max || price <= Number(max)) &&
      [p.name, p.category, p.region, p.description]
        .join(" ")
        .toLowerCase()
        .includes(query.trim().toLowerCase()),
  );
  if (sort)
    visible.sort((x, y) =>
      sort === "asc" ? x.price - y.price : y.price - x.price,
    );
  const chosen = items.find((x) => x.id === selected);
  const p = chosen?.p,
    a = chosen?.a;
  async function act(action: string, title: string, price?: number) {
    if (!chosen || !window.confirm(title)) return;
    if (
      await send(action, {
        id: chosen.id,
        level: a?.level,
        price: price ?? chosen.price,
        version: chosen.p.version,
      })
    )
      pick("");
  }
  const reset = () => {
    search("");
    filter("");
    limit("");
    order("");
  };
  const state = (x: Asset) =>
    ({
      stored: "보유 중",
      listed: "판매 중",
      game: "게임 소지",
      pending: "전달 대기",
    })[x.state] || x.state;
  const seller = (x: Product) =>
    view.sellers.find((s) => s.id === x.seller)?.name || x.seller;
  return (
    <main className={"iz-shop " + (tab >= 2 && tab < 5 ? "arcade" : "")}>
      <nav>
        {tabs.map((t, i) => (
          <button
            key={t}
            aria-pressed={i === tab}
            onClick={() => {
              reset();
              go(i);
              pick("");
            }}
          >
            {t}
          </button>
        ))}
        <button disabled={busy} onClick={() => send("view")}>
          ↻ 새로고침
        </button>
      </nav>
      {!selected && <output>{notice}</output>}
      {tab === 5 ? (
        <section>
          <h2>게임 계정</h2>
          <button onClick={() => send("link")}>연결 코드 발급</button>
          <h2>강화 소식</h2>
          {(["publish", "listen"] as const).map((k) => (
            <label key={k}>
              <input
                type="checkbox"
                checked={!!prefs[k]}
                disabled={busy}
                onChange={() => send("prefs", { ...prefs, [k]: 1 - prefs[k] })}
              />
              {k === "publish" ? "내 성공 공개" : "다른 사람의 성공 소식 받기"}
            </label>
          ))}
          {view.news.map((s, i) => (
            <p key={i}>{s}</p>
          ))}
          <h2>최근 이용 내역</h2>
          {view.history.map((x, i) => (
            <p key={i}>
              {new Date(x.stamp * 1000).toLocaleString("ko-KR")} ·{" "}
              {(
                {
                  save: "상품 등록·수정",
                  delete: "삭제",
                  buy: "구매",
                  list: "판매 등록",
                  cancel: "판매 취소",
                  take: "중고 거래",
                  enhance: "강화",
                  sellEstate: "부동산 매각",
                  announce: "강화 공지",
                  prefs: "설정 변경",
                } as Record<string, string>
              )[x.action] || x.action}{" "}
              · {lookup(x.product)?.name} {money(x.amount)} {currency} (세금{" "}
              {money(x.tax)})
            </p>
          ))}
        </section>
      ) : (
        <>
          <div className="iz-search">
            <h1>
              {
                [
                  "나루 마켓",
                  "나루 부동산",
                  "자유 거래소",
                  "내 보관함",
                  "강화 공방",
                ][tab]
              }
            </h1>
            <input
              type="search"
              placeholder={
                tab === 1
                  ? "지역, 주소 또는 매물명"
                  : "이름, 분류 또는 성능 검색"
              }
              value={query}
              onChange={(e) => search(e.target.value)}
            />
            <input
              type="number"
              min="0"
              placeholder={"최고가 " + currency}
              value={max}
              onChange={(e) => limit(e.target.value)}
            />
            <select value={sort} onChange={(e) => order(e.target.value)}>
              <option value="">기본순</option>
              <option value="asc">낮은 가격순</option>
              <option value="desc">높은 가격순</option>
            </select>
          </div>
          <div className="iz-cats">
            {["", ...new Set(items.map((x) => x.p.category))].map((c) => (
              <button
                aria-pressed={cat === c}
                key={c}
                onClick={() => filter(c)}
              >
                {c || "전체"}
              </button>
            ))}
          </div>
          <p>
            {visible.length}개{" "}
            {tab === 3 && " · 게임 수령은 /보관함 또는 지정 NPC를 이용하세요."}
          </p>
          <div className="iz-grid">
            {visible.map(({ id, p, a, price }) => (
              <button className="iz-card" key={id} onClick={() => pick(id)}>
                <Art p={p} />
                <small>
                  {a
                    ? a.agency || state(a)
                    : estate(p)
                      ? p.region + " · " + p.area + "㎡"
                      : seller(p)}
                </small>
                <b>
                  {a && a.level > 0 ? "+" + a.level + " " : ""}
                  {p.name}
                </b>
                <strong>
                  {tab === 4
                    ? p.mode === "normal"
                      ? "일반 강화"
                      : "박자 맞추기"
                    : !a && !p.stock && p.supply !== "unlimited"
                      ? "품절"
                      : money(price) + " " + currency}
                </strong>
              </button>
            ))}
          </div>
          {!visible.length && (
            <section>
              <h3>
                {items.length
                  ? "조건에 맞는 결과가 없습니다."
                  : [
                      "판매 중인 상품이 없습니다.",
                      "등록된 매물이 없습니다.",
                      "등록된 중고 상품이 없습니다.",
                      "보관함이 비어 있습니다.",
                      "강화 가능한 아이템이 없습니다.",
                    ][tab]}
              </h3>
              {items.length > 0 && <button onClick={reset}>검색 초기화</button>}
            </section>
          )}
        </>
      )}
      <dialog ref={dialog} onClose={() => pick("")} className="iz-detail">
        <button onClick={() => pick("")}>닫기 ×</button>
        <output>{notice}</output>
        {chosen && p && (
          <>
            <Art p={p} />
            <small>
              {p.category} · {a ? "+" + a.level : seller(p)}
            </small>
            <h2>{p.name}</h2>
            {estate(p) && (
              <p>
                {p.region} · {p.area ? p.area + "㎡" : "면적 미등록"}
              </p>
            )}
            <p>{p.description}</p>
            {p.kind === "item" && (
              <p>
                게임 수령 ·{" "}
                {p.delivery === "npc"
                  ? "지정 NPC"
                  : p.delivery === "locker"
                    ? "/보관함"
                    : "/보관함 또는 지정 NPC"}
                <br />
                사망 시 매입가 {money(p.buyback)} {currency}
              </p>
            )}
            {p.bonus !== "none" && (
              <p>
                {p.bonus === "protect"
                  ? "파괴를 일반 실패로 전환"
                  : p.bonus === "multiply"
                    ? "성공률 상대 증가 " + p.boost / 100 + "%"
                    : "성공률 가산 " + p.boost / 100 + "%p"}
              </p>
            )}
            {a?.agency && <p>공기업 재판매 · {a.agency}</p>}
            {tab !== 4 && (
              <h3>
                {money(chosen.price)} {currency}
              </h3>
            )}
            {tab <= 2 && (
              <p>
                판매가에 포함된 세금{" "}
                {money(Math.floor((chosen.price * p.tax) / 10000))} {currency}
              </p>
            )}
            {!a ? (
              <>
                <p>
                  {p.supply === "unlimited"
                    ? "상시 판매"
                    : "재고 " + p.stock + "개"}
                </p>
                <button
                  disabled={busy || (p.supply !== "unlimited" && !p.stock)}
                  className="primary"
                  onClick={() =>
                    act(
                      "buy",
                      p.name +
                        " · " +
                        money(p.price) +
                        " " +
                        currency +
                        "에 구매할까요?",
                    )
                  }
                >
                  구매하기
                </button>
              </>
            ) : tab === 4 ? (
              <Forge key={a.id} {...{ p, a, assets, lookup, send, busy }} />
            ) : a.state === "listed" ? (
              a.mine ? (
                <button onClick={() => act("cancel", "등록을 취소할까요?")}>
                  판매 취소
                </button>
              ) : (
                <button
                  className="primary"
                  onClick={() =>
                    act(
                      "take",
                      money(a.ask) + " " + currency + "에 구매할까요?",
                    )
                  }
                >
                  중고 구매
                </button>
              )
            ) : a.state === "stored" ? (
              estate(p) ? (
                <button
                  disabled={!p.buyback}
                  onClick={() =>
                    act(
                      "sellEstate",
                      money(p.buyback) + " " + currency + "에 매각할까요?",
                    )
                  }
                >
                  정부에 매각 · {money(p.buyback)}
                </button>
              ) : (
                <>
                  <button
                    onClick={async () => {
                      const price = Number(
                        window.prompt("판매가 (" + currency + ")"),
                      );
                      if (price > 0)
                        await act(
                          "list",
                          money(price) + " " + currency + "에 등록할까요?",
                          price,
                        );
                    }}
                  >
                    거래소 등록
                  </button>
                  {p.mode !== "none" && (
                    <button
                      onClick={() => {
                        reset();
                        go(4);
                      }}
                    >
                      강화하기
                    </button>
                  )}
                </>
              )
            ) : (
              <p>{a.agency || state(a)}</p>
            )}
          </>
        )}
      </dialog>
    </main>
  );
}
