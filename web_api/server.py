"""Private, read-only HTTP adapter for the existing SQLite database."""

import atexit
import hmac
import functools
import hashlib
import json
import logging
import math
import os
import re
import secrets
import shlex
import sqlite3
import sys
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlsplit, parse_qs, unquote

ROOT = Path(__file__).resolve().parents[1]
DATABASE = Path(os.environ.get("INAZINA_DB_PATH", ROOT / "database" / "inazina.db")).resolve()
INTERNAL_TOKEN = os.environ.get("INAZINA_INTERNAL_TOKEN", "")
PORT = int(os.environ.get("INAZINA_PYTHON_PORT", "4313"))
MAX_HTTP_THREADS = max(1, min(int(os.environ.get("INAZINA_MAX_HTTP_THREADS", "16")), 64))
sys.path.insert(0, str(ROOT))
from functions.admin_access import BOOTSTRAP_ADMIN_IDS, bootstrap_admin_ids   # one definition shared with the bot (INAZINA_BOOTSTRAP_ADMIN_IDS)
from database.unified import sql as unified_sql, UnifiedConnection
from database.pool import pooled
from functions.exact_money import native_value
from decimal import Decimal
from database.user_db import TREASURY_USER_ID, citizen_filter
from functions.dr_pricing import (
    DEVIATION_ALERT_THRESHOLD_PERCENT as DR_REFERENCE_DEVIATION_ALERT_PERCENT,
    reference_metrics as dr_reference_metrics,
)
from functions.admin_audit import record_admin_audit
from functions.performance import log_slow
from web_api import admin_logins, board, documents, governance, market_quotes
from functions.time_utils import validate_epoch
_domain = None
_domain_lock = threading.Lock()


class SingleFlightTTL:
    """Coalesce identical concurrent reads and briefly reuse their result."""

    def __init__(self, ttl_seconds=0.25):
        self.ttl_seconds = max(0.0, float(ttl_seconds))
        self._condition = threading.Condition()
        self._values = {}
        self._inflight = set()

    def get(self, key, loader):
        while True:
            with self._condition:
                cached = self._values.get(key)
                now = time.monotonic()
                if cached is not None and cached[0] > now:
                    return cached[1]
                if key not in self._inflight:
                    self._inflight.add(key)
                    break
                self._condition.wait()
        try:
            value = loader()
        except BaseException:
            with self._condition:
                self._inflight.discard(key)
                self._condition.notify_all()
            raise
        with self._condition:
            self._values[key] = (time.monotonic() + self.ttl_seconds, value)
            self._inflight.discard(key)
            self._condition.notify_all()
        return value

    def invalidate(self, *keys):
        with self._condition:
            if not keys:
                self._values.clear()
            for key in keys:
                self._values.pop(key, None)


_read_cache = SingleFlightTTL(float(os.environ.get("INAZINA_READ_CACHE_SECONDS", "0.25")))
_quote_cache = SingleFlightTTL(0.1)
_organization_graph_cache = SingleFlightTTL(1.5)


class BoundedThreadingHTTPServer(ThreadingHTTPServer):
    """Thread-per-request server with backpressure instead of unbounded threads."""

    # The default listen backlog (5) refused bursts: one HTS page load sends ~30
    # requests at once, and refused connects only retry after a back-off.
    request_queue_size = 128

    def __init__(self, server_address, request_handler_class, max_threads=MAX_HTTP_THREADS):
        self._request_slots = threading.BoundedSemaphore(max_threads)
        super().__init__(server_address, request_handler_class)

    def process_request(self, request, client_address):
        self._request_slots.acquire()
        try:
            super().process_request(request, client_address)
        except BaseException:
            self._request_slots.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._request_slots.release()


def _open_connection(readonly):
    from database import pg_backend
    if pg_backend.enabled():
        connection = pg_backend.connect(readonly=readonly)
        connection.legacy_aliases = False
        connection.row_factory = sqlite3.Row
        return connection
    uri = DATABASE.as_uri() + ("?mode=ro" if readonly else "")
    connection = sqlite3.connect(uri, uri=True, timeout=2, factory=UnifiedConnection,
                                 check_same_thread=False)
    connection.legacy_aliases = False
    connection.row_factory = sqlite3.Row
    connection.create_function("base_currency_code", 0, lambda: _configured_base_currency(connection))
    from database.exact_cost_basis import register
    register(connection)
    connection.execute("PRAGMA query_only=ON" if readonly else "PRAGMA foreign_keys=ON")
    return connection


def _pool_target():
    from database import pg_backend
    return pg_backend.dsn() if pg_backend.enabled() else DATABASE


@contextmanager
def connect_readonly():
    with pooled("web_api.read", _pool_target(), lambda: _open_connection(True), readonly=True) as connection:
        yield connection


class LegacyNames:
    """A connection view for the shared managers: their SQL still writes product./assets./users.
    schema prefixes, which this drops as their own UnifiedConnection does. The server's own queries
    keep plain connections, where ``users.user_id`` is a real table-qualified column."""

    def __init__(self, connection):
        self._connection = connection

    def execute(self, statement, parameters=()):
        return self._connection.execute(unified_sql(statement), parameters)

    def executemany(self, statement, parameters):
        return self._connection.executemany(unified_sql(statement), parameters)

    def __getattr__(self, name):
        return getattr(self._connection, name)


_WRITE_ACTIONS = frozenset({
    sqlite3.SQLITE_INSERT, sqlite3.SQLITE_UPDATE, sqlite3.SQLITE_DELETE,
    sqlite3.SQLITE_CREATE_INDEX, sqlite3.SQLITE_CREATE_TABLE,
    sqlite3.SQLITE_CREATE_TEMP_INDEX, sqlite3.SQLITE_CREATE_TEMP_TABLE,
    sqlite3.SQLITE_CREATE_TEMP_TRIGGER, sqlite3.SQLITE_CREATE_TEMP_VIEW,
    sqlite3.SQLITE_CREATE_TRIGGER, sqlite3.SQLITE_CREATE_VIEW,
    sqlite3.SQLITE_DROP_INDEX, sqlite3.SQLITE_DROP_TABLE,
    sqlite3.SQLITE_DROP_TEMP_INDEX, sqlite3.SQLITE_DROP_TEMP_TABLE,
    sqlite3.SQLITE_DROP_TEMP_TRIGGER, sqlite3.SQLITE_DROP_TEMP_VIEW,
    sqlite3.SQLITE_DROP_TRIGGER, sqlite3.SQLITE_DROP_VIEW,
    sqlite3.SQLITE_ALTER_TABLE, sqlite3.SQLITE_REINDEX,
})


@contextmanager
def connect_db(timeout=2):
    write_lock = None

    def serialize_writes(action, arg1, arg2, database_name, trigger_name):
        nonlocal write_lock
        if action in _WRITE_ACTIONS and write_lock is None:
            from database.db_manager import DBManager
            lock = DBManager._lock_for_path(DATABASE)
            wait_started = time.perf_counter()
            lock.acquire()
            write_lock = lock
            wait_ms = (time.perf_counter() - wait_started) * 1000
            if wait_ms >= 100:
                logging.getLogger("inazina.performance").warning(
                    "sqlite_process_lock_wait %.1f ms source=web_api", wait_ms
                )
        return sqlite3.SQLITE_OK

    try:
        with pooled("web_api.write", _pool_target(), lambda: _open_connection(False), readonly=False) as connection:
            connection.execute(f"PRAGMA busy_timeout={max(1, int(timeout * 1000))}")
            connection.set_authorizer(serialize_writes)
            with connection:
                yield connection
    finally:
        if write_lock is not None:
            write_lock.release()


def _configured_base_currency(connection):
    try:
        row = connection.execute(
            "SELECT base_currency_code FROM currency_system_settings WHERE singleton_id=1"
        ).fetchone()
    except sqlite3.Error:
        return None
    return str(row[0]).upper() if row and row[0] else None


# An administrator signed in as a country or company account ($login on the web): the API
# passes the administrator's ID with each request of that session. Set per request thread.
_DELEGATION = threading.local()
_REQUEST = threading.local()  # the path being served, so identity() can hold members who have not agreed to a revised document


class ConsentRequired(Exception):
    """A member who was asked to agree to an unfavourable revision (now in force) has not yet: only agreeing, leaving or the session stay open."""
DELEGABLE_ROLES = {"nation", "company"}


def delegated_by():
    return getattr(_DELEGATION, "by", "") or ""


def identity(user_id):
    by = delegated_by()
    if by and by != user_id:
        admin = identity_for(by)
        target = identity_for(user_id, require_credential=False)
        if not admin or admin["role"] != "admin" or not target or target["role"] not in DELEGABLE_ROLES:
            return None
        # The session lives on the administrator's credential: a password change ends it.
        return {**target, "authVersion": admin["authVersion"], "delegatedBy": admin["userId"], "delegatedByName": admin["nickname"],
                "consentRequired": []}  # an administrator acting as the member is never held for the member's consent
    user = identity_for(user_id)
    if user and user["consentRequired"]:
        from managers.document_consent import DocumentConsent
        if not DocumentConsent.path_is_exempt(getattr(_REQUEST, "path", "")):
            raise ConsentRequired()
    return user


def identity_for(user_id, require_credential=True):
    with connect_readonly() as connection:
        row = connection.execute(
            "SELECT user_id,nickname,nationality,cash,credit_score,status,role "
            "FROM users WHERE user_id=?",
            (user_id,),
        ).fetchone()
        auth_table = connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='web_auth_credentials'"
        ).fetchone()
        credential = connection.execute(
            "SELECT auth_version FROM web_auth_credentials WHERE user_id=?", (user_id,),
        ).fetchone() if auth_table else None
        currency = connection.execute(
            "SELECT currency_code FROM country_currencies WHERE nationality=?", (row["nationality"],),
        ).fetchone() if row else None
        base_currency = _configured_base_currency(connection)
        from managers.document_consent import DocumentConsent
        held = DocumentConsent.outstanding(connection, user_id) if row and str(row["role"] or "user").lower() == "user" else []
    if (not row or row["status"] not in {"active", "nation"} or
            (require_credential and auth_table and credential is None)):
        return None
    role = "admin" if user_id in BOOTSTRAP_ADMIN_IDS else str(row["role"] or "user").strip().lower()
    if role not in {"admin", "user", "nation", "company"}:
        role = "user"
    return {
        "userId": str(row["user_id"]),
        "nickname": str(row["nickname"] or row["user_id"]),
        "nationality": str(row["nationality"] or ""),
        "currency": str(currency[0]) if currency else str(base_currency or ""),
        "cash": int(row["cash"] or 0),
        "creditScore": int(row["credit_score"] or 0),
        "role": role,
        "authVersion": int(credential[0]) if credential else 0,
        "consentRequired": [{"campaignId": item["campaign_id"], "documentId": item["document_id"], "title": item["title"],
                             "summary": item["summary"], "effectiveEpoch": item["effective_epoch"]} for item in held],
    }


def trading_user_id(user_id):
    with connect_readonly() as connection:
        country = connection.execute(
            "SELECT u.nationality FROM users u JOIN country_currencies c ON c.nationality=u.user_id "
            "WHERE u.user_id=? AND u.nationality=u.user_id AND u.status='active'",
            (user_id,),
        ).fetchone()
        # A country account trades with its own country's treasury.
        treasury = _country_treasury(connection, country[0]) if country else None
    return treasury or user_id


def _country_treasury(connection, nationality):
    has_table = connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='country_treasuries'"
    ).fetchone()
    row = connection.execute(
        "SELECT user_id FROM country_treasuries WHERE nationality=?", (nationality,),
    ).fetchone() if has_table else None
    if not row:
        # Before the per-country treasuries existed the shared treasury served its own nationality.
        row = connection.execute(
            "SELECT user_id FROM users WHERE user_id=? AND nationality=?", (TREASURY_USER_ID, nationality),
        ).fetchone()
    return str(row[0]) if row else None


def auth_countries():
    with connect_readonly() as connection:
        rows = connection.execute(
            "SELECT n.nationality AS country_id,c.name AS currency_name,c.code AS currency_code "
            "FROM country_currencies n JOIN currencies c ON c.code=n.currency_code "
            "WHERE c.status='active' ORDER BY n.nationality"
        ).fetchall()
    return [{"countryId": row["country_id"], "currencyName": row["currency_name"],
             "currencyCode": row["currency_code"]} for row in rows]


def password_hash(password, salt):
    return hashlib.scrypt(password.encode("utf-8"), salt=bytes.fromhex(salt),
                          n=2**14, r=8, p=1, dklen=64).hex()


_LOGIN_DUMMY_SALT = "00" * 16  # spent on an unknown id so it costs as much as a real password check


def validate_password(password):
    if (not isinstance(password, str) or not 12 <= len(password) <= 128 or
            not re.search(r"[A-Za-z]", password) or not re.search(r"\d", password)):
        raise ValueError("password_policy")


# ---------------------------------------------------------------------------
# Official site (apps/site): Contact and Report forms, read in the dashboard.
# ---------------------------------------------------------------------------
FEEDBACK_KINDS = {"contact": "문의", "report": "신고"}
FEEDBACK_STATUSES = {"new", "read", "done"}
_board_ready = False
_board_ip_purged = 0.0
_board_init_lock = threading.Lock()
# Board attachments: the API server writes the files here, this service tracks them.
BOARD_FILES_DIR = Path(os.environ.get("INAZINA_BOARD_FILES_DIR", ROOT / "database" / "board_files")).resolve()


@contextmanager
def governance_db():
    """A write connection with the 주주총회 and 회생·파산 tables in place."""
    with connect_db(timeout=10) as connection:
        governance.ensure_tables(connection)
        yield connection


def file_court_case(user, payload):
    """회생·파산 신청: kept with an asset snapshot, and the bot DMs the administrators."""
    trader = trading_user_id(user["userId"])
    try:
        assets = domain().bot.user_mgr.get_total_assets(trader, settle=False)
    except Exception:  # the snapshot is a courtesy for the reviewer; the filing still stands
        assets = {}
    with governance_db() as connection:
        filing_id = governance.file_court(connection, user, payload, dict(assets or {}))
    label = governance.KINDS[payload["kind"]]
    queue_bot_job("relief_request", user["userId"], {"type": label, "name": user["nickname"]})
    return {"filingId": filing_id, "message": f"{label} 신청서 제{filing_id}호가 접수되었습니다. 관리자가 검토합니다."}


def admin_court_decide(actor, filing_id, payload):
    """회생·파산 심리: record the decision, and the bot DMs the applicant.
    인가는 먼저 실제 처리(청산·배당·면책 또는 변제계획 개시)를 하고, 성공해야 상태가 바뀝니다."""
    outcome = ""
    if payload.get("status") == "approved":
        with connect_readonly() as connection:
            row = connection.execute("SELECT * FROM court_filings WHERE filing_id=?", (int(filing_id),)).fetchone()
        if not row:
            raise ValueError("신청을 찾을 수 없습니다.")
        if row["status"] in ("approved", "rejected"):
            raise ValueError("이미 결정된 신청입니다.")
        from managers.insolvency_manager import InsolvencyManager
        filing = dict(row)
        filing["user_id"] = str(row["user_id"])  # 국가 계정을 국고로 바꾸지 않습니다(국고 청산 방지).
        if payload.get("weeks"):
            filing["weeks"] = int(payload["weeks"])
        outcome = InsolvencyManager(domain().bot).approve(actor, filing)
    with governance_db() as connection:
        decided = governance.decide_filing(connection, actor, filing_id, payload)
        if outcome:
            decided["outcome"] = outcome
            note = (decided["note"] + "\n" if decided["note"] else "") + outcome
            connection.execute("UPDATE court_filings SET note=? WHERE filing_id=?", (note, int(filing_id)))
        _audit_db(connection, actor, "court.filing", {"id": int(filing_id), "status": decided["status"], "outcome": outcome})
    queue_bot_job("court_decision", decided["userId"], decided)
    suffix = f" {outcome}." if outcome else ""
    return f"✅ {decided['label']} 신청 제{decided['filingId']}호를 '{decided['statusLabel']}'(으)로 처리했습니다.{suffix} 신청자에게 DM으로 알립니다."


def admin_court_policies():
    from managers import insolvency_manager
    with governance_db() as connection:
        insolvency_manager.ensure_tables(connection)
        return {"items": insolvency_manager.policies(connection), "defaults": insolvency_manager.DEFAULTS}


def admin_court_policy_update(actor, nationality, payload):
    from managers import insolvency_manager
    with governance_db() as connection:
        insolvency_manager.set_policy(connection, actor, nationality, payload.get("values") or {})
        _audit_db(connection, actor, "court.policy", {"nationality": nationality, "values": payload.get("values")})
    return f"✅ {nationality}의 회생·파산 기준을 저장했습니다."


@contextmanager
def board_db():
    """A write connection with the board tables in place.

    At most once an hour it also erases client IPs past their retention period
    (board.IP_RETENTION_SECONDS, as the privacy policy promises).
    """
    global _board_ready, _board_ip_purged
    # Startup market backfills can hold SQLite's writer lock for longer than the
    # normal request timeout. Board initialization is idempotent, so wait for
    # that transaction instead of letting the scheduled-news worker report a
    # transient failure and leave due news unpublished until its next tick.
    with connect_db(timeout=30) as connection:
        if not _board_ready:
            # Requests and the scheduled-news worker can reach this function at
            # once. Serialize the first schema migration, and retry transient
            # SQLite contention from the bot process sharing the same database.
            with _board_init_lock:
                if not _board_ready:
                    for attempt in range(4):
                        try:
                            board.ensure_tables(connection)
                            _board_ready = True
                            break
                        except sqlite3.OperationalError as exc:
                            connection.rollback()
                            locked = "locked" in str(exc).lower() or "busy" in str(exc).lower()
                            if not locked or attempt == 3:
                                raise
                            delay = 0.25 * (2 ** attempt)
                            logging.getLogger("inazina.board").warning(
                                "board schema initialization is waiting for SQLite (%d/4)", attempt + 1
                            )
                            time.sleep(delay)
        if time.time() - _board_ip_purged >= 3600:
            board.purge_expired_ips(connection)
            board.cleanup_files(connection, BOARD_FILES_DIR)
            from managers.withdrawal_manager import WithdrawalManager
            WithdrawalManager.purge_expired(connection)  # the Discord ID <-> random ID table is kept one year
            _board_ip_purged = time.time()
        yield connection


def board_get(path, query, user):
    """Public board reads. ``user`` (signed-in identity or None) marks their own
    posts and decides which secret boards they may see."""
    first = lambda key, default="": query.get(key, [default])[0]
    viewer, admin = (user["userId"], user["role"] == "admin") if user else (None, False)
    with board_db() as connection:
        if path == "/internal/board/boards":
            return {"boards": board.boards(connection, viewer, admin)}
        if path.startswith("/internal/board/files/"):
            return board.file_meta(connection, path.removeprefix("/internal/board/files/"), viewer, admin)
        if path == "/internal/board/posts":
            return board.list_posts(connection, first("board") or None, first("search"), first("asset") or None,
                                    first("page", "1"), viewer, first("category") or None, admin)
        return {"post": board.read_post(connection, path.removeprefix("/internal/board/posts/"), viewer,
                                        count_view=first("view") == "1", admin=admin)}


def _consent_summary(diff):
    """The changed lines of a revision, for the consent message sent to members (the full text stays in the published documents)."""
    lines = []
    for line in diff:
        if line.startswith(("+++", "---", "@@")):
            continue
        if line.startswith(("+", "-")) and line[1:].strip():
            lines.append(("＋ " if line[0] == "+" else "－ ") + line[1:].strip())
    return "\n".join(lines)


def _apply_due_documents():
    """Put announced document revisions into force once their notice period is over."""
    applied = documents.apply_due()
    if applied:
        with board_db() as connection:  # the announcements post on the board, which needs its tables
            from web_api import announcements
            for change in applied:
                _audit_db(connection, "system", "document.apply", change)
                announcements.take_effect(connection, change["document"])  # "in force from today": bell, board and the public list
            feed = announcements.feed(connection)
        documents.write_notices(feed)
    return applied


def board_cleanup():
    """Delete files of attachments that are gone (after the deleting transaction committed)."""
    with board_db() as connection:
        board.cleanup_files(connection, BOARD_FILES_DIR)


def publish_due_news(post_id=None):
    """Publish news whose time has come: register its market event, then show it.

    The board connection is closed while the event is created (that opens its
    own write transaction on the same database). With ``post_id`` (news just
    written to go out now) a failure deletes the post and raises the reason;
    scheduled news that fails stays hidden as 'failed' for administrators.
    """
    with board_db() as connection:
        due = [item for item in board.due_news(connection) if post_id is None or item["post_id"] == post_id]
    published = 0
    for item in due:
        created = {}
        try:
            success, message = domain().admin_manager.create_market_event(
                item["author_id"], item["event_type"], item["severity"], item["asset_code"], item["duration_seconds"],
                target_price=item["target_price"], created=created, stacking=True)  # news adds up
        except (ValueError, TypeError) as exc:
            success, message = False, str(exc)
        with board_db() as connection:
            if success and created.get("event_id"):
                board.mark_news(connection, item["post_id"], created["event_id"])
                _audit_db(connection, item["author_id"], "board.news.publish",
                          {"post_id": item["post_id"], "event_id": created["event_id"]})
                published += 1
            elif post_id is not None:
                connection.execute("DELETE FROM board_posts WHERE post_id=?", (item["post_id"],))
            else:
                board.mark_news(connection, item["post_id"], error=plain_message(message))
        if not success and post_id is not None:
            raise ValueError("뉴스의 시장 영향을 등록하지 못해 글을 올리지 않았습니다: " + plain_message(message))
    return published


def plain_message(message):
    return re.sub(r"^[❌✅⚠️\s]+", "", str(message or "")).strip()


def board_post(path, user, payload):
    ip = payload.get("clientIp")
    parts = path.removeprefix("/internal/board/").split("/")
    if parts == ["posts"] and payload.get("news"):
        result = _board_post(parts, user, payload, ip)
        publish = payload["news"].get("publishEpoch") if isinstance(payload["news"], dict) else None
        if not publish or publish <= time.time():
            publish_due_news(result["postId"])
        return result
    if parts[-1] in {"delete", "edit"}:
        try:
            return _board_post(parts, user, payload, ip)
        finally:
            board_cleanup()
    return _board_post(parts, user, payload, ip)


def _board_post(parts, user, payload, ip):
    with board_db() as connection:
        if parts == ["files"]:
            return {"attachmentId": board.register_upload(connection, user, payload)}
        if len(parts) == 3 and parts[0] == "polls" and parts[2] == "vote":
            return {"poll": board.vote(connection, user, parts[1], payload.get("optionIds"))}
        if len(parts) == 3 and parts[0] == "polls" and parts[2] in {"close", "reopen"}:
            return {"changed": board.poll_action(connection, parts[1], parts[2], user)}
        if parts == ["posts"]:
            return {"postId": board.create_post(connection, user, payload, ip)}
        if len(parts) == 3 and parts[0] == "posts":
            action = parts[2]
            if action == "edit":
                board.edit_post(connection, user, parts[1], payload); return {"success": True}
            if action == "delete":
                board.delete_post(connection, user, parts[1]); return {"success": True}
            if action == "comments":
                return {"commentId": board.add_comment(connection, user, parts[1], payload, ip)}
            if action == "react":
                return board.react(connection, user, "post", parts[1], payload.get("value"))
        if len(parts) == 3 and parts[0] == "comments" and parts[2] == "delete":
            board.delete_comment(connection, user, parts[1]); return {"success": True}
        if len(parts) == 3 and parts[0] == "comments" and parts[2] == "react":
            return board.react(connection, user, "comment", parts[1], payload.get("value"))
        if parts == ["reports"]:
            board.report(connection, user, payload, ip); return {"success": True}
    raise LookupError("not_found")


BOARD_ACTION_NAMES = {"hide": "숨김", "restore": "복원", "pin": "상단 고정", "unpin": "고정 해제", "notice": "공지 설정",
                      "unnotice": "공지 해제", "move": "게시판 이동", "category": "카테고리 지정", "purge": "영구 삭제",
                      "resolve": "처리 완료", "create": "생성", "edit": "수정", "delete": "삭제",
                      "block": "검색어 숨김", "unblock": "검색어 숨김 해제", "reset": "검색 집계 초기화",
                      "pin": "검색어 순위 고정", "unpin": "검색어 순위 고정 해제", "boost": "검색 수 추가"}


def admin_board_action(actor, kind, target, action, payload=None):
    payload = {key: value for key, value in (payload or {}).items() if key != "action"}
    with board_db() as connection:
        changed = board.admin_action(connection, kind, target, action, payload)
        _audit_db(connection, actor, f"board.{kind}.{action}", {"id": target, "changed": changed, **payload})
    if action in {"purge", "delete"}:
        board_cleanup()
    return f"✅ {BOARD_ACTION_NAMES.get(action, action)} 처리했습니다." if changed else "❌ 바뀐 것이 없습니다."


FEEDBACK_RETENTION_SECONDS = 365 * 86400  # 개인정보 처리방침: 접수 후 1년이 지나면 파기


_feedback_state = {"ready": None, "purged": 0.0}
_feedback_lock = threading.Lock()


def ensure_feedback_table(connection):
    """Create the table and destroy expired submissions. Two reads at once used to deadlock on PostgreSQL
    (CREATE INDEX IF NOT EXISTS takes a share lock that the other request's DELETE waits behind), so the
    schema work runs once per database and the purge at most once an hour, one request at a time."""
    key = str(DATABASE)
    with _feedback_lock:
        if _feedback_state["ready"] == key and time.time() - _feedback_state["purged"] < 3600:
            return
        # On its own connection, committed before this returns: on a database that does not have the table yet,
        # the other requests must be able to see it as soon as they get past the lock.
        with connect_db(timeout=5) as setup:
            _ensure_feedback_table(setup, purge=True)
        _feedback_state["ready"], _feedback_state["purged"] = key, time.time()


def _ensure_feedback_table(connection, purge=True):
    connection.execute("""CREATE TABLE IF NOT EXISTS site_feedback (
        feedback_id INTEGER PRIMARY KEY AUTOINCREMENT,
        kind TEXT NOT NULL CHECK(kind IN ('contact','report')),
        title TEXT NOT NULL, body TEXT NOT NULL,
        discord_id TEXT NOT NULL, email TEXT NOT NULL,
        status TEXT NOT NULL DEFAULT 'new' CHECK(status IN ('new','read','done')),
        created_epoch INTEGER NOT NULL, handled_by TEXT, handled_epoch INTEGER)""")
    connection.execute("CREATE INDEX IF NOT EXISTS idx_site_feedback_status ON site_feedback(status, feedback_id)")
    # Personal data in submissions is destroyed once its retention period ends.
    connection.execute("DELETE FROM site_feedback WHERE created_epoch < ?",
                       (int(time.time()) - FEEDBACK_RETENTION_SECONDS,))


def submit_feedback(payload):
    """A public Contact/Report submission: every field is required, as on the Notion forms."""
    kind = str(payload.get("kind", "")).strip()
    if kind not in FEEDBACK_KINDS:
        raise ValueError("invalid_kind")
    if payload.get("consent") not in (True, "on", "true"):
        raise ValueError("consent_required")  # 개인정보 수집·이용 동의
    limits = {"title": 120, "body": 4000, "discordId": 64, "email": 254}
    values = {}
    for key, limit in limits.items():
        value = payload.get(key)
        if not isinstance(value, str) or not value.strip() or len(value.strip()) > limit:
            raise ValueError(f"invalid_{key}")
        values[key] = value.strip()
    if not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", values["email"]):
        raise ValueError("invalid_email")
    with connect_db(timeout=5) as connection:
        ensure_feedback_table(connection)
        feedback_id = connection.execute(
            "INSERT INTO site_feedback(kind,title,body,discord_id,email,created_epoch) VALUES (?,?,?,?,?,?)",
            (kind, values["title"], values["body"], values["discordId"], values["email"], int(time.time())),
        ).lastrowid
    return {"id": feedback_id, "kind": kind}


def record_admin_login(login_id, success, meta, reason=None):
    """Keep a login record for administrator accounts; never lets a logging error block a login."""
    try:
        with connect_db(timeout=5) as connection:
            admin_logins.record(connection, login_id, success, meta,
                                bootstrap_ids=BOOTSTRAP_ADMIN_IDS, reason=reason)
    except (sqlite3.Error, ValueError, TypeError):
        logging.getLogger("inazina.auth").exception("admin login record failed")


def admin_feedback(status=None):
    with connect_db(timeout=5) as connection:
        ensure_feedback_table(connection)
        rows = connection.execute(
            "SELECT * FROM site_feedback WHERE (? IS NULL OR status=?) ORDER BY feedback_id DESC LIMIT 200",
            (status, status),
        ).fetchall()
        unread = connection.execute("SELECT COUNT(*) FROM site_feedback WHERE status='new'").fetchone()[0]
    return {"items": [dict(row) for row in rows], "unread": int(unread)}


def admin_naturalization():
    """Naturalization requests for the 귀화심사 tab, each with what approval would liquidate."""
    from managers.naturalization_manager import NaturalizationManager
    manager = NaturalizationManager(domain().bot)
    requests = manager.requests()
    for item in requests:
        if item["status"] == "pending":
            item["preview"] = manager.preview(item["user_id"])
    return {"requests": requests, "pending": sum(item["status"] == "pending" for item in requests)}


def admin_naturalization_decide(actor, request_id, payload):
    from managers.naturalization_manager import NaturalizationManager
    action = str(payload.get("action") or "")
    if action not in {"approve", "reject"}:
        raise ValueError("승인 또는 거절을 선택해주세요.")
    return NaturalizationManager(domain().bot).decide(actor, request_id, action == "approve", payload.get("note") or "")


def admin_feedback_delete(actor, payload):
    """Delete read submissions: the given ids, or every read one with all=true. New ones stay."""
    with connect_db(timeout=5) as connection:
        ensure_feedback_table(connection)
        if payload.get("all") is True:
            removed = connection.execute("DELETE FROM site_feedback WHERE status<>'new'").rowcount
        else:
            ids = payload.get("ids")
            if (not isinstance(ids, list) or not ids or len(ids) > 500
                    or any(isinstance(i, bool) or not isinstance(i, int) for i in ids)):
                raise ValueError("삭제할 문의·신고를 골라 주세요.")
            marks = ",".join("?" for _ in ids)
            removed = connection.execute(
                f"DELETE FROM site_feedback WHERE status<>'new' AND feedback_id IN ({marks})", ids).rowcount
        _audit_db(connection, actor, "site.feedback.delete", {"all": payload.get("all") is True,
                                                               "ids": payload.get("ids"), "removed": removed})
    return f"✅ 읽은 문의·신고 {removed}건을 삭제했습니다." + ("" if removed else " (새 알림은 먼저 열어 확인해야 삭제할 수 있습니다.)")


def admin_feedback_action(actor, feedback_id, payload):
    status = payload.get("status")
    if status not in FEEDBACK_STATUSES:
        raise ValueError("상태는 new·read·done 중 하나입니다.")
    with connect_db(timeout=5) as connection:
        ensure_feedback_table(connection)
        changed = connection.execute(
            "UPDATE site_feedback SET status=?,handled_by=?,handled_epoch=? WHERE feedback_id=?",
            (status, actor, int(time.time()), int(feedback_id)),
        ).rowcount
        if not changed:
            raise ValueError("문의·신고를 찾을 수 없습니다.")
        _audit_db(connection, actor, "site.feedback", {"id": int(feedback_id), "status": status})
        # The submitter is told when their inquiry/report is read and when it is done (and any reply text).
        row = connection.execute("SELECT kind,title,discord_id FROM site_feedback WHERE feedback_id=?",
                                 (int(feedback_id),)).fetchone()
        if status != "new" and row and connection.execute(
                "SELECT 1 FROM users WHERE user_id=?", (str(row[2]),)).fetchone():
            from managers.notification_manager import NotificationManager
            label = "문의" if row[0] == "contact" else "신고"
            reply = str(payload.get("reply") or "").strip()[:500]
            NotificationManager.add(
                connection, str(row[2]), "feedback",
                f"{label}가 {'확인되었습니다' if status == 'read' else '처리되었습니다'}",
                f"「{row[1]}」" + (f"\n답변: {reply}" if reply else ""),
                dedupe_key=f"feedback:{int(feedback_id)}:{status}:{int(time.time()) // 60}")
    return "✅ 처리 상태를 바꿨습니다."


def oidc_store_call(operation, payload):
    """The Node API's OIDC adapter calls: `{"result": ...}` for reads, `{"success": True}` otherwise."""
    from web_api import oidc_store
    text = lambda key, limit=256: _oidc_text(payload.get(key), key, limit)
    reads = {"find": ("model", "id"), "find_by_uid": ("model", "uid"), "find_by_user_code": ("model", "user_code")}
    writes = {"consume": ("model", "id"), "destroy": ("model", "id"), "revoke_by_grant_id": ("grant_id",)}
    if operation not in {"upsert", *reads, *writes}:
        raise ValueError("oidc_operation_unknown")
    with connect_db(timeout=2) as connection:
        oidc_store.ensure_table(connection)
        if operation == "upsert":
            if not isinstance(payload.get("payload"), dict) or type(payload.get("expires_at")) is not int:
                raise ValueError("invalid_oidc_payload")
            optional = lambda key: text(key) if payload.get(key) is not None else None
            oidc_store.upsert(connection, text("model"), text("id"), payload["payload"], payload["expires_at"],
                              optional("grant_id"), optional("uid"), optional("user_code"))
            return {"success": True}
        if operation in reads:
            return {"result": getattr(oidc_store, operation)(connection, *(text(key) for key in reads[operation]))}
        getattr(oidc_store, operation)(connection, *(text(key) for key in writes[operation]))
        return {"success": True}


def _oidc_text(value, name, limit):
    if not isinstance(value, str) or not value or len(value) > limit:
        raise ValueError(f"invalid_oidc_{name}")
    return value


def ensure_auth_table(connection):
    connection.execute("""CREATE TABLE IF NOT EXISTS web_auth_credentials (
        user_id TEXT PRIMARY KEY REFERENCES users(user_id) ON DELETE CASCADE,
        salt TEXT NOT NULL, password_hash TEXT NOT NULL,
        created_epoch INTEGER NOT NULL, updated_epoch INTEGER NOT NULL,
        auth_version INTEGER NOT NULL DEFAULT 0)""")
    columns = {row[1] for row in connection.execute("PRAGMA table_info(web_auth_credentials)")}
    if "auth_version" not in columns:
        connection.execute("ALTER TABLE web_auth_credentials ADD COLUMN auth_version INTEGER NOT NULL DEFAULT 0")
    if "hts_id" not in columns:
        connection.execute("ALTER TABLE web_auth_credentials ADD COLUMN hts_id TEXT")
    foreign_keys = connection.execute("PRAGMA foreign_key_list(web_auth_credentials)").fetchall()
    if not any(row[2] == "users" and row[3] == "user_id" and row[4] == "user_id" for row in foreign_keys):
        connection.execute("SAVEPOINT web_auth_user_fk")
        try:
            connection.execute("DROP INDEX IF EXISTS idx_web_auth_credentials_hts_id")
            connection.execute("ALTER TABLE web_auth_credentials RENAME TO web_auth_credentials_legacy")
            connection.execute("""CREATE TABLE web_auth_credentials (
                user_id TEXT PRIMARY KEY REFERENCES users(user_id) ON DELETE CASCADE,
                salt TEXT NOT NULL, password_hash TEXT NOT NULL,
                created_epoch INTEGER NOT NULL, updated_epoch INTEGER NOT NULL,
                auth_version INTEGER NOT NULL DEFAULT 0, hts_id TEXT)""")
            connection.execute("""INSERT INTO web_auth_credentials
                (user_id,salt,password_hash,created_epoch,updated_epoch,auth_version,hts_id)
                SELECT old.user_id,old.salt,old.password_hash,old.created_epoch,old.updated_epoch,
                       old.auth_version,old.hts_id
                FROM web_auth_credentials_legacy old
                JOIN users u ON u.user_id=old.user_id""")
            connection.execute("DROP TABLE web_auth_credentials_legacy")
            connection.execute("RELEASE SAVEPOINT web_auth_user_fk")
        except Exception:
            connection.execute("ROLLBACK TO SAVEPOINT web_auth_user_fk")
            connection.execute("RELEASE SAVEPOINT web_auth_user_fk")
            raise
    connection.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_web_auth_credentials_hts_id "
        "ON web_auth_credentials(hts_id) WHERE hts_id IS NOT NULL"
    )


def normalize_hts_id(value):
    # Digits only at a Discord id's length (17-20) is refused: login tries web ids first, so a web id equal to a
    # Discord id nobody has registered yet would later shadow that person's own login. Shorter numbers cannot collide.
    text = value.strip() if isinstance(value, str) else ""
    if not re.fullmatch(r"[A-Za-z0-9_.-]{3,32}", text) or re.fullmatch(r"\d{17,20}", text):
        raise ValueError("hts_id_policy")
    return text.lower()


def get_hts_login_id(user_id):
    with connect_db(timeout=2) as connection:
        ensure_auth_table(connection)
        row = connection.execute(
            "SELECT hts_id FROM web_auth_credentials WHERE user_id=?", (user_id,),
        ).fetchone()
    return row[0] if row else None


def set_hts_login_id(user_id, hts_id, password):
    normalized_id = normalize_hts_id(hts_id)
    if not authenticate_password(user_id, password):
        raise ValueError("invalid_credentials")
    try:
        with connect_db(timeout=2) as connection:
            ensure_auth_table(connection)
            user = connection.execute(
                "SELECT 1 FROM users WHERE user_id=? AND status IN ('active','nation')", (user_id,),
            ).fetchone()
            if not user:
                raise ValueError("active_user_required")
            reserved = connection.execute(
                "SELECT 1 FROM users WHERE lower(user_id)=lower(?) AND user_id<>? "
                "UNION ALL SELECT 1 FROM country_currencies WHERE lower(nationality)=lower(?) LIMIT 1",
                (normalized_id, user_id, normalized_id),
            ).fetchone()
            if reserved:
                raise ValueError("hts_id_taken")
            connection.execute(
                "UPDATE web_auth_credentials SET hts_id=?,updated_epoch=? WHERE user_id=?",
                (normalized_id, int(time.time()), user_id),
            )
    except sqlite3.IntegrityError as exc:
        raise ValueError("hts_id_taken") from exc
    return normalized_id


def change_password(user_id, current_password, new_password):
    """Account page: the signed-in user replaces their password after re-entering the current one."""
    if delegated_by():
        raise ValueError("delegated_session")
    if not authenticate_password(user_id, current_password):
        raise ValueError("invalid_credentials")
    if current_password == new_password:
        raise ValueError("password_unchanged")
    return save_password(user_id, new_password)


def create_country_account(actor_id, country_id, password):
    country_id = str(country_id or "").strip()
    if not country_id or len(country_id) > 80:
        raise ValueError("country_not_found")
    validate_password(password)
    now = int(time.time())
    salt = secrets.token_bytes(16).hex()
    digest = password_hash(password, salt)
    from database.db_manager import DBManager
    from managers.currency_manager import CurrencyManager
    with DBManager.admin_scope(actor_id):
        with DBManager.atomic(("users", "currency", "system")) as connection:
            ensure_auth_table(connection)
            nationality = CurrencyManager.nationality_of(connection, country_id)
            country = connection.execute(
                "SELECT 1 FROM country_currencies n JOIN currencies c ON c.code=n.currency_code "
                "WHERE n.nationality=? AND c.status='active'", (nationality,),
            ).fetchone()
            if not country:
                raise ValueError("country_not_found")
            # The country's account is its treasury; its numeric id is the login ID.
            user_id = CurrencyManager.treasury_id(connection, nationality)
            if connection.execute("SELECT 1 FROM web_auth_credentials WHERE user_id=?", (user_id,)).fetchone():
                raise ValueError("country_account_exists")
            connection.execute(
                "INSERT INTO web_auth_credentials(user_id,salt,password_hash,created_epoch,updated_epoch) "
                "VALUES(?,?,?,?,?)", (user_id, salt, digest, now, now),
            )
            cash = connection.execute("SELECT cash FROM users WHERE user_id=?", (user_id,)).fetchone()[0]
    audit_admin_access(actor_id, "web.country_account_create", {"user_id": user_id, "nationality": nationality})
    return {"countryId": user_id, "userId": user_id, "cash": int(cash or 0), "status": "active"}


def save_password(user_id, password, *, create=False, nickname="", country_id=""):
    if not isinstance(user_id, str) or not user_id.isdecimal():
        raise ValueError("discord_identity_invalid")
    validate_password(password)
    db = domain().db
    with db.atomic(("users", "currency")) as connection:
        ensure_auth_table(connection)
        if create:
            country = connection.execute(
                "SELECT 1 FROM country_currencies n JOIN currencies c ON c.code=n.currency_code "
                "WHERE n.nationality=? AND c.status='active'", (country_id,),
            ).fetchone()
            if not country:
                raise ValueError("country_not_found")
            user = connection.execute("SELECT status FROM users WHERE user_id=?", (user_id,)).fetchone()
            if not user:
                role = "admin" if user_id in BOOTSTRAP_ADMIN_IDS else "user"
                connection.execute(
                    "INSERT INTO users(user_id,nickname,nationality,cash,role) "
                    "VALUES (?,?,?,1000000,?)", (user_id, nickname or user_id, country_id, role),
                )
            elif user["status"] not in {"active", "nation"}:
                raise ValueError("active_user_required")
            elif connection.execute(
                "SELECT 1 FROM web_auth_credentials WHERE user_id=?", (user_id,),
            ).fetchone():
                raise ValueError("account_exists")
        elif not connection.execute(
            "SELECT 1 FROM users WHERE user_id=? AND status IN ('active','nation')", (user_id,),
        ).fetchone():
            raise ValueError("active_user_required")

        salt = secrets.token_bytes(16).hex()
        digest = password_hash(password, salt)
        now = int(time.time())
        connection.execute(
            "INSERT INTO web_auth_credentials(user_id,salt,password_hash,created_epoch,updated_epoch) "
            "VALUES (?,?,?,?,?) ON CONFLICT(user_id) DO UPDATE SET "
            "salt=excluded.salt,password_hash=excluded.password_hash,updated_epoch=excluded.updated_epoch, "
            "auth_version=web_auth_credentials.auth_version+1",
            (user_id, salt, digest, now, now),
        )
    return identity(user_id)


def authenticate_password(user_id, password):
    if not isinstance(user_id, str) or not isinstance(password, str):
        return None
    with connect_db(timeout=2) as connection:
        connection.execute("PRAGMA busy_timeout=5000")
        ensure_auth_table(connection)
        connection.legacy_aliases = False
        connection.row_factory = sqlite3.Row
        credential = connection.execute(
            "SELECT salt,password_hash FROM web_auth_credentials WHERE user_id=?", (user_id,),
        ).fetchone()
    if not credential:
        password_hash(password, _LOGIN_DUMMY_SALT)  # an unknown id costs what a wrong password costs
        return None
    digest = password_hash(password, credential["salt"])
    if not hmac.compare_digest(digest, credential["password_hash"]):
        return None
    return identity(user_id)


def authenticate_discord_password(user_id, password):
    if not isinstance(user_id, str) or not user_id.isdecimal():
        return None
    return authenticate_password(user_id, password)


def authenticate_country_password(country_id, password):
    if not isinstance(country_id, str) or not isinstance(password, str):
        return None
    with connect_readonly() as connection:
        account = connection.execute(
            "SELECT 1 FROM users u JOIN country_treasuries t ON t.user_id=u.user_id "
            "WHERE u.user_id=? AND u.status='active'", (country_id,),
        ).fetchone()
    if not account:
        return None
    return authenticate_password(country_id, password)


def create_company_login(actor_id, code, password):
    """Give a company's capital account a web/HTS login: ID = the company code."""
    validate_password(password)
    from functions import company_actions
    bot = domain().bot
    bot.admin_control.require(actor_id)
    account = company_actions.company_account(bot, str(code or "").strip())
    message = admin_set_web_password(actor_id, account, password)
    return {"companyId": str(code).strip(), "userId": account, "message": message}


def authenticate_login_identifier(identifier, password):
    if identifier.startswith("company:") or (identifier and not identifier.isdecimal()):
        account = identifier if identifier.startswith("company:") else "company:" + identifier
        with connect_db(timeout=2) as connection:
            ensure_auth_table(connection)
            company_account = connection.execute(
                "SELECT 1 FROM users u JOIN web_auth_credentials w ON w.user_id=u.user_id "
                "WHERE u.user_id=? AND u.role='company' AND u.status='active'", (account,),
            ).fetchone()
        if company_account:
            return authenticate_password(account, password), True
    with connect_db(timeout=2) as connection:
        ensure_auth_table(connection)
        connection.legacy_aliases = False
        connection.row_factory = sqlite3.Row
        country_account = connection.execute(
            "SELECT 1 FROM users u JOIN country_treasuries t ON t.user_id=u.user_id "
            "JOIN web_auth_credentials w ON w.user_id=u.user_id "
            "WHERE u.user_id=? AND u.status='active'", (identifier,),
        ).fetchone() if _table_exists(connection, "country_treasuries") else None
        hts_account = connection.execute(
            "SELECT user_id FROM web_auth_credentials WHERE hts_id=?", (identifier.lower(),),
        ).fetchone()
        discord_account = connection.execute(
            "SELECT 1 FROM web_auth_credentials WHERE user_id=?", (identifier,),
        ).fetchone() if identifier.isdecimal() else None
    if country_account:
        return authenticate_country_password(identifier, password), True
    if hts_account:
        return authenticate_password(hts_account["user_id"], password), True
    if discord_account:
        return authenticate_discord_password(identifier, password), True
    return None, False


def exchange_indexes():
    """Each exchange's index value with its change over the last 24 hours (from the index history)."""
    domain()
    since = int(time.time()) - 86400
    with connect_readonly() as connection:
        rows = connection.execute(
            "SELECT exchange_id,index_value,index_updated_epoch FROM market_exchanges "
            "WHERE UPPER(exchange_id)<>'CURRENCY' ORDER BY exchange_id").fetchall()
        result = []
        for row in rows:
            base = connection.execute(
                "SELECT index_value FROM market_exchange_index_history WHERE exchange_id=? AND recorded_epoch<=? "
                "ORDER BY recorded_epoch DESC LIMIT 1", (row["exchange_id"], since)).fetchone()
            if base is None:
                base = connection.execute(
                    "SELECT index_value FROM market_exchange_index_history WHERE exchange_id=? "
                    "ORDER BY recorded_epoch LIMIT 1", (row["exchange_id"],)).fetchone()
            value, start = float(row["index_value"]), float(base[0]) if base else 0.0
            result.append({"exchangeId": row["exchange_id"], "value": value,
                           "change24h": (value / start - 1) * 100 if start > 0 else None,
                           "updatedEpoch": int(row["index_updated_epoch"] or 0)})
        return result


def instruments(include_inactive=False, *, only_code=None):
    """Build the same instrument metadata for the full list or one chart."""
    # Ensure additive schema migrations have run before the read-only adapter
    # selects newly introduced fund metadata.
    domain()
    status_clause = "" if include_inactive else " WHERE status='active'"
    asset_clause = "" if include_inactive else " WHERE status IN ('active','suspended')"
    params = () if only_code is None else (only_code,)
    with connect_readonly() as connection:
        rows = []
        for key, query in (
            ("code", f"SELECT code,name,type,price,exchange_id,quote_currency,status,'market_assets' AS source,NULL AS fund_category FROM market_assets{asset_clause}"),
            ("company_code", "SELECT company_code AS code,name,'stock' AS type,share_price AS price,exchange_id,quote_currency,"
             "CASE WHEN status='active' THEN trading_status ELSE status END AS status,"
             f"'company' AS source,NULL AS fund_category FROM company{status_clause}"),
            ("product_code", f"SELECT product_code AS code,name,product_type AS type,unit_price AS price,exchange_id,quote_currency,status,'investment' AS source,fund_category FROM investment{status_clause}"),
            ("product_code", f"SELECT product_code AS code,name,'국채' AS type,market_price AS price,exchange_id,quote_currency,status,'treasury_bond' AS source,NULL AS fund_category,face_value,annual_rate,maturity_days,coupon_frequency_days,day_count_convention,credit_spread,liquidity_spread,created_at FROM treasury_bond_products{status_clause}"),
        ):
            if params:
                query += (" WHERE " if include_inactive else " AND ") + key + "=?"
            rows.extend(dict(row) for row in connection.execute(query, params))
        if not rows:
            return []
        types = {row["type"] for row in rows}
        components = {}
        dr_filter = " WHERE dr_code=?" if params else ""
        dr_programs = {
            row["dr_code"]: {
                "underlyingCode": row["underlying_code"],
                "receiptType": row["receipt_type"],
                "depositaryBank": row["depositary_bank"],
                "custodian": row["custodian"],
                "homeExchangeId": row["home_exchange_id"],
                "listingExchangeId": row["listing_exchange_id"],
                "underlyingPerReceipt": float(row["underlying_per_receipt"]),
                "receiptSupply": int(row["receipt_supply"]),
                "depositedUnderlyingQuantity": float(row["deposited_underlying_quantity"]),
                "programStatus": row["program_status"],
            }
            for row in connection.execute(
                f"SELECT * FROM depositary_receipts{dr_filter} ORDER BY dr_code", params
            ).fetchall()
        } if "depositary_receipt" in types else {}
        dr_custody = {
            row["dr_code"]: {
                "underlying": int(row["underlying_quantity"] or 0),
                "receipts": int(row["receipt_quantity"] or 0),
            }
            for row in connection.execute(
                "SELECT dr_code,SUM(CASE WHEN movement_type='issue' THEN underlying_quantity "
                "ELSE -underlying_quantity END) AS underlying_quantity,"
                "SUM(CASE WHEN movement_type='issue' THEN dr_quantity ELSE -dr_quantity END) AS receipt_quantity "
                f"FROM depositary_receipt_movements{dr_filter} GROUP BY dr_code", params
            ).fetchall()
        } if dr_programs else {}
        for code, program in dr_programs.items():
            program["custodiedUnderlyingQuantity"] = max(0, dr_custody.get(code, {}).get("underlying", 0))
            program["outstandingReceiptQuantity"] = max(0, dr_custody.get(code, {}).get("receipts", 0))
        if "mutual_fund" in types:
            fund_filter = " WHERE product_code=?" if params else ""
            for row in connection.execute(
                f"SELECT product_code,asset_code,weight,asset_class FROM fund_components{fund_filter} "
                "ORDER BY product_code,asset_code", params
            ):
                components.setdefault(row["product_code"], []).append({
                    "assetCode": row["asset_code"], "weight": float(row["weight"]),
                    "assetClass": row["asset_class"],
                })
        from managers.trading_warning_manager import TradingWarnings, LEVELS
        has_warnings = connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='trading_warnings'").fetchone()
        warnings = TradingWarnings.active(connection, asset_code=only_code) if has_warnings else {}
        # 24-hour activity for the 나루 "실시간 추천" list: price change and traded value.
        since = int(time.time()) - 86400
        # One index seek per instrument (asset_code, recorded_epoch) instead of
        # grouping every row of the last day (~750k).
        opening = {}
        if _table_exists(connection, "market_price_history"):
            # A stable query shape avoids parsing a different UNION for every list size.
            codes = sorted({row["code"] for row in rows})
            for code, price in connection.execute(
                    "SELECT c.code, (SELECT price FROM market_price_history WHERE asset_code=c.code AND recorded_epoch>=? "
                    "ORDER BY recorded_epoch LIMIT 1) FROM UNNEST(CAST(? AS TEXT ARRAY)) AS c(code)",
                    (since, codes)):
                if price is not None:
                    opening[code] = price
        trade_filter = " AND asset_code=?" if params else ""
        traded = {code: (value, count, volume) for code, value, count, volume in connection.execute(
            "SELECT asset_code,SUM(quantity*price),COUNT(*),SUM(quantity) FROM market_trade_history "
            f"WHERE recorded_epoch>=?{trade_filter} GROUP BY asset_code", (since, *params))} if _table_exists(connection, "market_trade_history") else {}
        for row in rows:
            if row["source"] == "treasury_bond":
                try:
                    from managers.rate_manager import RateManager
                    issuer = connection.execute(
                        "SELECT nationality FROM market_exchanges WHERE exchange_id=?",
                        (row["exchange_id"],),
                    ).fetchone()
                    try:
                        created = datetime.strptime(
                            str(row["created_at"]), "%Y-%m-%d %H:%M:%S"
                        ).replace(tzinfo=timezone.utc).timestamp()
                        remaining_days = max(0, math.ceil(
                            (created+int(row["maturity_days"] or 1)*86400-time.time())/86400
                        ))
                    except (TypeError, ValueError, OverflowError):
                        remaining_days = int(row["maturity_days"] or 1)
                    valuation = RateManager.bond_quote(
                        connection, issuer["nationality"] if issuer and issuer["nationality"] else "낙원",
                        native_value(row["face_value"] or 1), float(row["annual_rate"] or 0),
                        remaining_days,
                        coupon_frequency_days=int(row["coupon_frequency_days"] or 0),
                        spread=float(row["credit_spread"] or 0)+float(row["liquidity_spread"] or 0),
                        original_maturity_days=int(row["maturity_days"] or 1),
                        day_count_convention=row["day_count_convention"] or "ACT/365",
                    )
                    row["bondRisk"] = {
                        key: float(valuation[key]) for key in (
                            "macaulay_duration", "modified_duration", "convexity", "dv01"
                        )
                    }
                    row["bondRisk"]["faceValue"] = native_value(row["face_value"] or 1)
                except (KeyError, TypeError, ValueError, OverflowError, ZeroDivisionError):
                    row["bondRisk"] = None
            if row["type"] == "depositary_receipt":
                row["drProgram"] = dr_programs.get(row["code"])
                program = row["drProgram"]
                if program:
                    try:
                        underlying = connection.execute(
                            "SELECT share_price AS price,quote_currency FROM company WHERE company_code=? "
                            "UNION ALL SELECT price,quote_currency FROM market_assets WHERE code=? LIMIT 1",
                            (program["underlyingCode"], program["underlyingCode"]),
                        ).fetchone()
                        if underlying and float(underlying["price"] or 0) > 0:
                            from managers.currency_manager import CurrencyManager
                            fx = float(CurrencyManager.quote(
                                connection, str(underlying["quote_currency"] or connection.execute("SELECT base_currency_code()").fetchone()[0]),
                                str(row.get("quote_currency") or connection.execute("SELECT base_currency_code()").fetchone()[0]),
                            ))
                            metrics = dr_reference_metrics(
                                row["price"], underlying["price"],
                                program["underlyingPerReceipt"], fx,
                            )
                            if metrics:
                                program["underlyingPrice"] = native_value(underlying["price"])
                                program["underlyingCurrency"] = str(underlying["quote_currency"] or connection.execute("SELECT base_currency_code()").fetchone()[0])
                                program.update(metrics)
                    except (KeyError, TypeError, ValueError, OverflowError, ZeroDivisionError):
                        pass
            start = opening.get(row["code"])
            row["change24h"] = (float(row["price"]) / float(start) - 1) * 100 if start and row["price"] else None
            row["tradeValue24h"], row["trades24h"], row["volume24h"] = traded.get(row["code"], (0, 0, 0))
            if row["type"] == "mutual_fund":
                row["components"] = components.get(row["code"], [])
            warning = warnings.get(row["code"])
            if warning:
                row["warning"] = {"level": warning["level"], "label": LEVELS[warning["level"]],
                                  "reason": warning["reason"], "expiresEpoch": warning["expires_epoch"]}
        # Exchange-rate assets name the currency they price, so search can show the rate.
        has_currencies = "forex" in types and connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='currencies'").fetchone()
        currency_filter = " WHERE asset_code=?" if params else ""
        currency_by_asset = ({asset: code for code, asset in connection.execute(
            f"SELECT code,asset_code FROM currencies{currency_filter}", params)}
                             if has_currencies else {})
        for row in rows:
            if row["type"] == "forex" and row["code"] in currency_by_asset:
                row["currency_code"] = currency_by_asset[row["code"]]
    return sorted(rows, key=lambda row: (str(row["name"]).casefold(), row["code"]))


def domain():
    global _domain
    if _domain is None:
        with _domain_lock:
            if _domain is None:
                from database import DatabaseManager
                from managers.admin_control_manager import AdminControlManager
                from managers.futures_manager import FuturesManager
                from managers.market_manager import MarketManager
                from managers.market_session_manager import MarketSessionManager
                from managers.option_manager import OptionManager
                from managers.order_book_manager import OrderBookManager
                from managers.user_manager import UserManager
                from managers.rate_manager import RateManager
                from managers.currency_exchange_manager import CurrencyExchangeManager
                from managers.lottery_manager import LotteryManager
                from managers.bank_manager import BankManager
                from managers.investment_manager import InvestmentManager

                db = DatabaseManager()
                user_manager = UserManager(db)
                order_book = OrderBookManager(db, user_manager)
                option_manager = OptionManager(db, user_manager)
                futures_manager = FuturesManager(db, user_manager)
                order_book.option_manager = option_manager
                order_book.futures_manager = futures_manager
                from managers.admin_manager import AdminManager

                market_manager = MarketManager(db)
                # The administrator command layer expects the same manager
                # attributes as the Discord bot object.
                bot = SimpleNamespace(
                    db=db, user_mgr=user_manager, order_book=order_book,
                    option_mgr=option_manager, futures_mgr=futures_manager,
                    rate_mgr=RateManager(db), currency_mgr=CurrencyExchangeManager(db),
                    lottery_mgr=LotteryManager(db), market_mgr=market_manager,
                    bank_mgr=BankManager(db), investment_mgr=InvestmentManager(db, user_manager),
                    treasury_bond_mgr=user_manager.bond_manager,
                )
                from managers.interest_manager import InterestManager
                bot.interest_mgr = InterestManager(db)
                bot.admin_control = AdminControlManager(bot)
                bot.admin_mgr = AdminManager(db)
                from managers.capital_markets_manager import CapitalMarketsManager
                bot.capital_markets = CapitalMarketsManager(db, user_manager, order_book)
                _domain = SimpleNamespace(
                    db=db, users=user_manager, order_book=order_book,
                    options=option_manager, futures=futures_manager,
                    market=market_manager, admin_control=bot.admin_control,
                    market_session=MarketSessionManager(db),
                    admin_manager=bot.admin_mgr,
                    bot=bot,
                )
                atexit.register(db.close)
    return _domain


def admin_overview():
    with connect_readonly() as connection:
        active_users = connection.execute(
            f"SELECT COUNT(*) FROM users WHERE status='active' AND {citizen_filter()}"
        ).fetchone()[0]
        active_assets = connection.execute(
            "SELECT (SELECT COUNT(*) FROM market_assets WHERE status='active') + "
            "(SELECT COUNT(*) FROM company WHERE status='active' AND trading_status='active') + "
            "(SELECT COUNT(*) FROM investment WHERE status='active') + "
            "(SELECT COUNT(*) FROM treasury_bond_products WHERE status='active')"
        ).fetchone()[0]
        open_orders = connection.execute(
            "SELECT COUNT(*) FROM market_orders WHERE status IN ('open','partial')"
        ).fetchone()[0]
        sessions = connection.execute(
            "SELECT exchange_id,status,reason,trading_halted,updated_epoch,resume_epoch,circuit_stage "
            "FROM market_exchanges ORDER BY exchange_id"
        ).fetchall()
        from managers.capital_markets_manager import CapitalMarketsManager
        deficits = CapitalMarketsManager.bank_deficits(connection)
        from managers.market_manager import recent_floor_actions
        from managers.price_guard import STOCK_HALT_PRICE
        price_floor = {"floor": STOCK_HALT_PRICE, "actions": recent_floor_actions(connection, since=int(time.time()) - 7 * 86400)}
    return {
        "activeUsers": int(active_users),
        "activeInstruments": int(active_assets),
        "openOrders": int(open_orders),
        "market": [dict(session) for session in sessions],
        "bankDeficits": deficits,
        "priceFloor": price_floor,
    }


@log_slow("portfolio_snapshot", threshold_ms=100)
def portfolio(user_id):
    return domain().users.get_total_assets(user_id, settle=False)


def user_dr_movements(user_id, limit=50):
    # Apply additive DR migrations before this endpoint reads its tables.
    domain()
    from functions.money import currency_precision
    from decimal import Decimal
    with connect_readonly() as connection:
        rows = connection.execute(
            "SELECT m.movement_id,m.dr_code,d.underlying_code,m.movement_type,m.dr_quantity,"
            "m.underlying_quantity,COALESCE(m.holder_underlying_average_cost,m.underlying_average_cost) underlying_average_cost,"
            "m.recorded_epoch,COALESCE(m.holder_underlying_currency,"
            "(SELECT quote_currency FROM company WHERE company_code=d.underlying_code),"
            "(SELECT quote_currency FROM market_assets WHERE code=d.underlying_code),base_currency_code()) underlying_currency "
            "FROM depositary_receipt_movements m JOIN depositary_receipts d USING(dr_code) "
            "WHERE m.user_id=? ORDER BY m.recorded_epoch DESC,m.movement_id DESC LIMIT ?",
            (str(user_id), max(1, min(100, int(limit)))),
        ).fetchall()
        result = [dict(row) for row in rows]
        for row in result:
            places = currency_precision(connection, row["underlying_currency"])
            row["underlying_average_cost_text"] = f"{Decimal(str(row['underlying_average_cost'] or 0)):.{places}f}"
            row["decimal_places"] = places
    return result


def user_dr_voting_delegations(user_id, limit=100):
    """Return only this owner's delegation records and their internal event history."""
    domain()
    with connect_readonly() as connection:
        rows = connection.execute(
            "SELECT d.delegation_id,d.dr_code,r.underlying_code,d.proxy_user_id,"
            "d.dr_quantity,d.status,d.created_epoch,d.revoked_epoch "
            "FROM dr_voting_delegations d JOIN depositary_receipts r USING(dr_code) "
            "WHERE d.owner_user_id=? ORDER BY d.delegation_id DESC LIMIT ?",
            (str(user_id), max(1, min(100, int(limit)))),
        ).fetchall()
        result = [dict(row) for row in rows]
        for row in result:
            row["events"] = [dict(event) for event in connection.execute(
                "SELECT event_type,recorded_epoch FROM dr_voting_delegation_events "
                "WHERE delegation_id=? ORDER BY event_id", (row["delegation_id"],),
            ).fetchall()]
    return result


def user_dr_received_voting_delegations(user_id, limit=100):
    """Show the authenticated proxy only the active rights delegated to them."""
    domain()
    with connect_readonly() as connection:
        rows = connection.execute(
            "SELECT d.delegation_id,d.dr_code,r.underlying_code,d.owner_user_id,"
            "d.dr_quantity,d.created_epoch FROM dr_voting_delegations d "
            "JOIN depositary_receipts r USING(dr_code) WHERE d.proxy_user_id=? "
            "AND d.status='active' ORDER BY d.delegation_id DESC LIMIT ?",
            (str(user_id), max(1, min(100, int(limit)))),
        ).fetchall()
    return [dict(row) for row in rows]


def user_dividend_payments(user_id, limit=100):
    """Return the authenticated user's recent dividend receipts, grouped by payout currency."""
    domain()  # Apply additive corporate-action schema migrations before querying.
    from functions.money import currency_precision
    with connect_readonly() as connection:
        rows = connection.execute(
            "SELECT p.payment_id,d.asset_code,p.quantity,p.gross_amount,p.tax_amount,"
            "p.net_amount_units,p.quote_currency,p.created_epoch,d.dividend_kind,p.allocation_key,"
            "e.dr_code,e.rule_id,e.treaty_code,e.tax_rate_percent "
            "FROM dividend_payments p JOIN dividend_distributions d USING(distribution_id) "
            "LEFT JOIN dr_dividend_withholding_events e USING(payment_id) "
            "WHERE p.user_id=? ORDER BY p.created_epoch DESC,p.payment_id DESC LIMIT ?",
            (str(user_id), max(1, min(100, int(limit)))),
        ).fetchall()
        result = [dict(row) for row in rows]
        for row in result:
            row['decimal_places'] = currency_precision(connection, row['quote_currency'])
    return result


def user_tax_residency_profile(user_id):
    domain()
    with connect_readonly() as connection:
        row = connection.execute(
            "SELECT nationality,tax_residency FROM users WHERE user_id=?", (str(user_id),)
        ).fetchone()
        if not row:
            raise ValueError("user_not_found")
        countries = [item[0] for item in connection.execute(
            "SELECT nationality FROM country_currencies ORDER BY nationality"
        )]
    return {"nationality": row["nationality"], "taxResidency": row["tax_residency"],
            "countries": countries}


def user_notifications(user_id):
    """The bell inbox: newest first, plus the unread count shown on the badge."""
    domain()
    from managers.notification_manager import NotificationManager
    with connect_readonly() as connection:
        return {"notifications": NotificationManager.list(connection, user_id),
                "unread": NotificationManager.unread_count(connection, user_id)}


def change_notifications(user_id, action, notification_id=None):
    """Opening the panel reads everything; a single notification or the whole inbox can be removed."""
    domain()
    from managers.notification_manager import NotificationManager
    with connect_db() as connection:
        with connection:
            if action == "read-all":
                changed = NotificationManager.mark_all_read(connection, user_id)
            elif action == "delete":
                changed = int(NotificationManager.delete(connection, user_id, int(notification_id)))
            elif action == "delete-all":
                changed = NotificationManager.delete_all(connection, user_id)
            else:
                raise ValueError("invalid_notification_action")
    return {"changed": changed}


def user_stats(user_id, period="all"):
    """The 통계 page: earnings, losses and taxes from existing records, at today's exchange rates."""
    domain()
    from managers.stats_manager import StatsManager
    with connect_readonly() as connection:
        return StatsManager.build(LegacyNames(connection), user_id, period)


def user_payouts(user_id):
    domain()
    from managers.payout_manager import PayoutManager
    with connect_readonly() as connection:
        return {"payouts": PayoutManager.open_for(connection, user_id)}


def choose_payout(user_id, action, payout_id):
    """Exchange now, take a temporary account, or withdraw a temporary account into an own account."""
    domain()
    from managers.payout_manager import PayoutManager
    steps = {"convert": PayoutManager.convert, "temp": PayoutManager.open_temp, "withdraw": PayoutManager.withdraw}
    if action not in steps:
        raise ValueError("invalid_payout_action")
    with connect_db() as connection:
        with connection:
            return {"payout": steps[action](LegacyNames(connection), user_id, int(payout_id))}


def set_user_tax_residency(user_id, residency):
    domain()
    value = str(residency or "").strip() or None
    if value is not None and len(value) > 100:
        raise ValueError("invalid_tax_residency")
    now = int(time.time())
    with connect_db() as connection:
        with connection:
            user = connection.execute(
                "SELECT nationality,tax_residency FROM users WHERE user_id=?", (str(user_id),)
            ).fetchone()
            if not user:
                raise ValueError("user_not_found")
            if value and not connection.execute(
                "SELECT 1 FROM country_currencies WHERE nationality=?", (value,)
            ).fetchone():
                raise ValueError("unknown_tax_residency")
            old = user["tax_residency"]
            connection.execute("UPDATE users SET tax_residency=? WHERE user_id=?",
                               (value, str(user_id)))
            if old != value:
                connection.execute(
                    "INSERT INTO user_tax_residency_events(user_id,old_residency,new_residency,source,recorded_epoch) "
                    "VALUES (?,?,?,?,?)", (str(user_id), old, value, "self_service", now),
                )
    return {"nationality": user["nationality"], "taxResidency": value,
            "effectiveForFutureRegisters": True}


def _credit_report(connection, user_id):
    """Score breakdown for a user, or None on databases without the credit model."""
    if not all(_table_exists(connection, table) for table in
               ("credit_events", "credit_score_history", "loans", "loan_payment_schedule")):
        return None
    from managers.credit_score_manager import CreditScoreManager
    return CreditScoreManager.report(connection, user_id)


def user_credit_report(user_id):
    """Return the authenticated user's credit score factors, events and changes."""
    domain()
    with connect_readonly() as connection:
        return _credit_report(connection, user_id)


def user_loan_schedules(user_id):
    """Return the authenticated user's upcoming loan installment breakdowns."""
    domain()
    from functions.money import currency_precision
    with connect_readonly() as connection:
        loans = [dict(row) for row in connection.execute(
            "SELECT l.loan_id,l.product_code,l.quote_currency,l.outstanding_balance,l.status,"
            "l.rate_type,l.contract_rate,l.next_repricing_epoch,l.benchmark_key,"
            "l.benchmark_tenor_days,l.repricing_lag_seconds,"
            "l.underwriting_dsr,l.underwriting_stress_dsr,l.underwriting_stress_shock_bps,"
            "l.underwriting_fx_stress_shock_percent,"
            "l.origination_pd_12m,"
            "l.collection_status,l.maturity_epoch,l.stage_cure_since_epoch,"
            "(SELECT e.stage FROM loan_ecl_assessments e WHERE e.loan_id=l.loan_id "
            "ORDER BY e.calculated_epoch DESC,e.assessment_id DESC LIMIT 1) current_ecl_stage,"
            "(SELECT e.pd_12m FROM loan_ecl_assessments e WHERE e.loan_id=l.loan_id "
            "ORDER BY e.calculated_epoch DESC,e.assessment_id DESC LIMIT 1) current_ecl_pd_12m "
            "FROM loans l WHERE l.user_id=? "
            "AND l.status IN ('active','defaulted') ORDER BY l.loan_id",
            (str(user_id),),
        ).fetchall()]
        for loan in loans:
            loan["decimal_places"] = currency_precision(connection, loan["quote_currency"])
            loan["installments"] = [dict(row) for row in connection.execute(
                "SELECT schedule_id,installment_number,due_epoch,principal_due,interest_due,fee_due,"
                "principal_paid,interest_paid,fee_paid,amount_paid,status "
                "FROM loan_payment_schedule WHERE loan_id=? AND status NOT IN ('paid','waived') "
                "ORDER BY due_epoch,installment_number LIMIT 12",
                (loan["loan_id"],),
            ).fetchall()]
            loan["rate_resets"] = [dict(row) for row in connection.execute(
                "SELECT old_rate,new_rate,scheduled_epoch,applied_epoch,benchmark_key,"
                "benchmark_tenor_days FROM contract_rate_reset_history "
                "WHERE contract_type='loan' AND contract_id=? "
                "ORDER BY applied_epoch DESC,reset_id DESC LIMIT 3",
                (str(loan["loan_id"]),),
            ).fetchall()]
    return {"loans": loans}


def admin_dr_movements(limit=100):
    """Read-only administrator view of the immutable DR conversion ledger."""
    domain()
    from functions.money import currency_precision
    from decimal import Decimal
    with connect_readonly() as connection:
        rows = [dict(row) for row in connection.execute(
            "SELECT m.movement_id,m.user_id,m.dr_code,d.underlying_code,m.movement_type,"
            "m.dr_quantity,m.underlying_quantity,COALESCE(m.custody_underlying_average_cost,"
            "m.underlying_average_cost) underlying_average_cost,m.holder_underlying_average_cost,"
            "m.holder_underlying_currency,m.recorded_epoch,"
            "COALESCE(m.custody_underlying_currency,"
            "COALESCE((SELECT quote_currency FROM company WHERE company_code=d.underlying_code),"
            "(SELECT quote_currency FROM market_assets WHERE code=d.underlying_code),base_currency_code())) underlying_currency "
            "FROM depositary_receipt_movements m JOIN depositary_receipts d USING(dr_code) "
            "ORDER BY m.recorded_epoch DESC,m.movement_id DESC LIMIT ?",
            (max(1, min(200, int(limit))),),
        ).fetchall()]
        for row in rows:
            places = currency_precision(connection, row["underlying_currency"])
            row["underlying_average_cost_text"] = f"{Decimal(str(row['underlying_average_cost'] or 0)):.{places}f}"
            holder_currency = row["holder_underlying_currency"] or row["underlying_currency"]
            holder_places = currency_precision(connection, holder_currency)
            row["holder_underlying_average_cost_text"] = f"{Decimal(str(row['holder_underlying_average_cost'] if row['holder_underlying_average_cost'] is not None else row['underlying_average_cost'] or 0)):.{holder_places}f}"
            row["holder_underlying_currency"] = holder_currency
            row["decimal_places"] = places
    return {"movements": rows}


def admin_dr_custody_events(limit=100):
    """Read-only simulator audit of DR instruction, custody-check and settlement steps."""
    domain()
    with connect_readonly() as connection:
        rows = [dict(row) for row in connection.execute(
            "SELECT e.event_id,e.reference_key,e.event_sequence,e.event_type,e.dr_code,"
            "d.underlying_code,e.user_id,e.movement_type,e.dr_quantity,"
            "e.underlying_quantity,e.recorded_epoch,i.status AS instruction_status "
            "FROM dr_custody_process_events e JOIN depositary_receipts d USING(dr_code) "
            "LEFT JOIN dr_custody_instructions i USING(reference_key) "
            "ORDER BY e.recorded_epoch DESC,e.event_id DESC LIMIT ?",
            (max(1, min(500, int(limit))),),
        ).fetchall()]
    return {"events": rows}


def admin_dr_deviation_history(limit=100, dr_code=None):
    """Read-only DR reference-price observations and alert transitions."""
    domain()
    from managers.dr_deviation_monitor_manager import DrDeviationMonitorManager
    with connect_readonly() as connection:
        return DrDeviationMonitorManager.history_conn(connection, limit, dr_code)


def _quote_row(connection, code):
    """Only the stored quote and trading state. Bond risk metrics belong to the full instrument."""
    # The one-second stock poll needs a single indexed lookup across the
    # two listing tables. Only plan the product queries on a miss.
    row = connection.execute(
        "SELECT code,price,quote_currency,status FROM market_assets WHERE code=? AND status IN ('active','suspended') "
        "UNION ALL SELECT company_code,share_price,quote_currency,trading_status FROM company "
        "WHERE company_code=? AND status='active' LIMIT 1", (code, code),
    ).fetchone()
    if row is not None:
        return row
    return connection.execute(
        "SELECT product_code AS code,unit_price AS price,quote_currency,status FROM investment "
        "WHERE product_code=? AND status='active' "
        "UNION ALL SELECT product_code,market_price,quote_currency,status FROM treasury_bond_products "
        "WHERE product_code=? AND status='active' LIMIT 1", (code, code),
    ).fetchone()


def instrument_quote(code):
    """Read the latest quote, including a frozen price during a trading halt."""
    domain()
    as_of = int(time.time())
    with connect_readonly() as connection:
        row = _quote_row(connection, code)
    return None if row is None else {"code": row["code"], "price": row["price"], "status": row["status"],
                                     "quoteCurrency": row["quote_currency"], "asOf": as_of}


def book(code):
    domain()
    with connect_readonly() as connection:
        if _quote_row(connection, code) is None:
            return None
        rows = connection.execute(
            "SELECT side,limit_price,SUM(remaining_quantity) AS quantity,COUNT(*) AS order_count "
            "FROM market_orders WHERE asset_code=? AND status IN ('open','partial') "
            "GROUP BY side,limit_price", (code,),
        ).fetchall()
    bids = sorted((dict(row) for row in rows if row["side"] == "buy"), key=lambda row: -row["limit_price"])
    asks = sorted((dict(row) for row in rows if row["side"] == "sell"), key=lambda row: row["limit_price"])
    return {"bids": bids[:12], "asks": asks[:12]}


CHART_RANGES = {"1h": 3600, "1d": 86400, "1w": 604800, "1m": 2592000, "all": None}
# Candle periods mirror the Discord chart: 1m, 5m, 10m, 30m, 1h, 6h, 12h, 1d.
CANDLE_INTERVALS = (60, 300, 600, 1800, 3600, 21600, 43200, 86400)
DEFAULT_CANDLE_INTERVAL = {"1h": 60, "1d": 600, "1w": 3600, "1m": 21600, "all": 86400}
MAX_CANDLES = 500


def candles(connection, code, start, interval):
    """Fetch two indexed endpoints per bucket, even before a new partition is analyzed."""
    rows = connection.execute(
        "WITH buckets AS ("
        " SELECT (recorded_epoch/?)*? AS bucket,MIN(recorded_epoch) AS first_epoch,"
        " MAX(recorded_epoch) AS last_epoch,MIN(price) AS low,MAX(price) AS high,COUNT(*) AS ticks"
        " FROM market_price_history WHERE asset_code=? AND recorded_epoch>=? GROUP BY bucket"
        " ORDER BY bucket DESC LIMIT ?)"
        " SELECT b.bucket,"
        " (SELECT price FROM market_price_history WHERE asset_code=? AND recorded_epoch=b.first_epoch) AS open,"
        " b.high,b.low,"
        " (SELECT price FROM market_price_history WHERE asset_code=? AND recorded_epoch=b.last_epoch) AS close,"
        " b.ticks FROM buckets b"
        " ORDER BY b.bucket",
        (interval, interval, code, start, MAX_CANDLES, code, code),
    ).fetchall()
    return [{"time": int(row["bucket"]), "open": native_value(row["open"]), "high": native_value(row["high"]),
             "low": native_value(row["low"]), "close": native_value(row["close"]), "ticks": int(row["ticks"])}
            for row in rows]


def candle_volumes(connection, code, start, interval):
    """Traded quantity per candle bucket — the volume the Discord /그래프 indicators use."""
    return {int(row[0]): float(row[1]) for row in connection.execute(
        "SELECT (recorded_epoch/?)*? AS bucket,SUM(quantity) FROM market_trade_history "
        "WHERE asset_code=? AND recorded_epoch>=? GROUP BY bucket", (interval, interval, code, start))}


def chart_indicators(candle_rows, upper, lower):
    """Same calculations and options as the Discord /그래프 chart, aligned to candle_rows."""
    from functions.technical_indicators import UPPER_INDICATORS, LOWER_INDICATORS, calculate_indicators
    upper = [key for key in upper if key in UPPER_INDICATORS]
    lower = [key for key in lower if key in LOWER_INDICATORS and key != "volume"]
    if not candle_rows or not (upper or lower):
        return {"upper": {}, "lower": {}}
    top, bottom = calculate_indicators(candle_rows, upper, lower)
    clean = lambda groups: {key: [{"label": item["label"], "kind": item["kind"], "levels": list(item["levels"]),
                                   "color": "#%02x%02x%02x" % tuple(item["color"]),
                                   "values": [None if value is None or not math.isfinite(value) else round(value, 6) for value in item["values"]]}
                                  for item in series] for key, series in groups.items()}
    return {"upper": clean(top), "lower": clean(bottom)}


def chart_catalog():
    from functions.technical_indicators import UPPER_INDICATORS, LOWER_INDICATORS
    return {"upper": [{"key": key, "label": label} for key, label in UPPER_INDICATORS.items()],
            "lower": [{"key": key, "label": label} for key, label in LOWER_INDICATORS.items()]}


def _chart_points(connection, code, start):
    """Sample the latest 5,000 prices before transfer, retaining both endpoints."""
    # n - pos is the zero-based offset from the oldest tick in this window.
    # The candle query still reads every tick, including intrabar highs/lows.
    rows = connection.execute(
        "WITH latest AS ("
        " SELECT recorded_epoch,price FROM market_price_history "
        " WHERE asset_code=? AND recorded_epoch>=? ORDER BY recorded_epoch DESC LIMIT 5000"
        "), ranked AS ("
        " SELECT recorded_epoch,price,ROW_NUMBER() OVER (ORDER BY recorded_epoch DESC) AS pos,"
        " COUNT(*) OVER () AS n FROM latest"
        ") SELECT recorded_epoch,price FROM ranked "
        "WHERE pos=1 OR MOD(n-pos,(n+1199)/1200)=0 ORDER BY recorded_epoch",
        (code, start),
    )
    return [{"time": int(row["recorded_epoch"]), "price": native_value(row["price"])} for row in rows]


def chart(code, range_key, interval=None, upper=(), lower=(), with_catalog=False):
    if range_key not in CHART_RANGES:
        raise ValueError("unsupported_chart_range")
    if interval is None:
        interval = DEFAULT_CANDLE_INTERVAL[range_key]
    if interval not in CANDLE_INTERVALS:
        raise ValueError("unsupported_candle_interval")
    item = next(iter(instruments(only_code=code)), None)
    if not item:
        return None
    start = 0 if CHART_RANGES[range_key] is None else int(time.time()) - CHART_RANGES[range_key]
    with connect_readonly() as connection:
        points = _chart_points(connection, code, start)
        candle_rows = candles(connection, code, start, interval)
        volumes = candle_volumes(connection, code, candle_rows[0]["time"], interval) if candle_rows else {}
    for row in candle_rows:
        row["volume"] = volumes.get(row["time"], 0.0)
    return {"instrument": item, "points": points, "candles": candle_rows,
            "interval": interval, "range": range_key,
            "indicators": chart_indicators(candle_rows, upper, lower),
            **({"catalog": chart_catalog()} if with_catalog else {})}


MAX_DRAWINGS = 200


def ensure_drawings_table(connection):
    connection.execute("""CREATE TABLE IF NOT EXISTS web_chart_drawings (
        user_id TEXT NOT NULL, asset_code TEXT NOT NULL, drawings TEXT NOT NULL,
        updated_epoch INTEGER NOT NULL, PRIMARY KEY(user_id, asset_code))""")


def _finite(value, *, positive=False):
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise ValueError("invalid_drawing")
    if positive and value <= 0:
        raise ValueError("invalid_drawing")
    return float(value)


def normalize_drawings(value):
    """Keep only time/price anchors so drawings survive zoom and interval changes."""
    if not isinstance(value, list) or len(value) > MAX_DRAWINGS:
        raise ValueError("invalid_drawing")
    result = []
    for item in value:
        if not isinstance(item, dict):
            raise ValueError("invalid_drawing")
        drawing_id, kind, anchors = item.get("id"), item.get("type"), item.get("anchors")
        expected = {"trend": 2, "horizontal": 1}.get(kind)
        if (not isinstance(drawing_id, str) or not 1 <= len(drawing_id) <= 64 or not expected or
                not isinstance(anchors, list) or len(anchors) != expected):
            raise ValueError("invalid_drawing")
        result.append({"id": drawing_id, "type": kind, "anchors": [
            {"time": _finite(anchor.get("time") if isinstance(anchor, dict) else None),
             "price": _finite(anchor.get("price") if isinstance(anchor, dict) else None, positive=True)}
            for anchor in anchors
        ]})
    return result


def get_drawings(user_id, code):
    with connect_db(timeout=2) as connection:
        ensure_drawings_table(connection)
        row = connection.execute(
            "SELECT drawings FROM web_chart_drawings WHERE user_id=? AND asset_code=?", (user_id, code),
        ).fetchone()
    return json.loads(row[0]) if row else []


def save_drawings(user_id, code, drawings):
    if not isinstance(code, str) or not 1 <= len(code) <= 80:
        raise ValueError("instrument_not_found")
    drawings = normalize_drawings(drawings)
    with connect_db(timeout=2) as connection:
        ensure_drawings_table(connection)
        if drawings:
            connection.execute(
                "INSERT INTO web_chart_drawings(user_id,asset_code,drawings,updated_epoch) VALUES (?,?,?,?) "
                "ON CONFLICT(user_id,asset_code) DO UPDATE SET drawings=excluded.drawings,"
                "updated_epoch=excluded.updated_epoch",
                (user_id, code, json.dumps(drawings, separators=(",", ":")), int(time.time())),
            )
        else:
            connection.execute(
                "DELETE FROM web_chart_drawings WHERE user_id=? AND asset_code=?", (user_id, code),
            )
    return drawings


def market_sweep_price(code, side, quantity):
    """Price that fills `quantity` against the resting opposite side right now.

    The engine only books limit orders, so a market order is placed as a limit at the
    worst level it must reach. Without enough opposite depth it is rejected rather than
    left resting at a stale price.
    """
    opposite = "sell" if side == "buy" else "buy"
    with connect_readonly() as connection:
        rows = connection.execute(
            "SELECT limit_price,SUM(remaining_quantity) AS quantity FROM market_orders "
            "WHERE asset_code=? AND side=? AND status IN ('open','partial') GROUP BY limit_price",
            (code, opposite),
        ).fetchall()
    levels = sorted(((native_value(row["limit_price"]), row["quantity"] or 0) for row in rows), key=lambda level: level[0], reverse=side == "sell")
    needed = quantity
    for level_price, level_quantity in levels:
        needed -= level_quantity
        if needed <= 0:
            return level_price
    if not levels:
        raise ValueError("상대 호가가 없어 시장가 주문을 낼 수 없습니다.")
    raise ValueError(f"시장가로 체결할 수 있는 수량은 {quantity - needed:g}주입니다. 수량을 줄이거나 지정가로 주문해주세요.")


def execute_order(user_id, payload):
    from decimal import Decimal
    if not isinstance(payload, dict):
        raise ValueError("주문 정보를 확인해주세요.")
    code, side = str(payload.get("assetCode", "")).strip(), payload.get("side")
    quantity, price = payload.get("quantity"), payload.get("limitPrice")
    if not code or len(code) > 80 or side not in {"buy", "sell"}:
        raise ValueError("종목과 매수·매도 방향을 확인해주세요.")
    if isinstance(quantity, bool) or not isinstance(quantity, int) or quantity < 1:
        raise ValueError("주문 수량은 1 이상의 정수여야 합니다.")
    if payload.get("orderType") == "market":
        price = market_sweep_price(code, side, quantity)
    if isinstance(price, bool) or not isinstance(price, (int, float, str, Decimal)):
        raise ValueError("지정가는 숫자로 입력해주세요.")
    try:
        price = native_value(price)
    except (ArithmeticError, TypeError, ValueError):
        raise ValueError("지정가는 유한한 숫자로 입력해주세요.") from None
    if price <= 0 or price > 10**24:
        raise ValueError("지정가는 0보다 크고 허용 한도 이하여야 합니다.")
    if price == int(price):
        price = int(price)
    if payload.get("orderType") == "current":
        # A "현재가" order carries the price the user confirmed. It is placed only if that is still the latest price at
        # this moment, so the price on screen and the price ordered can never differ.
        latest = instrument_quote(code)
        if latest is None:
            raise ValueError("종목을 찾을 수 없습니다.")
        if latest.get("status") == "suspended":
            raise ValueError("거래중지 종목입니다.")
        latest_price = native_value(latest["price"])
        if latest_price != price:
            raise PriceChanged(latest_price)
    success, message = domain().order_book.place_limit_order(user_id, code, side, quantity, price)
    return success, message



ORDER_REQUEST_TTL = 24 * 3600     # a finished order's key is remembered this long, so a late retry replays it
ORDER_REQUEST_PENDING_TTL = 120   # a claim whose order never finished (crash) is forgotten after this
_ORDER_REQUEST_KEY = re.compile(r"[A-Za-z0-9_-]{8,64}")


class OrderInProgress(Exception):
    """The same clientOrderId is still being processed."""


class PriceChanged(Exception):
    """A current-price order was confirmed at a price that is no longer the latest."""

    def __init__(self, price):
        super().__init__(str(price))
        self.price = price


def ensure_order_requests_table(connection):
    connection.execute("""CREATE TABLE IF NOT EXISTS web_order_requests (
        user_id TEXT NOT NULL, client_order_id TEXT NOT NULL, fingerprint TEXT NOT NULL,
        state TEXT NOT NULL, message TEXT NOT NULL, created_epoch INTEGER NOT NULL,
        PRIMARY KEY(user_id, client_order_id))""")


def _forget_order_request(user_id, key):
    with connect_db(timeout=5) as connection:
        connection.execute("DELETE FROM web_order_requests WHERE user_id=? AND client_order_id=?", (user_id, key))


def execute_order_once(user_id, payload):
    """execute_order with an optional ``clientOrderId`` idempotency key.

    Returns (success, message, replayed). A key that already produced an accepted order replays that answer instead of
    placing a second order; a key still being processed raises OrderInProgress. Rejected orders forget the key, so the
    user can fix the cause and send again with the same key. Without a key this is plain execute_order."""
    key = payload.get("clientOrderId") if isinstance(payload, dict) else None
    if key is None:
        return (*execute_order(user_id, payload), False)
    if not isinstance(key, str) or not _ORDER_REQUEST_KEY.fullmatch(key):
        raise ValueError("주문 요청 번호를 확인해주세요.")
    fingerprint = json.dumps([payload.get(name) for name in ("assetCode", "side", "quantity", "limitPrice", "orderType")],
                             separators=(",", ":"), default=str)
    now = int(time.time())
    try:
        with connect_db(timeout=5) as connection:
            ensure_order_requests_table(connection)
            connection.execute(
                "DELETE FROM web_order_requests WHERE (state='done' AND created_epoch<?) OR (state='pending' AND created_epoch<?)",
                (now - ORDER_REQUEST_TTL, now - ORDER_REQUEST_PENDING_TTL))
            connection.execute(
                "INSERT INTO web_order_requests(user_id,client_order_id,fingerprint,state,message,created_epoch) "
                "VALUES (?,?,?,'pending','',?)", (user_id, key, fingerprint, now))
    except sqlite3.IntegrityError:
        with connect_db(timeout=5) as connection:
            row = connection.execute(
                "SELECT fingerprint,state,message FROM web_order_requests WHERE user_id=? AND client_order_id=?",
                (user_id, key)).fetchone()
        if row and row["fingerprint"] != fingerprint:
            raise ValueError("같은 주문 요청 번호로 다른 주문을 보낼 수 없습니다.") from None
        if row and row["state"] == "done":
            return True, row["message"], True
        raise OrderInProgress() from None
    try:
        success, message = execute_order(user_id, payload)
    except BaseException:
        _forget_order_request(user_id, key)
        raise
    if success:
        with connect_db(timeout=5) as connection:
            connection.execute(
                "UPDATE web_order_requests SET state='done',message=? WHERE user_id=? AND client_order_id=?",
                (str(message), user_id, key))
    else:
        _forget_order_request(user_id, key)
    return success, message, False


def cancel_order(user_id, order_id):
    success, message = domain().order_book.cancel_order(user_id, order_id)
    return success, message


def set_market_state(actor, payload):
    actions = {"close", "open", "pause", "resume", "circuit", "sidecar"}
    action = payload.get("action") if isinstance(payload, dict) else None
    if action not in actions:
        raise ValueError("invalid_market_action")
    result = domain().market_session.control(
        actor, action, stage=payload.get("stage"), exchange_id=payload.get("exchangeId") or "ALL"
    )
    audit_admin_access(actor, f"market_session.{action}", {"exchange_id": payload.get("exchangeId") or "ALL", "stage": payload.get("stage")})
    return result


def set_instrument_status(actor, code, payload):
    status = payload.get("status") if isinstance(payload, dict) else None
    if status not in {"active", "inactive"}:
        raise ValueError("status must be active or inactive")
    item = next(iter(instruments(include_inactive=True, only_code=code)), None)
    if not item:
        return False, "자산 코드를 찾을 수 없습니다."
    category = _instrument_category(code, item, allow_option=True)
    if not category:
        return False, "이 상품 유형의 상태 변경은 아직 지원하지 않습니다."
    result = domain().admin_control.entity(
        actor, category, "restore" if status == "active" else "delete", code,
    )
    return True, result


def _instrument_category(code, item, allow_option=False):
    """Admin category of a listed instrument (bond variants by their feature)."""
    source = item.get("source")
    if source == "investment":
        if item.get("type") == "corporate_bond":
            from managers.admin_control_manager import BOND_FEATURES
            from managers.bond_variants import category_of
            with connect_readonly() as connection:
                row = connection.execute(
                    "SELECT bond_feature,bond_variant FROM investment WHERE product_code=?", (code,)
                ).fetchone()
            return category_of(row[0] if row else None, row[1] if row else None, BOND_FEATURES)
        return {
            "mutual_fund": "fund", "index_fund": "indexfund", "stock_future": "future",
            "commodity_spot": "commodity", "etf": "etf", "etn": "etn", "els": "els",
        }.get(item.get("type"))
    return {"company": "stock", "market_assets": "asset", "treasury_bond": "bond",
            **({"option_contracts": "option"} if allow_option else {})}.get(source)


def edit_instrument(actor, code, payload):
    if not isinstance(payload, dict) or set(payload) - {"name", "price", "supply", "fundCategory", "components"}:
        raise ValueError("상품 설정 필드를 확인해주세요.")
    item = next(iter(instruments(include_inactive=True, only_code=code)), None)
    if not item:
        return False, "자산 코드를 찾을 수 없습니다."
    category = _instrument_category(code, item)
    if not category:
        return False, "이 상품 유형의 설정 변경은 아직 지원하지 않습니다."
    extra = {}
    if item.get("type") == "mutual_fund":
        if "fundCategory" in payload:
            extra["fund_category"] = payload["fundCategory"]
        if "components" in payload:
            if not isinstance(payload["components"], dict):
                raise ValueError("components는 자산 코드별 비중 객체여야 합니다.")
            extra["components"] = payload["components"]
    elif "fundCategory" in payload or "components" in payload:
        raise ValueError("펀드 구성은 일반 펀드에서만 수정할 수 있습니다.")
    result = domain().admin_control.entity(
        actor, category, "edit", code,
        name=payload.get("name", ""), price=payload.get("price", ""),
        supply=payload.get("supply", ""), extra=extra,
    )
    return True, result


def create_fund(actor, payload):
    allowed = {"code", "name", "unitPrice", "totalSupply", "exchangeId", "fundCategory", "components"}
    if not isinstance(payload, dict) or set(payload) - allowed:
        raise ValueError("펀드 생성 필드를 확인해주세요.")
    code = str(payload.get("code", "")).strip()
    name = str(payload.get("name", "")).strip()
    exchange_id = str(payload.get("exchangeId", "")).strip()
    components = payload.get("components")
    if not code or len(code) > 80 or not name or not exchange_id:
        raise ValueError("펀드 코드, 이름, 거래소를 입력해주세요.")
    if not isinstance(components, dict) or not components:
        raise ValueError("펀드 구성 자산과 비중을 입력해주세요.")
    result = domain().admin_control.entity(
        actor, "fund", "create", code, name=name,
        price=str(payload.get("unitPrice", "")), supply=str(payload.get("totalSupply", "")),
        extra={
            "exchange_id": exchange_id,
            "fund_category": payload.get("fundCategory"),
            "components": components,
        },
    )
    return True, result


def manage_fund(actor, code, payload=None):
    from managers.fund_manager import FundManager
    manager = FundManager(domain().db)
    with manager.db.readonly() as connection:
        manager._require(connection, actor, code)
    if payload is None:
        with manager.db.readonly() as connection:
            currency = _configured_base_currency(connection)
        return {**manager.snapshot(code), "currency": currency}
    if not isinstance(payload, dict):
        raise ValueError('펀드 작업 내용을 확인해주세요.')
    action = payload.get('action')
    if action in ('activate', 'order', 'cancel', 'rebalance'):   # recorded before the manager runs, so a refused attempt shows too
        audit_admin_access(actor, f"fund.{action}", {"code": code, **{key: value for key, value in payload.items() if key != 'action'}})
    if action == 'activate' and set(payload) <= {'action', 'expectedFunding'}:
        success, message = manager.activate(actor, code, expected_funding=payload.get('expectedFunding'))
    elif action == 'order' and set(payload) == {'action', 'assetCode', 'side', 'quantity', 'price'}:
        success, message = manager.order(actor, code, str(payload['assetCode']).strip(),
                                         payload['side'], payload['quantity'], payload['price'])
    elif action == 'cancel' and set(payload) == {'action', 'orderId'}:
        success, message = manager.cancel(actor, code, payload['orderId'])
    elif action == 'rebalance' and set(payload) == {'action'}:
        result = manager.rebalance(actor, code)
        with manager.db.readonly() as connection:
            result['fund']['currency'] = _configured_base_currency(connection)
        return result
    else:
        raise ValueError('펀드 작업 또는 입력 필드를 확인해주세요.')
    with manager.db.readonly() as connection:
        currency = _configured_base_currency(connection)
    return {'success': success, 'message': str(message).replace('기준 통화', currency), 'fund': {**manager.snapshot(code), 'currency': currency}}


def admin_users(search, kind="people"):
    """Citizens, excluding nation accounts, or company capital accounts.

    The outer table is aliased: on the unified connections ``users.user_id`` is read as a schema prefix and becomes a bare
    ``user_id``, which inside a subquery binds to the subquery's own table and made every list empty on PostgreSQL."""
    term = f"%{search.strip()}%"
    with connect_readonly() as connection:
        has_companies = _table_exists(connection, "company_accounts")
        company = "EXISTS(SELECT 1 FROM company_accounts a WHERE a.user_id=u.user_id)" if has_companies else "0"
        rows = connection.execute(
            "SELECT user_id,nickname,nationality,"
            "cash,credit_score,status,role, "
            f"CASE WHEN {company} THEN 'company' "
            "WHEN EXISTS(SELECT 1 FROM country_treasuries t WHERE t.user_id=u.user_id) THEN 'country' ELSE 'discord' END AS account_type, "
            + ("(SELECT a.company_code FROM company_accounts a WHERE a.user_id=u.user_id)" if has_companies else "NULL")
            + " AS company_code FROM users u WHERE user_id<>? AND (user_id LIKE ? OR nickname LIKE ?) "
            f"AND {'' if kind == 'company' else 'NOT '}{company} "
            + ("" if kind == "company" else
               "AND COALESCE(u.role,'user')<>'nation' "
               "AND NOT EXISTS(SELECT 1 FROM country_treasuries t WHERE t.user_id=u.user_id) ")
            + "ORDER BY CASE status WHEN 'active' THEN 0 ELSE 1 END,nickname LIMIT 100",
            (TREASURY_USER_ID, term, term),
        ).fetchall()
    return [{"userId": row["user_id"], "nickname": row["nickname"],
             "nationality": row["nationality"], "cash": int(row["cash"] or 0),
             "creditScore": int(row["credit_score"] or 0), "status": row["status"],
             "role": row["role"], "accountType": row["account_type"],
             "companyCode": row["company_code"]} for row in rows]


def _table_exists(connection, name):
    return connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,),
    ).fetchone() is not None


def admin_events(limit=50):
    with connect_readonly() as connection:
        if not _table_exists(connection, "market_events"):
            return []
        columns = {row[1] for row in connection.execute("PRAGMA table_info(market_events)")}
        optional = ",".join(
            column if column in columns else f"NULL AS {column}"
            for column in ("target_mode", "target_value", "volatility_percent")
        )
        rows = connection.execute(
            "SELECT event_id,asset_code,event_type,severity,starts_epoch,ends_epoch,created_by,"
            f"{optional} FROM market_events ORDER BY event_id DESC LIMIT ?", (limit,),
        ).fetchall()
    now = int(time.time())
    return [{**dict(row), "active": row["starts_epoch"] <= now < row["ends_epoch"]} for row in rows]


def admin_market_flows(limit=100):
    """Automatic price targets drawn by the market engine, newest first."""
    with connect_readonly() as connection:
        if not _table_exists(connection, "market_auto_target_history"):
            return []
        rows = connection.execute(
            "SELECT history_id,asset_code,anchor_price,target_price,start_epoch,end_epoch "
            "FROM market_auto_target_history ORDER BY history_id DESC LIMIT ?", (limit,)).fetchall()
    now = int(time.time())
    return [{**dict(row), "change_percent": (row["target_price"] / row["anchor_price"] - 1) * 100,
             "active": row["start_epoch"] <= now < row["end_epoch"]} for row in rows]


# Log tables an administrator may clear: (table, id column, condition that keeps a row deletable).
LOG_TABLES = {
    "events": ("market_events", "event_id", "ends_epoch<=:now"),
    "flows": ("market_auto_target_history", "history_id", "1=1"),
    "jobs": ("web_bot_jobs", "job_id", "status IN ('done','failed')"),
}
LOG_NAMES = {"events": "시장 사건", "flows": "알고리즘 시장 흐름", "jobs": "봇 작업"}


def admin_log_delete(actor, log, payload):
    """Delete log rows: the given ids, or every deletable one with all=true.

    Running market events and pending bot jobs are never deleted. The immutable
    administrator audit trail is intentionally not exposed by this endpoint.
    """
    if log not in LOG_TABLES:
        raise ValueError("삭제할 기록 종류를 확인해주세요.")
    table, key, keep = LOG_TABLES[log]
    params = {"now": int(time.time())}
    if payload.get("all") is True:
        scope = "1=1"
    else:
        ids = payload.get("ids")
        if (not isinstance(ids, list) or not ids or len(ids) > 1000
                or any(isinstance(i, bool) or not isinstance(i, int) for i in ids)):
            raise ValueError("삭제할 기록을 골라 주세요.")
        scope = f"{key} IN ({','.join(f':i{n}' for n in range(len(ids)))})"
        params.update({f"i{n}": value for n, value in enumerate(ids)})
    with connect_db(timeout=5) as connection:
        if not _table_exists(connection, table):
            return f"✅ 삭제할 {LOG_NAMES[log]}이 없습니다."
        where = f"({keep}) AND {scope}"
        if log == "events" and _table_exists(connection, "market_event_targets"):
            connection.execute(f"DELETE FROM market_event_targets WHERE event_id IN (SELECT event_id FROM market_events WHERE {where})", params)
        removed = connection.execute(f"DELETE FROM {table} WHERE {where}", params).rowcount
        _audit_db(connection, actor, f"log.{log}.delete", {"all": payload.get("all") is True,
                                                            "ids": payload.get("ids"), "removed": removed})
    skipped = " 진행 중인 사건은 삭제하지 않습니다." if log == "events" else " 대기·처리 중인 작업은 삭제하지 않습니다." if log == "jobs" else ""
    return f"✅ {LOG_NAMES[log]} {removed}건을 삭제했습니다.{skipped if not removed or payload.get('all') is True else ''}"


def admin_audit(limit=50):
    with connect_readonly() as connection:
        if not _table_exists(connection, "admin_audit"):
            return []
        rows = connection.execute(
            "SELECT audit_id,actor_id,action,payload,recorded_epoch FROM admin_audit "
            "ORDER BY audit_id DESC LIMIT ?", (limit,),
        ).fetchall()
    entries = []
    for row in rows:
        try:
            payload = json.loads(row["payload"])
        except (TypeError, json.JSONDecodeError):
            payload = {"raw": row["payload"]}
        entries.append({"auditId": row["audit_id"], "actorId": row["actor_id"], "action": row["action"],
                        "payload": payload, "time": float(row["recorded_epoch"])})
    return entries


def admin_approval_gate(handler, user_id, path, payload):
    """Two-person approval of high-risk admin writes (functions/admin_approval.py, off by default). False when the 409 was already sent."""
    from functions import admin_approval
    handler._approval_use = None
    if not isinstance(payload, dict) or ("approvalId" not in payload and admin_approval.risk_action(path, payload) is None):
        return True
    user = identity(user_id)
    if not user or user["role"] != "admin":
        return True
    with connect_db(timeout=5) as connection:
        state, request_id = admin_approval.gate(connection, user["userId"], path, payload)
    if state == "needs":
        handler.send_json(409, {"error": "approval_required", "approvalRequestId": request_id,
                                "message": f"이중 승인이 필요합니다. 다른 관리자가 요청 {request_id}번을 승인한 뒤 같은 요청에 approvalId를 붙여 다시 보내세요."})
        return False
    if request_id is not None:
        handler._approval_use = (request_id, user["userId"])
    return True


def audit_admin_access(actor_id, action, payload):
    """Append a minimal audit event for sensitive administrator reads."""
    with connect_db(timeout=5) as connection:
        if not _table_exists(connection, "admin_audit"):
            raise ValueError("admin_audit_unavailable")
        record_admin_audit(connection, actor_id, str(action), payload)


def admin_funding_cashflow(bank_id, currency=None):
    """Current active wholesale funding cashflow for a known bank ID."""
    from functions.banks import bank_issuer
    from managers.funding_manager import FundingManager

    with connect_readonly() as plain:
        connection = LegacyNames(plain)
        issuer = bank_issuer(connection, bank_id)
        report = FundingManager.cashflow_projection(connection, issuer, now=time.time())
    if currency:
        report['cashflows'] = [row for row in report['cashflows'] if row['currency_code'] == currency]
    for row in report['cashflows']:
        for field in ('principal_minor_units', 'interest_minor_units', 'total_minor_units'):
            row[field] = str(row[field])
    return report


def admin_alm_report(bank_id):
    """Capital, leverage, LCR and NSFR of one bank for an administrator (read-only)."""
    from functions.banks import bank_issuer
    from managers.alm_manager import ALMManager

    with connect_readonly() as plain:
        connection = LegacyNames(plain)
        issuer = bank_issuer(connection, bank_id)
        return ALMManager.report(connection, issuer, now=time.time())


def admin_funding_overview(bank_id):
    """Limits, draws and the maturity profile of one bank's wholesale funding (read-only)."""
    from functions.banks import bank_issuer
    from managers.funding_manager import FundingManager

    with connect_readonly() as plain:
        connection = LegacyNames(plain)
        issuer = bank_issuer(connection, bank_id)
        return FundingManager.overview(connection, issuer, now=time.time())


def admin_bank_journal_report(issuer, currency=None, since_epoch=None):
    """Read-only bank-book controls for an administrator's audit workbench."""
    from managers.bank_journal import BankJournal
    from managers.accounting_journal import AccountingJournal
    from functions.money import currency_precision
    from decimal import Decimal

    def money_text(value, places):
        amount = Decimal(str(value or 0))
        return f"{amount:.{places}f}"

    from functions.banks import bank_issuer
    with connect_readonly() as plain:
        # The shared ledger managers still write legacy product./assets. prefixes.
        connection = LegacyNames(plain)
        # Banks are named by their ID; the books are keyed by the issuer name.
        issuer = bank_issuer(connection, issuer)
        trial_balance = BankJournal.trial_balance(connection, issuer, currency)
        common_currencies = [str(row[0]) for row in connection.execute(
            "SELECT DISTINCT currency_code FROM accounting_entries "
            "WHERE ledger_scope='institution' AND entity_id=? "
            + ("AND currency_code=? " if currency else "")
            + "ORDER BY currency_code",
            (str(issuer), str(currency).upper()) if currency else (str(issuer),),
        ).fetchall()]
        common_trial_balance = []
        for common_currency in common_currencies:
            places = currency_precision(connection, common_currency)
            scale = 10 ** places
            for row in AccountingJournal.trial_balance(
                    connection, ledger_scope="institution", entity_id=issuer,
                    currency_code=common_currency):
                common_trial_balance.append({
                    **row,
                    "debit_amount": money_text(Decimal(row["debit_units"]) / scale, places),
                    "credit_amount": money_text(Decimal(row["credit_units"]) / scale, places),
                    "balance_amount": money_text(Decimal(row["balance_units"]) / scale, places),
                })
        financial_close_control = AccountingJournal.reconcile_all_financial_ledgers(connection)
        for row in (financial_close_control["common_trial_balance"]["totals"]
                    + financial_close_control["common_trial_balance"]["accounts"]):
            scale = 10 ** row["decimal_places"]
            # Units can exceed what a browser number holds; send them as text.
            for field in ("debit", "credit", "difference", "balance"):
                if f"{field}_units" in row:
                    row[f"{field}_amount"] = money_text(
                        Decimal(row[f"{field}_units"]) / scale, row["decimal_places"])
                    row[f"{field}_units"] = str(row[f"{field}_units"])
        common_journal_reconciliation = financial_close_control["common_journal_checks"]
        # The close control already audited every scope; reuse its rows.
        common_journal_unbalanced = [
            {key: value for key, value in finding.items() if key != "status"}
            for finding in financial_close_control["common_trial_balance"]["findings"]
            if finding["status"] == "unbalanced_entry"]
        amount_snapshot_findings = financial_close_control["amount_snapshot_findings"]
        unbalanced = BankJournal.audit_unbalanced(connection, issuer)
        deposit_reconciliation = BankJournal.reconcile_customer_deposits(connection, issuer)
        loan_reconciliation = BankJournal.reconcile_loan_receivables(connection, issuer)
        loan_schedule_reconciliation = BankJournal.reconcile_loan_payment_schedules(
            connection, issuer,
        )
        ecl_allowance_reconciliation = BankJournal.reconcile_ecl_allowances(connection, issuer)
        chargeoff_memo_reconciliation = BankJournal.reconcile_charged_off_balances(
            connection, issuer,
        )
        deposit_insurance_reconciliation = BankJournal.reconcile_deposit_insurance_claims(
            connection, issuer,
        )
        insurance_claims = [dict(row) for row in connection.execute(
            "SELECT c.user_id,c.account_number,a.quote_currency AS currency_code,"
            "c.covered_amount,c.uninsured_amount,c.payout_currency,c.payout_amount,"
            "c.payout_amount_minor_units,c.payout_decimal_places,c.resolved_epoch "
            "FROM accounts.deposit_insurance_claims c "
            "LEFT JOIN accounts.accounts a ON a.account_number=c.account_number "
            "WHERE c.issuer=? ORDER BY c.resolved_epoch DESC,c.claim_id DESC LIMIT 100",
            (str(issuer),),
        ).fetchall()]
        reconciliation = BankJournal.reconcile_institution_results(
            connection, issuer, since_epoch=since_epoch,
        )
        from managers.rate_manager import RateManager
        maturity_gap = RateManager.institution_maturity_gap(connection, issuer)
        liquidity_stress = RateManager.institution_liquidity_stress(connection, issuer)
        rate_stress = RateManager.institution_rate_stress(connection, issuer)
        fixed_rate_eve_stress = RateManager.institution_fixed_rate_eve_stress(connection, issuer)
        fx_stress = RateManager.institution_fx_stress(connection, issuer)
        institution = RateManager.institution_components(connection, issuer)
        balance_sheet = RateManager.institution_balance_sheet(connection, issuer)
        risk_report = balance_sheet["rwa_report"]
        from managers.credit_risk_manager import CreditRiskManager
        credit_stress = CreditRiskManager.portfolio_default_stress(connection, issuer)
        correlated_credit_stress = CreditRiskManager.correlated_default_stress(
            connection, issuer,
        )
        borrower_concentration = CreditRiskManager.borrower_concentration_stress(
            connection, issuer
        )
        capital_ratio = (float(institution["effective_equity"]) / risk_report["amount"]
                         if risk_report["amount"] > 0 else None)
        leverage_exposure = max(
            0.0, float(balance_sheet["deposits"])+float(institution["effective_equity"])
        )
        leverage_ratio = (float(institution["effective_equity"])/leverage_exposure
                          if leverage_exposure > 0 else None)
        prudential = {"issuer": str(issuer), "currency": balance_sheet["base_currency"],
                      "decimalPlaces": currency_precision(connection, balance_sheet["base_currency"]),
                      "status": institution["status"],
                      "effectiveEquity": institution["effective_equity"],
                      "riskWeightedAssets": risk_report["amount"],
                      "capitalRatioPercent": capital_ratio * 100 if capital_ratio is not None else None,
                      "targetCapitalRatioPercent": institution["target_capital_ratio"] * 100,
                      "leverageExposure": leverage_exposure,
                      "leverageRatioPercent": leverage_ratio*100 if leverage_ratio is not None else None,
                      "minimumLeverageRatioPercent": RateManager.MIN_LEVERAGE_RATIO*100,
                      "exposureCount": risk_report["exposureCount"],
                      "cashCollateralCovered": risk_report["cashCollateralCovered"],
                      "weightedComponents": risk_report["weightedComponents"],
                      "method": risk_report["method"]}
        for row in trial_balance:
            places = currency_precision(connection, row["currency_code"])
            scale = 10 ** places
            row["debit_amount"] = money_text(Decimal(row["debit_units"]) / scale, places)
            row["credit_amount"] = money_text(Decimal(row["credit_units"]) / scale, places)
            row["balance_amount"] = money_text(Decimal(row["balance_units"]) / scale, places)
            row["decimal_places"] = places
        for row in unbalanced:
            places = currency_precision(connection, row["currency_code"])
            scale = 10 ** places
            row["debit_amount"] = money_text(Decimal(row["debit_units"]) / scale, places)
            row["credit_amount"] = money_text(Decimal(row["credit_units"]) / scale, places)
        for row in reconciliation:
            places = currency_precision(connection, row["currency_code"])
            row["ledger_amount_text"] = money_text(row["ledger_amount"], places)
            row["journal_amount_text"] = (money_text(row["journal_amount"], places)
                                           if row["journal_amount"] is not None else None)
            row["difference_text"] = (money_text(row["difference"], places)
                                      if row["difference"] is not None else None)
        for row in deposit_reconciliation:
            scale = 10 ** row["decimal_places"]
            row["account_balance"] = money_text(Decimal(row["account_units"]) / scale,
                                                row["decimal_places"])
            row["journal_balance"] = money_text(Decimal(row["journal_units"]) / scale,
                                                row["decimal_places"])
            row["difference"] = money_text(Decimal(row["difference_units"]) / scale,
                                           row["decimal_places"])
        for row in loan_reconciliation:
            scale = 10 ** row["decimal_places"]
            row["account_balance"] = money_text(Decimal(row["account_units"]) / scale,
                                                row["decimal_places"])
            row["journal_balance"] = money_text(Decimal(row["journal_units"]) / scale,
                                                row["decimal_places"])
            row["difference"] = money_text(Decimal(row["difference_units"]) / scale,
                                           row["decimal_places"])
        for row in ecl_allowance_reconciliation:
            scale = 10 ** row["decimal_places"]
            row["account_balance"] = money_text(Decimal(row["account_units"]) / scale,
                                                row["decimal_places"])
            row["journal_balance"] = money_text(Decimal(row["journal_units"]) / scale,
                                                row["decimal_places"])
            row["difference"] = money_text(Decimal(row["difference_units"]) / scale,
                                           row["decimal_places"])
        for row in deposit_insurance_reconciliation:
            if row["decimal_places"] is None:
                row["claim_amount"] = row["journal_amount"] = row["difference"] = None
                continue
            scale = 10 ** row["decimal_places"]
            row["claim_amount"] = money_text(Decimal(row["claim_units"]) / scale,
                                             row["decimal_places"])
            row["journal_amount"] = (money_text(Decimal(row["journal_units"]) / scale,
                                                 row["decimal_places"])
                                      if row["journal_units"] is not None else None)
            row["difference"] = (money_text(Decimal(row["difference_units"]) / scale,
                                            row["decimal_places"])
                                 if row["difference_units"] is not None else None)
        for row in insurance_claims:
            row["currency_code"] = str(row["currency_code"] or balance_sheet["base_currency"])
            places = currency_precision(connection, row["currency_code"])
            row["covered_amount_text"] = money_text(row["covered_amount"], places)
            row["uninsured_amount_text"] = money_text(row["uninsured_amount"], places)
            row["decimal_places"] = places
            if row["payout_currency"] and row["payout_amount_minor_units"] is not None:
                payout_places = currency_precision(connection, row["payout_currency"])
                row["payout_amount_text"] = money_text(
                    Decimal(row["payout_amount_minor_units"]) / (10 ** payout_places),
                    payout_places,
                )
                row["payout_decimal_places"] = payout_places
            elif row["payout_currency"] and row["payout_amount"] is not None:
                payout_places = currency_precision(connection, row["payout_currency"])
                row["payout_amount_text"] = money_text(row["payout_amount"], payout_places)
                row["payout_decimal_places"] = payout_places
    return {"issuer": str(issuer), "currency": currency,
            "trialBalance": trial_balance, "unbalancedEntries": unbalanced,
            "resultReconciliation": reconciliation,
            "depositReconciliation": deposit_reconciliation,
            "loanReconciliation": loan_reconciliation,
            "loanScheduleReconciliation": loan_schedule_reconciliation,
            "eclAllowanceReconciliation": ecl_allowance_reconciliation,
            "chargeoffMemoReconciliation": chargeoff_memo_reconciliation,
            "depositInsuranceReconciliation": deposit_insurance_reconciliation,
            "depositInsuranceClaims": insurance_claims,
            "commonJournalReconciliation": common_journal_reconciliation,
            # Hundreds of thousands of snapshot findings once made this response 130 MB; the page
            # shows the first 100 and the count (all snapshot findings are in amountSnapshotAudit).
            "financialCloseControl": {
                **{key: value for key, value in financial_close_control.items()
                   if key not in ("findings", "amount_snapshot_findings", "foreign_key_findings")},
                "findingCount": len(financial_close_control["findings"]),
                "foreignKeyFindingCount": len(financial_close_control["foreign_key_findings"]),
                "findings": financial_close_control["findings"][:100],
            },
            "commonTrialBalance": common_trial_balance,
            "commonJournalUnbalancedEntries": common_journal_unbalanced,
            "amountSnapshotAudit": {
                "findingCount": len(amount_snapshot_findings),
                "findings": amount_snapshot_findings[:100],
                "status": "clean" if not amount_snapshot_findings else "attention_required",
            },
            "maturityGap": maturity_gap,
            "liquidityStress": liquidity_stress, "rateStress": rate_stress,
            "fixedRateEveStress": fixed_rate_eve_stress, "fxStress": fx_stress,
            "prudential": prudential, "creditStress": credit_stress,
            "correlatedCreditStress": correlated_credit_stress,
            "borrowerConcentrationStress": borrower_concentration}


def admin_compliance_overview(nationality=None):
    """Return bounded, privacy-minimal KYC/AML queues for active administrators."""
    from functions.money import currency_precision
    from decimal import Decimal
    with connect_readonly() as connection:
        kyc_sql = ("SELECT user_id,status,risk_tier,reviewed_by,reviewed_epoch,expires_epoch,updated_epoch "
                   "FROM kyc_profiles")
        aml_columns = {row[1] for row in connection.execute(
            "PRAGMA table_info(aml_alerts)"
        ).fetchall()}
        aml_unit_columns = "amount_minor_units,amount_decimal_places," if {
            "amount_minor_units", "amount_decimal_places"
        } <= aml_columns else ""
        alert_sql = ("SELECT alert_id,user_id,nationality,rule_code,reference_key,currency_code,amount,"
                     f"{aml_unit_columns}"
                     "status,outcome_code,opened_epoch,reviewed_by,reviewed_epoch FROM aml_alerts")
        params = ()
        if nationality:
            kyc_sql += " WHERE user_id IN (SELECT user_id FROM users WHERE nationality=?)"
            alert_sql += " WHERE nationality=?"
            params = (str(nationality),)
        kyc_sql += " ORDER BY updated_epoch DESC LIMIT 100"
        alert_sql += " AND status<>'closed' ORDER BY opened_epoch DESC LIMIT 100" if nationality else " WHERE status<>'closed' ORDER BY opened_epoch DESC LIMIT 100"
        profiles = [dict(row) for row in connection.execute(kyc_sql, params).fetchall()]
        from functions.time_utils import validate_epoch
        for row in profiles:
            if row["expires_epoch"] is None:
                continue
            try:
                row["expires_epoch"] = validate_epoch(row["expires_epoch"])
            except ValueError:
                row["expires_epoch"] = None
                if row["status"] == "verified":
                    row["status"] = "expired"
            else:
                if row["status"] == "verified" and row["expires_epoch"] <= time.time():
                    row["status"] = "expired"
        alerts = [dict(row) for row in connection.execute(alert_sql, params).fetchall()]
        for row in alerts:
            places = currency_precision(connection, row["currency_code"])
            value = (Decimal(int(row["amount_minor_units"])).scaleb(
                -int(row["amount_decimal_places"])
            ) if "amount_minor_units" in row else Decimal(str(row["amount"] or 0)))
            row["amount_text"] = f"{value:.{places}f}"
        rule_sql = "SELECT nationality,currency_code,large_transaction_limit,rolling_24h_amount_limit,rolling_24h_count_limit,enabled,updated_epoch FROM aml_monitoring_rules"
        if nationality:
            rule_sql += " WHERE nationality=?"
        rule_sql += " ORDER BY nationality"
        rules = [dict(row) for row in connection.execute(rule_sql, params).fetchall()]
        kyc_event_sql = ("SELECT e.event_id,e.user_id,e.actor_id,e.event_type,e.prior_status,e.new_status,"
                         "e.prior_risk_tier,e.new_risk_tier,e.reason_code,e.recorded_epoch "
                         "FROM kyc_profile_events e")
        aml_event_sql = ("SELECT e.event_id,e.alert_id,e.actor_id,e.event_type,e.prior_status,e.new_status,"
                         "e.outcome_code,e.recorded_epoch,a.nationality,a.user_id "
                         "FROM aml_case_events e JOIN aml_alerts a ON a.alert_id=e.alert_id")
        if nationality:
            kyc_event_sql += " JOIN users u ON u.user_id=e.user_id WHERE u.nationality=?"
            aml_event_sql += " WHERE a.nationality=?"
        kyc_event_sql += " ORDER BY e.recorded_epoch DESC LIMIT 100"
        aml_event_sql += " ORDER BY e.recorded_epoch DESC LIMIT 100"
        kyc_events = [dict(row) for row in connection.execute(kyc_event_sql, params).fetchall()]
        aml_events = [dict(row) for row in connection.execute(aml_event_sql, params).fetchall()]
        scenario_sql = ("SELECT nationality,scenario_key,probability,pd_multiplier,lgd_multiplier,updated_epoch "
                        "FROM credit_risk_scenarios")
        ecl_columns = {row[1] for row in connection.execute(
            "PRAGMA table_info(loan_ecl_assessments)"
        ).fetchall()}
        loan_columns = {row[1] for row in connection.execute(
            "PRAGMA table_info(loans)"
        ).fetchall()}
        risk_grade_column = "e.risk_grade" if "risk_grade" in ecl_columns else "NULL AS risk_grade"
        nonaccrual_column = "l.nonaccrual_since_epoch" if "nonaccrual_since_epoch" in loan_columns else "NULL AS nonaccrual_since_epoch"
        ecl_sql = ("SELECT e.assessment_id,e.loan_id,e.as_of_day,e.stage,e.pd_12m,e.lifetime_pd,e.lgd,"
                   "e.ead,e.expected_loss,e.discount_factor,e.quote_currency,e.scenario,"
                   "e.effective_interest_rate,e.expected_loss_time_years,e.macro_pd_multiplier,"
                   f"e.calculated_epoch,{risk_grade_column},{nonaccrual_column},u.nationality "
                   "FROM loan_ecl_assessments e JOIN loans l USING(loan_id) "
                   "JOIN users u ON u.user_id=l.user_id")
        if nationality:
            scenario_sql += " WHERE nationality=?"
            ecl_sql += " WHERE u.nationality=?"
        scenario_sql += " ORDER BY nationality,CASE scenario_key WHEN 'optimistic' THEN 1 WHEN 'base' THEN 2 ELSE 3 END"
        ecl_sql += " ORDER BY e.calculated_epoch DESC LIMIT 100"
        scenarios = [dict(row) for row in connection.execute(scenario_sql, params).fetchall()]
        try:
            support_exists = bool(connection.execute(
                "PRAGMA accounts.table_info(loan_credit_support)"
            ).fetchall())
        except Exception:
            support_exists = False
        credit_support = []
        policy_overrides = []
        future_commitments = []
        collateral_recovery = []
        if support_exists:
            support_sql = ("SELECT s.support_id,s.loan_id,s.party_user_id,s.support_type,"
                           "s.exposure_share_bps,s.underwriting_dti,s.underwriting_dsr,"
                           "s.guarantee_limit_minor_units,s.quote_currency,"
                           "s.guarantee_recovery_bps,s.recovery_days,s.recovery_cost_bps,"
                           "s.seniority_rank,s.active,s.updated_epoch FROM accounts.loan_credit_support s")
            if nationality:
                support_sql += " JOIN accounts.loans l ON l.loan_id=s.loan_id JOIN users.users u ON u.user_id=l.user_id WHERE u.nationality=?"
            support_sql += " ORDER BY s.updated_epoch DESC LIMIT 100"
            credit_support = [dict(row) for row in connection.execute(support_sql, params).fetchall()]
            policy_overrides = [dict(row) for row in connection.execute(
                "SELECT nationality,product_code,pd_multiplier,grade_a_max,grade_b_max,"
                "grade_c_max,grade_d_max,grade_e_max,grade_f_max,updated_epoch,updated_by "
                "FROM accounts.credit_risk_policy_overrides "
                + ("WHERE nationality=? " if nationality else "")
                + "ORDER BY nationality,product_code LIMIT 200", params,
            ).fetchall()]
            future_commitments = [dict(row) for row in connection.execute(
                "SELECT c.loan_id,c.committed_limit_minor_units,l.quote_currency,"
                "c.credit_conversion_factor_bps,c.expires_epoch,c.active,c.updated_epoch,c.updated_by "
                "FROM accounts.loan_future_commitments c JOIN accounts.loans l USING(loan_id) "
                "JOIN users.users u ON u.user_id=l.user_id "
                + ("WHERE u.nationality=? " if nationality else "")
                + "ORDER BY c.updated_epoch DESC LIMIT 100", params,
            ).fetchall()]
            for commitment in future_commitments:
                places = currency_precision(connection, commitment["quote_currency"])
                commitment["decimal_places"] = places
                commitment["committed_limit_text"] = f"{Decimal(int(commitment['committed_limit_minor_units'])).scaleb(-places):.{places}f}"
            collateral_recovery = [dict(row) for row in connection.execute(
                "SELECT c.collateral_id,c.loan_id,c.asset_code,c.seniority_rank,c.recovery_days,"
                "c.recovery_cost_bps,c.last_value,l.quote_currency,c.status,u.nationality "
                "FROM accounts.loan_collateral_assets c JOIN accounts.loans l USING(loan_id) "
                "JOIN users.users u ON u.user_id=l.user_id "
                + ("WHERE u.nationality=? " if nationality else "")
                + "ORDER BY c.collateral_id DESC LIMIT 100", params,
            ).fetchall()]
        ecl_assessments = [dict(row) for row in connection.execute(ecl_sql, params).fetchall()]
        from managers.credit_risk_manager import CreditRiskManager
        ecl_backtest = CreditRiskManager.backtest_12m(connection, nationality)
        ecl_backtest["gradeTransitions"] = CreditRiskManager.grade_transition_report(
            connection, nationality,
        )["transitions"]
        ecl_backtest["gradeTransitionMethod"] = (
            "per-loan first grade to latest grade; simulator-only, not an independent migration matrix"
        )
        for row in ecl_assessments:
            places = currency_precision(connection, row["quote_currency"])
            row["decimal_places"] = places
            row["ead_text"] = f"{Decimal(str(row['ead'])):.{places}f}"
            row["expected_loss_text"] = f"{Decimal(str(row['expected_loss'])):.{places}f}"
        try:
            has_chargeoff_events = bool(connection.execute(
                "PRAGMA accounts.table_info(loan_chargeoff_events)"
            ).fetchall())
        except Exception:
            has_chargeoff_events = False
        chargeoff_events = ([dict(row) for row in connection.execute(
            "SELECT e.event_id,e.loan_id,e.event_key,e.event_type,e.amount_minor_units,"
            "e.decimal_places,e.currency_code,e.actor_id,e.created_epoch,e.memo,u.nationality "
            "FROM accounts.loan_chargeoff_events e JOIN accounts.loans l USING(loan_id) "
            "JOIN users.users u ON u.user_id=l.user_id "
            + ("WHERE u.nationality=? " if nationality else "")
            + "ORDER BY e.event_id DESC LIMIT 100", params,
        ).fetchall()] if has_chargeoff_events else [])
    return {"kycProfiles": profiles, "amlAlerts": alerts, "amlRules": rules,
            "kycEvents": kyc_events, "amlEvents": aml_events,
            "creditRiskScenarios": scenarios, "creditSupport": credit_support,
            "creditPolicyOverrides": policy_overrides,
            "futureCommitments": future_commitments,
            "collateralRecovery": collateral_recovery, "chargeoffEvents": chargeoff_events,
            "eclAssessments": ecl_assessments,
            "eclBacktest": ecl_backtest}


# $도움말 is a Discord view; the dashboard shows the same pages on its own.
# $주총 sends Discord DMs, so it is queued for the running bot (web_bot_jobs).
NATIONAL_DISCORD_ONLY = {"도움말"}
NATIONAL_READ_COMMANDS = {"내지갑", "내주문", "옵션체인", "내외환", "환율", "기준금리", "법정최고이자", "검색", "그래프", "호가",
                          "전체자산확인", "국적확인", "국채목록"}


def national_command_specs():
    from functions.admin_prefix import NATIONAL, NATIONAL_COMMANDS
    return {
        name: [{"label": label, "default": default,
                "required": not ("비우면" in label or "선택" in label), "long": "JSON" in label}
               for label, default in NATIONAL[name]]
        for name in sorted(NATIONAL_COMMANDS - NATIONAL_DISCORD_ONLY)
    }


def run_national_command(actor, payload):
    """Run a $ national command as the treasury, exactly like the Discord form."""
    from functions.admin_prefix import ActionModal
    command = str(payload.get("command", "")).strip().removeprefix("$")
    specs = national_command_specs()
    if command not in specs:
        raise ValueError("알 수 없는 국가 명의 명령어입니다.")
    values = payload.get("values", [])
    fields = specs[command]
    if (not isinstance(values, list) or len(values) != len(fields) or
            any(not isinstance(value, str) or len(value) > 4000 for value in values)):
        raise ValueError("입력값을 확인해주세요.")
    values = [value.strip() for value in values]
    for field, value in zip(fields, values):
        if field["required"] and not value:
            raise ValueError(f"{field['label']}을(를) 입력해주세요.")
    if command == "주총":
        return queue_shareholder_meeting(actor, {"code": values[0], "place": values[1]})
    from decimal import InvalidOperation
    from database.db_manager import DBManager
    form = SimpleNamespace(bot=domain().bot, command=command, owner=actor)
    try:
        with DBManager.admin_scope(actor):
            result = ActionModal._execute(form, values)
    except (KeyError, InvalidOperation, sqlite3.IntegrityError) as exc:
        raise ValueError(str(exc) or "명령어를 처리하지 못했습니다.") from exc
    _read_cache.invalidate()
    kind = "national_command.read" if command in NATIONAL_READ_COMMANDS else "national_command"   # reads are not off-hours writes
    audit_admin_access(actor, kind, {"command": command, "values": {
        field["label"]: "***" if "비밀번호" in field["label"] else value for field, value in zip(fields, values)}})
    return str(result or "완료했습니다.")


def admin_command_catalog():
    from managers.admin_commands_manager import COMMANDS, USAGE, CREATE_ARGS
    try:
        from functions.admin_embeds import creation_argument_lines
        # The Discord embed text uses Markdown emphasis the dashboard shows as plain text.
        creation_help = creation_argument_lines().replace("**", "").replace("`", "")
    except Exception:
        creation_help = "\n".join(f"{kind}: {' '.join(args)}" for kind, args in CREATE_ARGS.items())
    return {
        "commands": [{"name": name, "usage": USAGE.get(name, "")} for name in sorted(COMMANDS)],
        "national": [{"name": name, "fields": fields} for name, fields in national_command_specs().items()],
        "discordOnly": sorted(NATIONAL_DISCORD_ONLY),
        "creationHelp": creation_help,
    }


# Tables the dashboard must never expose or edit: credentials, the audit trail
# itself, and per-user web state.
DB_EDITOR_HIDDEN = {"web_auth_credentials", "admin_audit", "admin_audit_delete_grant", "web_chart_drawings",
                    "web_order_requests",
                    # approval evidence and login sessions: editing them would forge a second administrator
                    "admin_approval_requests", "admin_approval_decisions", "admin_approval_uses", "admin_role_changes", "oidc_store"}
DB_EDITOR_PAGE_SIZE = 50
DB_VALUE_TYPES = (str, int, float, type(None))
# Secrets stay hidden in the editor and the audit trail; they can still be overwritten.
SENSITIVE_COLUMNS = {"password", "password_hash", "salt"}
HIDDEN_VALUE = "<hidden>"


def _editable_tables(connection):
    rows = connection.execute(
        "SELECT name,sql FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
    ).fetchall()
    return {row["name"]: "WITHOUT ROWID" not in str(row["sql"] or "").upper()
            for row in rows if row["name"] not in DB_EDITOR_HIDDEN}


def _table_columns(connection, table):
    return [{"name": row["name"], "type": row["type"] or "", "notNull": bool(row["notnull"]),
             "primaryKey": bool(row["pk"]), "default": row["dflt_value"]}
            for row in connection.execute(f'PRAGMA table_info("{table}")')]


def _require_table(connection, table):
    tables = _editable_tables(connection)
    if not isinstance(table, str) or table not in tables:
        raise ValueError("table_not_found")
    return tables[table]


def _cell(value):
    return f"<blob {len(value)} bytes>" if isinstance(value, (bytes, memoryview)) else value


def _masked(row):
    return {key: HIDDEN_VALUE if key in SENSITIVE_COLUMNS and value is not None else _cell(value)
            for key, value in row.items()}


def _db_value(value):
    if isinstance(value, bool):
        return int(value)
    if not isinstance(value, DB_VALUE_TYPES) or (isinstance(value, float) and not math.isfinite(value)):
        raise ValueError("invalid_value")
    if isinstance(value, str) and len(value) > 20000:
        raise ValueError("invalid_value")
    return value


def _db_changes(columns, values):
    names = {column["name"] for column in columns}
    if not isinstance(values, dict) or not values or set(values) - names:
        raise ValueError("invalid_columns")
    return {name: _db_value(value) for name, value in values.items()}


def db_tables():
    with connect_readonly() as connection:
        tables = _editable_tables(connection)
        return [{"name": name, "editable": editable, "columns": _table_columns(connection, name)}
                for name, editable in tables.items()]


def db_rows(table, search="", offset=0):
    offset = max(0, int(offset))
    with connect_readonly() as connection:
        has_rowid = _require_table(connection, table)
        columns = _table_columns(connection, table)
        where, params = "", []
        term = str(search or "").strip()
        if term:
            where = " WHERE " + " OR ".join(f'CAST("{column["name"]}" AS TEXT) LIKE ?' for column in columns)
            params = [f"%{term}%"] * len(columns)
        rowid = "rowid AS __rowid__," if has_rowid else ""
        order = " ORDER BY rowid DESC" if has_rowid else ""
        total = connection.execute(f'SELECT COUNT(*) FROM "{table}"{where}', params).fetchone()[0]
        rows = connection.execute(
            f'SELECT {rowid}* FROM "{table}"{where}{order} LIMIT ? OFFSET ?',
            (*params, DB_EDITOR_PAGE_SIZE, offset),
        ).fetchall()
    return {"table": table, "editable": has_rowid, "columns": columns, "total": int(total),
            "offset": offset, "pageSize": DB_EDITOR_PAGE_SIZE,
            "rows": [_masked({key: row[key] for key in row.keys()}) for row in rows]}


def _audit_db(connection, actor, action, payload):
    if _table_exists(connection, "admin_audit"):
        record_admin_audit(connection, actor, action, payload)


def _row_snapshot(connection, table, rowid):
    row = connection.execute(f'SELECT * FROM "{table}" WHERE rowid=?', (rowid,)).fetchone()
    if not row:
        raise ValueError("row_not_found")
    return _masked({key: row[key] for key in row.keys()})


def db_update(actor, table, rowid, values):
    with connect_db(timeout=5) as connection:
        if not _require_table(connection, table):
            raise ValueError("table_not_editable")
        changes = _db_changes(_table_columns(connection, table), values)
        changes = {key: value for key, value in changes.items()
                   if not (key in SENSITIVE_COLUMNS and value == HIDDEN_VALUE)}
        if not changes:
            raise ValueError("invalid_columns")
        before = _row_snapshot(connection, table, rowid)
        assignments = ",".join(f'"{name}"=?' for name in changes)
        connection.execute(f'UPDATE "{table}" SET {assignments} WHERE rowid=?', (*changes.values(), rowid))
        after = _row_snapshot(connection, table, rowid)
        _audit_db(connection, actor, "db.update", {"table": table, "rowid": rowid,
                  "before": {key: before[key] for key in changes}, "after": {key: after[key] for key in changes}})
    _read_cache.invalidate()
    return after


def db_insert(actor, table, values):
    with connect_db(timeout=5) as connection:
        if not _require_table(connection, table):
            raise ValueError("table_not_editable")
        changes = _db_changes(_table_columns(connection, table), values)
        names = ",".join(f'"{name}"' for name in changes)
        marks = ",".join("?" for _ in changes)
        rowid = connection.execute(f'INSERT INTO "{table}"({names}) VALUES ({marks})', tuple(changes.values())).lastrowid
        row = _row_snapshot(connection, table, rowid)
        _audit_db(connection, actor, "db.insert", {"table": table, "rowid": rowid, "values": row})
    _read_cache.invalidate()
    return {"__rowid__": rowid, **row}


def db_delete(actor, table, rowid):
    with connect_db(timeout=5) as connection:
        if not _require_table(connection, table):
            raise ValueError("table_not_editable")
        before = _row_snapshot(connection, table, rowid)
        connection.execute(f'DELETE FROM "{table}" WHERE rowid=?', (rowid,))
        _audit_db(connection, actor, "db.delete", {"table": table, "rowid": rowid, "values": before})
    _read_cache.invalidate()


# ---------------------------------------------------------------------------
# Product management for every product kind ($상품생성/$상품수정/$상품삭제)
# ---------------------------------------------------------------------------
PRODUCT_KINDS = {
    # profile: (Korean label, dashboard group, $상품생성 kind token)
    "stock": ("주식", "market", "company"),
    "asset": ("시장 자산", "market", "asset"), "etf": ("ETF", "market", "etf"),
    "dr": ("주식예탁증서(DR)", "market", "dr"),
    "future": ("주식선물", "market", "future"), "corporatebond": ("회사채", "market", "corporatebond"),
    "fund": ("일반 펀드", "market", "fund"), "indexfund": ("인덱스 펀드", "market", "indexfund"),
    "commodity": ("현물 원자재", "market", "commodity"), "bond": ("국채", "market", "bond"),
    "option": ("옵션", "market", "option"), "els": ("ELS", "market", "els"),
    "saving": ("저축", "finance", "saving"), "loan": ("대출", "finance", "loan"),
    "currency": ("통화", "finance", "currency"),
    "etn": ("ETN", "market", "etn"),
    "convertiblebond": ("전환사채 (CB)", "market", "convertiblebond"),
    "warrantbond": ("신주인수권부사채 (BW)", "market", "warrantbond"),
    "abs": ("자산유동화증권 (ABS)", "market", "abs"), "mbs": ("주택저당증권 (MBS)", "market", "mbs"),
    "abcp": ("자산유동화기업어음 (ABCP)", "market", "abcp"),
    "cp": ("기업어음 (CP)", "market", "cp"), "st": ("전자단기사채 (ST)", "market", "st"),
    "cd": ("양도성예금증서 (CD)", "market", "cd"), "issuednote": ("발행어음", "market", "issuednote"),
    "zerocoupon": ("할인채 (제로쿠폰)", "market", "zerocoupon"),
    "cma": ("CMA", "finance", "cma"), "ima": ("IMA (종합투자계좌)", "finance", "ima"),
    "wrap": ("랩어카운트", "finance", "wrap"),
}
# Savings and foreign-currency accounts share one form in the dashboard; only the
# account currency (and therefore who can open it) differs.
SAVING_FAMILY = {"saving"}
SAVING_FIELDS = ("name", "account_kind", "quote_currency", "interest_rate", "deposit_amount", "maturity_days",
                 "interest_cycle", "compound_type", "issuer", "installment_amount", "installment_cycle_seconds",
                 "kind_terms", "transaction_policy")
PRODUCT_PROTECTED = {"created_at", "created_epoch", "sold_amount", "writer_id", "contract_id",
                     "issued_contracts", "status", "trading_status", "product_type", "outstanding_contracts",
                     "collateral_account", "settled_epoch", "max_shareholder_id", "bond_variant"}


def _profile_category(profile):
    return "stock" if profile == "preferred" else profile


def _profile_table(profile):
    from managers.admin_control_manager import ENTITIES
    table, key, _price, _supply = ENTITIES[_profile_category(profile)]
    return table, key


def _form_fields(profile):
    from managers.admin_commands_manager import CREATE_ARGS
    return SAVING_FIELDS if profile in SAVING_FAMILY else CREATE_ARGS[profile]


def product_catalog():
    from managers.admin_commands_manager import OPTIONAL_ARGS, TEXT_ARGS
    from managers.admin_control_manager import EXAMPLES
    from managers.deposit_accounts import ACCOUNT_KINDS, KIND_TERMS
    from functions.admin_embeds import ARG_LABELS
    from functions.banks import bank_ids
    kinds = []
    with connect_readonly() as connection:
        banks = bank_ids(connection)
        for profile, (label, group, token) in PRODUCT_KINDS.items():
            table, key = _profile_table(profile)
            columns = {row["name"]: row["type"] or "" for row in connection.execute(f'PRAGMA table_info("{table}")')}
            fields = [{"key": field,
                       "label": "발행총액" if profile == "bond" and field == "total_supply"
                                else ("결제 통화" if profile == "dr" else "통장 화폐") if field == "quote_currency"
                                else "발행 은행 ID" if field == "issuer"
                                else "통장 종류" if field == "account_kind"
                                else "거래 허용 범위" if field == "transaction_policy"
                                else "종류별 약관 (JSON · 비우면 현실 기본값)" if field == "kind_terms"
                                else "자동 납입 금액" if field == "installment_amount"
                                else "자동 납입 주기 (초 또는 1일·1주·1달)" if field == "installment_cycle_seconds"
                                else "상장 거래소 (새 법인은 비상장 · 법인 자본에서 상장)" if field == "exchange_id" and profile == "stock"
                                else ARG_LABELS.get(field, field),
                       "optional": field in OPTIONAL_ARGS.get(profile, ()) or field in ("account_kind", "installment_amount", "installment_cycle_seconds", "kind_terms", "transaction_policy"),
                       "text": field in TEXT_ARGS or field in ("quote_currency", "account_kind", "kind_terms", "transaction_policy"),
                       **({"choices": ACCOUNT_KINDS, "terms": KIND_TERMS} if field == "account_kind" else {})}
                      for field in _form_fields(profile)]
            listed = {field["key"] for field in fields} | {key}
            example = dict(EXAMPLES.get(_profile_category(profile), {}))
            if "issuer" in example:
                # The default bank is offered by its ID; blank when it has none yet.
                example["issuer"] = banks.get(example["issuer"], "")
            advanced = [{"key": name, "label": ARG_LABELS.get(name, name), "type": kind}
                        for name, kind in columns.items() if name not in listed and name not in PRODUCT_PROTECTED
                        and (name not in {"settlement_delay_seconds", "issue_fee_bps", "redeem_fee_bps"}
                             or profile == "dr")]
            kinds.append({"kind": profile, "token": token, "label": label, "group": group,
                          "family": "saving" if profile in SAVING_FAMILY else profile,
                          "fields": fields, "advanced": advanced,
                          "example": example,
                          "editable": profile not in {"els"}})
    return {"kinds": kinds}


def _product_kind(source, row):
    from managers.admin_control_manager import KINDS, BOND_FEATURES, SAVING_KINDS
    if source == "company":
        return "stock"
    if source == "investment":
        if row.get("product_type") == "corporate_bond":
            from managers.bond_variants import category_of
            return category_of(row.get("bond_feature"), row.get("bond_variant"), BOND_FEATURES)
        return next((kind for kind, value in KINDS.items() if value == row.get("product_type")), None)
    if source == "saving":
        kind = row.get("product_kind") or "saving"
        return next((name for name, value in SAVING_KINDS.items() if value == kind), "saving")
    if source == "market_assets" and row.get("type") == "depositary_receipt":
        return "dr"
    return {"market_assets": "asset", "treasury_bond_products": "bond", "option_contracts": "option",
            "liability": "loan", "currencies": "currency"}.get(source)


PRODUCT_SOURCES = (
    ("company", "company_code", "share_price"), ("market_assets", "code", "price"),
    ("investment", "product_code", "unit_price"), ("treasury_bond_products", "product_code", "market_price"),
    ("option_contracts", "contract_code", "strike_price"), ("saving", "product_code", "interest_rate"),
    ("liability", "product_code", "interest_rate"), ("currencies", "code", "reference_rate"),
)


def product_list(group):
    if group not in {"market", "finance"}:
        raise ValueError("invalid_group")
    from functions.banks import bank_ids
    rows = []
    with connect_readonly() as connection:
        banks = bank_ids(connection)
        for table, key, headline in PRODUCT_SOURCES:
            if not _table_exists(connection, table):
                continue
            for row in connection.execute(f'SELECT * FROM "{table}"'):
                item = dict(row)
                kind = _product_kind(table, item)
                if not kind or PRODUCT_KINDS[kind][1] != group:
                    continue
                product = {"code": str(item[key]), "name": str(item.get("name") or item.get("underlying_code") or item[key]),
                             "kind": kind, "status": item.get("status") or "active",
                             "exchangeId": item.get("exchange_id"), "currency": item.get("quote_currency"),
                             "value": item.get(headline),
                             # The kind's own form columns, so each kind's bento lists what matters for it.
                             "fields": {field: _cell(banks.get(item[field], item[field]) if field == "issuer" else item[field])
                                        for field in _form_fields(kind) if field in item}}
                if table == "company":
                    product["tradingStatus"] = item.get("trading_status")
                if table == "market_assets" and item.get("type") == "depositary_receipt":
                    program = connection.execute(
                        "SELECT * FROM depositary_receipts WHERE dr_code=?", (str(item[key]),)
                    ).fetchone()
                    if program:
                        dr_program = {
                            "underlyingCode": program["underlying_code"],
                            "receiptType": program["receipt_type"],
                            "depositaryBank": program["depositary_bank"],
                            "custodian": program["custodian"],
                            "underlyingPerReceipt": float(program["underlying_per_receipt"]),
                            "receiptSupply": int(program["receipt_supply"]),
                            "depositedUnderlyingQuantity": float(program["deposited_underlying_quantity"]),
                            "programStatus": program["program_status"],
                        }
                        custody = connection.execute(
                            "SELECT COALESCE(SUM(CASE WHEN movement_type='issue' THEN underlying_quantity "
                            "ELSE -underlying_quantity END),0) AS underlying_quantity,"
                            "COALESCE(SUM(CASE WHEN movement_type='issue' THEN dr_quantity "
                            "ELSE -dr_quantity END),0) AS receipt_quantity "
                            "FROM depositary_receipt_movements WHERE dr_code=?", (str(item[key]),),
                        ).fetchone()
                        dr_program["custodiedUnderlyingQuantity"] = max(0, int(custody["underlying_quantity"] or 0))
                        dr_program["outstandingReceiptQuantity"] = max(0, int(custody["receipt_quantity"] or 0))
                        underlying = connection.execute(
                            "SELECT share_price AS price,quote_currency FROM company WHERE company_code=? "
                            "UNION ALL SELECT price,quote_currency FROM market_assets WHERE code=? LIMIT 1",
                            (program["underlying_code"], program["underlying_code"]),
                        ).fetchone()
                        if underlying and float(underlying["price"] or 0) > 0:
                            dr_program["underlyingPrice"] = native_value(underlying["price"])
                            dr_program["underlyingCurrency"] = str(underlying["quote_currency"] or connection.execute("SELECT base_currency_code()").fetchone()[0])
                            try:
                                from managers.currency_manager import CurrencyManager
                                fx = float(CurrencyManager.quote(
                                    connection, dr_program["underlyingCurrency"],
                                    str(item.get("quote_currency") or connection.execute("SELECT base_currency_code()").fetchone()[0]),
                                ))
                                dr_program.update(dr_reference_metrics(
                                    item.get("price"), dr_program["underlyingPrice"],
                                    dr_program["underlyingPerReceipt"], fx,
                                ))
                            except (KeyError, TypeError, ValueError, OverflowError, ZeroDivisionError):
                                pass
                        product["drProgram"] = dr_program
                rows.append(product)
    return sorted(rows, key=lambda item: (item["kind"], item["name"].casefold(), item["code"]))


def _locate_product(connection, code, kind=None):
    for table, key, _headline in PRODUCT_SOURCES:
        if not _table_exists(connection, table):
            continue
        row = connection.execute(f'SELECT * FROM "{table}" WHERE "{key}"=?', (code,)).fetchone()
        if row:
            found = _product_kind(table, dict(row))
            if found and (kind is None or found == kind):
                return found, dict(row)
    raise ValueError("상품 코드를 찾을 수 없습니다.")


def _shareholders(connection, code):
    """Aggregate holders across every share class issued by this organization."""
    company = connection.execute(
        "SELECT c.share_issuance_id,s.organization_code FROM company c "
        "LEFT JOIN share_issuances s ON s.issuance_id=c.share_issuance_id "
        "WHERE c.company_code=?", (code,),
    ).fetchone()
    asset_codes = [str(code)]
    total_shares = 0
    if company and company[1]:
        issues = connection.execute(
            "SELECT c.company_code,c.total_shares FROM share_issuances s "
            "JOIN company c ON c.share_issuance_id=s.issuance_id "
            "WHERE s.organization_code=? ORDER BY c.company_code", (company[1],),
        ).fetchall()
        if issues:
            asset_codes = [str(row[0]) for row in issues]
            total_shares = sum(float(row[1] or 0) for row in issues)
    if not total_shares:
        total = connection.execute("SELECT total_shares FROM company WHERE company_code=?", (code,)).fetchone()
        total_shares = float(total[0] or 0) if total else 0
    placeholders = ",".join("?" for _ in asset_codes)
    holders = connection.execute(
        "SELECT a.user_id,COALESCE(NULLIF(u.nickname,''),a.user_id) AS name,SUM(a.quantity) AS quantity "
        "FROM user_assets a LEFT JOIN users u ON u.user_id=a.user_id "
        f"WHERE a.asset_code IN ({placeholders}) GROUP BY a.user_id "
        "HAVING SUM(a.quantity)>0 ORDER BY quantity DESC", asset_codes,
    ).fetchall()
    result = {"totalShares": total_shares,
              "holders": [{"userId": row[0], "name": row[1], "quantity": float(row[2])} for row in holders]}
    if company and company[1]:
        result.update(_company_voting_distributions(connection, str(company[1])))
    return result


def _company_voting_distributions(connection, root_code):
    """Build direct and ultimate voting-right distributions across share classes."""
    from collections import defaultdict

    organization_for_account = {}
    issuer_account_for_org = {}
    org_names = {str(row[0]): str(row[1] or row[0]) for row in connection.execute(
        "SELECT organization_code,name FROM organizations")}
    for row in connection.execute(
        "SELECT ca.user_id,s.organization_code FROM company_accounts ca "
        "JOIN company c ON c.company_code=ca.company_code "
        "JOIN share_issuances s ON s.issuance_id=c.share_issuance_id"):
        organization_for_account[str(row[0])] = str(row[1])
        issuer_account_for_org.setdefault(str(row[1]), str(row[0]))
    # Country accounts are real shareholders; only the internal system treasury
    # is excluded from voting and beneficial-owner distributions.
    treasury_ids = {str(TREASURY_USER_ID)}
    names = {str(row[0]): str(row[1] or row[0]) for row in connection.execute(
        "SELECT user_id,nickname FROM users")}
    cache = {}

    def organization_votes(org_code):
        if org_code in cache:
            return cache[org_code]
        totals = Decimal(0)
        holders = defaultdict(Decimal)
        names_for_holders = {}
        for row in connection.execute(
            "SELECT c.company_code,c.total_shares,s.voting_rights_per_share "
            "FROM share_issuances s JOIN company c ON c.share_issuance_id=s.issuance_id "
            "WHERE s.organization_code=?", (org_code,)):
            asset_code, supply_raw, votes_raw = row
            try:
                supply, votes_per_share = Decimal(str(supply_raw or 0)), Decimal(str(votes_raw or 0))
            except Exception:
                continue
            if not supply.is_finite() or not votes_per_share.is_finite() or supply <= 0 or votes_per_share <= 0:
                continue
            issue_holders = defaultdict(Decimal)
            for lot in connection.execute(
                "SELECT a.user_id,SUM(a.quantity),COALESCE(NULLIF(u.nickname,''),a.user_id) "
                "FROM user_assets a LEFT JOIN users u ON u.user_id=a.user_id "
                "WHERE a.asset_code=? GROUP BY a.user_id", (str(asset_code),)):
                try:
                    quantity = Decimal(str(lot[1] or 0))
                except Exception:
                    continue
                if quantity.is_finite() and quantity > 0:
                    issue_holders[str(lot[0])] += quantity
                    names_for_holders[str(lot[0])] = str(lot[2] or lot[0])
            excluded = sum((qty for holder, qty in issue_holders.items()
                            if holder in treasury_ids or holder == issuer_account_for_org.get(org_code)), Decimal(0))
            totals += max(Decimal(0), supply - excluded) * votes_per_share
            for holder, quantity in issue_holders.items():
                if holder not in treasury_ids and holder != issuer_account_for_org.get(org_code):
                    holders[holder] += quantity * votes_per_share
        cache[org_code] = (totals, dict(holders), names_for_holders)
        return cache[org_code]

    total_votes, direct_holders, direct_names = organization_votes(root_code)
    direct_held = sum(direct_holders.values(), Decimal(0))
    direct_unissued = max(Decimal(0), total_votes - direct_held)
    direct = [{"userId": holder, "name": direct_names.get(holder, names.get(holder, holder)),
               "votingRights": str(amount)}
              for holder, amount in sorted(direct_holders.items(), key=lambda pair: (-pair[1], pair[0]))]
    if direct_unissued:
        direct.append({"userId": "__unissued__", "name": "미보유(유통 전)",
                       "votingRights": str(direct_unissued)})

    effective = defaultdict(Decimal)
    effective_names = {}
    residue = Decimal(0)
    trace_count = 0

    def trace(org_code, path, weight):
        nonlocal residue, trace_count
        trace_count += 1
        if trace_count > 50000:
            residue += weight
            return
        denominator, owners, owner_names = organization_votes(org_code)
        if denominator <= 0:
            residue += weight
            return
        held = sum(owners.values(), Decimal(0))
        residue += weight * max(Decimal(0), denominator - held) / denominator
        for holder, votes in owners.items():
            portion = weight * votes / denominator
            next_org = organization_for_account.get(holder)
            if not next_org:
                effective[holder] += portion
                effective_names[holder] = owner_names.get(holder, names.get(holder, holder))
            elif next_org in path or len(path) >= 8:
                label = org_names.get(next_org, next_org)
                effective[f"__loop__:{next_org}"] += portion
                effective_names[f"__loop__:{next_org}"] = "순환·하위 법인 보유 · " + label
            else:
                trace(next_org, path | {next_org}, portion)

    if total_votes > 0:
        trace(root_code, {root_code}, total_votes)
    effective_rows = [{"userId": holder, "name": effective_names.get(holder, holder),
                       "votingRights": str(amount)}
                      for holder, amount in sorted(effective.items(), key=lambda pair: (-pair[1], pair[0]))]
    if residue:
        effective_rows.append({"userId": "__unattributed__", "name": "미보유·간접 의결권 미귀속",
                               "votingRights": str(residue)})
    return {"totalVotingRights": str(total_votes), "votingHolders": direct,
            "effectiveVotingHolders": effective_rows}


def product_detail(code):
    with connect_readonly() as connection:
        kind, row = _locate_product(connection, code)
        values = {}
        for field in _form_fields(kind):
            if field == "components":
                values[field] = ",".join(f"{item['asset_code']}:{item['weight']:g}" for item in connection.execute(
                    "SELECT asset_code,weight FROM fund_components WHERE product_code=? ORDER BY asset_code", (code,)))
            elif field == "dividend_per_share":
                values[field] = (f"{row.get('dividend_percent') or 0:g}%" if row.get("dividend_mode") == "percent"
                                 else row.get("dividend_per_share"))
            elif field == "nationality" and kind == "currency":
                found = connection.execute("SELECT nationality FROM country_currencies WHERE currency_code=? LIMIT 1", (code,)).fetchone()
                values[field] = found[0] if found else None
            elif field == "issuer":
                from functions.banks import bank_ids
                values[field] = bank_ids(connection).get(row.get(field), row.get(field))
            else:
                values[field] = row.get(field)
        if kind == "dr":
            program = connection.execute(
                "SELECT * FROM depositary_receipts WHERE dr_code=?", (code,),
            ).fetchone()
            if program:
                for field in ("underlying_code", "underlying_per_receipt", "receipt_type",
                              "depositary_bank", "custodian", "home_exchange_id", "quote_currency"):
                    values[field] = program[field]
        shareholders = _shareholders(connection, code)
    return {"code": code, "kind": kind, "status": row.get("status") or "active", "shareholders": shareholders,
            "values": {key: _cell(value) for key, value in values.items()},
            "row": _masked(row)}


def _convert_product_fields(profile, fields, advanced, columns):
    """Mirror the positional $상품생성 parser for form values, then add raw columns."""
    from managers.admin_commands_manager import TEXT_ARGS, duration_seconds
    from managers.corporate_actions_manager import CorporateActionsManager
    allowed = set(_form_fields(profile))
    if not isinstance(fields, dict) or set(fields) - allowed or not isinstance(advanced, dict):
        raise ValueError("상품 설정 필드를 확인해주세요.")
    result = {}
    for key, raw in fields.items():
        value = str(raw if raw is not None else "").strip()
        if value == "":
            continue
        if key == "components":
            result[key] = {}
            for component in value.split(","):
                asset, separator, weight = component.strip().rpartition(":")
                if not separator or not asset or asset in result[key]:
                    raise ValueError("구성 종목은 종목코드:비중,종목코드:비중 형식입니다.")
                result[key][asset] = float(weight)
        elif key in ("dividend_cycle_seconds", "installment_cycle_seconds"):
            result[key] = duration_seconds(value)
        elif key == "dividend_per_share":
            result.update(CorporateActionsManager.dividend_terms(value))
        elif profile == "els" and key in {"underlyings", "observation_days", "redemption_levels"}:
            result[key] = value
        elif key in TEXT_ARGS or key in ("quote_currency", "account_kind", "kind_terms", "transaction_policy"):
            result[key] = value.upper() if key == "quote_currency" else value
        else:
            try:
                result[key] = json.loads(value)
            except json.JSONDecodeError:
                result[key] = value
    for key, raw in advanced.items():
        if key not in columns or key in PRODUCT_PROTECTED or key in result:
            raise ValueError(f"고급 설정 필드를 확인해주세요: {key}")
        value = _db_value(raw)
        if isinstance(value, str) and re.search(r"INT|REAL|NUM|FLOA|DOUB", columns[key], re.I):
            try:
                value = json.loads(value) if value.strip() else None
            except json.JSONDecodeError:
                pass
        result[key] = value
    return result


def _random_product_code(profile):
    """A free code for a new product left without one: the kind's letters and six random digits, like bank IDs."""
    import random
    prefix = re.sub(r"[^A-Z]", "", str(PRODUCT_KINDS[profile][2]).upper())[:4] or "PRD"
    with connect_readonly() as connection:
        for _ in range(50):
            code = f"{prefix}{random.randrange(10**6):06d}"
            try:
                _locate_product(connection, code)
            except ValueError:
                return code
    raise ValueError("빈 상품 코드를 찾지 못했습니다. 코드를 직접 입력해주세요.")


def product_save(actor, payload):
    from managers.admin_commands_manager import AdminCommandsManager
    from managers.admin_control_manager import ENTITIES
    operation = payload.get("operation")
    profile = payload.get("kind")
    code = str(payload.get("code", "")).strip()
    if operation not in {"create", "edit"} or profile not in PRODUCT_KINDS:
        raise ValueError("상품 종류와 작업을 확인해주세요.")
    if operation == "create" and not code and profile != "option":
        code = _random_product_code(profile)
    if (not code and profile != "option") or len(code) > 80 or re.search(r"\s", code):
        raise ValueError("상품 코드는 공백 없이 1~80자로 입력해주세요.")
    table, _key = _profile_table(profile)
    with connect_readonly() as connection:
        columns = {row["name"]: row["type"] or "" for row in connection.execute(f'PRAGMA table_info("{table}")')}
    fields = _convert_product_fields(profile, payload.get("fields") or {}, payload.get("advanced") or {}, columns)
    bot = domain().bot
    if operation == "create":
        if profile == "stock":
            # Keep a new company private on its own country's OTC market when one
            # exists; NULL means private in a country without an OTC venue.
            nationality = str(fields.get("nationality") or "낙원")
            with connect_readonly() as connection:
                venue = connection.execute(
                    "SELECT exchange_id FROM market_exchanges WHERE nationality=? AND market_type='otc' "
                    "ORDER BY CASE WHEN exchange_id='3DSG' THEN 0 ELSE 1 END,exchange_id LIMIT 1",
                    (nationality,),
                ).fetchone()
            fields["nationality"] = nationality
            fields["exchange_id"] = str(venue[0]) if venue else None
        token = PRODUCT_KINDS[profile][2]
        raw = f"{code} {token} {json.dumps(fields, ensure_ascii=False)}"
        result = AdminCommandsManager(bot).execute(actor, "상품생성", raw)
    else:
        with connect_readonly() as connection:
            kind, row = _locate_product(connection, code, profile)
            if kind == "dr":
                program = connection.execute(
                    "SELECT underlying_code,underlying_per_receipt,receipt_type,depositary_bank,"
                    "custodian,home_exchange_id,quote_currency FROM depositary_receipts WHERE dr_code=?",
                    (code,),
                ).fetchone()
                if program:
                    row.update(dict(program))
        if kind == "els":
            raise ValueError("ELS 발행조건은 변경할 수 없습니다. 모집 중 취소 후 새 상품을 생성해주세요.")
        fields = {key: value for key, value in fields.items() if key not in row or row[key] != value}
        if not fields:
            raise ValueError("변경된 값이 없습니다.")
        category = _profile_category(profile)
        price_key, supply_key = ENTITIES[category][2:]
        if price_key and price_key in fields:
            fields["price"] = fields.pop(price_key)
        if supply_key and supply_key in fields:
            fields["supply"] = fields.pop(supply_key)
        name, price, supply = fields.pop("name", ""), fields.pop("price", ""), fields.pop("supply", "")
        result = bot.admin_control.entity(actor, category, "edit", code, str(name), str(price), str(supply), fields)
    _read_cache.invalidate()
    return str(result)


def product_status(actor, code, active, terminate=False):
    with connect_readonly() as connection:
        kind, row = _locate_product(connection, code)
    if row.get("type") == "depositary_receipt":
        kind = "dr"
    operation = "terminate" if terminate else "restore" if active else "delete"
    result = domain().bot.admin_control.entity(actor, _profile_category(kind), operation, code)
    _read_cache.invalidate()
    return str(result)


def _secondary_shares(payload):
    raw = payload.get("listedShares")
    try:
        shares = int(str(raw).strip())
    except (TypeError, ValueError):
        shares = 0
    if isinstance(raw, bool) or shares <= 0:
        raise ValueError("2차상장 주식 수는 1 이상의 정수로 입력해주세요.")
    return shares


def company_secondary_listing(actor, code, payload):
    """이중상장: list a company's shares on a second exchange as their own trading line, or end it.

    The primary listing stays company.exchange_id. Each secondary listing is a 1:1
    depositary line (receipt_type SECONDARY, code "<company>.<exchange>") with its own
    order book, the venue's trading hours and currency, up to ``listedShares`` shares.
    Holders move shares between the lines through DR issue/redeem conversion; prices
    are pulled back to parity by arbitrage drift. Dividends and votes follow the shares.
    """
    from managers import listing_requirements
    action = str(payload.get("action") or "")
    exchange_id = str(payload.get("exchangeId") or "").strip()
    if action not in {"add", "update", "remove"} or not exchange_id:
        raise ValueError("2차상장 추가·수정·해제와 대상 거래소를 지정해주세요.")
    d = domain()
    with d.db.atomic() as conn:
        role = conn.execute("SELECT role FROM users WHERE user_id=?", (actor,)).fetchone()
        if actor not in BOOTSTRAP_ADMIN_IDS and (not role or str(role["role"]).strip().lower() != "admin"):
            raise ValueError("admin_required")
        row = conn.execute(
            "SELECT c.company_code,c.name,c.status,c.exchange_id,c.total_shares,c.listed_shares,c.share_price,"
            "c.quote_currency,e.market_type FROM company c "
            "LEFT JOIN market_exchanges e ON e.exchange_id=c.exchange_id "
            "WHERE c.company_code=? AND c.share_class='common'", (str(code),)
        ).fetchone()
        if not row or row["status"] != "active":
            raise ValueError("활성 보통주 법인을 찾을 수 없습니다.")
        if action == "remove":
            listing = conn.execute(
                "SELECT dr_code FROM company_secondary_listings WHERE company_code=? AND exchange_id=?",
                (row["company_code"], exchange_id)).fetchone()
            if not listing:
                raise ValueError("해당 거래소의 2차상장을 찾을 수 없습니다.")
            if listing["dr_code"]:
                # Refused while any 2차상장 line is held, pledged or on order: holders redeem first.
                d.bot.admin_control.entity(actor, "dr", "terminate", listing["dr_code"], conn=conn)
            conn.execute("DELETE FROM company_secondary_listings WHERE company_code=? AND exchange_id=?",
                         (row["company_code"], exchange_id))
            message = f"✅ {row['name']}의 {exchange_id} 2차상장을 해제했습니다."
            shares = None
        elif action == "update":
            listing = conn.execute(
                "SELECT dr_code,listed_shares FROM company_secondary_listings WHERE company_code=? AND exchange_id=?",
                (row["company_code"], exchange_id)).fetchone()
            if not listing:
                raise ValueError("해당 거래소의 2차상장을 찾을 수 없습니다.")
            shares = _secondary_shares(payload)
            primary = int(row["listed_shares"] if row["listed_shares"] is not None else row["total_shares"] or 0)
            others = conn.execute(
                "SELECT COALESCE(SUM(listed_shares),0) FROM company_secondary_listings WHERE company_code=? AND exchange_id<>?",
                (row["company_code"], exchange_id)).fetchone()[0]
            room = int(row["total_shares"] or 0) - primary - int(others)
            if shares > room:
                raise ValueError(f"상장 가능 주식이 부족합니다. 이 거래소에는 {max(room, 0):,}주까지 상장할 수 있습니다.")
            code_ = listing["dr_code"]
            outstanding = conn.execute(
                "SELECT (SELECT COALESCE(SUM(quantity),0) FROM user_assets WHERE asset_code=?) + "
                "(SELECT COALESCE(SUM(dr_quantity),0) FROM dr_custody_instructions WHERE dr_code=? "
                "AND movement_type='issue' AND status IN ('requested','verified'))", (code_, code_)).fetchone()[0]
            if shares < int(outstanding or 0):
                raise ValueError(f"이미 이 거래소 라인에 {int(outstanding):,}주가 전환·보유되어 있어 그보다 줄일 수 없습니다.")
            line = conn.execute("SELECT price,quote_currency FROM market_assets WHERE code=?", (code_,)).fetchone()
            listing_requirements.check(conn, exchange_id, row["company_code"], shares, secondary=True,
                                       price=line["price"], currency=line["quote_currency"])
            conn.execute("UPDATE market_assets SET total_supply=? WHERE code=?", (shares, code_))
            conn.execute("UPDATE company_secondary_listings SET listed_shares=? WHERE company_code=? AND exchange_id=?",
                         (shares, row["company_code"], exchange_id))
            message = f"✅ {row['name']}의 {exchange_id} 2차상장 주식 수를 {shares:,}주로 바꿨습니다."
        else:
            if not row["exchange_id"] or row["market_type"] != "exchange":
                raise ValueError("먼저 정규 거래소에 1차 상장해야 2차상장할 수 있습니다.")
            venue = conn.execute("SELECT * FROM market_exchanges WHERE exchange_id=?", (exchange_id,)).fetchone()
            if not venue or exchange_id == "CURRENCY" or venue["market_type"] != "exchange":
                raise ValueError("2차상장 대상은 등록된 정규 거래소여야 합니다 (장외시장 제외).")
            if exchange_id == row["exchange_id"]:
                raise ValueError("1차 상장 거래소와 다른 거래소를 선택해주세요.")
            if conn.execute("SELECT 1 FROM company_secondary_listings WHERE company_code=? AND exchange_id=?",
                            (row["company_code"], exchange_id)).fetchone():
                raise ValueError(f"이미 {exchange_id}에 2차상장되어 있습니다.")
            shares = _secondary_shares(payload)
            primary = int(row["listed_shares"] if row["listed_shares"] is not None else row["total_shares"] or 0)
            others = conn.execute(
                "SELECT COALESCE(SUM(listed_shares),0) FROM company_secondary_listings WHERE company_code=?",
                (row["company_code"],)).fetchone()[0]
            room = int(row["total_shares"] or 0) - primary - int(others)
            if shares > room:
                raise ValueError(f"상장 가능 주식이 부족합니다. 발행 {int(row['total_shares']):,}주 중 1차 상장 "
                                 f"{primary:,}주·다른 2차상장 {int(others):,}주를 빼면 {max(room, 0):,}주까지 가능합니다. "
                                 "1차 상장 비율을 줄이면 2차상장 몫이 생깁니다.")
            # Trade in the venue's currency (default) or keep the company's own currency.
            home_currency = str(row["quote_currency"])
            local_currency = listing_requirements.exchange_currency(conn, venue["nationality"])
            currency = str(payload.get("currency") or local_currency).upper()
            if currency not in {home_currency, local_currency}:
                raise ValueError(f"2차상장 통화는 {local_currency}(거래소 통화) 또는 {home_currency}(본주 통화)입니다.")
            from managers.currency_manager import CurrencyManager
            from fractions import Fraction
            price = Fraction(str(row["share_price"])) * (CurrencyManager.quote(conn, home_currency, currency)
                                                         if currency != home_currency else 1)
            places = CurrencyManager.precision(conn, currency)
            quantum = Fraction(1, 10 ** places)
            price = max(quantum, Fraction(round(price / quantum)) * quantum)
            from decimal import Decimal
            shown_price = str(Decimal(price.numerator) / Decimal(price.denominator))
            listing_requirements.check(conn, exchange_id, row["company_code"], shares, secondary=True,
                                       price=shown_price, currency=currency)
            try:
                fee_bps = int(payload.get("conversionFeeBps") or 0)
            except (TypeError, ValueError):
                fee_bps = -1
            if not 0 <= fee_bps <= 10_000:
                raise ValueError("전환 수수료는 0~10000bp 정수입니다.")
            dr_code = f"{row['company_code']}.{exchange_id}"[:80]
            d.bot.admin_control.entity(
                actor, "dr", "create", dr_code, f"{row['name']} ({exchange_id} 2차상장)"[:100], shown_price, str(shares),
                {"underlying_code": row["company_code"], "underlying_per_receipt": 1, "receipt_type": "SECONDARY",
                 "home_exchange_id": row["exchange_id"], "exchange_id": exchange_id, "quote_currency": currency,
                 "issue_fee_bps": fee_bps, "redeem_fee_bps": fee_bps}, conn=conn)
            conn.execute(
                "INSERT INTO company_secondary_listings(company_code,exchange_id,listed_shares,dr_code,listed_epoch,listed_by) "
                "VALUES (?,?,?,?,?,?)", (row["company_code"], exchange_id, shares, dr_code, int(time.time()), str(actor)))
            message = (f"✅ {row['name']}을(를) {exchange_id}에 2차상장했습니다. 종목 {dr_code} · 최대 {shares:,}주 · {currency} 거래. "
                       "미보유분은 1차 상장처럼 시장에 매물로 나오고, 주주는 본주를 1:1로 전환해 옮길 수도 있습니다.")
        _audit_db(conn, actor, f"company.secondary_listing.{action}",
                  {"company_code": row["company_code"], "exchange_id": exchange_id, "listed_shares": shares})
    _read_cache.invalidate()
    return message


def company_trading_status(actor, code, trading_status):
    """Suspend/resume market access without changing the company's legal lifecycle."""
    trading_status = str(trading_status or "")
    if trading_status not in {"active", "suspended"}:
        raise ValueError("거래 상태는 거래중 또는 거래중지로 지정해주세요.")
    with connect_db(timeout=5) as connection:
        # Check the stored price under the same writer lock as fills and price ticks.
        connection.execute("BEGIN IMMEDIATE")
        row = connection.execute(
            "SELECT company_code,name,status,trading_status,share_price,"
            "(quote_currency IS NULL OR quote_currency=base_currency_code()) AS base_quote FROM company "
            "WHERE company_code=?", (str(code),)
        ).fetchone()
        if not row or row["status"] != "active":
            raise ValueError("거래 가능한 주식 종목을 찾을 수 없습니다.")
        if trading_status == "active" and row["trading_status"] == "suspended":
            from managers.price_guard import STOCK_HALT_PRICE
            if row["base_quote"] and (row["share_price"] is None or row["share_price"] <= STOCK_HALT_PRICE):
                raise ValueError(f"주가를 {STOCK_HALT_PRICE:,}원 초과로 조정한 뒤 거래를 재개해주세요.")
        connection.execute("UPDATE company SET trading_status=? WHERE company_code=?",
                           (trading_status, str(code)))
        _audit_db(connection, actor, "company.trading_status",
                   {"company_code": str(code), "before": row["trading_status"], "after": trading_status})
        orders = [dict(item) for item in connection.execute(
            "SELECT order_id,user_id FROM market_orders WHERE asset_code=? "
            "AND status IN ('open','partial','scheduled') AND order_kind='asset' ORDER BY order_id",
            (str(code),))] if trading_status == "suspended" else []
    failed = []
    for order in orders:
        success, _message = domain().order_book.cancel_order(str(order["user_id"]), int(order["order_id"]))
        if not success:
            failed.append(int(order["order_id"]))
    _read_cache.invalidate()
    message = f"✅ {row['name']} 거래 상태를 {'거래중지' if trading_status == 'suspended' else '거래중'}로 바꿨습니다."
    if orders:
        message += f" 미체결 주문 {len(orders) - len(failed)}건을 취소했습니다."
    if failed:
        message += " 일부 주문 취소가 실패했습니다: " + ", ".join(f"#{item}" for item in failed)
    return message


# Live obligations that make a product impossible to delete: (table, condition, reason).
PRODUCT_BLOCKERS = (
    ('fund_accounts', 'product_code=?', '펀드 전용 계정과 회계 이력이 있습니다'),
    ("user_assets", "asset_code=? AND quantity<>0", "보유 중인 사용자가 있습니다"),
    ("market_orders", "asset_code=? AND status IN ('open','partial','scheduled')", "미체결·예약 주문이 있습니다"),
    ("accounts", "product_code=?", "이 상품으로 연 계좌가 있습니다"),
    ("loans", "product_code=? AND outstanding_balance>0", "상환되지 않은 대출이 있습니다"),
    ("treasury_bond_holdings", "product_code=?", "국채 보유분이 있습니다"),
    ("futures_positions", "product_code=?", "선물 포지션이 있습니다"),
    ("option_contracts", "underlying_code=? AND status='active'", "이 종목을 기초로 한 진행 중 옵션이 있습니다"),
    ("option_collateral_lots", "underlying_code=?", "옵션 담보로 잡힌 수량이 있습니다"),
    ("loan_collateral_assets", "asset_code=?", "대출 담보로 잡혀 있습니다"),
    ("fund_components", "asset_code=?", "다른 펀드의 구성 종목입니다"),
    ("investment", "(underlying_code=? OR issuer_code=?) AND status='active'", "이 종목을 기초·발행사로 하는 거래 중 상품이 있습니다"),
    ("company", "parent_company_code=? AND status='active'", "연결된 거래 중 우선주가 있습니다"),
    ("els_underlyings", "underlying_code=?", "ELS 기초자산으로 쓰입니다"),
    ("preferred_dividend_claims", "(asset_code=? OR issuer_code=?) AND status IN ('unpaid','partial')", "미지급 배당 권리가 남아 있습니다"),
    ("issuer_cash_accounts", "company_code=? AND (balance>0 OR locked_amount>0)", "법인 현금이 남아 있습니다 ($법인청산)"),
    ("currencies", "asset_code=?", "통화 환율 종목으로 쓰입니다"),
)
# Market data owned by the product, removed with it. Orders, trades, dividends and
# financial statements stay as history.
PRODUCT_RUNTIME = (
    ("market_price_history", "asset_code"), ("market_simulation_state", "asset_code"),
    ("market_quote_overrides", "asset_code"), ("market_auto_targets", "asset_code"),
    ("market_event_targets", "asset_code"), ("market_last_trade", "asset_code"),
    ("web_chart_drawings", "asset_code"), ("fund_components", "product_code"),
    ("leveraged_etf_state", "product_code"), ("market_exchange_index_components", "company_code"),
)
PRODUCT_TABLE = {"stock": ("company", "company_code"),
                 "asset": ("market_assets", "code"), "bond": ("treasury_bond_products", "product_code"),
                 "option": ("option_contracts", "contract_code"), "saving": ("saving", "product_code"),
                 "currencyproduct": ("saving", "product_code"), "loan": ("liability", "product_code"),
                 "currency": ("currencies", "code")}
DELETED_STATES = {"inactive", "cancelled", "settled", "expired", "matured", "redeemed", "defaulted"}


def product_delete(actor, code):
    """Permanently remove a stopped product nobody holds or depends on."""
    with connect_db(timeout=5) as connection:
        kind, row = _locate_product(connection, code)
        table, key = PRODUCT_TABLE.get(kind, ("investment", "product_code"))
        if kind == "dr" or (kind == "asset" and row.get("type") == "depositary_receipt"):
            raise ValueError("DR 프로그램 정의·불변 전환 원장은 삭제하지 않습니다. 보유분을 상환하고 관리자 화면에서 프로그램 종료를 사용해주세요.")
        if (row.get("status") or "active") not in DELETED_STATES:
            raise ValueError("거래 중인 상품입니다. 먼저 중지한 뒤 삭제해주세요.")
        reasons = []
        for blocker, condition, reason in PRODUCT_BLOCKERS:
            if not _table_exists(connection, blocker):
                continue
            params = (code,) * condition.count("?")
            if connection.execute(f"SELECT 1 FROM {blocker} WHERE {condition} LIMIT 1", params).fetchone():
                reasons.append(reason)
        if kind == "currency":
            for other, column in (("country_currencies", "currency_code"), ("accounts", "quote_currency"),
                                  ("company", "quote_currency"), ("market_assets", "quote_currency"),
                                  ("investment", "quote_currency"), ("saving", "quote_currency"),
                                  ("liability", "quote_currency")):
                if _table_exists(connection, other) and connection.execute(
                        f"SELECT 1 FROM {other} WHERE {column}=? LIMIT 1", (code,)).fetchone():
                    reasons.append(f"{other}에서 이 통화를 사용합니다")
            if code == str(connection.execute("SELECT base_currency_code()").fetchone()[0]):
                reasons.append("기준 통화는 삭제할 수 없습니다")
        if reasons:
            raise ValueError("삭제할 수 없습니다: " + " · ".join(dict.fromkeys(reasons)))
        for runtime, column in PRODUCT_RUNTIME:
            if _table_exists(connection, runtime):
                connection.execute(f"DELETE FROM {runtime} WHERE {column}=?", (code,))
        connection.execute(f'DELETE FROM "{table}" WHERE "{key}"=?', (code,))
        _audit_db(connection, actor, "product.purge", {"code": code, "kind": kind, "row": _masked(row)})
    _read_cache.invalidate()
    return f"✅ {code} 상품을 완전히 삭제했습니다. 주문·배당 등 과거 기록은 남아 있습니다."


# ---------------------------------------------------------------------------
# Users, web logins and countries
# ---------------------------------------------------------------------------
USER_FIELDS = ("nickname", "nationality", "cash", "credit_score", "credit_score_reason", "annual_income", "income_stability", "status", "role", "role_reason")


def admin_user_detail(user_id):
    with connect_readonly() as connection:
        row = connection.execute("SELECT * FROM users WHERE user_id=?", (user_id,)).fetchone()
        if not row:
            raise ValueError("사용자를 찾을 수 없습니다.")
        credential = connection.execute(
            "SELECT hts_id,created_epoch,updated_epoch,auth_version FROM web_auth_credentials WHERE user_id=?", (user_id,),
        ).fetchone() if _table_exists(connection, "web_auth_credentials") else None
        accounts = [dict(item) for item in connection.execute(
            "SELECT * FROM accounts WHERE user_id=? ORDER BY account_number", (user_id,))] if _table_exists(connection, "accounts") else []
        loans = [dict(item) for item in connection.execute(
            "SELECT * FROM loans WHERE user_id=? ORDER BY 1 DESC LIMIT 50", (user_id,))] if _table_exists(connection, "loans") else []
        holdings = [dict(item) for item in connection.execute(
            "SELECT asset_code,quantity FROM user_assets WHERE user_id=? AND quantity<>0 ORDER BY asset_code", (user_id,))] if _table_exists(connection, "user_assets") else []
        country = connection.execute(
            "SELECT 1 FROM country_currencies WHERE nationality=?", (user_id,)).fetchone()
        company = _table_exists(connection, "company_accounts") and connection.execute(
            "SELECT 1 FROM company_accounts WHERE user_id=?", (user_id,)).fetchone()
        credit = _credit_report(connection, user_id)
    user = {key: _cell(row[key]) for key in row.keys()}
    return {"user": user, "credit": credit, "accountType": "company" if company else "country" if country and row["nationality"] == user_id else "discord",
            "webLogin": dict(credential) if credential else None,
            "accounts": [_masked(item) for item in accounts],
            "loans": [_masked(item) for item in loans],
            "holdings": holdings}


def admin_update_user(actor, user_id, changes):
    if not isinstance(changes, dict) or not changes or set(changes) - set(USER_FIELDS):
        raise ValueError("허용된 사용자 필드를 입력해주세요.")
    result = domain().admin_control.user(actor, user_id, dict(changes))
    _read_cache.invalidate()
    return result


def admin_set_web_password(actor, user_id, password):
    validate_password(password)
    salt = secrets.token_bytes(16).hex()
    digest = password_hash(password, salt)
    now = int(time.time())
    with connect_db(timeout=5) as connection:
        ensure_auth_table(connection)
        if not connection.execute("SELECT 1 FROM users WHERE user_id=?", (user_id,)).fetchone():
            raise ValueError("사용자를 찾을 수 없습니다.")
        connection.execute(
            "INSERT INTO web_auth_credentials(user_id,salt,password_hash,created_epoch,updated_epoch) VALUES (?,?,?,?,?) "
            "ON CONFLICT(user_id) DO UPDATE SET salt=excluded.salt,password_hash=excluded.password_hash,"
            "updated_epoch=excluded.updated_epoch,auth_version=web_auth_credentials.auth_version+1",
            (user_id, salt, digest, now, now),
        )
        _audit_db(connection, actor, "web.password_reset", {"user_id": user_id})
    return "✅ 웹 비밀번호를 설정했습니다. 기존 로그인은 모두 만료됩니다."


def admin_web_login_action(actor, user_id, action, hts_id=None):
    with connect_db(timeout=5) as connection:
        ensure_auth_table(connection)
        if not connection.execute("SELECT 1 FROM web_auth_credentials WHERE user_id=?", (user_id,)).fetchone():
            raise ValueError("웹 로그인이 없는 사용자입니다.")
        if action == "logout":
            connection.execute("UPDATE web_auth_credentials SET auth_version=auth_version+1 WHERE user_id=?", (user_id,))
            message = "✅ 이 사용자의 모든 웹 로그인을 만료했습니다."
        elif action == "remove":
            connection.execute("DELETE FROM web_auth_credentials WHERE user_id=?", (user_id,))
            message = "✅ 웹 로그인을 삭제했습니다. 다시 가입하거나 관리자가 비밀번호를 설정해야 합니다."
        elif action == "hts_id":
            value = normalize_hts_id(hts_id) if hts_id else None
            if value and connection.execute(
                    "SELECT 1 FROM web_auth_credentials WHERE hts_id=? AND user_id<>? UNION ALL "
                    "SELECT 1 FROM users WHERE lower(user_id)=? AND user_id<>?", (value, user_id, value, user_id)).fetchone():
                raise ValueError("hts_id_taken")
            connection.execute("UPDATE web_auth_credentials SET hts_id=?,updated_epoch=? WHERE user_id=?",
                               (value, int(time.time()), user_id))
            message = "✅ 아이디를 변경했습니다." if value else "✅ 아이디를 지웠습니다."
        else:
            raise ValueError("invalid_action")
        _audit_db(connection, actor, f"web.{action}", {"user_id": user_id, "hts_id": hts_id})
    return message


def admin_countries():
    with connect_readonly() as connection:
        rows = connection.execute(
            "SELECT n.*,c.name AS currency_name,c.status AS currency_status FROM country_currencies n "
            "LEFT JOIN currencies c ON c.code=n.currency_code ORDER BY n.nationality").fetchall()
        result = []
        for row in rows:
            nationality = row["nationality"]
            foreign_rates = connection.execute(
                "SELECT AVG(base_rate) reference_rate,COUNT(*) country_count "
                "FROM country_currencies WHERE nationality<>? "
                "AND currency_code<>?", (nationality, row["currency_code"])
            ).fetchone()
            external_rate = (float(foreign_rates["reference_rate"])
                             if foreign_rates["country_count"] else None)
            external_rate_premium = (max(-2.0, min(
                2.0, (external_rate-float(row["base_rate"]))*0.10
            )) if external_rate is not None else 0.0)
            treasury = connection.execute(
                "SELECT u.user_id,u.cash FROM country_treasuries t JOIN users u ON u.user_id=t.user_id WHERE t.nationality=?",
                (nationality,)).fetchone() if _table_exists(connection, "country_treasuries") else None
            citizens = connection.execute(f"SELECT COUNT(*) FROM users WHERE nationality=? AND {citizen_filter()}",
                                          (nationality,)).fetchone()[0]
            guilds = [item[0] for item in connection.execute(
                "SELECT guild_id FROM guild_countries WHERE nationality=?", (nationality,))] if _table_exists(connection, "guild_countries") else []
            exchanges = [item[0] for item in connection.execute(
                "SELECT exchange_id FROM market_exchanges WHERE nationality=? ORDER BY exchange_id", (nationality,))] if _table_exists(connection, "market_exchanges") else []
            market_rates = [dict(item) for item in connection.execute(
                "SELECT benchmark_key,tenor_days,annual_rate,updated_epoch "
                "FROM market_rate_curve WHERE nationality=? ORDER BY benchmark_key,tenor_days",
                (nationality,))]
            market_rate_pressure = [dict(item) for item in connection.execute(
                "SELECT benchmark_key,adjustment,updated_epoch FROM market_rate_pressure "
                "WHERE nationality=? ORDER BY benchmark_key", (nationality,))]
            rate_history_events = [dict(item) for item in connection.execute(
                "SELECT operation,rate_key,before_percent,after_percent,before_actor,after_actor,"
                "before_epoch,after_epoch,recorded_epoch FROM country_rate_history_events "
                "WHERE nationality=? ORDER BY event_id DESC LIMIT 50", (nationality,)
            )] if _table_exists(connection, "country_rate_history_events") else []
            curve_history_events = [dict(item) for item in connection.execute(
                "SELECT operation,benchmark_key,tenor_days,before_rate,after_rate,before_actor,"
                "after_actor,before_epoch,after_epoch,recorded_epoch "
                "FROM market_rate_curve_history_events WHERE nationality=? "
                "ORDER BY event_id DESC LIMIT 50", (nationality,)
            )] if _table_exists(connection, "market_rate_curve_history_events") else []
            macro_indicators = connection.execute(
                "SELECT inflation_percent,real_gdp_growth_percent,unemployment_percent,"
                "fiscal_debt_percent,credit_stress_shock_bps,fx_stress_shock_percent,"
                "updated_by,updated_epoch "
                "FROM country_macro_indicators WHERE nationality=?", (nationality,)
            ).fetchone() if _table_exists(connection, "country_macro_indicators") else None
            tax_rules = [dict(item) for item in connection.execute(
                "SELECT income_source,tax_percent,updated_by,updated_epoch FROM country_tax_rules "
                "WHERE nationality=? ORDER BY income_source", (nationality,))] \
                if _table_exists(connection, "country_tax_rules") else []
            account = connection.execute(
                "SELECT u.status,u.role,w.hts_id FROM users u JOIN web_auth_credentials w ON w.user_id=u.user_id "
                "WHERE u.user_id=?", (treasury["user_id"] if treasury else None,)).fetchone() if _table_exists(connection, "web_auth_credentials") else None
            result.append({**{key: row[key] for key in row.keys()},
                           "treasuryId": treasury["user_id"] if treasury else None,
                           "treasuryCash": treasury["cash"] if treasury else None,
                           "citizens": int(citizens), "guilds": guilds, "exchanges": exchanges,
                           "marketRates": market_rates, "marketRatePressure": market_rate_pressure,
                           "rateHistoryEvents": rate_history_events,
                           "marketRateHistoryEvents": curve_history_events,
                           "macroIndicators": dict(macro_indicators) if macro_indicators else {},
                           "externalReferenceRate": external_rate,
                           "externalRatePremium": external_rate_premium,
                           "taxRules": tax_rules,
                           "account": dict(account) if account else None})
    return result


def admin_country_action(actor, nationality, payload):
    """Country settings through the same managers as $금리수정·$법정최고이자수정·$세율·$국고."""
    from managers.admin_commands_manager import AdminCommandsManager
    bot = domain().bot
    action = payload.get("action")
    nationality = str(nationality or "").strip()
    quote = lambda value: shlex.quote(str(value))
    if action == "create":
        args = [payload.get("currencyCode", ""), payload.get("baseRate", ""), payload.get("legalMaxRate", ""), payload.get("taxPercent", "")]
        args = [str(value).strip() for value in args]
        while args and not args[-1]:
            args.pop()
        result = AdminCommandsManager(bot).execute(actor, "국가생성", " ".join(quote(value) for value in [str(payload.get("countryId", "")).strip(), nationality, *args]))
    elif action == "delete":
        result = AdminCommandsManager(bot).execute(actor, "국가삭제", quote(nationality))
    elif action == "rates":
        messages = []
        commands = {"baseRate": "금리수정", "legalMaxRate": "법정최고이자수정"}
        for key, command in commands.items():
            if str(payload.get(key, "")).strip() != "":
                messages.append(AdminCommandsManager(bot).execute(actor, command, f"{quote(nationality)} modify {quote(payload[key])}"))
        if str(payload.get("taxPercent", "")).strip() != "":
            messages.append(AdminCommandsManager(bot).execute(actor, "세율", f"{quote(nationality)} {quote(payload['taxPercent'])}"))
        if not messages:
            raise ValueError("변경할 값을 입력해주세요.")
        result = "\n".join(str(message) for message in messages)
    elif action == "market_rate":
        key = str(payload.get("benchmarkKey") or "").strip()
        tenor = str(payload.get("tenorDays") or "").strip()
        annual_rate = str(payload.get("annualRate") or "").strip()
        if key not in {"funding", "bank_bond", "treasury"} or not tenor or not annual_rate:
            raise ValueError("지표·만기·시장금리를 모두 입력해주세요.")
        result = AdminCommandsManager(bot).execute(
            actor, "시장금리수정", " ".join(quote(value) for value in (nationality, key, tenor, annual_rate)),
        )
    elif action == "macro_indicators":
        import math
        bounds = {
            "inflationPercent": (-100, 1000),
            "realGdpGrowthPercent": (-100, 100),
            "unemploymentPercent": (0, 100),
            "fiscalDebtPercent": (0, 1000),
        }
        values = {}
        for key, (low, high) in bounds.items():
            try:
                value = float(payload[key])
            except (KeyError, TypeError, ValueError):
                raise ValueError("거시 지표 네 항목을 모두 숫자로 입력해주세요.") from None
            if not math.isfinite(value) or not low <= value <= high:
                raise ValueError(f"{key} 범위가 올바르지 않습니다: {low}~{high}")
            values[key] = value
        raw_shock = payload.get("creditStressShockBps")
        if raw_shock is None:
            current = bot.db.users.execute_one(
                "SELECT credit_stress_shock_bps FROM country_macro_indicators WHERE nationality=?",
                (nationality,),
            ) if hasattr(bot.db, "users") else None
            stress_shock_bps = int(current[0]) if current else 200
        else:
            if isinstance(raw_shock, bool):
                raise ValueError("금리 스트레스 충격은 0~1000bp 정수여야 합니다.")
            try:
                parsed_shock = float(raw_shock)
            except (TypeError, ValueError):
                raise ValueError("금리 스트레스 충격은 0~1000bp 정수여야 합니다.") from None
            if not math.isfinite(parsed_shock) or not parsed_shock.is_integer() or not 0 <= parsed_shock <= 1000:
                raise ValueError("금리 스트레스 충격은 0~1000bp 정수여야 합니다.")
            stress_shock_bps = int(parsed_shock)
        values["creditStressShockBps"] = stress_shock_bps
        raw_fx_shock = payload.get("fxStressShockPercent")
        if raw_fx_shock is None:
            current = bot.db.users.execute_one(
                "SELECT fx_stress_shock_percent FROM country_macro_indicators WHERE nationality=?",
                (nationality,),
            ) if hasattr(bot.db, "users") else None
            fx_stress_shock_percent = float(current[0]) if current else 10.0
        else:
            if isinstance(raw_fx_shock, bool):
                raise ValueError("환율 스트레스 충격은 0~100% 숫자여야 합니다.")
            try:
                fx_stress_shock_percent = float(raw_fx_shock)
            except (TypeError, ValueError):
                raise ValueError("환율 스트레스 충격은 0~100% 숫자여야 합니다.") from None
            if not math.isfinite(fx_stress_shock_percent) or not 0 <= fx_stress_shock_percent <= 100:
                raise ValueError("환율 스트레스 충격은 0~100% 숫자여야 합니다.")
        values["fxStressShockPercent"] = fx_stress_shock_percent
        with bot.db.atomic() as connection:
            bot.admin_control.require(actor, connection)
            cursor = connection.execute(
                "UPDATE country_macro_indicators SET inflation_percent=?,"
                "real_gdp_growth_percent=?,unemployment_percent=?,fiscal_debt_percent=?,"
                "credit_stress_shock_bps=?,fx_stress_shock_percent=?,"
                "updated_by=?,updated_epoch=? WHERE nationality=?",
                (values["inflationPercent"], values["realGdpGrowthPercent"],
                 values["unemploymentPercent"], values["fiscalDebtPercent"], stress_shock_bps,
                 fx_stress_shock_percent,
                 str(actor), time.time(), nationality),
            )
            if cursor.rowcount != 1:
                raise ValueError("국가의 거시 지표 행을 찾을 수 없습니다.")
            bot.admin_control._audit(connection, actor, "country.macro_indicators", {
                "nationality": nationality, **values,
            })
        result = (f"✅ {nationality} 거시 지표를 저장했습니다. 시장금리 재산정과 "
                  f"신규 대출의 금리 +{stress_shock_bps}bp·외화부채 환율 +{fx_stress_shock_percent:g}% "
                  "DSR 스트레스 심사에 반영됩니다.")
    elif action == "treasury":
        from functions.admin_prefix import ActionModal
        from database.db_manager import DBManager
        with connect_readonly() as connection:
            treasury = connection.execute(
                "SELECT user_id FROM country_treasuries WHERE nationality=?", (nationality,)).fetchone()
        if not treasury:
            raise ValueError("국고를 찾을 수 없습니다.")
        from functions.amount_limits import MAX_NATIVE
        amount = bot.admin_control._number(payload.get("amount"), -MAX_NATIVE, MAX_NATIVE, integer=True)
        reason = str(payload.get("reason", "")).strip()[:200]
        with bot.db.atomic() as connection:
            bot.admin_control.require(actor, connection)
            connection.execute("UPDATE users SET cash=? WHERE user_id=?", (amount, treasury[0]))
            bot.admin_control._audit(connection, actor, "treasury.set",
                                     {"nationality": nationality, "amount": amount, "reason": reason})
        result = f"✅ {nationality} 국고 현금 {amount:,}"
    else:
        raise ValueError("invalid_action")
    _read_cache.invalidate()
    return str(result)


# ---------------------------------------------------------------------------
# Exchanges
# ---------------------------------------------------------------------------
EXCHANGE_PRODUCT_TABLES = (("company", "company_code"), ("market_assets", "code"),
                           ("investment", "product_code"), ("treasury_bond_products", "product_code"))


def admin_exchanges():
    from functions import trading_hours
    with connect_readonly() as connection:
        rows = [dict(row) for row in connection.execute("SELECT * FROM market_exchanges ORDER BY exchange_id")]
        for row in rows:
            exchange = row["exchange_id"]
            row["hours"] = trading_hours.from_row(row)
            row["hours_label"] = trading_hours.describe(row["hours"])
            from managers import listing_requirements
            row["requirements"] = listing_requirements.as_payload(row)
            row["requirements"]["currency"] = listing_requirements.exchange_currency(connection, row["nationality"])
            row["products"] = sum(connection.execute(
                f"SELECT COUNT(*) FROM {table} WHERE exchange_id=? AND status='active'"
                + (" AND trading_status='active'" if table == "company" else ""), (exchange,)).fetchone()[0]
                for table, _key in EXCHANGE_PRODUCT_TABLES if _table_exists(connection, table))
            operator_code = row.get("operator_company_code")
            operator = connection.execute(
                "SELECT COALESCE(c.name,o.name) AS name FROM organizations o "
                "LEFT JOIN company c ON c.company_code=o.organization_code "
                "WHERE o.organization_code=?", (operator_code,),
            ).fetchone() if operator_code else None
            row["operator_name"] = operator["name"] if operator else None
            row["listings"] = []
            if _table_exists(connection, "company"):
                row["listings"].extend(dict(item) for item in connection.execute(
                    "SELECT company_code AS code,name,'주식' AS kind,share_class,quote_currency,status "
                    "FROM company WHERE exchange_id=? AND status='active' AND trading_status='active' "
                    "ORDER BY company_code,share_class", (exchange,)))
            if _table_exists(connection, "market_assets"):
                row["listings"].extend(dict(item) for item in connection.execute(
                    "SELECT code,name,type AS kind,NULL AS share_class,quote_currency,status "
                    "FROM market_assets WHERE exchange_id=? AND status='active' "
                    "ORDER BY code", (exchange,)))
            if _table_exists(connection, "investment"):
                row["listings"].extend(dict(item) for item in connection.execute(
                    "SELECT product_code AS code,name,product_type AS kind,NULL AS share_class,quote_currency,status "
                    "FROM investment WHERE exchange_id=? AND status='active' "
                    "ORDER BY product_code", (exchange,)))
            if _table_exists(connection, "treasury_bond_products"):
                row["listings"].extend(dict(item) for item in connection.execute(
                    "SELECT product_code AS code,name,'국채' AS kind,NULL AS share_class,quote_currency,status "
                    "FROM treasury_bond_products WHERE exchange_id=? AND status='active' "
                    "ORDER BY product_code", (exchange,)))
            row["components"] = [dict(item) for item in connection.execute(
                "SELECT i.company_code,i.previous_price,i.total_shares,c.name FROM market_exchange_index_components i "
                "LEFT JOIN company c ON c.company_code=i.company_code WHERE i.exchange_id=? ORDER BY i.company_code",
                (exchange,))] if _table_exists(connection, "market_exchange_index_components") else []
            row["currency_pairs"] = [dict(item) for item in connection.execute(
                "SELECT code,name,price,quote_currency,status FROM market_assets "
                "WHERE exchange_id='CURRENCY' AND type='forex' AND status='active' ORDER BY code"
            )] if exchange == "CURRENCY" else []
        countries = [row[0] for row in connection.execute("SELECT nationality FROM country_currencies ORDER BY nationality")]
    return {"exchanges": rows, "countries": countries}


def admin_exchange_action(actor, exchange_id, payload):
    action = payload.get("action")
    exchange_id = str(exchange_id or "").strip()
    if not exchange_id or len(exchange_id) > 100 or re.search(r"\s", exchange_id):
        raise ValueError("거래소 ID는 공백 없이 1~100자로 입력해주세요.")
    if exchange_id.upper() == "CURRENCY" and action in {"create", "nationality", "hours", "delete"}:
        raise ValueError("CURRENCY는 환전 시스템 전용 거래소라 설정을 변경할 수 없습니다.")
    if action in {"open", "close", "pause", "resume", "circuit", "sidecar"}:
        stage = payload.get("stage")
        success, message = domain().market_session.control(actor, action, stage=stage, exchange_id=exchange_id)
        if not success:
            raise ValueError(message.removeprefix("❌ "))
        return message
    with connect_db(timeout=5) as connection:
        role = connection.execute("SELECT role FROM users WHERE user_id=?", (actor,)).fetchone()
        if actor not in BOOTSTRAP_ADMIN_IDS and (not role or str(role["role"]).strip().lower() != "admin"):
            raise ValueError("admin_required")
        exists = connection.execute("SELECT * FROM market_exchanges WHERE exchange_id=?", (exchange_id,)).fetchone()
        if action in {"create", "nationality", "market_type"}:
            nationality = str(payload.get("nationality", "")).strip()
            if action != "market_type" and not connection.execute("SELECT 1 FROM country_currencies WHERE nationality=?", (nationality,)).fetchone():
                raise ValueError("등록된 국가를 선택해주세요.")
            market_type = str(payload.get("marketType", "exchange"))
            if action in {"create", "market_type"} and market_type not in {"exchange", "otc"}:
                raise ValueError("시장 유형은 거래소 또는 장외시장이어야 합니다.")
            if action == "create":
                if exists:
                    raise ValueError("이미 있는 거래소 ID입니다.")
                from managers import listing_requirements
                rules = listing_requirements.normalize(payload.get("requirements") or {}) if market_type == "exchange" else {}
                connection.execute(
                    "INSERT INTO market_exchanges(exchange_id,status,updated_epoch,trading_halted,nationality,market_type) VALUES (?,?,?,?,?,?)",
                    (exchange_id, "open", int(time.time()), 0, nationality, market_type))
                if rules:
                    connection.execute(
                        f"UPDATE market_exchanges SET {','.join(f'{column}=?' for column in rules)} WHERE exchange_id=?",
                        (*rules.values(), exchange_id))
                message = f"✅ {('장외시장' if market_type == 'otc' else '거래소')} {exchange_id}를 만들었습니다."
            else:
                if not exists:
                    raise ValueError("거래소를 찾을 수 없습니다.")
                if exchange_id == "3DSG" and (
                    (action == "nationality" and nationality != "낙원")
                    or (action == "market_type" and market_type != "otc")
                ):
                    raise ValueError("3DSG는 낙원 소속 장외시장으로 고정되어 있습니다.")
                if action == "nationality":
                    connection.execute("UPDATE market_exchanges SET nationality=? WHERE exchange_id=?", (nationality, exchange_id))
                    message = f"✅ {exchange_id} 시장 국가를 {nationality}(으)로 변경했습니다."
                elif action == "market_type":
                    connection.execute("UPDATE market_exchanges SET market_type=? WHERE exchange_id=?", (market_type, exchange_id))
                    connection.execute("UPDATE company SET listed_shares=NULL WHERE exchange_id=?", (exchange_id,))
                    message = f"✅ {exchange_id} 시장 유형을 {'장외시장' if market_type == 'otc' else '거래소'}(으)로 변경했습니다."
            _audit_db(connection, actor, f"exchange.{action}", {
                "exchange_id": exchange_id,
                "nationality": nationality if action in {"create", "nationality"} else exists["nationality"],
                "market_type": market_type if action in {"create", "market_type"} else exists["market_type"],
            })
        elif action == "requirements":
            if not exists:
                raise ValueError("거래소를 찾을 수 없습니다.")
            if exists["market_type"] != "exchange":
                raise ValueError("장외시장에는 상장요건이 없습니다.")
            from managers import listing_requirements
            rules = listing_requirements.normalize(payload.get("requirements") or {})
            if not rules:
                raise ValueError("바꿀 상장요건을 입력해주세요.")
            connection.execute(
                f"UPDATE market_exchanges SET {','.join(f'{column}=?' for column in rules)} WHERE exchange_id=?",
                (*rules.values(), exchange_id))
            _audit_db(connection, actor, "exchange.requirements", {"exchange_id": exchange_id, **rules})
            message = f"✅ {exchange_id} 상장요건을 저장했습니다. 새 상장·2차상장·상장 주식 수 변경부터 적용됩니다."
        elif action == "hours":
            if not exists:
                raise ValueError("거래소를 찾을 수 없습니다.")
            from functions import trading_hours
            from managers.market_session_manager import MarketSessionManager
            state = MarketSessionManager.set_hours_conn(connection, exchange_id, payload.get("hours"), int(time.time()))
            schedule = trading_hours.from_row(state)
            _audit_db(connection, actor, "exchange.hours", {"exchange_id": exchange_id, **schedule})
            message = f"✅ {exchange_id} 거래 시간을 {trading_hours.describe(schedule)}(으)로 저장했습니다."
        elif action == "delete":
            if not exists:
                raise ValueError("거래소를 찾을 수 없습니다.")
            if exchange_id == "CURRENCY":
                raise ValueError("외환 거래소 CURRENCY는 삭제할 수 없습니다.")
            listed = [row[0] for table, key in EXCHANGE_PRODUCT_TABLES if _table_exists(connection, table)
                      for row in connection.execute(f"SELECT {key} FROM {table} WHERE exchange_id=?", (exchange_id,))]
            linked = [row[0] for row in connection.execute(
                "SELECT product_code FROM investment WHERE underlying_exchange_id=?", (exchange_id,))]
            if _table_exists(connection, "company_secondary_listings"):
                linked += [f"{row[0]}(2차상장)" for row in connection.execute(
                    "SELECT company_code FROM company_secondary_listings WHERE exchange_id=?", (exchange_id,))]
            if listed or linked:
                shown = ", ".join((listed + linked)[:8]) + (" 외" if len(listed + linked) > 8 else "")
                raise ValueError(f"이 거래소에 상장·연동된 상품 {len(listed + linked)}개가 있어 삭제할 수 없습니다: {shown}. "
                                 "상품을 다른 거래소로 옮기거나 중지 후 완전 삭제한 뒤 다시 시도해주세요.")
            connection.execute("DELETE FROM market_exchange_index_components WHERE exchange_id=?", (exchange_id,))
            connection.execute("DELETE FROM market_exchanges WHERE exchange_id=?", (exchange_id,))
            _audit_db(connection, actor, "exchange.delete", {"exchange_id": exchange_id})
            message = f"✅ 거래소 {exchange_id}를 삭제했습니다."
        else:
            raise ValueError("invalid_action")
    _read_cache.invalidate()
    return message


# ---------------------------------------------------------------------------
# $도움말 pages and Discord-only work queued for the bot ($주총)
# ---------------------------------------------------------------------------
def admin_help_pages():
    import asyncio
    from functions.admin_help_view import AdminHelpView
    from functions.admin_prefix import NATIONAL_COMMANDS

    async def build():
        view = AdminHelpView(SimpleNamespace(), "0", NATIONAL_COMMANDS)
        pages = []
        for index, (_key, label) in enumerate(view.PAGES):
            view.page = index
            embed = view.build_embed()
            pages.append({"label": label, "description": embed.description or "",
                          "fields": [{"name": field.name, "value": field.value} for field in embed.fields]})
        view.stop()
        return pages

    # discord.ui.View needs an event loop; the handler thread has none.
    return asyncio.run(build())


def _embed_json(embed):
    return {"title": embed.title or "", "description": embed.description or "",
            "fields": [{"name": field.name, "value": field.value, "inline": bool(field.inline)} for field in embed.fields],
            "footer": embed.footer.text if embed.footer else ""}


def info_panel(user_id, category="main", page=0):
    """/검색 on the web: the same InfoPanelView the Discord bot shows, one category page at a time."""
    import asyncio
    from functions.discord_views import InfoPanelView

    async def build():
        view = InfoPanelView(domain().bot, user_id)
        try:
            if category not in dict(view.CATEGORIES):
                raise ValueError("unknown_info_category")
            view.category, view.page = category, max(0, int(page))
            embed = view.build_embed()
            return {"categories": [{"key": key, "label": label} for key, label in view.CATEGORIES],
                    "category": view.category, "page": view.page, **_embed_json(embed),
                    "hasPrevious": not view.previous_button.disabled, "hasNext": not view.next_button.disabled}
        finally:
            view.stop()
    return asyncio.run(build())


def ensure_bot_jobs_table(connection):
    connection.execute("""CREATE TABLE IF NOT EXISTS web_bot_jobs (
        job_id INTEGER PRIMARY KEY AUTOINCREMENT, kind TEXT NOT NULL, actor_id TEXT NOT NULL,
        payload TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'pending'
            CHECK(status IN ('pending','running','done','failed')),
        result TEXT, created_epoch INTEGER NOT NULL, updated_epoch INTEGER NOT NULL)""")


def queue_shareholder_meeting(actor, payload):
    code = str(payload.get("code", "")).strip()
    place = str(payload.get("place", "")).strip()
    if not code or not place or len(code) > 80 or len(place) > 1000:
        raise ValueError("주식 코드와 장소를 입력해주세요.")
    now = int(time.time())
    with connect_db(timeout=5) as connection:
        ensure_bot_jobs_table(connection)
        job_id = connection.execute(
            "INSERT INTO web_bot_jobs(kind,actor_id,payload,created_epoch,updated_epoch) VALUES ('shareholder_meeting',?,?,?,?)",
            (actor, json.dumps({"code": code, "place": place}, ensure_ascii=False), now, now)).lastrowid
        _audit_db(connection, actor, "national.주총.queued", {"job_id": job_id, "code": code})
    return f"⏳ 주총 소집을 Discord 봇에 요청했습니다 (#{job_id}). 봇이 실행 중이면 몇 초 안에 안내 DM을 보냅니다."


def queue_bot_job(kind, actor, payload):
    now = int(time.time())
    with connect_db(timeout=5) as connection:
        ensure_bot_jobs_table(connection)
        return connection.execute(
            "INSERT INTO web_bot_jobs(kind,actor_id,payload,created_epoch,updated_epoch) VALUES (?,?,?,?,?)",
            (kind, actor, json.dumps(payload, ensure_ascii=False), now, now)).lastrowid


def admin_warnings():
    from managers.trading_warning_manager import TradingWarnings
    return {"warnings": TradingWarnings(domain().db).list()}


def admin_warning_action(actor, code, payload):
    from managers.trading_warning_manager import TradingWarnings
    return TradingWarnings(domain().db).set(actor, code, payload.get("level", ""), payload.get("reason", ""),
                                            payload.get("days") or None)


BANK_SETTINGS = ("funding_spread", "operating_cost_spread", "liquidity_spread", "target_margin", "competition_adjustment",
                 "target_capital_ratio", "target_loan_deposit_ratio", "reserve_ratio", "deposit_insurance_limit", "status")


def _bank_summary(connection, row):
    issuer = row["issuer"]
    products = connection.execute(
        "SELECT (SELECT COUNT(*) FROM saving WHERE issuer=?)+(SELECT COUNT(*) FROM liability WHERE issuer=?)",
        (issuer, issuer)).fetchone()[0]
    deposits = connection.execute(
        "SELECT COUNT(*),COALESCE(SUM(a.balance),0) FROM accounts a JOIN saving p ON p.product_code=a.product_code "
        "WHERE p.issuer=?", (issuer,)).fetchone()
    loans = connection.execute(
        "SELECT COUNT(*),COALESCE(SUM(l.outstanding_balance),0) FROM loans l JOIN liability p ON p.product_code=l.product_code "
        "WHERE p.issuer=? AND l.status='active'", (issuer,)).fetchone()
    account = connection.execute(
        "SELECT b.user_id,u.cash FROM bank_accounts b LEFT JOIN users u ON u.user_id=b.user_id WHERE b.issuer=?",
        (issuer,)).fetchone()
    return {"id": row["institution_id"], "issuer": issuer, "nationality": row["nationality"], "status": row["status"],
            "equityCapital": row["equity_capital"], "retainedEarnings": row["retained_earnings"], "products": products,
            "depositAccounts": deposits[0], "deposits": deposits[1], "loans": loans[0], "loanBalance": loans[1],
            "account": account["user_id"] if account else None, "cash": account["cash"] if account else None}


def _bank_row(connection, bank_id):
    row = connection.execute("SELECT * FROM financial_institutions WHERE institution_id=?", (str(bank_id),)).fetchone()
    if not row:
        raise ValueError("financial_institution_not_found")
    return row


# Banks whose ID another product already uses: they can never get a 법인, so reads stop retrying them.
_BANKS_WITHOUT_COMPANY = set()


def _ensure_bank_companies():
    """Every bank is also a 법인 with a 법인 계정 (managers/bank_companies.py); banks made by a
    product naming a new issuer get theirs the next time the bank list is read."""
    from managers.bank_companies import ensure, missing
    with connect_readonly() as connection:
        if not _table_exists(connection, "company_accounts"):
            return
        pending = [issuer for issuer in missing(connection) if issuer not in _BANKS_WITHOUT_COMPANY]
    if not pending:
        return
    with connect_db(timeout=5) as connection:
        created = [issuer for issuer in pending if ensure(LegacyNames(connection), issuer)]
    _BANKS_WITHOUT_COMPANY.update(set(pending) - set(created))
    if created:
        _read_cache.invalidate()


def admin_banks():
    """Banks (financial institutions) by their unique ID, with what each holds, like the company list."""
    _ensure_bank_companies()
    with connect_readonly() as connection:
        rows = connection.execute("SELECT * FROM financial_institutions ORDER BY institution_id").fetchall()
        return {"banks": [_bank_summary(connection, row) for row in rows]}


def admin_bank_detail(bank_id):
    with connect_readonly() as connection:
        row = _bank_row(connection, bank_id)
        products = [dict(item) for item in connection.execute(
            "SELECT product_code AS code,name,'saving' AS kind,interest_rate,status FROM saving WHERE issuer=? "
            "UNION ALL SELECT product_code,name,'loan',interest_rate,status FROM liability WHERE issuer=? ORDER BY 3,1",
            (row["issuer"], row["issuer"]))]
        return {**_bank_summary(connection, row), "settings": {key: row[key] for key in BANK_SETTINGS},
                "productsList": products}


def admin_bank_create(actor, payload):
    issuer = str(payload.get("issuer", "")).strip()
    nationality = str(payload.get("nationality", "")).strip()
    if not issuer or len(issuer) > 60 or not nationality:
        raise ValueError("은행 이름과 국가를 입력해주세요.")
    with connect_db(timeout=5) as connection:
        if not connection.execute("SELECT 1 FROM country_currencies WHERE nationality=?", (nationality,)).fetchone():
            raise ValueError("등록되지 않은 국가입니다.")
        if connection.execute("SELECT 1 FROM financial_institutions WHERE issuer=?", (issuer,)).fetchone():
            raise ValueError("같은 이름의 은행이 이미 있습니다.")
        capital = native_value(payload.get("equityCapital") or 1_000_000)
        if not capital > 0:
            raise ValueError("자본금은 0보다 커야 합니다.")
        bank_id = str(payload.get("id") or "").strip().upper()
        if bank_id and not re.fullmatch(r"[A-Z0-9_-]{2,20}", bank_id):
            raise ValueError("은행 ID는 영문 대문자·숫자·-·_ 2~20자로 입력해주세요.")
        if bank_id and connection.execute(
                "SELECT 1 FROM financial_institutions WHERE institution_id=?", (bank_id,)).fetchone():
            raise ValueError("이미 쓰는 은행 ID입니다.")
        # Left blank, the insert trigger fills a random BNK + six-digit ID.
        connection.execute("INSERT INTO financial_institutions(issuer,nationality,equity_capital,institution_id) VALUES (?,?,?,?)",
                           (issuer, nationality, capital, bank_id or None))
        bank_id = connection.execute("SELECT institution_id FROM financial_institutions WHERE issuer=?", (issuer,)).fetchone()[0]
        from database.db_manager import DBManager
        conflicts = DBManager.code_locations(LegacyNames(connection), bank_id)
        if conflicts:
            raise ValueError(f"은행 ID가 다른 법인 또는 상품에서 사용 중입니다 ({', '.join(conflicts)}). 다른 ID를 입력해주세요.")
        from managers.bank_companies import ensure
        company_code = ensure(LegacyNames(connection), issuer)
        _audit_db(connection, actor, "bank.create", {"id": bank_id, "issuer": issuer, "nationality": nationality,
                                                     "equityCapital": capital, "companyCode": company_code})
    _read_cache.invalidate()
    company = f" · 법인 {company_code}와 법인 계정도 함께 만들었습니다" if company_code else ""
    return f"{issuer} 은행을 만들었습니다. 고유 ID {bank_id}{company}"


def admin_bank_update(actor, bank_id, payload):
    changes = {key: payload[key] for key in BANK_SETTINGS if key in payload and payload[key] not in (None, "")}
    if not changes:
        raise ValueError("변경된 설정이 없습니다.")
    for key, value in changes.items():
        if key != "status":
            try:
                changes[key] = native_value(value) if any(word in key for word in ("capital","limit","amount","balance","reserve")) else float(value)
            except (TypeError, ValueError):
                raise ValueError(f"{key} 값은 숫자여야 합니다.") from None
    with connect_db(timeout=5) as connection:
        row = _bank_row(connection, bank_id)
        try:
            connection.execute(
                f"UPDATE financial_institutions SET {','.join(f'{key}=?' for key in changes)} WHERE institution_id=?",
                (*changes.values(), str(bank_id)))
        except sqlite3.IntegrityError:
            raise ValueError("허용 범위를 벗어난 값이 있습니다.") from None
        _audit_db(connection, actor, "bank.update", {"id": bank_id, "issuer": row["issuer"], "before": {key: row[key] for key in changes}, "after": changes})
    return f"{row['issuer']} 은행 설정을 저장했습니다."


def admin_companies():
    from functions import user_actions
    from managers.company_account_manager import CompanyAccounts
    with connect_readonly() as connection:
        companies = CompanyAccounts.summary(connection)
    commands = [item for item in user_actions.catalog() if not item["job"]]
    return {"companies": companies, "commands": commands}


def admin_company_detail(code):
    from functions import company_actions
    bot = domain().bot
    account = company_actions.company_account(bot, code)
    info = bot.user_mgr.get_total_assets(account)
    with connect_db(timeout=2) as connection:
        ensure_auth_table(connection)
        login = connection.execute("SELECT updated_epoch FROM web_auth_credentials WHERE user_id=?", (account,)).fetchone()
        shareholders = _shareholders(connection, code)
    return {"account": account, "webLogin": bool(login), "loginId": code, "shareholders": shareholders, "assets": json.loads(json.dumps(info, default=lambda value: dict(value) if hasattr(value, "keys") else str(value)))}


def admin_identity(actor):
    """Which treasury/company the administrator's national commands act for ($login)."""
    from functions.admin_prefix import national_identity
    bot = domain().bot
    account, name = national_identity(bot, actor)
    with connect_readonly() as connection:
        countries = [row[0] for row in connection.execute("SELECT nationality FROM country_currencies ORDER BY nationality")]
        companies = [{"code": row[0], "name": row[1]} for row in connection.execute(
            "SELECT company_code,name FROM company WHERE status='active' AND COALESCE(share_class,'common')='common' "
            "ORDER BY company_code")]
    return {"identity": {"account": account, "name": name}, "countries": countries, "companies": companies}


def admin_login_as(actor, payload):
    """$login on the web: the account the administrator signs in as — a country's own account
    (its ID is the country name) or a company's capital account."""
    from managers.company_account_manager import CompanyAccounts
    target = str(payload.get("target") or "").strip()
    with connect_db(timeout=5) as connection:
        from managers.currency_manager import CurrencyManager
        nationality = CurrencyManager.nationality_of(connection, target)
        if connection.execute("SELECT 1 FROM country_currencies WHERE nationality=?", (nationality,)).fetchone():
            account = CurrencyManager.treasury_id(connection, nationality)
        elif connection.execute("SELECT 1 FROM company WHERE company_code=? AND status='active'", (target,)).fetchone():
            account = CompanyAccounts.account_id(connection, target)
        else:
            raise ValueError("등록된 국가 ID 또는 법인 ID를 입력해주세요.")
    user = identity_for(account, require_credential=False)
    if not user or user["role"] not in DELEGABLE_ROLES:
        raise ValueError("이 계정으로는 로그인할 수 없습니다. 국가 계정 또는 법인 계정만 가능합니다.")
    audit_admin_access(actor, "admin.login_as", {"target": target, "account": account})
    return {"userId": account, "nickname": user["nickname"], "role": user["role"]}


def admin_identity_action(actor, payload):
    from functions.admin_prefix import national_login, national_logout
    target = str(payload.get("target") or "").strip()
    return national_login(domain().bot, actor, target) if target else national_logout(domain().bot, actor)


def admin_company_financial(code, period=None):
    from managers.financial_manager import FinancialManager
    from managers.company_account_manager import CompanyAccounts
    manager = FinancialManager(domain().db)
    return {"report": CompanyAccounts.financial_report(domain().db, code, period or None), "periods": manager.periods(code)}


def own_company_financial(user, period=None):
    """A company account's own statements (read-only; editing stays with administrators)."""
    if user["role"] != "company":
        return None
    with connect_readonly() as connection:
        row = connection.execute("SELECT company_code FROM company_accounts WHERE user_id=?", (user["userId"],)).fetchone()
    return {"company": row[0], **admin_company_financial(row[0], period)} if row else None


def user_history(user_id, limit=150):
    """거래내역: transfers sent and received, basic income and currency exchanges, newest first.
    Amounts are stored in millionths of a currency unit."""
    owner = trading_user_id(user_id)
    events = []
    with connect_readonly() as connection:
        tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        name = lambda alias: f"COALESCE((SELECT nickname FROM users WHERE user_id={alias}),{alias})"
        if "currency_transfer_transactions" in tables:
            for row in connection.execute(
                    f"SELECT t.*,{name('t.sender_id')} AS sender,{name('t.recipient_id')} AS recipient FROM currency_transfer_transactions t "
                    "WHERE t.sender_id=? OR t.recipient_id=? ORDER BY t.recorded_epoch DESC LIMIT ?", (owner, owner, limit)):
                outgoing = row["sender_id"] == owner
                events.append({"kind": "transfer_out" if outgoing else "transfer_in", "epoch": row["recorded_epoch"],
                               "currency": row["source_currency"] if outgoing else row["target_currency"],
                               "amount": (-row["source_units"] if outgoing else row["target_units"]) / 1_000_000,
                               "counterpart": row["recipient"] if outgoing else row["sender"],
                               "counterpartUserId": row["recipient_id"] if outgoing else row["sender_id"],
                               "account": row["source_account"] if outgoing else row["target_account"]})
        if "basic_income_payments" in tables:
            for row in connection.execute("SELECT * FROM basic_income_payments WHERE user_id=? ORDER BY recorded_epoch DESC LIMIT ?", (owner, limit)):
                events.append({"kind": "basic_income", "epoch": row["recorded_epoch"], "currency": row["target_currency"],
                               "amount": row["target_units"] / 1_000_000, "counterpart": "국고", "account": None})
        if "currency_transactions" in tables:
            for row in connection.execute("SELECT * FROM currency_transactions WHERE user_id=? ORDER BY recorded_epoch DESC LIMIT ?", (owner, limit)):
                events.append({"kind": "exchange", "epoch": row["recorded_epoch"], "currency": row["target_currency"],
                               "amount": row["target_units"] / 1_000_000, "counterpart": f"{row['source_currency']} {row['source_units'] / 1_000_000:g} → {row['target_currency']}", "account": None})
    events.sort(key=lambda item: item["epoch"], reverse=True)
    return events[:limit]


def user_wallet_history(user_id, source_type, source_account, limit=150):
    """Statement for one account or the user's ID-backed cash wallet."""
    owner = trading_user_id(user_id)
    source_type = str(source_type or "")
    source_account = str(source_account or "")
    if source_type not in {"cash", "account"} or not source_account:
        raise ValueError("invalid_wallet")
    with connect_readonly() as connection:
        if source_type == "cash":
            if source_account != owner:
                raise ValueError("wallet_not_found")
        elif not connection.execute(
            "SELECT 1 FROM accounts WHERE account_number=? AND user_id=?",
            (source_account, owner),
        ).fetchone():
            raise ValueError("wallet_not_found")
        rows = connection.execute(
            "SELECT entry_id,recorded_epoch,currency_code,decimal_places,delta_minor_units,"
            "balance_minor_units FROM customer_wallet_ledger "
            "WHERE user_id=? AND source_type=? AND source_account=? "
            "ORDER BY recorded_epoch DESC,entry_id DESC LIMIT ?",
            (owner, source_type, source_account, max(1, min(500, int(limit)))),
        ).fetchall()
        tables = {row[0] for row in connection.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}
        from decimal import Decimal
        from functions.exact_money import native_value

        events = []
        for row in rows:
            entry_id = int(row["entry_id"])
            epoch = int(row["recorded_epoch"])
            delta = int(row["delta_minor_units"])
            currency = str(row["currency_code"])
            label = "입금" if delta > 0 else "출금"
            detail = "현금 지갑 잔액 변동" if source_type == "cash" else "통장 잔액 변동"
            counterpart = None
            counterpart_id = None
            if "dividend_payment_wallet_links" in tables:
                dividend = connection.execute(
                    "SELECT d.asset_code,d.dividend_kind FROM dividend_payment_wallet_links l "
                    "JOIN dividend_payments p USING(payment_id) "
                    "JOIN dividend_distributions d USING(distribution_id) "
                    "WHERE l.wallet_entry_id=?", (entry_id,),
                ).fetchone()
                if dividend:
                    label = "배당"
                    detail = f"{dividend['asset_code']} · {'특별배당' if dividend['dividend_kind']=='special' else '정기배당'}"
            if "market_execution_wallet_links" in tables:
                trade = connection.execute(
                    "SELECT e.asset_code,e.quantity,e.buyer_id,e.seller_id FROM market_execution_wallet_links l "
                    "JOIN market_execution_events e USING(execution_key) WHERE l.wallet_entry_id=?",
                    (entry_id,),
                ).fetchone()
                if trade:
                    bought = str(trade["buyer_id"]) == owner
                    label = "매수" if bought else "매도"
                    detail = f"{trade['asset_code']} · {native_value(trade['quantity'])}주"
                    counterpart_id = str(trade["seller_id"] if bought else trade["buyer_id"] or "") or None
            if "option_premium_events" in tables:
                premium = connection.execute(
                    "SELECT contract_code,quantity,buyer_id FROM option_premium_events WHERE wallet_entry_id=?",
                    (entry_id,),
                ).fetchone()
                if premium:
                    label = "옵션 프리미엄 수취"
                    detail = f"{premium['contract_code']} · {premium['quantity']}계약"
                    counterpart_id = str(premium["buyer_id"])
            if "option_order_cash_links" in tables:
                option_cash = connection.execute(
                    "SELECT l.movement,o.asset_code FROM option_order_cash_links l "
                    "JOIN market_orders o USING(order_id) WHERE l.wallet_entry_id=?", (entry_id,),
                ).fetchone()
                if option_cash:
                    label = "옵션 주문 예치" if option_cash["movement"] == "reserve" else "옵션 예치금 반환"
                    detail = str(option_cash["asset_code"])
            cash_link = None
            if "currency_cash_wallet_links" in tables:
                cash_link = connection.execute("""SELECT l.transaction_kind,l.role,
                    COALESCE(t.source_currency,x.source_currency) source_currency,
                    COALESCE(t.target_currency,x.target_currency) target_currency,
                    t.sender_id,t.recipient_id
                    FROM currency_cash_wallet_links l
                    LEFT JOIN currency_transfer_transactions t
                        ON l.transaction_kind='transfer' AND t.transaction_id=l.transaction_id
                    LEFT JOIN currency_transactions x
                        ON l.transaction_kind='exchange' AND x.transaction_id=l.transaction_id
                    WHERE l.wallet_entry_id=?""", (entry_id,)).fetchone()
                if cash_link:
                    detail = f"{cash_link['source_currency']} → {cash_link['target_currency']}"
                    if cash_link["role"] == "fee":
                        label = "환전 수수료 수취"
                    elif cash_link["transaction_kind"] == "exchange":
                        label = "환전 출금" if cash_link["role"] == "source" else "환전 입금"
                    else:
                        outgoing = cash_link["role"] == "source"
                        label = "송금" if outgoing else "송금 수령"
                        counterpart_id = str(cash_link["recipient_id"] if outgoing else cash_link["sender_id"])
                        nickname = connection.execute("SELECT NULLIF(nickname,'') FROM users WHERE user_id=?",
                                                      (counterpart_id,)).fetchone()
                        counterpart = (nickname[0] if nickname else None) or counterpart_id
            if not cash_link and "currency_transfer_transactions" in tables and label in {"입금", "출금"}:
                transfer = connection.execute(
                    "SELECT t.sender_id,t.recipient_id,t.source_currency,t.target_currency "
                    "FROM currency_transfer_transactions t WHERE "
                    "((t.sender_id=? AND COALESCE(t.source_account,t.sender_id)=? AND -t.source_units=?) OR "
                    "(t.recipient_id=? AND COALESCE(t.target_account,t.recipient_id)=? AND t.target_units=?)) "
                    "AND ABS(t.recorded_epoch-?)<=2 "
                    "ORDER BY ABS(t.recorded_epoch-?) LIMIT 1",
                    (owner, source_account, delta, owner, source_account, delta, epoch, epoch),
                ).fetchone()
                if transfer and label not in {"배당", "매수", "매도"}:
                    outgoing = str(transfer["sender_id"]) == owner
                    label = "송금" if outgoing else "송금 수령"
                    counterpart_id = str(transfer["recipient_id"] if outgoing else transfer["sender_id"])
                    counterpart = connection.execute(
                        "SELECT COALESCE(NULLIF(nickname,''),user_id) FROM users WHERE user_id=?",
                        (counterpart_id,),
                    ).fetchone()
                    counterpart = counterpart[0] if counterpart else counterpart_id
                    detail = f"{transfer['source_currency']} → {transfer['target_currency']}"
            if "basic_income_payments" in tables and label in {"입금", "출금"}:
                income = connection.execute(
                    "SELECT 1 FROM basic_income_payments WHERE user_id=? AND target_currency=? "
                    "AND target_units=? AND ABS(recorded_epoch-?)<=2 LIMIT 1",
                    (owner, currency, delta, epoch),
                ).fetchone()
                if income and delta > 0:
                    label, detail, counterpart = "기본소득", "국고 지급", "국고"
            events.append({
                "entryId": entry_id, "epoch": epoch, "sourceType": source_type,
                "sourceAccount": source_account, "currency": currency,
                "decimalPlaces": int(row["decimal_places"]),
                "amount": str(Decimal(delta) / Decimal(1_000_000)),
                "balance": str(Decimal(int(row["balance_minor_units"])) / Decimal(1_000_000)),
                "label": label, "detail": detail, "counterpart": counterpart,
                "counterpartUserId": counterpart_id,
            })
    return {"userId": owner, "sourceType": source_type, "sourceAccount": source_account,
            "events": events}


def _load_organization_graph(code, min_percent):
    from web_api.organizations import ownership_graph
    with connect_db(timeout=5) as connection:
        return ownership_graph(connection, code, min_percent=min_percent)


def admin_company_journal(code, period=None):
    from managers.financial_manager import FinancialManager
    return FinancialManager(domain().db).journal(code, period or None)


def admin_company_journal_action(actor, code, payload):
    """Adjusting entries, reversals, operating profile and month close — the Discord accounting forms."""
    from managers.financial_manager import FinancialManager
    manager = FinancialManager(domain().db)
    action = str(payload.get("action") or "")
    note = str(payload.get("description") or "").strip()
    if action == "entry":
        if not note:
            raise ValueError("거래 설명을 입력해주세요.")
        message = manager.manual(actor, code, note, payload.get("lines"), str(payload.get("flow") or "none"))
    elif action == "reverse":
        if not note:
            raise ValueError("정정 사유를 입력해주세요.")
        message = manager.manual(actor, code, note, [], reversal=int(payload.get("entryId")))
    elif action == "configure":
        message = manager.configure(actor, code, payload.get("config"))
    elif action == "estimate":
        message = manager.estimate_current_month(actor, code)
    elif action == "close":
        message = manager.close_period(actor, code, str(payload.get("period") or ""))
    else:
        raise ValueError("invalid_action")
    audit_admin_access(actor, f"company_financial.{action}", {"company": code, **{k: v for k, v in payload.items() if k != "action"}})
    return message


def admin_company_share_history(code):
    from managers.share_restructuring_manager import ShareRestructuringManager
    return {"resolutions": ShareRestructuringManager(domain().bot).history(code)}


def admin_company_share_action(actor, code, payload):
    from managers.share_restructuring_manager import ShareRestructuringManager
    from managers.corporate_actions_manager import CorporateActionsManager
    if not isinstance(payload, dict):
        raise ValueError("요청 내용을 확인해주세요.")
    bot = domain().bot
    if payload.get("action") == "retire_issuance":
        if set(payload) != {"action"}:
            raise ValueError("주식 종류 폐지 요청을 확인해주세요.")
        success, message = CorporateActionsManager(bot).retire_share_class(actor, code)
        audit_admin_access(actor, "organization.share_class_retire", {
            "legacy_product_code": str(code), "success": bool(success),
        })
        _read_cache.invalidate()
        _organization_graph_cache.invalidate()
        return str(message) if success or str(message).startswith("❌") else "❌ " + str(message)
    if payload.get("action") == "issue_shares":
        if set(payload) - {"action", "mode", "quantity", "issuePrice"} or not {"mode", "quantity"} <= set(payload):
            raise ValueError("신주 발행 유형과 수량을 확인해주세요.")
        mode = {"paid": "유상", "bonus": "무상"}.get(str(payload["mode"]))
        if not mode or (mode == "유상" and "issuePrice" not in payload) or (mode == "무상" and "issuePrice" in payload):
            raise ValueError("유상증자는 발행가를, 무상증자는 발행가 없이 입력해주세요.")
        success, message = CorporateActionsManager(bot).increase_capital(
            actor, mode, code, payload["quantity"], payload.get("issuePrice"))
        audit_admin_access(actor, "organization.share_class_issue", {
            "legacy_product_code": str(code), "mode": mode,
            "quantity": payload["quantity"], "success": bool(success),
        })
        _read_cache.invalidate()
        _organization_graph_cache.invalidate()
        return str(message) if success or str(message).startswith("❌") else "❌ " + str(message)
    if payload.get("action") == "record_resolution":
        if set(payload) != {"action", "ratio", "decision", "meetingReference", "articlesReference", "parValue"}:
            raise ValueError("의결 결과·문서·현재 액면가를 모두 입력해주세요.")
        key = ShareRestructuringManager(bot).record(actor, code, payload["ratio"], payload["decision"],
            payload["meetingReference"], payload["articlesReference"], payload["parValue"])
        return f"주총 의결 #{key}을 등록했습니다. 주식 수는 변경되지 않았습니다. 집행은 관리자가 별도로 실행합니다."
    if payload.get("action") == "execute":
        if set(payload) - {"action", "mode", "ratio", "resolutionId", "oldShares", "newShares"} or "mode" not in payload:
            raise ValueError("집행 방식과 비율을 확인해주세요.")
        mode = payload["mode"]
        if mode == "ratio_split":
            if not {"oldShares", "newShares"} <= set(payload):
                raise ValueError("기존 주식 수와 새 주식 수를 입력해주세요.")
        elif "ratio" not in payload or {"oldShares", "newShares"} & set(payload):
            raise ValueError("집행 방식에 맞는 비율을 입력해주세요.")
        resolution = payload.get("resolutionId")
        if resolution is not None:
            resolution = CorporateActionsManager._integer(resolution, "의결 번호", 1)
        success, message = CorporateActionsManager(bot).adjust_face_value(actor,
            "병합" if mode == "reverse_split" else "분할", code, payload.get("ratio", 2), mode=mode, resolution_id=resolution,
            old_shares=payload.get("oldShares"), new_shares=payload.get("newShares"))
        _read_cache.invalidate()
        return str(message) if success or str(message).startswith("❌") else "❌ " + str(message)
    raise ValueError("의결 등록 또는 관리자 집행을 선택해주세요.")


def admin_company_command(actor, code, payload):
    from decimal import InvalidOperation
    from functions import company_actions, user_actions
    command = str(payload.get("command", ""))
    values = user_actions.parse_values(command, payload.get("values") or {})
    try:
        success, message, _ = company_actions.run(domain().bot, actor, code, command, values)
    except (KeyError, InvalidOperation, sqlite3.IntegrityError, RuntimeError) as exc:
        raise ValueError(str(exc) or "명령어를 처리하지 못했습니다.") from exc
    with connect_readonly() as connection:
        message = str(message).replace("기준 통화", _configured_base_currency(connection))
    return message if success or str(message).startswith("❌") else "❌ " + str(message)


def run_user_command(user, payload):
    """HTS form for a Discord user command, run as the user's trading identity."""
    from functions import user_actions
    command = str(payload.get("command", ""))
    values = user_actions.parse_values(command, payload.get("values") or {})
    if command == "파산":
        job = queue_bot_job("relief_request", user["userId"], {"type": "파산", "name": user["nickname"]})
        return True, f"⏳ 파산 신청을 Discord 봇에 전달했습니다 (#{job}). 봇이 관리자에게 DM으로 알립니다.", None
    if command == "주총소집":
        job = queue_bot_job("user_shareholder_meeting", user["userId"], {"code": values["code"], "place": values["place"]})
        return True, f"⏳ 주주총회 소집을 Discord 봇에 전달했습니다 (#{job}). 봇이 주주들에게 DM을 보냅니다.", None
    from decimal import InvalidOperation
    trader = trading_user_id(user["userId"])
    try:
        success, message, data = user_actions.execute(domain().bot, trader, command, values)
    except (KeyError, InvalidOperation, sqlite3.IntegrityError) as exc:
        raise ValueError(str(exc) or "명령어를 처리하지 못했습니다.") from exc
    except RuntimeError as exc:
        raise ValueError(str(exc)) from exc
    _read_cache.invalidate(("portfolio", trader), ("orders", trader))
    with connect_readonly() as connection:
        message = str(message).replace("기준 통화", _configured_base_currency(connection)).replace("기준통화", _configured_base_currency(connection))
    return success, message, data


def _with_kind_terms(row):
    """A product's or account's 통장 종류 terms as an object (product rows: defaults + overrides)."""
    from managers.deposit_accounts import KIND_TERMS
    raw = row.get("kind_terms")
    terms = json.loads(raw) if raw else {}
    if "code" in row:  # a product: show the contract a new account would sign
        terms = {**KIND_TERMS.get(row.get("account_kind") or "", {}), **terms}
    row["kind_terms"] = terms
    return row


def _estimated_apr(connection, product_code, now):
    """APR at the product's advertised rate and fees (estimatedApr). An estimate: the signed rate and APR are fixed at the contract."""
    from managers.bank_manager import BankManager
    from managers.rate_manager import RateManager
    row = connection.execute("SELECT interest_rate,maturity_days,payment_frequency_days,amortization_type,day_count_convention,"
                             "origination_fee_percent,mandatory_cost_percent FROM liability WHERE product_code=?", (product_code,)).fetchone()
    principal = Decimal(1_000_000)
    fee = principal * (Decimal(str(row["origination_fee_percent"] or 0)) + Decimal(str(row["mandatory_cost_percent"] or 0))) / 100
    if fee >= principal:
        return None
    days, every = int(row["maturity_days"] or 365), int(row["payment_frequency_days"] or 30)
    dues = [now + day * 86400 for day in [*range(every, days, every), days]]
    schedule = BankManager._loan_cashflows(principal, row["interest_rate"], days, every, row["amortization_type"],
                                           row["day_count_convention"], now, dues, 2)
    return round(RateManager.annual_percentage_rate(
        row["interest_rate"], fee, principal - fee, days, principal=principal,
        cashflows=[(day, part + interest) for day, part, interest in schedule] or None), 3)


def user_lookups(user):
    """Choices for the HTS command forms: products, the user's accounts and loans, countries."""
    trader = trading_user_id(user["userId"])
    with connect_readonly() as connection:
        def rows(sql, params=()):
            return [dict(row) for row in connection.execute(sql, params)] if _table_exists(connection, sql.split(" FROM ")[1].split()[0]) else []
        from functions.jurisdiction_rules import apr_display_for
        apr_display = apr_display_for(connection, user["userId"], epoch=int(time.time())) if _table_exists(connection, "jurisdiction_rate_rules") else None
        return {
            "savingProducts": [_with_kind_terms(row) for row in rows("SELECT product_code AS code,name,interest_rate,deposit_amount,maturity_days,quote_currency,product_kind,account_kind,kind_terms,transaction_policy FROM saving WHERE status='active' ORDER BY product_kind,name")],
            "loanProducts": [{**row, "aprDisplay": apr_display, **({"estimatedApr": _estimated_apr(connection, row["code"], int(time.time()))} if apr_display else {})} for row in rows("SELECT product_code AS code,name,interest_rate,loan_limit,maturity_days,min_credit_score,quote_currency FROM liability WHERE status='active' AND issuer<>'국립정책금융공사' ORDER BY name")],
            "accounts": [_masked(_with_kind_terms(row)) for row in rows("SELECT account_number,product_code,account_type,quote_currency,balance,balance_units,principal,account_kind,kind_terms,overdraft_units,overdraft_limit_units,deferred_interest_units FROM accounts WHERE user_id=? ORDER BY account_number", (trader,))],
            "loans": rows("SELECT loan_id,product_code,outstanding_balance,quote_currency,maturity_epoch,status FROM loans WHERE user_id=? AND outstanding_balance>0 ORDER BY loan_id", (trader,)),
            "futures": rows("SELECT product_code AS code,name FROM investment WHERE product_type='stock_future' AND status='active' ORDER BY name"),
            "countries": [row["nationality"] for row in rows("SELECT nationality FROM country_currencies ORDER BY nationality")],
        }


def bot_jobs(limit=20):
    with connect_db(timeout=2) as connection:
        ensure_bot_jobs_table(connection)
        return [dict(row) for row in connection.execute(
            "SELECT * FROM web_bot_jobs ORDER BY job_id DESC LIMIT ?", (limit,))]


def run_admin_command(actor, payload):
    from managers.admin_commands_manager import AdminCommandsManager, COMMANDS
    command = str(payload.get("command", "")).strip().removeprefix("$")
    arguments = payload.get("arguments", "")
    if command not in COMMANDS:
        raise ValueError("알 수 없는 관리자 명령어입니다.")
    if not isinstance(arguments, str) or len(arguments) > 8000:
        raise ValueError("명령어 인자를 확인해주세요.")
    from decimal import InvalidOperation
    try:
        result = AdminCommandsManager(domain().bot).execute(actor, command, arguments)
    except (KeyError, InvalidOperation, sqlite3.IntegrityError) as exc:
        raise ValueError(str(exc) or "명령어를 처리하지 못했습니다.") from exc
    _read_cache.invalidate()
    kind = "admin_command.read" if command == "복권당첨번호보기" else "admin_command"
    audit_admin_access(actor, kind, {"command": command, "arguments": arguments[:500]})
    with connect_readonly() as connection:
        currency = _configured_base_currency(connection)
    return str(result or "완료했습니다.").replace("기준 통화", currency).replace("기준통화", currency)


def update_admin_user(actor, user_id, changes):
    if not isinstance(changes, dict):
        raise ValueError("changes must be an object")
    return domain().admin_control.user(actor, user_id, changes)


def accounting_close_overview(check=False):
    """Residuals and history are quick; the full reconciliation (slow on a big database) only runs when asked."""
    from managers.accounting_journal import AccountingJournal
    from managers.fx_residual import FxResiduals
    from managers.baseline_report import BaselineReport
    from managers.fx_revaluation import FxRevaluation
    with domain().db.readonly() as conn:
        residuals = FxResiduals.report(conn)
        history = FxResiduals.history(conn)
        baselines = BaselineReport.collect(conn)
        baseline_findings = BaselineReport.immutability_findings(conn)
        wallet_chain = AccountingJournal.wallet_balance_chain(conn)
        fx_check = FxRevaluation.close_check(conn)
        revaluation = {"preview": FxRevaluation.preview(conn), "history": FxRevaluation.history(conn),
                       "period": fx_check['period'], "closeCheck": fx_check,
                       "corrections": FxRevaluation.corrections(conn)}
        report = AccountingJournal.reconcile_all_financial_ledgers(conn) if check else None
    pending = sum(1 for row in residuals if row["pending"] > 0)
    fx_findings = revaluation["closeCheck"]["findings"]
    gates = [{"key": "fx_residual", "label": "환전 반올림 잔여 정리", "ok": pending == 0, "detail": f"정리할 통화 {pending}개"},
             {"key": "fx_revaluation", "label": "외환 포지션 평가", "ok": not fx_findings,
              "detail": f"이번 기간 평가 이상 {len(fx_findings)}건"},
             {"key": "baseline_immutable", "label": "기준선 수정 방지", "ok": not baseline_findings,
              "detail": f"수정 가능한 기준선 {len(baseline_findings)}개"},
             {"key": "wallet_balance_chain", "label": "지갑 저장 잔액 누적", "ok": not wallet_chain["balance_chain_gaps"],
              "detail": f"어긋남 {wallet_chain['balance_chain_gaps']}건 · 기준선 이전 {wallet_chain['balance_chain_baselined_rows']}건"}]
    close_ready = None
    if report is not None:
        coverage = report.get("amount_field_coverage") or {}
        unconnected = (report.get("consumer_coverage") or {}).get("unconnected") or []
        gates = [
            {"key": "reconcile", "label": "통합 원장 대사", "ok": report["status"] == "matched",
             "detail": f"이상 {len(report['findings'])}건"},
            {"key": "coverage", "label": "금액 필드 분류", "ok": coverage.get("status") == "matched",
             "detail": f"미분류 {len(coverage.get('unclassified') or [])}건"},
            {"key": "lineage", "label": "금액 계보(원장 연결)", "ok": not unconnected,
             "detail": f"원장에 연결되지 않은 금액 표 {len(unconnected)}개"},
        ] + gates
        close_ready = bool(report.get("close_ready")) and pending == 0 and not fx_findings and not baseline_findings and not wallet_chain["balance_chain_gaps"]
    return {"gates": gates, "checked": report is not None, "closeReady": close_ready, "residuals": residuals, "history": history,
            "revaluation": revaluation, "baselines": baselines, "baselineFindings": baseline_findings}


def accounting_close_action(actor, payload):
    from managers.fx_residual import FxResiduals
    if not isinstance(payload, dict):
        raise ValueError("invalid_close_action")
    action = str(payload.get("action") or "")
    with domain().db.atomic() as conn:
        if action == "recognize":
            booked = FxResiduals.recognize(conn, actor)
            message = ", ".join(f"{currency} {units}" for currency, units in booked) + " 을(를) 환전 손익으로 기록했습니다." if booked else "새로 기록할 잔여가 없습니다."
        elif action == "revalue":
            from managers.fx_revaluation import FxRevaluation
            done = FxRevaluation.run(conn, actor)
            message = ", ".join(f"{currency} {kind} {pnl:+d}" for currency, kind, pnl in done) + " (기준통화 최소단위)" if done else "이번 기간 평가는 이미 끝났습니다."
        elif action == "transfer":
            units = payload.get("units")
            if isinstance(units, bool) or not isinstance(units, int):
                raise ValueError("이전 금액은 정수 최소단위여야 합니다.")
            treasury = FxResiduals.transfer(conn, actor, str(payload.get("currency") or ""), units)
            message = f"{units} 최소단위를 국고({treasury})로 이전했습니다."
        else:
            raise ValueError("unknown_close_action")
    with connect_db(timeout=5) as connection:
        _audit_db(connection, actor, f"accounting_close.{action}", {"currency": payload.get("currency"), "units": payload.get("units")})
    return message


def liquidity_overview():
    from managers.liquidity_manager import FIRMS, PROFILES
    manager = _liquidity_manager()
    with connect_readonly() as connection:
        candidates = [dict(row) for row in connection.execute(
            "SELECT c.company_code AS code, c.name FROM company c WHERE c.status='active' AND c.share_class='common' "
            "AND NOT EXISTS (SELECT 1 FROM liquidity_providers p WHERE p.company_code=c.company_code) ORDER BY c.company_code")]
        provisioned = {row[0] for row in connection.execute("SELECT company_code FROM company WHERE company_code IN (%s)" % ",".join("?" * len(FIRMS)),
                                                              [firm[1] for firm in FIRMS])}
    return {"providers": manager.providers(), "candidates": candidates,
            "profiles": {key: {"spreadBps": value["spread_bps"], "levels": value["levels"], "assets": value["assets"],
                               "cycleSeconds": value["cycle_seconds"]} for key, value in PROFILES.items()},
            "firmsPending": [firm[1] for firm in FIRMS if firm[1] not in provisioned]}


def _liquidity_manager():
    from managers.liquidity_manager import LiquidityManager
    domain_ = domain()
    return LiquidityManager(domain_.db, domain_.order_book)


def liquidity_action(actor, payload):
    """Add/remove a company in the liquidity set, change its temperament, switch it on/off, or create the 12 firms."""
    if not isinstance(payload, dict):
        raise ValueError("invalid_liquidity_action")
    action = str(payload.get("action") or "")
    manager = _liquidity_manager()
    code = str(payload.get("companyCode") or "").strip()
    if action == "add":
        manager.add_provider(code, str(payload.get("profile") or ""), strategy=str(payload.get("strategy") or "inventory"))
    elif action == "remove":
        manager.remove_provider(code)
    elif action == "profile":
        manager.set_profile(code, str(payload.get("profile") or ""))
    elif action == "strategy":
        manager.set_strategy(code, str(payload.get("strategy") or ""))
    elif action == "enable":
        manager.set_enabled(code, bool(payload.get("enabled")))
    elif action == "provision":
        created = manager.provision_firms()
        message = f"{len(created)}개 회사를 만들고 낙원국고에서 자본을 지급했습니다."
        with connect_db(timeout=5) as connection:
            _audit_db(connection, actor, "liquidity.provision", {"created": created})
        return message
    else:
        raise ValueError("unknown_liquidity_action")
    with connect_db(timeout=5) as connection:
        _audit_db(connection, actor, f"liquidity.{action}", {"companyCode": code, "profile": payload.get("profile")})
    return "완료했습니다."


def create_admin_event(actor, payload):
    if not isinstance(payload, dict):
        raise ValueError("invalid_event")
    result = domain().admin_manager.create_market_event(
        actor,
        payload.get("eventType"),
        payload.get("severity"),
        payload.get("assetCode") or None,
        payload.get("durationSeconds", 3600),
        target_price=payload.get("targetPrice"),
        target_percent=payload.get("targetPercent"),
    )
    audit_admin_access(actor, "market_event.create", {key: payload.get(key) for key in
                       ("eventType", "severity", "assetCode", "durationSeconds", "targetPrice", "targetPercent")})
    return result


def request_json(handler, limit=32_768):
    try:
        size = int(handler.headers.get("content-length", "0"))
        if size < 0 or size > limit:
            raise ValueError("request_too_large")
        body = handler.rfile.read(size) if size else b"{}"
        value = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError("invalid_json") from exc
    return value


def internal_user_id(handler):
    return unquote(handler.headers.get("x-inazina-user-id", ""))


class Handler(BaseHTTPRequestHandler):
    server_version = "InazinaInternal/1.0"

    def handle_one_request(self):
        started = time.perf_counter()
        try:
            return super().handle_one_request()
        finally:
            # The delegation header belongs to one request; keep-alive reuses the thread.
            _DELEGATION.by = ""
            elapsed = (time.perf_counter() - started) * 1000
            if elapsed >= 100:
                import logging
                logging.getLogger("inazina.performance").warning(
                    "http_request %.1f ms", elapsed
                )

    def do_GET(self):
        _DELEGATION.by = unquote(self.headers.get("x-inazina-delegated-by", ""))
        if not INTERNAL_TOKEN or not hmac.compare_digest(
            self.headers.get("x-inazina-internal-token", ""), INTERNAL_TOKEN
        ):
            # No pages and no login of its own: a request without the internal token gets the JSON 401, browsers included.
            self.send_json(401, {"error": "internal_authentication_required"})
            return
        try:
            parsed = urlsplit(self.path)
            path = parsed.path
            _REQUEST.path = path
            if path == "/internal/health":
                with connect_readonly() as connection:
                    connection.execute("SELECT 1").fetchone()
                self.send_json(200, {"status": "ok", "service": "inazina-python-data"})
            elif path == "/internal/auth/countries":
                self.send_json(200, {"countries": auth_countries()})
            elif path == "/internal/search-indicators":
                from web_api.search_indicators import search_indicators
                with connect_readonly() as connection:
                    self.send_json(200, search_indicators(connection, parse_qs(parsed.query).get("search", [""])[0]))
            elif path == "/internal/search-indicator-chart":
                from web_api.search_indicators import search_indicator_chart
                query = parse_qs(parsed.query)
                with connect_readonly() as connection:
                    self.send_json(200, search_indicator_chart(
                        connection, query.get("kind", [""])[0], query.get("key", [""])[0]))
            elif path == "/internal/me":
                user_id = internal_user_id(self)
                user = identity(user_id)
                if not user:
                    self.send_json(403, {"error": "active_user_required"})
                else:
                    self.send_json(200, {"user": user})
            elif path in ("/internal/me/announcements", "/internal/me/announcements/all"):
                user = identity(internal_user_id(self))
                if not user or user["role"] not in ("user", "admin"):
                    self.send_json(403, {"error": "active_user_required"})
                else:
                    from web_api import announcements
                    with connect_readonly() as connection:
                        items = announcements.member_view(connection, user["userId"], "all" if path.endswith("/all") else "unseen")
                    self.send_json(200, {"announcements": items})
            elif path == "/internal/me/ownership-graph":
                user_id = internal_user_id(self)
                if not identity(user_id):
                    self.send_json(403, {"error": "active_user_required"})
                else:
                    from managers.organization_manager import OrganizationManager
                    with connect_readonly() as connection:
                        graph = OrganizationManager.user_ownership_graph(connection, user_id)
                    self.send_json(200, {"graph": graph})
            elif path in {"/internal/board/posts", "/internal/board/boards"} or path.startswith(("/internal/board/posts/", "/internal/board/files/")):
                viewer = identity(internal_user_id(self)) if internal_user_id(self) else None
                try:
                    self.send_json(200, board_get(path, parse_qs(parsed.query), viewer))
                except LookupError:
                    self.send_json(404, {"error": "not_found"})
            elif path == "/internal/admin/documents" or path.startswith("/internal/admin/documents/"):
                user = identity(internal_user_id(self))
                if not user or user["role"] != "admin":
                    self.send_json(403, {"error": "admin_required"})
                elif path == "/internal/admin/documents":
                    _apply_due_documents()
                    self.send_json(200, {"documents": documents.list_documents()})
                else:
                    self.send_json(200, documents.read_document(path.removeprefix("/internal/admin/documents/")))
            elif path == "/internal/admin/board":
                user = identity(internal_user_id(self))
                if not user or user["role"] != "admin":
                    self.send_json(403, {"error": "admin_required"})
                else:
                    query = parse_qs(parsed.query)
                    with board_db() as connection:
                        if query.get("view", [""])[0] == "search":
                            self.send_json(200, board.admin_search_terms(connection))
                            return
                        self.send_json(200, board.admin_list(connection, query.get("status", ["all"])[0],
                                                             query.get("reported", ["0"])[0] == "1", query.get("search", [""])[0]))
            elif path == "/internal/hts/account":
                user_id = internal_user_id(self)
                if not identity(user_id):
                    self.send_json(403, {"error": "active_user_required"})
                else:
                    self.send_json(200, {"htsId": get_hts_login_id(user_id)})
            elif path == "/internal/hts/commands":
                from functions.user_actions import catalog
                user = identity(internal_user_id(self))
                if not user:
                    self.send_json(403, {"error": "active_user_required"})
                else:
                    self.send_json(200, {"commands": catalog(), "lookups": user_lookups(user)})
            elif path == "/internal/market/exchange-indexes":
                self.send_json(200, {"indexes": exchange_indexes()})
            elif path == "/internal/market/instruments":
                self.send_json(200, {"instruments": instruments()})
            elif path == "/internal/market/quotes":
                domain()
                self.send_json(200, _quote_cache.get(("public-quotes",), market_quotes.reader.read))
            elif path == "/internal/market/portfolio":
                user = identity(internal_user_id(self))
                if not user:
                    self.send_json(403, {"error": "active_user_required"})
                else:
                    trader = trading_user_id(user["userId"])
                    result = _read_cache.get(("portfolio", trader), lambda: portfolio(trader))
                    self.send_json(200, {"portfolio": result})
            elif path == "/internal/me/dr/movements":
                user = identity(internal_user_id(self))
                if not user:
                    self.send_json(403, {"error": "active_user_required"})
                else:
                    self.send_json(200, {"movements": user_dr_movements(user["userId"])})
            elif path == "/internal/me/dr/conversions":
                user = identity(internal_user_id(self))
                if not user:
                    self.send_json(403, {"error": "active_user_required"})
                else:
                    from managers.depositary_receipt_manager import DepositaryReceiptManager
                    instructions = DepositaryReceiptManager(domain().bot.db).list_custody_instructions(
                        user_id=user["userId"], limit=100,
                    )
                    self.send_json(200, {"instructions": instructions})
            elif path == "/internal/me/dr/voting-delegations":
                user = identity(internal_user_id(self))
                if not user:
                    self.send_json(403, {"error": "active_user_required"})
                else:
                    self.send_json(200, {
                        "delegations": user_dr_voting_delegations(user["userId"]),
                    })
            elif path == "/internal/me/dr/proxy-voting-delegations":
                user = identity(internal_user_id(self))
                if not user:
                    self.send_json(403, {"error": "active_user_required"})
                else:
                    self.send_json(200, {
                        "delegations": user_dr_received_voting_delegations(user["userId"]),
                    })
            elif path == "/internal/me/dr/voting-agenda":
                user = identity(internal_user_id(self))
                if not user:
                    self.send_json(403, {"error": "active_user_required"})
                else:
                    from managers.depositary_receipt_manager import DepositaryReceiptManager
                    agenda = DepositaryReceiptManager(domain().bot.db).list_user_voting_agenda(
                        user["userId"],
                    )
                    self.send_json(200, {"agenda": agenda})
            elif path in ("/internal/governance/meetings", "/internal/court/filings"):
                user = identity(internal_user_id(self))
                if not user:
                    self.send_json(403, {"error": "active_user_required"})
                else:
                    with governance_db() as connection:
                        self.send_json(200, governance.list_meetings(connection, user) if "governance" in path
                                       else {"filings": governance.list_filings(connection, user)})
            elif path == "/internal/info/panel":
                user = identity(internal_user_id(self))
                query = parse_qs(parsed.query)
                if not user:
                    self.send_json(403, {"error": "active_user_required"})
                else:
                    self.send_json(200, info_panel(trading_user_id(user["userId"]), query.get("category", ["main"])[0], query.get("page", ["0"])[0]))
            elif path == "/internal/me/company-financial":
                user = identity(internal_user_id(self))
                if not user:
                    self.send_json(403, {"error": "active_user_required"})
                else:
                    self.send_json(200, {"financial": own_company_financial(user, parse_qs(parsed.query).get("period", [None])[0])})
            elif path == "/internal/me/history":
                user = identity(internal_user_id(self))
                if not user:
                    self.send_json(403, {"error": "active_user_required"})
                else:
                    self.send_json(200, {"events": user_history(user["userId"])})
            elif path == "/internal/me/wallet-history":
                user = identity(internal_user_id(self))
                if not user:
                    self.send_json(403, {"error": "active_user_required"})
                else:
                    query = parse_qs(parsed.query)
                    self.send_json(200, user_wallet_history(
                        user["userId"], query.get("sourceType", [""])[0],
                        query.get("sourceAccount", [""])[0],
                    ))
            elif path == "/internal/me/dividend-payments":
                user = identity(internal_user_id(self))
                if not user:
                    self.send_json(403, {"error": "active_user_required"})
                else:
                    self.send_json(200, {"payments": user_dividend_payments(user["userId"])})
            elif path == "/internal/me/tax-residency":
                user = identity(internal_user_id(self))
                if not user or user["role"] != "user":
                    self.send_json(403, {"error": "active_user_required"})
                else:
                    self.send_json(200, user_tax_residency_profile(user["userId"]))
            elif path == "/internal/me/credit":
                user = identity(internal_user_id(self))
                if not user:
                    self.send_json(403, {"error": "active_user_required"})
                else:
                    self.send_json(200, user_credit_report(user["userId"]) or {})
            elif path == "/internal/me/stats":
                user = identity(internal_user_id(self))
                if not user:
                    self.send_json(403, {"error": "active_user_required"})
                else:
                    period = (parse_qs(urlsplit(self.path).query).get("period") or ["all"])[0]
                    self.send_json(200, user_stats(user["userId"], period))
            elif path in {"/internal/me/notifications", "/internal/me/payouts"}:
                user = identity(internal_user_id(self))
                if not user:
                    self.send_json(403, {"error": "active_user_required"})
                else:
                    self.send_json(200, user_notifications(user["userId"]) if path.endswith("notifications")
                                   else user_payouts(user["userId"]))
            elif path == "/internal/me/loan-schedules":
                user = identity(internal_user_id(self))
                if not user:
                    self.send_json(403, {"error": "active_user_required"})
                else:
                    self.send_json(200, user_loan_schedules(user["userId"]))
            elif path.startswith('/internal/admin/funds/'):
                user = identity(internal_user_id(self))
                if not user or user['role'] != 'admin':
                    self.send_json(403, {'error': 'admin_required'})
                else:
                    self.send_json(200, manage_fund(user['userId'], unquote(path.removeprefix('/internal/admin/funds/'))))
            elif path == "/internal/admin/overview":
                user = identity(internal_user_id(self))
                if not user or user["role"] != "admin":
                    self.send_json(403, {"error": "admin_required"})
                else:
                    self.send_json(200, admin_overview())
            elif path == "/internal/admin/instruments":
                user = identity(internal_user_id(self))
                if not user or user["role"] != "admin":
                    self.send_json(403, {"error": "admin_required"})
                else:
                    include_inactive = parse_qs(parsed.query).get("includeInactive", ["0"])[0] == "1"
                    self.send_json(200, {"instruments": instruments(include_inactive)})
            elif path == "/internal/admin/users":
                user = identity(internal_user_id(self))
                if not user or user["role"] != "admin":
                    self.send_json(403, {"error": "admin_required"})
                else:
                    query = parse_qs(parsed.query)
                    kind = "company" if query.get("kind", [""])[0] == "company" else "people"
                    search = query.get("search", [""])[0]
                    users = admin_users(search, kind)
                    audit_admin_access(user["userId"], "admin_users.read", {
                        "kind": kind, "filtered": bool(search),
                        "result_count": len(users),
                    })
                    self.send_json(200, {"users": users})
            elif path == "/internal/admin/accounting-close":
                user = identity(internal_user_id(self))
                if not user or user["role"] != "admin":
                    self.send_json(403, {"error": "admin_required"})
                else:
                    self.send_json(200, accounting_close_overview(check=(parse_qs(urlsplit(self.path).query).get("check") or ["0"])[0] == "1"))
            elif path == "/internal/admin/controls":
                user = identity(internal_user_id(self))
                if not user or user["role"] != "admin":
                    self.send_json(403, {"error": "admin_required"})
                else:
                    from web_api import controls_overview
                    audit_admin_access(user["userId"], "controls.read", {})
                    with connect_readonly() as connection:
                        self.send_json(200, controls_overview.overview(connection))
            elif path == "/internal/admin/approvals":
                user = identity(internal_user_id(self))
                if not user or user["role"] != "admin":
                    self.send_json(403, {"error": "admin_required"})
                else:
                    from functions import admin_approval
                    audit_admin_access(user["userId"], "admin_approvals.read", {})
                    with connect_readonly() as connection:
                        self.send_json(200, admin_approval.overview(connection))
            elif path == "/internal/admin/liquidity":
                user = identity(internal_user_id(self))
                if not user or user["role"] != "admin":
                    self.send_json(403, {"error": "admin_required"})
                else:
                    self.send_json(200, liquidity_overview())
            elif path.startswith("/internal/admin/liquidity/"):
                user = identity(internal_user_id(self))
                if not user or user["role"] != "admin":
                    self.send_json(403, {"error": "admin_required"})
                else:
                    try:
                        self.send_json(200, {"stocks": _liquidity_manager().detail(unquote(path.removeprefix("/internal/admin/liquidity/")))})
                    except ValueError as exc:
                        self.send_json(404, {"error": str(exc)})
            elif path == "/internal/admin/events":
                user = identity(internal_user_id(self))
                if not user or user["role"] != "admin":
                    self.send_json(403, {"error": "admin_required"})
                else:
                    self.send_json(200, {"events": admin_events(), "flows": admin_market_flows()})
            elif path == "/internal/admin/login-history":
                user = identity(internal_user_id(self))
                if not user or user["role"] != "admin":
                    self.send_json(403, {"error": "admin_required"})
                else:
                    target = parse_qs(parsed.query).get("user", [""])[0].strip() or None
                    with connect_db(timeout=5) as connection:
                        events = admin_logins.history(connection, target)
                    audit_admin_access(user["userId"], "login_history.read", {"target": target, "result_count": len(events)})
                    self.send_json(200, {"events": events, "retentionDays": admin_logins.RETENTION_SECONDS // 86400})
            elif path == "/internal/admin/audit":
                user = identity(internal_user_id(self))
                if not user or user["role"] != "admin":
                    self.send_json(403, {"error": "admin_required"})
                else:
                    entries = admin_audit()
                    audit_admin_access(user["userId"], "admin_audit.read", {"result_count": len(entries)})
                    self.send_json(200, {"entries": entries})
            elif path == "/internal/admin/funding-cashflow":
                user = identity(internal_user_id(self))
                if not user or user["role"] != "admin":
                    self.send_json(403, {"error": "admin_required"})
                else:
                    query = parse_qs(parsed.query)
                    bank_id = query.get("bank_id", [""])[0].strip().upper()
                    currency = query.get("currency", [""])[0].strip().upper() or None
                    if not bank_id or len(bank_id) > 100 or (currency and len(currency) > 12):
                        raise ValueError("invalid_funding_cashflow_filter")
                    report = admin_funding_cashflow(bank_id, currency)
                    audit_admin_access(user["userId"], "funding_cashflow.read", {
                        "bank_id": bank_id, "currency": currency, "result_count": len(report["cashflows"]),
                    })
                    self.send_json(200, report)
            elif path == "/internal/admin/bond-risk":
                user = identity(internal_user_id(self))
                if not user or user["role"] != "admin":
                    self.send_json(403, {"error": "admin_required"})
                else:
                    from managers.bond_portfolio_risk import portfolio_risk
                    holder = parse_qs(parsed.query).get("holder", [""])[0].strip()
                    if not holder or len(holder) > 128:
                        raise ValueError("invalid_bond_risk_filter")
                    with connect_readonly() as plain:
                        report = portfolio_risk(LegacyNames(plain), holder, now=time.time())
                    audit_admin_access(user["userId"], "bond_risk.read", {"holder": holder, "positions": report["positionCount"]})
                    self.send_json(200, report)
            elif path == "/internal/admin/deposit-insurance-fund":
                user = identity(internal_user_id(self))
                if not user or user["role"] != "admin":
                    self.send_json(403, {"error": "admin_required"})
                else:
                    from managers import deposit_insurance_fund as insurance_fund
                    with connect_readonly() as plain:
                        connection = LegacyNames(plain)
                        report = {"fund": insurance_fund.fund_overview(connection), "problems": insurance_fund.reconcile(connection),
                                  "policies": [dict(row) for row in connection.execute(
                                      "SELECT c.nationality,COALESCE(p.auto_record,0) auto_record,COALESCE(b.enabled,0) backstop_enabled,COALESCE(b.limit_minor_units,0) backstop_limit_minor_units,"
                                      "COALESCE((SELECT SUM(amount_minor_units) FROM deposit_insurance_backstops x WHERE x.nationality=c.nationality),0) backstop_used_minor_units,"
                                      "c.currency_code FROM country_currencies c LEFT JOIN deposit_insurance_fund_policy p ON p.nationality=c.nationality "
                                      "LEFT JOIN deposit_insurance_backstop_policy b ON b.nationality=c.nationality ORDER BY c.nationality").fetchall()],
                                  "events": [dict(row) for row in connection.execute(
                                      "SELECT event_id,event_key,kind,issuer,currency_code,amount_minor_units,reference,created_epoch "
                                      "FROM deposit_insurance_fund_events ORDER BY event_id DESC LIMIT 50").fetchall()]}
                    audit_admin_access(user["userId"], "deposit_insurance_fund.read", {"events": len(report["events"]), "problems": len(report["problems"])})
                    self.send_json(200, report)
            elif path == "/internal/admin/deposit-insurance":
                user = identity(internal_user_id(self))
                if not user or user["role"] != "admin":
                    self.send_json(403, {"error": "admin_required"})
                else:
                    import re as _re
                    from functions.banks import bank_issuer
                    from managers.deposit_insurance_fund import preview as deposit_insurance_preview
                    query = parse_qs(parsed.query)
                    bank_id = query.get("bank_id", [""])[0].strip().upper()

                    def whole(name, default, high):
                        text = query.get(name, [default])[0]
                        if not _re.fullmatch(r"\d{1,16}", text) or int(text) > high:
                            raise ValueError(f"invalid_deposit_insurance_{name}")
                        return int(text)
                    if not bank_id or len(bank_id) > 100:
                        raise ValueError("invalid_deposit_insurance_bank")
                    premium, proceeds, general = whole("premium_bps", "0", 10000), whole("proceeds", "0", 9007199254740991), whole("general_claims", "0", 9007199254740991)
                    with connect_readonly() as plain:
                        connection = LegacyNames(plain)
                        report = deposit_insurance_preview(connection, bank_issuer(connection, bank_id), premium_bps=premium,
                                                           proceeds_minor_units=proceeds, general_claims_minor_units=general)
                    audit_admin_access(user["userId"], "deposit_insurance.preview", {
                        "bank_id": bank_id, "premium_bps": premium, "proceeds": proceeds, "general_claims": general})
                    self.send_json(200, report)
            elif path == "/internal/admin/funding":
                user = identity(internal_user_id(self))
                if not user or user["role"] != "admin":
                    self.send_json(403, {"error": "admin_required"})
                else:
                    bank_id = parse_qs(parsed.query).get("bank_id", [""])[0].strip().upper()
                    if not bank_id or len(bank_id) > 100:
                        raise ValueError("invalid_funding_filter")
                    report = admin_funding_overview(bank_id)
                    audit_admin_access(user["userId"], "funding.read", {
                        "bank_id": bank_id, "draws": len(report["draws"]), "overdue": report["overdue_count"]})
                    self.send_json(200, report)
            elif path == "/internal/admin/prepayment-mode":
                user = identity(internal_user_id(self))
                if not user or user["role"] != "admin":
                    self.send_json(403, {"error": "admin_required"})
                else:
                    with connect_readonly() as plain:
                        rows = [dict(row) for row in LegacyNames(plain).execute(
                            "SELECT product_code,mode,updated_by,updated_epoch FROM product_prepayment_mode ORDER BY product_code").fetchall()]
                    audit_admin_access(user["userId"], "prepayment_mode.read", {"result_count": len(rows)})
                    self.send_json(200, {"modes": rows})
            elif path == "/internal/admin/product-rate-schedule":
                user = identity(internal_user_id(self))
                if not user or user["role"] != "admin":
                    self.send_json(403, {"error": "admin_required"})
                else:
                    with connect_readonly() as plain:
                        rows = [dict(row) for row in LegacyNames(plain).execute(
                            "SELECT product_type,product_code,schedule_json,enabled,updated_by,updated_epoch FROM product_rate_schedules "
                            "ORDER BY product_type,product_code").fetchall()]
                    audit_admin_access(user["userId"], "product_rate_schedule.read", {"result_count": len(rows)})
                    self.send_json(200, {"schedules": rows})
            elif path == "/internal/admin/rate-rules":
                user = identity(internal_user_id(self))
                if not user or user["role"] != "admin":
                    self.send_json(403, {"error": "admin_required"})
                else:
                    from functions.jurisdiction_rules import list_rules
                    country = parse_qs(parsed.query).get("nationality", [""])[0].strip()
                    if len(country) > 100:
                        raise ValueError("invalid_rate_rules_filter")
                    with connect_readonly() as plain:
                        rules = list_rules(LegacyNames(plain), country or None)
                        countries = [dict(row) for row in LegacyNames(plain).execute(
                            "SELECT nationality, legal_max_rate FROM country_currencies ORDER BY nationality").fetchall()]
                    audit_admin_access(user["userId"], "rate_rules.read", {"nationality": country, "result_count": len(rules)})
                    self.send_json(200, {"rules": rules, "countries": countries})
            elif path == "/internal/admin/alm":
                user = identity(internal_user_id(self))
                if not user or user["role"] != "admin":
                    self.send_json(403, {"error": "admin_required"})
                else:
                    bank_id = parse_qs(parsed.query).get("bank_id", [""])[0].strip().upper()
                    if not bank_id or len(bank_id) > 100:
                        raise ValueError("invalid_alm_filter")
                    report = admin_alm_report(bank_id)
                    audit_admin_access(user["userId"], "alm.read", {
                        "bank_id": bank_id, "lcr_status": report["lcr"]["status"], "nsfr_status": report["nsfr"]["status"]})
                    self.send_json(200, report)
            elif path == "/internal/admin/bank-journal":
                user = identity(internal_user_id(self))
                if not user or user["role"] != "admin":
                    self.send_json(403, {"error": "admin_required"})
                else:
                    query = parse_qs(parsed.query)
                    issuer = query.get("issuer", [""])[0].strip()
                    currency = query.get("currency", [None])[0]
                    currency = currency.strip().upper() if currency else None
                    raw_since = query.get("since", [None])[0]
                    if raw_since:
                        from managers.bank_journal import BankJournal
                        since = validate_epoch(raw_since, "invalid_since_epoch")
                    else:
                        since = None
                    if not issuer or len(issuer) > 100 or (currency and len(currency) > 12):
                        raise ValueError("invalid_bank_journal_filter")
                    report = admin_bank_journal_report(issuer, currency, since)
                    audit_admin_access(user["userId"], "bank_journal.read", {
                        "issuer": issuer, "currency": currency, "since": since,
                        "trial_balance_accounts": len(report.get("trialBalance", [])),
                        "insurance_claims": len(report.get("depositInsuranceClaims", [])),
                    })
                    self.send_json(200, report)
            elif path == "/internal/admin/dr/movements":
                user = identity(internal_user_id(self))
                if not user or user["role"] != "admin":
                    self.send_json(403, {"error": "admin_required"})
                else:
                    raw_limit = parse_qs(parsed.query).get("limit", ["100"])[0]
                    try:
                        limit = int(raw_limit)
                    except (TypeError, ValueError):
                        raise ValueError("invalid_dr_movement_limit") from None
                    movements = admin_dr_movements(limit)
                    audit_admin_access(user["userId"], "dr_movements.read", {
                        "limit": max(1, min(limit, 200)),
                        "result_count": len(movements.get("movements", [])),
                    })
                    self.send_json(200, movements)
            elif path == "/internal/admin/dr/voting-meetings":
                user = identity(internal_user_id(self))
                if not user or user["role"] != "admin":
                    self.send_json(403, {"error": "admin_required"})
                else:
                    raw_limit = parse_qs(parsed.query).get("limit", ["100"])[0]
                    try:
                        limit = max(1, min(int(raw_limit), 100))
                    except (TypeError, ValueError):
                        raise ValueError("invalid_dr_voting_meeting_limit") from None
                    from managers.depositary_receipt_manager import DepositaryReceiptManager
                    meetings = DepositaryReceiptManager(domain().bot.db).list_voting_meetings(limit)
                    audit_admin_access(user["userId"], "dr_voting_meetings.list", {
                        "limit": limit, "result_count": len(meetings),
                    })
                    self.send_json(200, {"meetings": meetings})
            elif path.startswith("/internal/admin/dr/voting-meetings/"):
                user = identity(internal_user_id(self))
                if not user or user["role"] != "admin":
                    self.send_json(403, {"error": "admin_required"})
                else:
                    raw_id = path.rsplit("/", 1)[-1]
                    if not raw_id.isdigit() or int(raw_id) <= 0:
                        raise ValueError("invalid_dr_voting_meeting_id")
                    from managers.depositary_receipt_manager import DepositaryReceiptManager
                    meeting = DepositaryReceiptManager(domain().bot.db).get_voting_record_snapshot(int(raw_id))
                    if meeting is None:
                        self.send_json(404, {"error": "dr_voting_meeting_not_found"})
                    else:
                        audit_admin_access(user["userId"], "dr_voting_snapshot.read", {
                            "meeting_id": int(raw_id), "voter_count": len(meeting["voters"]),
                        })
                        self.send_json(200, {"meeting": meeting})
            elif path == "/internal/admin/dr/voting-results":
                user = identity(internal_user_id(self))
                if not user or user["role"] != "admin":
                    self.send_json(403, {"error": "admin_required"})
                else:
                    query = parse_qs(parsed.query)
                    try:
                        meeting_id = int(query.get("meetingId", [""])[0])
                        raw_item = query.get("agendaItemId", [""])[0]
                        item_id = int(raw_item) if raw_item else None
                    except (TypeError, ValueError):
                        raise ValueError("invalid_dr_voting_results_filter") from None
                    from managers.depositary_receipt_manager import DepositaryReceiptManager
                    manager = DepositaryReceiptManager(domain().bot.db)
                    results = manager.get_voting_results(meeting_id, item_id)
                    audit_admin_access(user["userId"], "dr_voting_results.read", {
                        "meeting_id": meeting_id, "agenda_item_id": item_id,
                        "agenda_count": len(results),
                    })
                    self.send_json(200, {"results": results})
            elif path == "/internal/admin/dr/custody-events":
                user = identity(internal_user_id(self))
                if not user or user["role"] != "admin":
                    self.send_json(403, {"error": "admin_required"})
                else:
                    raw_limit = parse_qs(parsed.query).get("limit", ["100"])[0]
                    try:
                        limit = int(raw_limit)
                    except (TypeError, ValueError):
                        raise ValueError("invalid_dr_custody_event_limit") from None
                    events = admin_dr_custody_events(limit)
                    audit_admin_access(user["userId"], "dr_custody_events.read", {
                        "limit": max(1, min(limit, 500)),
                        "result_count": len(events.get("events", [])),
                    })
                    self.send_json(200, events)
            elif path == "/internal/admin/dr/custody-instructions":
                user = identity(internal_user_id(self))
                if not user or user["role"] != "admin":
                    self.send_json(403, {"error": "admin_required"})
                else:
                    from managers.depositary_receipt_manager import DepositaryReceiptManager
                    instructions = DepositaryReceiptManager(domain().bot.db).list_custody_instructions(limit=200)
                    audit_admin_access(user["userId"], "dr_custody_instructions.read", {
                        "result_count": len(instructions),
                    })
                    self.send_json(200, {"instructions": instructions})
            elif path == "/internal/admin/dr/custody-reconciliation":
                user = identity(internal_user_id(self))
                if not user or user["role"] != "admin":
                    self.send_json(403, {"error": "admin_required"})
                else:
                    from managers.depositary_receipt_manager import DepositaryReceiptManager
                    report = DepositaryReceiptManager(domain().bot.db).reconcile_custody_ledger()
                    audit_admin_access(user["userId"], "dr_custody_reconciliation.read", {
                        "program_count": report["programCount"],
                        "discrepancy_count": report["discrepancyCount"],
                    })
                    self.send_json(200, report)
            elif path == "/internal/admin/dr/dividend-tax":
                user = identity(internal_user_id(self))
                if not user or user["role"] != "admin":
                    self.send_json(403, {"error": "admin_required"})
                else:
                    from managers.dr_dividend_tax_manager import DrDividendTaxManager
                    with domain().bot.db.atomic() as connection:
                        report = DrDividendTaxManager.reconciliation(connection)
                        report["rules"] = DrDividendTaxManager.list_rules(connection)
                    audit_admin_access(user["userId"], "dr_dividend_tax.read", {
                        "rule_count": len(report["rules"]),
                        "payment_count": len(report["payments"]),
                    })
                    self.send_json(200, report)
            elif path == "/internal/admin/dr/monitor":
                user = identity(internal_user_id(self))
                if not user or user["role"] != "admin":
                    self.send_json(403, {"error": "admin_required"})
                else:
                    query = parse_qs(parsed.query)
                    raw_limit = query.get("limit", ["100"])[0]
                    try:
                        limit = int(raw_limit)
                    except (TypeError, ValueError):
                        raise ValueError("invalid_dr_monitor_limit") from None
                    dr_code = query.get("drCode", [None])[0]
                    self.send_json(200, admin_dr_deviation_history(limit, dr_code))
            elif path == "/internal/admin/compliance":
                user = identity(internal_user_id(self))
                if not user or user["role"] != "admin":
                    self.send_json(403, {"error": "admin_required"})
                else:
                    nationality = parse_qs(parsed.query).get("nationality", [None])[0]
                    report = admin_compliance_overview(nationality)
                    audit_admin_access(user["userId"], "compliance.read", {
                        "nationality": nationality,
                        "kyc_profiles": len(report.get("kycProfiles", [])),
                        "aml_alerts": len(report.get("amlAlerts", [])),
                        "ecl_assessments": len(report.get("eclAssessments", [])),
                    })
                    self.send_json(200, report)
            elif path == "/internal/admin/commands":
                user = identity(internal_user_id(self))
                if not user or user["role"] != "admin":
                    self.send_json(403, {"error": "admin_required"})
                else:
                    self.send_json(200, admin_command_catalog())
            elif path.startswith("/internal/admin/") and path.split("/")[3] in {
                    "products", "countries", "exchanges", "help", "bot-jobs", "user", "companies", "warnings", "feedback",
                    "court", "naturalization", "banks", "organizations"}:
                user = identity(internal_user_id(self))
                if not user or user["role"] != "admin":
                    self.send_json(403, {"error": "admin_required"})
                    return
                parts = [unquote(part) for part in path.split("/")[3:]]
                query = parse_qs(parsed.query)
                if parts == ["products", "catalog"]:
                    self.send_json(200, product_catalog())
                elif parts == ["products"]:
                    self.send_json(200, {"products": product_list(query.get("group", ["market"])[0])})
                elif len(parts) == 2 and parts[0] == "products":
                    self.send_json(200, product_detail(parts[1]))
                elif parts == ["countries"]:
                    self.send_json(200, {"countries": admin_countries()})
                elif parts == ["exchanges"]:
                    self.send_json(200, admin_exchanges())
                elif parts == ["help"]:
                    self.send_json(200, {"pages": admin_help_pages()})
                elif parts == ["bot-jobs"]:
                    self.send_json(200, {"jobs": bot_jobs()})
                elif len(parts) == 2 and parts[0] == "user":
                    detail = admin_user_detail(parts[1])
                    audit_admin_access(user["userId"], "admin_user.read", {
                        "subject_user_id": parts[1], "found": detail is not None,
                    })
                    self.send_json(200, detail)
                elif parts == ["companies"]:
                    self.send_json(200, admin_companies())
                elif parts == ["organizations"]:
                    from web_api.organizations import directory, organization_options
                    if query.get("options", ["0"])[0] == "1":
                        with connect_db(timeout=5) as connection:
                            result = organization_options(connection)
                        self.send_json(200, result)
                        return
                    with connect_db(timeout=5) as connection:
                        result = directory(connection, organization_code=query.get("organization", [None])[0])
                    for change in result.get("sizeChanges", []):
                        audit_admin_access(user["userId"], "organization.size_auto_change", change)
                    self.send_json(200, result)
                elif len(parts) == 2 and parts[0] == "organizations":
                    from web_api.organizations import ownership_graph
                    query = parse_qs(parsed.query)
                    min_percent = 0 if query.get("includeMinor", ["0"])[0] == "1" else 1
                    cache_key = ("organization_graph", parts[1], min_percent)
                    result = _organization_graph_cache.get(cache_key, lambda: _load_organization_graph(parts[1], min_percent))
                    self.send_json(200, result)
                elif parts == ["companies", "identity"]:
                    self.send_json(200, admin_identity(user["userId"]))
                elif len(parts) == 3 and parts[0] == "companies" and parts[2] == "financial":
                    self.send_json(200, admin_company_financial(parts[1], query.get("period", [None])[0]))
                elif len(parts) == 3 and parts[0] == "companies" and parts[2] == "share-actions":
                    self.send_json(200, admin_company_share_history(parts[1]))
                elif len(parts) == 3 and parts[0] == "companies" and parts[2] == "journal":
                    self.send_json(200, admin_company_journal(parts[1], query.get("period", [None])[0]))
                elif parts == ["warnings"]:
                    self.send_json(200, admin_warnings())
                elif parts == ["feedback"]:
                    self.send_json(200, admin_feedback(query.get("status", [None])[0]))
                elif parts == ["court", "policies"]:
                    self.send_json(200, admin_court_policies())
                elif parts == ["court"]:
                    with governance_db() as connection:
                        self.send_json(200, governance.admin_filings(connection, query.get("status", [None])[0]))
                elif parts == ["naturalization"]:
                    self.send_json(200, admin_naturalization())
                elif parts == ["banks"]:
                    self.send_json(200, admin_banks())
                elif len(parts) == 2 and parts[0] == "banks":
                    self.send_json(200, admin_bank_detail(parts[1]))
                elif len(parts) == 2 and parts[0] == "companies":
                    self.send_json(200, admin_company_detail(parts[1]))
                else:
                    self.send_json(404, {"error": "not_found"})
            elif path == "/internal/admin/db/tables" or path.startswith("/internal/admin/db/tables/"):
                user = identity(internal_user_id(self))
                if not user or user["role"] != "admin":
                    self.send_json(403, {"error": "admin_required"})
                elif path == "/internal/admin/db/tables":
                    self.send_json(200, {"tables": db_tables()})
                else:
                    query = parse_qs(parsed.query)
                    offset = query.get("offset", ["0"])[0]
                    if not offset.isdecimal():
                        raise ValueError("invalid_offset")
                    table = unquote(path.removeprefix("/internal/admin/db/tables/"))
                    audit_admin_access(user["userId"], "db.read", {"table": table, "search": query.get("search", [""])[0][:100], "offset": int(offset)})
                    self.send_json(200, db_rows(table, query.get("search", [""])[0], int(offset)))
            elif path.startswith("/internal/market/drawings/"):
                user = identity(internal_user_id(self))
                if not user:
                    self.send_json(403, {"error": "active_user_required"})
                else:
                    code = unquote(path.removeprefix("/internal/market/drawings/"))
                    self.send_json(200, {"drawings": get_drawings(user["userId"], code)})
            elif path == "/internal/market/orders":
                user = identity(internal_user_id(self))
                if not user:
                    self.send_json(403, {"error": "active_user_required"})
                else:
                    manager = domain().order_book
                    trader = trading_user_id(user["userId"])
                    orders = _read_cache.get(
                        ("orders", trader),
                        lambda: [dict(row) for row in manager.get_user_orders(trader, limit=50)],
                    )
                    self.send_json(200, {"orders": orders})
            elif path.startswith("/internal/market/quote/"):
                result = instrument_quote(unquote(path.removeprefix("/internal/market/quote/")))
                if result is None:
                    self.send_json(404, {"error": "instrument_not_found"})
                else:
                    self.send_json(200, result)
            elif path.startswith("/internal/market/book/"):
                code = unquote(path.removeprefix("/internal/market/book/"))
                result = book(code)
                if result is None:
                    self.send_json(404, {"error": "instrument_not_found"})
                else:
                    self.send_json(200, result)
            elif path.startswith("/internal/market/chart/"):
                code = unquote(path.removeprefix("/internal/market/chart/"))
                query = parse_qs(parsed.query)
                range_key = query.get("range", ["1d"])[0]
                raw_interval = query.get("interval", [""])[0]
                if raw_interval and not raw_interval.isdecimal():
                    raise ValueError("unsupported_candle_interval")
                pick = lambda key: [item for item in query.get(key, [""])[0].split(",") if item][:24]
                result = chart(code, range_key, int(raw_interval) if raw_interval else None, pick("upper"), pick("lower"),
                               query.get("catalog", [""])[0] == "1")
                if result is None:
                    self.send_json(404, {"error": "instrument_not_found"})
                else:
                    self.send_json(200, result)
            else:
                self.send_json(404, {"error": "not_found"})
        except ConsentRequired:
            self.send_json(403, {"error": "consent_required"})
        except ValueError as exc:
            self.send_json(400, {"error": str(exc)})
        except (sqlite3.Error, RuntimeError) as exc:
            # Keep the real cause in the console and the response, so a broken query is not mistaken for a down DB.
            self.send_db_failure("GET", 503, "database_unavailable", "데이터베이스를 읽지 못했습니다.")

    def do_POST(self):
        _DELEGATION.by = unquote(self.headers.get("x-inazina-delegated-by", ""))
        if urlsplit(self.path).path == "/internal/shop/game":
            secret = os.environ.get("INAZINA_SHOP_GAME_TOKEN", "")
            if len(secret) < 32 or not hmac.compare_digest(self.headers.get("x-shop-token", ""), secret):
                self.send_json(403, {"error": "game_authentication_required"})
                return
            from web_api import shop_game
            try:
                payload = request_json(self, 32768)
                with connect_db(timeout=10) as connection:
                    result = shop_game.handle(connection, payload)
                self.send_json(200, result)
            except (ValueError, TypeError, KeyError, AttributeError) as exc:
                self.send_json(400, {"error": str(exc)})
            except Exception:
                logging.exception("Game shop operation failed")
                self.send_json(500, {"error": "게임 상점 요청 처리 오류"})
            return
        if not INTERNAL_TOKEN or not hmac.compare_digest(
            self.headers.get("x-inazina-internal-token", ""), INTERNAL_TOKEN
        ):
            self.send_json(401, {"error": "internal_authentication_required"})
            return
        try:
            # Whole documents (terms, privacy policy) are larger than other requests.
            limit = 262_144 if urlsplit(self.path).path.startswith("/internal/admin/documents/") else 32_768
            payload = request_json(self, limit)
            if not isinstance(payload, dict):
                raise ValueError("invalid_payload")
            path = urlsplit(self.path).path
            _REQUEST.path = path
            verified_id = internal_user_id(self)
            if not admin_approval_gate(self, verified_id, path, payload):
                return
            if path == "/internal/auth/login":
                user_id = str(payload.get("loginId", payload.get("userId", ""))).strip()
                if not user_id or len(user_id) > 80:
                    self.send_json(401, {"error": "invalid_credentials"})
                    return
                user, account_exists = authenticate_login_identifier(user_id, payload.get("password"))
                record_admin_login(user_id, bool(user), payload.get("meta"),
                                   None if user else "account_not_found" if not account_exists else "invalid_credentials")
                if not user and not account_exists and isinstance(payload.get("password"), str):
                    # A missing id answers exactly like a wrong password, in the same time (the same lookups and one
                    # hash), so the login does not reveal whether an id exists. The admin login log above still
                    # records the real reason.
                    authenticate_password("", payload["password"])
                if not user:
                    self.send_json(401, {"error": "invalid_credentials"})
                else:
                    self.send_json(200, {"user": user})
                return
            if path == "/internal/auth/register":
                user = save_password(
                    verified_id, payload.get("password"), create=True,
                    nickname=payload.get("nickname", ""), country_id=payload.get("countryId", ""),
                )
                self.send_json(201, {"user": user})
                return
            if path == "/internal/me/shop":
                user = identity(verified_id)
                if not user or user["role"] not in ("admin", "user") or _DELEGATION.by:
                    self.send_json(403, {"error": "active_user_required"})
                    return
                from web_api import shop
                with connect_db(timeout=10) as connection:
                    result = shop.run(connection, user, payload)
                self.send_json(200, result)
                return
            if path.startswith(("/internal/me/notifications/", "/internal/me/payouts/")):
                user = identity(verified_id)
                if not user:
                    self.send_json(403, {"error": "active_user_required"})
                    return
                action = path.rsplit("/", 1)[1]
                if path.startswith("/internal/me/notifications/"):
                    self.send_json(200, change_notifications(user["userId"], action, payload.get("id")))
                else:
                    self.send_json(200, choose_payout(user["userId"], action, payload.get("payoutId")))
                return
            if path == "/internal/me/announcements/seen":
                user = identity(verified_id)
                if not user or user["role"] not in ("user", "admin") or _DELEGATION.by:
                    self.send_json(403, {"error": "active_user_required"})
                    return
                ids = payload.get("ids")
                if set(payload) != {"ids"} or not isinstance(ids, list) or len(ids) > 20 or not all(isinstance(item, int) and not isinstance(item, bool) for item in ids):
                    raise ValueError("invalid_announcements_payload")
                from web_api import announcements
                with connect_db(timeout=5) as connection:
                    announcements.mark_seen(connection, user["userId"], ids)
                self.send_json(200, {"success": True})
                return
            if path == "/internal/me/consent":
                user = identity(verified_id)
                if not user or user["role"] != "user" or _DELEGATION.by:
                    self.send_json(403, {"error": "active_user_required"})
                    return
                if set(payload) != {"campaignId"} or isinstance(payload["campaignId"], bool) or not isinstance(payload["campaignId"], int):
                    raise ValueError("invalid_consent_payload")
                from managers.document_consent import DocumentConsent
                with connect_db(timeout=5) as connection:
                    outcome = DocumentConsent.consent(connection, payload["campaignId"], user["userId"])
                if outcome == "unknown":
                    raise ValueError("동의를 요청받지 않았거나 이미 종료된 개정안입니다.")
                self.send_json(200, {"success": True, "outcome": outcome})
                return
            if path == "/internal/me/withdraw":
                # Self-service withdrawal: everything passes to the nationality's treasury (managers/withdrawal_manager.py).
                user = identity(verified_id)
                if not user or user["role"] != "user" or _DELEGATION.by:
                    self.send_json(403, {"error": "active_user_required"})
                    return
                if payload != {"confirm": True}:
                    raise ValueError("탈퇴 확인이 필요합니다.")
                from managers.withdrawal_manager import WithdrawalManager
                result = WithdrawalManager(domain().bot).withdraw(user["userId"])
                audit_admin_access(user["userId"], "member.withdraw", {"treasuryId": result["treasuryId"], "tombstoneId": result["tombstoneId"]})
                self.send_json(200, {"success": True})
                return
            if path == "/internal/me/tax-residency":
                user = identity(verified_id)
                if not user or user["role"] != "user":
                    self.send_json(403, {"error": "active_user_required"})
                    return
                if set(payload) != {"residency"}:
                    raise ValueError("invalid_tax_residency_payload")
                result = set_user_tax_residency(user["userId"], payload["residency"])
                self.send_json(200, result)
                return
            if path == "/internal/auth/password/reset":
                user = save_password(verified_id, payload.get("password"))
                self.send_json(200, {"user": user})
                return
            if path.startswith("/internal/oidc/store/"):
                self.send_json(200, oidc_store_call(path.removeprefix("/internal/oidc/store/"), payload))
                return
            if path == "/internal/auth/logout":
                with connect_db(timeout=2) as connection:
                    ensure_auth_table(connection)
                    connection.execute("UPDATE web_auth_credentials SET auth_version=auth_version+1 WHERE user_id=?", (verified_id,))
                self.send_json(200, {"success": True})
                return

            if path == "/internal/site/feedback":
                # Public: the official site's Contact/Report forms (no login).
                self.send_json(201, {"feedback": submit_feedback(payload)})
                return
            if path == "/internal/admin/companies/login":
                user = identity(verified_id)
                if not user or user["role"] != "admin":
                    self.send_json(403, {"error": "admin_required"})
                    return
                self.send_json(201, {"account": create_company_login(user["userId"], payload.get("companyId"), payload.get("password"))})
                return
            if path == "/internal/admin/users/country-account":
                user = identity(verified_id)
                if not user or user["role"] != "admin":
                    self.send_json(403, {"error": "admin_required"})
                    return
                account = create_country_account(
                    user["userId"], payload.get("countryId"), payload.get("password"),
                )
                self.send_json(201, {"account": account})
                return
            if path == "/internal/admin/dr/voting-meetings":
                user = identity(verified_id)
                if not user or user["role"] != "admin":
                    self.send_json(403, {"error": "admin_required"})
                    return
                if set(payload) != {"underlyingCode", "title"}:
                    raise ValueError("invalid_dr_voting_meeting_payload")
                from managers.depositary_receipt_manager import DepositaryReceiptManager
                success, result = DepositaryReceiptManager(domain().bot.db).create_voting_record_snapshot(
                    payload["underlyingCode"], payload["title"],
                )
                if success:
                    audit_admin_access(user["userId"], "dr_voting_snapshot.create", {
                        "meeting_id": result["meetingId"],
                        "underlying_code": result["underlyingCode"],
                        "snapshot_rows": result["snapshotRows"],
                    })
                self.send_json(201 if success else 400, {"success": success, "result": result})
                return
            if path == "/internal/admin/dr/dividend-tax/rules":
                user = identity(verified_id)
                if not user or user["role"] != "admin":
                    self.send_json(403, {"error": "admin_required"})
                    return
                from managers.dr_dividend_tax_manager import DrDividendTaxManager
                manager = DrDividendTaxManager
                with domain().bot.db.atomic() as connection:
                    rule_id = manager.create_rule(connection, user["userId"], payload, now=int(time.time()))
                audit_admin_access(user["userId"], "dr_dividend_tax_rule.create", {
                    "rule_id": rule_id,
                    "issuer_nationality": payload.get("issuer_nationality"),
                    "underlying_nationality": payload.get("underlying_nationality"),
                    "effective_from": payload.get("effective_from"),
                })
                self.send_json(201, {"success": True, "ruleId": rule_id})
                return
            if path in {
                "/internal/admin/dr/custody-instructions/settle",
                "/internal/admin/dr/custody-instructions/cancel",
                "/internal/admin/dr/custody-instructions/reject",
            }:
                user = identity(verified_id)
                if not user or user["role"] != "admin":
                    self.send_json(403, {"error": "admin_required"})
                    return
                expected_payload = {"referenceKey", "reasonCode"} if path.endswith("/reject") else {"referenceKey"}
                if set(payload) != expected_payload:
                    raise ValueError("invalid_dr_custody_instruction_payload")
                from managers.depositary_receipt_manager import DepositaryReceiptManager
                manager = DepositaryReceiptManager(domain().bot.db)
                if path.endswith("/settle"):
                    success, result = manager.settle_conversion(payload["referenceKey"])
                    action = "settle"
                elif path.endswith("/cancel"):
                    success, result = manager.cancel_conversion(
                        user["userId"], payload["referenceKey"], allow_admin=True,
                    )
                    action = "cancel"
                else:
                    success, result = manager.reject_conversion(
                        user["userId"], payload["referenceKey"], payload["reasonCode"],
                    )
                    action = "reject"
                if success:
                    audit_admin_access(user["userId"], f"dr_custody_instruction.{action}", {
                        "reference_key": payload["referenceKey"],
                        **({"reason_code": payload["reasonCode"]} if action == "reject" else {}),
                    })
                self.send_json(200 if success else 400, {"success": success, "result": result})
                return
            if path == "/internal/admin/dr/voting-agenda":
                user = identity(verified_id)
                if not user or user["role"] != "admin":
                    self.send_json(403, {"error": "admin_required"})
                    return
                if set(payload) != {"meetingId", "title", "choices"}:
                    raise ValueError("invalid_dr_voting_agenda_payload")
                from managers.depositary_receipt_manager import DepositaryReceiptManager
                success, result = DepositaryReceiptManager(domain().bot.db).add_voting_agenda_item(
                    payload["meetingId"], payload["title"], payload["choices"],
                )
                if success:
                    audit_admin_access(user["userId"], "dr_voting_agenda.create", {
                        "meeting_id": result["meetingId"],
                        "agenda_item_id": result["agendaItemId"],
                    })
                self.send_json(201 if success else 400, {"success": success, "result": result})
                return
            if path == "/internal/admin/dr/voting-window":
                user = identity(verified_id)
                if not user or user["role"] != "admin":
                    self.send_json(403, {"error": "admin_required"})
                    return
                if set(payload) != {"meetingId", "opensEpoch", "closesEpoch", "quorumPercent"}:
                    raise ValueError("invalid_dr_voting_window_payload")
                from managers.depositary_receipt_manager import DepositaryReceiptManager
                success, result = DepositaryReceiptManager(domain().bot.db).set_voting_window(
                    payload["meetingId"], payload["opensEpoch"], payload["closesEpoch"],
                    payload["quorumPercent"],
                )
                if success:
                    audit_admin_access(user["userId"], "dr_voting_window.configure", {
                        "meeting_id": result["meetingId"],
                        "opens_epoch": result["opensEpoch"],
                        "closes_epoch": result["closesEpoch"],
                        "quorum_percent": result["quorumPercent"],
                    })
                self.send_json(200 if success else 400, {"success": success, "result": result})
                return

            user = identity(verified_id)
            if not user:
                self.send_json(403, {"error": "active_user_required"})
                return
            if path == "/internal/dr/convert":
                allowed = {"drCode", "action", "quantity", "referenceKey"}
                if set(payload) != allowed:
                    raise ValueError("invalid_dr_conversion_payload")
                from managers.depositary_receipt_manager import DepositaryReceiptManager
                bot = domain().bot
                success, result = DepositaryReceiptManager(bot.db).request_conversion(
                    user["userId"], payload["drCode"], payload["action"],
                    payload["quantity"], payload["referenceKey"],
                )
                self.send_json(200 if success else 400,
                               {"success": success, "result": result})
                return
            if path == "/internal/dr/convert/cancel":
                if set(payload) != {"referenceKey"}:
                    raise ValueError("invalid_dr_conversion_cancel_payload")
                from managers.depositary_receipt_manager import DepositaryReceiptManager
                success, result = DepositaryReceiptManager(domain().bot.db).cancel_conversion(
                    user["userId"], payload["referenceKey"],
                )
                self.send_json(200 if success else 400, {"success": success, "result": result})
                return
            if path == "/internal/dr/voting-delegations":
                allowed = {"drCode", "proxyUserId", "quantity"}
                if set(payload) != allowed:
                    raise ValueError("invalid_dr_voting_delegation_payload")
                from managers.depositary_receipt_manager import DepositaryReceiptManager
                bot = domain().bot
                success, result = DepositaryReceiptManager(bot.db).delegate_votes(
                    user["userId"], payload["drCode"], payload["proxyUserId"],
                    payload["quantity"],
                )
                self.send_json(201 if success else 400,
                               {"success": success, "result": result})
                return
            if path == "/internal/dr/voting-delegations/revoke":
                if set(payload) != {"delegationId"}:
                    raise ValueError("invalid_dr_voting_delegation_payload")
                from managers.depositary_receipt_manager import DepositaryReceiptManager
                bot = domain().bot
                success, result = DepositaryReceiptManager(bot.db).revoke_vote_delegation(
                    user["userId"], payload["delegationId"],
                )
                self.send_json(200 if success else 400,
                               {"success": success, "result": result})
                return
            if path == "/internal/dr/votes":
                allowed = {"meetingId", "agendaItemId", "choice"}
                if set(payload) != allowed:
                    raise ValueError("invalid_dr_vote_payload")
                from managers.depositary_receipt_manager import DepositaryReceiptManager
                success, result = DepositaryReceiptManager(domain().bot.db).cast_vote(
                    user["userId"], payload["meetingId"], payload["agendaItemId"], payload["choice"],
                )
                self.send_json(201 if success else 400, {"success": success, "result": result})
                return
            if path == "/internal/admin/bank-journal/reconstruct-wallet":
                user = identity(verified_id)
                if not user or user['role'] != 'admin':
                    self.send_json(403, {'error': 'admin_required'})
                    return
                if set(payload) != {'accountNumber'} or not str(payload['accountNumber']).strip():
                    raise ValueError('invalid_wallet_reconstruction_payload')
                account = str(payload['accountNumber']).strip()
                if len(account) > 100:
                    raise ValueError('invalid_wallet_reconstruction_payload')
                from managers.accounting_journal import AccountingJournal
                with domain().db.atomic() as connection:
                    wallet_entry_id = AccountingJournal.reconstruct_closed_account_wallet(
                        connection, account, actor_id=user['userId'], now=int(time.time()))
                audit_admin_access(user['userId'], 'accounting.wallet.reconstruct',
                                   {'account_number': account, 'wallet_entry_id': wallet_entry_id})
                self.send_json(200, {'success': True, 'walletEntryId': wallet_entry_id})
                return
            if path == "/internal/admin/bank-journal/close":
                user = identity(verified_id)
                if not user or user["role"] != "admin":
                    self.send_json(403, {"error": "admin_required"})
                    return
                required = {"ledgerScope", "entityId", "currencyCode",
                            "periodStartEpoch", "periodEndEpoch"}
                if set(payload) != required:
                    raise ValueError("invalid_accounting_period_close_payload")
                from managers.accounting_journal import AccountingJournal
                from managers.bank_journal import BankJournal
                scope = str(payload["ledgerScope"])
                if scope not in {"customer", "company", "institution"}:
                    raise ValueError("invalid_accounting_ledger_scope")
                start = BankJournal.validate_epoch(payload["periodStartEpoch"])
                end = BankJournal.validate_epoch(payload["periodEndEpoch"])
                with domain().db.atomic() as connection:
                    entity_id = str(payload["entityId"]).strip()
                    if scope == "institution":
                        from functions.banks import bank_issuer
                        entity_id = bank_issuer(connection, entity_id)
                    closing_id = AccountingJournal.close_period(
                        connection, ledger_scope=scope,
                        entity_id=entity_id,
                        currency_code=str(payload["currencyCode"]).strip().upper(),
                        period_start_epoch=start, period_end_epoch=end,
                        actor_id=user["userId"], closed_epoch=int(time.time()),
                    )
                audit_admin_access(user["userId"], "accounting.period.close", {
                    "scope": scope, "entity_id": str(payload["entityId"])[:100],
                    "currency": str(payload["currencyCode"]).upper(),
                    "period_start": start, "period_end": end,
                    "closing_id": closing_id,
                })
                self.send_json(200, {"success": True, "closingId": closing_id})
                return
            if path == "/internal/admin/funding":
                if user["role"] != "admin":
                    self.send_json(403, {"error": "admin_required"})
                    return
                import re as _re
                from decimal import Decimal as _Decimal   # a plain `Decimal` is a local name of do_POST (imported in other branches)
                from functions.banks import bank_issuer
                from managers.funding_manager import FundingManager
                from managers.funding_maturity import process_due_funding

                def money(name):
                    value = payload.get(name)
                    if not isinstance(value, str) or not _re.fullmatch(r"\d{1,15}(\.\d{1,6})?", value):
                        raise ValueError(f"invalid_funding_{name}")
                    return _Decimal(value)

                def whole(name, low, high):
                    value = payload.get(name)
                    if type(value) is not int or not low <= value <= high:
                        raise ValueError(f"invalid_funding_{name}")
                    return value

                def code(name):
                    value = str(payload.get(name) or "").strip()
                    if not _re.fullmatch(r"[A-Za-z0-9_]{2,20}", value):
                        raise ValueError(f"invalid_funding_{name}")
                    return value

                action = str(payload.get("action") or "")
                shapes = {"set_limit": {"action", "bankId", "sourceType", "currency", "limit"},
                          "draw": {"action", "bankId", "sourceType", "currency", "amount", "rateBps", "maturityDays", "referenceKey",
                                   "counterparty", "collateral", "haircutBps"},
                          "repay": {"action", "bankId", "fundingId"}, "process_due": {"action", "bankId"}}
                if action not in shapes or set(payload) != shapes[action]:
                    raise ValueError("invalid_funding_payload")
                now = int(time.time())
                actor = user["userId"]
                with domain().db.atomic() as connection:
                    issuer = bank_issuer(connection, str(payload["bankId"]))
                    if action == "set_limit":
                        source, currency = code("sourceType"), code("currency").upper()
                        FundingManager.set_limit(connection, issuer, source, currency, money("limit"), actor=actor, now=now)
                        result = {"sourceType": source, "currency": currency, "limit": str(payload["limit"])}
                        audit_name, audit_payload = "funding.limit_set", {"bank_id": payload["bankId"], **result}
                    elif action == "draw":
                        source, currency = code("sourceType"), code("currency").upper()
                        reference = str(payload.get("referenceKey") or "")
                        if not _re.fullmatch(r"[A-Za-z0-9:_.-]{8,120}", reference):
                            raise ValueError("invalid_funding_referenceKey")
                        counterparty = str(payload.get("counterparty") or "").strip()
                        if len(counterparty) > 100:
                            raise ValueError("invalid_funding_counterparty")
                        funding_id = FundingManager.draw(
                            connection, issuer, source, currency, money("amount"), reference_key=reference,
                            rate_bps=whole("rateBps", 0, 100000), maturity_days=whole("maturityDays", 1, 36500), now=now,
                            counterparty=counterparty, collateral=money("collateral"), haircut_bps=whole("haircutBps", 0, 10000))
                        result = {"fundingId": funding_id}
                        audit_name = "funding.draw"
                        audit_payload = {"bank_id": payload["bankId"], "funding_id": funding_id, "source": source, "currency": currency,
                                         "amount": payload["amount"], "rate_bps": payload["rateBps"], "maturity_days": payload["maturityDays"],
                                         "reference_key": reference}
                    elif action == "repay":
                        funding_id = whole("fundingId", 1, 9007199254740991)
                        owner = connection.execute("SELECT issuer FROM institution_funding WHERE funding_id=?", (funding_id,)).fetchone()
                        if not owner or owner["issuer"] != issuer:
                            raise ValueError("funding_not_found")
                        result = FundingManager.repay(connection, funding_id, now=now)
                        audit_name, audit_payload = "funding.repay", {"bank_id": payload["bankId"], "funding_id": funding_id,
                                                                       "principal": str(result["principal"]), "interest": str(result["interest"])}
                    else:
                        result = process_due_funding(connection, now=now, issuer=issuer)
                        audit_name = "funding.process_due"
                        audit_payload = {"bank_id": payload["bankId"], "repaid": len(result["repaid"]), "failed": len(result["failed"])}
                audit_admin_access(actor, audit_name, audit_payload)
                self.send_json(200, {"success": True, "result": result})
                return
            if path == "/internal/admin/recovery-waterfall":
                if user["role"] != "admin":
                    self.send_json(403, {"error": "admin_required"})
                    return
                from managers.recovery_waterfall_posting import post_waterfall
                claims = payload.get("claims")
                if (set(payload) != {"action", "userId", "proceedsMinorUnits", "claims", "eventKey"} or payload["action"] != "post"
                        or not isinstance(payload["userId"], str) or not 1 <= len(payload["userId"]) <= 128
                        or not isinstance(payload["eventKey"], str) or not isinstance(claims, list) or not 1 <= len(claims) <= 50
                        or any(not isinstance(item, dict) or set(item) != {"loanId", "rank"} for item in claims)):
                    raise ValueError("invalid_recovery_waterfall_payload")
                now = int(time.time())
                with domain().db.atomic() as connection:
                    result = post_waterfall(
                        connection, user_id=payload["userId"], proceeds_minor_units=payload["proceedsMinorUnits"],
                        claims=[(item["loanId"], item["rank"]) for item in claims], event_key=payload["eventKey"],
                        actor_id=user["userId"], now=now)
                audit_admin_access(user["userId"], "recovery_waterfall.post", {
                    "user_id": payload["userId"], "event_key": payload["eventKey"], "proceeds_minor_units": payload["proceedsMinorUnits"],
                    "allocations": result["allocations"], "duplicate": result["duplicate"]})
                self.send_json(200, {"success": True, "result": result})
                return
            if path == "/internal/admin/guarantor":
                if user["role"] != "admin":
                    self.send_json(403, {"error": "admin_required"})
                    return
                from managers import guarantor_recovery
                action = payload.get("action")
                shapes = {"register": {"action", "loanId", "guarantorId", "maxMinorUnits"}, "claim": {"action", "loanId", "guarantorId", "amountMinorUnits", "eventKey"}}
                if action not in shapes or set(payload) != shapes[action] or not isinstance(payload["guarantorId"], str) or not 1 <= len(payload["guarantorId"]) <= 128 \
                        or (action == "claim" and not isinstance(payload["eventKey"], str)):
                    raise ValueError("invalid_guarantor_payload")
                now = int(time.time())
                with domain().db.atomic() as connection:
                    if action == "register":
                        result = {"guaranteeId": guarantor_recovery.register_guarantee(connection, loan_id=payload["loanId"], guarantor_id=payload["guarantorId"],
                                                                                          max_minor_units=payload["maxMinorUnits"], actor_id=user["userId"], now=now)}
                    else:
                        result = guarantor_recovery.claim_from_guarantor(connection, loan_id=payload["loanId"], guarantor_id=payload["guarantorId"],
                                                                         amount_minor_units=payload["amountMinorUnits"], event_key=payload["eventKey"], actor_id=user["userId"], now=now)
                audit_admin_access(user["userId"], f"guarantor.{action}", {k: v for k, v in payload.items() if k != "action"} | {"result": result})
                self.send_json(200, {"success": True, "result": result})
                return
            if path == "/internal/admin/prepayment-mode":
                if user["role"] != "admin":
                    self.send_json(403, {"error": "admin_required"})
                    return
                from managers.prepayment_mode import set_product_mode
                if (set(payload) != {"action", "productCode", "mode"} or payload["action"] != "set" or not isinstance(payload["productCode"], str)
                        or not 1 <= len(payload["productCode"]) <= 100 or not isinstance(payload["mode"], str)):
                    raise ValueError("invalid_prepayment_mode_payload")
                with domain().db.atomic() as connection:
                    set_product_mode(connection, payload["productCode"], payload["mode"], actor=user["userId"], now=int(time.time()))
                audit_admin_access(user["userId"], "prepayment_mode.set", {"product_code": payload["productCode"], "mode": payload["mode"]})
                self.send_json(200, {"success": True})
                return
            if path == "/internal/admin/product-rate-schedule":
                if user["role"] != "admin":
                    self.send_json(403, {"error": "admin_required"})
                    return
                from managers.rate_schedule_contracts import set_product_schedule
                if (set(payload) != {"action", "productType", "productCode", "schedule", "enabled"} or payload["action"] != "set"
                        or not isinstance(payload["productCode"], str) or not 1 <= len(payload["productCode"]) <= 100
                        or type(payload["enabled"]) is not bool or not isinstance(payload["schedule"], dict)
                        or set(payload["schedule"]) - {"segments", "floor", "cap", "max_change_per_reset", "rounding_step"}
                        or not isinstance(payload["schedule"].get("segments"), list) or len(payload["schedule"]["segments"]) > 20
                        or any(not isinstance(item, dict) or set(item) - {"from_day", "kind", "rate", "spread"} for item in payload["schedule"]["segments"])):
                    raise ValueError("invalid_product_rate_schedule_payload")
                with domain().db.atomic() as connection:
                    stored = set_product_schedule(connection, product_type=payload["productType"], product_code=payload["productCode"],
                                                  schedule=payload["schedule"], enabled=payload["enabled"], actor=user["userId"], now=int(time.time()))
                audit_admin_access(user["userId"], "product_rate_schedule.set", {
                    "product_type": payload["productType"], "product_code": payload["productCode"], "enabled": payload["enabled"], "schedule": stored})
                self.send_json(200, {"success": True})
                return
            if path == "/internal/admin/deposit-insurance-fund":
                if user["role"] != "admin":
                    self.send_json(403, {"error": "admin_required"})
                    return
                from functions.banks import bank_issuer
                from managers import deposit_insurance_fund as insurance_fund
                action = payload.get("action")
                if action in ("set_backstop_policy", "cover_shortfall"):
                    shape = ({"action", "nationality", "enabled", "limitMinorUnits"} if action == "set_backstop_policy" else {"action", "nationality", "eventKey"})
                    if set(payload) != shape or not isinstance(payload["nationality"], str) or (action == "cover_shortfall" and not isinstance(payload["eventKey"], str)):
                        raise ValueError("invalid_deposit_insurance_fund_payload")
                    with domain().db.atomic() as connection:
                        if action == "set_backstop_policy":
                            insurance_fund.set_backstop_policy(connection, payload["nationality"], payload["enabled"], payload["limitMinorUnits"],
                                                               actor_id=user["userId"], now=int(time.time()))
                            outcome = {"enabled": payload["enabled"], "limitMinorUnits": payload["limitMinorUnits"]}
                        else:
                            outcome = insurance_fund.cover_shortfall(connection, payload["nationality"], event_key=payload["eventKey"],
                                                                     actor_id=user["userId"], now=int(time.time()))
                    audit_admin_access(user["userId"], f"deposit_insurance_fund.{action}", {"nationality": payload["nationality"], "event_key": payload.get("eventKey"), "result": outcome})
                    self.send_json(200, {"success": True, "result": outcome})
                    return
                if action == "set_policy":
                    if set(payload) != {"action", "nationality", "autoRecord"} or type(payload["autoRecord"]) is not bool or not isinstance(payload["nationality"], str):
                        raise ValueError("invalid_deposit_insurance_fund_payload")
                    with domain().db.atomic() as connection:
                        insurance_fund.set_auto_record(connection, payload["nationality"], payload["autoRecord"], actor_id=user["userId"], now=int(time.time()))
                    audit_admin_access(user["userId"], "deposit_insurance_fund.set_policy", {"nationality": payload["nationality"], "auto_record": payload["autoRecord"]})
                    self.send_json(200, {"success": True})
                    return
                shapes = {"collect_premium": {"action", "bankId", "premiumBps", "eventKey"}, "record_payouts": {"action", "bankId"}}
                if action not in shapes or set(payload) != shapes[action] or not isinstance(payload["bankId"], str) or not 1 <= len(payload["bankId"]) <= 100:
                    raise ValueError("invalid_deposit_insurance_fund_payload")
                if action == "collect_premium" and (type(payload["premiumBps"]) is not int or not 1 <= payload["premiumBps"] <= 10000
                                                    or not isinstance(payload["eventKey"], str)):
                    raise ValueError("invalid_deposit_insurance_fund_payload")
                now = int(time.time())
                with domain().db.atomic() as connection:
                    issuer = bank_issuer(connection, payload["bankId"].strip().upper())
                    if action == "collect_premium":
                        result = insurance_fund.collect_premium(connection, issuer, premium_bps=payload["premiumBps"], event_key=payload["eventKey"],
                                                                actor_id=user["userId"], now=now)
                    else:
                        result = insurance_fund.record_claim_payouts(connection, issuer, actor_id=user["userId"], now=now)
                audit_admin_access(user["userId"], f"deposit_insurance_fund.{action}", {"bank_id": payload["bankId"], **{k: v for k, v in payload.items() if k in ("premiumBps", "eventKey")}, "result": result})
                self.send_json(200, {"success": True, "result": result})
                return
            if path == "/internal/admin/approvals":
                from functions import admin_approval
                if user["role"] != "admin":
                    self.send_json(403, {"error": "admin_required"})
                    return
                action = payload.get("action")
                with connect_db(timeout=5) as connection:
                    if action in ("approve", "reject") and set(payload) <= {"action", "requestId", "note"}:
                        admin_approval.decide(connection, user["userId"], payload.get("requestId"), action, payload.get("note", ""))
                    elif action == "set_switch" and set(payload) == {"action", "enabled"} and isinstance(payload["enabled"], bool):
                        admin_approval.set_switch(connection, user["userId"], payload["enabled"])
                    else:
                        raise ValueError("invalid_approval_payload")
                    result = admin_approval.overview(connection)
                self.send_json(200, result)
                return
            if path == "/internal/admin/rate-rules":
                if user["role"] != "admin":
                    self.send_json(403, {"error": "admin_required"})
                    return
                from functions.jurisdiction_rules import add_rule
                shape = {"action", "nationality", "customerType", "productType", "effectiveEpoch", "maxRateBps", "aprDisplay", "taxBps", "note"}
                if payload.get("action") != "add_rule" or set(payload) != shape:
                    raise ValueError("invalid_rate_rules_payload")
                now = int(time.time())
                with domain().db.atomic() as connection:
                    rule_id = add_rule(
                        connection, nationality=payload["nationality"], customer_type=payload["customerType"],
                        product_type=payload["productType"], effective_epoch=payload["effectiveEpoch"],
                        max_rate_bps=payload["maxRateBps"], apr_display=payload["aprDisplay"], tax_bps=payload["taxBps"],
                        note=payload["note"], actor=user["userId"], now=now)
                audit_admin_access(user["userId"], "rate_rules.add", {
                    "rule_id": rule_id, "nationality": payload["nationality"], "customer_type": payload["customerType"],
                    "product_type": payload["productType"], "effective_epoch": payload["effectiveEpoch"],
                    "max_rate_bps": payload["maxRateBps"], "apr_display": payload["aprDisplay"], "tax_bps": payload["taxBps"]})
                self.send_json(200, {"success": True, "ruleId": rule_id})
                return
            if path == "/internal/admin/compliance":
                if user["role"] != "admin":
                    self.send_json(403, {"error": "admin_required"})
                    return
                from managers.compliance_manager import ComplianceManager
                action = str(payload.get("action") or "")
                with connect_db(timeout=4) as connection:
                    if action == "kyc_review":
                        allowed = {"action", "userId", "status", "riskTier", "reasonCode", "expiresEpoch"}
                        if set(payload) - allowed or not {"userId", "status", "reasonCode"}.issubset(payload):
                            raise ValueError("invalid_kyc_review_payload")
                        result = ComplianceManager.set_kyc_status(
                            connection, payload["userId"], user["userId"], payload["status"],
                            risk_tier=payload.get("riskTier", "standard"),
                            reason_code=payload["reasonCode"],
                            expires_epoch=payload.get("expiresEpoch"),
                        )
                    elif action == "kyc_expire_due":
                        if set(payload) != {"action"}:
                            raise ValueError("invalid_kyc_expiry_payload")
                        result = ComplianceManager.expire_due_kyc_profiles(
                            connection, user["userId"],
                        )
                    elif action == "aml_rule":
                        allowed = {"action", "nationality", "largeTransactionLimit",
                                   "rolling24hAmountLimit", "rolling24hCountLimit", "enabled"}
                        if set(payload) - allowed or "nationality" not in payload:
                            raise ValueError("invalid_aml_rule_payload")
                        result = ComplianceManager.configure_aml_rule(
                            connection, payload["nationality"], user["userId"],
                            large_transaction_limit=payload.get("largeTransactionLimit", 0),
                            rolling_24h_amount_limit=payload.get("rolling24hAmountLimit", 0),
                            rolling_24h_count_limit=payload.get("rolling24hCountLimit", 0),
                            enabled=payload.get("enabled", False),
                        )
                    elif action == "aml_review":
                        if set(payload) != {"action", "alertId", "status", "outcomeCode"}:
                            raise ValueError("invalid_aml_review_payload")
                        result = ComplianceManager.review_aml_alert(
                            connection, payload["alertId"], user["userId"],
                            payload["status"], payload["outcomeCode"],
                        )
                    elif action == "credit_risk_scenarios":
                        if set(payload) != {"action", "nationality", "scenarios"}:
                            raise ValueError("invalid_credit_risk_scenarios_payload")
                        from managers.credit_risk_manager import CreditRiskManager
                        result = CreditRiskManager.configure_scenarios(
                            connection, payload["nationality"], user["userId"], payload["scenarios"],
                        )
                    elif action == "loan_credit_support":
                        allowed = {"action", "loanId", "partyUserId", "supportType",
                                   "exposureShareBps", "guaranteeLimit", "quoteCurrency",
                                   "guaranteeRecoveryBps", "recoveryDays", "recoveryCostBps",
                                   "seniorityRank", "underwritingDti", "underwritingDsr", "active"}
                        if set(payload) - allowed or not {"action", "loanId", "partyUserId", "supportType"}.issubset(payload):
                            raise ValueError("invalid_loan_credit_support_payload")
                        from managers.credit_risk_manager import CreditRiskManager
                        result = CreditRiskManager.configure_loan_credit_support(
                            connection, loan_id=payload["loanId"],
                            party_user_id=payload["partyUserId"], actor_id=user["userId"],
                            support_type=payload["supportType"],
                            exposure_share_bps=payload.get("exposureShareBps", 0),
                            guarantee_limit=payload.get("guaranteeLimit", 0),
                            quote_currency=payload.get("quoteCurrency"),
                            guarantee_recovery_bps=payload.get("guaranteeRecoveryBps", 10000),
                            recovery_days=payload.get("recoveryDays", 180),
                            recovery_cost_bps=payload.get("recoveryCostBps", 0),
                            seniority_rank=payload.get("seniorityRank", 1),
                            underwriting_dti=payload.get("underwritingDti"),
                            underwriting_dsr=payload.get("underwritingDsr"),
                            active=payload.get("active", True),
                        )
                    elif action == "credit_risk_policy":
                        allowed = {"action", "nationality", "productCode", "pdMultiplier", "gradeThresholds"}
                        if set(payload) - allowed or not {"action", "nationality"}.issubset(payload):
                            raise ValueError("invalid_credit_risk_policy_payload")
                        from managers.credit_risk_manager import CreditRiskManager
                        result = CreditRiskManager.configure_policy_override(
                            connection, payload["nationality"], payload.get("productCode", "*"),
                            user["userId"], pd_multiplier=payload.get("pdMultiplier", 1),
                            grade_thresholds=payload.get("gradeThresholds"),
                        )
                    elif action == "loan_future_commitment":
                        allowed = {"action", "loanId", "committedLimit", "creditConversionFactorBps", "active", "expiresEpoch"}
                        if set(payload) - allowed or not {"action", "loanId", "committedLimit", "creditConversionFactorBps"}.issubset(payload):
                            raise ValueError("invalid_loan_future_commitment_payload")
                        from managers.credit_risk_manager import CreditRiskManager
                        result = CreditRiskManager.configure_future_commitment(
                            connection, payload["loanId"], user["userId"],
                            payload["committedLimit"], payload["creditConversionFactorBps"],
                            active=payload.get("active", True),
                            expires_epoch=payload.get("expiresEpoch"),
                        )
                    elif action == "loan_collateral_recovery":
                        allowed = {"action", "collateralId", "seniorityRank", "recoveryDays", "recoveryCostBps"}
                        if set(payload) - allowed or not {"action", "collateralId"}.issubset(payload):
                            raise ValueError("invalid_loan_collateral_recovery_payload")
                        from managers.credit_risk_manager import CreditRiskManager
                        result = CreditRiskManager.configure_collateral_recovery(
                            connection, payload["collateralId"], user["userId"],
                            seniority_rank=payload.get("seniorityRank", 1),
                            recovery_days=payload.get("recoveryDays", 0),
                            recovery_cost_bps=payload.get("recoveryCostBps", 0),
                        )
                    elif action == "contract_rate_reset_preview":
                        allowed = {"action", "contractDay", "previousRate", "referenceRate", "schedule"}
                        required = {"action", "contractDay", "previousRate", "schedule"}
                        schedule = payload.get("schedule")
                        options = {"segments", "floor", "cap", "max_change_per_reset", "rounding_step"}
                        if (set(payload) - allowed or not required.issubset(payload) or payload.get("previousRate") is None
                                or type(payload.get("contractDay")) is not int
                                or not 0 <= payload["contractDay"] <= 9007199254740991
                                or not isinstance(schedule, dict) or set(schedule) - options
                                or not isinstance(schedule.get("segments"), list)
                                or not 1 <= len(schedule["segments"]) <= 100
                                or any(not isinstance(segment, dict) or set(segment) not in (
                                    {"from_day", "kind", "rate"}, {"from_day", "kind", "spread"})
                                    or type(segment.get("from_day")) is not int
                                    or not 0 <= segment["from_day"] <= 9007199254740991
                                    for segment in schedule["segments"])):
                            raise ValueError("invalid_contract_rate_preview_payload")
                        from decimal import Decimal, InvalidOperation
                        numbers = [payload["previousRate"], payload.get("referenceRate")]
                        numbers.extend(schedule.get(key) for key in options - {"segments"})
                        numbers.extend(segment.get("rate", segment.get("spread")) for segment in schedule["segments"])
                        for number in numbers:
                            if number is None:
                                continue
                            try:
                                if isinstance(number, bool) or not isinstance(number, (str, int)) or len(str(number)) > 64:
                                    raise ValueError("invalid_contract_rate_number")
                                decimal = Decimal(str(number))
                                if not decimal.is_finite() or decimal.adjusted() > 12 or decimal.as_tuple().exponent < -12:
                                    raise ValueError("invalid_contract_rate_number")
                            except (InvalidOperation, ValueError):
                                raise ValueError("invalid_contract_rate_number") from None
                        from functions.rate_schedule import RateSchedule
                        rate_schedule = RateSchedule.parse(
                            schedule["segments"], floor=schedule.get("floor"), cap=schedule.get("cap"),
                            max_change_per_reset=schedule.get("max_change_per_reset"),
                            rounding_step=schedule.get("rounding_step"))
                        rate = rate_schedule.reset(payload["previousRate"], payload["contractDay"],
                                                   reference_rate=payload.get("referenceRate"))
                        result = {"rate": str(rate), "segmentBoundaries": rate_schedule.segment_boundaries(),
                                  "simulationOnly": True}
                        audit_admin_access(user["userId"], "contract_rate_reset.preview", {
                            "segment_count": len(schedule["segments"])})
                    elif action == "charged_off_waterfall_preview":
                        safe_max = 9007199254740991
                        if (set(payload) != {"action", "loanId", "proceedsMinorUnits", "bankRank", "otherClaims"}
                                or type(payload["loanId"]) is not int or not 1 <= payload["loanId"] <= safe_max
                                or type(payload["proceedsMinorUnits"]) is not int or not 0 <= payload["proceedsMinorUnits"] <= safe_max
                                or type(payload["bankRank"]) is not int or not 1 <= payload["bankRank"] <= safe_max
                                or not isinstance(payload["otherClaims"], list) or len(payload["otherClaims"]) > 999
                                or any(not isinstance(item, dict) or set(item) != {"id", "rank", "amountMinorUnits"}
                                       for item in payload["otherClaims"])):
                            raise ValueError("invalid_charged_off_waterfall_payload")
                        for item in payload["otherClaims"]:
                            if (not isinstance(item["id"], str) or not 1 <= len(item["id"]) <= 128
                                    or type(item["rank"]) is not int or not 1 <= item["rank"] <= safe_max
                                    or type(item["amountMinorUnits"]) is not int
                                    or not 0 <= item["amountMinorUnits"] <= safe_max):
                                raise ValueError("invalid_charged_off_waterfall_payload")
                        from functions.recovery_waterfall import preview_charged_off_loan
                        result = preview_charged_off_loan(
                            connection, loan_id=payload["loanId"], proceeds=payload["proceedsMinorUnits"],
                            bank_rank=payload["bankRank"], other_claims=[
                                (item["id"], item["rank"], item["amountMinorUnits"])
                                for item in payload["otherClaims"]])
                        if result["bankClaimMinorUnits"] > safe_max:
                            raise ValueError("charged_off_balance_exceeds_json_safe_integer")
                        audit_admin_access(user["userId"], "charged_off_waterfall.preview", {
                            "loan_id": payload["loanId"], "claim_count": len(payload["otherClaims"])})
                    elif action == "recovery_waterfall_preview":
                        if (set(payload) != {"action", "proceedsMinorUnits", "claims"}
                                or not isinstance(payload["claims"], list)
                                or len(payload["claims"]) > 1000
                                or type(payload["proceedsMinorUnits"]) is not int
                                or not 0 <= payload["proceedsMinorUnits"] <= 9007199254740991
                                or any(not isinstance(item, dict) or set(item) != {"id", "rank", "amountMinorUnits"}
                                       for item in payload["claims"])):
                            raise ValueError("invalid_recovery_waterfall_payload")
                        for item in payload["claims"]:
                            if (not isinstance(item["id"], str) or not 1 <= len(item["id"]) <= 128
                                    or type(item["rank"]) is not int or not 1 <= item["rank"] <= 9007199254740991
                                    or type(item["amountMinorUnits"]) is not int
                                    or not 0 <= item["amountMinorUnits"] <= 9007199254740991):
                                raise ValueError("invalid_recovery_waterfall_payload")
                        from functions.recovery_waterfall import allocate_recovery
                        preview = allocate_recovery(payload["proceedsMinorUnits"], [
                            (item["id"], item["rank"], item["amountMinorUnits"])
                            for item in payload["claims"]
                        ])
                        result = {"allocations": preview.allocations, "shortfalls": preview.shortfalls,
                                  "unallocatedMinorUnits": preview.unallocated,
                                  "simulationOnly": True}
                        audit_admin_access(user["userId"], "recovery_waterfall.preview", {
                            "claim_count": len(payload["claims"])})
                    elif action == "recovery_curve_preview":
                        if (set(payload) != {"action", "balanceMinorUnits", "annualDiscountBps", "tranches"} or not isinstance(payload["tranches"], list)
                                or len(payload["tranches"]) > 60
                                or any(not isinstance(item, dict) or set(item) != {"label", "month", "amountMinorUnits"} for item in payload["tranches"])):
                            raise ValueError("invalid_recovery_curve_payload")
                        from functions.recovery_waterfall import recovery_curve_preview
                        result = recovery_curve_preview(payload["balanceMinorUnits"], [(i["label"], i["month"], i["amountMinorUnits"]) for i in payload["tranches"]],
                                                        payload["annualDiscountBps"])
                        audit_admin_access(user["userId"], "recovery_curve.preview", {
                            "tranche_count": len(payload["tranches"]), "balance": payload["balanceMinorUnits"]})
                    elif action == "prudential_parameter_set":
                        if set(payload) != {"action", "nationality", "key", "valueBps"}:
                            raise ValueError("invalid_prudential_parameter_payload")
                        from managers.alm_manager import ALMManager
                        ALMManager.set_parameter(connection, str(payload["nationality"]).strip(), payload["key"],
                                                 payload["valueBps"], actor=user["userId"], now=int(time.time()))
                        result = {"nationality": str(payload["nationality"]).strip(), "key": payload["key"],
                                  "valueBps": payload["valueBps"]}
                        audit_admin_access(user["userId"], "prudential_parameter.set", result)
                    elif action in ("ftp_rate_apply", "ftp_rate_revert"):
                        from functions.banks import bank_issuer
                        from managers.alm_manager import ALMManager
                        shapes = {"ftp_rate_apply": {"action", "bankId", "kind", "productCode", "marginBps", "reason"},
                                  "ftp_rate_revert": {"action", "bankId", "applicationId", "reason"}}
                        if set(payload) != shapes[action]:
                            raise ValueError("invalid_ftp_rate_payload")
                        issuer = bank_issuer(connection, str(payload["bankId"]))
                        if action == "ftp_rate_apply":
                            result = ALMManager.apply_ftp_rate(connection, issuer, payload["kind"], payload["productCode"], payload["marginBps"],
                                                               actor=user["userId"], reason=payload["reason"], now=int(time.time()))
                            audit_admin_access(user["userId"], "ftp_rate.apply", {"bank_id": payload["bankId"], **result, "reason": payload["reason"]})
                        else:
                            result = ALMManager.revert_ftp_rate(connection, issuer, payload["applicationId"], actor=user["userId"],
                                                                reason=payload["reason"], now=int(time.time()))
                            audit_admin_access(user["userId"], "ftp_rate.revert", {"bank_id": payload["bankId"], **result, "reason": payload["reason"]})
                    elif action == "loan_charge_off":
                        allowed = {"action", "loanId", "eventKey", "memo"}
                        if set(payload) - allowed or not {"action", "loanId", "eventKey"}.issubset(payload):
                            raise ValueError("invalid_loan_charge_off_payload")
                        from managers.credit_risk_manager import CreditRiskManager
                        result = CreditRiskManager.charge_off_loan(
                            connection, loan_id=payload["loanId"], event_key=payload["eventKey"],
                            actor_id=user["userId"], memo=payload.get("memo", ""),
                        )
                    elif action == "loan_chargeoff_recovery":
                        allowed = {"action", "loanId", "amount", "eventKey", "memo"}
                        if set(payload) - allowed or not {"action", "loanId", "amount", "eventKey"}.issubset(payload):
                            raise ValueError("invalid_loan_chargeoff_recovery_payload")
                        from managers.credit_risk_manager import CreditRiskManager
                        result = CreditRiskManager.record_chargeoff_recovery(
                            connection, loan_id=payload["loanId"], amount=payload["amount"],
                            event_key=payload["eventKey"], actor_id=user["userId"],
                            memo=payload.get("memo", ""),
                        )
                    else:
                        raise ValueError("unsupported_compliance_action")
                self.send_json(200, {"success": True, "result": result})
                return
            if path == "/internal/admin/dr/monitor/sample":
                if user["role"] != "admin":
                    self.send_json(403, {"error": "admin_required"})
                    return
                if payload:
                    raise ValueError("invalid_dr_monitor_sample_payload")
                from managers.dr_deviation_monitor_manager import DrDeviationMonitorManager
                audit_admin_access(user["userId"], "dr_monitor.sample", {})
                db = domain().db
                with db.atomic() as connection:
                    result = DrDeviationMonitorManager.sample_conn(connection)
                    history = DrDeviationMonitorManager.history_conn(connection, limit=100)
                self.send_json(200, {"result": result, **history})
                return
            if path.startswith("/internal/board/"):
                try:
                    self.send_json(200, board_post(path, user, payload))
                except LookupError:
                    self.send_json(404, {"error": "not_found"})
                return
            if path.startswith("/internal/admin/documents/"):
                parts = path.removeprefix("/internal/admin/documents/").split("/")
                if user["role"] != "admin":
                    self.send_json(403, {"error": "admin_required"})
                elif len(parts) == 2 and parts[1] == "preview":
                    self.send_json(200, documents.preview(parts[0], payload.get("content"), payload.get("important") is True))
                elif len(parts) == 2 and parts[1] == "draft":
                    saved = documents.save_draft(parts[0], payload.get("content"))  # kept on this machine only: nothing is published
                    self.send_json(200, {"success": True, "document": documents.read_document(parts[0]),
                                         "message": "✅ 초안을 저장했습니다. 공개되지 않습니다." if saved else "초안을 지웠습니다."})
                elif len(parts) == 2 and parts[1] == "cancel":
                    change = documents.cancel(parts[0])
                    with board_db() as connection:
                        from managers.document_consent import DocumentConsent
                        from web_api import announcements
                        DocumentConsent.cancel(connection, parts[0])  # nobody is held for a revision that was withdrawn
                        announcements.retract(connection, parts[0])  # the cancellation is announced where the announcement was
                        _audit_db(connection, user["userId"], "document.cancel", change)
                        feed = announcements.feed(connection)
                    documents.write_notices(feed)
                    self.send_json(200, {"success": True, "message": "✅ 공지한 개정안을 거두었습니다. 지금 문서가 계속 적용됩니다.",
                                         "document": documents.read_document(parts[0])})
                elif len(parts) == 1:
                    unfavourable = payload.get("important") is True
                    before_text = documents.read_document(parts[0])["content"]  # the text in force: the announcement compares against it
                    previewed = documents.preview(parts[0], payload.get("content"), unfavourable)  # its changed lines go into the consent message
                    change = documents.save(parts[0], payload.get("content"), payload.get("baseSha256"), payload.get("confirmed"), unfavourable)
                    consent, announced, feed = None, None, None
                    with board_db() as connection:
                        if change["scheduled"] and unfavourable:
                            # An unfavourable revision needs each member's agreement: the bot sends the DMs (managers/document_consent.py).
                            from managers.document_consent import DocumentConsent
                            consent = DocumentConsent.open_campaign(connection, parts[0], previewed["title"], change["after"],
                                                                    _consent_summary(previewed["diff"]), change["scheduled"])
                        if change["scheduled"]:
                            # Every change is announced everywhere: bell, 공지 board (as 관리자), the official site's list, the 나루 first-screen modal.
                            from web_api import announcements
                            announced = announcements.announce(connection, parts[0], previewed["title"], before_text,
                                                               documents.read_document(parts[0])["pending"]["content"], change["scheduled"], unfavourable,
                                                               user["userId"], campaign_id=consent["campaignId"] if consent else None)
                            feed = announcements.feed(connection)
                        _audit_db(connection, user["userId"], "document.announce" if change["scheduled"] else "document.save",
                                  {**change, **({"consentRecipients": consent["recipients"]} if consent else {})})
                    if feed is not None:
                        documents.write_notices(feed)
                    when = time.strftime("%Y-%m-%d %H:%M", time.gmtime(change["scheduled"] + 9 * 3600)) if change["scheduled"] else None
                    notice = f" 회원 {consent['recipients']}명에게 Discord DM으로 동의를 요청합니다." if consent else ""
                    if announced:
                        notice += " 나루 알림창과 공지 게시판, 공식 사이트 공지에도 게시했습니다."
                    self.send_json(200, {"success": True, "document": documents.read_document(parts[0]),
                                         "message": f"✅ 개정안을 공지했습니다. {when}(한국시간)에 적용됩니다.{notice}" if when
                                         else f"✅ 저장했습니다. (+{change['added']} / -{change['removed']}줄)"})
                else:
                    self.send_json(404, {"error": "not_found"})
                return
            if path.startswith("/internal/admin/board/"):
                parts = [unquote(part) for part in path.removeprefix("/internal/admin/board/").split("/")]
                if user["role"] != "admin":
                    self.send_json(403, {"error": "admin_required"})
                elif len(parts) != 2:
                    self.send_json(404, {"error": "not_found"})
                else:
                    message = admin_board_action(user["userId"], parts[0], parts[1], payload.get("action"), payload)
                    self.send_json(200, {"success": not message.startswith("❌"), "message": message})
                return
            if path == "/internal/hts/commands":
                success, message, data = run_user_command(user, payload)
                self.send_json(200 if success else 400, {"success": success, "message": message, "data": data})
            elif path == "/internal/hts/account":
                hts_id = set_hts_login_id(user["userId"], payload.get("htsId"), payload.get("password"))
                self.send_json(200, {"htsId": hts_id})
            elif path == "/internal/court/filings":
                self.send_json(200, file_court_case(user, payload))
            elif path == "/internal/governance/meetings":
                with governance_db() as connection:
                    result = governance.convene(connection, user, payload, str(TREASURY_USER_ID))
                # The bot still invites every holder by Discord DM.
                queue_bot_job("user_shareholder_meeting", user["userId"], {"meetingId": result["meetingId"]})
                self.send_json(200, result)
            elif re.fullmatch(r"/internal/governance/meetings/\d+/(respond|close)", path):
                meeting_id = int(path.split("/")[4])
                with governance_db() as connection:
                    result = governance.respond(connection, user, meeting_id, payload) if path.endswith("/respond") \
                        else governance.close(connection, user, meeting_id)
                self.send_json(200, result)
            elif path == "/internal/hts/password":
                self.send_json(200, {"user": change_password(user["userId"], payload.get("password"), payload.get("newPassword"))})
            elif path == "/internal/market/orders":
                trader = trading_user_id(user["userId"])
                try:
                    success, message, replayed = execute_order_once(trader, payload)
                except OrderInProgress:
                    self.send_json(409, {"success": False, "message": "같은 주문을 처리하고 있습니다. 잠시 후 주문 내역을 확인해주세요."})
                except PriceChanged as changed:
                    self.send_json(409, {"success": False, "error": "price_changed", "price": str(changed.price),
                                         "message": f"체결가가 {changed.price}(으)로 바뀌었습니다. 새 가격을 확인하고 다시 주문해주세요."})
                else:
                    if success:
                        _read_cache.invalidate(("portfolio", trader), ("orders", trader))
                    self.send_json(200 if success else 400, {"success": success, "message": message,
                                                             **({"replayed": True} if replayed else {})})
            elif path.startswith("/internal/market/orders/") and path.endswith("/cancel"):
                order_id = int(path.removeprefix("/internal/market/orders/").removesuffix("/cancel"))
                trader = trading_user_id(user["userId"])
                success, message = cancel_order(trader, order_id)
                if success:
                    _read_cache.invalidate(("portfolio", trader), ("orders", trader))
                self.send_json(200 if success else 400, {"success": success, "message": message})
            elif path == "/internal/admin/market":
                if user["role"] != "admin":
                    self.send_json(403, {"error": "admin_required"})
                else:
                    success, message = set_market_state(user["userId"], payload)
                    self.send_json(200 if success else 400, {"success": success, "message": message})
            elif path == "/internal/admin/accounting-close":
                if user["role"] != "admin":
                    self.send_json(403, {"error": "admin_required"})
                else:
                    try:
                        self.send_json(200, {"success": True, "message": accounting_close_action(user["userId"], payload)})
                    except ValueError as exc:
                        self.send_json(400, {"success": False, "message": str(exc)})
            elif path == "/internal/admin/liquidity":
                if user["role"] != "admin":
                    self.send_json(403, {"error": "admin_required"})
                else:
                    try:
                        self.send_json(200, {"success": True, "message": liquidity_action(user["userId"], payload)})
                    except ValueError as exc:
                        self.send_json(400, {"success": False, "message": str(exc)})
            elif path == "/internal/admin/events":
                if user["role"] != "admin":
                    self.send_json(403, {"error": "admin_required"})
                else:
                    success, message = create_admin_event(user["userId"], payload)
                    self.send_json(200 if success else 400, {"success": success, "message": message})
            elif path.startswith("/internal/market/drawings/"):
                code = unquote(path.removeprefix("/internal/market/drawings/"))
                if instrument_quote(code) is None:
                    self.send_json(404, {"error": "instrument_not_found"})
                else:
                    drawings = save_drawings(user["userId"], code, payload.get("drawings"))
                    self.send_json(200, {"drawings": drawings})
            elif path.startswith("/internal/admin/db/tables/"):
                if user["role"] != "admin":
                    self.send_json(403, {"error": "admin_required"})
                else:
                    match = re.fullmatch(r"/internal/admin/db/tables/([^/]+)/rows(?:/(\d+)(/delete)?)?", path)
                    if not match:
                        self.send_json(404, {"error": "not_found"})
                        return
                    table, rowid, delete = unquote(match.group(1)), match.group(2), match.group(3)
                    if rowid is None:
                        self.send_json(201, {"row": db_insert(user["userId"], table, payload.get("values"))})
                    elif delete:
                        db_delete(user["userId"], table, int(rowid))
                        self.send_json(200, {"success": True})
                    else:
                        self.send_json(200, {"row": db_update(user["userId"], table, int(rowid), payload.get("values"))})
            elif path == "/internal/admin/commands":
                if user["role"] != "admin":
                    self.send_json(403, {"error": "admin_required"})
                else:
                    runner = run_national_command if payload.get("national") else run_admin_command
                    message = runner(user["userId"], payload)
                    self.send_json(200, {"success": not message.startswith("❌"), "message": message})
            elif path.startswith('/internal/admin/funds/'):
                if user['role'] != 'admin':
                    self.send_json(403, {'error': 'admin_required'})
                else:
                    result = manage_fund(user['userId'], unquote(path.removeprefix('/internal/admin/funds/')), payload)
                    self.send_json(200 if result['success'] else 400, result)
            elif path == "/internal/admin/funds":
                if user["role"] != "admin":
                    self.send_json(403, {"error": "admin_required"})
                else:
                    success, message = create_fund(user["userId"], payload)
                    self.send_json(201 if success else 400, {"success": success, "message": message})
            elif path == "/internal/admin/login-as":
                if user["role"] != "admin":
                    self.send_json(403, {"error": "admin_required"})
                else:
                    self.send_json(200, admin_login_as(user["userId"], payload))
            elif path.startswith("/internal/admin/") and path.split("/")[3] in {
                    "products", "countries", "exchanges", "user", "companies", "warnings", "feedback", "logs",
                    "court", "naturalization", "banks", "organizations"}:
                if user["role"] != "admin":
                    self.send_json(403, {"error": "admin_required"})
                    return
                parts = [unquote(part) for part in path.split("/")[3:]]
                actor = user["userId"]
                if parts == ["organizations"]:
                    from web_api.organizations import action as organization_action
                    with connect_db(timeout=5) as connection:
                        result = organization_action(connection, payload, actor)
                    audit_admin_access(actor, "organization.configuration", result)
                    _organization_graph_cache.invalidate()
                    message = f"조직 설정을 저장했습니다: {result.get('action')}"
                elif parts == ["products"]:
                    message = product_save(actor, payload)
                elif len(parts) == 3 and parts[0] == "products" and parts[2] == "status":
                    message = product_status(actor, parts[1], bool(payload.get("active")),
                                             payload.get("terminate") is True)
                elif len(parts) == 3 and parts[0] == "products" and parts[2] == "delete":
                    message = product_delete(actor, parts[1])
                elif len(parts) == 2 and parts[0] == "countries":
                    message = admin_country_action(actor, parts[1], payload)
                elif len(parts) == 2 and parts[0] == "exchanges":
                    message = admin_exchange_action(actor, parts[1], payload)
                elif parts == ["companies", "identity"]:
                    message = admin_identity_action(actor, payload)
                elif len(parts) == 3 and parts[0] == "companies" and parts[2] == "share-actions":
                    message = admin_company_share_action(actor, parts[1], payload)
                elif len(parts) == 3 and parts[0] == "companies" and parts[2] == "secondary-listings":
                    message = company_secondary_listing(actor, parts[1], payload)
                elif len(parts) == 3 and parts[0] == "companies" and parts[2] == "trading-status":
                    message = company_trading_status(actor, parts[1], payload.get("tradingStatus"))
                elif len(parts) == 3 and parts[0] == "companies" and parts[2] == "journal":
                    message = admin_company_journal_action(actor, parts[1], payload)
                elif len(parts) == 2 and parts[0] == "companies":
                    message = admin_company_command(actor, parts[1], payload)
                elif len(parts) == 2 and parts[0] == "warnings":
                    message = admin_warning_action(actor, parts[1], payload)
                elif len(parts) == 3 and parts[0] == "logs" and parts[2] == "delete":
                    message = admin_log_delete(actor, parts[1], payload)
                elif parts == ["feedback", "delete"]:
                    message = admin_feedback_delete(actor, payload)
                elif len(parts) == 2 and parts[0] == "naturalization":
                    message = admin_naturalization_decide(actor, parts[1], payload)
                elif parts == ["banks"]:
                    message = admin_bank_create(actor, payload)
                elif len(parts) == 2 and parts[0] == "banks":
                    message = admin_bank_update(actor, parts[1], payload)
                elif len(parts) == 2 and parts[0] == "feedback":
                    message = admin_feedback_action(actor, parts[1], payload)
                elif len(parts) == 3 and parts[:2] == ["court", "policies"]:
                    message = admin_court_policy_update(actor, unquote(parts[2]), payload)
                elif len(parts) == 2 and parts[0] == "court":
                    message = admin_court_decide(actor, parts[1], payload)
                elif len(parts) == 2 and parts[0] == "user":
                    message = admin_update_user(actor, parts[1], payload.get("changes"))
                elif len(parts) == 3 and parts[0] == "user" and parts[2] == "web":
                    action = payload.get("action")
                    message = (admin_set_web_password(actor, parts[1], payload.get("password"))
                               if action == "password" else
                               admin_web_login_action(actor, parts[1], action, payload.get("htsId")))
                else:
                    self.send_json(404, {"error": "not_found"})
                    return
                self.send_json(200, {"success": not str(message).startswith("❌"), "message": str(message)})
            elif path.startswith("/internal/admin/users/"):
                if user["role"] != "admin":
                    self.send_json(403, {"error": "admin_required"})
                else:
                    target_id = unquote(path.removeprefix("/internal/admin/users/"))
                    message = update_admin_user(user["userId"], target_id, payload)
                    self.send_json(200, {"success": True, "message": message})
            elif path.startswith("/internal/admin/instruments/") and path.endswith("/status"):
                if user["role"] != "admin":
                    self.send_json(403, {"error": "admin_required"})
                else:
                    code = path.removeprefix("/internal/admin/instruments/").removesuffix("/status")
                    success, message = set_instrument_status(user["userId"], code, payload)
                    self.send_json(200 if success else 400, {"success": success, "message": message})
            elif path.startswith("/internal/admin/instruments/"):
                if user["role"] != "admin":
                    self.send_json(403, {"error": "admin_required"})
                else:
                    code = path.removeprefix("/internal/admin/instruments/")
                    success, message = edit_instrument(user["userId"], code, payload)
                    self.send_json(200 if success else 400, {"success": success, "message": message})
            else:
                self.send_json(404, {"error": "not_found"})
        except ConsentRequired:
            self.send_json(403, {"error": "consent_required"})
        except (ValueError, TypeError, OverflowError) as exc:
            self.send_json(400, {"error": str(exc)})
        except sqlite3.IntegrityError as exc:
            # Constraint and trigger failures (CHECK, FOREIGN KEY, RAISE): the client gets a generic message and a request id;
            # the database's own text stays in the server log.
            self.send_db_failure("POST", 400, "constraint_failed", "입력이 데이터 제약 조건에 맞지 않아 처리하지 못했습니다.")
        except sqlite3.OperationalError as exc:
            if "locked" in str(exc) or "busy" in str(exc):
                self.send_json(503, {"error": "database_unavailable"})
            else:
                self.send_db_failure("POST", 400, "database_rejected", "데이터베이스가 요청을 받아들이지 않았습니다.")
        except sqlite3.Error as exc:
            self.send_db_failure("POST", 503, "database_unavailable", "데이터베이스 작업에 실패했습니다.")

    def send_db_failure(self, method, status, error, message):
        """Database errors can carry SQL, table names and values: log them with a request id and give the client only the id."""
        request_id = secrets.token_hex(4)
        logging.getLogger("inazina.web").exception("%s %s failed [request %s]", method, self.path, request_id)
        self.send_json(status, {"error": error, "message": f"{message} (요청 번호 {request_id})", "requestId": request_id})

    def redirect_browser_to_main(self):
        self.send_response(303)
        self.send_header("Location", "/")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def send_json(self, status, payload):
        approval_use = getattr(self, "_approval_use", None)
        if approval_use and status < 400:           # an approval is used up only by a write that succeeded
            self._approval_use = None
            from functions import admin_approval
            with connect_db(timeout=5) as connection:
                admin_approval.consume(connection, approval_use[0], approval_use[1])
        from functions.exact_money import json_amount
        from decimal import Decimal
        def safe(value):
            if isinstance(value,Decimal) or isinstance(value,int) and not isinstance(value,bool) and abs(value)>2**53-1:
                return json_amount(value)
            if isinstance(value,dict):return {key:safe(item) for key,item in value.items()}
            if isinstance(value,(list,tuple)):return [safe(item) for item in value]
            return value
        body = json.dumps(safe(payload), ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        try:
            self.send_response(status)
            self.send_header("content-type", "application/json; charset=utf-8")
            self.send_header("cache-control", "no-store")
            self.send_header("content-length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            # Browsers cancel superseded dashboard fetches.  The response has
            # no further side effect, so an abandoned socket is not an error.
            return

    def log_message(self, format_string, *args):
        return


SLOW_REQUEST_SECONDS = float(os.environ.get("INAZINA_SLOW_REQUEST_SECONDS", "1.0"))


def _log_slow(method):
    """Warn about handlers slower than SLOW_REQUEST_SECONDS (path only, never the query string)."""
    @functools.wraps(method)
    def wrapper(self):
        started = time.monotonic()
        try:
            return method(self)
        finally:
            elapsed = time.monotonic() - started
            if elapsed >= SLOW_REQUEST_SECONDS:
                logging.getLogger("inazina").warning(
                    "slow request: %s %s took %.2fs", method.__name__[3:], urlsplit(self.path).path, elapsed)
    return wrapper


Handler.do_GET = _log_slow(Handler.do_GET)
Handler.do_POST = _log_slow(Handler.do_POST)


def main():
    """Serve until SIGINT/SIGTERM, then stop cleanly.

    Ctrl+C in the start_all terminal reaches this child process directly (same
    process group) as well as through the Node API's SIGTERM; both now end the
    service quietly instead of printing a KeyboardInterrupt traceback.
    """
    import signal
    if not INTERNAL_TOKEN:
        raise SystemExit("INAZINA_INTERNAL_TOKEN is required")
    # The managers open <database_dir>/inazina.db. Without this, INAZINA_DB_PATH pointed the server's own
    # queries at a copy while the managers (and their start-up migrations) still ran on the live database.
    if DATABASE.name != "inazina.db":
        raise SystemExit("INAZINA_DB_PATH must point to a file named inazina.db")
    from database.db_manager import DBManager
    DBManager.database_dir = DATABASE.parent
    # The Discord bot migrates and backs up the same database at the same moment on start_all;
    # a busy or locked database at startup is retried instead of ending the service.
    for attempt in range(1, 7):
        try:
            domain()
            break
        except KeyboardInterrupt:
            print("INAZINA Python data service stopped during startup.", flush=True)
            return
        except Exception:
            import traceback
            print(f"INAZINA Python data service: database startup failed (attempt {attempt}/6)", flush=True)
            traceback.print_exc()
            if attempt == 6:
                raise
            time.sleep(5)
    server = BoundedThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    stopping = threading.Event()

    def monitor_dr_deviations():
        from managers.dr_deviation_monitor_manager import DrDeviationMonitorManager
        while not stopping.wait(60):
            try:
                with domain().db.atomic(("assets", "company", "currency")) as connection:
                    result = DrDeviationMonitorManager.sample_conn(connection)
                if result["transitions"]:
                    logging.getLogger("inazina.dr_monitor").info(
                        "recorded %s DR deviation transitions", result["transitions"]
                    )
            except Exception:
                logging.getLogger("inazina.dr_monitor").exception(
                    "DR deviation sampling failed"
                )

    monitor = threading.Thread(target=monitor_dr_deviations,
                               name="dr-deviation-monitor", daemon=True)
    monitor.start()

    def apply_documents():
        while True:
            try:
                _apply_due_documents()
            except Exception:
                logging.getLogger("inazina.documents").exception("applying announced documents failed")
            if stopping.wait(60):
                return

    threading.Thread(target=apply_documents, name="document-revisions", daemon=True).start()

    def publish_news():
        while not stopping.wait(15):
            try:
                publish_due_news()
            except Exception:
                logging.getLogger("inazina.news").exception("publishing scheduled news failed")

    threading.Thread(target=publish_news, name="board-news", daemon=True).start()

    # The Node API starts this service with a per-start token. If the API dies without stopping
    # it, an orphan would keep the port with a stale token and refuse the next API; exit instead.
    parent = os.getppid()

    def follow_parent():
        while not stopping.wait(2):
            if os.getppid() != parent:
                logging.getLogger("inazina").warning("API process %s is gone; stopping the data service", parent)
                stop(None, None)
                return

    threading.Thread(target=follow_parent, name="parent-watch", daemon=True).start()

    def warm_company_summary():
        # The ownership trace is slow on a cold cache; compute it once now so the first
        # admin request after a (re)start is not the one that pays for it.
        try:
            admin_companies()
        except Exception:
            logging.getLogger("inazina").debug("company summary warm-up failed", exc_info=True)

    threading.Thread(target=warm_company_summary, name="company-summary-warm", daemon=True).start()

    def stop(_signum, _frame):
        if not stopping.is_set():
            stopping.set()
            # shutdown() waits for serve_forever(), so it must run off this thread.
            threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGINT, stop)
    signal.signal(signal.SIGTERM, stop)
    print(f"INAZINA Python data service listening at http://127.0.0.1:{PORT}", flush=True)
    try:
        server.serve_forever()
    finally:
        stopping.set()
        server.server_close()
    print("INAZINA Python data service stopped.", flush=True)


if __name__ == "__main__":
    main()
