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

    @patch("app.send")
    def test_opt_in_and_normal_alert_priority(self, send):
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
