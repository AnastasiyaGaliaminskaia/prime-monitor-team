"""Регрессии качества данных, кэширования и повторного прогона."""

import io
import os
import sqlite3
import sys
import unittest
from contextlib import closing, redirect_stderr, redirect_stdout
from datetime import date
from functools import partial
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import pandas as pd

from prime import cli, replay, report
from prime.aggregate_cache import AggregateCache, CacheRefreshError
from prime.alerts import detect_anomalies, update_incidents
from prime.analytics_data import load_payment_channels
from prime.checks import payment_quality
from prime.metrics import payment_totals
from prime.presentation import _render


class DataQualityTests(unittest.TestCase):
    def test_course_scenarios_from_aggregates_to_report(self):
        days = pd.date_range("2025-12-01", "2026-08-30")
        daily = pd.DataFrame({
            "payment_hours": 24, "has_sessions": True, "bad_amounts": 0,
            "payments_count": 100, "total_revenue": 27500.0,
            "ended_subs": 250, "active_subs_eod": 50000, "subscription_quality": "reconciled",
            "new_subscriptions": 250, "new_paying_clients": 10,
            "failed_attempts": 0, "completed_attempts": 100,
        }, index=days)
        daily.loc["2026-03-01":, "total_revenue"] = 32500.0
        daily.loc["2026-04-14":"2026-04-15", "payment_hours"] = 0
        daily.loc["2026-08-30", "has_sessions"] = False
        daily.loc["2026-08-29":"2026-08-30", "subscription_quality"] = "no_endings_in_source"
        spikes = pd.date_range("2026-08-22", "2026-08-23")
        daily.loc[spikes, "ended_subs"] = 14000
        daily["ended_subscriptions"] = daily["ended_subs"]
        daily["payment_quality"] = payment_quality(daily)
        daily["payments_complete"] = daily["payment_quality"].eq("ok")
        daily["revenue"] = daily["total_revenue"]
        daily["average_payment"] = daily["revenue"] / daily["payments_count"]
        channels = pd.concat([
            pd.DataFrame({"day": days, "channel": "organic", "ended_subs": 200}),
            pd.DataFrame({"day": days, "channel": "partner_telecom",
                          "ended_subs": daily["ended_subs"].to_numpy() - 200}),
        ], ignore_index=True)
        payments = daily[["total_revenue", "payments_count"]].assign(day=days, channel="organic")
        payments = payments[daily["payments_complete"]].reset_index(drop=True)

        with (
            patch.object(report, "load_daily", return_value=(daily, channels)),
            patch.object(report, "load_payment_channels", return_value=payments),
            patch.object(report, "load_churn_cohorts", side_effect=lambda periods, **_: dict.fromkeys(periods, (50000, 250))),
            patch.object(report, "load_cbr_rate", return_value=None),
            patch.object(report, "load_imoex", return_value=None),
            patch.object(report.log, "warning"),
        ):
            march = report.build_day(date(2026, 3, 2))
            self.assertAlmostEqual(march["factors"]["average_payment_effect"], 5000)
            self.assertEqual(march["factors"]["payment_count_effect"], 0)
            march_view = _render([replay._jsonable(march)], None, "database")
            revenue = next(item for item in march_view["metrics"] if item["key"] == "revenue")
            self.assertAlmostEqual(revenue["change"], (32500 - 27500) / 27500 * 100)
            self.assertIsNotNone(revenue["week_change"])

            april = [row for row, _ in report.iter_reports(date(2026, 4, 15), date(2026, 4, 17))]
            for row in april[:2]:
                self.assertIsNone(row["day_metrics"]["revenue"])
                self.assertEqual(row["new_alerts"], [])
            april_view = _render(replay._jsonable(april), date(2026, 4, 15), "database")
            self.assertEqual(len(april_view["events"]), 1)
            self.assertEqual(april_view["events"][0]["last_date"], "2026-04-15")

            august = [row for row, _ in report.iter_reports(date(2026, 8, 23), date(2026, 8, 24))]
            self.assertEqual(august[0]["new_alerts"][0]["channel"], "partner_telecom")
            self.assertEqual(august[1]["new_alerts"], [])
            self.assertIn("Аномалия продолжается", report.format_report(august[1]))
            final_days = [row for row, _ in report.iter_reports(date(2026, 8, 30), date(2026, 8, 31))]
            incomplete = final_days[1]
            self.assertIsNone(incomplete["day_metrics"]["revenue"])
            self.assertEqual(incomplete["alert_assessments"]["revenue"]["status"], "missing_data")
            incomplete_view = _render(replay._jsonable(final_days), date(2026, 8, 30), "database")
            self.assertEqual([event["type"] for event in incomplete_view["new_alerts"]], ["quality"])
            self.assertIn("Записи о сессиях", incomplete_view["new_alerts"][0]["detail"])
            self.assertNotIn("Покрытие суток", incomplete_view["new_alerts"][0]["detail"])
            self.assertEqual(incomplete["day_metrics"]["issues"]["revenue"],
                             {date(2026, 8, 30): "no_sessions_in_source"})

            normal = report.build_day(date(2026, 6, 10))
            self.assertTrue(all(check["ok"] for check in normal["quality_checks"]))
            self.assertEqual(normal["new_alerts"], [])

    def test_missing_check_cannot_be_claimed_as_passed(self):
        row = pd.Series({"payment_quality": "ok", "subscription_quality": "reconciled"})
        self.assertEqual([item["ok"] for item in report.day_checks(row)], [False, False, False, False, True])

    def test_missing_hours_do_not_look_like_revenue_drop(self):
        days = pd.date_range("2026-06-01", "2026-08-22")
        daily = pd.DataFrame({
            "payment_hours": 24,
            "has_sessions": True,
            "bad_amounts": 0,
            "payments_count": 20,
            "total_revenue": 2000.0,
            "revenue": 2000.0,
            "average_payment": 100.0,
            "ended_subscriptions": 30,
            "subscription_quality": "reconciled",
        }, index=days)
        affected = days[-1]
        daily.loc[affected, ["payment_hours", "payments_count", "total_revenue", "revenue"]] = [2, 2, 200, 200]
        daily["payment_quality"] = payment_quality(daily)
        daily["payments_complete"] = daily["payment_quality"].eq("ok")
        self.assertEqual(daily.at[affected, "payment_quality"], "incomplete_coverage")
        self.assertEqual(detect_anomalies(daily, affected.date())["revenue"]["status"], "missing_data")
        payments, revenue, issues = payment_totals(daily, date(2026, 8, 16), date(2026, 8, 23))
        self.assertIsNone(payments)
        self.assertIsNone(revenue)
        self.assertEqual(issues, {affected.date(): "incomplete_coverage"})


