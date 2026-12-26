"""M7 한도대출: a 마이너스통장 with money still borrowed is never removed along with its debt (nationality change, withdrawal)."""
import unittest

import test_account_kinds as kinds
import test_inazina as fixtures
from managers.nationality_manager import NationalityManager
from managers.withdrawal_manager import WithdrawalManager


class OverdraftRemovalTests(unittest.TestCase):
    setUp = fixtures.InazinaTests.setUp
    tearDown = fixtures.InazinaTests.tearDown
    seed = fixtures.InazinaTests.seed
    SAVING = kinds.AccountKindRuleTests.SAVING
    product = kinds.AccountKindRuleTests.product
    open = kinds.AccountKindRuleTests.open
    pay = kinds.AccountKindRuleTests.pay

    def borrow(self):
        self.seed()
        self.product('OD1', 'combined', terms={'overdraft_limit': 1000, 'min_credit_score': 0})
        number = self.open('OD1', 100)
        ok, message = self.pay('treasury', 300, source=number)
        self.assertTrue(ok, message)
        return number

    def debt(self, number):
        return self.db.accounts.execute_one("SELECT overdraft_units FROM accounts WHERE account_number=?", (number,))[0]

    def test_withdrawal_and_nationality_change_are_refused_while_borrowed(self):
        number = self.borrow()
        with self.assertRaisesRegex(ValueError, '마이너스'):
            WithdrawalManager(self.bot).withdraw('citizen')
        with self.db.readonly() as conn:
            self.assertTrue(any('마이너스' in reason for reason in NationalityManager(self.bot).blockers(conn, 'citizen')))
        self.assertEqual(self.debt(number), 200 * 1000000, 'the account and its debt are still there')

    def test_a_repaid_account_no_longer_blocks(self):
        number = self.borrow()
        self.assertTrue(self.pay(number, 500)[0])
        self.bot.bank_mgr.process_account_kind_jobs()
        self.assertEqual(self.debt(number), 0)
        with self.db.readonly() as conn:
            self.assertEqual(NationalityManager(self.bot).blockers(conn, 'citizen'), [])
