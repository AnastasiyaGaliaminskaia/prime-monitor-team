"""Независимая сверка с PostgreSQL. Включается только через PRIME_TEST_DB=1."""
import os
import unittest
from contextlib import contextmanager
from datetime import date, timedelta
from unittest.mock import patch

import pandas as pd
from sqlalchemy import text

from prime.analytics_data import load_churn_cohorts, load_daily, load_payment_channels
from prime.config import get_engine, load_schema
from prime.metrics import period_metrics, revenue


@unittest.skipUnless(os.getenv("PRIME_TEST_DB") == "1", "нужна учебная PostgreSQL")
class ReferenceTests(unittest.TestCase):
    def setUp(self):
        engine = get_engine()
        self.addCleanup(engine.dispose)
        self.conn = engine.connect()
        self.addCleanup(self.conn.close)
        self.conn.execute(text("SET TRANSACTION READ ONLY"))
        self.conn.execute(text("SET TIME ZONE 'UTC'"))
        self.conn.execute(text("SELECT set_config('search_path', quote_ident(:schema), true)"),
                          {"schema": load_schema()})

    def test_control_day_and_week(self):
        end = date(2026, 8, 24)
        periods = [(end - timedelta(days=n), end) for n in (1, 7)]
        daily, endings = load_daily(periods[-1][0], end, subscriptions=True)
        cohorts = load_churn_cohorts(periods)
        channels = load_payment_channels(periods[-1][0], end)
        # Снимок напрямую по границам жизни подписки, без накопительной суммы.
        # Первый платёж проверяем исключением владельцев с прошлой оплатой.
        query = text("""
            WITH pay AS (
                SELECT * FROM payments WHERE paid_at >= :a AND paid_at < :b
            ), owners AS (
                SELECT owner_client_id FROM pay JOIN subscriptions USING (subscription_id)
                WHERE status = 'success' AND owner_client_id IS NOT NULL
                EXCEPT
                SELECT owner_client_id FROM payments JOIN subscriptions USING (subscription_id)
                WHERE status = 'success' AND paid_at < :a
            ), subs AS (
                SELECT started_at, ended_at, started_at < :a AS old,
                       ended_at IS NULL OR ended_at >= :b AS remains
                FROM subscriptions WHERE started_at < :b AND (ended_at IS NULL OR ended_at >= :a)
            )
            SELECT (SELECT sum(amount) FROM pay WHERE status='success') AS revenue,
                   (SELECT count(*) FROM pay WHERE status='success') AS payments_count,
                   (SELECT avg(amount) FROM pay WHERE status='success') AS average_payment,
                   (SELECT avg((status='failed')::int) FROM pay
                    WHERE status IN ('failed','success','refunded')) AS failed_payment_rate,
                   (SELECT count(*) FROM owners) AS new_paying_clients,
                   count(*) FILTER (WHERE remains) AS active_subscriptions,
                   count(*) FILTER (WHERE NOT old) AS new_subscriptions,
                   count(*) FILTER (WHERE NOT remains) AS ended_subscriptions,
                   avg((NOT remains)::int) FILTER (WHERE old) AS churn_rate
            FROM subs
        """)
        for (start, end), expected in zip(periods, [
            (1901401, 5849, 325.08, 167035, 356, 3.11, 7.86),
            (14334771, 44179, 324.47, 167035, 2568, 3.31, 15.05),
        ]):
            with self.subTest(start=start):
                result = period_metrics(daily, start, end, churn_cohort=cohorts[start, end])
                ref = self.conn.execute(query, {"a": start, "b": end}).mappings().one()
                for key, value in ref.items():
                    self.assertAlmostEqual(result[key], float(value), msg=key)
                self.assertEqual((
                    result["revenue"], result["payments_count"], round(result["average_payment"], 2),
                    result["active_subscriptions"], result["new_paying_clients"],
                    round(result["failed_payment_rate"] * 100, 2), round(result["churn_rate"] * 100, 2),
                ), expected)
                for frame, field, metric in [(channels, "total_revenue", "revenue"),
                                             (channels, "payments_count", "payments_count"),
                                             (endings, "ended_subs", "ended_subscriptions")]:
                    self.assertEqual(frame.loc[frame.day >= pd.Timestamp(start), field].sum(), result[metric])
        self.assertEqual(daily.ended_subs.iloc[-1], 14215)
        self.assertEqual(endings.loc[endings.channel == "partner_telecom", "ended_subs"].iloc[-1], 13716)

    def test_boundaries_and_owners(self):
        # Подменяем только источники SQL, без создания таблиц в учебной базе.
        sources = """
            WITH subscriptions(subscription_id, owner_client_id, started_at, ended_at) AS (VALUES
                (1, 7, TIMESTAMPTZ '2026-01-01', TIMESTAMPTZ '2026-02-01 00:00Z'),
                (2, 7, '2026-02-01', '2026-02-01 12:00Z'),
                (3, 8, '2026-01-01', '2026-02-02'),
                (4, 8, '2026-02-01', '2026-03-01'),
                (5, 9, '2026-02-02', NULL)
            ), clients(client_id, acquisition_channel) AS (VALUES (7,' '),(8,NULL)),
            payments(subscription_id, paid_at, status, amount) AS (
                SELECT 4, h, 'failed', 0 FROM generate_series(
                    TIMESTAMPTZ '2026-02-01', TIMESTAMPTZ '2026-02-01 23:00Z', interval '1 hour') h
                UNION ALL VALUES (1, TIMESTAMPTZ '2026-01-31', 'success', 1),
                    (2, '2026-02-01 03:00+03', 'success', 100),
                    (3, '2026-02-01 05:00Z', 'success', 200),
                    (4, '2026-02-01 06:00Z', 'success', 300),
                    (4, '2026-02-01 07:00Z', 'refunded', 400),
                    (5, '2026-02-02', 'success', 500)
                UNION ALL
                SELECT 5, h, 'pending', 500 FROM generate_series(
                    TIMESTAMPTZ '2026-02-04', TIMESTAMPTZ '2026-02-04 23:00Z', interval '1 hour') h
                UNION ALL
                SELECT 5, h, 'failed', 0 FROM generate_series(
                    TIMESTAMPTZ '2026-02-05', TIMESTAMPTZ '2026-02-05 23:00Z', interval '1 hour') h
            ), service_usage(started_at) AS (
                SELECT generate_series(TIMESTAMPTZ '2026-02-01', TIMESTAMPTZ '2026-02-05', interval '1 day')
            )
        """

        @contextmanager
        def reader(cache):
            def read(name, sql, params):
                query = sources + " SELECT * FROM (" + sql + ") q"
                return pd.read_sql(text(query), self.conn, params=params)
            yield read

        period = date(2026, 2, 1), date(2026, 2, 2)
        with patch("prime.analytics_data._read_aggregates", reader):
            daily, endings = load_daily(*period, subscriptions=True)
            channels = load_payment_channels(*period)
            cohort = load_churn_cohorts([period])[period]
            extra, _ = load_daily(date(2026, 2, 3), date(2026, 2, 6))
        # Независимо сверяем SQL-агрегат со списком операций за те же сутки UTC.
        operations = pd.read_sql(text(sources + """
            SELECT status, amount FROM payments WHERE paid_at >= :start AND paid_at < :end
        """), self.conn, params={"start": period[0], "end": period[1]})
        self.assertEqual(daily.revenue.iloc[0], revenue(operations.to_dict("records")))
        self.assertTrue(extra.has_sessions.all())
        self.assertEqual(extra.payment_quality.tolist(), ["no_payments_in_source", "no_completed_payment_attempts", "ok"])
        self.assertTrue(extra.revenue.iloc[:2].isna().all())
        self.assertEqual(extra.revenue.iloc[2], 0)
        self.assertEqual(extra.failed_attempts.iloc[2], 24)
        self.assertEqual(cohort, (2, 1))
        self.assertEqual(period_metrics(daily, *period, churn_cohort=cohort), {
            "revenue": 600, "payments_count": 3, "average_payment": 200,
            "active_subscriptions": 2, "new_subscriptions": 2, "ended_subscriptions": 2,
            "new_paying_clients": 1, "failed_payment_rate": 24 / 28, "churn_rate": .5, "issues": {},
        })
        for frame in (channels, endings):
            self.assertEqual(frame.channel.tolist(), ["без канала"])
