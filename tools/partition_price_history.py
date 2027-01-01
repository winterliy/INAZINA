"""Preview the history conversion. Pass --apply only in a backed-up maintenance window."""
import argparse
import os
from pathlib import Path

import psycopg
from psycopg import sql

if __package__:
    from .build_postgres_schema import history_partitions
else:
    from build_postgres_schema import history_partitions


def convert(conn, *, apply=False):
    """Copy the old heap atomically. Refuse dependencies or nonstandard security settings."""
    with conn.transaction():
        conn.execute("SET LOCAL search_path = public, pg_catalog")
        conn.execute("SET LOCAL lock_timeout = '3s'")
        if apply:
            conn.execute("LOCK TABLE market_price_history IN ACCESS EXCLUSIVE MODE")
        kind, supported, size = conn.execute(
            "SELECT relkind, relowner=current_user::regrole AND relacl IS NULL AND NOT relrowsecurity "
            "AND NOT relispartition AND relpersistence='p', pg_total_relation_size(oid) "
            "FROM pg_class WHERE oid='market_price_history'::regclass"
        ).fetchone()
        if kind == "p":
            return {"state": "partitioned"}
        if kind != "r" or not supported:
            raise ValueError("unexpected owner, grants, RLS or relation type")
        indexes = conn.execute(
            "SELECT indexdef FROM pg_indexes WHERE schemaname='public' AND tablename='market_price_history'"
        ).fetchall()
        shapes = {row[0].split(" USING btree ")[-1] for row in indexes}
        if len(indexes) != 3 or shapes != {"(history_id)", "(asset_code, recorded_epoch)", "(recorded_epoch NULLS FIRST)"}:
            raise ValueError("custom indexes require a reviewed migration")
        if conn.execute(
            "SELECT 1 FROM pg_constraint WHERE conrelid='market_price_history'::regclass AND contype NOT IN ('p','u','c','n') "
            "UNION ALL SELECT 1 FROM pg_attribute WHERE attrelid='market_price_history'::regclass AND attacl IS NOT NULL"
        ).fetchone():
            raise ValueError("custom constraints or grants require a reviewed migration")
        triggers = conn.execute(
            "SELECT pg_get_triggerdef(oid), tgenabled FROM pg_trigger "
            "WHERE tgrelid='market_price_history'::regclass AND NOT tgisinternal"
        ).fetchall()
        if any(enabled != "O" for _, enabled in triggers):
            raise ValueError("custom trigger modes require a reviewed migration")
        if not apply:
            return {"state": "preview", "heap_and_indexes_bytes": size, "triggers": len(triggers)}
        seq = conn.execute("SELECT pg_get_serial_sequence('market_price_history','history_id')::regclass::oid").fetchone()[0]
        schema, name = conn.execute(
            "SELECT relnamespace::regnamespace::text,relname FROM pg_class WHERE oid=%s", (seq,)
        ).fetchone()
        last, used = conn.execute(sql.SQL("SELECT last_value,is_called FROM {}").format(sql.Identifier(schema, name))).fetchone()
        conn.execute("CREATE TABLE history_partition_stage ("
                     "LIKE market_price_history INCLUDING DEFAULTS INCLUDING IDENTITY INCLUDING CONSTRAINTS INCLUDING COMMENTS, "
                     "PRIMARY KEY(history_id,asset_code), UNIQUE(asset_code,recorded_epoch)) PARTITION BY HASH(asset_code)")
        conn.execute("ALTER TABLE history_partition_stage ALTER COLUMN history_id SET GENERATED ALWAYS")
        for ddl in history_partitions("history_partition_stage"):
            conn.execute(ddl)
        # Copy stored amounts verbatim before attaching the normalizers. Nothing
        # can write the source while it is locked. RESTRICT protects dependents.
        rows = conn.execute("INSERT INTO history_partition_stage OVERRIDING SYSTEM VALUE "
                            "SELECT * FROM market_price_history").rowcount
        mismatch = conn.execute(
            "SELECT 1 FROM market_price_history a LEFT JOIN history_partition_stage b "
            "USING (asset_code,recorded_epoch) WHERE a.* IS DISTINCT FROM b.* LIMIT 1"
        ).fetchone()
        if mismatch or rows != conn.execute("SELECT COUNT(*) FROM market_price_history").fetchone()[0]:
            raise RuntimeError("copy verification failed")
        conn.execute("SELECT setval(pg_get_serial_sequence('history_partition_stage','history_id'),"
                     "GREATEST(%s, COALESCE(MAX(history_id),0)+1),false) FROM history_partition_stage", (last + int(used),))
        conn.execute("DROP TABLE market_price_history RESTRICT")
        conn.execute("ALTER TABLE history_partition_stage RENAME TO market_price_history")
        conn.execute("CREATE INDEX idx_market_price_history_epoch ON market_price_history(recorded_epoch NULLS FIRST)")
        for ddl, _ in triggers:
            conn.execute(ddl)
        compat = Path(__file__).resolve().parents[1] / "database" / "postgres" / "compat.sql"
        conn.execute(compat.read_text().split(";", 1)[0])
        conn.execute("ANALYZE market_price_history")
        return {"state": "converted", "rows": rows, "triggers": len(triggers)}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    with psycopg.connect(os.environ["INAZINA_PG_DSN"], autocommit=True) as db:
        print(convert(db, apply=args.apply))
