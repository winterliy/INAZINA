"""Private Paper adapter. Player identity comes only from the authenticated server."""

import json
import time
from uuid import UUID

from web_api import shop
from web_api.shop import Money, asset, event, goods, label, number, require, uid


def linked(db, player):
    row = db.execute(
        "SELECT u.user_id,u.nickname FROM shop_links l JOIN users u ON u.user_id=l.owner "
        "WHERE l.player=? AND u.status='active' AND u.role IN ('admin','user')",
        (str(UUID(player)),),
    ).fetchone()
    require(row, "웹 상점의 내역 · 설정에서 게임 계정을 연결해주세요.")
    # No dashboard privileges through the game bridge.
    return {"userId": row[0], "nickname": row[1], "role": "user"}


def death(db, owner, data, ref, now):
    treasury = Money.user_treasury_id(db, owner)
    mapping = {}
    for row in db.execute("SELECT data FROM shop_goods"):
        p = json.loads(row[0])
        if p["vanilla"] and not p.get("deleted"):
            mapping[p["mc"]] = p
    total = 0
    for entry in data["items"]:
        if entry.get("id"):
            item = asset(db, entry["id"], owner, "game")
            p = goods(db, item["product"])
            require(entry["count"] == 1)
            db.execute(
                "UPDATE shop_assets SET owner=?,state='listed',ask=? WHERE id=?",
                (treasury, p["price"], item["id"]),
            )
        else:
            p = mapping.get(entry["mc"])
            require(p, "바닐라 매입가 미설정 · " + entry["mc"])
            for _ in range(number(entry["count"], 1, 99)):
                db.execute(
                    "INSERT INTO shop_assets(id,product,owner,state,level,misses,ask) "
                    "VALUES(?,?,?,'listed',0,0,?)",
                    (uid(), p["id"], treasury, p["price"]),
                )
        total += p["buyback"] * entry["count"]
    shop.settle(db, treasury, owner, total, 0, ref, now)
    event(db, ref, owner, treasury, "death", "", total, 0, data["items"])
    return {"message": f"사망 소지품 매각 완료 · {total:,} {Money.base_currency(db)}"}


def handle(db, data):
    shop.setup(db)
    shop.lock(db)
    action = data["action"]
    if action == "day":
        shop.tick(db, data["day"])
        until = int(time.time())
        since = max(until - 60, number(data.get("since", 0)))
        messages = (
            [
                json.loads(row[0])["notice"]
                for row in db.execute(
                    "SELECT detail FROM shop_events WHERE action='announce' AND stamp>=? AND stamp<? ORDER BY stamp LIMIT 50",
                    (since, until),
                )
            ]
            if data.get("since")
            else []
        )
        listeners = (
            [
                row[0]
                for row in db.execute(
                    "SELECT l.player FROM shop_links l LEFT JOIN shop_prefs p ON l.owner=p.owner "
                    "WHERE l.player IS NOT NULL AND COALESCE(p.listen,1)=1"
                )
            ]
            if messages
            else []
        )
        return {"until": until, "messages": messages, "listeners": listeners}
    player = str(UUID(data["player"]))
    now = int(time.time())
    if action == "link":
        code = label(data["code"], 12)
        require(len(code) == 12)
        require(
            not db.execute("SELECT 1 FROM shop_links WHERE player=?", (player,)).fetchone(),
            "이미 연결된 계정입니다.",
        )
        result = db.execute(
            "UPDATE shop_links SET player=?,code=NULL WHERE code=? AND player IS NULL AND expires>?",
            (player, code, now),
        )
        require(result.rowcount == 1, "잘못되었거나 만료된 코드입니다.")
        return {"message": "게임 계정을 연결했습니다."}
    user = linked(db, player)
    owner = user["userId"]
    if action == "view":
        view = shop.snapshot(db, user)
        view["products"] = [p for p in view["products"] if p["kind"] == "item"]
        view["assets"] = [a for a in view["assets"] if a["mine"] and a["state"] == "stored"]
        return view
    ref = str(UUID(data["requestId"]))
    if db.execute("SELECT 1 FROM shop_events WHERE id=?", (ref,)).fetchone():
        return {"message": "이미 처리했습니다."}
    if action == "recover":
        # An HTTP timeout can occur either before or after the claim commits.
        # Reserve an unseen ID so a late claim can never succeed afterwards.
        original = str(UUID(data["claim"]))
        row = db.execute("SELECT actor,action FROM shop_events WHERE id=?", (original,)).fetchone()
        if not row:
            event(db, original, owner, "", "cancelClaim", "", 0, 0, {})
        elif (
            row[0] == owner
            and row[1] == "claim"
            and db.execute(
                "DELETE FROM shop_claims WHERE asset=? AND request_id=?", (data["id"], original)
            ).rowcount
            == 1
        ):
            db.execute(
                "UPDATE shop_assets SET state='stored' WHERE id=? AND owner=? AND state='game' AND ask=0",
                (data["id"], owner),
            )
        event(db, ref, owner, "", action, "", 0, 0, {"claim": original})
        return {"message": "보관함 수령 상태를 다시 확인해주세요."}
    if action == "death":
        return death(db, owner, data, ref, now)
    if action == "exchange":
        other = linked(db, data["other"])["userId"]
        require(owner != other and (data["give"] or data["receive"]))
        moves = []
        for sender, receiver, ids in ((owner, other, data["give"]), (other, owner, data["receive"])):
            for key in ids:
                item = asset(db, key, sender)
                require(goods(db, item["product"])["kind"] == "item")
                require(item["level"] == data["levels"][key], "교환 대상이 변경되었습니다.")
                moves.append((receiver, key))
        require(len(moves) == len({key for _, key in moves}))
        for receiver, key in moves:
            db.execute("UPDATE shop_assets SET owner=? WHERE id=?", (receiver, key))
        event(db, ref, owner, other, action, "", 0, 0, moves)
        return {"message": "교환 완료 · 보관함을 확인하세요."}
    if action == "buy":
        p = goods(db, data["id"])
    else:
        item = asset(db, data["id"], owner, "game" if action == "return" else "stored")
        p = goods(db, item["product"])
    require(p["kind"] == "item")
    if action in ("claim", "return"):
        if action == "claim":
            require(data.get("version", p["version"]) == p["version"], "상품 설정이 변경되었습니다.")
            require(p["delivery"] in ("both", data["via"]), "지정된 수령처를 이용해주세요.")
        db.execute(
            "UPDATE shop_assets SET state=? WHERE id=?",
            ("game" if action == "claim" else "stored", item["id"]),
        )
        if action == "claim":
            db.execute(
                "INSERT INTO shop_claims(asset,request_id) VALUES(?,?) ON CONFLICT(asset) DO UPDATE SET request_id=excluded.request_id",
                (item["id"], ref),
            )
        else:
            db.execute("DELETE FROM shop_claims WHERE asset=?", (item["id"],))
        event(db, ref, owner, "", action, p["id"], 0, 0, item)
        return {"message": "수령 상태 변경 완료", "item": item, "product": p}
    require(action in ("buy", "start", "enhance"))
    return shop.run(db, user, data)
