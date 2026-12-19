"""Проверки стыка командного replay с интерфейсом и рассылкой."""
import json
import sqlite3
import sys
import unittest
from contextlib import closing
from datetime import date
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

from prime import bot, monitor, replay, store
from prime.market_data import ExchangeRate
from prime.presentation import _render, load_data_day
from prime.report import METRICS


def report_row(day=date(2026, 8, 23), issue=False):
    from datetime import timedelta

    metrics = {key: 10 for key in METRICS}
    metrics["churn_rate"] = 0.02
    metrics["issues"] = {"revenue": {day - timedelta(days=1): "incomplete_coverage"}} if issue else {}
    if issue:
        metrics["revenue"] = None
    return {
        "report_date": day,
        "day": day - timedelta(days=1),
        "day_metrics": metrics,
        "week_metrics": metrics,
        "quality_checks": [{"name": "Покрытие суток", "ok": not issue, "detail": "24 часа UTC"}],
        "cbr_rate": ExchangeRate(day, day, 82.92),
        "new_alerts": [],
    }


class PresentationTests(unittest.TestCase):
    def test_first_start_sends_help_before_report_and_keeps_help_available(self):
        client = Mock(bot_id="test-bot")
        with (
            TemporaryDirectory() as folder,
            patch.object(store, "env", return_value={"PRIME_MONITOR_DB": str(Path(folder) / "telegram.sqlite3")}),
            patch.object(bot, "load_data_day", return_value=load_data_day(mode="demo")),
        ):
            for command in ("/start", "/start", "/help"):
                bot.handle(client, {"message": {"chat": {"type": "private", "id": 8}, "text": command}})

        first_help, first_report, repeat_report, requested_help = client.message.call_args_list
        self.assertEqual(first_help.args[1], bot.HELP)
        self.assertIn("ПРАЙМ за день", first_report.args[1])
        self.assertIn("reply_markup", first_report.kwargs)
        self.assertEqual(repeat_report, first_report)
        self.assertEqual(requested_help, first_help)

    def test_demo_covers_weekly_metrics_factors_and_both_event_types(self):
        complete = load_data_day(mode="demo")
        incomplete = load_data_day("2026-08-30", mode="demo")
        self.assertEqual(complete["day"], "2026-08-29")
        self.assertTrue(all(item["week_value"] is not None for item in complete["metrics"]))
        previous, count, average, current = complete["factors"]
        self.assertAlmostEqual(previous + count + average, current)
        self.assertEqual([event["type"] for event in incomplete["events"]], ["business", "quality"])
        self.assertIsNone(incomplete["metrics"][0]["value"])
        self.assertIsNotNone(incomplete["metrics"][3]["value"])

    def test_continuing_incident_is_visible_without_another_alert(self):
        first = load_data_day("2026-08-22", mode="demo")
        second = load_data_day("2026-08-23", mode="demo")
        self.assertEqual(len(first["new_alerts"]), 1)
        self.assertEqual(second["new_alerts"], [])
        self.assertIn("Инцидент продолжается", bot.event_list(second, "day"))
        self.assertEqual(second["events"][0]["last_date"], "2026-08-23")

        from prime.presentation import _demo_reports
        rows = [row for row in _demo_reports() if row["day"] == "2026-08-23"]
        view = _render(rows, None, "demo")
        self.assertEqual(view["events"][0]["date"], "2026-08-23")
        self.assertIn("Инцидент продолжается", view["events"][0]["detail"])
        self.assertEqual(view["new_alerts"], [])
        self.assertIsNone(view["events"][0]["opened_on"])
        self.assertIn("Дата открытия неизвестна", view["events"][0]["detail"])

    def test_incident_missing_data_continues_then_closes_and_can_reopen(self):
        metric = "ended_subscriptions"
        rows = []
        for offset, status in enumerate(("anomaly", "missing_data", "anomaly", "normal", "anomaly")):
            row = report_row(date(2026, 8, 23 + offset))
            assessment = {"status": status}
            if status == "anomaly":
                assessment.update(observed=13967 if offset == 0 else 14215, expected=246.5)
            row["alert_assessments"] = {metric: assessment}
            if offset in (0, 4):
                row["new_alerts"] = [{"metric": metric, **assessment, "channel": "partner_telecom",
                                      "channel_count": 13463 if offset == 0 else 10000}]
            rows.append(replay._jsonable(row))
        views = [_render(rows, date(2026, 8, 22 + offset), "database") for offset in range(5)]
        self.assertEqual([len(view["new_alerts"]) for view in views], [1, 0, 0, 0, 1])
        unchecked = views[1]["events"][0]
        self.assertEqual(unchecked["status"], "unverified")
        self.assertEqual(unchecked["last_date"], "2026-08-22")
        self.assertIn("23.08.2026", unchecked["detail"])
        self.assertIn("не проверено", bot.event_list(views[1], "day"))
        continued = views[2]["events"][0]
        self.assertEqual(len(views[2]["events"]), 1)
        self.assertEqual(continued["id"], views[0]["new_alerts"][0]["id"])
        self.assertEqual(continued["unverified_dates"], ["2026-08-23"])
        self.assertEqual(continued["latest_observation"]["observed"], 14215)
        self.assertEqual(continued["opening_channel"], {"name": "partner_telecom", "count": 13463})
        self.assertIn("246,5", continued["detail"])
        self.assertIn("при открытии 22.08.2026", bot.event_list(views[2], "day"))
        closed = views[3]["events"][0]
        self.assertEqual(closed["status"], "closed")
        self.assertEqual(closed["closed_on"], "2026-08-25")
        self.assertEqual(closed["last_date"], "2026-08-24")
        self.assertIn("Инцидент завершён", bot.event_list(views[3], "week"))
        self.assertNotIn("Инцидент продолжается", bot.event_list(views[3], "week"))
        self.assertEqual(len(views[4]["events"]), 2)
        self.assertNotEqual(views[4]["new_alerts"][0]["id"], continued["id"])

    def test_sparse_history_and_insufficient_history_do_not_forge_openings(self):
        metric = "ended_subscriptions"
        rows = []
        for offset, status in ((0, "anomaly"), (2, "insufficient_history"), (3, "anomaly")):
            row = report_row(date(2026, 8, 23 + offset))
            row["alert_assessments"] = {metric: {"status": status, "observed": 14000, "expected": 245}}
            rows.append(replay._jsonable(row))
        view = _render(rows, None, "database")
        self.assertEqual(len(view["events"]), 1)
        event = view["events"][0]
        self.assertIsNone(event["opened_on"])
        self.assertEqual(event["unverified_dates"], ["2026-08-23", "2026-08-24"])
        self.assertEqual(view["new_alerts"], [])

    def test_demo_history_closes_incident_on_normal_day(self):
        view = load_data_day("2026-08-24", mode="demo")
        self.assertEqual(view["status"], "normal")
        self.assertEqual(view["events"][0]["status"], "closed")
        self.assertIn("Инцидент завершён", bot.event_list(view, "week"))
        self.assertNotIn("Инцидент продолжается", bot.event_list(view, "week"))
        self.assertEqual(view["new_alerts"], [])

    def test_recovered_quality_check_is_removed_and_can_fail_again(self):
        rows = []
        for offset, sessions_ok in enumerate((False, True, False)):
            day = date(2026, 8, 23 + offset)
            row = report_row(day, issue=True)
            row["quality_checks"].append({"name": "Записи о сессиях", "ok": sessions_ok, "detail": ""})
            rows.append(replay._jsonable(row))
        views = [_render(rows, date(2026, 8, 22 + offset), "database") for offset in range(3)]
        self.assertEqual([len(view["new_alerts"]) for view in views], [1, 0, 1])
        self.assertNotIn("Записи о сессиях", bot.event_list(views[1], "day"))
        self.assertIn("Записи о сессиях", bot.event_list(views[2], "day"))

    def test_bot_callback_edits_original_message_and_marks_active_section(self):
        client = Mock()
        with patch.object(bot, "load_data_day", side_effect=lambda day: load_data_day(day, "demo")):
            bot.handle(client, {"callback_query": {
                "id": "test", "data": "day:quality:2026-08-30",
                "message": {"chat": {"type": "private", "id": 8}, "message_id": 25},
            }})
        method, = client.call.call_args_list[0].args
        edited = client.call.call_args_list[0].kwargs
        self.assertEqual(method, "editMessageText")
        self.assertEqual(edited["message_id"], 25)
        self.assertIn("Покрытие суток", edited["text"])
        keyboard = edited["reply_markup"]["inline_keyboard"]
        self.assertEqual([button["text"] for row in keyboard for button in row
                          if button["text"].startswith("✓")], ["✓ За день", "✓ Качество"])
        client.message.assert_not_called()

    def test_week_scope_persists_across_tabs_and_latest(self):
        client = Mock()
        with patch.object(bot, "load_data_day", side_effect=lambda day: load_data_day(day, "demo")):
            for data in ("day:alerts:2026-08-25", "week:alerts:2026-08-25", "week:quality:latest"):
                bot.handle(client, {"callback_query": {
                    "id": "test", "data": data,
                    "message": {"chat": {"type": "private", "id": 8}, "message_id": 25},
                }})
        day, week, latest = [call.kwargs for call in client.call.call_args_list
                             if call.args == ("editMessageText",)]
        self.assertNotIn("Рост числа", day["text"])
        self.assertIn("19.08.2026 – 25.08.2026", week["text"])
        self.assertIn("Рост числа", week["text"])
        self.assertIn("23.08.2026 – 29.08.2026", latest["text"])
        self.assertIn("за 7 из 7 дней", latest["text"])
        self.assertEqual(latest["reply_markup"]["inline_keyboard"][0][1]["text"], "✓ За 7 дней")
        client.message.assert_not_called()

    def test_latest_without_complete_days_is_explicit(self):
        day = date(2026, 8, 23)
        with TemporaryDirectory() as folder, patch.object(replay, "format_report", return_value="ПРАЙМ"):
            path = Path(folder) / "reports.sqlite3"
            replay.save_day(report_row(day, issue=True), path)
            view = _render(replay.saved_reports(path), None, "database")
        self.assertEqual(view["day"], "2026-08-22")
        self.assertIsNone(view["latest_complete_day"])
        client = Mock()
        with patch.object(bot, "load_data_day", return_value=view):
            bot.show(client, 8, "quality", None, period="week")
        self.assertIn("Полных дней пока нет", client.message.call_args.args[1])
        self.assertIn("за 1 из 7 дней", client.message.call_args.args[1])

    def test_payload_preserves_dates_and_metrics(self):
        day = date(2026, 8, 23)
        with TemporaryDirectory() as folder, patch.object(replay, "format_report", return_value="ПРАЙМ"):
            path = Path(folder) / "reports.sqlite3"
            replay.save_day(report_row(day, issue=True), path)
            rows = replay.saved_reports(path)
        view = _render(rows, date(2026, 8, 22), "database")
        self.assertEqual(len(view["metrics"]), 7)
        self.assertEqual(view["status"], "quality")
        self.assertEqual(view["metrics"][0]["issues"][0]["date"], "2026-08-22")
        self.assertEqual(next(item for item in view["metrics"] if item["key"] == "churn_rate")["value"], 2)
        self.assertEqual(view["cbr"]["rate"], 82.92)
        json.dumps(view, allow_nan=False)

    def test_leading_channel_is_shown_only_for_available_reconciled_factors(self):
        from prime.messages import factor_text
        row = report_row()
        row["factors"] = dict(previous_revenue=100, payment_count_effect=-10,
                              average_payment_effect=5, current_revenue=95)
        row["channel_factors"] = {"reason": None, "leading": {"channel": "<partner>", "delta": -5}}
        view = _render([replay._jsonable(row)], None, "database")
        self.assertEqual(view["leading_channel"], {"name": "<partner>", "delta": -5})
        self.assertIn("&lt;partner&gt;: -5,00 ₽", factor_text(view))
        for reason in ("channel_totals_mismatch", "incomplete_windows"):
            row["channel_factors"]["reason"] = reason
            view = _render([replay._jsonable(row)], None, "database")
            self.assertIsNone(view["leading_channel"])
            self.assertNotIn("Ведущий канал", factor_text(view))
        row["channel_factors"]["reason"] = None
        row["factors"]["payment_count_effect"] = None
        view = _render([replay._jsonable(row)], None, "database")
        self.assertIsNone(view["leading_channel"])


