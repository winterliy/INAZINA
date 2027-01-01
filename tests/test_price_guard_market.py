"""The price guard inside the market tick: a long-run anchor keeps automatic movement from wandering to the floor."""
import random
import statistics
import unittest
from unittest.mock import patch

import test_auto_target_market as base
from managers.stock_movement import StockActivity


class PriceGuardMarketTests(base.AutoTargetMarketTests):
    # reuse the fixture (temporary DBs, company CO at 1,000,000) without re-running the parent's own tests
    test_initial_target_is_persisted_and_duplicate_restart_keeps_the_cycle = None
    test_expired_cycle_draws_a_new_target_relative_to_the_then_current_quote = None
    test_price_reverts_toward_a_target_without_putting_target_drift_into_garch_shocks = None

    def anchor(self, code="CO"):
        row = self.db.system.execute_one("SELECT * FROM market_price_anchor WHERE asset_code = ?", (code,))
        return dict(row) if row else None

    def seed_anchor(self, value, code="CO"):
        self.db.system.execute(
            "INSERT INTO market_price_anchor (asset_code, anchor_price, updated_epoch) VALUES (?, ?, 1000) "
            "ON CONFLICT(asset_code) DO UPDATE SET anchor_price = excluded.anchor_price", (code, value))

    def run_ticks(self, count, start=1000):
        prices = []
        for epoch in range(start, start + count):
            self.factor(epoch)
            self.market.update_prices(now=epoch)
            prices.append(self.price())
        return prices

    def test_the_first_tick_starts_the_anchor_at_the_quote_and_it_then_follows_slowly(self):
        self.run_ticks(1)
        first = self.anchor()
        self.assertIsNotNone(first)
        self.assertAlmostEqual(first["anchor_price"], 1000000, delta=60000)
        prices = self.run_ticks(40, start=1001)
        later = self.anchor()["anchor_price"]
        self.assertLess(abs(later / first["anchor_price"] - 1), 0.01, "a 12 h half-life barely moves in 40 seconds")

    def test_a_price_far_below_a_remembered_anchor_cannot_fall_any_further(self):
        self.run_ticks(1)
        floor = self.price()
        self.seed_anchor(floor * 4)                       # the quote is 75% below where it has been
        guarded = self.run_ticks(60, start=1001)
        self.assertGreaterEqual(min(guarded), floor, "no step may go further down than where it already was")

    def test_without_the_guard_the_same_run_does_go_lower(self):
        self.db.system.set_setting("price_guard_enabled", "0")
        random.seed(20261002)
        self.run_ticks(1)
        floor = self.price()
        self.seed_anchor(floor * 4)
        free = self.run_ticks(60, start=1001)
        self.assertLess(min(free), floor, "control: the unguarded walk does dip below the start")

    def test_an_edited_price_restarts_the_anchor_instead_of_being_pulled_back(self):
        self.run_ticks(1)
        self.seed_anchor(4000000)
        self.db.companies.execute("UPDATE company SET share_price = 1500000 WHERE company_code = 'CO'")
        self.run_ticks(1, start=1001)
        self.assertAlmostEqual(self.anchor()["anchor_price"], 1500000, delta=100000)
        self.assertGreater(self.price(), 1000000)

    # ---- the 100-won floor -------------------------------------------------------------------------------------------------------------

    def set_price(self, value, code="CO"):
        self.db.companies.execute("UPDATE company SET share_price = ? WHERE company_code = ?", (value, code))

    def floor_events(self):
        return [dict(row) for row in self.db.system.execute("SELECT * FROM price_floor_events ORDER BY event_id")]

    def test_a_stock_below_100_is_lifted_to_100_and_the_console_is_told(self):
        self.set_price(40)
        self.run_ticks(1)
        self.assertEqual(self.price(), 100)
        events = self.floor_events()
        self.assertEqual(len(events), 1)
        self.assertEqual((events[0]["asset_code"], events[0]["to_price"]), ("CO", 100))
        self.assertEqual(events[0]["from_price"], 40)
        recent = self.market.recent_floor_actions()
        self.assertEqual(recent[0]["code"], "CO")
        self.assertEqual(recent[0]["to"], 100)
        self.assertLess(recent[0]["from"], 100)
        self.assertEqual(recent[0]["name"], "Company")

    def test_it_never_falls_below_100_afterwards_and_is_not_reported_again_each_second(self):
        self.set_price(60)
        prices = self.run_ticks(120)
        self.assertGreaterEqual(min(prices), 100)
        self.assertEqual(len(self.floor_events()), 1, "lifting once is one notice, however many ticks follow")

    def test_touching_the_floor_suspends_trading_and_notifies_admin_once(self):
        from functions.admin_access import BOOTSTRAP_ADMIN_IDS
        self.db.users.create_user("admin2", "Admin 2", "Nac", 0, role="admin")
        self.db.users.create_user("reader", "Reader", "Nac", 0)
        self.run_ticks(5)                                 # CO starts at 1,000,000
        self.assertEqual(self.floor_events(), [])
        self.set_price(100)
        self.market.update_prices(now=1006, volatility=0)
        self.run_ticks(3, start=1007)
        self.assertEqual(self.db.companies.get_company("CO")["trading_status"], "suspended")
        self.assertEqual(self.price(), 100)
        self.assertEqual(len(self.floor_events()), 1)
        with self.db.readonly() as conn:
            recipients = [r[0] for r in conn.execute(
                "SELECT user_id FROM notifications WHERE kind='stock_floor_halt' AND discord_sent_epoch IS NULL"
            )]
            self.assertCountEqual(recipients, BOOTSTRAP_ADMIN_IDS | {"admin", "admin2"})
        self.assertIsNone(self.state())
        self.assertIsNone(self.target())
        self.assertIsNone(self.anchor())
        from managers.market_session_manager import MarketSessionManager
        self.assertIn("거래중지", MarketSessionManager(self.db).trading_error(asset_code="CO", now=1010))

    def test_failed_alert_rolls_back_the_whole_halt(self):
        self.set_price(99)
        with patch("managers.notification_manager.NotificationManager.add", side_effect=RuntimeError("alert")):
            with self.assertRaisesRegex(RuntimeError, "alert"):
                self.market.update_prices(now=1000)
        self.assertEqual(self.price(), 99)
        self.assertEqual(self.db.companies.get_company("CO")["trading_status"], "active")
        self.assertEqual(self.floor_events(), [])
        self.assertFalse(self.db.assets.execute("SELECT * FROM market_price_history WHERE asset_code='CO'"))
        self.market.update_prices(now=1000)
        self.assertEqual(len(self.floor_events()), 1)

    def test_foreign_stock_does_not_use_the_won_floor(self):
        self.db.currency.execute("INSERT INTO currencies(code,name,reference_rate) VALUES ('AAA','Foreign','10')")
        self.db.companies.execute("UPDATE company SET quote_currency='AAA' WHERE company_code='CO'")
        self.set_price(50)
        self.market.update_prices(volatility=0, now=1000)
        self.assertEqual(self.price(), 50)
        self.assertEqual(self.db.companies.get_company("CO")["trading_status"], "active")
        self.assertEqual(self.floor_events(), [])

    def test_standalone_stocks_halt_without_affecting_commodities_or_non_stock_companies(self):
        from types import SimpleNamespace
        from managers.admin_control_manager import AdminControlManager
        from managers.market_session_manager import MarketSessionManager
        self.db.assets.register_asset("ST", "Stock", "EX", 95, "주식")
        self.db.assets.register_asset("AU", "Gold", "EX", 95, "commodity_spot")
        self.db.companies.execute(
            "UPDATE company SET legal_form='limited_company',ownership_unit='capital_interest',share_price=1 "
            "WHERE company_code='CO'")
        self.market.update_prices(volatility=0, now=1000)
        self.assertEqual(self.db.assets.get_asset_info("ST")["status"], "suspended")
        self.assertEqual(self.db.assets.get_asset_info("ST")["price"], 100)
        self.assertEqual(self.db.assets.get_asset_info("AU")["price"], 95)
        self.assertEqual(self.price(), 1)
        self.assertEqual(self.db.companies.get_company("CO")["trading_status"], "active")
        self.assertEqual([row["asset_code"] for row in self.floor_events()], ["ST"])
        session = MarketSessionManager(self.db)
        self.assertIn("거래중지", session.trading_error(asset_code="ST", now=1001))
        control = AdminControlManager(SimpleNamespace(db=self.db))
        with self.assertRaisesRegex(ValueError, "100원"):
            control.entity("admin", "asset", "restore", "ST")
        control.entity("admin", "asset", "edit", "ST", price="150")
        control.entity("admin", "asset", "restore", "ST")
        self.assertIsNone(session.trading_error(asset_code="ST", now=1002))

    def test_custom_support_is_separate_from_the_100_won_halt(self):
        self.db.system.set_setting("price_floor_won", "250")
        self.set_price(200)
        self.market.update_prices(volatility=0, now=1000)
        self.assertEqual(self.price(), 250)
        self.assertEqual(self.db.companies.get_company("CO")["trading_status"], "active")
        self.set_price(99)
        self.market.update_prices(volatility=0, now=1001)
        self.assertEqual(self.price(), 100)
        self.assertEqual(self.db.companies.get_company("CO")["trading_status"], "suspended")

    def test_activity_holds_once_per_bucket_and_allows_signed_jumps(self):
        self.db.system.execute("DELETE FROM settings WHERE key='stock_movement_enabled'")
        self.db.system.set_setting("garch_step_seconds", "5")
        self.db.system.set_setting("auto_target_range_percent", "0")
        self.seed_target(target=1000000, end=1005)
        self.run_ticks(1)
        start = self.price()
        with patch("managers.market_manager.stock_activity", side_effect=[
                StockActivity(False, .7, 0), StockActivity(True, 1.2, .04),
                StockActivity(True, 1.2, -.04)]) as activity:
            self.run_ticks(1, 1005)
            self.assertEqual(self.price(), start)
            self.assertEqual(self.state()["last_epoch"], 1005)
            self.assertEqual(self.target()["start_epoch"], 1005)
            base.MarketManager(self.db).update_prices(now=1009)
            self.assertEqual(self.price(), start)
            self.assertEqual(activity.call_count, 1)
            self.run_ticks(1, 1010)
            top = self.price()
            self.assertTrue(start * 1.03 < top <= start * 1.05)
            self.run_ticks(1, 1015)
            self.assertTrue(top * .95 <= self.price() < top * .97)

    def test_seeded_stock_path_has_bursts_without_persistent_return_direction(self):
        from managers.stochastic_price_engine import standardized_shock
        # Exercise the normal engine on one in-memory batch, with no writes or sleeps.
        with self.db.readonly() as conn:
            batch = self.market._load_tick(conn, 10000)
        random.seed(77)
        price, returns = 100000, []
        self.market._tick.batch = batch
        try:
            for epoch in range(10000, 30000):
                batch["factor"] = {"last_epoch": epoch, "current_factor": standardized_shock(random, 6)}
                quote = self.market._stochastic_price(None, "CO", price, epoch, {}, .30, "flat", [], stock=True)
                returns.append(quote / price - 1)
                price = quote
        finally:
            self.market._tick.batch = None
        sizes = list(map(abs, returns))
        self.assertTrue(.10 < returns.count(0) / len(returns) < .45)
        self.assertLess(abs(statistics.correlation(returns[:-1], returns[1:])), .05)
        self.assertGreater(statistics.correlation(sizes[:-1], sizes[1:]), .05)
        self.assertLess(sum(.01998 < r < .02002 for r in sizes), len(returns) * .01)
        self.assertGreater(max(returns), .021)
        self.assertLess(min(returns), -.021)
        self.assertLessEqual(max(sizes), .0501)

    def test_a_crash_is_halted_before_another_tick_can_rebound(self):
        self.db.system.set_setting("stock_movement_enabled", "1")
        self.db.system.set_setting("price_guard_enabled", "0")
        self.set_price(102)
        with patch("managers.market_manager.stock_activity", return_value=StockActivity(True, 1, -.04)):
            self.run_ticks(1)
        self.assertEqual(self.price(), 100)
        self.assertEqual(self.db.companies.get_company("CO")["trading_status"], "suspended")
        self.assertIsNone(self.target())
        self.assertIsNone(self.anchor())
        self.assertIsNone(self.state())
        self.assertEqual(self.db.assets.execute_one(
            "SELECT price FROM market_price_history WHERE asset_code='CO' AND recorded_epoch=1000")[0], 100)

    def test_the_100_won_halt_remains_when_the_configurable_floor_is_disabled(self):
        self.db.system.set_setting("price_floor_won", "0")
        self.set_price(40)
        self.run_ticks(1)
        self.assertEqual(self.price(), 100)
        self.assertEqual(len(self.floor_events()), 1)

    def test_regular_stock_movement_has_bounded_ticks(self):
        self.db.system.set_setting("price_floor_won", "0")
        self.db.system.set_setting("price_guard_enabled", "0")
        self.run_ticks(1)
        self.set_price(1000000)
        self.factor(1001, -100)
        self.market.update_prices(volatility=1, now=1001)
        self.assertEqual(self.price(), 980000)

    def test_stock_moves_gradually_toward_financial_value(self):
        self.db.system.set_setting("auto_target_enabled", "0")
        self.market.replace_stock_values({"CO": 2000000})
        self.run_ticks(1)
        self.assertGreater(self.price(), 1000000)
        self.assertLess(self.price(), 1001000)
        self.market.replace_stock_values({"CO": 500000})
        prior = self.price()
        self.run_ticks(1, start=1001)
        self.assertLess(self.price(), prior)

    def test_a_fixed_stock_is_also_lifted_once_but_not_moved_afterwards(self):
        self.db.companies.execute("UPDATE company SET is_fixed = 1 WHERE company_code = 'CO'")
        self.set_price(30)
        self.run_ticks(3)
        self.assertEqual(self.price(), 100)
        self.assertEqual(len(self.floor_events()), 1)

    # The floor also applies during administrator events.

    def test_an_event_that_hits_the_floor_also_suspends_and_ends_the_event(self):
        from managers.admin_manager import AdminManager
        self.db.users.create_user("admin", "Admin", "Nac", 1000000, role="admin")
        self.set_price(110)
        self.assertTrue(AdminManager(self.db).create_market_event("admin", "bad", 70, "CO", 60, now=1000, target_price=30)[0])
        self.factor(1000)
        self.market.update_prices(volatility=0, now=1030)
        self.assertEqual(self.price(), 100)
        self.assertEqual(self.db.companies.get_company("CO")["trading_status"], "suspended")
        self.assertEqual(len(self.floor_events()), 1)
        self.factor(1060)
        self.market.update_prices(volatility=0, now=1060)
        self.assertEqual(self.price(), 100)
        self.factor(1061)
        self.market.update_prices(volatility=0, now=1061)
        self.assertEqual(self.price(), 100, "afterwards the floor applies as before")
        self.assertEqual(len(self.floor_events()), 1)

    def test_a_stock_without_an_event_is_still_lifted_while_another_stock_has_one(self):
        from managers.admin_manager import AdminManager
        self.db.users.create_user("admin", "Admin", "Nac", 1000000, role="admin")
        self.db.companies.create_company("OTHER", "Other", "Industry", 100000, 1000, 100, "admin", "EX")
        self.set_price(110)
        self.set_price(40, "OTHER")
        self.assertTrue(AdminManager(self.db).create_market_event("admin", "bad", 70, "CO", 60, now=1000, target_price=30)[0])
        self.factor(1030)
        self.market.update_prices(volatility=0, now=1030)
        self.assertEqual(self.price(), 100)
        other = self.db.companies.get_company("OTHER")["share_price"]
        self.assertEqual(other, 100)
        self.assertEqual({e["asset_code"] for e in self.floor_events()}, {"CO", "OTHER"})


if __name__ == "__main__":
    unittest.main()
