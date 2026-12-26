"""M7: bankruptcy and the recovery waterfall (loans already charged off share the dividend) and the overdraft draw block.
Both switches are per country and off by default."""
import json
import unittest
from unittest.mock import patch

import test_account_kinds as kinds
import test_inazina as fixtures
from managers import insolvency_manager, recovery_waterfall_posting
from managers.bank_journal import BankJournal
from managers.credit_risk_manager import CreditRiskManager
from managers.insolvency_manager import InsolvencyManager, set_policy


class DividendTests(unittest.TestCase):
    setUp = fixtures.InazinaTests.setUp
    tearDown = fixtures.InazinaTests.tearDown

    def prepare(self, on):
        """NAKWON member with 250 cash, 100 exempt, a live loan of 200 (BankLive) and a charged-off loan of 100 (BankOld)."""
        self.db.users.create_user("debtor", "Debtor", "낙원", 250)
        for code, issuer in (("LLIVE", "BankLive"), ("LOLD", "BankOld")):
            self.db.products.execute("INSERT INTO liability(product_code,name,interest_rate,loan_limit,maturity_days,interest_cycle,min_credit_score,issuer,"
                                     "quote_currency) VALUES (?,?,5,1000,365,86400,0,?,'NWX')", (code, code, issuer))
        self.loans = {}
        for code, balance, status in (("LLIVE", 200, "active"), ("LOLD", 100, "defaulted")):
            self.db.accounts.execute("INSERT INTO loans(user_id,product_code,principal,outstanding_balance,status,created_at,collection_status,quote_currency,"
                                     "last_payment_epoch) VALUES ('debtor',?,?,?,?,datetime('now'),?,'NWX',CAST(strftime('%s','now') AS INTEGER))",
                                     (code, balance, balance, status, "defaulted" if status == "defaulted" else "current"))
            self.loans[code] = self.db.accounts.execute_one("SELECT loan_id FROM loans WHERE product_code=?", (code,))[0]
        with self.db.atomic() as conn:
            CreditRiskManager.charge_off_loan(conn, loan_id=self.loans["LOLD"], event_key="old", actor_id="admin")
            values = {"exempt_amount": 100}
            if on:
                values["chargeoff_dividend_mode"] = True
            set_policy(conn, "admin", "낙원", values)

    def approve(self):
        return InsolvencyManager(self.bot).approve("admin", {"filing_id": 7, "user_id": "debtor", "kind": "bankruptcy"})

    def state(self):
        with self.db.atomic() as conn:
            insolvency_manager.ensure_tables(conn)
            recovery_waterfall_posting.ensure_tables(conn)
            old = conn.execute("SELECT charged_off_balance_minor_units FROM loans WHERE loan_id=?", (self.loans["LOLD"],)).fetchone()[0]
            cash = conn.execute("SELECT cash_minor FROM users WHERE user_id='debtor'").fetchone()[0]
            case = conn.execute("SELECT paid_units,detail FROM insolvency_cases WHERE filing_id=7").fetchone()
            events = conn.execute("SELECT COUNT(*) FROM recovery_waterfall_events").fetchone()[0]
            records = [dict(r) for r in conn.execute("SELECT * FROM insolvency_dividends").fetchall()]
            self.assertEqual(recovery_waterfall_posting.reconcile(conn), [])
            self.assertEqual({r["status"] for r in BankJournal.reconcile_charged_off_balances(conn, "BankOld")}, {"matched"})
        return old, cash, case, events, records

    def test_off_by_default_the_charged_off_loan_gets_nothing_as_before(self):
        self.prepare(on=False)
        message = self.approve()
        old, cash, case, events, records = self.state()
        self.assertEqual((old, cash, case["paid_units"], events, records), (100, 100, 150 * 1000000, 0, []))
        self.assertNotIn("chargeoffDividend", json.loads(case["detail"]))
        self.assertNotIn("상각 채권", message)

    def test_on_the_two_sides_share_pro_rata_and_are_recorded_once(self):
        self.prepare(on=True)
        message = self.approve()
        old, cash, case, events, records = self.state()
        # 150 to distribute over claims of 200 (live) and 100 (charged off): 100 and 50.
        self.assertEqual((old, cash, case["paid_units"], events), (50, 100, 150 * 1000000, 1))
        self.assertEqual(json.loads(case["detail"])["chargeoffDividend"], 50 * 1000000)
        self.assertEqual([(r["distributable_minor_units"], r["live_claim_minor_units"], r["chargeoff_claim_minor_units"], r["chargeoff_paid_minor_units"],
                           r["waterfall_event_key"]) for r in records], [(150, 200, 100, 50, "court:7:dividend")])
        self.assertIn("상각 채권 배당 50", message)
        with self.assertRaises(ValueError):
            self.approve()
        with self.assertRaisesRegex(Exception, "append-only"), self.db.atomic() as conn:
            conn.execute("UPDATE insolvency_dividends SET chargeoff_paid_minor_units=0")

    def test_a_failure_after_the_dividend_retries_without_paying_it_twice(self):
        self.prepare(on=True)
        with patch.object(InsolvencyManager, "_discharge_all", side_effect=RuntimeError("boom")), self.assertRaises(RuntimeError):
            self.approve()
        self.approve()
        old, cash, case, events, records = self.state()
        self.assertEqual((old, cash, case["paid_units"], events, len(records)), (50, 100, 50 * 1000000, 1, 1))

    def test_a_debt_above_two_thousand_can_be_recorded(self):
        # SCALE units (10^6) of an ordinary loan do not fit in a 32-bit column.
        self.prepare(on=False)
        self.db.accounts.execute("UPDATE loans SET principal=50000,outstanding_balance=50000 WHERE product_code='LLIVE'")
        self.approve()
        self.assertEqual(self.db.accounts.execute_one("SELECT debt_units FROM insolvency_cases WHERE filing_id=7")[0], 50000 * 1000000)

    def test_a_due_rehabilitation_instalment_is_collected(self):
        self.prepare(on=False)
        InsolvencyManager(self.bot).approve("admin", {"filing_id": 8, "user_id": "debtor", "kind": "rehabilitation", "weeks": 20})
        self.db.accounts.execute("UPDATE insolvency_cases SET next_due_epoch=1")
        self.assertEqual([n["event"] for n in InsolvencyManager(self.bot).process_due()], ["paid"])
        self.assertEqual(self.db.accounts.execute_one("SELECT weeks_paid FROM insolvency_cases WHERE filing_id=8")[0], 1)

    def test_too_many_charged_off_loans_are_refused_before_anything_is_touched(self):
        self.prepare(on=True)
        for index in range(50):
            self.db.accounts.execute("INSERT INTO loans(user_id,product_code,principal,outstanding_balance,status,quote_currency,charged_off_balance,charged_off_balance_minor_units) "
                                     "VALUES ('debtor',?,1,0,'charged_off','NWX',1,1)", (f"OLD{index}",))
        with patch.object(InsolvencyManager, "_approve_bankruptcy") as run, self.assertRaisesRegex(ValueError, "50건"):
            self.approve()
        run.assert_not_called()

    def test_recovery_amounts_above_32_bits_are_stored(self):
        from managers import guarantor_recovery
        with self.db.atomic() as conn:
            recovery_waterfall_posting.ensure_tables(conn)
            guarantor_recovery.ensure_tables(conn)
            conn.execute("INSERT INTO recovery_waterfall_events VALUES ('big-key-1','u','NWX',5000000000,5000000000,'[]','{}','a',1)")
            conn.execute("INSERT INTO loan_guarantees(loan_id,guarantor_user_id,currency_code,max_minor_units,created_by,created_epoch) "
                         "VALUES (1,'g','NWX',5000000000,'a',1)")
            conn.execute("INSERT INTO loan_guarantor_payments VALUES ('big-key-2',1,1,'g',5000000000,'a',1)")

    def test_a_failed_posting_leaves_no_record_and_no_debit(self):
        self.prepare(on=True)
        with patch("managers.recovery_waterfall_posting.record_funded_recovery", side_effect=RuntimeError("leg")), self.assertRaises(RuntimeError):
            self.approve()
        old, cash, case, events, records = self.state()
        self.assertEqual((old, cash, case, events, records), (100, 250, None, 0, []))


