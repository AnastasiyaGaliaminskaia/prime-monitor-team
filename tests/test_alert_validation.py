import unittest

import pandas as pd

from prime.alert_validation import backtest, baseline, evaluate, observations, summarize
from prime.alerts import RULES, detect_anomalies, update_incidents


class ValidationTests(unittest.TestCase):
    def setUp(self):
        self.daily = pd.DataFrame({
            "subscription_quality": "reconciled", "payments_complete": True,
            "ended_subscriptions": 20, "revenue": 100, "average_payment": 10,
        }, index=pd.date_range("2026-01-01", periods=70))
        self.daily.iloc[42:46, 2:] = [31, 70, 13]
        self.daily.iloc[43, :2] = ["unknown", False]

    def test_compare_to_production_day_by_day(self):
        traces = {}
        for metric, rule in RULES.items():
            v, sign = observations(self.daily, metric)
            traces[metric] = evaluate(v, *baseline(v, 8), sign, rule[3], 4)
        opened = set()
        for day in self.daily.index:
            results = detect_anomalies(self.daily, day.date())
            opened, new = update_incidents(results, opened)
            for metric, result in results.items():
                row = traces[metric].loc[day]
                self.assertEqual(row.checked, result["status"] in ("normal", "anomaly"))
                self.assertEqual(row.alarm, result["status"] == "anomaly")
                self.assertEqual(row.new, metric in new)
                self.assertEqual(row.opened, metric in opened)
                if row.checked:
                    self.assertEqual(row["median"], result["expected"])
        stats = summarize(traces["revenue"], "revenue")
        self.assertEqual((stats["alarms"], stats["incidents"], stats["max_days"]), (3, 1, 4))

    def test_grid_and_strict_threshold(self):
        self.daily.iloc[42, 2] = 30
        v, sign = observations(self.daily, "ended_subscriptions")
        self.assertFalse(evaluate(v, *baseline(v, 8), sign, .50, 4).alarm.iloc[42])
        result = backtest(self.daily, split="2026-02-14")
        self.assertEqual(len(result), 120 * 3)
        counts = result.groupby("period")[["checked", "alarms", "incidents"]].sum()
        pd.testing.assert_series_equal(counts.loc["all"], counts.loc["train"] + counts.loc["test"],
                                       check_names=False)

    def test_first_checked_day_can_open_incident(self):
        for dtype in ("Int64", "Float64"):
            with self.subTest(dtype=dtype):
                values = self.daily.revenue.iloc[:30].astype(dtype)
                values.iloc[28] = 50
                trace = evaluate(values, *baseline(values, 8), -1, .20, 4)
                self.assertFalse(trace.opened.iloc[:28].isna().any())
                self.assertTrue(trace.new.iloc[28])
                self.assertEqual(summarize(trace, "revenue")["incidents"], 1)

    def test_exact_fifteen_percent_is_not_an_alarm(self):
        values = pd.Series(100.20, index=self.daily.index)
        values.iloc[28:30] = [115.23, 115.24]
        trace = evaluate(values, *baseline(values, 8), 1, .15, 4)
        self.assertFalse(trace.alarm.iloc[28])
        self.assertTrue(trace.new.iloc[29])

    def test_isolated_signal_at_period_boundary(self):
        daily = self.daily.iloc[:35].copy()
        daily.loc[daily.index[30], "revenue"] = 50
        for split in (daily.index[30], daily.index[31]):
            with self.subTest(split=split):
                stats = backtest(daily, {"revenue": (.20,)}, split=split)
                counts = stats.query("weeks == 8 and coefficient == 4").set_index("period")
                self.assertEqual(counts.loc["all", "isolated"], 1)
                self.assertEqual(counts.loc["train", "isolated"] + counts.loc["test", "isolated"], 1)
                period = "test" if split == daily.index[30] else "train"
                self.assertEqual(counts.loc[period, "isolated"], 1)

    def test_failed_attempts_must_fit_total_with_successes(self):
        self.daily["completed_attempts"] = 2000
        self.daily["failed_attempts"] = 60
        self.daily["payments_count"] = 1940
        self.daily.loc[self.daily.index[42], "payments_count"] = 1990
        values, _ = observations(self.daily, "failed_payment_rate")
        self.assertEqual(values.iloc[41], 3.0)
        self.assertTrue(pd.isna(values.iloc[42]))

    def test_new_payers_cannot_exceed_successful_payments(self):
        self.daily["payments_count"] = 20
        self.daily["new_paying_clients"] = 20
        self.daily.loc[self.daily.index[40:43], "new_paying_clients"] = [0, -1, 21]
        values, _ = observations(self.daily, "new_paying_clients")
        self.assertEqual(values.iloc[39:41].tolist(), [20, 0])
        self.assertTrue(values.iloc[41:43].isna().all())

    def test_candidate_rules_require_quality_and_close_after_normal(self):
        self.daily["completed_attempts"] = 2000
        self.daily["failed_attempts"] = 60
        self.daily["new_paying_clients"] = 100
        self.daily.loc[self.daily.index[42:46], ["failed_attempts", "new_paying_clients"]] = [80, 65]
        self.daily.loc[self.daily.index[44], "completed_attempts"] = 900
        for metric, change in [("failed_payment_rate", .5), ("new_paying_clients", .20)]:
            values, sign = observations(self.daily, metric)
            trace = evaluate(values, *baseline(values, 8), sign, change, 4,
                             absolute=metric == "failed_payment_rate")
            self.assertFalse(trace.checked.iloc[27])
            self.assertFalse(trace.checked.iloc[43])
            self.assertEqual(trace.new.sum(), 1)
            self.assertTrue(trace.opened.iloc[42:46].all())
            self.assertFalse(trace.opened.iloc[46])
            if metric == "failed_payment_rate":
                self.assertEqual(trace.limit.iloc[42], 3.5)
                self.assertFalse(trace.checked.iloc[44])
