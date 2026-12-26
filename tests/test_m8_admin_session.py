"""M8: how long an administrator's login lasts and what ends it. The session cookie and single sign-on live in the Node API, so
their tests (apps/api/src) are run from here to count as control evidence; the data-service side is checked directly."""
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from database import DatabaseManager
from database.db_manager import DBManager
from web_api import server

API = Path(__file__).resolve().parents[1] / "apps" / "api"


def _node_tests(*files):
    npx = shutil.which("npx")
    assert npx, "node is required for the session tests"
    result = subprocess.run([npx, "tsx", "--test", "--test-force-exit", *files], cwd=API, capture_output=True, text=True, timeout=300)
    assert result.returncode == 0, result.stdout[-4000:] + result.stderr[-2000:]


def test_app_sessions_expire_without_renewal_and_revoked_delegation_cannot_return():
    _node_tests("src/session.test.ts")


def test_console_needs_a_recent_login_and_a_password_change_ends_single_sign_on():
    _node_tests("src/oidc/rp.test.ts")


class DataServiceSessionTests(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.old = DBManager.database_dir, server.DATABASE
        root = Path(self.tempdir.name)
        DBManager.database_dir = root
        server.DATABASE = root / "inazina.db"
        self.db = DatabaseManager()          # the test harness gives this directory its own throwaway database
        with server.connect_db(timeout=5) as connection:
            for user_id, role in (("m8-admin", "admin"), ("m8-nation", "nation")):
                connection.execute("INSERT INTO users(user_id,nickname,nationality,role) VALUES (?,?,'낙원',?)", (user_id, user_id, role))
        server.admin_set_web_password("m8-admin", "m8-admin", "SessionPass123")

    def tearDown(self):
        server._DELEGATION.by = ""
        self.db.close()
        DBManager.database_dir, server.DATABASE = self.old
        self.tempdir.cleanup()

    def version(self):
        return server.identity_for("m8-admin")["authVersion"]

    def test_forced_logout_and_password_reset_raise_the_auth_version(self):
        start = self.version()
        server.admin_web_login_action("m8-admin", "m8-admin", "logout")
        self.assertEqual(self.version(), start + 1)
        server.admin_set_web_password("m8-admin", "m8-admin", "AnotherPass123")
        self.assertEqual(self.version(), start + 2)

    def test_a_delegated_session_follows_the_administrators_credential_and_role(self):
        server._DELEGATION.by = "m8-admin"
        self.assertEqual(server.identity("m8-nation")["authVersion"], self.version())
        with server.connect_db(timeout=5) as connection:
            connection.execute("UPDATE users SET role='user' WHERE user_id='m8-admin'")
        self.assertIsNone(server.identity("m8-nation"))


if __name__ == "__main__":
    unittest.main()
