"""Suspend a stock and enqueue admin notices inside the triggering transaction."""

from functions.admin_access import BOOTSTRAP_ADMIN_IDS
from managers.notification_manager import NotificationManager
from managers.price_guard import STOCK_HALT_PRICE


def halt_stock(conn, code, trigger_price, now, *, standalone=False):
    """Only the first active-to-suspended transition may produce an alert."""
    if trigger_price > STOCK_HALT_PRICE:
        return False
    if standalone:
        update = ("UPDATE market_assets SET price=?,status='suspended' "
                  "WHERE code=? AND status='active' AND LOWER(TRIM(type)) IN ('stock','주식') ")
    else:
        update = ("UPDATE company SET share_price=?,trading_status='suspended' "
                  "WHERE company_code=? AND status='active' AND trading_status='active' AND legal_form='stock_company' ")
    row = conn.execute(update + "AND (quote_currency IS NULL OR quote_currency=base_currency_code()) RETURNING name",
                       (STOCK_HALT_PRICE, code)).fetchone()
    if not row:
        return False
    conn.execute("UPDATE market_event_targets SET state='superseded' WHERE asset_code=? AND state='active'", (code,))
    conn.execute("DELETE FROM market_auto_targets WHERE asset_code=?", (code,))
    conn.execute("DELETE FROM market_price_anchor WHERE asset_code=?", (code,))
    conn.execute("DELETE FROM market_simulation_state WHERE asset_code=?", (code,))
    conn.execute(
        "INSERT INTO price_floor_events(asset_code,name,from_price,to_price,created_epoch) VALUES (?,?,?,?,?)",
        (code, row["name"], trigger_price, STOCK_HALT_PRICE, now),
    )
    conn.execute(
        "INSERT INTO market_price_history(asset_code,price,recorded_epoch) VALUES (?,?,?) "
        "ON CONFLICT(asset_code, recorded_epoch) DO UPDATE SET price=excluded.price",
        (code, STOCK_HALT_PRICE, now),
    )
    title = f"{row['name'] or code} 거래중지"
    body = (f"{code} 주가가 {STOCK_HALT_PRICE:,}원 이하로 내려가 거래를 중지했습니다. "
            f"주가를 {STOCK_HALT_PRICE:,}원 초과로 조정한 후 거래를 재개해주세요.")
    admins = BOOTSTRAP_ADMIN_IDS.union(
        str(admin[0]) for admin in conn.execute("SELECT user_id FROM users WHERE LOWER(TRIM(role))='admin'")
    )
    for user_id in sorted(admins):
        NotificationManager.add(conn, user_id, "stock_floor_halt", title, body,
                                payload={"asset_code": code}, now=now)
    return True
