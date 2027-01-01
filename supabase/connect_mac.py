"""Configure one Mac for the existing Supabase snapshot without retaining the admin password."""

import getpass
import os
import secrets
import tempfile
from pathlib import Path
from urllib.parse import quote

import psycopg
from psycopg import sql

REF = "juelencgvcznegbwkgng"
HOST = "aws-1-ap-northeast-2.pooler.supabase.com"
ROLE = "inazina_mac"
CA = Path(__file__).with_name("prod-ca-2021.crt").resolve()


def provision(db, password):
    db.execute("SELECT 1 FROM inazina_live.users LIMIT 1")
    # No membership in the owner role, no CREATE privilege, no access via the public Data API.
    db.execute(
        sql.SQL("CREATE ROLE inazina_mac LOGIN PASSWORD {}").format(
            sql.Literal(
                db.pgconn.encrypt_password(
                    password.encode(), ROLE.encode(), b"scram-sha-256"
                ).decode()
            )
        )
    )
    db.execute("ALTER ROLE inazina_mac SET search_path = inazina_live")
    db.execute("GRANT USAGE ON SCHEMA inazina_live TO inazina_mac")
    db.execute(
        "GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA inazina_live TO inazina_mac"
    )
    db.execute(
        "GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA inazina_live TO inazina_mac"
    )
    db.execute("GRANT EXECUTE ON ALL FUNCTIONS IN SCHEMA inazina_live TO inazina_mac")
    db.execute("""
        DO $policies$
        DECLARE t record;
        BEGIN
          FOR t IN SELECT tablename FROM pg_tables WHERE schemaname='inazina_live' LOOP
            EXECUTE format('CREATE POLICY mac_backend ON inazina_live.%I FOR ALL TO inazina_mac USING (true) WITH CHECK (true)', t.tablename);
          END LOOP;
        END $policies$;
    """)


def save(path, data):
    with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as out:
        out.write(data)
    os.replace(out.name, path)


def main():
    env = Path(".env")
    original = env.read_text()
    private = Path(".git/inazina-copy")
    private.mkdir(mode=0o700, exist_ok=True)
    pending = private / "mac.dsn"
    if not pending.exists():
        admin = getpass.getpass("INAZINA Supabase DB 비밀번호 (저장하지 않음) > ")
        if not admin:
            raise SystemExit("취소했습니다.")
        password = secrets.token_hex(32)
        dsn = f"postgresql://{ROLE}.{REF}:{password}@{HOST}:6543/postgres?sslmode=verify-full&sslrootcert={quote(str(CA))}&connect_timeout=15"
        with psycopg.connect(
            host=HOST,
            dbname="postgres",
            user=f"postgres.{REF}",
            password=admin,
            sslmode="verify-full",
            sslrootcert=str(CA),
            connect_timeout=15,
        ) as db:
            provision(db, password)
            save(pending, dsn)
    dsn = pending.read_text()
    with psycopg.connect(dsn) as db:
        schema, role, count = db.execute(
            "select current_schema(),current_user,(select count(*) from users)"
        ).fetchone()
        if schema != "inazina_live" or role != ROLE or not count:
            raise SystemExit(
                "접속 계정 또는 스키마 확인 실패. .env는 변경하지 않았습니다."
            )
    if env.read_text() != original:
        raise SystemExit(".env 변경 감지. 다시 실행하세요.")
    settings = {
        "INAZINA_PG_DSN": dsn,
        "INAZINA_DB_BACKEND": "postgres",
        "INAZINA_PG_SCHEMA_SYNC": "0",
    }
    lines = [
        line
        for line in original.splitlines()
        if line.split("=", 1)[0].strip() not in settings
    ]
    old = private / "local-db.env"
    if not old.exists():
        save(
            old,
            "".join(
                line + "\n"
                for line in original.splitlines()
                if line.split("=", 1)[0].strip() in settings
            ),
        )
    save(env, "\n".join(lines + [f"{k}='{v}'" for k, v in settings.items()]) + "\n")
    print(f"Supabase 연결 확인 완료 (회원 {count}명). 다음 서버 시작부터 적용됩니다.")


if __name__ == "__main__":
    try:
        main()
    except psycopg.Error as exc:
        raise SystemExit(
            f"연결 실패 ({type(exc).__name__}). .env는 변경되지 않았습니다."
        ) from None
