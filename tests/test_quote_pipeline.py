"""Real PostgreSQL checks for streaming reads, quote triggers and history conversion."""
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from types import SimpleNamespace

import psycopg
import pytest

from database import DatabaseManager, pg_backend
from database.db_manager import DBManager
from tools.partition_price_history import convert
from web_api import market_quotes, server


@pytest.fixture
def raw(tmp_path, monkeypatch):
    monkeypatch.setattr(DBManager, "database_dir", tmp_path)
    db = DatabaseManager()
    try:
        assert pg_backend.dsn().startswith("postgresql:///inazina_test_")
        with psycopg.connect(pg_backend.dsn(), autocommit=True) as conn:
            yield conn
    finally:
        db.close()


def test_snapshot_exact_money_halts_delist_and_reconnect(raw, monkeypatch):
    raw.execute("INSERT INTO market_assets(code,name,exchange_id,price,type) VALUES "
                "('Q1','Visible','EX',9007199254740993,'stock'), ('Q2','Inactive','EX',201,'stock')")
    raw.execute("UPDATE market_assets SET status='delisted' WHERE code='Q2'")
    raw.execute("INSERT INTO company(company_code,name,exchange_id,capital,total_shares,share_price) "
                "VALUES ('Q3','Stock','EX',1000000,10,200)")
    reader = market_quotes.QuoteReader()
    try:
        def read():
            return {row[0]: row[1:3] for row in reader.read()["quotes"]}
        first = read()
        assert first["Q1"] == ("9007199254740993", "active")
        assert "Q2" not in first
        assert first["Q3"] == (200, "active")
        session = reader._conn
        raw.execute("UPDATE company SET share_price=100,trading_status='suspended' WHERE company_code='Q3'")
        with ThreadPoolExecutor(max_workers=3) as pool:
            assert all(rows["Q3"] == (100, "suspended") for rows in pool.map(lambda _: read(), range(5)))
        assert reader._conn is session
        assert session.info.transaction_status == psycopg.pq.TransactionStatus.IDLE
        with monkeypatch.context() as m:
            m.setattr(market_quotes, "READS", (*market_quotes.READS, "DELETE FROM company"))
            with pytest.raises(psycopg.errors.ReadOnlySqlTransaction):
                read()
        assert session.closed
        assert read()["Q3"] == (100, "suspended")
    finally:
        reader.close()


def test_currency_changes_and_minor_authority(raw):
    raw.execute("INSERT INTO currencies(code,name,asset_code,decimal_places) VALUES ('QT2','test','QT_ASSET',2)")
    raw.execute("INSERT INTO company(company_code,name,exchange_id,capital,total_shares,share_price,quote_currency) "
                "VALUES ('QT','Stock','EX',10000,10,200,'QT2')")
    raw.execute("UPDATE company SET share_price=125.555, capital=9000.129 WHERE company_code='QT'")
    assert raw.execute("SELECT share_price, share_price_minor_units, capital FROM company WHERE company_code='QT'").fetchone() == (
        Decimal('125.56'), 12556, Decimal('9000.13'))
    raw.execute("UPDATE company SET share_price_minor_units=5502 WHERE company_code='QT'")
    assert raw.execute("SELECT share_price FROM company WHERE company_code='QT'").fetchone()[0] == Decimal('55.02')
    raw.execute("INSERT INTO market_price_history(asset_code,price,recorded_epoch) VALUES ('QT',200.125,1)")
    assert raw.execute("SELECT price,price_minor_units FROM market_price_history WHERE asset_code='QT'").fetchone() == (
        Decimal('200.13'), 20013)
    raw.execute("UPDATE currencies SET decimal_places=1 WHERE code='QT2'")
    raw.execute("UPDATE market_price_history SET price=111.15 WHERE asset_code='QT'")
    assert raw.execute("SELECT price,price_minor_units FROM market_price_history WHERE asset_code='QT'").fetchone() == (
        Decimal('111.2'), 1112)


