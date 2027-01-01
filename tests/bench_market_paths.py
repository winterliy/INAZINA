"""Opt-in synthetic PostgreSQL benchmark. Run with pytest -q -s tests/bench_market_paths.py."""

import hashlib
import math
import random
import statistics
import time

import pytest

from database import DatabaseManager, pg_backend
from database.db_manager import DBManager
from managers.market_manager import MarketManager
from web_api import server
from web_api.market_quotes import QuoteReader


@pytest.fixture
def market_db(tmp_path, monkeypatch):
    monkeypatch.setattr(DBManager, "database_dir", tmp_path)
    db = DatabaseManager()
    try:
        if not pg_backend.dsn().startswith("postgresql:///inazina_test_"):
            raise RuntimeError("This benchmark requires the disposable PostgreSQL fixture in tests/conftest.py")
        db.users.create_user("admin", "Administrator", "Nac", 1000000, role="admin")
        with db.atomic() as conn:
            conn.executemany(
                "INSERT INTO company(company_code,name,industry,capital,total_shares,share_price,max_shareholder_id,exchange_id) "
                "VALUES (?,?,'Industry',100000,1000,?,'admin',?)",
                [(f"CO{i:04d}", f"Company {i}", 100000 + i, f"EX{i % 4}") for i in range(200)],
            )
        yield db
    finally:
        db.close()


def _report(label, times):
    p95 = sorted(times)[math.ceil(len(times) * .95) - 1]
    print(f"{label} ({len(times)} samples)  median {statistics.median(times):.3f} ms  p95 {p95:.3f} ms")


def test_tick(market_db):
    market = MarketManager(market_db)
    market.replace_stock_values({f"CO{i:04d}": 105000 + i for i in range(200)})
    samples = []
    state = random.getstate()
    try:
        for step in range(93):
            random.seed(42 + step)
            start = time.perf_counter()
            market.update_prices(now=1795200000 + step)
            if step >= 3:
                samples.append(1000 * (time.perf_counter() - start))
    finally:
        random.setstate(state)
    _report("tick", samples)
    with market_db.readonly() as conn:
        for table in ("company", "market_price_history", "market_price_anchor", "market_simulation_state",
                      "market_auto_targets", "market_auto_target_history", "market_factor_state",
                      "market_exchange_index_history", "market_exchange_index_components"):
            fields = "company_code,share_price,trading_status" if table == "company" else "*"
            rows = sorted(repr(tuple(row)) for row in conn.execute(f"SELECT {fields} FROM {table}"))
            if table == "market_price_history":
                assert len(rows) == 93 * 200, "a skipped tick invalidates the timings"
            digest = hashlib.sha256("\n".join(rows).encode()).hexdigest()[:14]
            print(table, len(rows), digest)


def test_web_reads(market_db, monkeypatch):
    # The application is already initialized. Exclude HTTP and JSON encoding.
    monkeypatch.setattr(server, "domain", lambda: None)
    now = int(time.time())
    with market_db.atomic() as conn:
        conn.executemany(
            "INSERT INTO market_price_history(asset_code,price,recorded_epoch) VALUES (?,?,?)",
            [(f"CO{i:04d}", 100000 + i, now - 7500) for i in range(200)]
            + [("CO0001", 99000 + i % 5, now - 5100 + i) for i in range(5000)],
        )
        conn.executemany(
            "INSERT INTO market_trade_history(asset_code,side,quantity,price,recorded_epoch) VALUES (?,'buy',1,?,?)",
            [(f"CO{i % 200:04d}", 100000 + i, now - 1000 + i) for i in range(1000)],
        )
    for read, args in ((server.book, ("CO0001",)), (server.chart, ("CO0001", "1d")),
                       (server.instrument_quote, ("CO0001",)), (server.instruments, ())):
        assert read(*args) is not None
        samples = []
        for _ in range(30):
            start = time.perf_counter()
            result = read(*args)
            samples.append(1000 * (time.perf_counter() - start))
            assert result is not None
        _report(read.__name__, samples)


def test_shared_quotes(market_db, monkeypatch):
    """50 viewers asking for 50 different symbols in the same market second."""
    monkeypatch.setattr(server, "domain", lambda: None)
    codes = [f"CO{i:04d}" for i in range(50)]
    reader = QuoteReader()
    single, shared = [], []
    try:
        for i in range(31):
            start = time.perf_counter()
            requested = [server.instrument_quote(code) for code in codes]
            mid = time.perf_counter()
            snapshot = {code: (price, status, currency) for code, price, status, currency in reader.read()["quotes"]}
            end = time.perf_counter()
            if i:
                single.append(1000 * (mid - start))
                shared.append(1000 * (end - mid))
            for item in requested:
                assert snapshot[item["code"]] == (item["price"], item["status"], item["quoteCurrency"])
    finally:
        reader.close()
    _report("50 direct quote reads", single)
    _report("one 200-company snapshot", shared)


def test_quote_trigger_cost(market_db):
    """PostgreSQL execution and trigger time with actual writes in a disposable DB."""
    import psycopg
    with psycopg.connect(pg_backend.dsn()) as conn:
        for label, query in (
            ("company", "UPDATE company SET share_price=share_price+1 WHERE company_code LIKE 'CO%'"),
            ("history", "INSERT INTO market_price_history(asset_code,price,recorded_epoch) "
                        "SELECT company_code,share_price,%s FROM company WHERE company_code LIKE 'CO%'"),
        ):
            totals, triggers = [], []
            for i in range(31):
                plan = conn.execute("EXPLAIN (ANALYZE, FORMAT JSON) " + query.replace("CO%", "CO%%"),
                                    (i,) if label == "history" else ()).fetchone()[0][0]
                if i:
                    totals.append(plan["Execution Time"])
                    triggers.append(sum(t["Time"] for t in plan["Triggers"]))
            _report(label + " execution", totals)
            _report(label + " triggers", triggers)
