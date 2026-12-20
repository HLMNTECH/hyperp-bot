import json
import os
import time
from decimal import Decimal as D

import httpx

from memory import enabled
from terminal import Refused, require

HELP = """HYPE · TESTNET · base asset units
/balance /positions /price BTC /orders /history /pnl
/long BTC size [limit]  /short BTC size [limit]
/leverage BTC multiplier (isolated)
/tp BTC price [size]  /sl BTC price [size]
/close BTC [size]  /cancel BTC oid
/modify BTC oid size price
/status /pause /resume
Market entries and closes use IOC with a 0.5% cap. Stops and targets are separate trigger orders."""


def send(uid, text, buttons=None):
    payload = dict(chat_id=uid, text=text[:4000])
    if buttons:
        payload["reply_markup"] = {
            "inline_keyboard": [[{"text": t, "callback_data": d}] for t, d in buttons]
        }
    telegram("sendMessage", payload)


def telegram(method, payload):
    r = httpx.post(
        "https://api.telegram.org/bot" + os.environ["TELEGRAM_TOKEN"] + "/" + method,
        json=payload,
        timeout=8,
    ).json()
    require(r.get("ok"), "Telegram unavailable")
    return r["result"]


def handle(update, v, m, users):
    cb = update.get("callback_query")
    msg = cb.get("message", {}) if cb else update.get("message", {})
    uid = (cb or msg).get("from", {}).get("id")
    if (
        uid not in users
        or msg.get("chat", {}).get("type") != "private"
        or msg["chat"]["id"] != uid
    ):
        return
    if cb:
        try:
            telegram("answerCallbackQuery", dict(callback_query_id=cb["id"]))
        except (Refused, httpx.HTTPError):
            # Old callbacks must not stall subsequent updates, especially /pause.
            if cb.get("data") != "/pause":
                return
    try:
        raw = cb["data"] if cb else msg.get("text", "")
        if not raw.startswith("/"):
            return
        cmd, *a = raw[1:].split()
        if cmd == "confirm" and cb:
            return send(uid, m.confirm(uid, a[0], v))
        if cmd == "start":
            return send(
                uid,
                HELP,
                [
                    ("Prices", "/price"),
                    ("Positions", "/positions"),
                    ("Balance", "/balance"),
                    ("Lock", "/pause"),
                ],
            )
        if cmd == "pause":
            m.pause()
            return send(
                uid, "Locked. Existing orders and in-flight requests remain active."
            )
        if cmd == "status":
            return send(
                uid,
                f"Testnet · paused={m.control()[0]} · execution configured={enabled()}",
            )
        if cmd == "price":
            require(len(a) <= 1, "Try /price or /price BTC")
            mids = v.info.all_mids()
            symbols = [a[0].upper()] if a else ["BTC", "ETH", "SOL"]
            lines = [c + " mid " + str(mids.get(c, "unavailable")) for c in symbols]
            return send(
                uid,
                "TESTNET · Mid prices\n" + "\n".join(lines),
                [
                    (
                        "Refresh",
                        "/price"
                        + (" " + symbols[0] if a and symbols[0] in mids else ""),
                    )
                ],
            )
        if cmd == "orders":
            orders = v.orders()
            return send(
                uid,
                "\n".join(
                    f"{o['oid']} {o['coin']} {o['side']} {o['sz']} {o['orderType']} @ {o.get('triggerPx') if o.get('isTrigger') else o['limitPx']}"
                    for o in orders
                )
                or "No open orders",
                [
                    (f"Cancel {o['oid']}", f"/cancel {o['coin']} {o['oid']}")
                    for o in orders[:10]
                ],
            )
        if cmd == "history":
            return send(
                uid,
                "\n".join(
                    f"{f['time']} {f['coin']} {f['dir']} {f['sz']} @ {f['px']} realized {f['closedPnl']} fee {f['fee']}"
                    for f in m.recent("fill")
                )
                or "No synced fills",
            )
        if cmd in ("balance", "pnl", "positions"):
            s = v.state()
            if cmd == "balance":
                return send(
                    uid,
                    f"Equity {s['marginSummary']['accountValue']} · withdrawable {s['withdrawable']} · margin used {s['marginSummary']['totalMarginUsed']}",
                )
            ps = [i["position"] for i in s["assetPositions"]]
            if cmd == "pnl":
                with m.db() as db:
                    pnl = db.execute(
                        "select coalesce(sum(realized),0) from trades where account=%s",
                        (m.a,),
                    ).fetchone()[0]
                return send(
                    uid,
                    f"Synced realized before fees/funding {pnl} · unrealized {sum(D(p['unrealizedPnl']) for p in ps)}",
                )
            if not ps:
                return send(uid, "Flat")
            for p in ps:
                c = p["coin"]
                send(
                    uid,
                    f"{c} {p['szi']} @ {p['entryPx']} · uPnL {p['unrealizedPnl']} · liq {p['liquidationPx']}\n/tp {c} PRICE · /sl {c} PRICE",
                    [("Close " + c, "/close " + c), ("Orders", "/orders")],
                )
            return
        deadline = None
        source = "tg:" + str(update["update_id"])
        if cmd == "signal" and cb:
            with m.db() as db:
                data = db.execute(
                    "select data from journal where account=%s and kind='signal' and seq=%s",
                    (m.a, int(a[0])),
                ).fetchone()[0]
            deadline = data["timestamp"] + 120
            require(time.time() < deadline, "Signal expired")
            source = "signal:" + data["id"]
            cmd = data["side"]
            a = [data["coin"], data["size"], data["entry"]]
        if a:
            a[0] = a[0].upper()
        key, p = m.stage(uid, source, [cmd, *a], v, deadline)
        send(
            uid,
            "TESTNET · preview valid up to 45s\n"
            + json.dumps(p, indent=2)
            + (
                "\nEntry only. Set /sl and /tp separately after fill."
                if cmd in ("long", "short")
                else ""
            ),
            [("Confirm " + cmd, "/confirm " + key), ("Emergency lock", "/pause")],
        )
    except Refused as e:
        send(uid, str(e))
    except (ValueError, IndexError, KeyError, ArithmeticError):
        send(uid, "Check parameters or market. /start")
    except Exception:
        m.record("event", {"update": update["update_id"], "failed": True})
        send(uid, "Request failed or uncertain. Check exchange before retrying.")