def test_feed_endpoint_is_private_and_exposes_only_market_fields(raw, monkeypatch):
    raw.execute("INSERT INTO market_assets(code,name,exchange_id,price,type) VALUES ('QUOTE','test','EX',150,'stock')")
    reader = market_quotes.QuoteReader()
    monkeypatch.setattr(server, "domain", lambda: None)
    monkeypatch.setattr(server, "_quote_cache", server.SingleFlightTTL(0))
    monkeypatch.setattr(market_quotes, "reader", reader)
    monkeypatch.setattr(server, "INTERNAL_TOKEN", "test-key")
    responses = []
    request = SimpleNamespace(path="/internal/market/quotes", headers={},
                              send_json=lambda status, value: responses.append((status, value)))
    try:
        server.Handler.do_GET(request)
        assert responses[-1][0] == 401 and reader._conn is None
        request.headers["x-inazina-internal-token"] = "test-key"
        server.Handler.do_GET(request)
        status, payload = responses[-1]
        assert status == 200 and set(payload) == {"asOf", "quotes"}
        assert all(len(row) == 4 for row in payload["quotes"])
        assert any(row[:3] == ("QUOTE", 150, "active") for row in payload["quotes"])
    finally:
        reader.close()


def test_history_pruning_and_identity(raw):
    assert convert(raw) == {"state": "partitioned"}
    raw.execute("INSERT INTO market_price_history(asset_code,price,recorded_epoch) "
                "SELECT 'Q'||i,i,1 FROM generate_series(1,200) i")
    count, ids, parts = raw.execute("SELECT count(*),count(DISTINCT history_id),count(DISTINCT tableoid) "
                                    "FROM market_price_history WHERE recorded_epoch=1").fetchone()
    assert (count, ids, parts) == (200, 200, 16)
    plan = raw.execute("EXPLAIN SELECT price FROM market_price_history WHERE asset_code='Q1' "
                       "AND recorded_epoch>=1 ORDER BY recorded_epoch DESC LIMIT 1").fetchall()
    assert sum(' on market_price_history_p' in row[0] for row in plan) == 1
    with pytest.raises(psycopg.errors.GeneratedAlways):
        raw.execute("INSERT INTO market_price_history(history_id,asset_code,price,recorded_epoch) VALUES (1,'Q',2,4)")
    assert raw.execute("SELECT count(*) FROM sqlite_master WHERE name LIKE 'market_price_history_p%' AND type='table'").fetchone()[0] == 0


def restore_heap(raw):
    triggers = raw.execute("SELECT pg_get_triggerdef(oid) FROM pg_trigger WHERE tgrelid='market_price_history'::regclass "
                           "AND NOT tgisinternal").fetchall()
    raw.execute("CREATE TABLE old_history (LIKE market_price_history INCLUDING IDENTITY INCLUDING CONSTRAINTS INCLUDING DEFAULTS,"
                "PRIMARY KEY(history_id),UNIQUE(asset_code,recorded_epoch))")
    raw.execute("DROP TABLE market_price_history")
    raw.execute("ALTER TABLE old_history RENAME TO market_price_history")
    raw.execute("ALTER TABLE market_price_history ALTER history_id SET GENERATED BY DEFAULT")
    raw.execute("CREATE INDEX idx_market_price_history_epoch ON market_price_history(recorded_epoch NULLS FIRST)")
    for (ddl,) in triggers:
        raw.execute(ddl)
    raw.execute("INSERT INTO market_price_history(asset_code,price,recorded_epoch) VALUES ('A',111,1),('B',222,1)")
    raw.execute("SELECT setval(pg_get_serial_sequence('market_price_history','history_id'),42)")


def test_existing_history_conversion_and_rollback(raw):
    restore_heap(raw)
    before = raw.execute("SELECT * FROM market_price_history ORDER BY history_id").fetchall()
    assert convert(raw)["state"] == "preview"
    raw.execute("CREATE VIEW depends_on_history AS SELECT * FROM market_price_history")
    with pytest.raises(psycopg.errors.DependentObjectsStillExist):
        convert(raw, apply=True)
    assert raw.execute("SELECT * FROM depends_on_history ORDER BY history_id").fetchall() == before
    raw.execute("DROP VIEW depends_on_history")
    assert convert(raw, apply=True)["rows"] == 2
    assert convert(raw, apply=True)["state"] == "partitioned"
    assert raw.execute("SELECT * FROM market_price_history ORDER BY history_id").fetchall() == before
    assert raw.execute("INSERT INTO market_price_history(asset_code,price,recorded_epoch) VALUES ('A',133,2) "
                       "RETURNING history_id,price_minor_units").fetchone() == (43, 133)
    raw.execute("INSERT INTO market_price_history(asset_code,price,recorded_epoch) VALUES ('A',144,2) "
                "ON CONFLICT(asset_code,recorded_epoch) DO UPDATE SET price=excluded.price")
    assert raw.execute("SELECT price,price_minor_units FROM market_price_history WHERE recorded_epoch=2").fetchone() == (144, 144)