class PreviewRequestTests(unittest.TestCase):
    def test_dates_and_legacy_links_use_same_data_day(self):
        from prime import presentation, preview
        def request(path):
            handler = preview.PreviewHandler.__new__(preview.PreviewHandler)
            handler.path = path
            handler.respond = Mock()
            handler.do_GET()
            return handler.respond.call_args.args
        with patch.object(presentation, "env", return_value={"PRIME_SOURCE": "demo"}):
            for path in ("/report.json?date=0001-01-01", "/report.json?date=", "/report.json?day=not-a-date"):
                with self.subTest(path=path):
                    status, mime, body = request(path)
                    self.assertEqual(status, 400)
                    self.assertTrue(body)
            day = request("/report.json?day=2026-08-22")
            legacy = request("/report.json?date=2026-08-23")
            self.assertEqual(day, legacy)
            self.assertEqual(day[0], 200)
            self.assertEqual(json.loads(day[2])["day"], "2026-08-22")
            latest = request("/report.json")
            self.assertEqual(latest[0], 200)
            self.assertEqual(json.loads(latest[2])["day"], "2026-08-29")


class DeliveryTests(unittest.TestCase):
    def test_schedule_resumes_first_missing_data_day_after_failure_and_shutdown(self):
        first = date(2026, 8, 23)

        def rows(start, end, **kwargs):
            yield report_row(day=start), set()

        with TemporaryDirectory() as folder, patch.object(replay, "format_report", return_value="ПРАЙМ"):
            path = Path(folder) / "reports.sqlite3"
            with patch.object(replay, "iter_reports", side_effect=rows):
                replay.run_next_day(first, path, run_day="2026-12-11")
                with patch.object(replay, "_save_report", side_effect=RuntimeError("ошибка записи")):
                    with self.assertRaises(RuntimeError):
                        replay.run_next_day(first, path, run_day="2026-12-12")
                self.assertEqual(len(replay.saved_reports(path)), 1)
                recovered, _ = replay.run_next_day(first, path, run_day="2026-12-15")
                self.assertEqual(recovered, date(2026, 8, 24))
                self.assertIsNone(replay.run_next_day(first, path, run_day="2026-12-15"))
                self.assertEqual(len(replay.saved_reports(path)), 2)

    def test_daily_summary_and_alert_are_separate_and_retry_skips_both(self):
        client = Mock(bot_id="test-bot")
        report = load_data_day("2026-08-22", mode="demo")
        with TemporaryDirectory() as folder, patch.object(store, "env", return_value={
            "PRIME_MONITOR_DB": str(Path(folder) / "telegram.sqlite3")
        }):
            bot.handle(client, {"message": {"chat": {"type": "private", "id": 8}, "text": "/subscribe"}})
            client.message.reset_mock()
            self.assertEqual(bot.publish(client, report), 2)
            self.assertEqual(bot.publish(client, report), 0)
        summary, alert = client.message.call_args_list
        self.assertIn("ПРАЙМ за день", summary.args[1])
        self.assertIn("reply_markup", summary.kwargs)
        self.assertIn("Рост числа завершённых подписок", alert.args[1])

    def test_unavailable_chat_does_not_block_other_subscribers(self):
        client = Mock(bot_id="test-bot")
        report = load_data_day("2026-08-22", mode="demo")
        with TemporaryDirectory() as folder, patch.object(store, "env", return_value={
            "PRIME_MONITOR_DB": str(Path(folder) / "telegram.sqlite3")
        }):
            for chat in (8, 9):
                bot.handle(client, {"message": {"chat": {"type": "private", "id": chat}, "text": "/subscribe"}})
            client.message.reset_mock()
            def send(chat, *args, **kwargs):
                if chat == 8:
                    raise bot.TelegramError("sendMessage: chat not found", 400)
            client.message.side_effect = send
            with self.assertRaises(bot.TelegramError):
                bot.publish(client, report)
            self.assertEqual([call.args[0] for call in client.message.call_args_list], [8, 9, 9])
            self.assertEqual(bot.subscribed_chats(client), [9])
            self.assertEqual(bot.publish(client, report), 0)

    def test_pending_delivery_does_not_stop_next_report(self):
        first = date(2026, 8, 23)
        def rows(start, end, **kwargs):
            yield report_row(day=start), set()
        def send(client, report):
            if report["date"] == "2026-08-23":
                raise bot.TelegramError("network unavailable")
            return 1
        with TemporaryDirectory() as folder:
            path = Path(folder) / "reports.sqlite3"
            with (
                patch.object(replay, "iter_reports", side_effect=rows),
                patch.object(replay, "format_report", return_value="ПРАЙМ"),
                patch.object(monitor, "load_replay_start", return_value=first),
                patch.object(monitor, "subscribed_chats", return_value=[8]),
                patch.object(monitor, "run_next_day", side_effect=lambda *a, **k: replay.run_next_day(*a, path=path, **k)),
                patch.object(monitor, "pending_deliveries", side_effect=lambda: replay.pending_deliveries(path)),
                patch.object(monitor, "mark_delivered", side_effect=lambda day: replay.mark_delivered(day, path)),
                patch.object(monitor, "load_report", side_effect=lambda day, mode: {"date": str(day)}),
                patch.object(monitor, "publish", side_effect=send),
            ):
                for day in ("2026-12-11", "2026-12-12"):
                    with self.assertRaises(bot.TelegramError):
                        monitor.replay(Mock(), day)
                self.assertEqual(replay.pending_deliveries(path), ["2026-08-23"])
                self.assertEqual(len(replay.saved_reports(path)), 2)

    def test_retry_delivery_does_not_advance_the_same_scheduled_day(self):
        day = date(2026, 8, 23)

        def rows(start, end, **kwargs):
            yield report_row(day=start), set()

        with TemporaryDirectory() as folder:
            path = Path(folder) / "reports.sqlite3"
            with (
                patch.object(replay, "iter_reports", side_effect=rows),
                patch.object(replay, "format_report", return_value="ПРАЙМ"),
                patch.object(monitor, "load_replay_start", return_value=day),
                patch.object(monitor, "subscribed_chats", return_value=[8]),
                patch.object(monitor, "run_next_day", side_effect=lambda *a, **k: replay.run_next_day(*a, path=path, **k)),
                patch.object(monitor, "pending_deliveries", side_effect=lambda: replay.pending_deliveries(path)),
                patch.object(monitor, "mark_delivered", side_effect=lambda day: replay.mark_delivered(day, path)),
                patch.object(monitor, "load_report", side_effect=lambda day, mode: {"date": str(day)}),
                patch.object(monitor, "publish", side_effect=[RuntimeError("ошибка отправки"), 1]) as publish,
            ):
                with self.assertRaises(RuntimeError):
                    monitor.replay(Mock(), "2026-12-07")
                self.assertEqual(replay.pending_deliveries(path), ["2026-08-23"])
                self.assertIsNone(monitor.replay(Mock(), "2026-12-07"))
                self.assertEqual(publish.call_count, 2)
                self.assertEqual(replay.pending_deliveries(path), [])
                with closing(sqlite3.connect(path)) as conn:
                    self.assertEqual(conn.execute("SELECT last_date FROM replay_state").fetchone(), ("2026-08-23",))
                    self.assertEqual(conn.execute("SELECT COUNT(*) FROM report_payloads").fetchone(), (1,))


