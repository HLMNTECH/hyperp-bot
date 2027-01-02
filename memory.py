import os
import time
import uuid
from pathlib import Path

import psycopg
from psycopg.types.json import Jsonb

from terminal import require


def enabled():
    return all(os.getenv(k) == "true" for k in ("EXECUTION_ENABLED", "VENUE_ELIGIBLE"))


class Memory:
    def __init__(self, database, account):
        self.url, self.a = database, account
        with self.db() as db:
            db.execute("select pg_advisory_xact_lock(82271)")
            db.execute(Path("migrations/001.sql").read_text())
            db.execute(
                "insert into control(account) values(%s) on conflict do nothing",
                (account,),
            )

    def db(self):
        return psycopg.connect(self.url, connect_timeout=5)

    def save_wallets(self, uid, wallets):
        with self.db() as db:
            for w in wallets:
                key = w.address.lower() if w.chain == "EVM" else w.address
                db.execute(
                    """INSERT INTO wallet_history
                       (account,owner_id,handle,chain,address_key,address,verified)
                       VALUES (%s,%s,%s,%s,%s,%s,%s)
                       ON CONFLICT (account,owner_id,handle,chain,address_key)
                       DO UPDATE SET searched=now(), address=excluded.address,
                                     verified=excluded.verified""",
                    (self.a, uid, w.handle.lower(), w.chain, key, w.address, w.verified),
                )

    def wallet_history(self, uid, limit, offset):
        with self.db() as db:
            return db.execute(
                """SELECT handle,chain,address,verified,
                          to_char(searched AT TIME ZONE 'UTC','YYYY-MM-DD HH24:MI')
                   FROM wallet_history WHERE account=%s AND owner_id=%s
                   ORDER BY searched DESC, handle, chain, address_key LIMIT %s OFFSET %s""",
                (self.a, uid, limit, offset),
            ).fetchall()

    def record(self, kind, data, ref=None):
        with self.db() as db:
            return (
                db.execute(
                    "insert into journal(account,kind,data,ref) values(%s,%s,%s,%s) on conflict do nothing returning seq",
                    (self.a, kind, Jsonb(data), ref),
                ).fetchone()
                is not None
            )

    def recent(self, kind, n=20):
        with self.db() as db:
            return [
                r[0]
                for r in db.execute(
                    "select data from journal where account=%s and kind=%s order by seq desc limit %s",
                    (self.a, kind, n),
                )
            ]

    def control(self):
        with self.db() as db:
            return db.execute(
                "select paused,cursor_ms,tg_offset from control where account=%s",
                (self.a,),
            ).fetchone()

    def pause(self):
        with self.db() as db:
            db.execute("update control set paused=true where account=%s", (self.a,))
            db.execute(
                "update intents set state='void' where account=%s and state='preview'",
                (self.a,),
            )
        self.record("event", {"paused": True})

    def stage(self, owner, source, args, venue, deadline=None):
        p = venue.preview(args) if args != ["resume"] else {"action": "resume"}
        key = uuid.uuid4()
        with self.db() as db:
            db.execute(
                "insert into intents(id,account,owner_id,source,plan,expires) values(%s,%s,%s,%s,%s,least(now()+interval '45 seconds',to_timestamp(%s)))",
                (
                    key,
                    self.a,
                    owner,
                    source,
                    Jsonb(dict(args=args, order=p)),
                    deadline or time.time() + 45,
                ),
            )
        return key.hex, p

    def finish(self, key, status, result):
        with self.db() as db:
            db.execute(
                "update intents set state=%s,result=%s where id=%s and account=%s",
                (status, Jsonb(result), key, self.a),
            )

    def confirm(self, owner, key, venue):
        with self.db() as db:
            row = db.execute(
                "update intents set state='checking' where account=%s and id=%s and owner_id=%s and state='preview' and expires>now() returning plan",
                (self.a, key, owner),
            ).fetchone()
        require(row, "Already used, expired or unauthorized")
        args, p = row[0]["args"], row[0]["order"]
        if args == ["resume"]:
            with self.db() as db:
                db.execute(
                    "update control set paused=false where account=%s", (self.a,)
                )
            self.finish(key, "done", {})
            return (
                "Resumed. Testnet execution enabled"
                if enabled()
                else "Resumed in read-only mode"
            )
        require(enabled() and not self.control()[0], "Locked")
        venue.authorize()
        cap = p["price"] if p.get("order_type") == {"limit": {"tif": "Ioc"}} else None
        fresh = venue.preview(args, approved=cap)
        require(p == fresh, "State changed. Request another preview")
        with self.db() as db:
            paused = db.execute(
                "select paused from control where account=%s for update", (self.a,)
            ).fetchone()[0]
            require(
                enabled()
                and not paused
                and db.execute(
                    "update intents set state='pending' where id=%s and expires>clock_timestamp() and state='checking' returning id",
                    (key,),
                ).fetchone(),
                "Locked or expired",
            )
        try:
            response = venue.send(p, key)
            self.finish(key, "pending", response)
            status = venue.reconcile(p, key)
            if status:
                self.finish(key, status, response)
                return "Exchange status " + status
            if response.get("status") == "err" or any(
                isinstance(s, dict) and "error" in s
                for s in response.get("response", {})
                .get("data", {})
                .get("statuses", [])
            ):
                self.finish(key, "rejected", response)
                return "Exchange rejected request"
        except Exception:
            self.record("event", {"uncertain": key})
        return "Unverified. Check orders and fills before any new request. " + key

    def sync(self, v):
        _, cursor, _ = self.control()
        now = int(time.time() * 1000)
        start = max(0, cursor - 60000)
        rows = v.info.user_fills_by_time(self.a, start, now)
        if len(rows) >= 2000 and max(f["time"] for f in rows) <= cursor:
            rows = v.info.user_fills_by_time(self.a, cursor, now)
        with self.db() as db:
            for f in sorted(rows, key=lambda f: f["time"]):
                db.execute(
                    "insert into journal(account,kind,ref,data) values(%s,'fill',%s,%s) on conflict do nothing",
                    (self.a, f"{f['coin']}:{f['tid']}:{f['oid']}", Jsonb(f)),
                )
            end = max(f["time"] for f in rows) if len(rows) >= 2000 else now
            require(end > cursor or len(rows) < 2000, "Fill pagination stalled")
            db.execute(
                "update control set cursor_ms=%s where account=%s", (end, self.a)
            )
            pending = db.execute(
                "select id,plan,result from intents where account=%s and state='pending' order by created limit 10",
                (self.a,),
            ).fetchall()
        for key, plan, result in pending:
            status = v.reconcile(plan["order"], key.hex)
            if status:
                self.finish(key, status, result)
        state = v.state()
        orders = v.orders()
        for kind, value in (("positions", state["assetPositions"]), ("orders", orders)):
            if self.recent(kind, 1) != [value]:
                self.record(kind, value)
        return state
