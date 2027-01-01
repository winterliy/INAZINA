"""Emit the initial INAZINA database migration for an empty Supabase project."""
from pathlib import Path

source = Path(__file__).resolve().parents[1] / "database" / "postgres"
print("""CREATE SCHEMA inazina;
REVOKE ALL ON SCHEMA inazina FROM PUBLIC, anon, authenticated;
SET LOCAL search_path = inazina;
""")
for name in ("schema", "triggers", "compat", "account_kinds"):
    sql = (source / f"{name}.sql").read_text(encoding="utf-8")
    if name == "compat":
        sql = sql.replace("'public'", "'inazina'")
    print(sql)
print("""
REVOKE ALL ON ALL TABLES IN SCHEMA inazina FROM PUBLIC, anon, authenticated;
REVOKE ALL ON ALL SEQUENCES IN SCHEMA inazina FROM PUBLIC, anon, authenticated;
REVOKE ALL ON ALL FUNCTIONS IN SCHEMA inazina FROM PUBLIC, anon, authenticated;
DO $lock$
DECLARE r record;
BEGIN
  FOR r IN SELECT tablename FROM pg_tables WHERE schemaname = 'inazina' LOOP
    EXECUTE format('ALTER TABLE inazina.%I ENABLE ROW LEVEL SECURITY', r.tablename);
  END LOOP;
END $lock$;
""")
