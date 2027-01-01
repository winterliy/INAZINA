import { routeUrl } from "../../../shared/deployment";
import { useEffect, useState } from "react";
import type { FormEvent } from "react";
import { api } from "../../../shared/api";
import { formatMoneyFixed, moneyCompare, type Money } from "../../../shared/money";
import { accountBalance, depositLabel, kindRule, type Result } from "../commandKit";
import { tabListKeys } from "../tabKeys";
import { Outcome, won, type ServiceProps } from "./ServiceKit";

type Tab = "accounts" | "savings" | "loans";
type Open = { kind: "join" | "close" | "borrow" | "repay"; key: string } | null;
type WalletEvent = { entryId: number; epoch: number; currency: string; decimalPlaces: number; amount: Money; balance: Money; label: string; detail: string; counterpart: string | null; counterpartUserId: string | null };

function WalletStatement({ sourceType, sourceAccount, refreshKey }: { sourceType: "cash" | "account"; sourceAccount: string; refreshKey: number }) {
  const [open, setOpen] = useState(false);
  const [events, setEvents] = useState<WalletEvent[] | null>(null);
  const [error, setError] = useState("");
  // A finished deposit, withdrawal or repayment makes the cached statement stale.
  useEffect(() => { setEvents(null); setError(""); }, [refreshKey]);
  useEffect(() => {
    if (!open || events) return;
    let cancelled = false;
    const query = new URLSearchParams({ sourceType, sourceAccount });
    api<{ events: WalletEvent[] }>(`/api/me/wallet-history?${query}`)
      .then((result) => { if (!cancelled) setEvents(result.events); })
      .catch((cause) => { if (!cancelled) setError(cause instanceof Error ? cause.message : "거래 이력을 불러오지 못했습니다."); });
    return () => { cancelled = true; };
  }, [open, sourceType, sourceAccount, events]);
  const date = (epoch: number) => new Date(epoch * 1000).toLocaleString("ko-KR", { dateStyle: "short", timeStyle: "short" });
  return <div className="wallet-statement">
    <button type="button" className="wallet-statement-toggle" aria-expanded={open} onClick={() => setOpen((value) => !value)}>{open ? "거래 이력 닫기" : "거래 이력 보기"}</button>
    {open && <div className="wallet-statement-list">
      {error && <p className="account-error" role="alert">{error}</p>}
      {!events && !error && <p className="svc-hint">불러오는 중…</p>}
      {events?.map((event) => <div className="wallet-statement-row" key={event.entryId}>
        <time>{date(event.epoch)}</time>
        <span><b>{event.label}</b><small>{event.detail}{event.counterpart ? ` · ${event.counterpart}` : ""}{event.counterpartUserId ? ` · 사용자 ID ${event.counterpartUserId}` : ""}</small></span>
        <strong className={moneyCompare(event.amount, 0) >= 0 ? "plus" : "minus"}>
          <span className="wallet-statement-amount">{moneyCompare(event.amount, 0) > 0 ? "+" : ""}{formatMoneyFixed(event.amount, event.decimalPlaces)} <small>{event.currency}</small></span>
          <small>잔액 {formatMoneyFixed(event.balance, event.decimalPlaces)} {event.currency}</small>
        </strong>
      </div>)}
      {events && !events.length && <p className="svc-empty">이 지갑에 기록된 거래가 없습니다.</p>}
    </div>}
  </div>;
}

