"""Shop transactions. The caller owns the connection and commits only on success."""

import json
import re
import secrets
import time
from uuid import uuid4

from managers.accounting_journal import AccountingJournal
from managers.company_account_manager import CompanyAccounts
from managers.compliance_manager import ComplianceManager
from managers.currency_manager import SCALE
from managers.currency_manager import CurrencyManager as Money
from managers.financial_manager import FinancialManager
from managers.shop_pricing import next_shop_price


def require(condition, message="요청 내용을 확인해주세요."):
    if not condition:
        raise ValueError(message)


def number(value, low=0, high=10**12):
    require(type(value) is int and low <= value <= high, f"{low}~{high} 사이의 정수가 필요합니다.")
    return value


def label(value, size=80):
    require(isinstance(value, str) and len(value.strip()) <= size)
    return value.strip()


def uid():
    return uuid4().hex


def encode(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def setup(db):
    if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='shop_claims'").fetchone():
        return
    for ddl in (
        "clock (id INTEGER PRIMARY KEY, day BIGINT NOT NULL)",
        "goods (id TEXT PRIMARY KEY, data TEXT NOT NULL)",
        "assets (id TEXT PRIMARY KEY, product TEXT NOT NULL, owner TEXT NOT NULL, state TEXT NOT NULL, level INTEGER NOT NULL, misses INTEGER NOT NULL, ask BIGINT NOT NULL)",
        "events (id TEXT PRIMARY KEY, actor TEXT NOT NULL, recipient TEXT NOT NULL, action TEXT NOT NULL, product TEXT NOT NULL, amount BIGINT NOT NULL, tax BIGINT NOT NULL, stamp BIGINT NOT NULL, detail TEXT NOT NULL)",
        "prefs (owner TEXT PRIMARY KEY, publish INTEGER NOT NULL, listen INTEGER NOT NULL)",
        "beats (owner TEXT PRIMARY KEY, asset TEXT NOT NULL, start_ms BIGINT NOT NULL, hits INTEGER NOT NULL, version TEXT NOT NULL)",
        "agencies (treasury TEXT PRIMARY KEY, company TEXT NOT NULL)",
        "claims (asset TEXT PRIMARY KEY, request_id TEXT UNIQUE NOT NULL)",
        "links (owner TEXT PRIMARY KEY, code TEXT UNIQUE, expires BIGINT NOT NULL, player TEXT UNIQUE)",
    ):
        db.execute("CREATE TABLE IF NOT EXISTS shop_" + ddl)
    db.execute("CREATE INDEX IF NOT EXISTS shop_announcements ON shop_events(action,stamp)")
    db.execute("CREATE INDEX IF NOT EXISTS shop_inventory ON shop_assets(owner,state)")
    db.execute("INSERT INTO shop_clock(id,day) VALUES(1,-1) ON CONFLICT(id) DO NOTHING")


def product(raw, old=None):
    require(isinstance(raw, dict))
    p = {
        k: label(raw.get(k, ""), limit)
        for k, limit in (
            ("name", 80),
            ("category", 48),
            ("description", 800),
            ("image", 512),
            ("seller", 80),
            ("kind", 16),
            ("mode", 16),
            ("material", 32),
            ("bonus", 16),
            ("region", 80),
            ("supply", 16),
            ("delivery", 16),
        )
    }
    p["mc"] = label(raw.get("mc", "PAPER"), 64).upper()
    require(re.fullmatch("[A-Z0-9_]+", p["mc"]) and p["mc"] != "AIR", "게임 아이템 코드를 확인해주세요.")
    p["vanilla"] = raw.get("vanilla") is True
    require(p["name"] and p["category"] and p["seller"], "상품명, 카테고리, 판매자를 지정해주세요.")
    require(not p["image"] or p["image"].startswith("https://"), "이미지 주소는 HTTPS만 지원합니다.")
    require(p["kind"] in ("item", "land", "building", "web"))
    require(p["mode"] in ("none", "normal", "rhythm"))
    require(p["supply"] in ("limited", "auto", "unlimited"))
    require(p["delivery"] in ("both", "locker", "npc"))
    require(p["bonus"] in ("none", "protect", "add", "multiply"))
    for key, default, low, high in (
        ("price", 0, 1, 10**12),
        ("buyback", 0, 0, 10**12),
        ("stock", 1, 0, 10**8),
        ("restock", 0, 0, 10**8),
        ("interval", 1, 1, 36500),
        ("target", 10, 1, 10**8),
        ("floor", 1, 1, 10**12),
        ("ceiling", 10**12, 1, 10**12),
        ("sensitivity", 0, 0, 10000),
        ("tax", 0, 0, 10000),
        ("boost", 0, 0, 10000),
        ("area", 0, 0, 10**8),
        ("announce", 1, 1, 100),
    ):
        p[key] = number(raw.get(key, default), low, high)
    require(p["floor"] <= p["price"] <= p["ceiling"], "가격이 상·하한을 벗어났습니다.")
    p["rules"] = []
    if p["mode"] != "none":
        rules = raw.get("rules")
        require(isinstance(rules, list) and 1 <= len(rules) <= 100)
        for r in rules:
            require(isinstance(r, dict))
            rule = {
                k: number(r.get(k, 0), 0, limit)
                for k, limit in (
                    ("cost", 10**12),
                    ("count", 100),
                    ("success", 10000),
                    ("breakChance", 10000),
                    ("drop", 100),
                    ("pity", 10000),
                    ("step", 10000),
                    ("window", 400),
                )
            }
            require(p["mode"] == "rhythm" or rule["success"] + rule["breakChance"] <= 10000)
            require(not rule["count"] or p["material"], "강화 재료 상품을 선택해주세요.")
            require(p["mode"] != "rhythm" or rule["window"] >= 50)
            p["rules"].append(rule)
    if old:
        require(
            old["stock"] == raw.get("originalStock", old["stock"]),
            "판매 이후 재고가 바뀌었습니다. 다시 불러와주세요.",
        )
        require(old["version"] == raw.get("version"), "상품이 변경되었습니다. 새로고침해주세요.")
        require(old["kind"] == p["kind"], "등록 후에는 상품 종류를 바꿀 수 없습니다.")
    p.update(
        id=old["id"] if old else uid(),
        version=uid(),
        sold=old["sold"] if old else 0,
        active=raw.get("active", True) is True,
        elapsed=old["elapsed"] if old else 0,
    )
    return p


def save(db, p):
    db.execute(
        "INSERT INTO shop_goods(id,data) VALUES(?,?) ON CONFLICT(id) DO UPDATE SET data=excluded.data",
        (p["id"], encode(p)),
    )


def goods(db, key):
    row = db.execute("SELECT data FROM shop_goods WHERE id=?", (label(key, 32),)).fetchone()
    require(row, "상품을 찾을 수 없습니다.")
    return json.loads(row[0])


def estate(p):
    return p["kind"] in ("land", "building")


def asset(db, key, owner=None, state="stored"):
    row = db.execute("SELECT * FROM shop_assets WHERE id=?", (label(key, 32),)).fetchone()
    require(
        row and (owner is None or row["owner"] == owner) and row["state"] == state,
        "보유 상태가 바뀌었습니다. 새로고침해주세요.",
    )
    return dict(row)


def tick(db, day):
    day = number(day)
    previous = db.execute("SELECT day FROM shop_clock WHERE id=1").fetchone()[0]
    if day <= previous:
        return
    db.execute("UPDATE shop_clock SET day=? WHERE id=1", (day,))
    if previous < 0:
        return
    for row in db.execute("SELECT data FROM shop_goods").fetchall():
        p = json.loads(row[0])
        if not p["active"] or estate(p):
            continue
        for _ in range(min(day - previous, 365)):
            if p["stock"] or p["sold"] or p["supply"] == "unlimited":
                p["price"] = next_shop_price(
                    current=p["price"],
                    sold=p["sold"],
                    target=p["target"],
                    floor=p["floor"],
                    ceiling=p["ceiling"],
                    sensitivity_bps=p["sensitivity"],
                )
            p["sold"] = 0
            p["elapsed"] += 1
            if p["supply"] == "auto" and p["elapsed"] >= p["interval"]:
                p["stock"] = min(10**8, p["stock"] + p["restock"])
                p["elapsed"] = 0
        p["version"] = uid()
        save(db, p)


def settle(db, payer, receiver, price, tax_rate, ref, now):
    require(payer != receiver, "본인 상품은 구매할 수 없습니다.")
    tax = price * tax_rate // 10000
    if not price:
        return 0
    currency = Money.base_currency(db)
    issuer = CompanyAccounts.issuer_of(db, receiver)
    if issuer:
        FinancialManager.ensure(db, issuer, now)
    mark = AccountingJournal.cash_mark(db)
    if Money.is_treasury(db, payer):
        Money.treasury_pay(db, payer, currency, price * SCALE)
    else:
        ComplianceManager.require_financial_eligibility(db, payer, now=now)
        home = Money.home(db, payer)
        amount = price * SCALE
        if home != currency and Money.balance(db, payer, currency) < amount:
            quantum = 10 ** (6 - Money.precision(db, home))
            rate = Money.rate_fraction(db, currency) / Money.rate_fraction(db, home)
            cost = amount * rate / quantum
            amount = -(-cost.numerator // cost.denominator) * quantum
            currency_from = home
        else:
            currency_from = currency
        Money.change(db, payer, currency_from, -amount)
    if Money.is_treasury(db, receiver):
        Money.treasury_receive(db, receiver, currency, (price - tax) * SCALE)
    else:
        Money.receive(db, receiver, currency, price - tax)
    if issuer:
        net = price - tax
        FinancialManager.event(
            db,
            issuer,
            "상점 판매 매출",
            [("cash", net), ("revenue", -net)],
            flow="operating",
            now=now,
            key="shop:" + ref,
            currency=currency,
        )
    if tax:
        Money.treasury_receive(db, Money.user_treasury_id(db, payer), currency, tax * SCALE)
    AccountingJournal.link_cash(db, "shop", ref, mark, now)
    return tax


def preferences(db, owner):
    row = db.execute("SELECT publish,listen FROM shop_prefs WHERE owner=?", (owner,)).fetchone()
    return dict(row) if row else {"publish": 1, "listen": 1}


def snapshot(db, user):
    owner = user["userId"]
    admin = user["role"] == "admin"
    items = [
        dict(r)
        for r in db.execute(
            "SELECT * FROM shop_assets WHERE (owner=? AND state!='spent') OR state='listed'", (owner,)
        )
    ]
    agencies = {r[0]: r[1] for r in db.execute("SELECT treasury,company FROM shop_agencies")}
    names = {
        r[0]: r[1]
        for r in db.execute("SELECT user_id,nickname FROM users WHERE role='company' AND status='active'")
    }
    treasuries = {r[0] for r in db.execute("SELECT user_id FROM country_treasuries")}
    for item in items:
        item["agency"] = ""
        if item["state"] == "listed" and item["owner"] in treasuries:
            item["agency"] = names.get(agencies.get(item["owner"]))
        item["mine"] = item.pop("owner") == owner
    items = [a for a in items if a["agency"] is not None]
    used = {a["product"] for a in items}
    products = []
    for row in db.execute("SELECT data FROM shop_goods"):
        p = json.loads(row[0])
        if admin or p["active"] or p["id"] in used:
            p["originalStock"] = p["stock"]
            products.append(p)
    sellers = [
        dict(r)
        for r in db.execute(
            "SELECT user_id AS id,nickname AS name,role FROM users WHERE status='active' AND role IN ('company','nation')"
        )
    ]
    if admin:
        for r in db.execute(
            "SELECT company_code,name FROM company WHERE status='active' AND share_class!='preferred' "
            "AND company_code NOT IN (SELECT company_code FROM company_accounts)"
        ):
            sellers.append({"id": "issuer:" + r[0], "name": r[1], "role": "company"})
    for r in db.execute("SELECT nationality,user_id FROM country_treasuries"):
        if not any(x["id"] == r[1] for x in sellers):
            sellers.append({"id": r[1], "name": r[0], "role": "nation"})
    prefs = preferences(db, owner)
    news = (
        [
            json.loads(r[0])["notice"]
            for r in db.execute(
                "SELECT detail FROM shop_events WHERE action='announce' ORDER BY stamp DESC LIMIT 10"
            )
        ]
        if prefs["listen"]
        else []
    )
    history = [
        dict(r)
        for r in db.execute(
            "SELECT action,product,amount,tax,stamp FROM shop_events WHERE actor=? OR recipient=? ORDER BY stamp DESC LIMIT 40",
            (owner, owner),
        )
    ]
    return {
        "agencies": agencies,
        "products": products,
        "assets": items,
        "sellers": sellers,
        "prefs": prefs,
        "news": news,
        "history": history,
        "currency": Money.base_currency(db),
        "day": db.execute("SELECT day FROM shop_clock").fetchone()[0],
    }


def event(db, ref, actor, recipient, action, product_id, amount, tax, detail):
    db.execute(
        "INSERT INTO shop_events(id,actor,recipient,action,product,amount,tax,stamp,detail) VALUES(?,?,?,?,?,?,?,?,?)",
        (ref, actor, recipient, action, product_id, amount, tax, int(time.time()), encode(detail)),
    )


def spend(db, owner, key):
    changed = db.execute(
        "UPDATE shop_assets SET state='spent' WHERE id=? AND owner=? AND state='stored'", (key, owner)
    )
    require(changed.rowcount == 1, "재료가 부족합니다.")


def enhance(db, user, item, p, data, ref, now):
    owner = user["userId"]
    level = item["level"]
    require(level == data.get("level") and level < len(p["rules"]), "강화 단계를 확인해주세요.")
    rule = p["rules"][level]
    bonus = None
    if data.get("bonus"):
        extra = asset(db, data["bonus"], owner)
        require(extra["id"] != item["id"])
        bonus = goods(db, extra["product"])
        require(
            bonus["bonus"] == "protect" or (p["mode"] == "normal" and bonus["bonus"] in ("add", "multiply"))
        )
    if p["mode"] == "rhythm":
        ms = int(time.time() * 1000)
        if data["action"] == "start":
            prior = db.execute("SELECT start_ms FROM shop_beats WHERE owner=?", (owner,)).fetchone()
            require(not prior or ms - prior[0] > 5000, "진행 중인 박자 맞추기를 끝내주세요.")
            db.execute(
                "INSERT INTO shop_beats(owner,asset,start_ms,hits,version) VALUES(?,?,?,0,?) "
                "ON CONFLICT(owner) DO UPDATE SET asset=excluded.asset,start_ms=excluded.start_ms,hits=0,version=excluded.version",
                (owner, item["id"], ms, p["version"]),
            )
            return {"beat": 1}
        beat = db.execute("SELECT * FROM shop_beats WHERE owner=?", (owner,)).fetchone()
        require(
            beat and beat["asset"] == item["id"] and beat["version"] == p["version"], "다시 시작해주세요."
        )
        hits = beat["hits"] + 1
        success = abs(ms - beat["start_ms"] - hits * 1000) <= rule["window"]
        if success and hits < 4:
            db.execute("UPDATE shop_beats SET hits=? WHERE owner=?", (hits, owner))
            return {"beat": hits + 1}
        db.execute("DELETE FROM shop_beats WHERE owner=?", (owner,))
        broken = not success and secrets.randbelow(10000) < rule["breakChance"]
    else:
        require(data["action"] == "enhance" and p["mode"] == "normal")
        chance = rule["success"] + rule["step"] * item["misses"]
        if bonus and bonus["bonus"] == "add":
            chance += bonus["boost"]
        if bonus and bonus["bonus"] == "multiply":
            chance = chance * (10000 + bonus["boost"]) // 10000
        chance = min(chance, 10000 - rule["breakChance"])
        if rule["pity"] and item["misses"] + 1 >= rule["pity"]:
            chance = 10000
        roll = secrets.randbelow(10000)
        success = roll < chance
        broken = not success and roll >= 10000 - rule["breakChance"]
    if bonus:
        spend(db, owner, extra["id"])
        if bonus["bonus"] == "protect":
            broken = False
    if rule["count"]:
        rows = db.execute(
            "SELECT id FROM shop_assets WHERE owner=? AND product=? AND id!=? AND state='stored' "
            "ORDER BY level,id LIMIT ?",
            (owner, p["material"], item["id"], rule["count"]),
        ).fetchall()
        require(len(rows) == rule["count"], "강화 재료가 부족합니다.")
        for row in rows:
            spend(db, owner, row[0])
    treasury = Money.user_treasury_id(db, owner)
    settle(db, owner, treasury, rule["cost"], 0, ref, now)
    new_level = level + 1 if success else max(0, level - rule["drop"])
    db.execute(
        "UPDATE shop_assets SET level=?,misses=?,state=? WHERE id=?",
        (new_level, 0 if success else item["misses"] + 1, "spent" if broken else "stored", item["id"]),
    )
    result = "성공" if success else "파괴" if broken else "실패"
    event(
        db, ref, owner, treasury, "enhance", p["id"], rule["cost"], 0, {"result": result, "asset": item["id"]}
    )
    if success and new_level >= p["announce"] and preferences(db, owner)["publish"]:
        event(
            db,
            uid(),
            owner,
            "",
            "announce",
            p["id"],
            0,
            0,
            {"notice": f"{user['nickname']} · {p['name']} +{new_level} 강화 성공"},
        )
    return {"message": f"강화 {result}" + ("" if broken else f" · +{new_level}")}


def lock(db):
    # Serialize stock, ownership and wallet writes across workers, including PostgreSQL.
    db.execute("UPDATE shop_clock SET day=day WHERE id=1")


def run(db, user, data):
    setup(db)
    owner = user["userId"]
    action = data.get("action")
    if action == "view":
        return snapshot(db, user)
    lock(db)
    ref = label(data.get("requestId"), 64)
    require(len(ref) >= 16)
    require(
        not db.execute("SELECT 1 FROM shop_events WHERE id=?", (ref,)).fetchone(), "이미 처리한 요청입니다."
    )
    now = int(time.time())
    detail, recipient, amount, tax, key = {}, "", 0, 0, ""
    if action == "agency":
        require(user["role"] == "admin")
        treasury, company = label(data.get("treasury")), label(data.get("company"))
        require(Money.is_treasury(db, treasury))
        if company.startswith("issuer:"):
            company = CompanyAccounts.account_id(db, company[7:])
        require(
            db.execute(
                "SELECT 1 FROM users WHERE role='company' AND user_id=? AND status='active' "
                "AND nationality=(SELECT nationality FROM users WHERE user_id=?)",
                (company, treasury),
            ).fetchone(),
            "같은 국적의 활성 기업을 지정해주세요.",
        )
        db.execute(
            "INSERT INTO shop_agencies(treasury,company) VALUES(?,?) ON CONFLICT(treasury) "
            "DO UPDATE SET company=excluded.company",
            (treasury, company),
        )
        detail = {"treasury": treasury, "company": company}
    elif action == "save":
        require(user["role"] == "admin", "관리자 전용입니다.")
        raw = data.get("product")
        require(isinstance(raw, dict))
        old = goods(db, raw["id"]) if raw.get("id") else None
        p = product(raw, old)
        key = p["id"]
        if p["seller"].startswith("issuer:"):
            p["seller"] = CompanyAccounts.account_id(db, p["seller"][7:])
        if not Money.is_treasury(db, p["seller"]):
            require(
                not estate(p)
                and db.execute(
                    "SELECT 1 FROM users WHERE user_id=? AND status='active' AND role='company'",
                    (p["seller"],),
                ).fetchone(),
                "판매 주체를 확인해주세요. 부동산은 정부만 판매할 수 있습니다.",
            )
        if estate(p):
            owned = db.execute(
                "SELECT 1 FROM shop_assets WHERE product=? AND state!='spent'", (key,)
            ).fetchone()
            p.update(stock=0 if owned else 1, supply="limited", mode="none", rules=[], bonus="none")
        if p["vanilla"]:
            require(p["kind"] == "item")
            for row in db.execute("SELECT data FROM shop_goods WHERE id!=?", (key,)):
                other = json.loads(row[0])
                require(
                    not (other.get("vanilla") and other["mc"] == p["mc"] and not other.get("deleted")),
                    "해당 게임 아이템에 이미 매입 기준 상품이 있습니다.",
                )
        if p["material"]:
            require(not estate(goods(db, p["material"])))
        save(db, p)
        detail = p
    elif action == "delete":
        require(user["role"] == "admin")
        p = goods(db, data.get("id"))
        require(p["version"] == data.get("version"))
        key = p["id"]
        p.update(active=False, deleted=True, version=uid())
        save(db, p)
    elif action == "prefs":
        db.execute(
            "INSERT INTO shop_prefs(owner,publish,listen) VALUES(?,?,?) ON CONFLICT(owner) DO UPDATE "
            "SET publish=excluded.publish,listen=excluded.listen",
            (owner, number(data.get("publish"), 0, 1), number(data.get("listen"), 0, 1)),
        )
    elif action == "link":
        code = secrets.token_hex(6)
        existing = db.execute("SELECT player FROM shop_links WHERE owner=?", (owner,)).fetchone()
        require(not existing or not existing[0], "이미 게임 계정이 연결되었습니다.")
        db.execute(
            "INSERT INTO shop_links(owner,code,expires) VALUES(?,?,?) ON CONFLICT(owner) DO UPDATE SET "
            "code=excluded.code,expires=excluded.expires",
            (owner, code, now + 300),
        )
        return {"message": f"5분 안에 게임에서 /shoplink {code} 입력"}
    elif action == "buy":
        p = goods(db, data.get("id"))
        key, recipient, amount = p["id"], p["seller"], p["price"]
        require(
            p["active"] and p["version"] == data.get("version"),
            "상품이 변경되었습니다. 가격을 다시 확인해주세요.",
        )
        if p["supply"] != "unlimited":
            require(p["stock"] > 0, "품절입니다.")
            p["stock"] -= 1
        tax = settle(db, owner, recipient, amount, p["tax"], ref, now)
        p["sold"] += 1
        save(db, p)
        detail["asset"] = uid()
        db.execute(
            "INSERT INTO shop_assets(id,product,owner,state,level,misses,ask) VALUES(?,?,?,'stored',0,0,0)",
            (detail["asset"], key, owner),
        )
    else:
        item = asset(
            db,
            data.get("id"),
            None if action == "take" else owner,
            "listed" if action in ("take", "cancel") else "stored",
        )
        key = item["product"]
        p = goods(db, key)
        detail["asset"] = item["id"]
        if action == "sellEstate":
            require(estate(p) and p["buyback"] and data.get("version") == p["version"])
            recipient, amount = p["seller"], p["buyback"]
            settle(db, recipient, owner, amount, 0, ref, now)
            spend(db, owner, item["id"])
            p["stock"] = 1
            save(db, p)
        elif action == "list":
            require(not estate(p))
            db.execute(
                "UPDATE shop_assets SET state='listed',ask=? WHERE id=?",
                (number(data.get("price"), 1), item["id"]),
            )
        elif action == "cancel":
            db.execute("UPDATE shop_assets SET state='stored',ask=0 WHERE id=?", (item["id"],))
        elif action == "take":
            recipient, amount = item["owner"], item["ask"]
            require(
                amount == data.get("price")
                and data.get("version") == p["version"]
                and data.get("level") == item["level"]
                and not estate(p),
                "매물이 변경되었습니다.",
            )
            if Money.is_treasury(db, recipient):
                agency = db.execute(
                    "SELECT company FROM shop_agencies WHERE treasury=?", (recipient,)
                ).fetchone()
                require(
                    agency
                    and db.execute(
                        "SELECT 1 FROM users WHERE user_id=? AND role='company' AND status='active'",
                        (agency[0],),
                    ).fetchone(),
                    "정부의 재판매 공기업이 지정되지 않았습니다.",
                )
                recipient = agency[0]
                p["sold"] += 1
                save(db, p)
                detail["agency"] = recipient
            tax = settle(db, owner, recipient, amount, p["tax"], ref, now)
            db.execute("UPDATE shop_assets SET state='stored',ask=0,owner=? WHERE id=?", (owner, item["id"]))
        elif action in ("start", "enhance"):
            require(p["version"] == data.get("version"), "강화 규칙이 변경되었습니다.")
            return enhance(db, user, item, p, data, ref, now)
        else:
            raise ValueError("지원하지 않는 요청입니다.")
    event(db, ref, owner, recipient, action, key, amount, tax, detail)
    return {"message": "처리되었습니다."}
