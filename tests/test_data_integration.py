"""Интеграция выгрузок, проверок и отчёта без подключения к внешним сервисам."""

import os
import unittest
from datetime import date
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import pandas as pd

from prime import analytics_data, checks, data, report
from prime.aggregate_cache import AggregateCache
from prime.alerts import detect_anomalies
from prime.factors import three_factor_revenue
from prime.metrics import period_metrics


def payment_days():
    # Отчёт на 23 августа запрашивает 10 недель истории до 22 августа включительно.
    days = pd.date_range("2026-06-13", "2026-08-22")
    return pd.DataFrame({
        "day": days, "payment_rows": 100, "payment_hours": 24, "has_sessions": True,
        "bad_amounts": 0, "payments_count": 100, "total_revenue": 30000.0,
        "new_paying_clients": 7, "failed_attempts": 0, "completed_attempts": 100,
    })


class DataIntegrationTests(unittest.TestCase):
    def test_report_uses_period_queries_and_checks_even_with_warm_cache(self):
        payments = payment_days()
        movements = pd.DataFrame({
            "day": payments["day"], "starts": 250, "ended_subs": 250,
            "active_at_start": 50000, "source_has_endings": True,
        })
        movements.loc[movements.index[-1], "ended_subs"] = 13967
        endings = movements[["day", "ended_subs"]].assign(channel="partner_telecom")
        channels = payments[["day", "payments_count", "total_revenue"]].tail(14).assign(channel="organic")
        end = date(2026, 8, 23)
        cohorts = pd.DataFrame([[date(2026, 8, 22), end, 50000, 13967]],
                               columns=["start_day", "end_day", "active", "ended"])
        with (
            TemporaryDirectory() as folder,
            patch.object(analytics_data, "get_engine") as engine,
            patch.object(data, "read_sql", side_effect=[payments, movements, endings, channels, cohorts]) as sql,
            patch.object(checks, "day_checks", wraps=checks.day_checks) as quality,
            patch.object(report, "load_cbr_rate", return_value=None),
            patch.object(report, "load_imoex", return_value=None),
            patch.object(report.log, "warning"),
        ):
            cache = AggregateCache(Path(folder))
            first = report.build_day(end, cache=cache)
            self.assertEqual(sql.call_count, 5)
            engine.reset_mock()
            second = report.build_day(end, cache=cache)
            engine.assert_not_called()
            self.assertEqual(sql.call_count, 5)
            self.assertEqual(quality.call_count, 2)

        self.assertEqual(first, second)
        self.assertEqual(first["day_metrics"]["new_paying_clients"], 7)
        self.assertEqual(first["day_metrics"]["active_subscriptions"], 50000 + 250 - 13967)
        self.assertEqual(first["day_metrics"]["churn_rate"], 13967 / 50000)
        self.assertEqual([item["ok"] for item in first["quality_checks"]], [True] * 5)
        self.assertEqual(first["new_alerts"][0]["channel"], "partner_telecom")

    def test_cache_separates_databases_with_the_same_schema(self):
        day = date(2026, 6, 13)
        first = payment_days().head(1)
        second = first.assign(total_revenue=42000.0)
        with (
            TemporaryDirectory() as folder,
            patch.dict(os.environ, PRIME_SCHEMA="prime"),
            patch.object(analytics_data, "get_engine"),
            patch.object(data, "read_sql", side_effect=[first, second]) as sql,
        ):
            cache = AggregateCache(Path(folder))
            for source, expected in [("db1", 30000), ("db2", 42000), ("db1", 30000)]:
                os.environ["PRIME_DSN"] = f"postgresql://user:example@localhost/{source}"
                daily, _ = analytics_data.load_daily(day, date(2026, 6, 14), cache=cache)
                self.assertEqual(daily.revenue.iloc[0], expected)
            self.assertEqual(sql.call_count, 2)
            self.assertFalse(any("example" in path.name for path in Path(folder).iterdir()))

    def test_missing_rows_override_apparent_full_coverage(self):
        payments = payment_days()
        payments.loc[payments.index[-1], ["payment_rows", "total_revenue"]] = [0, 1000000]
        self.check_payment_alert_blocked(payments, "no_payments_in_source", 0)

    def test_invalid_totals_cannot_trigger_revenue_drop(self):
        payments = payment_days()
        payments.loc[payments.index[-1], "total_revenue"] = 0
        self.check_payment_alert_blocked(payments, "invalid_payment_totals", 3)

    def check_payment_alert_blocked(self, payments, reason, check_index):
        with patch.object(data, "fetch_daily_payments", return_value=payments):
            daily, _ = analytics_data.load_daily(date(2026, 6, 13), date(2026, 8, 23))
        row = daily.iloc[-1]
        self.assertEqual(row["payment_quality"], reason)
        self.assertTrue(pd.isna(row["revenue"]))
        self.assertFalse(report.day_checks(row)[check_index]["ok"])
        daily["ended_subscriptions"] = 250
        daily["subscription_quality"] = "reconciled"
        alerts = detect_anomalies(daily, date(2026, 8, 22))
        self.assertEqual(alerts["revenue"]["status"], "missing_data")
        self.assertEqual(alerts["ended_subscriptions"]["status"], "normal")

    def test_pending_failed_and_missing_payments_are_distinct(self):
        days = payment_days().head(3).copy()
        days[["payments_count", "total_revenue", "new_paying_clients"]] = 0
        days["failed_attempts"] = 100
        days.loc[:1, ["payment_hours", "completed_attempts", "failed_attempts"]] = 0
        days.loc[0, "payment_rows"] = 0
        self.assertEqual(checks.payment_quality(days).tolist(), [
            "no_payments_in_source", "no_completed_payment_attempts", "ok",
        ])

    def test_empty_day_and_missing_values_are_not_confirmed(self):
        day = "2026-08-22"
        with self.assertLogs(checks.logger):
            self.assertFalse(checks.check_sessions_drop(day, pd.DataFrame()))
            self.assertFalse(checks.check_sessions_not_zero(day, pd.DataFrame({"sessions_count": [0]})))
            self.assertFalse(checks.check_negative_revenue(day, pd.DataFrame({"total_revenue": [-10]})))
        self.assertTrue(checks.check_negative_revenue(day, pd.DataFrame({"total_revenue": [0]})))
        self.assertTrue(checks.check_sessions_not_zero(day, pd.DataFrame({"sessions_count": [1]})))
        missing = pd.Series({"payment_quality": pd.NA, "subscription_quality": pd.NA})
        self.assertFalse(any(item["ok"] for item in report.day_checks(missing)))

    def test_missing_movements_do_not_silently_change_later_snapshots(self):
        payments = payment_days().tail(14)
        days = payments["day"].tolist()
        movements = pd.DataFrame({
            "day": days, "starts": 12, "ended_subs": 10,
            "active_at_start": 1000, "source_has_endings": True,
        })
        channels = movements[["day", "ended_subs"]].assign(channel="organic")
        start = days[0].date()
        end = date(2026, 8, 23)
        with (
            patch.object(data, "fetch_daily_payments", return_value=payments),
            patch.object(data, "fetch_subscription_movements", side_effect=[movements.drop(10), movements]),
            patch.object(data, "fetch_subscription_endings_by_channel", return_value=channels),
        ):
            daily, _ = analytics_data.load_daily(start, end, subscriptions=True)
            restored, _ = analytics_data.load_daily(start, end, subscriptions=True)
        self.assertEqual(daily.at[days[9], "active_subs_eod"], 1020)
        self.assertTrue(daily.loc[days[10]:, "active_subs_eod"].isna().all())
        self.assertEqual(restored.at[days[-1], "active_subs_eod"], 1028)
        last = days[-1].date()
        metrics = period_metrics(daily, last, end, churn_cohort=(1000, 10))
        self.assertIsNone(metrics["active_subscriptions"])
        self.assertEqual(metrics["issues"], {"active_subscriptions": {last: "missing_active_snapshot"}})
        self.assertEqual(metrics["ended_subscriptions"], 10)
        self.assertEqual(metrics["revenue"], 30000)
        failed = [item["name"] for item in report.day_checks(daily.iloc[-1]) if not item["ok"]]
        self.assertEqual(failed, ["Остаток активных подписок"])
        self.assertTrue(three_factor_revenue(daily, end)["issues"])
        self.assertFalse(three_factor_revenue(restored, end)["issues"])

    def test_missing_endings_differ_from_channel_mismatch(self):
        movements = pd.DataFrame({"source_has_endings": [False, True, True], "ended_subs": [0, 7, 7]})
        matching, status = checks.subscription_quality(movements, pd.Series([0, 6, 7]))
        self.assertEqual(matching.tolist(), [True, False, True])
        self.assertEqual(status.tolist(), ["no_endings_in_source", "reconciliation_failed", "reconciled"])
