import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from database import DatabaseManager
from database.db_manager import DBManager
from web_api import shop


class ShopTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        old = DBManager.database_dir
        self.addCleanup(setattr, DBManager, "database_dir", old)
        DBManager.database_dir = Path(tmp.name)
        self.db = DatabaseManager()
        self.addCleanup(self.db.close)
        for name in ("one", "two"):
            self.db.users.create_user(name, name, "낙원", 10000)
        with self.db.atomic() as db:
            self.seller = shop.Money.user_treasury_id(db, "one")
        self.p = {
            "name": "검",
            "category": "무기",
            "seller": self.seller,
            "kind": "item",
            "mode": "normal",
            "price": 100,
            "stock": 2,
            "buyback": 70,
            "target": 1,
            "sensitivity": 1000,
            "supply": "limited",
            "delivery": "both",
            "bonus": "none",
            "rules": [{"cost": 5, "success": 10000}],
        }

    def call(self, action, name="one", **data):
        with self.db.atomic() as db:
            user = {"userId": name, "nickname": name, "role": "admin" if name == "admin" else "user"}
            return shop.run(db, user, dict(action=action, requestId=shop.uid(), **data))

    def create(self, **changes):
        existing = {x["id"] for x in self.call("view")["products"]}
        self.call("save", "admin", product=self.p | changes)
        return next(x for x in self.call("view")["products"] if x["id"] not in existing)

    def buy(self, p):
        existing = {x["id"] for x in self.call("view")["assets"]}
        self.call("buy", id=p["id"], version=p["version"])
        return next(x["id"] for x in self.call("view")["assets"] if x["id"] not in existing)

    def test_trade(self):
        p = self.create()
        key = self.buy(p)
        self.call("enhance", id=key, level=0, version=p["version"])
        self.call("list", id=key, price=175)
        with self.assertRaises(ValueError):
            self.call("take", "two", id=key, level=1, price=1, version=p["version"])
        self.call("take", "two", id=key, level=1, price=175, version=p["version"])
        self.assertEqual(self.call("view")["assets"], [])
        self.assertEqual(self.call("view", "two")["assets"][0]["level"], 1)
        with self.db.atomic() as db:
            self.assertEqual(shop.Money.balance(db, "one", shop.Money.base_currency(db)), 10070 * shop.SCALE)

    def test_ownership_and_price(self):
        with self.assertRaises(ValueError):
            self.call("save", product=self.p)
        p = self.create(kind="land")
        key = self.buy(p)
        with self.assertRaises(ValueError):
            self.buy(p)
        with self.assertRaises(ValueError):
            self.call("list", id=key, price=10)
        self.call("sellEstate", id=key, version=p["version"])
        self.buy(p)

    def test_clock(self):
        p = self.create(supply="auto", restock=2)
        with self.db.atomic() as db:
            shop.tick(db, 4)
            shop.tick(db, 5)
            shop.tick(db, 5)
        current = self.call("view")["products"][0]
        self.assertEqual((current["price"], current["stock"]), (90, 4))
        with self.assertRaises(ValueError):
            self.buy(p)

    def test_rollback(self):
        p = self.create()
        with (
            patch.object(shop.Money, "treasury_receive", side_effect=ValueError("test")),
            self.assertRaises(ValueError),
        ):
            self.buy(p)
        self.assertFalse(self.call("view")["assets"])
        with self.db.atomic() as db:
            self.assertEqual(shop.Money.balance(db, "one", shop.Money.base_currency(db)), 10000 * shop.SCALE)

    def link(self, name):
        from web_api.shop_game import handle

        code = self.call("link", name)["message"].split()[-2]
        player = shop.uid()
        with self.db.atomic() as db:
            handle(db, {"action": "link", "code": code, "player": player})
        return player

    def game(self, player, action, **args):
        from web_api.shop_game import handle

        payload = {"action": action, "player": player, "requestId": shop.uid()} | args
        with self.db.atomic() as db:
            return handle(db, payload)

    def test_exchange_and_claim(self):
        one, two = self.link("one"), self.link("two")
        p = self.create(delivery="npc")
        key = self.buy(p)
        with self.assertRaises(ValueError):
            self.game(one, "claim", id=key, via="locker")
        self.game(one, "exchange", other=two, give=[key], receive=[], levels={key: 0})
        with self.assertRaises(ValueError):
            self.game(one, "claim", id=key, via="npc")
        self.game(two, "claim", id=key, via="npc")
        with self.assertRaises(ValueError):
            self.game(two, "claim", id=key, via="npc")
        self.game(two, "return", id=key)
        land = self.create(kind="land")
        with self.assertRaises(ValueError):
            self.game(two, "buy", id=land["id"], version=land["version"])

    def test_rhythm_and_protection(self):
        p = self.create(mode="rhythm", rules=[{"window": 100, "breakChance": 10000}])
        key = self.buy(p)
        guard = self.buy(self.create(mode="none", bonus="protect"))
        fields = {"id": key, "level": 0, "version": p["version"], "bonus": guard}
        self.call("start", **fields)
        self.call("enhance", **fields)
        self.assertEqual([a["id"] for a in self.call("view")["assets"]], [key])
        fields.pop("bonus")
        with patch("web_api.shop.time.time", return_value=1800000000) as clock:
            self.call("start", **fields)
            for i in range(1, 5):
                clock.return_value = 1800000000 + i
                self.call("enhance", **fields)
        self.assertEqual(self.call("view")["assets"][0]["level"], 1)

    def test_death_and_public_resale(self):
        self.db.system.execute(
            "INSERT OR IGNORE INTO market_exchanges(exchange_id,status,updated_epoch,trading_halted,nationality) "
            "VALUES ('INZ','open',0,0,'낙원')"
        )
        self.db.companies.create_company("CO", "회사", "게임", 10000, 100, 100, "one", "INZ")
        self.call("agency", "admin", treasury=self.seller, company="issuer:CO")
        player = self.link("one")
        p = self.create(mc="STONE", vanilla=True)
        key = self.buy(p)
        self.game(player, "claim", id=key, via="locker")
        args = {"items": [{"id": key, "count": 1}, {"mc": "STONE", "count": 2}], "requestId": shop.uid()}
        self.game(player, "death", **args)
        self.game(player, "death", **args)
        self.assertEqual(len(self.call("view")["assets"]), 3)
        self.call("take", "two", id=key, level=0, price=100, version=p["version"])
        with self.db.atomic() as db:
            self.assertEqual(shop.Money.balance(db, "one", shop.Money.base_currency(db)), 10110 * shop.SCALE)
            self.assertEqual(
                db.execute("SELECT SUM(amount) FROM financial_lines WHERE account='revenue'").fetchone()[0],
                -100,
            )

    def test_claim_timeout_and_stale_retry(self):
        player = self.link("one")
        key = self.buy(self.create())
        first = shop.uid()
        self.game(player, "claim", id=key, via="locker", requestId=first)
        self.game(player, "recover", id=key, claim=first)
        self.assertEqual(self.call("view")["assets"][0]["state"], "stored")
        late = shop.uid()
        self.game(player, "recover", id=key, claim=late)
        self.game(player, "claim", id=key, via="locker", requestId=late)
        self.assertEqual(self.call("view")["assets"][0]["state"], "stored")
        self.game(player, "claim", id=key, via="locker")
        self.game(player, "recover", id=key, claim=first)
        self.assertEqual(self.call("view")["assets"][0]["state"], "game")

    def test_stock_edit_conflict(self):
        p = self.create()
        self.buy(p)
        with self.assertRaises(ValueError):
            self.call("save", "admin", product=p)
        self.assertEqual(self.call("view")["products"][0]["stock"], 1)

    def test_announcement_permissions(self):
        one, two = self.link("one"), self.link("two")
        self.call("prefs", "two", publish=1, listen=0)
        p = self.create()
        key = self.buy(p)
        self.call("enhance", id=key, level=0, version=p["version"])
        with patch("web_api.shop_game.time.time", return_value=int(shop.time.time()) + 2):
            result = self.game(one, "day", day=42, since=1)
        from uuid import UUID

        self.assertEqual(result["listeners"], [str(UUID(one))])
        self.assertNotIn(str(UUID(two)), result["listeners"])
        self.assertEqual(len(result["messages"]), 1)
        self.call("prefs", publish=0, listen=1)
        self.call("enhance", id=self.buy(p), level=0, version=p["version"])
        self.assertEqual(len(self.call("view")["news"]), 1)