class AggregateCacheTests(unittest.TestCase):
    def test_repeat_query_reads_parquet_without_connecting(self):
        start = date(2026, 8, 22)
        end = date(2026, 8, 23)
        frame = pd.DataFrame({
            "day": [start], "channel": ["organic"], "payments_count": [20], "total_revenue": [2000.0],
        })
        with TemporaryDirectory() as folder:
            cache = AggregateCache(Path(folder))
            with (
                patch("prime.analytics_data.get_engine") as get_engine,
                patch("prime.analytics_data.pd.read_sql", return_value=frame.copy()) as read_sql,
            ):
                original = load_payment_channels(start, end, cache=cache)
                get_engine.assert_called_once()
                read_sql.assert_called_once()

            with patch("prime.analytics_data.get_engine", side_effect=AssertionError("Кэш пропущен")):
                cached = load_payment_channels(start, end, cache=cache)
            pd.testing.assert_frame_equal(original, cached)

    def test_refresh_updates_other_ranges_of_same_aggregate(self):
        day = {"start": date(2026, 6, 9), "end": date(2026, 6, 10)}
        longer = {"start": date(2026, 6, 8), "end": day["end"]}
        old = pd.DataFrame({"revenue": [100]})
        corrected = pd.DataFrame({"revenue": [200]})

        def no_database():
            self.fail("Ожидалось чтение из кэша")

        with TemporaryDirectory() as folder:
            cache = AggregateCache(Path(folder))
            for name in ("daily_payments_v2", "daily_payments_v2-other", "subscription_movements"):
                cache.read(name, day, lambda: old)

            refresh = AggregateCache(cache.directory, refresh=True)
            refresh.read("daily_payments_v2", longer, lambda: corrected)
            result = cache.read("daily_payments_v2", day, lambda: corrected)
            pd.testing.assert_frame_equal(result, corrected)
            reopened = AggregateCache(cache.directory)
            for params in (day, longer):
                pd.testing.assert_frame_equal(reopened.read("daily_payments_v2", params, no_database), corrected)
            for name in ("daily_payments_v2-other", "subscription_movements"):
                pd.testing.assert_frame_equal(reopened.read(name, day, no_database), old)

    def test_damaged_version_file_does_not_return_stale_data(self):
        with TemporaryDirectory() as folder:
            cache = AggregateCache(Path(folder))
            cache.read("payments", {}, lambda: pd.DataFrame({"value": [1]}))
            path = cache.directory / "versions.json"
            path.write_text("{", encoding="ascii")
            with self.assertLogs("prime.aggregate_cache", level="WARNING"):
                self.assertIsNone(cache.snapshot())
                current = cache.read("payments", {}, lambda: pd.DataFrame({"value": [2]}))
            self.assertEqual(current.at[0, "value"], 2)
            refresh = AggregateCache(cache.directory, refresh=True)
            with self.assertRaisesRegex(CacheRefreshError, "versions.json"):
                refresh.read("payments", {}, lambda: current)
            self.assertEqual(path.read_text(encoding="ascii"), "{")

    def test_ranges_loaded_in_one_backfill_share_version(self):
        periods = [{"starts": [date(2026, 6, i)], "ends": [date(2026, 6, i + 1)]} for i in (1, 2)]
        with TemporaryDirectory() as folder:
            cache = AggregateCache(Path(folder))
            for number in (1, 2):
                refresh = AggregateCache(cache.directory, refresh=True)
                for params in periods:
                    refresh.read("churn_cohorts", params, lambda: pd.DataFrame({"active": [number]}))
                for params in periods:
                    rows = cache.read("churn_cohorts", params, lambda: self.fail("Диапазон потерян"))
                    self.assertEqual(rows.at[0, "active"], number)


