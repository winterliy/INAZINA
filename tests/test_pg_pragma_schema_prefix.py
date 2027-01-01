"""PRAGMA with a schema prefix must be translated for PostgreSQL.

admin_compliance_overview asks ``PRAGMA accounts.table_info(loan_credit_support)`` and treats a failure as "table missing". On
PostgreSQL the untranslated statement was a syntax error that aborted the whole transaction, so the next query of the request
failed with "current transaction is aborted" and the compliance page never loaded.
"""
import pytest

from database.pg_backend import _pragma


@pytest.mark.parametrize("sql", [
    "PRAGMA table_info(loans)",
    "PRAGMA main.table_info(loans)",
    "PRAGMA accounts.table_info(loan_credit_support)",
    "PRAGMA accounts.table_info(loan_chargeoff_events)",
    "PRAGMA users.table_info('users')",
])
def test_table_info_is_translated_with_or_without_a_schema_prefix(sql):
    translated = _pragma(sql)
    assert translated is not None
    assert "information_schema.columns" in translated[0]


def test_the_prefix_is_dropped_and_the_table_is_looked_up_in_current_schema():
    sql = _pragma("PRAGMA accounts.table_info(loan_credit_support)")[0]
    assert "c.table_schema = current_schema()" in sql and "c.table_name = 'loan_credit_support'" in sql
    assert "accounts" not in sql


def test_other_pragmas_still_translate_and_unknown_text_is_left_alone():
    assert _pragma("PRAGMA foreign_keys") is not None
    assert _pragma("PRAGMA busy_timeout=5000") is not None
    assert _pragma("SELECT 1") is None