class ReplayDeliveryIntegrationTests(unittest.TestCase):
    def setUp(self):
        folder = Path(self.enterContext(TemporaryDirectory()))
        self.path = folder / "reports.sqlite3"
        self.client = Mock(bot_id="test-bot")
        self.first = date(2026, 8, 23)
        self.enterContext(patch.object(store, "env", return_value={
            "PRIME_MONITOR_DB": str(folder / "telegram.sqlite3")
        }))
        self.enterContext(patch.object(replay, "format_report", return_value="ПРАЙМ"))
        self.calculate = self.enterContext(patch.object(replay, "iter_reports", side_effect=self.rows))
        self.enterContext(patch.object(monitor, "load_replay_start", return_value=self.first))
        self.enterContext(patch.object(monitor, "run_next_day", side_effect=lambda *a, **k: replay.run_next_day(*a, path=self.path, **k)))
        self.enterContext(patch.object(monitor, "run_manual_day", side_effect=lambda *a, **k: replay.run_manual_day(*a, path=self.path, **k)))
        self.enterContext(patch.object(monitor, "pending_deliveries", side_effect=lambda: replay.pending_deliveries(self.path)))
        self.enterContext(patch.object(monitor, "mark_delivered", side_effect=lambda day: replay.mark_delivered(day, self.path)))
        self.enterContext(patch.object(monitor, "load_report", side_effect=lambda day, mode: _render(
            replay.saved_reports(self.path), date.fromisoformat(str(day)) - store.DAY, mode)))

    def rows(self, start, end, **kwargs):
        yield report_row(day=start), set()

    def subscribe(self, chat=8, command="/subscribe"):
        bot.handle(self.client, {"message": {"chat": {"type": "private", "id": chat}, "text": command}})
        self.client.message.reset_mock()

    def test_no_subscribers_then_retry_same_scheduled_day(self):
        with self.assertRaises(bot.NoSubscribersError):
            monitor.replay(self.client, "2026-12-19")
        self.calculate.assert_not_called()
        self.assertEqual(replay.saved_reports(self.path), [])
        self.subscribe()
        self.assertEqual(monitor.replay(self.client, "2026-12-19")["date"], "2026-08-23")
        self.assertIsNone(monitor.replay(self.client, "2026-12-19"))
        self.assertEqual(self.client.message.call_count, 1)
        self.assertEqual(replay.pending_deliveries(self.path), [])
        self.assertEqual(len(replay.saved_reports(self.path)), 1)

    def test_subscriber_leaves_after_preflight_report_remains_queued(self):
        self.subscribe()
        def rows(start, end, **kwargs):
            self.subscribe(command="/unsubscribe")
            yield report_row(day=start), set()
        self.calculate.side_effect = rows
        with self.assertRaises(bot.NoSubscribersError):
            monitor.replay(self.client, "2026-12-19")
        self.assertEqual(replay.pending_deliveries(self.path), ["2026-08-23"])
        self.subscribe()
        self.assertIsNone(monitor.replay(self.client, "2026-12-19"))
        self.assertEqual(self.client.message.call_count, 1)
        self.assertEqual(replay.pending_deliveries(self.path), [])

    def test_previous_delivery_survives_new_database_failure(self):
        self.subscribe()
        self.client.message.side_effect = bot.TelegramError("temporary failure")
        with self.assertRaises(bot.TelegramError):
            monitor.replay(self.client, "2026-12-18")
        self.assertEqual(replay.pending_deliveries(self.path), ["2026-08-23"])
        self.client.message.side_effect = None
        self.client.message.reset_mock()
        self.calculate.side_effect = RuntimeError("database failure")
        with self.assertRaisesRegex(RuntimeError, "database failure"):
            monitor.replay(self.client, "2026-12-19")
        self.assertEqual(self.client.message.call_count, 1)
        self.assertEqual(replay.pending_deliveries(self.path), [])
        self.assertEqual(len(replay.saved_reports(self.path)), 1)
        self.calculate.side_effect = self.rows
        self.assertEqual(monitor.replay(self.client, "2026-12-19")["date"], "2026-08-24")
        self.assertEqual(self.client.message.call_count, 2)

    def test_both_failures_preserve_calculation_error_and_queue(self):
        self.subscribe()
        self.client.message.side_effect = bot.TelegramError("temporary failure")
        with self.assertRaises(bot.TelegramError):
            monitor.replay(self.client, "2026-12-18")
        self.calculate.side_effect = RuntimeError("database failure")
        with self.assertRaisesRegex(RuntimeError, "database failure"):
            monitor.replay(self.client, "2026-12-19")
        self.assertEqual(replay.pending_deliveries(self.path), ["2026-08-23"])
        self.assertEqual(len(replay.saved_reports(self.path)), 1)

    def test_retry_alert_only_and_other_chat_is_not_blocked(self):
        self.subscribe(8)
        self.subscribe(9)
        def rows(start, end, **kwargs):
            row = report_row(day=start)
            row["new_alerts"] = [{"metric": "ended_subscriptions", "observed": 14000, "expected": 245}]
            yield row, {"ended_subscriptions"}
        self.calculate.side_effect = rows
        def send(chat, body, **kwargs):
            if chat == 8 and "Аномалия /" in body:
                raise bot.TelegramError("temporary failure")
        self.client.message.side_effect = send
        with self.assertRaises(bot.TelegramError):
            monitor.replay(self.client, "2026-12-19")
        self.assertEqual([call.args[0] for call in self.client.message.call_args_list], [8, 8, 9, 9])
        self.assertEqual(replay.pending_deliveries(self.path), ["2026-08-23"])
        self.client.message.reset_mock()
        self.client.message.side_effect = None
        self.assertIsNone(monitor.replay(self.client, "2026-12-19"))
        self.client.message.assert_called_once()
        self.assertEqual(self.client.message.call_args.args[0], 8)
        self.assertIn("Аномалия /", self.client.message.call_args.args[1])
        self.assertEqual(replay.pending_deliveries(self.path), [])

    def test_manual_monitor_replay_does_not_skip_scheduled_delivery(self):
        self.subscribe()
        monitor.replay(self.client, "2026-12-18")
        self.assertEqual(monitor.replay()["date"], "2026-08-24")
        self.assertEqual(self.client.message.call_count, 1)
        self.assertEqual(monitor.replay(self.client, "2026-12-19")["date"], "2026-08-24")
        self.assertIsNone(monitor.replay(self.client, "2026-12-19"))
        self.assertEqual(self.client.message.call_count, 2)
        self.assertEqual(len(replay.saved_reports(self.path)), 2)


