import { createElement, useEffect, useRef, useState } from "react";
import {
  estate,
  money,
  useShop,
  type Asset,
  type Product,
  type Send,
} from "../../shared/shop/model";
import { ICONS } from "./shopIcons";
import "./shop.css";

function Icon({ name }: { name: string }) {
  return (
    <svg
      viewBox="0 0 24 24"
      fill="none"
      stroke="currentColor"
      strokeWidth="1.5"
      strokeLinecap="round"
      strokeLinejoin="round"
      aria-hidden="true"
    >
      {ICONS[name].map(([tag, attrs], i) =>
        createElement(tag, { ...attrs, key: i }),
      )}
    </svg>
  );
}

/** 등록된 사진이 없을 때 쓰는 그림. Paper Material 코드의 끝말로 고른다. */
const GLYPHS: [RegExp, string][] = [
  [/PICKAXE/, "pickaxe"],
  [/SWORD|TRIDENT|MACE/, "sword"],
  [/_AXE/, "axe"],
  [/HELMET/, "helmet"],
  [/CHESTPLATE|ELYTRA|LEGGINGS/, "chest"],
  [/BOOTS/, "boots"],
  [/SHIELD/, "shield"],
  [/DIAMOND$|EMERALD$|SHARD|CRYSTAL/, "gem"],
  [/INGOT|BLOCK|SCRAP/, "ingot"],
  [/BOOK/, "book"],
  [/PAPER|MAP/, "scroll"],
  [/APPLE|BREAD|BEEF|CARROT/, "food"],
];
function glyph(p: Product) {
  if (p.kind === "land") return "land";
  if (p.kind === "building") return "building";
  return GLYPHS.find(([rule]) => rule.test(p.mc))?.[1] || "box";
}
function Art({ p, level = 0, tag }: { p: Product; level?: number; tag?: string }) {
  return (
    <span className="nm-art">
      {p.image ? (
        <img src={p.image} alt="" loading="lazy" referrerPolicy="no-referrer" />
      ) : (
        <Icon name={glyph(p)} />
      )}
      {level > 0 && <em>+{level}</em>}
      {tag && <i>{tag}</i>}
    </span>
  );
}
const pct = (x: number) => x / 100 + "%";
const soldOut = (p: Product) => p.supply !== "unlimited" && !p.stock;

function Forge({
  a,
  p,
  assets,
  lookup,
  send,
  busy,
  currency,
}: {
  a: Asset;
  p: Product;
  assets: Asset[];
  lookup: (id: string) => Product;
  send: Send;
  busy: boolean;
  currency: string;
}) {
  const [extra, choose] = useState(""),
    [beat, next] = useState(0);
  const start = useRef(0);
  const r = p.rules[a.level],
    rhythm = p.mode === "rhythm";
  if (!r) return <p className="nm-note">최대 강화 단계입니다.</p>;
  const mine = assets.filter((x) => x.mine && x.state === "stored");
  const bonus = mine.find((x) => x.id === extra);
  const b = bonus && lookup(bonus.product);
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
  const helpers = mine.filter(
    (x) =>
      x.id !== a.id &&
      (rhythm ? ["protect"] : ["protect", "add", "multiply"]).includes(
        lookup(x.product).bonus,
      ),
  );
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
    <div className="nm-forge">
      <p className="nm-step">
        <span>+{a.level}</span>
        <span aria-hidden="true">→</span>
        <strong>+{a.level + 1}</strong>
      </p>
      {rhythm ? (
        <>
          <div
            className="nm-track"
            role="img"
            aria-label="표시가 가운데 구간에 올 때 누릅니다"
          >
            {beat > 0 && (
              <i
                key={beat}
                style={{
                  animationDelay: `-${performance.now() - start.current}ms`,
                }}
              />
            )}
          </div>
          <p className="nm-note">
            표시가 가운데에 올 때 1초마다 네 번 누르세요. 허용 오차는 ±
            {r.window}ms입니다.
          </p>
        </>
      ) : (
        <>
          <div className="nm-odds" aria-hidden="true">
            <i style={{ flexGrow: chance }} />
            <i style={{ flexGrow: 10000 - chance - broken }} />
            <i style={{ flexGrow: broken }} />
          </div>
          <ul className="nm-legend">
            <li>
              성공 <b>{pct(chance)}</b>
            </li>
            <li>
              실패 <b>{pct(10000 - chance - broken)}</b>
            </li>
            <li>
              파괴 <b>{pct(broken)}</b>
            </li>
          </ul>
        </>
      )}
      <dl>
        <dt>비용</dt>
        <dd>
          {money(r.cost)} {currency}
        </dd>
        {r.count > 0 && (
          <>
            <dt>재료</dt>
            <dd>
              {lookup(p.material)?.name || "재료"} {r.count}개
            </dd>
          </>
        )}
        <dt>실패하면</dt>
        <dd>{r.drop ? `${r.drop}단계 하락` : "단계 유지"}</dd>
        {rhythm ? (
          <>
            <dt>실패 시 파괴</dt>
            <dd>{pct(broken)}</dd>
          </>
        ) : (
          <>
            <dt>연속 실패</dt>
            <dd>
              {a.misses}회{r.pity > 0 && ` · ${r.pity}번째는 반드시 성공`}
            </dd>
          </>
        )}
      </dl>
      {helpers.length > 0 && (
        <label className="nm-field">
          보조 아이템
          <select
            disabled={!!beat}
            value={bonus?.id || ""}
            onChange={(e) => choose(e.target.value)}
          >
            <option value="">사용하지 않음</option>
            {helpers.map((x) => (
              <option key={x.id} value={x.id}>
                {lookup(x.product).name}
              </option>
            ))}
          </select>
        </label>
      )}
      <button className="nm-main" disabled={busy} onClick={hit}>
        {rhythm ? (beat ? `지금 누르기 ${beat}/4` : "시작") : "강화하기"}
      </button>
    </div>
  );
}

