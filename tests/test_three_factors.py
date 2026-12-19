import unittest
from datetime import date

import pandas as pd

from prime.factors import channel_revenue_factors, three_factor_revenue, weekly_revenue_factors


class ThreeFactorTests(unittest.TestCase):
    end = date(2026, 1, 15)

    def setUp(self):
        self.daily = pd.DataFrame({
            "payments_complete": True, "payment_quality": "ok",
            "subscription_quality": "reconciled",
            "active_subs_eod": [7, 13, 10, 10, 10, 8, 12] + [20] * 7 + [9999],
            "payments_count": [1] * 7 + [4] * 8,
            "total_revenue": [100] * 7 + [480] * 8,
        }, index=pd.date_range("2026-01-01", periods=15))

    def test_substitutions(self):
        two = weekly_revenue_factors(self.daily, self.end)
        three = three_factor_revenue(self.daily, self.end)
        self.assertEqual(three["previous"], (10, .7, 100))
        self.assertEqual(three["current"], (20, 1.4, 120))
        self.assertAlmostEqual(three["base_effect"], 700)
        self.assertAlmostEqual(three["frequency_effect"], 1400)
        self.assertAlmostEqual(three["average_payment_effect"], 560)
        self.assertAlmostEqual(three["base_effect"] + three["frequency_effect"], two["payment_count_effect"])
        self.assertAlmostEqual(three["average_payment_effect"], two["average_payment_effect"])

    def test_unavailable(self):
        for column, value in [("active_subs_eod", 0), ("active_subs_eod", float("nan")),
                              ("payments_count", 0), ("subscription_quality", "unknown"),
                              ("payments_complete", False)]:
            with self.subTest(column=column, value=value):
                daily = self.daily.copy()
                daily.loc[daily.index[:7], column] = value
                result = three_factor_revenue(daily, self.end)
                self.assertIn("previous_week", result["issues"])
                self.assertIsNone(result["base_effect"])
        result = three_factor_revenue(self.daily.drop(self.daily.index[8]), self.end)
        self.assertIn("current_week", result["issues"])

    def test_channel_with_no_payments_in_first_week(self):
        total = weekly_revenue_factors(self.daily, self.end)
        channels = pd.DataFrame({
            "day": pd.to_datetime(["2026-01-01", "2026-01-08", "2026-01-08"]),
            "channel": ["organic", "organic", "crm"],
            "payments_count": [7, 7, 21],
            "total_revenue": [700, 840, 2520],
        })
        result = channel_revenue_factors(channels, total)
        self.assertIsNone(result["reason"])
        self.assertEqual(result["leading"]["channel"], "crm")
        self.assertEqual(result["leading"]["delta"], 2520)
        self.assertIsNone(result["leading"]["payment_count_effect"])
        self.assertIsNone(result["leading"]["average_payment_effect"])
        self.assertEqual(sum(row["delta"] for row in result["channels"]), 2660)

    def test_invalid_channels_with_matching_weekly_totals(self):
        total = weekly_revenue_factors(self.daily, self.end)
        for count, revenue in [(-1, 100), (1.5, 100), (1, -100), (0, 100), (1, 0)]:
            with self.subTest(count=count, revenue=revenue):
                channels = pd.DataFrame({
                    "day": pd.to_datetime(["2026-01-01", "2026-01-01", "2026-01-08"]),
                    "channel": ["organic", "crm", "organic"],
                    "payments_count": [count, 7 - count, 28],
                    "total_revenue": [revenue, 700 - revenue, 3360],
                })
                result = channel_revenue_factors(channels, total)
                self.assertEqual(result["reason"], "channel_totals_mismatch")
                self.assertIsNone(result["leading"])
