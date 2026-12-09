"""CP, ST, CD, issued note and zero-coupon: plain corporate bonds told apart by ``bond_variant``."""
import unittest

import test_inazina as fixtures
from managers.admin_commands_manager import AdminCommandsManager
from managers.capital_markets_manager import CapitalMarketsManager


class BondVariantTests(unittest.TestCase):
    setUp = fixtures.InazinaTests.setUp
    tearDown = fixtures.InazinaTests.tearDown
    seed = fixtures.InazinaTests.seed

    TERMS = dict(issuer_code='INZST001', face_value=1000, annual_rate=3, maturity_days=90, exchange_id='BOND')

    def prepare(self):
        self.seed()
        self.bot.capital_markets = CapitalMarketsManager(self.db, self.bot.user_mgr, self.bot.order_book)

    def create(self, category, code, price=1000, supply=100, **extra):
        return self.bot.admin_control.entity('admin', category, 'create', code, code, price, supply,
                                             {**self.TERMS, **extra})

    def row(self, code):
        return self.db.assets.execute_one("SELECT bond_feature,bond_variant,product_type FROM investment WHERE product_code=?",
                                          (code,))

    def test_variants_are_plain_bonds_with_their_own_variant_and_are_located_by_it(self):
        self.prepare()
        for category, variant in (('cp', 'cp'), ('st', 'st'), ('zerocoupon', 'zero_coupon')):
            extra = {'annual_rate': 0, 'maturity_days': 365} if category == 'zerocoupon' else {}
            self.create(category, f'N_{category}', price=950 if category == 'zerocoupon' else 1000, **extra)
            self.assertEqual(tuple(self.row(f'N_{category}')), ('plain', variant, 'corporate_bond'))
        self.create('corporatebond', 'PLAIN1')
        self.assertIsNone(self.row('PLAIN1')['bond_variant'])
        commands = AdminCommandsManager(self.bot)
        with self.db.atomic() as conn:
            self.assertEqual(commands.locate(conn, 'N_cp')[0], 'cp')
            self.assertEqual(commands.locate(conn, 'N_st')[0], 'st')
            self.assertEqual(commands.locate(conn, 'N_zerocoupon')[0], 'zerocoupon')
            self.assertEqual(commands.locate(conn, 'PLAIN1')[0], 'corporatebond')

    def test_a_code_cannot_be_edited_through_another_variants_category(self):
        self.prepare()
        self.create('cp', 'N_cp')
        with self.assertRaisesRegex(ValueError, '카테고리'):
            self.bot.admin_control.entity('admin', 'st', 'edit', 'N_cp', '', '', '', {'annual_rate': 4})
        with self.assertRaisesRegex(ValueError, '카테고리'):
            self.bot.admin_control.entity('admin', 'corporatebond', 'edit', 'N_cp', '', '', '', {'annual_rate': 4})

    def test_maturity_caps_come_from_the_operator_policy(self):
        self.prepare()
        with self.assertRaisesRegex(ValueError, '365일 이하'):
            self.create('cp', 'N_cp', maturity_days=400)
        self.db.assets.execute("UPDATE product_rule_policy SET value=500 WHERE key='cp.max_maturity_days'")
        self.create('cp', 'N_cp', maturity_days=400)
        with self.assertRaisesRegex(ValueError, '365일 이하'):
            self.create('abcp', 'N_abcp', maturity_days=400, collateral_note='x')

    def test_zero_coupon_has_no_coupon_and_is_issued_at_a_discount(self):
        self.prepare()
        with self.assertRaisesRegex(ValueError, '이표'):
            self.create('zerocoupon', 'Z1', price=950, annual_rate=2, maturity_days=365)
        with self.assertRaisesRegex(ValueError, '액면'):
            self.create('zerocoupon', 'Z2', price=1100, annual_rate=0, maturity_days=365)

    def test_cd_is_issued_by_a_bank_only_and_within_its_maturity_range(self):
        self.prepare()
        with self.assertRaisesRegex(ValueError, '은행 법인'):
            self.create('cd', 'CD1', maturity_days=91)
        self.db.assets.execute("UPDATE company SET industry='은행' WHERE company_code='INZST001'")
        with self.assertRaisesRegex(ValueError, '30일 이상'):
            self.create('cd', 'CD2', maturity_days=10)
        self.create('cd', 'CD3', maturity_days=91)
        self.assertEqual(self.row('CD3')['bond_variant'], 'cd')

    def test_issued_note_total_is_capped_by_a_multiple_of_the_issuer_capital(self):
        self.prepare()
        capital = float(self.db.assets.execute_one("SELECT capital FROM company WHERE company_code='INZST001'")[0])
        self.db.assets.execute("UPDATE product_rule_policy SET value=2 WHERE key='issuednote.limit_equity_multiple'")
        supply = int(capital * 2 // 1000)
        self.create('issuednote', 'N1', supply=supply)
        with self.assertRaisesRegex(ValueError, '한도'):
            self.create('issuednote', 'N2', supply=1)
        self.db.assets.execute("UPDATE product_rule_policy SET value=0 WHERE key='issuednote.limit_equity_multiple'")
        self.create('issuednote', 'N2', supply=1)


if __name__ == '__main__':
    unittest.main()
