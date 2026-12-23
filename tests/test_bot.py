import json
import re
import sys
import tempfile
import unittest
from datetime import date, datetime, time as dtime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "python"))

import bind
import bot


def rising_closes(start=100.0, step=0.08, n=20):
    return [start + step * i for i in range(n)]


class SignalTests(unittest.TestCase):
    def test_uptrend_picks_leveraged_long(self):
        closes = rising_closes()  # 100 -> 101.52, prev close 100
        s = bot.score_theme("QQQ", closes, [1000.0] * len(closes), 100.0)
        self.assertIsNotNone(s)
        self.assertEqual(s.symbol, "TQQQ")
        self.assertEqual(s.direction, 1)
        self.assertGreater(s.intraday_ret, 0.01)

    def test_downtrend_picks_inverse(self):
        closes = rising_closes(start=101.52, step=-0.08)
        s = bot.score_theme("SMH", closes, [1000.0] * len(closes), 101.52)
        self.assertIsNotNone(s)
        self.assertEqual(s.symbol, "SOXS")
        self.assertEqual(s.direction, -1)

    def test_flat_day_no_signal(self):
        closes = [100.0, 100.01, 99.99, 100.0, 100.02, 99.98, 100.0, 100.01]
        self.assertIsNone(bot.score_theme("SPY", closes, [1.0] * 8, 100.0))

    def test_momentum_fighting_trend_no_signal(self):
        # up vs prev close but falling hard over the last 30 minutes
        closes = [100.0, 101.0, 102.0, 102.5, 102.4, 102.2, 101.9, 101.5, 101.2, 101.0]
        self.assertIsNone(bot.score_theme("QQQ", closes, [1.0] * len(closes), 100.0))

    def test_choose_strongest(self):
        a = bot.score_theme("QQQ", rising_closes(step=0.05), [1.0] * 20, 100.0)
        b = bot.score_theme("IBIT", rising_closes(step=0.15), [1.0] * 20, 100.0)
        self.assertEqual(bot.choose_theme([a, b]).underlying, "IBIT")
        self.assertIsNone(bot.choose_theme([]))


class SizingTests(unittest.TestCase):
    def test_clips_respect_24pct_cap_and_90pct_gross(self):
        clips = bot.clip_sizes(100_000.0)
        self.assertAlmostEqual(sum(clips), 90_000.0, delta=1.0)
        self.assertTrue(all(c <= 24_000.0 for c in clips))
        self.assertEqual(len(clips), 4)

    def test_clips_zero_equity(self):
        self.assertEqual(bot.clip_sizes(0), [])


class RiskTests(unittest.TestCase):
    def test_daily_stop(self):
        self.assertEqual(bot.risk_action(-0.012, 0.0, None), "flatten_done")
        self.assertEqual(bot.risk_action(-0.02, 0.01, None), "flatten_done")

    def test_profit_lock(self):
        self.assertEqual(bot.risk_action(0.025, 0.025, None), "flatten_done")

    def test_trailing_lock(self):
        self.assertEqual(bot.risk_action(0.012, 0.02, None), "flatten_done")
        # not armed below +0.8% peak
        self.assertIsNone(bot.risk_action(-0.004, 0.005, None))
        # small giveback holds
        self.assertIsNone(bot.risk_action(0.016, 0.02, None))

    def test_position_stop(self):
        self.assertEqual(bot.risk_action(-0.005, 0.0, -0.03), "flatten_theme")
        self.assertIsNone(bot.risk_action(0.005, 0.005, -0.01))


