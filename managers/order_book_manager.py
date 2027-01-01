"""A small, price/time-priority limit order book backed by SQLite."""
from functions.amount_limits import MAX_NATIVE
from functions.exact_money import ExactDecimal
from functions.money import base_currency_code

import time
from database.user_db import ACTIVE_OR_TREASURY
from functions.money import (parse_currency_money, currency_precision,
                             to_minor_units, from_minor_units)
from managers.market_session_manager import MarketSessionManager
from managers.price_guard import STOCK_HALT_PRICE
from managers.stock_halt import halt_stock
from managers.rate_manager import RateManager


class OrderBookManager:
    MAX_LIMIT_PRICE = MAX_NATIVE
    MAX_QUANTITY = 2**53 - 1

    def __init__(self, db, user_manager):
        self.db = db
        self.user_manager = user_manager
        self.option_manager = None
        self.futures_manager = None

    # A wrap account's lots are sold only by orders for that account; ordinary
    # orders never touch them. Parameters: (wrap account, wrap account).
    LOT_SCOPE = ("(CASE WHEN ? IS NOT NULL THEN account_number = ? ELSE "
                 "(account_number IS NULL OR account_number NOT IN "
                 "(SELECT account_number FROM accounts.accounts WHERE managed_by IS NOT NULL)) END)")

    def place_limit_order(self, user_id, asset_code, side, quantity, limit_price, *, funding_account=None):
        """``funding_account``: a wrap account the manager trades (its cash and holdings only)."""
        success, message = self._place_limit_order(user_id, asset_code, side, quantity, limit_price,
                                                   funding_account=funding_account)
        if success:
            from managers.trading_warning_manager import TradingWarnings
            message += TradingWarnings(self.db).notice(str(asset_code).strip())
        return success, message

    def _place_limit_order(self, user_id, asset_code, side, quantity, limit_price, *, funding_account=None):
        user_id = str(user_id)
        asset_code = str(asset_code).strip()
        side = str(side).casefold()
        from managers.fund_manager import FundManager
        try:
            with self.db.readonly() as conn:
                FundManager.validate_order(conn, user_id, asset_code, side)
        except ValueError as exc:
            return False, f'❌ {exc}'
        flagged = self.db.assets.execute_one('SELECT Fractal FROM market_assets WHERE code=? UNION ALL SELECT Fractal FROM company WHERE company_code=? UNION ALL SELECT Fractal FROM investment WHERE product_code=?', (asset_code,)*3)
        if flagged and flagged[0] == 1 and funding_account is None:
            from managers.fractional_trading_manager import FractionalTradingManager
            return FractionalTradingManager(self).order(user_id, asset_code, side, quantity, limit_price)
        from functions.quantities import parse_quantity
        try:
            quantity = parse_quantity(quantity, maximum=self.MAX_QUANTITY)
        except ValueError as exc:
            return False, f'❌ {exc}'
        product = self.db.products.execute_one('SELECT product_type,face_value FROM investment WHERE product_code=?',(asset_code,))
        if product and product['product_type']=='els':
            with self.db.atomic(("system",)) as conn:
                error = MarketSessionManager(self.db).trading_error(conn=conn, asset_code=asset_code)
            if error:
                return False, error
            if side!='buy':return False,'❌ ELS는 모집 중 액면 청약만 가능합니다. 중도 매도·환매는 지원하지 않습니다.'
            if isinstance(limit_price,bool) or not isinstance(limit_price,int) or not 1 <= limit_price <= self.MAX_LIMIT_PRICE:
                return False,'❌ 지정가는 1 이상의 정수여야 합니다.'
            if limit_price < product['face_value']:return False,'❌ ELS 청약 지정가는 액면가 이상이어야 합니다.'
            from managers.els_manager import ELSManager
            return ELSManager(self.db,self.user_manager).subscribe(user_id,asset_code,quantity)
        if self.futures_manager and self.futures_manager.is_future(asset_code):
            # Futures settle in the base currency from an account in it, whatever the citizen's nationality.
            if funding_account is not None:
                return False, "❌ 랩어카운트로는 선물·옵션을 거래할 수 없습니다."
            return self.futures_manager.place_limit_order(user_id, asset_code, side, quantity, limit_price)
        foreign = self.db.assets.execute_one("SELECT quote_currency FROM market_assets WHERE code=? UNION ALL SELECT quote_currency FROM company WHERE company_code=? UNION ALL SELECT quote_currency FROM investment WHERE product_code=? UNION ALL SELECT quote_currency FROM treasury_bond_products WHERE product_code=?",(asset_code,asset_code,asset_code,asset_code))
        home = None
        if foreign:
            try:
                from managers.currency_manager import CurrencyManager
                with self.db.readonly() as conn:
                    home = CurrencyManager.home(conn,user_id)
            except ValueError:
                pass
        # Instruments in the user's own currency settle from cash/home accounts; others via FX accounts.
        # Treasury bonds stay on this path in any currency: they are paid from an account in the bond's own currency.
        is_treasury_bond = bool(self.db.products.execute_one(
            "SELECT 1 FROM treasury_bond_products WHERE product_code=?", (asset_code,)))
        if foreign and not is_treasury_bond and (foreign['quote_currency'] or base_currency_code(conn)) != home:
            if funding_account is not None:
                return False, "❌ 랩어카운트는 계좌 통화로 결제하는 종목만 운용할 수 있습니다."
            from managers.foreign_securities_manager import ForeignSecuritiesManager
            return ForeignSecuritiesManager(self).order(user_id,asset_code,side,quantity,limit_price)
        if funding_account is not None and (
                (self.futures_manager and self.futures_manager.is_future(asset_code))
                or (self.option_manager and self.option_manager.is_option(asset_code))):
            return False, "❌ 랩어카운트로는 선물·옵션을 거래할 수 없습니다."
        if self.futures_manager and self.futures_manager.is_future(asset_code):
            return self.futures_manager.place_limit_order(user_id, asset_code, side, quantity, limit_price)
        if self.option_manager and self.option_manager.is_option(asset_code):
            return self.option_manager.place_limit_order(
                user_id, asset_code, side, quantity, limit_price
            )
        try:
            with self.db.readonly() as conn:
                order_asset, _ = self.user_manager._asset_row(conn, asset_code)
                if not order_asset:
                    return False, "❌ 존재하지 않는 자산 코드입니다."
                currency = str(order_asset.get("quote_currency") or base_currency_code(conn))
                limit_price = parse_currency_money(conn, limit_price, currency, minimum=0)
                if limit_price <= 0 or limit_price > self.MAX_LIMIT_PRICE:
                    return False, "❌ 지정가는 0보다 크고 허용 한도 이하여야 합니다."
        except ValueError as exc:
            return False, f"❌ {exc}"

        interest_error = self.user_manager._settle_user_interest(user_id)
        if interest_error:
            return False, interest_error
        try:
            # Matured lots are paid before calculating how many units can be offered.
            self.user_manager.bond_manager.redeem_matured(user_id=user_id)
        except Exception as exc:
            return False, f"❌ 만기 국채 정산을 완료하지 못해 주문을 진행하지 않았습니다: {exc}"

        now = int(time.time())
        try:
            with self.db.atomic(("users", "accounts", "assets", "product", "company", "tax")) as conn:
                FundManager.validate_order(conn, user_id, asset_code, side)
                exchange_id = MarketSessionManager.exchange_for_asset(conn, asset_code)
                state = MarketSessionManager.process_conn(conn, now, exchange_id) if exchange_id else {'status': 'open'}
                deferred = state['status'] != 'open'
                asset, source = self.user_manager._asset_row(conn, asset_code)
                if not asset:
                    return False, "❌ 존재하지 않는 자산 코드입니다."
                if asset["type"] in {"mutual_fund", "index_fund"}:
                    return False, "❌ 일반·인덱스 펀드는 `/매수`·`/매도`에서 지정가 없이 NAV 기준으로 거래합니다."
                if side == "buy" and asset["status"] != "active":
                    return False, "❌ 매수 주문은 현재 거래 중인 자산만 가능합니다."
                if side == "sell" and asset["status"] not in {"active", "matured"}:
                    return False, "❌ 현재 매도 주문이 불가능한 자산입니다."
                if ExactDecimal(asset["price"] or 0) <= 0:
                    return False, "❌ 자산 가격이 올바르지 않습니다."
                # This path settles in the user's own currency, which is the instrument's.
                currency = str(asset.get("quote_currency") or base_currency_code(conn))
                places = currency_precision(conn, currency)
                limit_price_minor_units = to_minor_units(limit_price, places)
                limit_price = from_minor_units(limit_price_minor_units, places)

                wrap_account = funding_account
                funding_account = None
                reserved_cash = 0
                reserved_cash_minor_units = 0
                wallet_watermark = None
                if side == "buy":
                    # A finite-supply instrument must not let one buyer reserve more
                    # units than they could ever own. Include this buyer's existing
                    # position and resting bids so repeated orders cannot bypass the
                    # per-holder cap. Primary issuance is separately capped at fill.
                    supply = asset.get("supply")
                    if source != "treasury_bond" and supply is not None:
                        try:
                            total_supply = max(0, int(supply))
                        except (TypeError, ValueError, OverflowError):
                            return False, "❌ 자산의 총 발행 수량 설정이 올바르지 않습니다."
                        owned_row = conn.execute(
                            "SELECT COALESCE(SUM(quantity), 0) AS quantity "
                            "FROM assets.user_assets WHERE user_id = ? AND asset_code = ?",
                            (user_id, asset_code),
                        ).fetchone()
                        collateral_row = conn.execute(
                            "SELECT COALESCE(SUM(quantity), 0) AS quantity "
                            "FROM assets.option_collateral_lots WHERE writer_id = ? "
                            "AND underlying_code = ?",
                            (user_id, asset_code),
                        ).fetchone()
                        reserved_row = conn.execute(
                            "SELECT COALESCE(SUM(remaining_quantity), 0) AS quantity "
                            "FROM assets.market_orders WHERE order_kind = 'asset' "
                            "AND user_id = ? AND asset_code = ? "
                            "AND side = 'buy' AND status IN ('scheduled', 'open', 'partial')",
                            (user_id, asset_code),
                        ).fetchone()
                        owned_quantity = int(owned_row["quantity"] or 0) + int(collateral_row["quantity"] or 0)
                        reserved_quantity = int(reserved_row["quantity"] or 0)
                        additional_capacity = max(
                            0, total_supply - owned_quantity - reserved_quantity
                        )
                        if quantity > additional_capacity:
                            return False, (
                                f"❌ 총 발행량 한도({total_supply:,}개)를 초과하는 매수 주문입니다. "
                                f"현재 보유 {owned_quantity:,}개, 미체결 매수 "
                                f"{reserved_quantity:,}개, 추가 주문 가능 "
                                f"{additional_capacity:,}개입니다."
                            )
                    reserved_cash_minor_units = limit_price_minor_units * quantity
                    reserved_cash = from_minor_units(reserved_cash_minor_units, places)
                    if wrap_account is not None:
                        row = conn.execute("SELECT balance FROM accounts.accounts WHERE account_number=? AND user_id=?",
                                           (wrap_account, user_id)).fetchone()
                        funds = (int(row["balance"] or 0), wrap_account) if row else None
                    else:
                        funds = self.user_manager._choose_funds(conn, user_id, currency=currency)
                    if not funds:
                        return False, (f"❌ {currency} 통장이 필요합니다. {currency}로 결제하는 상품이라 "
                                       f"해당 통화 통장을 먼저 개설해주세요.")
                    balance, funding_account = funds
                    wallet_watermark = int(conn.execute(
                        "SELECT COALESCE(MAX(entry_id),0) FROM customer_wallet_ledger"
                    ).fetchone()[0])
                    if balance < ExactDecimal(reserved_cash) or not self.user_manager._debit_source(
                        conn, user_id, funding_account, reserved_cash, currency=currency
                    ):
                        return False, (
                            f"❌ 잔액이 부족합니다. 지정가 기준 예치 필요액: "
                            f"{reserved_cash:,.0f} {currency}"
                        )
                else:
                    if source == "treasury_bond":
                        owned_quantity = self.user_manager.bond_manager.available_units(
                            conn, user_id, asset_code, now=now
                        )
                    else:
                        positions = conn.execute(
                            "SELECT COALESCE(SUM(quantity), 0) AS quantity "
                            "FROM assets.user_assets WHERE user_id = ? AND asset_code = ? AND "
                            + self.LOT_SCOPE,
                            (user_id, asset_code, wrap_account, wrap_account),
                        ).fetchone()
                        owned_quantity = int(positions["quantity"] or 0)
                    already_reserved = conn.execute(
                        "SELECT COALESCE(SUM(remaining_quantity), 0) AS quantity "
                        "FROM assets.market_orders WHERE order_kind = 'asset' "
                        "AND user_id = ? AND asset_code = ? "
                        "AND side = 'sell' AND status IN ('scheduled', 'open', 'partial') "
                        "AND funding_account IS ?",
                        (user_id, asset_code, wrap_account),
                    ).fetchone()
                    custody_reserved = conn.execute(
                        "SELECT COALESCE(SUM(r.reserved_quantity),0) FROM assets.dr_custody_reservations r "
                        "JOIN assets.dr_custody_instructions i USING(reference_key) "
                        "WHERE r.user_id=? AND r.reserved_asset_code=? AND r.released_epoch IS NULL "
                        "AND i.status IN ('requested','verified')",
                        (str(user_id), str(asset_code)),
                    ).fetchone()[0]
                    funding_account = wrap_account
                    available = (owned_quantity - int(already_reserved["quantity"] or 0)
                                 - int(custody_reserved or 0))
                    if str(asset.get("type") or "") == "depositary_receipt":
                        delegated = conn.execute(
                            "SELECT COALESCE(SUM(dr_quantity),0) FROM assets.dr_voting_delegations "
                            "WHERE owner_user_id=? AND dr_code=? AND status='active'",
                            (str(user_id), str(asset_code)),
                        ).fetchone()[0]
                        available -= int(delegated or 0)
                    if available < quantity:
                        return False, f"❌ 매도 가능 수량이 부족합니다. (주문 가능 {max(0, available):,}개)"

                cursor = conn.execute(
                    "INSERT INTO assets.market_orders "
                    "(user_id, asset_code, side, limit_price, quantity, remaining_quantity, "
                    "reserved_cash, funding_account, order_kind, status, created_epoch, updated_epoch, activation_epoch, scheduled_reason, quote_currency, reserved_cash_minor_units) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'asset', ?, ?, ?, ?, ?, ?, ?)",
                    (user_id, asset_code, side, ExactDecimal(limit_price), quantity, quantity,
                    ExactDecimal(reserved_cash), funding_account, 'scheduled' if deferred else 'open', now, now,
                     state.get('resume_epoch') if deferred else now,
                     state.get('reason') if deferred else None, currency,
                     reserved_cash_minor_units),
                )
                order_id = int(cursor.lastrowid)
                if side == "buy" and wallet_watermark is not None:
                    self._link_order_wallet_entries(conn, order_id, wallet_watermark)
                fill_count, filled_quantity, traded_value = (0, 0, 0) if deferred else self._match_incoming_order(conn, order_id, now)
                order = conn.execute(
                    "SELECT remaining_quantity, status, reserved_cash "
                    "FROM assets.market_orders WHERE order_id = ?", (order_id,)
                ).fetchone()

            if deferred:
                return True, (f"✅ 예약 주문 #{order_id} 접수 ({'매수' if side == 'buy' else '매도'} · "
                              f"지정가 {limit_price:,} {currency} · {quantity:,}개)\n"
                              f"`{exchange_id}` 거래소가 {state.get('reason') or '정지'} 상태라 개장·재개 시 호가장에 등록됩니다.\n"
                              + (f"매수 예치액 {int(order['reserved_cash']):,} {currency}는 잠금 상태입니다." if side == 'buy' else "매도 수량은 잠금 상태입니다."))
            filled_text = f"즉시 체결 {filled_quantity:,}개 · 체결대금 {traded_value:,.0f} {currency}"
            if order["remaining_quantity"]:
                pending_text = (
                    f"미체결 {int(order['remaining_quantity']):,}개는 호가에 남았습니다."
                )
                if side == "buy":
                    pending_text += f" 매수 예치액 {ExactDecimal(order['reserved_cash']):,.0f} {currency}는 잠금 상태입니다."
                else:
                    pending_text += " 미체결 수량은 다른 매도에 사용할 수 없습니다."
            else:
                pending_text = "주문이 전량 체결되었습니다."
            return True, (
                f"✅ 주문 #{order_id} 등록 ({'매수' if side == 'buy' else '매도'} · "
                f"지정가 {limit_price:,} {currency} · {quantity:,}개)\n"
                f"{filled_text}\n{pending_text}"
            )
        except ValueError as exc:
            return False, f"❌ {exc}"
        except Exception as exc:
            return False, f"❌ 주문 처리 중 오류가 발생했습니다: {exc}"

    def _match_incoming_order(self, conn, incoming_order_id, now):
        row = conn.execute('SELECT fractional_order FROM market_orders WHERE order_id=?', (incoming_order_id,)).fetchone()
        if row and row[0] == 1:
            from managers.fractional_trading_manager import FractionalTradingManager
            return FractionalTradingManager(self).match(conn, incoming_order_id, now)
        order = conn.execute("SELECT asset_code FROM market_orders WHERE order_id=?", (incoming_order_id,)).fetchone()
        if not order or MarketSessionManager(self.db).trading_error(
            conn=conn, now=now, asset_code=order["asset_code"]
        ):
            return 0, 0, 0
        fill_count = 0
        filled_quantity = 0
        traded_value = 0
        while True:
            incoming = conn.execute(
                "SELECT * FROM assets.market_orders WHERE order_id = ?",
                (incoming_order_id,),
            ).fetchone()
            if not incoming or int(incoming["remaining_quantity"]) <= 0:
                break

            opposite_side = "sell" if incoming["side"] == "buy" else "buy"
            comparison = "<=" if incoming["side"] == "buy" else ">="
            sort_order = "ASC" if incoming["side"] == "buy" else "DESC"
            currency = str(incoming["quote_currency"] or base_currency_code(conn))
            places = currency_precision(conn, currency)
            incoming_limit_minor = int(incoming["limit_price_minor_units"])
            maker = conn.execute(
                "SELECT * FROM assets.market_orders "
                "WHERE order_kind = 'asset' AND asset_code = ? AND side = ? "
                "AND status IN ('open', 'partial') "
                f"AND limit_price_minor_units {comparison} ? AND user_id <> ? "
                f"ORDER BY limit_price_minor_units {sort_order}, created_epoch ASC, order_id ASC LIMIT 1",
                (incoming["asset_code"], opposite_side, incoming_limit_minor, incoming["user_id"]),
            ).fetchone()

            # Finite unissued company/ETF supply is offered by the treasury at
            # the current reference price. It bootstraps newly listed assets
            # without providing unlimited secondary-market liquidity.
            if incoming["side"] == "buy":
                asset, source = self.user_manager._asset_row(conn, incoming["asset_code"])
                supply = asset.get("supply") if asset else None
                primary_remaining = 0
                reference_price_minor = (to_minor_units(asset["price"] or 0, places)
                                         if asset else 0)
                if source == "treasury_bond":
                    face_value = int(asset.get("face_value_minor_units") or
                                      to_minor_units(asset["face_value"], places))
                    primary_remaining = max(
                        0,
                        (int(asset.get("total_supply_minor_units") or
                             to_minor_units(asset["total_supply"], places))
                         - int(asset.get("sold_amount_minor_units") or
                               to_minor_units(asset["sold_amount"] or 0, places)))
                        // face_value,
                    )
                    # The issuer's remaining primary offer stays at par. The last
                    # market trade only sets the secondary-market reference price.
                    reference_price_minor = face_value
                elif supply is not None and reference_price_minor > 0:
                    issued = conn.execute(
                        "SELECT (SELECT COALESCE(SUM(quantity), 0) FROM assets.user_assets "
                        "WHERE asset_code = ?) + (SELECT COALESCE(SUM(quantity), 0) "
                        "FROM assets.option_collateral_lots WHERE underlying_code = ?) AS quantity",
                        (incoming["asset_code"], incoming["asset_code"]),
                    ).fetchone()
                    primary_remaining = max(0, int(supply) - int(issued["quantity"] or 0))
                if (
                    primary_remaining > 0
                    and reference_price_minor <= incoming_limit_minor
                    and (not maker or reference_price_minor < int(maker["limit_price_minor_units"]))
                ):
                    reference_price = from_minor_units(reference_price_minor, places)
                    quantity = min(int(incoming["remaining_quantity"]), primary_remaining)
                    wallet_watermark = int(conn.execute(
                        "SELECT COALESCE(MAX(entry_id),0) FROM customer_wallet_ledger"
                    ).fetchone()[0])
                    holding_before = self._capture_execution_holding(
                        conn, incoming["asset_code"], {"buyer": str(incoming["user_id"])},
                        source, now,
                    )
                    self._settle_primary_fill(
                        conn, incoming, asset, source, quantity, reference_price, now
                    )
                    if source != "treasury_bond":
                        # 2차상장 lines back each newly sold share with custody stock.
                        from managers.depositary_receipt_manager import DepositaryReceiptManager
                        DepositaryReceiptManager.record_secondary_primary_issue(
                            conn, incoming["asset_code"], incoming["user_id"], quantity, now)
                    self._reduce_order(conn, incoming, quantity, now)
                    self._record_execution_event(
                        conn, incoming, None, quantity, reference_price, now,
                        wallet_watermark=wallet_watermark,
                        holding_before=holding_before, inventory_type=(
                            "treasury_bond" if source == "treasury_bond" else "user_asset"
                        ),
                    )
                    halted = self._apply_execution_price(
                        conn, incoming["asset_code"], ExactDecimal(reference_price), now
                    )
                    conn.execute(
                        "INSERT INTO assets.market_trade_history "
                        "(asset_code, side, quantity, price, recorded_epoch) "
                        "VALUES (?, 'buy', ?, ?, ?)",
                        (incoming["asset_code"], quantity, ExactDecimal(reference_price), now),
                    )
                    fill_count += 1
                    filled_quantity += quantity
                    traded_value += reference_price * quantity
                    if halted:
                        break
                    continue
            if not maker:
                break

            buy_order = incoming if incoming["side"] == "buy" else maker
            sell_order = incoming if incoming["side"] == "sell" else maker
            quantity = min(
                int(incoming["remaining_quantity"]), int(maker["remaining_quantity"])
            )
            # Price-time priority: an incoming order executes at the resting maker's price.
            execution_price = from_minor_units(int(maker["limit_price_minor_units"]), places)
            wallet_watermark = int(conn.execute(
                "SELECT COALESCE(MAX(entry_id),0) FROM customer_wallet_ledger"
            ).fetchone()[0])
            _, inventory_source = self.user_manager._asset_row(
                conn, buy_order["asset_code"]
            )
            holding_before = self._capture_execution_holding(
                conn, buy_order["asset_code"],
                {"buyer": str(buy_order["user_id"]),
                 "seller": str(sell_order["user_id"])},
                inventory_source, now,
            )
            settlement = self._settle_fill(
                conn, buy_order, sell_order, quantity, execution_price, now
            )
            self._reduce_order(conn, buy_order, quantity, now)
            self._reduce_order(conn, sell_order, quantity, now)
            self._record_execution_event(
                conn, buy_order, sell_order, quantity, execution_price, now,
                tax_amount=settlement["tax_amount"],
                seller_proceeds=settlement["seller_proceeds"],
                wallet_watermark=wallet_watermark,
                holding_before=holding_before, inventory_type=(
                    "treasury_bond" if inventory_source == "treasury_bond" else "user_asset"
                ),
            )
            halted = self._apply_execution_price(
                conn, incoming["asset_code"], ExactDecimal(execution_price), now
            )
            conn.execute(
                "INSERT INTO assets.market_trade_history "
                "(asset_code, side, quantity, price, recorded_epoch) VALUES (?, ?, ?, ?, ?)",
                (incoming["asset_code"], incoming["side"], quantity, ExactDecimal(execution_price), now),
            )
            fill_count += 1
            filled_quantity += quantity
            traded_value += execution_price * quantity
            if halted:
                break
        return fill_count, filled_quantity, traded_value

    @staticmethod
    def _capture_execution_holding(conn, asset_code, parties, source, now):
        inventory_type = "treasury_bond" if source == "treasury_bond" else "user_asset"
        result = {}
        for role, user_id in parties.items():
            if inventory_type == "treasury_bond":
                quantity = conn.execute("""SELECT COALESCE(SUM(principal / NULLIF(face_value,0)),0)
                    FROM accounts.treasury_bond_holdings
                    WHERE user_id=? AND product_code=? AND status='active' AND maturity_epoch>?""",
                    (user_id, asset_code, int(now))).fetchone()[0]
            else:
                quantity = conn.execute("""SELECT COALESCE(SUM(quantity),0)
                    FROM assets.user_assets WHERE user_id=? AND asset_code=?""",
                    (user_id, asset_code)).fetchone()[0]
            result[role] = (str(user_id), int(quantity or 0))
        return result

    @staticmethod
    def _record_execution_event(conn, buy_order, sell_order, quantity, price, now,
                                *, tax_amount=0, seller_proceeds=0,
                                wallet_watermark=None, holding_before=None,
                                inventory_type=None):
        """Persist the matched order pair and consideration in quote minor units."""
        currency = str(buy_order["quote_currency"] or base_currency_code(conn)).upper()
        places = currency_precision(conn, currency)
        price_units = to_minor_units(price, places)
        quantity = int(quantity)
        buy_id = int(buy_order["order_id"])
        filled = conn.execute(
            "SELECT filled_quantity FROM assets.market_orders WHERE order_id=?", (buy_id,)
        ).fetchone()
        if not filled or price_units <= 0 or quantity <= 0:
            raise RuntimeError("체결 실행원장에 기록할 유효한 매수 주문/금액이 없습니다.")
        if sell_order is None:
            execution_type = "primary"
            sell_id = seller_id = None
            key = f"market-fill:{buy_id}:primary:{int(filled['filled_quantity'])}"
            tax_units = 0
            proceeds_units = 0
        else:
            if str(sell_order["quote_currency"] or base_currency_code(conn)).upper() != currency:
                raise RuntimeError("체결 주문의 결제 통화가 일치하지 않습니다.")
            execution_type = "secondary"
            sell_id = int(sell_order["order_id"])
            seller_id = str(sell_order["user_id"])
            sell_filled = conn.execute(
                "SELECT filled_quantity FROM assets.market_orders WHERE order_id=?", (sell_id,)
            ).fetchone()
            if not sell_filled:
                raise RuntimeError("체결 실행원장의 매도 주문이 없습니다.")
            key = (f"market-fill:{buy_id}:{sell_id}:"
                   f"{int(filled['filled_quantity'])}:{int(sell_filled['filled_quantity'])}")
            tax_units = to_minor_units(tax_amount, places)
            proceeds_units = to_minor_units(seller_proceeds, places)
            if tax_units + proceeds_units != price_units*quantity:
                raise RuntimeError("체결대금이 매도대금과 원천세 최소단위 합계와 다릅니다.")
        conn.execute("""INSERT INTO assets.market_execution_events
            (execution_key,execution_type,asset_code,buy_order_id,sell_order_id,
             buyer_id,seller_id,quantity,price_minor_units,gross_minor_units,
             tax_minor_units,seller_proceeds_minor_units,currency_code,decimal_places,recorded_epoch)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (key, execution_type, str(buy_order["asset_code"]), buy_id, sell_id,
             str(buy_order["user_id"]), seller_id, quantity, price_units,
             price_units*quantity, tax_units, proceeds_units, currency, places, int(now)))
        from managers.notification_manager import NotificationManager
        shown = f"{buy_order['asset_code']} {quantity:,}개 × {from_minor_units(price_units, places):,} {currency}"
        NotificationManager.add(conn, buy_order["user_id"], "order_fill", "매수 주문이 체결되었습니다", shown,
                                dedupe_key=f"fill:{key}:buy", now=int(now))
        if seller_id:
            NotificationManager.add(conn, seller_id, "order_fill", "매도 주문이 체결되었습니다", shown,
                                    dedupe_key=f"fill:{key}:sell", now=int(now))
        if holding_before is not None:
            expected = {"buyer": int(quantity)}
            if sell_order is not None:
                expected["seller"] = -int(quantity)
            for role, signed_quantity in expected.items():
                user_id, before_quantity = holding_before[role]
                after = OrderBookManager._capture_execution_holding(
                    conn, str(buy_order["asset_code"]), {role: user_id},
                    "treasury_bond" if inventory_type == "treasury_bond" else "asset",
                    now,
                )[role][1]
                actual_delta = after - int(before_quantity)
                if actual_delta != signed_quantity:
                    raise RuntimeError(
                        f"체결 보유량 이동 불일치: {role} expected={signed_quantity} actual={actual_delta}"
                    )
                conn.execute("""INSERT INTO assets.market_execution_holding_movements
                    (execution_key,party_role,user_id,inventory_type,signed_quantity)
                    VALUES (?,?,?,?,?)""",
                    (key, role, user_id, inventory_type, actual_delta))
        from managers.accounting_journal import AccountingJournal
        accounts = ([("buyer_trade_receivable", "debit", price_units*quantity),
                     ("issuer_proceeds_clearing", "credit", price_units*quantity)]
                    if sell_order is None else
                    [("buyer_trade_receivable", "debit", price_units*quantity),
                     ("seller_trade_payable", "credit", proceeds_units),
                     ("tax_payable", "credit", tax_units)])
        for local, _, _ in accounts:
            AccountingJournal.register_mapping(conn, "market", local, local)
        AccountingJournal.post(conn, ledger_scope="market", entity_type="market_trade",
            entity_id=str(buy_order["asset_code"]), source_key=key,
            currency_code=currency, decimal_places=places, recorded_epoch=int(now),
            lines=accounts, description=f"{execution_type} fill settlement")
        if wallet_watermark is not None:
            conn.execute("""INSERT INTO assets.market_execution_wallet_links
                (execution_key,wallet_entry_id)
                SELECT ?,entry_id FROM customer_wallet_ledger
                WHERE entry_id>? ORDER BY entry_id""", (key, int(wallet_watermark)))

    def _settle_primary_fill(self, conn, buy_order, asset, source, quantity, price, now):
        buyer_id = str(buy_order["user_id"])
        buyer_account = buy_order["funding_account"]
        currency = str(buy_order["quote_currency"] or base_currency_code(conn))
        places = currency_precision(conn, currency)
        price_minor = to_minor_units(price, places)
        bond_product = conn.execute("SELECT product_type,issuer_code,face_value,quote_currency "
                                    "FROM product.investment WHERE product_code=?",
                                    (buy_order["asset_code"],)).fetchone()
        bond_finance = None
        if bond_product and bond_product["product_type"] == "corporate_bond":
            from managers.financial_manager import FinancialManager
            issuer = str(bond_product["issuer_code"] or "")
            if issuer:
                # Snapshot opening balances before this issuance changes either
                # the holder subledger or the issuer's cash balance.
                FinancialManager.ensure(conn, issuer, now)
                entity = FinancialManager.entity(conn, issuer)
                issue_currency = str(bond_product["quote_currency"] or base_currency_code(conn)).upper()
                if str(entity["currency"]).upper() == issue_currency:
                    bond_finance = (FinancialManager, issuer, int(bond_product["face_value"]))
        improvement_minor = int(buy_order["limit_price_minor_units"]) - price_minor
        if improvement_minor < 0:
            raise RuntimeError("기준가가 매수 지정가를 초과했습니다.")
        if improvement_minor:
            self._credit_reserved_source(
                conn, buyer_id, buyer_account,
                from_minor_units(improvement_minor * quantity, places), now,
                currency, order_id=buy_order["order_id"])
        if source == "treasury_bond":
            denomination = conn.execute(
                "SELECT face_value,face_value_minor_units FROM product.treasury_bond_products "
                "WHERE product_code=?", (asset["code"],),
            ).fetchone()
            face_units = int(denomination["face_value_minor_units"] or
                             to_minor_units(denomination["face_value"], places))
            principal_units = face_units * int(quantity)
            face_value = from_minor_units(face_units, places)
            principal = from_minor_units(principal_units, places)
            acquisition_units = price_minor * int(quantity)
            acquisition_cost = from_minor_units(acquisition_units, places)
            sold = conn.execute(
                "UPDATE product.treasury_bond_products SET sold_amount_minor_units = sold_amount_minor_units + ? "
                "WHERE product_code = ? AND status = 'active' "
                "AND sold_amount_minor_units + ? <= total_supply_minor_units",
                (principal_units, asset["code"], principal_units),
            )
            if sold.rowcount != 1:
                raise RuntimeError("국채 잔여 발행한도가 변경되어 체결을 취소했습니다.")
            maturity = int(now) + int(asset["maturity_days"]) * 86400
            conn.execute(
                "INSERT INTO accounts.treasury_bond_holdings "
                "(user_id, product_code, product_name, annual_rate, maturity_days, "
                "principal, face_value, acquisition_cost, purchased_epoch, maturity_epoch,"
                "principal_minor_units,face_value_minor_units,acquisition_cost_minor_units) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (buyer_id, asset["code"], asset["name"], float(asset["annual_rate"]),
                 int(asset["maturity_days"]), ExactDecimal(principal), ExactDecimal(face_value),
                 ExactDecimal(acquisition_cost), int(now), maturity,
                 principal_units, face_units, acquisition_units),
            )
            from managers.currency_manager import CurrencyManager, SCALE
            # The listing country's treasury issues the bond and receives the principal.
            CurrencyManager.treasury_receive(
                conn, CurrencyManager.exchange_treasury(conn, asset["code"]),
                asset.get("quote_currency") or base_currency_code(conn),
                principal_units * (SCALE // (10 ** places)))
            return
        from managers.asset_cost_manager import AssetCostManager
        AssetCostManager.upsert(
            conn, buyer_id, buy_order["asset_code"], buyer_account, quantity,
            from_minor_units(price_minor, places), schema="assets",
        )
        proceeds_minor = price_minor * quantity
        proceeds = from_minor_units(proceeds_minor, places)
        product = bond_product
        if source=='company' and conn.execute("SELECT 1 FROM company WHERE company_code=? AND dividend_funding='issuer'",(buy_order['asset_code'],)).fetchone():
            owner=conn.execute('SELECT COALESCE(parent_company_code,company_code) FROM company WHERE company_code=?',(buy_order['asset_code'],)).fetchone()[0]
            conn.execute('INSERT OR IGNORE INTO issuer_cash_accounts(company_code) VALUES (?)',(owner,))
            cursor=conn.execute('UPDATE issuer_cash_accounts SET balance=balance+? WHERE company_code=? AND balance<=?',(ExactDecimal(proceeds),owner,self.MAX_LIMIT_PRICE-ExactDecimal(proceeds)))
        elif product and product["product_type"] == "corporate_bond":
            cursor = conn.execute("UPDATE company.company SET capital = capital + ? WHERE company_code = ?",
                                  (ExactDecimal(proceeds), product["issuer_code"]))
            if conn.execute('SELECT 1 FROM issuer_cash_accounts WHERE company_code=?',(product['issuer_code'],)).fetchone():
                cash_credit=conn.execute('UPDATE issuer_cash_accounts SET balance=balance+? WHERE company_code=? AND balance<=?',(ExactDecimal(proceeds),product['issuer_code'],self.MAX_LIMIT_PRICE-ExactDecimal(proceeds)))
                if cash_credit.rowcount!=1:raise ValueError('법인 현금 한도를 초과합니다.')
            if bond_finance:
                finance, issuer, face_value = bond_finance
                face_amount = face_value * int(quantity)
                discount = face_amount - proceeds
                order_progress = int(conn.execute(
                    "SELECT filled_quantity FROM assets.market_orders WHERE order_id=?",
                    (buy_order["order_id"],)).fetchone()[0]) + int(quantity)
                finance.event(conn, issuer, "회사채 1차 발행 및 발행대금 수취",
                    [("cash", proceeds), ("bond_discount", discount), ("bonds", -face_amount)],
                    "financing", now=now,
                    key=f"bond-primary-issue:{buy_order['order_id']}:{order_progress}",
                    currency=str(product["quote_currency"] or base_currency_code(conn)).upper())
                if discount:
                    finance.record_bond_discount(conn, issuer, buy_order["asset_code"], discount)
        else:
            from managers.currency_manager import CurrencyManager, SCALE
            asset_currency = conn.execute(
                "SELECT quote_currency FROM market_assets WHERE code=? UNION ALL SELECT quote_currency FROM company "
                "WHERE company_code=? UNION ALL SELECT quote_currency FROM investment WHERE product_code=? LIMIT 1",
                (buy_order["asset_code"],) * 3).fetchone()
            proceeds_units = proceeds_minor * (SCALE // (10 ** places))
            CurrencyManager.treasury_receive(
                conn, CurrencyManager.exchange_treasury(conn, buy_order["asset_code"]),
                (asset_currency[0] if asset_currency else None) or base_currency_code(conn), proceeds_units)
            cursor = None
        if cursor is not None and cursor.rowcount != 1:
            raise RuntimeError("국고 계정을 찾을 수 없어 발행주식 매수를 취소했습니다.")
        if source == "company":
            self.user_manager._refresh_max_shareholder(conn, buy_order["asset_code"])

    @staticmethod
    def _apply_execution_price(conn, asset_code, execution_price, now):
        """Update the quote and return whether this fill halted further matching."""
        record_price = False
        market_asset = conn.execute(
            "SELECT is_fixed,price,type FROM assets.market_assets WHERE code = ?", (asset_code,)
        ).fetchone()
        if market_asset and not int(market_asset["is_fixed"] or 0):
            if (execution_price <= STOCK_HALT_PRICE < market_asset["price"]
                    and str(market_asset["type"]).strip().lower() in {"stock", "주식"}
                    and halt_stock(conn, asset_code, execution_price, now, standalone=True)):
                return True
            conn.execute(
                "UPDATE assets.market_assets SET price = ? WHERE code = ? AND is_fixed = 0",
                (execution_price, asset_code),
            )
            record_price = True
        company = conn.execute(
            "SELECT is_fixed,share_price FROM company.company WHERE company_code = ?", (asset_code,)
        ).fetchone()
        if company and not int(company["is_fixed"] or 0):
            if (execution_price <= STOCK_HALT_PRICE < company["share_price"]
                    and halt_stock(conn, asset_code, execution_price, now)):
                return True
            conn.execute(
                "UPDATE company.company SET share_price = ? "
                "WHERE company_code = ? AND is_fixed = 0",
                (execution_price, asset_code),
            )
            record_price = True
        investment = conn.execute(
            "SELECT is_fixed, underlying_exchange_id FROM product.investment "
            "WHERE product_code = ?", (asset_code,)
        ).fetchone()
        if (
            investment and not investment["underlying_exchange_id"]
            and not int(investment["is_fixed"] or 0)
        ):
            conn.execute(
                "UPDATE product.investment SET unit_price = ? "
                "WHERE product_code = ? AND is_fixed = 0 "
                "AND underlying_exchange_id IS NULL",
                (execution_price, asset_code),
            )
            record_price = True
        bond = conn.execute(
            "SELECT 1 FROM product.treasury_bond_products WHERE product_code = ?",
            (asset_code,),
        ).fetchone()
        if bond:
            conn.execute(
                "UPDATE product.treasury_bond_products SET market_price = ? "
                "WHERE product_code = ?",
                (int(execution_price), asset_code),
            )
            record_price = True
        if record_price:
            conn.execute(
                "INSERT INTO assets.market_price_history "
                "(asset_code, price, recorded_epoch) VALUES (?, ?, ?) "
                "ON CONFLICT(asset_code, recorded_epoch) DO UPDATE SET price = excluded.price",
                (asset_code, execution_price, now),
            )
        return False

    def _settle_fill(self, conn, buy_order, sell_order, quantity, execution_price, now):
        buyer_id = str(buy_order["user_id"])
        seller_id = str(sell_order["user_id"])
        currency = str(buy_order["quote_currency"] or base_currency_code(conn))
        places = currency_precision(conn, currency)
        execution_minor = to_minor_units(execution_price, places)
        buy_limit_minor = int(buy_order["limit_price_minor_units"])
        buyer_account = buy_order["funding_account"]

        # The buyer's full limit amount was reserved at placement. Refund the
        # price improvement when an ask executes below that limit.
        improvement_minor = (buy_limit_minor - execution_minor) * quantity
        if improvement_minor < 0:
            raise RuntimeError("체결 가격이 매수 지정가를 초과했습니다.")
        if improvement_minor:
            self._credit_reserved_source(
                conn, buyer_id, buyer_account,
                from_minor_units(improvement_minor, places), now, currency,
                order_id=buy_order["order_id"])

        asset, source = self.user_manager._asset_row(conn, buy_order["asset_code"])
        if source == "treasury_bond":
            basis_minor = self.user_manager.bond_manager.transfer_units(
                conn, seller_id, buyer_id, buy_order["asset_code"], quantity,
                ExactDecimal(execution_price), now,
            )
            gross_minor = execution_minor * int(quantity)
            taxable_gain_minor = gross_minor - basis_minor  # a loss is netted by the tax engine
            tax = self.user_manager._tax(
                conn, seller_id, "bond_sale_gain",
                from_minor_units(taxable_gain_minor, places), currency=currency,
            )
            tax_minor = to_minor_units(tax, places)
            from managers.pnl_ledger import PnlLedger
            PnlLedger.record(conn, seller_id, "bond_sale",
                             f"{sell_order['order_id']}:{buy_order['order_id']}:{time.time_ns()}", currency, places,
                             gross_minor, basis_minor, tax_minor=tax_minor, asset_code=buy_order["asset_code"], now=now)
            proceeds_minor = max(0, gross_minor - tax_minor)
            from managers.currency_manager import CurrencyManager, SCALE
            sale_currency = str(sell_order["quote_currency"] or base_currency_code(conn))
            if sale_currency != CurrencyManager.home(conn, seller_id):
                from managers.foreign_securities_manager import ForeignSecuritiesManager
                ForeignSecuritiesManager.credit_units(
                    conn, seller_id, sale_currency,
                    proceeds_minor * (SCALE // (10 ** places)),
                    sell_order["funding_account"],
                )
            else:
                self.user_manager._credit_source(
                    conn, seller_id, sell_order["funding_account"],
                    from_minor_units(proceeds_minor, places), event='asset_sale',
                    reference=str(sell_order['order_id']), currency=sale_currency,
                )
            return {"tax_amount": from_minor_units(tax_minor, places),
                    "seller_proceeds": from_minor_units(proceeds_minor, places)}

        from managers.asset_cost_manager import AssetCostManager
        AssetCostManager.upsert(
            conn, buyer_id, buy_order["asset_code"], buyer_account, quantity,
            from_minor_units(execution_minor, places), schema="assets",
        )

        positions = conn.execute(
            "SELECT holding_id, account_number, quantity, average_cost,"
            "average_cost_minor_units "
            "FROM assets.user_assets WHERE user_id = ? AND asset_code = ? AND "
            + self.LOT_SCOPE + " ORDER BY holding_id",
            (seller_id, sell_order["asset_code"], sell_order["funding_account"], sell_order["funding_account"]),
        ).fetchall()
        left = quantity
        sold = []
        taxable_gain_minor = 0
        cost_total_minor = 0
        for position in positions:
            take = min(left, int(position["quantity"]))
            if take <= 0:
                continue
            average_cost_minor = (int(position["average_cost_minor_units"] or 0)
                                  if "average_cost_minor_units" in position.keys()
                                  else to_minor_units(position["average_cost"] or 0, places))
            taxable_gain_minor += (execution_minor - average_cost_minor) * take
            cost_total_minor += average_cost_minor * take
            sold.append((position, take))
            left -= take
            if left == 0:
                break
        if left:
            raise RuntimeError("매도 주문의 예약 수량과 실제 보유량이 달라 체결을 취소했습니다.")

        total_tax = self.user_manager._tax(
            conn, seller_id, "stock_sale_gain",
            from_minor_units(taxable_gain_minor, places), currency=currency
        )
        total_tax_minor = to_minor_units(total_tax, places)
        from managers.pnl_ledger import PnlLedger
        PnlLedger.record(conn, seller_id, "stock_sale",
                         f"{sell_order['order_id']}:{buy_order['order_id']}:{time.time_ns()}", currency, places,
                         execution_minor * quantity, cost_total_minor, tax_minor=total_tax_minor,
                         asset_code=sell_order["asset_code"], now=now)
        tax_left_minor = total_tax_minor
        quantity_left = quantity
        for position, take in sold:
            tax_share_minor = tax_left_minor if take == quantity_left else total_tax_minor * take // quantity
            old_quantity = int(position["quantity"])
            if take == old_quantity:
                cursor = conn.execute(
                    "DELETE FROM assets.user_assets WHERE holding_id = ? AND quantity = ?",
                    (position["holding_id"], old_quantity),
                )
            else:
                cursor = conn.execute(
                    "UPDATE assets.user_assets SET quantity = quantity - ? "
                    "WHERE holding_id = ? AND quantity > ?",
                    (take, position["holding_id"], take),
                )
            if cursor.rowcount != 1:
                raise RuntimeError("보유 수량이 변경되어 체결을 취소했습니다.")
            net_proceeds_minor = max(0, execution_minor * take - tax_share_minor)
            net_proceeds = from_minor_units(net_proceeds_minor, places)
            from managers.currency_manager import CurrencyManager
            sale_currency = str(sell_order["quote_currency"] or base_currency_code(conn))
            if sale_currency != CurrencyManager.home(conn, seller_id):
                # The seller lives in another currency (e.g. an order placed from an FX account).
                from managers.foreign_securities_manager import ForeignSecuritiesManager
                ForeignSecuritiesManager.credit_units(
                    conn, seller_id, sale_currency,
                    net_proceeds_minor * (1_000_000 // (10 ** places)))
            else:
                self.user_manager._credit_source(
                    conn, seller_id, position["account_number"], net_proceeds,
                    event='asset_sale', reference=str(sell_order['order_id']),
                    currency=sale_currency,
                )
            tax_left_minor -= tax_share_minor
            quantity_left -= take

        if self.user_manager._asset_row(conn, sell_order["asset_code"])[1] == "company":
            from managers.corporate_actions_manager import CorporateActionsManager
            CorporateActionsManager.record_issue_fill(conn, sell_order["order_id"], quantity, ExactDecimal(execution_price))
            self.user_manager._refresh_max_shareholder(conn, sell_order["asset_code"])
        seller_proceeds_minor = max(0, execution_minor * quantity - total_tax_minor)
        return {"tax_amount": total_tax,
                "seller_proceeds": from_minor_units(seller_proceeds_minor, places)}

    @staticmethod
    def _credit_reserved_source(conn, user_id, account_number, amount, now,
                                currency=None, order_id=None):
        if not currency:
            account_currency = conn.execute(
                "SELECT quote_currency FROM accounts.accounts WHERE account_number=? AND user_id=?",
                (account_number, str(user_id)),
            ).fetchone() if account_number else None
            from managers.currency_manager import CurrencyManager
            currency = (account_currency[0] if account_currency else None) or CurrencyManager.home(conn,user_id)
        amount = parse_currency_money(conn, amount, currency, minimum=0)
        places = currency_precision(conn, currency)
        amount_minor = to_minor_units(amount, places)
        amount_units = amount_minor * (1_000_000 // (10 ** places))
        if amount <= 0:
            return
        wallet_watermark = int(conn.execute(
            "SELECT COALESCE(MAX(entry_id),0) FROM customer_wallet_ledger"
        ).fetchone()[0])
        from database.fund_accounting import account, change_cash
        if account(conn, user_id):
            change_cash(conn, user_id, amount, 'order_refund')
            if order_id is not None:
                OrderBookManager._link_order_wallet_entries(conn, order_id, wallet_watermark)
            return
        if account_number is None:
            cursor = conn.execute(
                f"UPDATE users.users SET cash_minor = cash_minor + ? WHERE user_id = ? AND {ACTIVE_OR_TREASURY}",
                (amount_minor, user_id),
            )
        else:
            foreign = conn.execute("SELECT quote_currency AS currency_code FROM accounts WHERE account_number=? AND user_id=? AND account_type='currency_saving'",(account_number,str(user_id))).fetchone()
            if foreign:
                from managers.foreign_securities_manager import ForeignSecuritiesManager
                ForeignSecuritiesManager.credit_units(
                    conn,user_id,foreign['currency_code'],amount_units
                )
                if order_id is not None:
                    OrderBookManager._link_order_wallet_entries(conn, order_id, wallet_watermark)
                return
            cursor = conn.execute(
                "UPDATE accounts.accounts SET balance_units = balance_units + ?, "
                "principal = COALESCE(principal, 0) + ?, last_payment_epoch = ?, "
                "last_payment = CURRENT_TIMESTAMP WHERE account_number = ? AND user_id = ?",
                (amount_units, ExactDecimal(amount), now, account_number, user_id),
            )
        if cursor.rowcount != 1:
            raise RuntimeError("매수 주문 예치금을 환불할 계좌를 찾지 못했습니다.")
        if order_id is not None:
            OrderBookManager._link_order_wallet_entries(conn, order_id, wallet_watermark)

    @staticmethod
    def _link_order_wallet_entries(conn, order_id, wallet_watermark):
        conn.execute("""INSERT INTO assets.market_order_wallet_links(order_id,wallet_entry_id)
            SELECT ?,entry_id FROM customer_wallet_ledger WHERE entry_id>?
            ORDER BY entry_id""", (int(order_id), int(wallet_watermark)))

    @staticmethod
    def _reduce_order(conn, order, quantity, now):
        old_remaining = int(order["remaining_quantity"])
        new_remaining = old_remaining - quantity
        if new_remaining < 0:
            raise RuntimeError("주문 잔량보다 많은 수량이 체결되었습니다.")
        currency = str(order["quote_currency"] or base_currency_code(conn))
        places = currency_precision(conn, currency)
        reserved_units = (int(order["reserved_cash_minor_units"] or 0)
                          if "reserved_cash_minor_units" in order.keys()
                          else to_minor_units(order["reserved_cash"] or 0, places))
        if order["side"] == "buy":
            reserved_units = max(0, reserved_units -
                                 to_minor_units(order["limit_price"], places) * quantity)
        status = "filled" if new_remaining == 0 else "partial"
        conn.execute(
            "UPDATE assets.market_orders SET remaining_quantity = ?, "
            "filled_quantity = filled_quantity + ?, reserved_cash_minor_units = ?, "
            "status = ?, updated_epoch = ? WHERE order_id = ?",
            (new_remaining, quantity, reserved_units, status, now, order["order_id"]),
        )

    @staticmethod
    def _reserved_cash_amount(conn, order):
        currency = str(order["quote_currency"] or base_currency_code(conn))
        places = currency_precision(conn, currency)
        units = (int(order["reserved_cash_minor_units"] or 0)
                 if "reserved_cash_minor_units" in order.keys()
                 else to_minor_units(order["reserved_cash"] or 0, places))
        return ExactDecimal(from_minor_units(units, places))

    def cancel_order(self, user_id, order_id):
        fractional = self.db.assets.execute_one('SELECT fractional_order FROM market_orders WHERE order_id=? AND user_id=?', (order_id, str(user_id)))
        if fractional and fractional[0] == 1:
            from managers.fractional_trading_manager import FractionalTradingManager
            return FractionalTradingManager(self).cancel(user_id, order_id)
        user_id = str(user_id)
        if isinstance(order_id, bool) or not isinstance(order_id, int) or order_id <= 0:
            return False, "❌ 올바른 주문 번호를 입력해주세요."
        if self.futures_manager and self.db.assets.execute_one(
            "SELECT 1 FROM market_orders WHERE order_id = ? AND user_id = ? AND order_kind = 'future'", (order_id, user_id)):
            return self.futures_manager.cancel_order(user_id, order_id)
        if self.option_manager:
            option_order = self.db.assets.execute_one(
                "SELECT 1 FROM market_orders WHERE order_id = ? AND user_id = ? "
                "AND order_kind = 'option'",
                (order_id, user_id),
            )
            if option_order:
                return self.option_manager.cancel_order(user_id, order_id)
        now = int(time.time())
        try:
            with self.db.atomic(("users", "accounts", "assets")) as conn:
                order = conn.execute(
                    "SELECT * FROM assets.market_orders WHERE order_id = ? AND user_id = ? "
                    "AND order_kind = 'asset'",
                    (order_id, user_id),
                ).fetchone()
                if not order:
                    return False, "❌ 본인의 주문을 찾을 수 없습니다."
                if order["status"] not in {"scheduled", "open", "partial"}:
                    return False, f"❌ 이미 {order['status']} 상태라 취소할 수 없습니다."
                currency = str(order["quote_currency"] or base_currency_code(conn))
                refund = (self._reserved_cash_amount(conn, order)
                          if order["side"] == "buy" else 0)
                if refund:
                    self._credit_reserved_source(
                        conn, user_id, order["funding_account"], refund, now,
                        currency, order_id=order_id,
                    )
                conn.execute(
                    "UPDATE assets.market_orders SET status = 'cancelled', "
                    "reserved_cash = 0, updated_epoch = ? "
                    "WHERE order_id = ?",
                    (now, order_id),
                )
            message = f"✅ 주문 #{order_id}을 취소했습니다."
            if refund:
                message += f" 예치금 {refund:,} {currency}를 반환했습니다."
            return True, message
        except Exception as exc:
            return False, f"❌ 주문 취소 중 오류가 발생했습니다: {exc}"

    def _reject_scheduled_order(self, conn, order, now):
        """Release a reservation that became invalid before its exchange opened."""
        currency = str(order['quote_currency'] or base_currency_code(conn))
        refund = (self._reserved_cash_amount(conn, order)
                  if order['side'] == 'buy' else 0)
        if refund:
            wallet_watermark = int(conn.execute(
                "SELECT COALESCE(MAX(entry_id),0) FROM customer_wallet_ledger"
            ).fetchone()[0])
            from managers.currency_manager import CurrencyManager
            # The user's own (nationality) currency sits in cash/home accounts; others in FX accounts.
            if currency == CurrencyManager.home(conn, order['user_id']):
                self._credit_reserved_source(conn, order['user_id'], order['funding_account'],
                                             refund, now, currency,
                                             order_id=order["order_id"])
            else:
                from managers.foreign_securities_manager import ForeignSecuritiesManager
                from functions.money import currency_precision, to_minor_units
                places = currency_precision(conn, currency)
                refund_units = to_minor_units(refund, places) * (1_000_000 // (10 ** places))
                ForeignSecuritiesManager.credit_units(
                    conn, order['user_id'], currency,
                    refund_units, order['funding_account']
                )
            self._link_order_wallet_entries(conn, order["order_id"], wallet_watermark)
        conn.execute("UPDATE market_orders SET status='rejected', reserved_cash=0, updated_epoch=? WHERE order_id=?",
                     (now, order['order_id']))

    def process_scheduled_orders(self, now=None):
        """Publish due reservations after their own exchange has reopened.

        Scheduled orders retain their original cash or quantity reservation and
        are activated in arrival order.  The market-session manager remains
        responsible only for session state; this method owns order matching.
        """
        now = int(RateManager._validated_epoch(
            now, "invalid_scheduled_order_processing_epoch"
        ))
        activated = rejected = 0
        try:
            with self.db.atomic(('users', 'accounts', 'assets', 'product', 'company', 'tax', 'system')) as conn:
                scheduled = conn.execute("SELECT * FROM market_orders WHERE order_kind='asset' AND status='scheduled' "
                                         "ORDER BY created_epoch ASC, order_id ASC").fetchall()
                for order in scheduled:
                    if MarketSessionManager(self.db).trading_error(conn, now, asset_code=order['asset_code']):
                        continue
                    asset, source = self.user_manager._asset_row(conn, order['asset_code'])
                    valid = bool(asset) and (
                        asset['status'] == 'active' if order['side'] == 'buy'
                        else asset['status'] in {'active', 'matured'}
                    )
                    if valid and order['side'] == 'sell':
                        owned = conn.execute("SELECT COALESCE(SUM(quantity),0) FROM user_assets "
                                             "WHERE user_id=? AND asset_code=?", (order['user_id'], order['asset_code'])).fetchone()[0]
                        reserved_elsewhere = conn.execute("SELECT COALESCE(SUM(remaining_quantity),0) FROM market_orders "
                                                          "WHERE user_id=? AND asset_code=? AND side='sell' "
                                                          "AND status IN ('scheduled','open','partial') AND order_id<>?",
                                                          (order['user_id'], order['asset_code'], order['order_id'])).fetchone()[0]
                        custody_reserved = conn.execute(
                            "SELECT COALESCE(SUM(r.reserved_quantity),0) FROM dr_custody_reservations r "
                            "JOIN dr_custody_instructions i USING(reference_key) "
                            "WHERE r.user_id=? AND r.reserved_asset_code=? AND r.released_epoch IS NULL "
                            "AND i.status IN ('requested','verified')",
                            (order['user_id'], order['asset_code']),
                        ).fetchone()[0]
                        valid = (int(owned or 0) - int(reserved_elsewhere or 0)
                                 - int(custody_reserved or 0) >= int(order['remaining_quantity']))
                    if not valid:
                        self._reject_scheduled_order(conn, order, now)
                        rejected += 1
                        continue
                    conn.execute("UPDATE market_orders SET status='open', activation_epoch=?, scheduled_reason=NULL, updated_epoch=? "
                                 "WHERE order_id=?", (now, now, order['order_id']))
                    currency = str(order['quote_currency'] or base_currency_code(conn))
                    from managers.currency_manager import CurrencyManager
                    if currency == CurrencyManager.home(conn, order['user_id']):
                        self._match_incoming_order(conn, order['order_id'], now)
                    else:
                        from managers.foreign_securities_manager import ForeignSecuritiesManager
                        ForeignSecuritiesManager(self).match(conn, order['order_id'], now)
                    activated += 1
        except Exception:
            raise
        return activated, rejected

    def get_user_open_orders(self, user_id, limit=25):
        return self.db.assets.execute(
            "SELECT order_id, asset_code, side, limit_price, quantity, filled_quantity, "
            "remaining_quantity, reserved_cash, status, created_epoch, order_kind, option_order_type, quote_currency, activation_epoch, scheduled_reason "
            "FROM market_orders WHERE user_id = ? AND status IN ('scheduled', 'open', 'partial') "
            "ORDER BY order_id DESC LIMIT ?",
            (str(user_id), max(1, min(int(limit), 100))),
        )

    def get_user_orders(self, user_id, limit=25):
        return self.db.assets.execute(
            "SELECT order_id, asset_code, side, limit_price, quantity, filled_quantity, "
            "remaining_quantity, reserved_cash, status, created_epoch, updated_epoch, "
            "order_kind, option_order_type, quote_currency, activation_epoch, scheduled_reason FROM ("
            "SELECT order_id, asset_code, side, limit_price, quantity, filled_quantity, "
            "remaining_quantity, reserved_cash, status, created_epoch, updated_epoch, "
            "order_kind, option_order_type, quote_currency, activation_epoch, scheduled_reason, 0 AS priority "
            "FROM market_orders WHERE user_id = ? AND status IN ('scheduled', 'open', 'partial') "
            "UNION ALL "
            "SELECT order_id, asset_code, side, limit_price, quantity, filled_quantity, "
            "remaining_quantity, reserved_cash, status, created_epoch, updated_epoch, "
            "order_kind, option_order_type, quote_currency, activation_epoch, scheduled_reason, 1 AS priority "
            "FROM market_orders WHERE user_id = ? AND status NOT IN ('scheduled', 'open', 'partial') "
            "AND updated_epoch >= ?) ORDER BY priority, updated_epoch DESC LIMIT ?",
            (str(user_id), str(user_id), int(time.time()) - 86400,
             max(1, min(int(limit), 100))),
        )

    def get_order_book(self, asset_code, depth=10):
        rows = self.db.assets.execute(
            "SELECT side, limit_price, SUM(remaining_quantity) AS quantity, COUNT(*) AS order_count "
            "FROM market_orders WHERE asset_code = ? AND status IN ('open', 'partial') "
            "GROUP BY side, limit_price",
            (str(asset_code),),
        )
        bids = [dict(row) for row in rows if row["side"] == "buy"]
        asks = [dict(row) for row in rows if row["side"] == "sell"]
        bids.sort(key=lambda row: int(row["limit_price"]), reverse=True)
        asks.sort(key=lambda row: int(row["limit_price"]))
        return {"bids": bids[:depth], "asks": asks[:depth]}
