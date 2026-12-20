import unittest, os, time, uuid
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import Mock, patch
from fastapi.testclient import TestClient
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
