"""Проверка календаря и бизнес-метрик без подключения к БД."""
import unittest
from datetime import date

import pandas as pd

from prime.analytics_data import _payment_quality
from prime.metrics import period_metrics, revenue


class MetricsTests(unittest.TestCase):
    def setUp(self):
        self.daily = pd.DataFrame({
            "payments_complete": True, "payment_quality": "ok",
            "payments_count": [1, 3, 100], "total_revenue": [100, 600, 99999],
            "new_paying_clients": [1, 2, 100], "failed_attempts": [1, 0, 0],
            "completed_attempts": [2, 4, 100], "subscription_quality": "reconciled",
            "ended_subs": [1, 2, 99], "active_subs_eod": [11, 10, 0],
            "new_subscriptions": [2, 1, 89],
        }, index=pd.date_range("2026-01-01", periods=3))

    def metrics(self, cohort=(10, 2)):
        return period_metrics(self.daily, date(2026, 1, 1), date(2026, 1, 3), churn_cohort=cohort)

    def test_only_success(self):
        self.assertEqual(revenue([{"status": s, "amount": 10}
                                  for s in ("success", "failed", "refunded", None)]), 10)
        self.assertEqual(revenue([{"amount": 20}]), 20)

    def test_weighting_snapshot_and_exclusive_end(self):
        self.assertEqual(self.metrics(), {
            "payments_count": 4, "revenue": 700, "average_payment": 175,
            "new_paying_clients": 3, "failed_payment_rate": 1 / 6,
            "ended_subscriptions": 3, "new_subscriptions": 3, "active_subscriptions": 10,
            "churn_rate": .2, "issues": {},
        })

    def test_zero_denominators(self):
        self.daily[["payments_count", "total_revenue", "new_paying_clients", "active_subs_eod"]] = 0
        result = self.metrics((0, 0))
        self.assertEqual(result["revenue"], 0)
        self.assertEqual(result["active_subscriptions"], 0)
        self.assertIsNone(result["average_payment"])
        self.assertIsNone(result["churn_rate"])
        self.assertEqual(result["failed_payment_rate"], 1 / 6)
        self.daily[["completed_attempts", "failed_attempts"]] = 0
        self.assertIsNone(self.metrics()["failed_payment_rate"])

    def test_missing_day_inside_week(self):
        week = self.daily.iloc[[0] * 7].set_axis(pd.date_range("2026-01-01", periods=7))
        missing = date(2026, 1, 4)
        result = period_metrics(week.drop(pd.Timestamp(missing)), date(2026, 1, 1), date(2026, 1, 8))
        for key in ("revenue", "ended_subscriptions"):
            self.assertIsNone(result[key])
            self.assertIn(missing, result["issues"][key])

    def test_partial_day_and_unreliable_period(self):
        self.daily["payment_hours"] = 12
        self.daily["bad_amounts"] = 0
        self.daily["has_sessions"] = True
        self.daily["payment_quality"] = _payment_quality(self.daily)
        self.daily["payments_complete"] = self.daily.payment_quality.eq("ok")
        self.assertIsNone(self.metrics()["revenue"])
        self.assertEqual(self.metrics()["ended_subscriptions"], 3)
        self.daily["subscription_quality"] = "reconciliation_failed"
        result = self.metrics()
        self.assertEqual(len(result["issues"]), 9)
        self.assertTrue(all(result[k] is None for k in result["issues"]))

    def test_invalid_cohort_and_attempts(self):
        # Недостача в первый день скрылась бы за избытком попыток во второй.
        self.daily.loc[self.daily.index[0], "failed_attempts"] = 2
        result = self.metrics((1, 2))
        self.assertIsNone(result["churn_rate"])
        self.assertIsNone(result["failed_payment_rate"])
        self.assertEqual(result["revenue"], 700)

    def test_invalid_counts_do_not_hide_in_period_totals(self):
        self.daily.loc[self.daily.index[0], "new_paying_clients"] = 2
        self.daily.loc[self.daily.index[1], "active_subs_eod"] = -1
        result = self.metrics((10, 4))
        for key in ("new_paying_clients", "active_subscriptions", "churn_rate"):
            self.assertIsNone(result[key])
            self.assertIn(key, result["issues"])
        self.assertEqual(result["revenue"], 700)

    def test_paid_amount_requires_successful_payment(self):
        for count, amount in [(0, 100), (1, 0), (-1, 100), (1, -100)]:
            with self.subTest(count=count, amount=amount):
                self.daily.loc[self.daily.index[0], ["payments_count", "total_revenue"]] = [count, amount]
                result = self.metrics()
                self.assertIsNone(result["revenue"])
                self.assertEqual(result["issues"]["revenue"], {date(2026, 1, 1): "invalid_payment_totals"})

    def test_missing_amount_check_is_not_success(self):
        self.daily["payment_hours"] = 24
        self.daily["has_sessions"] = True
        self.daily["bad_amounts"] = pd.array([0, pd.NA, 1], dtype="Int64")
        self.assertEqual(_payment_quality(self.daily).tolist(), ["ok", "invalid_amount", "invalid_amount"])
