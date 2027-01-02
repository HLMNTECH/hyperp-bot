import unittest, os, time, uuid
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import Mock, patch
from fastapi.testclient import TestClient
import app as sniper
from app import app
from bot import handle
from terminal import plan, Refused, Venue
from memory import Memory


def preview(cmd, held="0", orders=None, margin="500"):
    return plan(
        cmd.split(),
        dict(
            assetPositions=[dict(position=dict(szi=held, coin="BTC"))],
            withdrawable=margin,
        ),
        orders or [],
        dict(name="BTC", szDecimals=5, maxLeverage=40),
        "50000",
        dict(
            markPx="50000",
            leverage=dict(value=5, type="cross"),
            maxTradeSzs=["1", "1"],
            availableToTrade=["500", "500"],
        ),
    )


class Rules(unittest.TestCase):
    def test_market(self):
        p = preview("short BTC 0.001")
        self.assertFalse(p["buy"])
        self.assertEqual(p["price"], "49750")
        self.assertEqual(p["order_type"]["limit"]["tif"], "Ioc")

    def test_limit(self):
        self.assertEqual(
            preview("long BTC .001 49000")["order_type"]["limit"]["tif"], "Gtc"
        )

    def test_precision(self):
        for a in ("0.001001", "0.001 12345.1", "NaN", "-1", "0", "Infinity"):
            with self.assertRaises(Refused):
                preview("long BTC " + a)

    def test_leverage(self):
        self.assertEqual(preview("leverage BTC 40")["isolated"], 40)
        with self.assertRaises(Refused):
            preview("leverage BTC 41")

    def test_margin(self):
        with self.assertRaises(Refused):
            preview("long BTC .01", margin="5")

    def test_exits(self):
        for a in ("sl BTC 48000", "tp BTC 52000", "close BTC", "close BTC .001"):
            p = preview(a, ".01")
            self.assertTrue(p["reduce_only"] and not p["buy"])
        self.assertTrue(preview("sl BTC 51000", "-.01")["buy"])

    def test_exit_rejections(self):
        for a in ("tp BTC 48000", "sl BTC 52000", "close BTC 1", "short BTC .001"):
            with self.assertRaises(Refused):
                preview(a, ".01")

    def test_modify_cancel(self):
        o = [
            dict(
                coin="BTC",
                side="B",
                oid=5,
                sz=".01",
                limitPx="49000",
                orderType="Limit",
            )
        ]
        self.assertEqual(preview("modify BTC 5 .01 48000", orders=o)["oid"], 5)
        self.assertEqual(preview("cancel BTC 5", orders=o)["oid"], 5)

    def test_private(self):
        with patch("bot.send") as s:
            for u, t in [(2, "private"), (1, "group")]:
                handle(
                    dict(
                        message={
                            "chat": dict(type=t, id=u),
                            "from": dict(id=u),
                            "text": "/start",
                        }
                    ),
                    None,
                    None,
                    {1},
                )
            s.assert_not_called()

    def test_sdk_reduce(self):
        v = Venue.__new__(Venue)
        v.exchange = Mock()
        v.send(preview("close BTC", "-.01"), uuid.uuid4().hex)
        self.assertTrue(v.exchange.order.call_args.args[5])

    def test_auth(self):
        self.assertEqual(TestClient(app).get("/v1/positions").status_code, 401)

    def test_health(self):
        self.assertEqual(TestClient(app).get("/health").json()["network"], "testnet")