class BackfillTests(unittest.TestCase):
    def test_manual_report_after_threshold_change_restores_incidents(self):
        first = date(2026, 3, 2)
        days = pd.date_range("2025-12-01", "2026-03-02")
        daily = pd.DataFrame({
            "payments_complete": True, "payment_quality": "ok", "payments_count": 1,
            "total_revenue": 100.0, "ended_subs": 10, "ended_subscriptions": 10,
            "active_subs_eod": 1000, "subscription_quality": "reconciled",
            "new_subscriptions": 10, "new_paying_clients": 1,
            "failed_attempts": 0, "completed_attempts": 1,
        }, index=days)
        daily.loc["2026-03-01":, "total_revenue"] = [118.0, 125.0]
        daily["average_payment"] = daily["revenue"] = daily["total_revenue"]
        channels = daily[["payments_count", "total_revenue"]].assign(day=days, channel="organic")
        key = "PRIME_ALERT_AVERAGE_PAYMENT_PCT"
        with (
            patch.object(report, "load_daily", return_value=(daily, pd.DataFrame())),
            patch.object(report, "load_payment_channels", return_value=channels),
            patch.object(report, "load_churn_cohorts", return_value={}),
            patch.object(report, "load_cbr_rate", return_value=None),
            patch.object(report, "load_imoex", return_value=None),
            patch.object(report.log, "warning"),
            patch.dict(os.environ),
        ):
            # При 15% инцидент начинается 1 марта, при 20% только 2 марта.
            for old, new, expected in [("20", "15", [1, 0]), ("15", "20", [0, 1])]:
                with self.subTest(threshold=new), TemporaryDirectory() as folder:
                    path = Path(folder) / "reports.sqlite3"
                    os.environ[key] = old
                    replay.run_next_day(first, path, enqueue_delivery=True)
                    os.environ[key] = new
                    replay.save_day(report.build_day(first), path)
                    self.assertEqual(replay.run_next_day(first, path)[0], date(2026, 3, 3))
                    self.assertEqual([len(r["new_alerts"]) for r in replay.saved_reports(path)], expected)
                    self.assertEqual(replay.pending_deliveries(path), [first.isoformat()])

    def test_manual_report_only_invalidates_processed_dates(self):
        first = date(2026, 6, 2)
        with (
            TemporaryDirectory() as folder,
            patch.object(replay, "format_report", return_value="OK"),
            patch.object(replay, "iter_reports", return_value=iter([({"report_date": first}, {"revenue"})])),
        ):
            path = Path(folder) / "reports.sqlite3"
            replay.run_next_day(first, path, run_day="2026-12-19")
            replay.save_day({"report_date": date(2026, 6, 3)}, path)
            with closing(sqlite3.connect(path)) as conn:
                query = "SELECT last_date, incidents FROM replay_state"
                self.assertEqual(conn.execute(query).fetchone(), (first.isoformat(), '["revenue"]'))
                replay.save_day({"report_date": date(2026, 6, 1)}, path)
                self.assertEqual(conn.execute(query).fetchone(), (first.isoformat(), "null"))
            self.assertIsNone(replay.run_next_day(first, path, run_day="2026-12-19"))

    def test_corrected_history_reopens_alert_without_advancing_replay(self):
        first = date(2026, 6, 1)
        second = date(2026, 6, 2)
        third = date(2026, 6, 3)
        for corrected in (first, second):
            with self.subTest(corrected=corrected), TemporaryDirectory() as folder:
                path = Path(folder) / "reports.sqlite3"
                history = {first: "anomaly", second: "missing_data", third: "anomaly"}

                def rows(start, end, *, open_incidents=None, cache=None):
                    if open_incidents is None:
                        open_incidents = set()
                        for day in history:
                            if day < start:
                                open_incidents, _ = update_incidents({"revenue": {"status": history[day]}}, open_incidents)
                    state, new = update_incidents({"revenue": {"status": history[start]}}, open_incidents)
                    yield {"report_date": start, "new_alerts": new}, state

                with patch.object(replay, "iter_reports", side_effect=rows), patch.object(replay, "format_report", return_value="OK"):
                    replay.run_next_day(first, path)
                    replay.run_next_day(first, path)
                    history[corrected] = "normal"
                    replay.run_backfill(corrected, corrected, path)
                    result = replay.run_next_day(first, path, cache=AggregateCache(Path(folder)))
                    self.assertEqual(result[0], third)
                    self.assertEqual(replay.saved_reports(path)[-1]["new_alerts"], ["revenue"])
                    self.assertEqual(replay.pending_deliveries(path), [])

    def test_backfill_reports_blocked_cache_and_succeeds_after_retry(self):
        day = date(2026, 8, 24)
        params = {"end": day}
        revenue = 100

        def fetch():
            return pd.DataFrame({"revenue": [revenue]})

        def iter_reports(start, end, *, cache):
            frame = cache.read("daily_payments", params, fetch)
            yield {"report_date": day, "revenue": int(frame.at[0, "revenue"])}, set()

        args = ["prime", "backfill", "--start", day.isoformat(), "--end", day.isoformat()]
        with TemporaryDirectory() as folder:
            root = Path(folder)
            path = root / "global.sqlite3"
            cache = AggregateCache(root / "cache")
            with (
                patch.object(replay, "iter_reports", side_effect=iter_reports),
                patch.object(replay, "format_report", side_effect=lambda row: str(row["revenue"])),
                patch.object(cli, "run_backfill", partial(replay.run_backfill, path=path)),
                patch.object(cli, "AggregateCache", return_value=cache),
                patch.object(cli, "Path", side_effect=lambda name: root / name),
                patch.object(cli.logging, "basicConfig"),
                patch.object(sys, "argv", args),
                patch.object(cli.log, "error"),
                redirect_stdout(io.StringIO()) as stdout,
                redirect_stderr(io.StringIO()) as stderr,
            ):
                self.assertEqual(replay.run_backfill(day, day, path, cache=cache), 1)
                revenue = 200
                with patch.object(Path, "replace", side_effect=PermissionError("Parquet file is open")):
                    self.assertEqual(cli.main(), 1)

                self.assertIn("Не удалось обновить Parquet-кэш", stderr.getvalue())
                self.assertEqual(stdout.getvalue(), "")
                with closing(sqlite3.connect(path)) as conn:
                    self.assertEqual(conn.execute("SELECT report FROM reports").fetchone(), ("100",))
                self.assertEqual(cache.read("daily_payments", params, fetch).at[0, "revenue"], 100)

                self.assertEqual(cli.main(), 0)
                with closing(sqlite3.connect(path)) as conn:
                    self.assertEqual(conn.execute("SELECT report FROM reports").fetchone(), ("200",))
                self.assertEqual(cache.read("daily_payments", params, fetch).at[0, "revenue"], 200)

    def test_refresh_failure_preserves_entire_previous_report(self):
        day = date(2026, 8, 24)
        names = ("daily_payments", "subscription_movements")
        value = 100

        def rows(start, end, *, cache):
            for name in names:
                cache.read(name, {}, lambda: pd.DataFrame({"value": [value]}))
            yield {"report_date": day, "value": value}, set()

        def cached_values(cache):
            return [cache.read(name, {}, lambda: self.fail("Агрегат потерян")).at[0, "value"] for name in names]

        replace = Path.replace

        def blocked(source, target):
            if target.name.startswith(blocked_name):
                raise PermissionError("Файл занят")
            return replace(source, target)

        with (
            TemporaryDirectory() as folder,
            patch.object(replay, "iter_reports", side_effect=rows),
            patch.object(replay, "format_report", return_value="OK"),
        ):
            path = Path(folder) / "reports.sqlite3"
            cache = AggregateCache(Path(folder) / "cache")
            replay.run_backfill(day, day, path, cache=cache)
            previous = cache.snapshot()
            value = 200
            for blocked_name in ("subscription_movements", "versions.json"):
                with self.subTest(blocked_name=blocked_name), patch.object(Path, "replace", blocked):
                    with self.assertRaises(CacheRefreshError):
                        replay.run_backfill(day, day, path, cache=cache)
                    self.assertEqual(cached_values(cache), [100, 100])
                    self.assertEqual(replay.saved_reports(path)[0]["value"], 100)
            replay.run_backfill(day, day, path, cache=cache)
            self.assertEqual(cached_values(cache), [200, 200])
            self.assertEqual(cached_values(previous), [100, 100])
            self.assertEqual(replay.saved_reports(path)[0]["value"], 200)

    def test_backfill_rolls_back_first_day_if_second_day_fails(self):
        first, second = date(2026, 8, 23), date(2026, 8, 24)
        rows = [({"report_date": first}, set()), ({"report_date": second}, set())]
        with (
            TemporaryDirectory() as folder,
            patch.object(replay, "iter_reports", return_value=iter(rows)),
            patch.object(replay, "format_report", side_effect=["OK", ValueError("Ошибка второго дня")]),
        ):
            path = Path(folder) / "reports.sqlite3"
            with self.assertRaises(ValueError):
                replay.run_backfill(first, second, path)
            self.assertEqual(replay.saved_reports(path), [])

    def test_manual_replay_does_not_skip_delivery(self):
        first, second = date(2026, 8, 23), date(2026, 8, 24)

        def rows(start, end, **kwargs):
            yield {"report_date": start}, {"revenue"}

        with (
            TemporaryDirectory() as folder,
            patch.object(replay, "iter_reports", side_effect=rows),
            patch.object(replay, "format_report", return_value="OK"),
        ):
            path = Path(folder) / "reports.sqlite3"
            replay.run_next_day(first, path, run_day="2026-12-19", enqueue_delivery=True)
            replay.mark_delivered(first.isoformat(), path)
            future = date(2026, 8, 31)
            replay.run_backfill(future, future, path)
            with (
                patch.object(cli, "run_manual_day", partial(replay.run_manual_day, path=path)),
                patch.object(cli, "load_replay_start", return_value=first),
                patch.object(cli, "Path", side_effect=lambda name: Path(folder) / name),
                patch.object(cli.logging, "basicConfig"),
                patch.object(sys, "argv", ["prime", "replay"]),
                redirect_stdout(io.StringIO()),
            ):
                self.assertEqual(cli.main(), 0)
            self.assertEqual(replay.saved_reports(path)[1]["report_date"], second.isoformat())
            self.assertEqual(replay.run_manual_day(first, path)[0], date(2026, 8, 25))
            self.assertEqual(replay.pending_deliveries(path), [])
            scheduled = replay.run_next_day(first, path, run_day="2026-12-20", enqueue_delivery=True)
            self.assertEqual(scheduled[0], second)
            self.assertEqual(replay.pending_deliveries(path), [second.isoformat()])
            self.assertIsNone(replay.run_next_day(first, path, run_day="2026-12-20", enqueue_delivery=True))

    def test_manual_replay_before_first_delivery_and_at_end(self):
        last = date(2026, 8, 31)
        with (
            TemporaryDirectory() as folder,
            patch.object(replay, "iter_reports", side_effect=lambda *a, **k: iter([({"report_date": last}, set())])),
            patch.object(replay, "format_report", return_value="OK"),
        ):
            path = Path(folder) / "reports.sqlite3"
            self.assertEqual(replay.run_manual_day(last, path)[0], last)
            self.assertIsNone(replay.run_manual_day(last, path))
            self.assertEqual(replay.run_next_day(last, path, enqueue_delivery=True)[0], last)
            self.assertEqual(replay.pending_deliveries(path), [last.isoformat()])

    def test_backfill_restores_incident_across_long_gap(self):
        days = pd.date_range("2026-05-01", "2026-08-22")
        daily = pd.DataFrame({
            "payments_count": 1, "total_revenue": 100.0, "revenue": 100.0,
            "average_payment": 100.0, "payments_complete": True, "payment_quality": "ok",
            "ended_subs": 30, "ended_subscriptions": 30,
            "active_subs_eod": 500, "subscription_quality": "reconciled",
            "new_subscriptions": 30, "new_paying_clients": 1,
            "failed_attempts": 0, "completed_attempts": 1,
        }, index=days)
        daily.loc["2026-08-08":"2026-08-21", "subscription_quality"] = "no_endings_in_source"
        spikes = pd.to_datetime(["2026-08-07", "2026-08-22"])
        daily.loc[spikes, ["ended_subs", "ended_subscriptions"]] = 200
        channels = pd.DataFrame({"day": spikes, "channel": "organic", "ended_subs": 200})
        by_payment_channel = pd.DataFrame({
            "day": days, "channel": "organic", "total_revenue": 100.0, "payments_count": 1,
        })

        def load_daily(start, end, *, subscriptions, cache=None):
            return daily[daily.index.to_series().dt.date.between(start, end, inclusive="left")], channels

        with TemporaryDirectory() as folder:
            path = Path(folder) / "prime.sqlite3"
            with (
                patch.object(report, "load_daily", side_effect=load_daily) as daily_loader,
                patch.object(report, "load_payment_channels", return_value=by_payment_channel),
                patch.object(report, "load_churn_cohorts", return_value={}),
                patch.object(report, "load_cbr_rate", return_value=None),
                patch.object(report, "load_imoex", return_value=None),
                patch.object(report.log, "warning"),
            ):
                first = date(2026, 8, 8)
                latest = date(2026, 8, 23)
                self.assertIn("Всплеск завершений", replay.run_next_day(first, path)[1])
                for _ in range((latest - first).days):
                    current, rendered = replay.run_next_day(first, path)
                self.assertEqual(current, latest)
                self.assertNotIn("Всплеск завершений", rendered)

                with closing(sqlite3.connect(path)) as conn:
                    state_before = conn.execute("SELECT last_date, incidents FROM replay_state").fetchone()
                    self.assertIn("ended_subscriptions", state_before[1])
                    cache = AggregateCache(Path(folder) / "cache")
                    self.assertEqual(replay.run_backfill(latest, latest, path, cache=cache), 1)
                    backfill_cache = daily_loader.call_args.kwargs["cache"]
                    self.assertEqual(backfill_cache.directory, cache.directory)
                    self.assertTrue(backfill_cache.refresh)
                    self.assertFalse(cache.refresh)
                    after = conn.execute(
                        "SELECT report FROM reports WHERE report_date = ?", (latest.isoformat(),)
                    ).fetchone()[0]
                    self.assertNotIn("Всплеск завершений", after)
                    self.assertEqual(conn.execute("SELECT last_date, incidents FROM replay_state").fetchone(), state_before)
                    self.assertEqual(conn.execute("SELECT count(*) FROM reports").fetchone()[0], 16)


if __name__ == "__main__":
    unittest.main()
