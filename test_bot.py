#!/usr/bin/env python3
"""Unit tests for day-trader-bot scoring, news parsing, and time helpers."""

import unittest

import bot


class TestBotLogic(unittest.TestCase):
    def test_analyze_news_items_detects_red_flags_and_positives(self):
        news = {
            "moves": [{"ticker": "XYZ", "pct": -6.5}],
            "items": [
                {
                    "ticker": "XYZ",
                    "title": "XYZ announces secondary offering of 10M shares",
                    "summary": "Company files for dilution.",
                    "tags": ["offering"],
                },
                {
                    "ticker": "ABC",
                    "title": "ABC beats estimates and raises guidance",
                    "summary": "Strong quarter.",
                    "tags": ["earnings"],
                },
            ],
        }
        count, pct, flags, pos = bot.analyze_news_items("XYZ", news)
        self.assertEqual(count, 1)
        self.assertEqual(pct, -6.5)
        self.assertIn("secondary offering", flags)
        self.assertIn("dilution", flags)
        self.assertEqual(pos, [])

        count2, pct2, flags2, pos2 = bot.analyze_news_items("ABC", news)
        self.assertEqual(count2, 1)
        self.assertIsNone(pct2)
        self.assertEqual(flags2, [])
        self.assertIn("beats", pos2)
        self.assertIn("raises guidance", pos2)

    def test_score_candidate_prefers_triggered_positive_edge_over_red_flag(self):
        good = bot.CandidateResult(
            symbol="NVDA",
            setup="orb",
            entry_status="triggered",
            entry_price=150.0,
            stop=148.0,
            target=154.0,
            risk_per_share=2.0,
            reward_risk=2.0,
            mc_p_target=0.36,
            mc_p_stop=0.44,
            mc_p_neither=0.20,
            mc_avg_r=0.18,
            hist_fired=20,
            hist_avg_r=0.12,
            positive_catalysts=["upgrade"],
        )
        bad = bot.CandidateResult(
            symbol="BAD",
            setup="orb",
            entry_status="waiting",
            entry_price=50.0,
            stop=49.0,
            target=52.0,
            risk_per_share=1.0,
            reward_risk=2.0,
            mc_p_target=0.15,
            mc_p_stop=0.65,
            mc_p_neither=0.20,
            mc_avg_r=-0.22,
            hist_fired=18,
            hist_avg_r=-0.15,
            red_flags=["trading halt"],
        )
        good_score, _ = bot.score_candidate(good)
        bad_score, _ = bot.score_candidate(bad)
        self.assertGreater(good_score, bad_score)
        self.assertGreater(good_score, 40.0)
        self.assertLess(bad_score, -40.0)

    def test_last_closed_entry_time(self):
        self.assertEqual(
            bot.last_closed_entry_time({"trigger": {"time": "10:15 AM"}}),
            "10:15 AM",
        )
        self.assertEqual(
            bot.last_closed_entry_time({"trigger": None, "last": {"bar_start": "09:45"}}),
            "9:50 AM",
        )
        self.assertEqual(
            bot.last_closed_entry_time({"trigger": None, "last": {"bar_start": "12:55"}}),
            "1:00 PM",
        )


if __name__ == "__main__":
    unittest.main()
