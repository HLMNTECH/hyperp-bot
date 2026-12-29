import unittest
from unittest.mock import Mock, patch

import app
from storm_watch import StormWatch, classify, profile


def candles(end):
    return [dict(o=50000, c=50000 + i % 2, l=49980, h=50020, v=10,
                 t=(end - i*300)*1000, T=(end - (i-1)*300)*1000 - 1)
            for i in range(40, 0, -1)]


class StormTests(unittest.TestCase):
    end = 1800000300

    def setUp(self):
        self.b = candles(self.end)
        self.w = StormWatch()
        self.s = Mock(users={1})
        self.s.memory.recent.return_value = []

    def read(self, **flow):
        return classify(self.b, flow, profile(self.b[-32:-2]))

    def test_balance_profile_and_dry_data(self):
        self.assertEqual(self.read()["state"], "BALANCE")
        self.assertEqual(self.read()["profile"], dict(val=50000, poc=50025, vah=50050))
        self.b[-1]["v"] = 0
        self.assertIsNone(self.read())

    def test_squeeze_and_flow(self):
        for bar in self.b[-14:]:
            bar.update(l=49999, h=50001, c=50001)
        self.assertEqual(self.read()["state"], "COMPRESSION")
        self.assertEqual(self.read(oi_change=-1, cvd_change=9)["state"], "COMPRESSION")
        alert = self.read(oi_change=1, cvd_change=9)
        self.assertEqual((alert["state"], alert["bias"]), ("PRESSURE", "up"))

    def test_absorption_both_edges(self):
        for c, tag, bias in [(50020, "passive_selling", "down"),
                              (49980, "passive_buying", "up")]:
            self.b[-1]["c"] = c
            e = self.read(possible_absorption=tag, oi_change=1, cvd_change=2)
            self.assertEqual((e["state"], e["bias"]), ("PRESSURE", bias))

    def test_sweep_then_break_both_directions(self):
        for sign, bias in [(1, "down"), (-1, "up")]:
            self.b = candles(self.end)
            self.b[-1]["h" if sign > 0 else "l"] = 50000 + sign*40
            self.b[-1]["v"] = 21
            self.assertEqual(self.read()["state"], "EXHAUSTION")
            self.b[-2] = self.b[-1].copy()
            self.b[-1].update(l=49950, h=50050, c=50000-sign*40)
            e = self.read()
            self.assertEqual((e["state"], e["bias"]), ("REVERSAL", bias))

    def test_dedupe_gap_and_cooldown(self):
        self.b[-1].update(c=50050, h=50060, v=21)
        e = self.w.update(self.b, {}, self.end)
        self.assertEqual(e["state"], "EXPANSION")
        self.assertFalse(self.w.notify(e))
        self.assertTrue(self.w.notify(dict(e, after_compression=True)))
        self.assertIsNone(self.w.update(self.b, {}, self.end))
        self.assertIsNone(self.w.update(self.b, {}, self.end+300))
        self.w.tight_until = self.end + 1800
        e = self.w.update(self.b, {}, self.end+900)
        self.assertFalse(e["after_compression"])
        self.assertFalse(self.w.notify(dict(e, state="REVERSAL")))
        self.assertTrue(self.w.notify(dict(e, state="REVERSAL", end=self.end+1800)))

    @patch("app.send")
    @patch("app.grok_wake")
    @patch("app.intelligence")
    @patch("app.httpx.Client")
    def test_idle_shadow_one_request_no_live_bar(self, client, intelligence, wake, send):
        post = client.return_value.__enter__.return_value.post
        self.b[-2].update(h=50060, v=30)
        self.b[-1].update(l=49910, c=49950)
        post.return_value.json.return_value = self.b + [dict(T=self.end*1000+299999)]
        with patch("app.time.time", return_value=self.end+25):
            for _ in range(2):
                self.assertTrue(app.scan_once(self.s, self.end, self.w, "shadow"))
        post.assert_called_once()
        self.assertEqual(self.w.previous, ("REVERSAL", "down"))
        intelligence.assert_not_called()
        wake.assert_not_called()
        send.assert_not_called()
        self.s.memory.record.assert_not_called()

    @patch("app.five_minutes")
    @patch("app.send")
    def test_cache_and_stale_flow(self, send, fetch):
        self.b[-1]["c"] = 50020
        flow = dict(start=self.end-300, end_exclusive=self.end, buy=30, sell=1,
                    cvd_change=29, oi_change=1, possible_absorption="passive_selling",
                    move_bps=1)
        with patch("app.time.time", return_value=self.end+25):
            for age, expected in [(26, "BALANCE"), (1, "PRESSURE")]:
                w = StormWatch()
                ctx = dict(bars=self.b, data=dict(observed=self.end+25-age, flow_5m=flow))
                app.storm_cycle(self.s, w, self.end, ctx, "shadow", False)
                self.assertEqual(w.previous[0], expected)
        fetch.assert_not_called()
        send.assert_not_called()

    @patch("app.storm_flow", return_value={})
    @patch("app.send")
    def test_opt_in_and_normal_alert_priority(self, send, flow):
        self.b[-2].update(h=50060, v=30)
        self.b[-1].update(l=49910, c=49950)
        with patch("app.time.time", return_value=self.end+25):
            for mode, existing in [("off", False), ("telegram", True), ("telegram", False)]:
                app.storm_cycle(self.s, StormWatch(), self.end, {"bars": self.b}, mode, existing)
        send.assert_called_once()
        self.assertIn("No order.", send.call_args.args[1])

    @patch("app.five_minutes", side_effect=TimeoutError)
    def test_optional_outage_does_not_retry_scanner(self, fetch):
        with patch("app.time.time", return_value=self.end+25):
            self.assertTrue(app.scan_once(self.s, self.end, self.w, "shadow"))
        fetch.assert_called_once()

    def test_light_sweep_displacement_both_sides(self):
        for sign, bias in [(1, "up"), (-1, "down")]:
            self.b = candles(self.end)
            self.b[-2].update(v=6)
            self.b[-2]["l" if sign == 1 else "h"] = 50000 - sign*45
            self.b[-1].update(l=49960, h=50040, o=50000+sign*22, c=50000+sign*24)
            self.assertNotEqual(self.read()["state"], "REVERSAL")
            self.b[-1].update(o=50000-sign*15, c=50000+sign*39)
            self.assertEqual((self.read()["state"], self.read()["bias"]), ("REVERSAL", bias))

    def test_dec29_reclaim(self):
        # Hyperliquid BTC via OpenMarket, Dec 29 2026, 07:15–11:25 UTC.
        rows = [
            [48851,48927,48840,48903,60.90146],
            [48903,48904,48856,48898,170.45318],
            [48899,48918,48839,48855,47.0131],
            [48855,48862,48690,48748,271.57804],
            [48750,48827,48728,48778,109.05216],
            [48777,48778,48569,48602,993.37867],
            [48608,48720,48561,48660,429.31649],
            [48660,48678,48604,48607,203.11832],
            [48607,48619,48450,48492,280.59405],
            [48488,48500,48410,48463,237.24296],
            [48468,48480,48255,48312,676.88512],
            [48316,48560,48301,48509,674.92536],
            [48507,48559,48441,48532,725.2326],
            [48533,48635,48532,48596,158.84703],
            [48596,48661,48579,48616,268.20241],
            [48615,48639,48585,48618,38.7295],
            [48620,48737,48600,48710,345.78186],
            [48709,48841,48686,48809,242.43692],
            [48814,48827,48740,48754,79.50769],
            [48754,48760,48673,48692,39.50207],
            [48691,48693,48622,48683,70.3416],
            [48675,48769,48660,48758,77.59501],
            [48759,48782,48724,48760,83.55224],
            [48760,48808,48752,48784,51.75608],
            [48783,48794,48729,48751,31.10345],
            [48751,48769,48716,48769,21.85674],
            [48769,48787,48739,48765,14.66898],
            [48768,48793,48734,48754,29.80411],
            [48739,48740,48624,48651,57.76792],
            [48655,48679,48617,48634,37.95617],
            [48635,48680,48617,48653,51.81234],
            [48658,48679,48647,48667,32.79988],
            [48673,48692,48629,48637,19.99611],
            [48638,48657,48615,48644,27.76404],
            [48644,48669,48618,48618,21.19074],
            [48619,48635,48558,48587,42.91678],
            [48584,48600,48533,48582,120.906],
            [48581,48607,48557,48560,27.84279],
            [48555,48579,48546,48561,93.67019],
            [48561,48561,48498,48499,265.19103],
            [48499,48509,48416,48416,369.4445],
            [48420,48452,48334,48337,635.09751],
            [48340,48365,48220,48256,520.71014],
            [48255,48304,48217,48262,280.50624],
            [48262,48343,48261,48300,106.14184],
            [48301,48315,48232,48263,90.98267],
            [48264,48280,48223,48241,67.51376],
            [48242,48259,48202,48213,111.82519],
            [48213,48266,48190,48194,169.83638],
            [48194,48255,48150,48255,102.85333],
            [48255,48339,48255,48338,106.4098],
        ]
        bars = [dict(zip(("o", "h", "l", "c", "v"), row)) for row in rows]
        watch = StormWatch()
        for i in range(40, len(bars)+1):
            event = watch.update(bars[i-40:i], {}, 1798528500+i*300)
            if i in (40, 51):
                self.assertEqual(event["state"], "EXPANSION" if i == 40 else "REVERSAL")
                self.assertEqual(event["bias"], "down" if i == 40 else "up")
            if event:
                watch.notify(event)

    def test_live_fallback_and_alignment(self):
        row = dict(start=self.end-300, end_exclusive=self.end, buy=7, sell=10,
                   cvd_change=-3, oi_change=9)
        data = dict(observed=self.end+20, flow_5m=row)
        with patch("app.time.time", return_value=self.end+25), patch(
            "app.intelligence", return_value={"BTC": data}
        ) as fetch:
            self.assertEqual(app.storm_flow({}, self.end)["oi_change"], 9)
            self.assertEqual(app.storm_flow(data, self.end)["cvd_change"], -3)
            fetch.assert_called_once()
            row.update(end_exclusive=self.end+60)
            self.assertEqual(app.storm_flow({}, self.end), {})
            fetch.side_effect = TimeoutError
            self.assertEqual(app.storm_flow({}, self.end), {})

    def test_independent_channels_and_claim(self):
        self.b[-2].update(h=50060, v=30)
        self.b[-1].update(l=49910, c=49950)
        for mode, users, fail_tg, fail_grok, tg_count, grok_count in [
            ("both", set(), False, False, 0, 1),
            ("both", {1}, True, False, 1, 1),
            ("both", {1}, False, True, 1, 1),
            ("telegram", {1}, False, False, 1, 0),
            ("grok", {1}, False, False, 0, 1),
        ]:
            self.s.users = users
            self.s.memory.record.side_effect = [True, False]
            with patch("app.time.time", return_value=self.end+25), patch(
                "app.storm_flow", return_value={}
            ), patch("app.send") as send, patch("app.httpx.post") as post, patch(
                "app.reserve_wake", return_value=True
            ), patch.dict("os.environ", GROK_WEBHOOK_URL="https://example.invalid",
                          GROK_WEBHOOK_KEY="fake"), patch(
                "app.threading.Thread", side_effect=lambda target, **kw: Mock(start=target)
            ):
                if fail_tg:
                    send.side_effect = TimeoutError
                if fail_grok:
                    post.side_effect = TimeoutError
                else:
                    post.return_value.status_code = 200
                for _ in range(2):
                    app.storm_cycle(self.s, StormWatch(), self.end, {"bars": self.b}, mode, False)
                self.assertEqual((send.call_count, post.call_count), (tg_count, grok_count))
                if grok_count:
                    self.assertTrue(post.call_args.kwargs["json"]["alert_only"])
                    self.assertEqual(post.call_args.kwargs["json"]["phase"], "REVERSAL")

    def test_private_recipient_and_receipt(self):
        import bot
        bot.verify_private.cache_clear()
        self.addCleanup(bot.verify_private.cache_clear)
        with patch("bot.telegram", side_effect=[
            {"type": "group", "id": 1}, {"type": "private", "id": 1},
            {"message_id": 42}
        ]) as api:
            with self.assertRaises(bot.Refused):
                bot.send(1, "test", private=True)
            self.assertEqual(bot.send(1, "test", private=True)["message_id"], 42)
            self.assertEqual([c.args[0] for c in api.call_args_list],
                             ["getChat", "getChat", "sendMessage"])

    def test_telegram_disabled(self):
        with patch.dict("os.environ", TELEGRAM_USERS="", TELEGRAM_TOKEN=""):
            self.assertEqual(app.telegram_users(), set())

    def test_idle_http_snapshot_contract(self):
        import httpx
        requests = []
        def respond(request):
            requests.append(request)
            row = dict(start=self.end-300, end_exclusive=self.end, buy=32, sell=6,
                       cvd_change=26, oi_change=18)
            data = {"BTC": dict(observed=self.end+5, flow_5m=row)}
            return httpx.Response(200, json={"result": {"structuredContent": data}})

        client = httpx.Client
        def offline(**kwargs):
            return client(transport=httpx.MockTransport(respond), **kwargs)

        with patch("app.httpx.Client", side_effect=offline), patch(
            "app.time.time", return_value=self.end+25
        ):
            flow = app.storm_flow({}, self.end)
        self.assertEqual(requests[0].headers["accept"], "application/json, text/event-stream")
        self.assertEqual(flow["cvd_change"], 26)
        self.assertEqual(flow["oi_change"], 18)

    def test_clock_skew_never_shifts_flow_window(self):
        row = dict(start=self.end-300, end_exclusive=self.end, buy=3, sell=1,
                   cvd_change=2, oi_change=4)
        data = dict(observed=self.end+27, flow_5m=row)
        with patch("app.time.time", return_value=self.end+25), patch(
            "app.intelligence", return_value={"BTC": data}
        ):
            self.assertEqual(app.storm_flow({}, self.end)["cvd_change"], 2)
            data["observed"] += 10
            self.assertEqual(app.storm_flow({}, self.end), {})
            data["observed"] -= 10
            row["end_exclusive"] += 1
            self.assertEqual(app.storm_flow({}, self.end), {})