@unittest.skipUnless(
    os.getenv("TEST_DATABASE_URL"), "Set TEST_DATABASE_URL to disposable PostgreSQL"
)
class Database(unittest.TestCase):
    @patch.dict(os.environ, GROK_WEBHOOK_URL="https://example.invalid", GROK_WEBHOOK_KEY="test")
    @patch("app.threading.Thread")
    def test_wake_budget(self, thread):
        e = dict.fromkeys("level invalid zone entry stop tp1 tp2 daily label".split())
        e.update(coin="BTC", side="LONG", phase="RETEST", key="one", rr=1.99, fraction=0)
        sniper.grok_wake(e, 900, "alert", self.m)
        thread.assert_not_called()
        e.update(rr=2, fraction=.05)
        sniper.grok_wake(e, 900, "alert", self.m)
        sniper.grok_wake(dict(e, phase="TRIGGERED"), 1200, "alert", self.m)
        self.assertEqual(thread.call_count, 1)
        self.assertTrue(sniper.reserve_wake(self.m, "BTC", "SHORT"))
        self.assertTrue(sniper.reserve_wake(self.m, "ETH", "LONG"))
        with self.m.db() as db:
            db.execute("update journal set created=now()-interval '30 minutes' where account=%s", (self.m.a,))
        self.assertTrue(sniper.reserve_wake(self.m, "BTC", "LONG"))

    def setUp(self):
        self.m = Memory(os.environ["TEST_DATABASE_URL"], uuid.uuid4().hex)
        self.v = Mock()
        self.v.preview.return_value = preview("long BTC .001 49000")
        self.v.send.return_value = {"status": "ok"}
        self.v.reconcile.return_value = "open"
        env = patch.dict(
            os.environ,
            EXECUTION_ENABLED="true",
            VENUE_ELIGIBLE="true",
            GROK_TOKEN="x" * 40,
        )
        env.start()
        self.addCleanup(env.stop)
        self.assertTrue(self.m.control()[0])
        self.m.confirm(1, self.m.stage(1, "resume", ["resume"], self.v)[0], self.v)

    def stage(self):
        return self.m.stage(1, "order", ["long", "BTC", ".001", "49000"], self.v)[0]

    def test_race(self):
        key = self.stage()

        def go(_):
            try:
                return self.m.confirm(1, key, self.v)
            except Refused:
                return None

        with ThreadPoolExecutor(4) as pool:
            self.assertEqual(list(pool.map(go, range(4))).count(None), 3)
        self.v.send.assert_called_once()

    def test_tap_by_other(self):
        with self.assertRaises(Refused):
            self.m.confirm(2, self.stage(), self.v)
        self.v.send.assert_not_called()

    def test_expiry(self):
        key = self.m.stage(1, "old", ["long"], self.v, time.time() - 1)[0]
        with self.assertRaises(Refused):
            self.m.confirm(1, key, self.v)

    def test_pause(self):
        key = self.stage()
        self.m.pause()
        with self.assertRaises(Refused):
            self.m.confirm(1, key, self.v)

    def test_disabled(self):
        os.environ["EXECUTION_ENABLED"] = "false"
        with self.assertRaises(Refused):
            self.m.confirm(1, self.stage(), self.v)

    def test_changed(self):
        key = self.stage()
        self.v.preview.return_value = {}
        with self.assertRaises(Refused):
            self.m.confirm(1, key, self.v)

    def test_timeout(self):
        key = self.stage()
        self.v.send.side_effect = TimeoutError
        self.assertIn("Unverified", self.m.confirm(1, key, self.v))
        with self.assertRaises(Refused):
            Memory(self.m.url, self.m.a).confirm(1, key, self.v)
        self.v.send.assert_called_once()

    def test_sync(self):
        self.v.info.user_fills_by_time.return_value = [
            dict(coin="BTC", oid=2, tid=3, time=1, closedPnl="10", fee="1")
        ]
        self.v.state.return_value = {"assetPositions": []}
        self.v.orders.return_value = []
        self.m.sync(self.v)
        self.m.sync(self.v)
        self.assertEqual(len(self.m.recent("fill")), 1)
        with self.m.db() as db:
            self.assertEqual(
                db.execute(
                    "select realized-fee from trades where account=%s", (self.m.a,)
                ).fetchone()[0],
                9,
            )

    @patch("app.send")
    def test_signal(self, send):
        app.state.users = {1}
        app.state.memory = self.m
        c = TestClient(app, headers={"Authorization": "Bearer " + "x" * 40})
        b = dict(
            id=str(uuid.uuid4()),
            coin="BTC",
            side="long",
            reasoning="example",
            timestamp=int(time.time()) - 200,
            entry=50000,
            stop=49000,
            size=0.001,
            targets=[51000],
        )
        self.assertEqual(c.post("/v1/signals", json=b).status_code, 422)
        b["timestamp"] = int(time.time())
        self.assertEqual(c.post("/v1/signals", json=b).status_code, 200)
        self.assertEqual(c.post("/v1/signals", json=b).status_code, 409)
        send.assert_called_once()
        self.v.send.assert_not_called()

    @patch("app.send")
    def test_recommendations(self, send):
        app.state.users = {7}
        app.state.memory = self.m
        os.environ["GROK_ALERT_TOKEN"] = "a" * 48
        c = TestClient(app, headers={"Authorization": "Bearer " + "a" * 48})
        endpoint = "/v1/recommendations"
        b = dict(
            id=str(uuid.uuid4()),
            coin="SOL",
            side="short",
            reasoning="Test only",
            timestamp=int(time.time()),
            entry="100",
            stop="101",
            targets=["98", "96"],
        )
        self.assertEqual(c.get("/v1/account").status_code, 401)
        self.assertEqual(c.post("/v1/signals", json=dict(b, size=1)).status_code, 401)
        self.assertEqual(TestClient(app).post(endpoint, json=b).status_code, 401)
        for invalid in [
            dict(stop=99),
            dict(timestamp=0),
            dict(targets=[102]),
            dict(size=1),
        ]:
            self.assertEqual(c.post(endpoint, json={**b, **invalid}).status_code, 422)
        self.assertEqual(c.post(endpoint, json=b).status_code, 200)
        self.assertEqual(c.post(endpoint, json=b).status_code, 409)
        send.assert_called_once()
        user, text = send.call_args.args
        self.assertEqual(user, 7)
        self.assertIn("TP2 96", text)
        self.assertIn("Alert only", text)
        self.assertEqual(self.m.recent("recommendation")[0]["id"], b["id"])
        self.v.send.assert_not_called()


class Additional(unittest.TestCase):
    def test_signed_wire_offline(self):
        from hyperliquid.exchange import Exchange
        from hyperliquid.utils.constants import TESTNET_API_URL
        from eth_account import Account

        v = Venue.__new__(Venue)
        v.exchange = Exchange(
            Account.create(),
            TESTNET_API_URL,
            meta={"universe": [{"name": "BTC", "szDecimals": 5}]},
            spot_meta={"tokens": [], "universe": []},
        )
        with patch.object(v.exchange, "post", return_value={"status": "ok"}) as post:
            for a in (
                "long BTC .01",
                "short BTC .01 52000",
                "sl BTC 48000",
                "tp BTC 51000",
                "close BTC",
            ):
                exit = a.split()[0] in ("sl", "tp", "close")
                key = uuid.uuid4().hex
                v.send(preview(a, ".01" if exit else "0"), key)
                wire = post.call_args.args[1]["action"]["orders"][0]
                self.assertEqual(wire["c"], "0x" + key)
                self.assertEqual(wire["r"], exit)

    def test_cancel_pending(self):
        v = Venue.__new__(Venue)
        v.address = "mock"
        v.info = Mock()
        v.info.query_order_by_oid.return_value = {
            "status": "order",
            "order": {"status": "open"},
        }
        self.assertIsNone(v.reconcile({"action": "cancel", "oid": 2}, ""))

    def test_stale_callback_pause(self):
        m = Mock()
        with patch("bot.send"), patch("bot.telegram", side_effect=Refused("expired")):
            handle(
                {
                    "callback_query": {
                        "from": {"id": 1},
                        "message": {"chat": {"type": "private", "id": 1}},
                        "data": "/pause",
                        "id": "old",
                    }
                },
                None,
                m,
                {1},
            )
        m.pause.assert_called_once()

    def test_cap(self):
        v = Venue.__new__(Venue)
        v.address = "mock"
        v.info = Mock()
        v.info.meta_and_asset_ctxs.return_value = (
            {"universe": [dict(name="BTC", szDecimals=5, maxLeverage=40)]},
            [{"markPx": "50000"}],
        )
        v.info.user_state.return_value = dict(
            assetPositions=[dict(position=dict(szi=".01", coin="BTC"))]
        )
        v.info.post.return_value = dict(leverage=dict(value=2))
        v.info.all_mids.return_value = {"BTC": "50000"}
        with self.assertRaises(Refused):
            v.preview(["close", "BTC"], approved="49000")


