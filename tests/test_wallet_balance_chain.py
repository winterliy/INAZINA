"""The stored wallet balance is checked against the running sum of movements, and currency edits scale cash by the right currency."""
import tempfile
import unittest
from pathlib import Path

from database import DatabaseManager
from database.db_manager import DBManager
from managers.accounting_journal import AccountingJournal
from managers.admin_control_manager import AdminControlManager
from managers.withdrawal_manager import WithdrawalManager


class _Base(unittest.TestCase):
    def setUp(self):
        self.old_root = DBManager.database_dir
        self.tmp = tempfile.TemporaryDirectory()
        DBManager.database_dir = Path(self.tmp.name)
        self.db = DatabaseManager()
        self.db.currency.execute("INSERT INTO currencies(code,name,reference_rate,decimal_places) VALUES ('USD','달러','1500',2)")
        self.db.users.create_user('holder', 'Holder', '낙원', 500)

    def tearDown(self):
        self.db.close()
        DBManager.database_dir = self.old_root
        self.tmp.cleanup()

    def customer(self, conn):
        return next(item for item in AccountingJournal.reconcile_subledgers(conn) if item['ledger_scope'] == 'customer')

    def movement(self, conn, key, delta, stored, user='holder'):
        """A wallet row written directly, as a faulty writer would."""
        return conn.execute(
            "INSERT INTO customer_wallet_ledger(source_key,user_id,source_type,source_account,currency_code,decimal_places,"
            "delta_minor_units,balance_minor_units,recorded_epoch) VALUES (?,?,'cash',?,'NWX',0,?,?,10)",
            (key, user, user, delta, stored)).lastrowid


class WalletBalanceChainTests(_Base):
    def test_a_wallet_without_a_baseline_is_checked_from_its_first_row(self):
        with self.db.atomic() as conn:
            conn.execute("UPDATE users SET cash_minor=cash_minor+25 WHERE user_id='holder'")
            clean = self.customer(conn)
            self.assertEqual((clean['status'], clean['balance_chain_gaps'], clean['balance_chain_baselined_rows']),
                             ('matched', 0, 0), clean)
            # Sums and live balance still agree; only the stored balance of the two rows is wrong.
            bad = self.movement(conn, 'bad-out', -5, 521)
            self.movement(conn, 'bad-back', 5, 525)
            broken = self.customer(conn)
        self.assertEqual((broken['status'], broken['balance_gaps'], broken['balance_chain_gaps']), ('mismatch', 0, 1), broken)
        self.assertEqual(broken['balance_chain_samples'], [{
            'entry_id': bad, 'user_id': 'holder', 'source_type': 'cash', 'source_account': 'holder', 'currency_code': 'NWX',
            'balance_minor_units': 521, 'running_minor_units': 520}])

    def test_rows_before_a_declared_baseline_are_accepted_and_later_breaks_are_not(self):
        with self.db.atomic() as conn:
            # A repeated opening row: the same balance recorded twice, as the old start-up seeding did.
            self.movement(conn, 'opening:cash:holder', 500, 500)
            self.assertEqual(self.customer(conn)['status'], 'mismatch')
            AccountingJournal.rebaseline_customer_wallets(conn, actor_id='admin', now=900, reason='repeated opening row')
            accepted = self.customer(conn)
            self.assertEqual((accepted['status'], accepted['balance_chain_gaps'], accepted['balance_chain_baselined_rows']),
                             ('matched', 0, 1), accepted)
            conn.execute("UPDATE users SET cash_minor=cash_minor+25 WHERE user_id='holder'")
            self.assertEqual(self.customer(conn)['status'], 'matched')
            self.movement(conn, 'bad-out', -5, 1)
            self.movement(conn, 'bad-back', 5, 525)
            broken = self.customer(conn)
        self.assertEqual((broken['status'], broken['balance_chain_gaps']), ('mismatch', 1), broken)

    def test_restarting_does_not_seed_a_second_opening_row(self):
        self.db.close()
        self.db = DatabaseManager()
        with self.db.atomic() as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM customer_wallet_ledger WHERE user_id='holder'").fetchone()[0], 1)


    def test_a_member_who_left_can_register_again_without_losing_the_first_wallet_row(self):
        class Bot:
            db = self.db
        with self.db.atomic() as conn:
            conn.execute("UPDATE users SET cash_minor=0 WHERE user_id='holder'")
            user = conn.execute("SELECT * FROM users WHERE user_id='holder'").fetchone()
            WithdrawalManager(Bot())._replace_id(conn, user, 'w-holder')
        self.db.users.create_user('holder', 'Holder', '낙원', 300)
        with self.db.atomic() as conn:
            check = self.customer(conn)
        self.assertEqual((check['status'], check['balance_gaps'], check['balance_chain_gaps']), ('matched', 0, 0), check)


class CountryCurrencyCashTests(_Base):
    def cash(self, conn, user):
        return int(conn.execute("SELECT cash_minor FROM users WHERE user_id=?", (user,)).fetchone()[0])

    def test_a_country_currency_or_precision_edit_scales_its_citizens_by_their_own_currency(self):
        with self.db.atomic() as conn:
            conn.execute("INSERT INTO country_currencies(nationality,currency_code) VALUES ('미국','USD')")
            # While another country uses a 2-decimal currency: repoint a country's currency, then edit its precision.
            conn.execute("UPDATE country_currencies SET currency_code='USD' WHERE nationality='낙원'")
            conn.execute("UPDATE country_currencies SET currency_code='NWX' WHERE nationality='낙원'")
            self.assertEqual(self.cash(conn, 'holder'), 500)
            conn.execute("UPDATE currencies SET decimal_places=1 WHERE code='NWX'")
            conn.execute("UPDATE currencies SET decimal_places=0 WHERE code='NWX'")
            self.assertEqual(self.cash(conn, 'holder'), 500)

    def test_admin_cannot_repoint_a_country_currency_while_its_citizens_hold_cash(self):
        self.db.users.create_user('boss', 'Boss', '낙원', 0)
        self.db.users.execute("UPDATE users SET role='admin' WHERE user_id='boss'")

        class Bot:
            db = self.db
        control = AdminControlManager(Bot())
        control.entity('boss', 'asset', 'create', 'CUR_EUR', '유로', '100', '1000000', {'exchange_id': 'FX', 'type': 'forex'})
        with self.assertRaisesRegex(ValueError, '국적 통화를 바꿀 수 없습니다'):
            control.entity('boss', 'currency', 'create', 'EUR', '유로', extra={'asset_code': 'CUR_EUR', 'nationality': '낙원'})
        with self.db.atomic() as conn:
            self.assertEqual(conn.execute("SELECT currency_code FROM country_currencies WHERE nationality='낙원'").fetchone()[0], 'NWX')


if __name__ == '__main__':
    unittest.main()
