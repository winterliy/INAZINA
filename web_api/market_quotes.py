"""One read-only PostgreSQL snapshot for the public HTS price feed."""
import asyncio
import atexit
import threading
import time

import psycopg

from database import pg_backend
from functions.exact_money import json_amount


# Same precedence and visibility as server._quote_row. No user-specific data.
READS = (
    "SELECT code,price,status,quote_currency FROM market_assets WHERE status IN ('active','suspended')",
    "SELECT company_code,share_price,trading_status,quote_currency FROM company WHERE status='active'",
    "SELECT product_code,unit_price,status,quote_currency FROM investment WHERE status='active'",
    "SELECT product_code,market_price,status,quote_currency FROM treasury_bond_products WHERE status='active'",
)


class QuoteReader:
    """Reuse one async session and its event loop across the HTTP server's threads."""

    def __init__(self):
        self._lock = threading.Lock()
        self._runner = None
        self._conn = None
        self._dsn = None

    async def _read(self, dsn):
        if self._conn is None or self._conn.closed or dsn != self._dsn:
            if self._conn is not None:
                await self._conn.close()
            self._conn = await psycopg.AsyncConnection.connect(
                dsn, autocommit=True, connect_timeout=2, application_name="hts_quotes",
                options="-c default_transaction_read_only=on -c statement_timeout=1800",
            )
            self._dsn = dsn
        conn = self._conn
        try:
            # Enqueue the four independent reads before waiting for any rows.
            # A failed batch is discarded wholesale, never partly published.
            async with conn.pipeline():
                await conn.execute("BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY")
                cursors = [await conn.execute(query) for query in READS]
                await conn.execute("COMMIT")
            rows = {}
            for cursor in cursors:
                for code, price, status, currency in await cursor.fetchall():
                    if code not in rows:
                        rows[code] = (code, json_amount(price), status, currency)
            return {"quotes": list(rows.values()), "asOf": int(time.time())}
        except BaseException:
            await conn.close()
            raise

    def read(self):
        with self._lock:
            if self._runner is None:
                self._runner = asyncio.Runner()
            return self._runner.run(self._read(pg_backend.dsn()))

    def close(self):
        with self._lock:
            if self._runner is not None:
                if self._conn is not None:
                    self._runner.run(self._conn.close())
                    self._conn = None
                self._runner.close()
                self._runner = None


reader = QuoteReader()
atexit.register(reader.close)