class PriceTests(unittest.TestCase):
    @patch("bot.send")
    def test_tap_and_symbol(self, send):
        v = Mock()
        v.info.all_mids.return_value = {"BTC": "100", "ETH": "20", "SOL": "5"}
        for cmd, expected in [
            ("/price", "BTC mid 100\nETH mid 20\nSOL mid 5"),
            ("/price eth", "ETH mid 20"),
            ("/price xyz", "XYZ mid unavailable"),
        ]:
            handle(
                {
                    "message": {
                        "chat": {"type": "private", "id": 1},
                        "from": {"id": 1},
                        "text": cmd,
                    }
                },
                v,
                None,
                {1},
            )
            self.assertEqual(
                send.call_args.args[1], "TESTNET · Mid prices\n" + expected
            )

    @patch("bot.telegram")
    @patch("bot.send")
    def test_refresh(self, send, tg):
        v = Mock()
        v.info.all_mids.return_value = {"BTC": "101"}
        handle(
            {
                "callback_query": {
                    "from": {"id": 1},
                    "message": {"chat": {"type": "private", "id": 1}},
                    "data": "/price",
                    "id": "new",
                }
            },
            v,
            None,
            {1},
        )
        self.assertIn("BTC mid 101", send.call_args.args[1])


class ScannerTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        env = patch.dict(os.environ, GROK_WEBHOOK_URL="", GROK_WEBHOOK_KEY="")
        env.start()
        cls.addClassCleanup(env.stop)

    end = 1800000000

    def setUp(self):
        self.end = self.end // 86400 * 86400
        clock = patch("app.time.time", side_effect=lambda: self.now + 25)
        self.now = self.end
        clock.start()
        self.addCleanup(clock.stop)
        self.bars = {k: self.series(k, 65) for k in ("15m", "1h", "4h", "1d")}
        for k in ("1h", "4h", "1d"):
            self.bars[k][-4].update(c=99.1)
        self.bars["1h"][-3]["h"] = 115
        self.bars["1d"][-1].update(h=110, l=90)
        a = self.bars["15m"]
        a[-2].update(l=98.9, o=99.8, c=99.4)
        a[-1].update(h=101, c=100.7, v=4000)
        self.hl = {
            "end_exclusive": self.end,
            "oi": {"15m": {"change_pct": 0.1}, "1h": {"change_pct": 0.3}},
        }
        self.tape = dict(
            start=self.end - 900,
            end_exclusive=self.end,
            cvd_change=70,
            oi_change=20,
            buy_pct=60,
        )
        self.x = dict(
            summary={"closed_at": self.end},
            observed=self.end + 22,
            flow_15m=self.tape,
            funding=0.00001,
            watch_15m=dict(status="observed", fills_usd={}),
            derivatives={
                "markets": {
                    "Hyperliquid": self.hl,
                    "Binance": {
                        "end_exclusive": self.end,
                        "ratio": {"15m": {"ratio": 2}},
                    },
                }
            },
        )

    def series(self, k, n):
        ms = sniper.STEPS[k] * 1000
        return [
            dict(
                t=self.now * 1000 - i * ms,
                T=self.now * 1000 - (i - 1) * ms - 1,
                o=99.4,
                h=100,
                l=99,
                c=99.6,
                v=2000,
            )
            for i in range(n, 0, -1)
        ]

    def pick(self):
        return sniper.thesis("BTC", self.bars, self.x, self.end)

    def test_card_and_stop(self):
        e = self.pick()
        self.assertEqual(
            (e["phase"], e["label"], e["tp1"], e["tp2"]), ("ARMED", "SPRING", 110, 115)
        )
        self.assertLess(e["stop"], 98.9)
        self.assertEqual(e["ob"], [98.9, 100])
        msg = sniper.alert_text(e, self.end)
        for label in (
            "Stop",
            "TP1",
            "TP2",
            "50/50",
            "wallet flow unavailable",
            "Crowding",
            "Prior day",
            "$365",
            "$36.50",
        ):
            self.assertIn(label, msg)
        self.assertTrue(msg.endswith("No order."))

    def test_breakout_retests_beyond_day_edges(self):
        self.bars["1d"][-1]["h"] = 99.8
        self.bars["15m"][-12]["h"] = 106
        long = self.pick()
        self.assertGreater(long["entry"], long["pdh"])
        self.assertEqual((long["tp1"], long["tp2"]), (106, 115))
        self.mirror()
        short = self.pick()
        self.assertLess(short["entry"], short["pdl"])
        self.assertEqual((short["tp1"], short["tp2"]), (94, 85))
        self.bars["1d"][-1]["l"] = 99.8
        self.assertTrue(self.pick()["near_day"])

    def mirror(self):
        for series in self.bars.values():
            for b in series:
                b.update(o=200 - b["o"], c=200 - b["c"], h=200 - b["l"], l=200 - b["h"])
        self.tape["cvd_change"] = -70

    def test_mirrored_short(self):
        self.mirror()
        e = self.pick()
        self.assertEqual(
            (e["side"], e["label"], e["tp1"], e["tp2"]), ("SHORT", "UTAD", 90, 85)
        )
        self.assertGreater(e["stop"], 101.1)
        self.x["funding"] = -0.000051
        self.assertIn("crowded", sniper.alert_text(self.pick(), self.end))

    def test_fee_mirror_margin_and_low_rr(self):
        for d in (1, -1):
            r = sniper.rr_gate(d, 100, 100 - d, 100 + 2 * d, 100 + 4 * d)
            self.assertFalse(r["passes"])
            self.assertAlmostEqual(
                r["rr"], (3 - 0.00045 * (200 + 3 * d)) / (1 + 0.00045 * (200 - d))
            )
        r = sniper.rr_gate(1, 100, 99.99, 102, 104, 40)
        self.assertEqual(r["margin"], 328.5)
        self.assertLess(r["risk"], 36.5)
        self.bars["1h"][-3]["h"] = 103
        self.bars["1d"][-1]["h"] = 102
        self.assertEqual(self.pick()["fraction"], 0)
        self.assertLess(self.pick()["rr"], 2)
        self.bars["1h"][-3]["h"] = 105
        self.assertEqual(self.pick()["fraction"], .05)
        self.assertAlmostEqual(self.pick()["risk"], 18.25)

    def test_day_distance_funding_volume_wallet(self):
        self.bars["1d"][-1]["h"] = 100.3
        self.x["funding"] = .000051
        e = self.pick()
        self.assertTrue(e["near_day"])
        self.assertIsNone(e["rr"])
        self.assertIn("Targets incomplete", sniper.alert_text(e, self.end))
        self.x["watch_15m"]["fills_usd"] = {"a": {"sell_usd": 5}}
        self.assertIsNone(self.pick())
        self.x["watch_15m"]["fills_usd"] = {}
        for b in self.bars["15m"][-21:-10]:
            b["v"] = 30
        for b in self.bars["15m"][-10:-1]:
            b["v"] = 2
        self.bars["15m"][-1].update(v=40, o=100.5)
        self.assertIn("possible absorption", self.pick()["volume_note"])
        self.bars["15m"][-1]["v"] = 20
        self.assertIsNone(self.pick())

    def test_four_closed_bars(self):
        self.now += 2700
        self.tape.update(start=self.now - 900, end_exclusive=self.now, oi_change=-20)
        self.x["summary"]["closed_at"] = self.x["observed"] = self.now
        tail = self.series("15m", 3)
        for z in tail:
            z.update(l=99.98, c=100.15, o=100.2, h=100.3, v=600)
        self.bars["15m"].extend(tail)
        def scan():
            return sniper.thesis("BTC", self.bars, self.x, self.now)
        e = scan()
        self.assertEqual((e["phase"], e["born"]), ("RETEST", self.end))
        self.assertIn("LIQ/SQUEEZE", sniper.alert_text(e, self.now))
        tail[0]["l"] = 98
        self.assertIsNone(scan())
        tail[0]["l"] = 99.98
        for z in tail:
            z["v"] = 4000
        self.assertIsNone(scan())
        self.now += 900
        self.bars["15m"].append(dict(self.series("15m", 1)[0], l=100, h=101, o=100, c=100.5))
        for k in ("1h",):
            self.bars[k].extend(self.series(k, 1))
        self.tape.update(start=self.now - 900, end_exclusive=self.now)
        self.x["summary"]["closed_at"] = self.x["observed"] = self.now
        self.assertIsNone(scan())

    def test_retest_phase_order(self):
        e = self.pick()
        retest = dict(e, phase="RETEST")
        trigger = dict(e, phase="TRIGGERED")
        self.assertEqual(sniper.active_watches([retest, e], self.end+300), [retest])
        self.assertEqual(list(sniper.signal_event([e], [trigger, retest])), [trigger])
        self.assertEqual(list(sniper.signal_event([trigger], [retest])), [])
        self.assertEqual(list(sniper.signal_event([retest], [dict(e, phase="WATCH")])), [])
        self.assertEqual(list(sniper.signal_event([dict(e, born=self.end+900)], [retest])), [])

    def test_tape_fallback_freshness_and_polarity(self):
        for obj, key, value in [
            (self.tape, "cvd_change", 0),
            (self.tape, "end_exclusive", self.end + 61),
            (self.tape, "end_exclusive", self.end - 60),
        ]:
            old = obj[key]
            obj[key] = value
            self.assertIsNone(self.pick())
            obj[key] = old
        self.hl["end_exclusive"] -= 900
        self.assertIsNone(self.pick()["change"])
        self.hl["end_exclusive"] += 900
        del self.hl["oi"]["15m"]
        self.assertEqual(self.pick()["window"], "1h")

    def test_countertrend_exception(self):
        days = self.bars["1d"]
        days[-3].update(c=101, h=102)
        days[-2].update(c=100)
        self.assertEqual(self.pick()["phase"], "ARMED")
        self.bars["15m"][-16]["l"] = 98
        self.assertEqual(self.pick()["phase"], "ARMED")

    def test_gap_and_fib(self):
        a = self.bars["15m"]
        a[-1].update(l=100.1, o=100.2)
        self.assertAlmostEqual(self.pick()["entry"], 100.05)
        self.assertEqual(sniper.gaps(a + [dict(a[-1], l=99)]), [])
        f = sniper.fib(-1, 110, 100, [105], 94, [94])
        self.assertTrue(f["match"] and f["exhausted"])
        self.assertEqual(f["ext"][1], 95)

    def setup_follow(self):
        e = self.pick()
        self.now += 900
        self.tape.update(start=self.now - 900, end_exclusive=self.now)
        self.hl["end_exclusive"] = self.x["summary"]["closed_at"] = self.now
        self.x["observed"] = self.now
        rows = self.series("5m", 40)
        for z in rows:
            z["v"] = 300
        rows[-5]["h"] = 100.8
        rows[-3].update(l=99.6, c=100, h=100.1, o=99.9)
        rows[-2].update(o=100, l=99.97, c=100.6, h=100.7)
        rows[-1].update(o=100.6, l=100.4, c=101, h=101)
        return e, rows

    def test_ordered_confirmation(self):
        e, b = self.setup_follow()
        self.assertEqual(sniper.follow(e, b, self.x, self.now)["phase"], "TRIGGERED")
        self.tape["oi_change"] = -2
        self.assertEqual(sniper.follow(e, b, self.x, self.now)["phase"], "TRIGGERED")
        b[-2]["o"] = 100.59
        self.assertEqual(sniper.follow(e, b, self.x, self.now)["phase"], "WATCH")
        self.tape["oi_change"] = 2
        self.assertEqual(sniper.follow(e, b, self.x, self.now)["phase"], "WATCH")
        b[-1]["l"] = 98
        self.assertEqual(sniper.follow(e, b, self.x, self.now)["phase"], "INVALIDATED")

    def test_five_minute_poll_and_live_bar(self):
        e, b = self.setup_follow()
        self.now -= 600
        self.tape.update(start=self.now - 900, end_exclusive=self.now)
        self.hl["end_exclusive"] = self.x["summary"]["closed_at"] = self.end
        self.x["observed"] = self.now
        client = Mock()
        client.post.return_value.json.return_value = b
        rows = sniper.five_minutes(client, "BTC", self.now)
        self.assertEqual(len(rows), 38)
        self.assertEqual(
            client.post.call_args.kwargs["json"]["req"]["endTime"], self.now * 1000 - 1
        )
        self.assertEqual(sniper.follow(e, rows, self.x, self.now)["phase"], "WATCH")
        self.hl["oi"]["15m"]["change_pct"] = -0.1
        self.assertEqual(sniper.follow(e, rows, self.x, self.now)["change"], -.1)
        with self.assertRaises(ValueError):
            sniper.closed(rows[:-1], "5m", self.now, 32)

    def test_independent_watches(self):
        e = self.pick()
        sol = dict(e, coin="SOL", key="SOL-1")
        short = dict(e, side="SHORT", key="BTC-S")
        history = [dict(e, phase="INVALIDATED", expires=0), sol, short, e]
        self.assertEqual(sniper.active_watches(history, self.end + 300), [sol, short])
        fresh = dict(e, key="BTC-2")
        trigger = dict(sol, phase="TRIGGERED")
        self.assertEqual(
            list(sniper.signal_event(history, [e, sol, fresh, trigger, trigger])),
            [fresh, trigger],
        )
        self.assertFalse(sniper.active_watches(history, self.end + 3900))

    @patch("app.send")
    @patch("app.collect_scan")
    def test_partial_universe_and_dedupe(self, collect, send):
        e = self.pick()
        sol = dict(e, coin="SOL", key="SOL-1")
        collect.return_value = ({"BTC": True, "SOL": True}, [e, sol])
        s = Mock(users={1})
        s.memory.recent.side_effect = [[], [e, sol]]
        for _ in range(2):
            sniper.scan_once(s, self.end)
        self.assertEqual(send.call_count, 2)
        s.venue.send.assert_not_called()

    @patch("builtins.print")
    @patch("app.collect_scan")
    def test_cycle_log(self, collect, log):
        s = Mock(users={1})
        s.memory.recent.return_value = []
        self.assertTrue(sniper.scan_once(s, self.end + 300))
        collect.assert_not_called()
        self.assertIn("5m scanned=- valid=0/0 watches_checked=0", log.call_args.args[0])
        log.reset_mock()
        collect.return_value = ({"BTC": True}, [])
        self.assertFalse(sniper.scan_once(s, self.end))
        log.assert_not_called()
        self.now += 90
        self.assertTrue(sniper.scan_once(s, self.end))
        log.assert_called_once()
        self.assertIn("15m scanned=BTC", log.call_args.args[0])
        self.assertIn("valid=1/4", log.call_args.args[0])

    def test_one_bar_grace_only(self):
        e, rows = self.setup_follow()
        self.now += 300
        rows.append(dict(rows[-1], t=self.now * 1000 - 300000, T=self.now * 1000 - 1))
        self.tape.update(start=self.now - 900, end_exclusive=self.now)
        self.x["observed"] = self.now
        event = sniper.follow(e, rows, self.x, self.now)
        self.assertEqual(event["phase"], "TRIGGERED")
        self.assertEqual(list(sniper.signal_event([event], [event])), [])
        self.assertEqual(sniper.active_watches([event, e], self.now), [event])
        invalid = rows[:-1] + [dict(rows[-1], l=98)]
        self.assertEqual(sniper.confirmation(e, invalid, self.now), "INVALIDATED")
        self.now += 300
        rows.append(dict(rows[-1], t=self.now * 1000 - 300000, T=self.now * 1000 - 1))
        self.assertEqual(sniper.confirmation(e, rows, self.now), "WATCH")

    def test_opposing_gap_target(self):
        a = self.bars["15m"]
        a[-32].update(o=106, h=107, l=105, c=106)
        a[-31].update(o=106, h=107, l=103, c=103)
        a[-30].update(o=103, h=104, l=99, c=100)
        e = self.pick()
        self.assertEqual((e["tp1"], e["tp2"]), (104, 110))

    @patch("app.send")
    @patch("app.httpx.Client")
    @patch("app.intelligence")
    def test_end_to_end_scan(self, mcp, client, send):
        history = []
        s = Mock(users={1})
        s.memory.recent.side_effect = lambda *args: list(history)

        def record(kind, event, ref):
            if kind == "sniper_sent":
                history.insert(0, event)
            return True

        s.memory.record.side_effect = record

        def source(_, name, **kw):
            if name == "market_snapshot":
                return {"BTC": self.x}
            return {"bars": self.bars[kw["interval"]]}

        mcp.side_effect = source
        with patch("app.UNIVERSE", ("BTC",)):
            self.assertTrue(sniper.scan_once(s, self.end))
            _, rows = self.setup_follow()
            direct = client.return_value.__enter__.return_value.post
            direct.return_value.json.return_value = rows
            for elapsed in (300, 600, 900):
                self.now = self.end + elapsed
                self.tape.update(start=self.now - 900, end_exclusive=self.now)
                self.hl["end_exclusive"] = self.x["summary"]["closed_at"] = (
                    self.now // 900 * 900
                )
                self.x["observed"] = self.now
                if elapsed == 900:
                    self.bars["15m"].append(
                        dict(
                            self.bars["15m"][-1],
                            t=self.end * 1000,
                            T=self.now * 1000 - 1,
                        )
                    )
                self.assertTrue(sniper.scan_once(s, self.now))
            self.assertEqual(
                [e["phase"] for e in reversed(history)], ["ARMED", "WATCH", "TRIGGERED"]
            )
            self.assertEqual(send.call_count, 3)
            self.assertEqual(direct.call_count, 3)
            for call in direct.call_args_list:
                self.assertEqual(call.args[0], "https://api.hyperliquid.xyz/info")
                self.assertEqual(call.kwargs["json"]["type"], "candleSnapshot")

    def test_heavy_retest_cannot_trigger(self):
        e, rows = self.setup_follow()
        rows[-3]["v"] = 2000
        self.assertEqual(sniper.confirmation(e, rows, self.now), "WATCH")

    @patch("app.httpx.post")
    def test_grok_disabled_or_insecure(self, post):
        e = self.pick()
        for url, key in [("", ""), ("https://example.invalid", ""), ("http://example.invalid", "test")]:
            with patch.dict(os.environ, GROK_WEBHOOK_URL=url, GROK_WEBHOOK_KEY=key):
                with patch("app.threading.Thread") as thread:
                    sniper.grok_wake(dict(e, phase="RETEST"), self.end, "alert", Mock())
                    thread.assert_not_called()
        post.assert_not_called()

    @patch.dict(os.environ, GROK_WEBHOOK_URL="https://example.invalid/private", GROK_WEBHOOK_KEY="test-secret")
    @patch("app.threading.Thread")
    @patch("app.httpx.post")
    @patch("app.send")
    @patch("app.collect_scan")
    @patch("builtins.print")
    @patch("app.reserve_wake", return_value=True)
    def test_grok_phases_and_failure_isolation(self, reserve, log, collect, send, post, thread):
        thread.side_effect = lambda target, **kw: Mock(start=target)
        post.side_effect = [TimeoutError("test-secret"), Mock(status_code=200)]
        e = self.pick()
        s = Mock(users={1})
        s.memory.recent.return_value = []
        for phase in ("ARMED", "WATCH", "RETEST", "TRIGGERED", "WATCH_ONLY", "INVALIDATED"):
            item = dict(e, phase=phase)
            collect.return_value = ({"BTC": True}, [item, item])
            sniper.scan_once(s, self.end)
        s.memory.record.return_value = False
        collect.return_value = ({"BTC": True}, [e])
        sniper.scan_once(s, self.end)
        self.assertEqual(send.call_count, 6)
        self.assertEqual(post.call_count, 2)
        for call, phase in zip(post.call_args_list, ["RETEST", "TRIGGERED"]):
            self.assertEqual(call.kwargs["headers"]["Authorization"], "Bearer test-secret")
            self.assertFalse(call.kwargs["follow_redirects"])
            self.assertEqual(call.kwargs["json"]["phase"], phase)
            self.assertTrue(call.kwargs["json"]["alert_only"])
        self.assertNotIn("test-secret", str(log.call_args_list))
        self.assertNotIn("example.invalid", str(log.call_args_list))
        s.venue.send.assert_not_called()