const TABS = ["상점", "부동산", "거래소", "보관함", "강화", "내역 · 설정"];
const TITLES = [
  "나루 마켓",
  "나루 부동산",
  "자유 거래소",
  "내 보관함",
  "강화 공방",
  "내역 · 설정",
];
const EMPTY = [
  "판매 중인 상품이 없습니다.",
  "등록된 매물이 없습니다.",
  "거래소에 올라온 물건이 없습니다.",
  "보관함이 비어 있습니다.",
  "강화할 수 있는 아이템이 없습니다.",
];
const STATES: Record<string, string> = {
  stored: "보유 중",
  listed: "판매 중",
  game: "게임에서 사용 중",
  pending: "전달 대기",
};
const ACTIONS: Record<string, string> = {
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
};

type Step = { action: string; label: string; message: string; price?: number };
export function ShopPage() {
  const { view, send: request, notice: latest, busy } = useShop();
  // 알림은 그 동작을 한 화면에서만 보인다. 탭을 옮기거나 다른 상품을 열면 지운다.
  const [quiet, hush] = useState(false);
  const notice = quiet ? "" : latest;
  const send: Send = async (action, fields) => {
    const result = await request(action, fields);
    hush(false);
    return result;
  };
  const [tab, go] = useState(0),
    [query, search] = useState(""),
    [cat, filter] = useState(""),
    [max, limit] = useState(""),
    [sort, order] = useState(""),
    [selected, pick] = useState(""),
    [ask, setAsk] = useState(""),
    [step, setStep] = useState<Step>();
  const dialog = useRef<HTMLDialogElement>(null);
  useEffect(() => {
    setAsk("");
    setStep(undefined);
    if (selected) dialog.current?.showModal();
    else dialog.current?.close();
  }, [selected]);
  if (!view)
    return (
      <main className="nm">
        <div className="nm-empty">
          <p>{notice || "상점을 여는 중…"}</p>
          {notice && (
            <button onClick={() => send("view")}>다시 불러오기</button>
          )}
        </div>
      </main>
    );
  const { products, assets, prefs, currency } = view;
  const lookup = (id: string) => products.find((p) => p.id === id)!;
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
  const cats = [...new Set(items.map((x) => x.p.category))];
  /** 돈이나 물건이 움직이는 동작은 상세 창 안에서 한 번 더 확인한다. */
  const act = (action: string, label: string, message: string, price?: number) =>
    setStep({ action, label, message, price });
  async function confirm() {
    if (!chosen || !step) return;
    const done = await send(step.action, {
      id: chosen.id,
      level: a?.level,
      price: step.price ?? chosen.price,
      version: chosen.p.version,
    });
    setStep(undefined);
    if (done) pick("");
  }
  const reset = () => {
    search("");
    filter("");
    limit("");
    order("");
  };
  const seller = (x: Product) =>
    view.sellers.find((s) => s.id === x.seller)?.name || x.seller;
  const meta = (p: Product, a?: Asset) =>
    a
      ? tab === 2
        ? a.agency || (a.mine ? "내가 올린 물건" : "중고")
        : a.agency || STATES[a.state] || a.state
      : estate(p)
        ? [p.region, p.area && p.area + "㎡"].filter(Boolean).join(" · ")
        : seller(p);
  return (
    <main className="nm">
      <header className="nm-head">
        <h1>{TITLES[tab]}</h1>
        <button
          className="nm-icon"
          disabled={busy}
          aria-label="새로고침"
          title="새로고침"
          onClick={() => send("view")}
        >
          <Icon name="refresh" />
        </button>
      </header>
      <nav className="nm-tabs" aria-label="상점 메뉴">
        {TABS.map((t, i) => (
          <button
            key={t}
            aria-current={i === tab ? "page" : undefined}
            onClick={() => {
              reset();
              hush(true);
              go(i);
              pick("");
            }}
          >
            {t}
          </button>
        ))}
      </nav>
      {!selected && <output className="nm-notice">{notice}</output>}
      {tab === 5 ? (
        <div className="nm-records">
          <section>
            <h2>게임 계정</h2>
            <div>
              <p>
                연결 코드를 받은 뒤 5분 안에 게임에서 <b>/shoplink 코드</b>를
                입력하세요.
              </p>
              <button disabled={busy} onClick={() => send("link")}>
                연결 코드 발급
              </button>
            </div>
          </section>
          <section>
            <h2>강화 소식</h2>
            <div>
              {(["publish", "listen"] as const).map((k) => (
                <label className="nm-switch" key={k}>
                  {k === "publish"
                    ? "내 성공 공개"
                    : "다른 사람의 성공 소식 받기"}
                  <input
                    type="checkbox"
                    role="switch"
                    checked={!!prefs[k]}
                    disabled={busy}
                    onChange={() =>
                      send("prefs", { ...prefs, [k]: 1 - prefs[k] })
                    }
                  />
                </label>
              ))}
              {view.news.map((s, i) => (
                <p className="nm-news" key={i}>
                  {s}
                </p>
              ))}
            </div>
          </section>
          <section>
            <h2>최근 이용 내역</h2>
            <div>
              {view.history.map((x, i) => (
                <div className="nm-entry" key={i}>
                  <b>{lookup(x.product)?.name || "설정"}</b>
                  <strong>
                    {x.amount ? `${money(x.amount)} ${currency}` : "—"}
                  </strong>
                  <small>
                    {ACTIONS[x.action] || x.action} ·{" "}
                    {new Date(x.stamp * 1000).toLocaleString("ko-KR", {
                      dateStyle: "medium",
                      timeStyle: "short",
                    })}
                  </small>
                  {x.tax > 0 && <small>세금 {money(x.tax)} 포함</small>}
                </div>
              ))}
              {!view.history.length && <p>아직 이용 내역이 없습니다.</p>}
            </div>
          </section>
        </div>
      ) : (
        <>
          <label className="nm-search">
            <Icon name="search" />
            <input
              type="search"
              aria-label="상품 검색"
              placeholder={
                tab === 1 ? "지역, 주소, 매물 이름" : "이름, 분류, 성능"
              }
              value={query}
              onChange={(e) => search(e.target.value)}
            />
          </label>
          <div className="nm-filter">
            <div className="nm-cats" role="group" aria-label="분류">
              {["", ...cats].map((c) => (
                <button
                  aria-pressed={cat === c}
                  key={c}
                  onClick={() => filter(c)}
                >
                  {c || "전체"}
                </button>
              ))}
            </div>
            <label className="nm-max">
              <input
                type="number"
                min="0"
                inputMode="numeric"
                aria-label={"최고 가격 " + currency}
                placeholder="최고 가격"
                value={max}
                onChange={(e) => limit(e.target.value)}
              />
              {currency}
            </label>
            <select
              aria-label="정렬"
              value={sort}
              onChange={(e) => order(e.target.value)}
            >
              <option value="">기본순</option>
              <option value="asc">낮은 가격순</option>
              <option value="desc">높은 가격순</option>
            </select>
          </div>
          {visible.length > 0 && (
            <p className="nm-count">
              {visible.length}개
              {tab === 3 &&
                " · 게임 아이템은 /보관함 명령이나 지정 NPC에게서 받습니다."}
            </p>
          )}
          <div className={"nm-grid" + (tab === 1 ? " wide" : "")}>
            {visible.map(({ id, p, a, price }) => {
              const out = !a && soldOut(p),
                next = a && p.rules[a.level];
              return (
                <button
                  className={"nm-card" + (out ? " out" : "")}
                  key={id}
                  onClick={() => {
                    hush(true);
                    pick(id);
                  }}
                >
                  <Art p={p} level={a?.level} tag={out ? (estate(p) ? "판매 완료" : "품절") : undefined} />
                  <span className="nm-name">{p.name}</span>
                  <strong>
                    {tab === 4 ? (
                      !next ? (
                        "최대 단계"
                      ) : p.mode === "rhythm" ? (
                        "박자 맞추기"
                      ) : (
                        `성공 ${pct(next.success)}`
                      )
                    ) : (
                      <>
                        {money(price)} <span>{currency}</span>
                      </>
                    )}
                  </strong>
                  <small>{tab === 4 ? p.category : meta(p, a)}</small>
                </button>
              );
            })}
          </div>
          {!visible.length && (
            <div className="nm-empty">
              <p>
                {items.length ? "조건에 맞는 결과가 없습니다." : EMPTY[tab]}
              </p>
              {items.length > 0 ? (
                <button onClick={reset}>조건 지우기</button>
              ) : (
                tab > 2 && <button onClick={() => go(0)}>상점 둘러보기</button>
              )}
            </div>
          )}
        </>
      )}
      <dialog
        ref={dialog}
        onClose={() => pick("")}
        onClick={(e) => e.target === dialog.current && pick("")}
        className="nm-detail"
        aria-label={p?.name}
      >
        {chosen && p && (
          <div>
            <Art p={p} level={a?.level} />
            <div className="nm-info">
              <button
                className="nm-icon"
                aria-label="닫기"
                onClick={() => pick("")}
              >
                <Icon name="close" />
              </button>
              <small>
                {[p.category, a ? "" : estate(p) ? "" : seller(p)]
                  .filter(Boolean)
                  .join(" · ")}
              </small>
              <h2>{p.name}</h2>
              {tab !== 4 && (
                <p className="nm-price">
                  {a && a.state !== "listed" && <small>상점가 </small>}
                  {money(chosen.price)} <span>{currency}</span>
                </p>
              )}
              <output className="nm-notice">{notice}</output>
              {tab === 4 && a ? (
                <Forge
                  key={a.id}
                  {...{ p, a, assets, lookup, send, busy, currency }}
                />
              ) : (
                <>
                  {p.description && <p className="nm-desc">{p.description}</p>}
                  <dl>
                    {estate(p) && (
                      <>
                        <dt>위치</dt>
                        <dd>{p.region || "미등록"}</dd>
                        <dt>면적</dt>
                        <dd>{p.area ? p.area + "㎡" : "미등록"}</dd>
                      </>
                    )}
                    {tab <= 2 && p.tax > 0 && (
                      <>
                        <dt>포함된 세금</dt>
                        <dd>
                          {money(Math.floor((chosen.price * p.tax) / 10000))}{" "}
                          {currency}
                        </dd>
                      </>
                    )}
                    {!a && !estate(p) && (
                      <>
                        <dt>재고</dt>
                        <dd>
                          {p.supply === "unlimited"
                            ? "상시 판매"
                            : p.stock
                              ? p.stock + "개"
                              : "품절"}
                        </dd>
                      </>
                    )}
                    {a && (
                      <>
                        <dt>상태</dt>
                        <dd>{a.agency || STATES[a.state] || a.state}</dd>
                      </>
                    )}
                    {p.bonus !== "none" && (
                      <>
                        <dt>강화 효과</dt>
                        <dd>
                          {p.bonus === "protect"
                            ? "파괴 대신 일반 실패"
                            : p.bonus === "multiply"
                              ? `성공률 ${pct(p.boost)} 상대 증가`
                              : `성공률 +${p.boost / 100}%p`}
                        </dd>
                      </>
                    )}
                    {p.kind === "item" && (
                      <>
                        <dt>게임에서 받기</dt>
                        <dd>
                          {p.delivery === "npc"
                            ? "지정 NPC"
                            : p.delivery === "locker"
                              ? "/보관함"
                              : "/보관함 또는 지정 NPC"}
                        </dd>
                        <dt>사망 시 매입가</dt>
                        <dd>
                          {money(p.buyback)} {currency}
                        </dd>
                      </>
                    )}
                  </dl>
                  {step ? (
                    <div className="nm-confirm" role="group" aria-label={step.label}>
                      <p>{step.message}</p>
                      <button
                        autoFocus
                        disabled={busy}
                        onClick={() => setStep(undefined)}
                      >
                        취소
                      </button>
                      <button
                        className="nm-main"
                        disabled={busy}
                        // 구매 버튼과 같은 자리라서 더블클릭의 두 번째 클릭은 무시한다.
                        onClick={(e) => e.detail < 2 && confirm()}
                      >
                        {step.label}
                      </button>
                    </div>
                  ) : !a ? (
                    <button
                      disabled={busy || soldOut(p)}
                      className="nm-main"
                      onClick={() =>
                        act(
                          "buy",
                          "구매하기",
                          `${money(p.price)} ${currency}에 구매할까요?`,
                        )
                      }
                    >
                      {!soldOut(p) ? "구매하기" : estate(p) ? "판매 완료" : "품절"}
                    </button>
                  ) : a.state === "listed" ? (
                    a.mine ? (
                      <button
                        className="nm-sub"
                        disabled={busy}
                        onClick={() =>
                          act(
                            "cancel",
                            "판매 취소",
                            "거래소에서 내리고 보관함으로 되돌릴까요?",
                          )
                        }
                      >
                        판매 취소
                      </button>
                    ) : (
                      <button
                        className="nm-main"
                        disabled={busy}
                        onClick={() =>
                          act(
                            "take",
                            "구매하기",
                            `${money(a.ask)} ${currency}에 구매할까요?`,
                          )
                        }
                      >
                        구매하기
                      </button>
                    )
                  ) : a.state !== "stored" ? null : estate(p) ? (
                    <button
                      className="nm-sub"
                      disabled={busy || !p.buyback}
                      onClick={() =>
                        act(
                          "sellEstate",
                          "정부에 매각",
                          `${money(p.buyback)} ${currency}에 정부에 매각할까요?`,
                        )
                      }
                    >
                      {p.buyback
                        ? `정부에 ${money(p.buyback)} ${currency}에 매각`
                        : "매각할 수 없는 매물"}
                    </button>
                  ) : (
                    <>
                      <form
                        className="nm-sell"
                        onSubmit={(e) => {
                          e.preventDefault();
                          act(
                            "list",
                            "거래소에 올리기",
                            `${money(Number(ask))} ${currency}에 거래소에 올릴까요?`,
                            Number(ask),
                          );
                        }}
                      >
                        <label className="nm-max">
                          <input
                            type="number"
                            min="1"
                            required
                            inputMode="numeric"
                            aria-label={"판매 가격 " + currency}
                            placeholder="판매 가격"
                            value={ask}
                            onChange={(e) => setAsk(e.target.value)}
                          />
                          {currency}
                        </label>
                        <button disabled={busy || !(Number(ask) > 0)}>
                          거래소에 올리기
                        </button>
                      </form>
                      {p.mode !== "none" && (
                        <button
                          className="nm-main"
                          onClick={() => {
                            reset();
                            go(4);
                          }}
                        >
                          강화하러 가기
                        </button>
                      )}
                    </>
                  )}
                </>
              )}
            </div>
          </div>
        )}
      </dialog>
    </main>
  );
}