class MonitorCommandTests(unittest.TestCase):
    def test_scheduled_cli_without_subscribers_returns_error(self):
        with (
            patch.object(sys, "argv", ["monitor", "replay", "--scheduled", "--send"]),
            patch.object(monitor, "env", return_value={}),
            patch.object(monitor, "configure_logging"),
            patch.object(monitor, "configured_bot", return_value=Mock()),
            patch.object(monitor, "subscribed_chats", return_value=[]),
            patch.object(monitor, "run_next_day") as run,
            self.assertLogs(monitor.LOGGER, level="ERROR") as log,
        ):
            self.assertEqual(monitor.main(), 1)
            self.assertIn("/subscribe", " ".join(log.output))
            run.assert_not_called()

    def test_manual_send_failure_explains_how_to_retry(self):
        with (
            patch.object(sys, "argv", ["monitor", "report", "--date", "2026-08-23", "--send"]),
            patch.object(monitor, "env", return_value={}),
            patch.object(monitor, "configure_logging"),
            patch.object(monitor, "configured_bot", return_value=Mock()),
            patch.object(monitor, "subscribed_chats", return_value=[8]),
            patch.object(monitor, "build_day", return_value=report_row()),
            patch.object(monitor, "save_day"),
            patch.object(monitor, "load_report", return_value={}),
            patch.object(monitor, "publish", side_effect=bot.TelegramError("temporary failure")),
            self.assertLogs(monitor.LOGGER, level="WARNING") as log,
        ):
            self.assertEqual(monitor.main(), 1)
            self.assertIn("report --date 2026-08-23 --send", " ".join(log.output))

    def test_demo_cannot_call_working_database_or_bot(self):
        for command in (
            ["replay", "--send"], ["sync", "--start", "2026-08-22", "--end", "2026-08-24"],
            ["backfill", "--start", "2026-08-23", "--end", "2026-08-24"],
            ["report", "--date", "2026-08-23", "--send"], ["notify-failure"],
        ):
            with (
                self.subTest(command=command),
                patch.object(sys, "argv", ["monitor", *command]),
                patch.object(monitor, "env", return_value={"PRIME_SOURCE": "demo"}),
                patch.object(monitor, "configured_bot") as client,
                patch.object(monitor, "run_backfill") as backfill,
                patch.object(monitor, "run_next_day") as replay_day,
                patch.object(monitor, "configure_logging") as logging_setup,
            ):
                with self.assertRaises(SystemExit) as error:
                    monitor.main()
                self.assertEqual(error.exception.code, 2)
                for call in (client, backfill, replay_day, logging_setup):
                    call.assert_not_called()

    def test_backfill_and_sync_agree_on_date_convention(self):
        for command, start in (("backfill", "2026-08-31"), ("sync", "2026-08-30")):
            with (
                patch.object(sys, "argv", ["monitor", command, "--start", start, "--end", start]),
                patch.object(monitor, "env", return_value={}),
                patch.object(monitor, "configure_logging"),
                patch.object(monitor, "run_backfill", return_value=1) as run,
            ):
                self.assertEqual(monitor.main(), 0)
                self.assertEqual(run.call_args.args, (date(2026, 8, 31), date(2026, 8, 31)))

    def test_doctor_requires_database_and_allows_partial_external_data(self):
        engine = Mock()
        engine.connect.return_value.__enter__ = Mock(return_value=Mock())
        engine.connect.return_value.__exit__ = Mock(return_value=False)
        with (
            patch.object(monitor, "saved_reports", return_value=[]),
            patch.object(monitor, "load_cbr_rate", return_value=Mock()),
            patch.object(monitor, "load_imoex", return_value=None),
            patch.object(monitor, "get_engine", return_value=engine),
            patch.object(monitor, "env", return_value={}) as config,
        ):
            self.assertFalse(monitor.check_connections(date(2026, 8, 22)))
            config.return_value = {"PRIME_DSN": "configured"}
            self.assertTrue(monitor.check_connections(date(2026, 8, 22)))

    def test_error_log_does_not_expose_exception_credentials(self):
        with (
            patch.object(sys, "argv", ["monitor", "report", "--date", "2026-08-23"]),
            patch.object(monitor, "env", return_value={}),
            patch.object(monitor, "configure_logging"),
            patch.object(monitor, "build_day", side_effect=ValueError("test-password-123")),
            self.assertLogs(monitor.LOGGER, level="ERROR") as log,
        ):
            self.assertEqual(monitor.main(), 1)
        self.assertNotIn("test-password-123", " ".join(log.output))
        self.assertIn("2026-08-23", " ".join(log.output))


if __name__ == "__main__":
    unittest.main()