class OpenMarketTests(unittest.TestCase):
    def setUp(self):
        env = patch.dict(os.environ, OPENMARKET_RELAY_TOKEN="z"*48,
                         RAILWAY_PUBLIC_DOMAIN="hyperp.example",
                         GROK_WEBHOOK_URL="https://example.invalid/wake",
                         GROK_WEBHOOK_KEY="outbound")
        env.start()
        self.addCleanup(env.stop)
        self.url = "/v1/openmarket?token=" + "z"*48
        self.client = TestClient(app)
        app.state.memory = Memory(os.environ["TEST_DATABASE_URL"], uuid.uuid4().hex)
        post = patch("app.httpx.post", return_value=Mock(status_code=200))
        self.post = post.start()
        self.addCleanup(post.stop)

    def test_reject(self):
        for url in ("/v1/openmarket", "/v1/openmarket?token=no"):
            self.assertEqual(self.client.post(url, content="SOL").status_code, 404)
        for body, expected in [(b"", 400), (b"{", 400), (b"x"*16385, 413)]:
            self.assertEqual(self.client.post(self.url, content=body).status_code, expected)
        self.post.assert_not_called()

    def test_relay(self):
        data = {"symbol": "SOLUSDT", "price": 60.73, "phase": "TRIGGERED", "alert_only": False}
        res = self.client.post(self.url, json=data)
        self.assertTrue(res.json()["accepted"])
        kw = self.post.call_args.kwargs
        self.assertEqual(kw["headers"], {"Authorization": "Bearer outbound"})
        self.assertFalse(kw["follow_redirects"])
        self.assertEqual(kw["json"]["openmarket"], data)
        self.assertTrue(kw["json"]["alert_only"])
        self.assertEqual(kw["json"]["phase"], "OPENMARKET_ALERT")
        self.assertTrue(self.client.post(self.url, json=data).json()["duplicate"])
        self.post.assert_called_once()
        self.client.post(self.url, content="SOLUSDT below 60.76")
        self.assertEqual(self.post.call_args.kwargs["json"]["openmarket"], "SOLUSDT below 60.76")

    def test_failure(self):
        self.post.return_value.status_code = 401
        self.assertEqual(self.client.post(self.url, content="SOL").status_code, 502)
        self.post.side_effect = sniper.httpx.ReadTimeout("private")
        self.assertEqual(self.client.post(self.url, content="SOL").status_code, 502)
        self.assertEqual(self.client.post(self.url, content="SOL").status_code, 503)
        self.assertEqual(self.post.call_count, 2)

    def test_limit(self):
        for n in range(12):
            self.assertEqual(self.client.post(self.url, json={"n": n}).status_code, 200)
        self.assertEqual(self.client.post(self.url, content="new").status_code, 429)

