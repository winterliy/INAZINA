"""Progressive brackets, same-year loss netting, carryforward and the year-end refund."""
import tempfile
import unittest
from unittest import mock
from datetime import datetime
from decimal import Decimal
from pathlib import Path

from database import DatabaseManager
from database.db_manager import DBManager
from managers import tax_engine as engine
from managers.user_manager import UserManager

BRACKETS = [{"upto": 1000, "rate": 10}, {"upto": None, "rate": 20}]


def at(year, month=6):
    return datetime(year, month, 1, tzinfo=engine.KST).timestamp()


class TaxEngineTests(unittest.TestCase):
    def setUp(self):
        self.old_root = DBManager.database_dir
        self.tmp = tempfile.TemporaryDirectory()
        DBManager.database_dir = Path(self.tmp.name)
        self.db = DatabaseManager()
        self.db.users.create_user('u', '시민', '낙원', 1000000)
        self.db.users.create_user('v', '시민2', '낙원', 0)

    def tearDown(self):
        self.db.close()
        DBManager.database_dir = self.old_root
        self.tmp.cleanup()

    def schedule(self, source, now=1, **values):
        with self.db.atomic() as conn:
            engine.save_schedule(conn, '낙원', source, actor='admin', now=now, **values)

    def tax(self, amount, source='stock_sale_gain', year=2027, record=True, user='u', month=6):
        with self.db.atomic() as conn:
            return engine.assess(conn, user, source, Decimal(amount), now=at(year, month), record=record).tax

    def test_progressive_brackets_accumulate_over_the_year(self):
        self.schedule('stock_sale_gain', method='progressive', brackets=BRACKETS)
        self.assertEqual(self.tax(600), 60)
        self.assertEqual(self.tax(600), 40 + 40)   # 400 at 10%, 200 at 20%
        self.assertEqual(self.tax(100, year=2028), 10)

    def test_a_loss_is_netted_and_the_regained_amount_is_not_taxed_twice(self):
        self.schedule('stock_sale_gain', method='flat', rate=10)
        self.assertEqual(self.tax(1000), 100)
        self.assertEqual(self.tax(-500), 0)
        self.assertEqual(self.tax(500), 0)
        self.assertEqual(self.tax(100), 10)

    def test_losses_do_not_offset_interest(self):
        self.schedule('saving_interest', method='flat', rate=10)
        self.assertEqual(self.tax(-500, source='saving_interest'), 0)
        self.assertEqual(self.tax(100, source='saving_interest'), 10)

    def test_losses_carry_forward_five_years_for_capital_and_not_for_gambling(self):
        self.schedule('stock_sale_gain', method='flat', rate=10)
        self.schedule('gambling_winnings', method='flat', rate=10)
        self.tax(-300, year=2027)
        self.tax(-300, source='gambling_winnings', year=2027)
        self.assertEqual(self.tax(500, year=2032), 20)
        self.assertEqual(self.tax(500, year=2033), 50)
        self.assertEqual(self.tax(500, source='gambling_winnings', year=2028), 50)

    def test_a_rate_change_is_not_applied_backwards(self):
        self.schedule('stock_sale_gain', method='flat', rate=10)
        self.assertEqual(self.tax(1000), 100)
        self.schedule('stock_sale_gain', method='flat', rate=30, now=at(2027, 7))
        self.assertEqual(self.tax(100, month=8), 30)

    def test_preview_records_nothing_and_a_scheduled_change_waits(self):
        self.schedule('stock_sale_gain', method='flat', rate=10)
        self.schedule('stock_sale_gain', method='flat', rate=50, now=at(2029))
        self.assertEqual(self.tax(1000, record=False), 100)
        self.assertEqual(self.tax(1000, record=False), 100)

    def test_without_a_schedule_the_country_rate_applies_as_before(self):
        with self.db.atomic() as conn:
            conn.execute("UPDATE country_currencies SET tax_percent=2.5 WHERE nationality='낙원'")
        self.assertEqual(self.tax(1000, source='lottery_winnings'), 25)

    def test_year_end_refunds_tax_paid_on_gains_later_lost(self):
        self.schedule('stock_sale_gain', method='flat', rate=10)
        self.tax(1000)
        self.tax(-400)
        with self.db.atomic() as conn:
            self.assertEqual(engine.settle_past_years(conn, now=at(2027, 12)), [])
            refunds = engine.settle_past_years(conn, now=at(2028, 1))
            self.assertEqual([(r['user_id'], r['refund']) for r in refunds], [('u', 40)])
            self.assertEqual(engine.settle_past_years(conn, now=at(2028, 2)), [])

    def test_a_lost_bet_is_netted_against_the_next_win_on_the_real_path(self):
        users = UserManager(self.db)
        with mock.patch('random.random', return_value=0.99):
            self.assertIn('꽝', users.gamble('u', 100)[1])
        with mock.patch('random.random', return_value=0.0):
            self.assertIn('당첨', users.gamble('u', 100)[1])
        row = self.db.tax.execute_one("SELECT SUM(tax_amount) FROM tax_transactions WHERE user_id='u'")
        self.assertEqual(Decimal(str(row[0] or 0)), 0)

    def test_a_reversed_dividend_leaves_the_year_once(self):
        self.schedule('special_dividend', method='progressive', brackets=BRACKETS)
        self.assertEqual(self.tax(1000, source='special_dividend'), 100)
        with self.db.atomic() as conn:
            conn.execute("INSERT INTO tax_transactions(user_id,source,gross_amount,tax_amount,net_amount,currency_code,created_at) "
                         "VALUES ('u','special_dividend_reversal:AAA',-1000,-100,-900,'NWX','2027-06-02 00:00:00')")
        self.assertEqual(self.tax(1000, source='special_dividend', month=7), 100)
        self.assertEqual(self.tax(100, source='special_dividend', month=8), 20)

    def test_bad_brackets_are_refused(self):
        for brackets in ([], [{"upto": 1000, "rate": 10}], [{"upto": None, "rate": 101}],
                         [{"upto": 100, "rate": 1}, {"upto": 50, "rate": 2}, {"upto": None, "rate": 3}]):
            with self.assertRaises(ValueError):
                self.schedule('stock_sale_gain', method='progressive', brackets=brackets)
