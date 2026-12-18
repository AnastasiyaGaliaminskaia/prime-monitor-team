import unittest

import pandas as pd

from prime.alerts import alert_details


class ChannelAlertTests(unittest.TestCase):
    def setUp(self):
        self.day = pd.Timestamp("2026-08-23")
        self.days = pd.date_range(end=self.day, periods=9, freq="7D")
        self.counts = pd.DataFrame({
            "organic": [1000] * 8 + [1010],
            "partner": [50] * 8 + [900],
            "social": [100] * 8 + [90],
        }, index=self.days)

    def event(self, invalid=(), missing=()):
        daily = pd.DataFrame({
            "ended_subscriptions": self.counts.sum(axis=1),
            "subscription_quality": "reconciled",
        })
        daily.loc[list(invalid), "subscription_quality"] = "reconciliation_failed"
        rows = self.counts.drop(index=list(missing)).rename_axis("day").reset_index().melt(
            id_vars="day", var_name="channel", value_name="ended_subs",
        )
        metric = "ended_subscriptions"
        return alert_details(
            {metric: {"status": "anomaly"}}, [metric], rows[rows.ended_subs > 0],
            daily=daily, day=self.day.date(),
        )[0]

    def test_excess_beats_volume_and_excludes_negative_changes(self):
        alert = self.event()
        self.assertEqual(alert["channel"], "partner")
        self.assertEqual(alert["channel_count"], 900)
        self.assertEqual(alert["channel_expected"], 50)
        self.assertEqual(alert["channel_excess"], 850)
        self.assertAlmostEqual(alert["channel_contribution"], 850 / 860)

    def test_new_channel_has_zero_baseline_on_complete_days(self):
        self.counts["без канала"] = [0] * 8 + [1000]
        self.assertEqual(self.event()["channel"], "без канала")
        self.assertEqual(self.event()["channel_expected"], 0)

    def test_sparse_channel_keeps_zero_days(self):
        self.counts.loc[self.days[:5], "partner"] = 0
        self.assertEqual(self.event()["channel_expected"], 0)

    def test_bad_days_and_future_data_are_excluded(self):
        self.counts.loc[self.days[:4], "partner"] = 9999
        self.counts.loc[self.day + pd.Timedelta(weeks=1)] = [1, 9999, 1]
        self.assertEqual(self.event(invalid=self.days[:4])["channel_expected"], 50)

    def test_insufficient_history_keeps_alert_without_channel(self):
        alert = self.event(invalid=self.days[:3], missing=self.days[3:5])
        self.assertEqual(alert, {"metric": "ended_subscriptions", "status": "anomaly"})

    def test_tied_excess_is_deterministic(self):
        self.counts.loc[self.day, "organic"] = 1850
        self.assertEqual(self.event()["channel"], "organic")

    def test_duplicate_channel_does_not_cancel_the_alert(self):
        daily = pd.DataFrame({"subscription_quality": "reconciled", "ended_subscriptions": 100}, index=self.days)
        rows = pd.DataFrame({"day": self.days, "channel": "organic", "ended_subs": 100})
        rows.loc[8, "ended_subs"] = 50
        rows.loc[9] = rows.loc[8]
        key = "ended_subscriptions"
        result = alert_details({key: {"status": "anomaly"}}, [key], rows, daily=daily, day=self.day.date())
        self.assertEqual(result, [{"metric": key, "status": "anomaly"}])