class ReviewTests(unittest.TestCase):
    def test_pressure_windows(self):
        tape = dict(start=0, end_exclusive=900, buy=9, sell=1, cvd_change=8,
                    oi_change=1, move_bps=2, possible_absorption="passive_selling", raw="private")
        flow = sniper.review_flow({"flow_15m":tape, "flow_5m":tape}, 900)
        self.assertEqual(list(flow), ["15m"])
        self.assertNotIn("raw", flow["15m"])
        self.assertEqual(flow["15m"]["possible_absorption"], "passive_selling")
        self.assertFalse(sniper.review_flow({"flow_15m":tape}, 1200))

    def test_break_required_both_sides(self):
        for side in ("LONG", "SHORT"):
            e = dict(side=side, born=0, coin="BTC", key="key", phase="TRIGGERED")
            bars = [dict(h=h,l=l,c=c,t=0) for h,l,c in (
                (3,1,2),(5,2,3),(3,2,3),(4,2,3),(3,1,2.5),(3,1,1.5))]
            if side == "SHORT":
                bars = [dict(h=10-z["l"],l=10-z["h"],c=10-z["c"],t=0) for z in bars]
            self.assertIsNone(sniper.structure_failure(e,bars[:-1]))
            self.assertTrue(sniper.structure_failure(e,bars))
            invalid = dict(e,phase="INVALIDATED")
            self.assertEqual(list(sniper.signal_event([e],[invalid,invalid])), [invalid])
            self.assertFalse(list(sniper.signal_event([invalid,e],[e])))

    @patch("bot.httpx.Client")
    def test_journal_private_and_opt_in(self, client):
        import bot
        with patch.dict(os.environ, HL_JOURNAL_ADDRESS=""):
            self.assertIn("off",bot.mainnet_journal())
        with patch("bot.send") as send:
            handle({"message":{"from":{"id":1},"chat":{"id":1,"type":"group"},"text":"/journal"}},None,None,{1})
            send.assert_not_called()
        client.assert_not_called()

    @patch.dict(os.environ, HL_JOURNAL_ADDRESS="0x"+"1"*40)
    @patch("bot.httpx.Client")
    def test_journal_funding_and_fees(self, client):
        import bot
        now = int(time.time()*1000)-1000
        post = client.return_value.__enter__.return_value.post
        fill = dict(coin="SOL",time=now,closedPnl="10",fee="0.25",feeToken="USDC")
        post.return_value.raise_for_status.return_value.json.side_effect = [
            [fill, dict(fill,closedPnl="0",fee="0.15"),dict(fill,coin="@1")],
            [dict(time=now,delta=dict(coin="SOL",usdc="-0.20"))], [fill]*500]
        self.assertIn("Total net +9.4000",bot.mainnet_journal())
        self.assertEqual([c.kwargs["json"]["type"] for c in post.call_args_list],
                         ["userFillsByTime","userFunding"])
        self.assertIn("withheld",bot.mainnet_journal())

    @patch("app.time.time",return_value=925)
    def test_pressure_warning(self, clock):
        e = dict(key="one", phase="ARMED", coin="ZEC", side="LONG", born=600, zone=[99,101])
        x = dict(observed=920, flow_5m=dict(start=600, end_exclusive=900, buy=90, sell=10,
            cvd_change=80, oi_change=-22, move_bps=-3, possible_absorption="passive_selling"))
        bars = [dict(l=99,h=100)]
        w = sniper.pressure_warning(e,bars,x,900)
        self.assertIn("Possible absorption",sniper.alert_text(w,900))
        self.assertEqual(list(sniper.signal_event([e],[w,w])),[w])
        invalid = dict(e, phase="INVALIDATED")
        self.assertEqual(list(sniper.signal_event([e],[w,invalid])),[invalid])
        self.assertIsNone(sniper.pressure_warning(dict(e,side="SHORT"),bars,x,900))
        self.assertIsNone(sniper.pressure_warning(e,[dict(l=102,h=104)],x,900))


