import argparse
import os
import pathlib
import re
import subprocess

import psycopg

parser = argparse.ArgumentParser(
    description="Copy INAZINA to a fresh, private staging schema"
)
parser.add_argument("--rehearse-socket", type=pathlib.Path)
parser.add_argument("--supabase", action="store_true")
args = parser.parse_args()
if bool(args.rehearse_socket) == args.supabase:
    parser.error("Choose exactly one of --rehearse-socket or --supabase")


def destination():
    if args.rehearse_socket:
        return psycopg.connect(
            host=str(args.rehearse_socket.resolve()), dbname="postgres"
        )
    password = os.getenv("INAZINA_SUPABASE_DB_PASSWORD") or next(
        (
            l.split("=", 1)[1].strip().strip('"').strip("'")
            for l in pathlib.Path(".env").read_text().splitlines()
            if l.startswith("INAZINA_SUPABASE_DB_PASSWORD=")
        ),
        None,
    )
    if not password:
        raise SystemExit("Missing INAZINA_SUPABASE_DB_PASSWORD")
    return psycopg.connect(
        host="aws-1-ap-northeast-2.pooler.supabase.com",
        user="postgres.juelencgvcznegbwkgng",
        dbname="postgres",
        password=password,
        sslrootcert="supabase/prod-ca-2021.crt",
        sslmode="verify-full",
        connect_timeout=10,
    )


d = next(
    l.split("=", 1)[1].strip().strip('"').strip("'")
    for l in pathlib.Path(".env").read_text().splitlines()
    if l.startswith("INAZINA_PG_DSN=")
)


def dump(section, snapshot):
    info = psycopg.conninfo.conninfo_to_dict(d)
    env = os.environ.copy()
    env.pop("INAZINA_SUPABASE_DB_PASSWORD", None)
    if "password" in info:
        env["PGPASSWORD"] = info.pop("password")
    raw = subprocess.check_output(
        [
            "pg_dump",
            "--no-owner",
            "--no-acl",
            "--no-comments",
            "--no-security-labels",
            "-n",
            "public",
            "--section=" + section,
            "--snapshot=" + snapshot,
            "-d",
            psycopg.conninfo.make_conninfo(**info),
        ],
        env=env,
        text=True,
    )
    sql = "\n".join(
        x
        for x in raw.splitlines()
        if not x.startswith(
            (
                "\\",
                "--",
                "SET ",
                "SELECT pg_catalog.set_config",
                "CREATE SCHEMA public;",
            )
        )
    )
    return (
        re.sub(r"\bpublic\.", "inazina_live.", sql)
        .replace("'public'::regnamespace", "'inazina_live'::regnamespace")
        .replace("= 'public'", "= 'inazina_live'")
    )


from psycopg import sql

with psycopg.connect(d) as src, destination() as dst:
    src.execute("set transaction isolation level repeatable read, read only")
    snap = src.execute("select pg_export_snapshot()").fetchone()[0]
    dst.execute("create schema inazina_live")
    dst.execute("revoke all on schema inazina_live from public")
    dst.execute("set local check_function_bodies=off")
    dst.execute("set local search_path=inazina_live")
    dst.execute("set local statement_timeout='10min'")
    dst.execute(dump("pre-data", snap))
    tables = src.execute(
        "select relname from pg_class where relnamespace='public'::regnamespace and relkind='r' order by pg_table_size(oid) desc"
    ).fetchall()
    print("tables", len(tables), flush=True)
    total = 0
    for i, (name,) in enumerate(tables):
        cols = src.execute(
            "select attname from pg_attribute where attrelid=%s::regclass and attnum>0 and not attisdropped and attgenerated='' order by attnum",
            ("public." + name,),
        ).fetchall()
        identifiers = (
            sql.Identifier(name),
            sql.SQL(",").join(sql.Identifier(x[0]) for x in cols),
        )
        with src.cursor() as a, dst.cursor() as b:
            with (
                a.copy(
                    sql.SQL("copy public.{} ({}) to stdout").format(*identifiers)
                ) as reader,
                b.copy(
                    sql.SQL("copy inazina_live.{} ({}) from stdin").format(*identifiers)
                ) as writer,
            ):
                buf = bytearray()
                for row in reader:
                    buf.extend(row)
                    if len(buf) > 262144:
                        writer.write(bytes(buf))
                        buf.clear()
                if buf:
                    writer.write(bytes(buf))
            if a.rowcount != b.rowcount:
                raise ValueError(name, a.rowcount, b.rowcount)
            total += a.rowcount
            if i % 40 == 0:
                print(i, name, total, flush=True)
    seq = src.execute(
        "select relname from pg_class where relnamespace='public'::regnamespace and relkind='S'"
    ).fetchall()
    for (n,) in seq:
        v, called = src.execute(
            sql.SQL("select last_value,is_called from public.{}").format(
                sql.Identifier(n)
            )
        ).fetchone()
        dst.execute("select setval(%s,%s,%s)", ("inazina_live." + n, v, called))
    print("restoring indexes", total, flush=True)
    dst.execute(dump("post-data", snap))
    dst.execute(
        ";".join(
            sql.SQL("alter table inazina_live.{} enable row level security")
            .format(sql.Identifier(n))
            .as_string(dst)
            for (n,) in tables
        )
    )
    dst.execute("revoke all on all functions in schema inazina_live from public")
    if args.supabase:
        dst.execute("revoke all on schema inazina_live from anon,authenticated")
        dst.execute(
            "revoke all on all tables in schema inazina_live from anon,authenticated"
        )
        dst.execute(
            "revoke all on all functions in schema inazina_live from anon,authenticated"
        )
    if dst.execute(
        "select count(*) from pg_tables where schemaname='inazina_live' and rowsecurity"
    ).fetchone()[0] != len(tables):
        raise ValueError("RLS mismatch")
    print("verified", total, len(seq), flush=True)
print("committed", dst.closed)