class OverdraftBlockTests(unittest.TestCase):
    setUp = fixtures.InazinaTests.setUp
    tearDown = fixtures.InazinaTests.tearDown
    seed = fixtures.InazinaTests.seed
    SAVING = kinds.AccountKindRuleTests.SAVING
    product = kinds.AccountKindRuleTests.product
    open = kinds.AccountKindRuleTests.open
    pay = kinds.AccountKindRuleTests.pay

    def test_draws_are_blocked_only_when_switched_on_and_under_a_loan_ban(self):
        self.seed()
        self.product('OD1', 'combined', terms={'overdraft_limit': 1000, 'min_credit_score': 0})
        number = self.open('OD1', 100)
        with self.db.atomic() as conn:
            insolvency_manager.ensure_tables(conn)
            conn.execute("INSERT INTO insolvency_restrictions(user_id,loan_ban_until) VALUES ('citizen',2000000000)")
        self.assertTrue(self.pay('treasury', 200, source=number)[0], 'switch off: the old behaviour')
        with self.db.atomic() as conn:
            set_policy(conn, "admin", "낙원", {"block_overdraft_draw": True})
            self.assertFalse(conn.execute("SELECT COUNT(*) FROM insolvency_policies").fetchone()[0], 'a switch alone adds no policy row')
            with self.assertRaises(ValueError):
                set_policy(conn, "admin", "낙원", {"block_overdraft_draw": "yes"})
        self.assertFalse(self.pay('treasury', 50, source=number)[0])
        with self.db.atomic() as conn:
            conn.execute("UPDATE insolvency_restrictions SET loan_ban_until=0")
        self.assertTrue(self.pay('treasury', 50, source=number)[0], 'no ban: draws work')