@patch.dict(os.environ, FOMO_API_KEY="fake-key")
@patch("fomo.httpx.post")
@patch("fomo.httpx.get")
class FomoTests(unittest.TestCase):
    def query(self, get, *, verified=True, user=7, chat="private", name="@alice"):
        get.return_value.raise_for_status.return_value.json.return_value = {
            "handle": "Alice", "wallets": {"evm": "0x" + "b"*40, "solana": "A"*44},
            "verified": {"evm": verified, "solana": True},
        }
        msg = {"from": {"id": user}, "chat": {"type": chat, "id": user},
               "text": "/fomo " + name}
        self.memory = Mock()
        with patch("bot.telegram", side_effect=lambda method, payload: payload["text"]) as self.api:
            return handle({"message": msg}, None, self.memory, {7})

    def test_recent_only(self, get, post):
        now = int(time.time()*1000)
        fill = dict(time=now, coin="BTC", dir="Open Long", sz="1", px="42")
        post.return_value.raise_for_status.return_value.json.return_value = [
            fill, dict(fill, time=now-8*86400000, coin="OLD"), dict(fill, dir="Buy")]
        result = self.query(get)
        self.assertIn("BTC Open Long", result)
        self.assertNotIn("OLD", result)
        self.assertNotIn("Buy", result)
        self.assertEqual(get.call_args.kwargs["headers"]["Authorization"], "Bearer fake-key")
        self.assertEqual(post.call_args.kwargs["json"]["user"], "0x"+"b"*40)
        self.assertNotIn("headers", post.call_args.kwargs)

    def test_access(self, get, post):
        self.assertIsNone(self.query(get, user=8))
        self.assertIsNone(self.query(get, chat="group"))
        self.assertIn("Usage", self.query(get, name="../bad"))
        os.environ.pop("FOMO_API_KEY")
        self.assertIn("disabled", self.query(get))
        get.assert_not_called()

    def test_unverified(self, get, post):
        result = self.query(get, verified=False)
        self.assertIn("EVM</b>\nunverified", result)
        self.assertIn("A"*44, result)
        post.assert_not_called()

    def test_errors(self, get, post):
        import httpx
        post.side_effect = httpx.ReadTimeout("timeout")
        self.assertIn("activity unavailable", self.query(get))
        get.return_value.status_code = 401
        self.assertIn("denied", self.query(get))
        get.return_value.status_code = 429
        self.assertIn("limit", self.query(get))
        get.side_effect = httpx.ReadTimeout("timeout")
        self.assertIn("unavailable", self.query(get))

    def test_copy_and_save(self, get, post):
        post.return_value.raise_for_status.return_value.json.return_value = []
        result = self.query(get)
        self.assertIn("Saved to /wallets", result)
        payload = self.api.call_args.args[1]
        keys = payload["reply_markup"]["inline_keyboard"]
        self.assertEqual([r[0]["copy_text"]["text"] for r in keys], ["0x"+"b"*40, "A"*44])
        self.assertEqual(payload["parse_mode"], "HTML")
        self.assertIn("<code>"+"A"*44+"</code>", result)
        uid, wallets = self.memory.save_wallets.call_args.args
        self.assertEqual(uid, 7)
        self.assertEqual(wallets[0].address, "0x"+"b"*40)
        get.return_value.status_code = 404
        self.query(get)
        self.memory.save_wallets.assert_not_called()

    @patch("bot.telegram")
    def test_private_history(self, api, get, post):
        m = Mock()
        msg = {"from": {"id": 7}, "chat": {"type": "private", "id": 7}, "text": "/wallets"}
        handle({"message": msg}, None, m, {8})
        m.wallet_history.assert_not_called()
        m.wallet_history.return_value = []
        handle({"message": msg}, None, m, {7})
        self.assertIn("No saved", api.call_args.args[1]["text"])
        m.wallet_history.return_value = [("alice","EVM","0x"+"b"*40,False,"2027-01-01 00:00")]*7
        handle({"message": msg}, None, m, {7})
        keys = api.call_args.args[1]["reply_markup"]["inline_keyboard"]
        self.assertEqual(keys[0][0]["copy_text"]["text"], "0x"+"b"*40)
        self.assertEqual(keys[-1][0]["callback_data"], "/wallets 2")
        cb = {"id":"cb","from":{"id":7},"message":msg,"data":"/wallets 2"}
        handle({"callback_query":cb}, None, m, {7})
        m.wallet_history.assert_called_with(7, 7, 6)
        get.assert_not_called()
        post.assert_not_called()


    @patch.dict("bot._boards",clear=True)
    @patch("bot.telegram")
    def test_top_perps(self, api, get, post):
        m = Mock()
        msg = {"from":{"id":7},"chat":{"type":"private","id":7},"text":"/top perps"}
        data = get.return_value.raise_for_status.return_value.json
        data.return_value = {"data":{"leaderboard":[{"user":{"handle":f"t{i}"},"perpsPnl":-1234}
                                                    for i in range(25)]}}
        handle({"message":msg},None,m,{8})
        get.assert_not_called()
        handle({"message":msg},None,m,{7})
        self.assertEqual(get.call_args.kwargs["params"],{"limit":25,"window":"7d"})
        self.assertTrue(get.call_args.args[0].endswith("/leaderboard/perps"))
        def button(i):
            return api.call_args.args[1]["reply_markup"]["inline_keyboard"][i][0]["callback_data"]
        def tap(action):
            handle({"callback_query":{"from":{"id":7},"message":msg,"id":"q","data":action}},None,m,{7})
        self.assertIn("-$1,234.00",api.call_args.args[1]["text"])
        tap(button(-1))
        self.assertIn("@t5 ",api.call_args.args[1]["text"])
        self.assertEqual(get.call_count,1)
        m.save_wallets.assert_not_called()
        action = button(0)
        data.return_value = {"handle":"t5","wallets":{"evm":"0x"+"b"*40,"solana":"A"*44},
                             "verified":{"evm":True,"solana":True}}
        post.return_value.raise_for_status.return_value.json.return_value = []
        tap(action)
        self.assertIn("t5",str(get.call_args))
        self.assertEqual([w.chain for w in m.save_wallets.call_args.args[1]],["EVM"])
        self.assertEqual(api.call_args.args[1]["reply_markup"]["inline_keyboard"][0][0]["copy_text"]["text"],"0x"+"b"*40)
        with patch("bot.time.monotonic",return_value=1e14):
            tap(action)
        self.assertIn("expired",api.call_args.args[1]["text"])
        self.assertEqual(get.call_count,2)

    def test_board_failures(self,get,post):
        from fomo import perps_board
        self.assertIn("Unsupported",perps_board("bad"))
        get.assert_not_called()
        get.return_value.status_code = 429
        self.assertIn("limit",perps_board("30d"))
        get.return_value.status_code = 200
        get.return_value.raise_for_status.return_value.json.return_value = {"bad":[]}
        self.assertIn("Unexpected",perps_board("24h"))
        post.assert_not_called()


@unittest.skipUnless(os.getenv("TEST_DATABASE_URL"), "Use disposable PostgreSQL")
class WalletDatabase(unittest.TestCase):
    def test_history(self):
        from fomo import Wallet
        url, account = os.environ["TEST_DATABASE_URL"], uuid.uuid4().hex
        m = Memory(url, account)
        a = Wallet("Alice", "EVM", "0x"+"A"*40, True)
        b = Wallet("alice", "EVM", "0x"+"a"*40, False)
        m.save_wallets(1, [a])
        m.save_wallets(1, [Wallet("Alice","Solana",x*44,True) for x in ("a","A")])
        m.save_wallets(1, [b])
        m = Memory(url, account)
        rows = m.wallet_history(1, 10, 0)
        self.assertEqual(len(rows), 3)
        self.assertEqual(rows[0][:4], ("alice","EVM",b.address,False))
        self.assertEqual(m.wallet_history(1, 2, 1), rows[1:])
        self.assertEqual(m.wallet_history(2, 10, 0), [])
        self.assertEqual(Memory(url, uuid.uuid4().hex).wallet_history(1, 10, 0), [])