/** 은행: 내 통장, 예금·적금 가입, 대출 — product cards instead of command forms. */
export function BankPage({ kit, userId, cash, homeCurrency, homeDigits, creditScore }: ServiceProps) {
  const [tab, setTab] = useState<Tab>("accounts");
  const [open, setOpen] = useState<Open>(null);
  const [form, setForm] = useState<Record<string, string>>({});
  const [result, setResult] = useState<Result | null>(null);
  const [statementKey, setStatementKey] = useState(0);
  const lookups = kit.lookups;
  const accounts = lookups?.accounts ?? [];
  const loans = lookups?.loans ?? [];

  function toggle(next: Open) {
    setOpen(open && next && open.kind === next.kind && open.key === next.key ? null : next);
    setForm({});
    setResult(null);
  }
  function submit(event: FormEvent<HTMLFormElement>, name: string, values: Record<string, string>) {
    event.preventDefault();
    void kit.run(name, values).then((next) => { if (next) setResult(next); if (next?.success) { setForm({}); setStatementKey((key) => key + 1); } });
  }
  const field = (key: string, label: string, props: Record<string, unknown> = {}) => <label className="svc-field">{label}<input value={form[key] ?? ""} onChange={(event) => setForm({ ...form, [key]: event.target.value })} {...props} /></label>;

  return <div className="svc-bank">
    <div className="svc-tabs" role="tablist" aria-label="은행 메뉴" onKeyDown={tabListKeys}>
      {([["accounts", `내 통장 ${accounts.length}`], ["savings", "예금 · 적금"], ["loans", `대출${loans.length ? ` ${loans.length}` : ""}`]] as const).map(([id, label]) => <button key={id} type="button" role="tab" id={`bank-tab-${id}`} aria-controls="bank-panel" tabIndex={tab === id ? 0 : -1} aria-selected={tab === id} className={tab === id ? "active" : ""} onClick={() => { setTab(id); toggle(null); }}>{label}</button>)}
    </div>

    {tab === "accounts" && <section id="bank-panel" role="tabpanel" aria-labelledby={`bank-tab-${tab}`} className="svc-list">
      <article className="svc-row-card">
        <div><small>현금 지갑 · 기본 계정</small><b className="mono">{userId}</b></div>
        <strong>{won(cash, homeDigits)} <small>{homeCurrency}</small></strong>
        <span className="svc-wallet-kind">유저 ID 지갑</span>
        <WalletStatement sourceType="cash" sourceAccount={userId} refreshKey={statementKey} />
      </article>
      {accounts.map((account) => <article key={account.account_number} className="svc-row-card">
        <div><small>{depositLabel(account.quote_currency, homeCurrency, { ...lookups?.savingProducts?.find((item) => item.code === account.product_code), account_kind: account.account_kind ?? lookups?.savingProducts?.find((item) => item.code === account.product_code)?.account_kind })} · {account.product_code}</small><b className="mono">{account.account_number}</b></div>
        <strong>{won(accountBalance(account), 2)} <small>{account.quote_currency}</small></strong>
        {account.account_kind === "combined" && <p className="svc-hint">마이너스 사용 {won((account.overdraft_units ?? 0) / 1e6, 2)} / 한도 {won((account.overdraft_limit_units ?? 0) / 1e6, 2)} {account.quote_currency}</p>}
        <div className="svc-row-actions"><a href={routeUrl(`/transfer`)}>이체</a><button type="button" onClick={() => toggle({ kind: "close", key: account.account_number })}>해지</button></div>
        <WalletStatement sourceType="account" sourceAccount={account.account_number} refreshKey={statementKey} />
        {open?.kind === "close" && open.key === account.account_number && <form className="svc-inline" onSubmit={(event) => submit(event, "계좌해지", { account: account.account_number, password: form.password ?? "", destination: form.destination ?? "" })}>
          {field("password", "계좌 비밀번호", { type: "password", required: true, autoComplete: "off" })}
          <label className="svc-field">잔액 받을 곳<select value={form.destination ?? ""} onChange={(event) => setForm({ ...form, destination: event.target.value })}><option value="">내 지갑</option>{accounts.filter((other) => other.account_number !== account.account_number).map((other) => <option key={other.account_number} value={other.account_number}>{other.product_code} {other.account_number}</option>)}</select></label>
          <p className="svc-hint">만기 전 해지는 상품에 따라 중도해지 이율이나 수수료가 적용됩니다.</p>
          <button className="svc-submit danger" disabled={kit.busy}>해지하기</button>
          <Outcome result={result} />
        </form>}
      </article>)}
      {!accounts.length && <div className="svc-empty"><b>아직 통장이 없습니다.</b><button type="button" onClick={() => setTab("savings")}>예금 · 적금 둘러보기</button></div>}
    </section>}

    {tab === "savings" && <section id="bank-panel" role="tabpanel" aria-labelledby={`bank-tab-${tab}`} className="svc-products">
      {(lookups?.savingProducts ?? []).map((product) => <article key={product.code} className={open?.key === product.code ? "svc-product open" : "svc-product"}>
        <small>{depositLabel(product.quote_currency, homeCurrency, product)}</small>
        <h3>{product.name}</h3>
        <p className="svc-rate">연 <b>{product.interest_rate}</b>%</p>
        <ul><li>최소 예치금 {won(product.deposit_amount)} {product.quote_currency}</li>{product.maturity_days > 0 && <li>만기 {product.maturity_days}일</li>}{kindRule(product.account_kind, product.kind_terms) && <li>{kindRule(product.account_kind, product.kind_terms)}</li>}</ul>
        <button type="button" className="svc-submit" disabled={product.account_kind === "housing" || product.transaction_policy === "no_new" || product.transaction_policy === "blocked"} onClick={() => toggle({ kind: "join", key: product.code })}>{product.account_kind === "housing" ? "준비 중" : product.transaction_policy === "no_new" || product.transaction_policy === "blocked" ? "가입 불가" : open?.key === product.code ? "닫기" : "가입하기"}</button>
        {open?.kind === "join" && open.key === product.code && <form className="svc-inline" onSubmit={(event) => submit(event, "계좌개설", { product: product.code, password: form.password ?? "", deposit: form.deposit ?? "" })}>
          {field("password", "계좌 비밀번호 (4~16자)", { type: "password", required: true, minLength: 4, maxLength: 16, autoComplete: "new-password" })}
          {field("deposit", `처음 넣을 돈 (${product.quote_currency})`, { inputMode: "decimal", placeholder: `최소 ${won(product.deposit_amount)}` })}
          <button className="svc-submit" disabled={kit.busy}>가입 완료</button>
          <Outcome result={result} />
        </form>}
      </article>)}
      {!lookups?.savingProducts.length && <p className="svc-empty">가입할 수 있는 상품이 없습니다.</p>}
    </section>}

    {tab === "loans" && <div id="bank-panel" role="tabpanel" aria-labelledby={`bank-tab-${tab}`}>
      {loans.length > 0 && <section className="svc-list"><h3 className="svc-section-title">이용 중인 대출</h3>{loans.map((loan) => <article key={loan.loan_id} className="svc-row-card">
        <div><small>대출 #{loan.loan_id} · {loan.product_code}</small><b>남은 원금</b></div>
        <strong>{won(loan.outstanding_balance, 2)} <small>{loan.quote_currency}</small></strong>
        <div className="svc-row-actions"><button type="button" onClick={() => toggle({ kind: "repay", key: String(loan.loan_id) })}>상환</button><button type="button" disabled={kit.busy} onClick={() => void kit.run("대출연장", { loan: String(loan.loan_id) }).then((next) => { setOpen({ kind: "repay", key: String(loan.loan_id) }); setResult(next); })}>만기 연장</button></div>
        {open?.kind === "repay" && open.key === String(loan.loan_id) && <form className="svc-inline" onSubmit={(event) => submit(event, "대출상환", { product: loan.product_code, amount: form.amount ?? "", loan: String(loan.loan_id) })}>
          {field("amount", `상환액 (${loan.quote_currency})`, { required: true, inputMode: "decimal" })}
          <div className="svc-chips"><button type="button" onClick={() => setForm({ ...form, amount: String(loan.outstanding_balance) })}>전액 상환</button></div>
          <button className="svc-submit" disabled={kit.busy}>상환하기</button>
          <Outcome result={result} />
        </form>}
      </article>)}</section>}
      <h3 className="svc-section-title">대출 상품 <small>내 신용점수 {creditScore}점</small></h3>
      <section className="svc-products">{(lookups?.loanProducts ?? []).map((product) => {
        const eligible = creditScore >= product.min_credit_score;
        return <article key={product.code} className={open?.key === product.code ? "svc-product open" : "svc-product"}>
          <small>{eligible ? "신청 가능" : `신용 ${product.min_credit_score}점 이상`}</small>
          <h3>{product.name}</h3>
          <p className="svc-rate">연 <b>{product.interest_rate}</b>%</p>
          {product.aprDisplay && product.estimatedApr != null && <p className="svc-hint">예상 APR 연 {product.estimatedApr}% (수수료 포함, 광고금리 기준). 실제 APR은 계약 때 정해집니다.</p>}
          <ul><li>한도 {won(product.loan_limit)} {homeCurrency}</li><li>만기 {product.maturity_days}일</li></ul>
          <button type="button" className="svc-submit" disabled={!eligible} onClick={() => toggle({ kind: "borrow", key: product.code })}>{open?.key === product.code ? "닫기" : "대출 신청"}</button>
          {open?.kind === "borrow" && open.key === product.code && <form className="svc-inline" onSubmit={(event) => submit(event, "대출신청", { product: product.code, amount: form.amount ?? "" })}>
            {field("amount", "빌릴 금액", { required: true, inputMode: "decimal", placeholder: `최대 ${won(product.loan_limit)}` })}
            <p className="svc-hint">소득 대비 상환 부담(DTI·DSR)을 함께 심사합니다.</p>
            <button className="svc-submit" disabled={kit.busy}>신청하기</button>
            <Outcome result={result} />
          </form>}
        </article>;
      })}</section>
    </div>}
  </div>;
}