class ScheduleTests(unittest.TestCase):
    def test_sessions_and_flat_times(self):
        self.assertEqual(bot.flat_time(date(2026, 12, 23)), dtime(15, 45))
        self.assertEqual(bot.flat_time(date(2026, 12, 24)), dtime(12, 45))
        self.assertIsNone(bot.flat_time(date(2026, 12, 25)))
        self.assertIsNone(bot.session_close(date(2026, 12, 26)))

    def at(self, day, hh, mm):
        return datetime(day.year, day.month, day.day, hh, mm, tzinfo=bot.ET)

    def test_entry_windows(self):
        d = date(2026, 12, 23)
        self.assertFalse(bot.entry_allowed(self.at(d, 9, 40), 0, False, False, None))
        self.assertTrue(bot.entry_allowed(self.at(d, 10, 0), 0, False, False, None))
        # late first entry needs strength
        self.assertFalse(bot.entry_allowed(self.at(d, 14, 0), 0, False, False, None))
        self.assertTrue(bot.entry_allowed(self.at(d, 14, 0), 0, True, False, None))
        # second theme needs strength, third never
        self.assertFalse(bot.entry_allowed(self.at(d, 10, 30), 1, False, False, None))
        self.assertTrue(bot.entry_allowed(self.at(d, 10, 30), 1, True, False, None))
        self.assertFalse(bot.entry_allowed(self.at(d, 10, 30), 2, True, False, None))
        # done / non-session / flat window
        self.assertFalse(bot.entry_allowed(self.at(d, 10, 0), 0, True, True, None))
        self.assertFalse(bot.entry_allowed(self.at(date(2026, 12, 25), 10, 0), 0, True, False, None))
        self.assertFalse(bot.entry_allowed(self.at(d, 15, 50), 0, True, False, None))
        # early-close day flat window starts 12:45
        self.assertFalse(bot.entry_allowed(self.at(date(2026, 12, 24), 12, 50), 0, True, False, None))

    def test_cooldown(self):
        d = date(2026, 12, 23)
        flat_at = self.at(d, 10, 0)
        self.assertFalse(bot.entry_allowed(self.at(d, 10, 10), 1, True, False, flat_at))
        self.assertTrue(bot.entry_allowed(self.at(d, 10, 16), 1, True, False, flat_at))


class TaggingAndNonceTests(unittest.TestCase):
    def test_client_order_id(self):
        self.assertEqual(bot.client_order_id("ABCDEF12", 7), "mf1.abcdef12.7")

    def test_bind_nonce_format_and_determinism(self):
        n1 = bind.compute_bind_nonce("predicted-stocks-week-01", "acct-1", "agt_x")
        n2 = bind.compute_bind_nonce("predicted-stocks-week-01", "acct-1", "agt_x")
        n3 = bind.compute_bind_nonce("predicted-stocks-week-01", "acct-2", "agt_x")
        self.assertEqual(n1, n2)
        self.assertNotEqual(n1, n3)
        self.assertRegex(n1, r"^mf1:[a-z2-7]{40}$")


class DryRunTickTests(unittest.TestCase):
    def make_bot(self, bars):
        tmp = tempfile.mkdtemp()
        cfg = bot.Config(api_key="", commit8="abcdef12", base_url="https://api.predicted.gg",
                         state_path=Path(tmp) / "state.json", live=False, poll_sec=60)
        return bot.Bot(cfg, bars_fn=lambda sym, day: bars.get(sym))

    def test_dry_run_entry_tick(self):
        closes = rising_closes()
        bars = {u: (closes, [1000.0] * len(closes), 100.0) for u in bot.THEMES}
        bars["TQQQ"] = (rising_closes(step=0.2), [1000.0] * 20, 100.0)
        b = self.make_bot(bars)
        now = datetime(2026, 12, 23, 10, 0, tzinfo=bot.ET)
        self.assertEqual(b.tick(now), "entered")
        state = json.loads(b.cfg.state_path.read_text())
        self.assertEqual(state["days"]["2026-12-23"]["themes"], 1)
        self.assertGreaterEqual(state["seq"], 4)  # 4 clips tagged

    def test_dry_run_no_signal(self):
        flat = [100.0] * 20
        bars = {u: (flat, [1.0] * 20, 100.0) for u in bot.THEMES}
        b = self.make_bot(bars)
        now = datetime(2026, 12, 23, 10, 0, tzinfo=bot.ET)
        self.assertEqual(b.tick(now), "no-signal")

    def test_non_session_idle(self):
        b = self.make_bot({})
        now = datetime(2026, 12, 25, 10, 0, tzinfo=bot.ET)
        self.assertEqual(b.tick(now), "idle")


if __name__ == "__main__":
    unittest.main()
