"""Один формат сохранённых отчётов для веба и Telegram."""
import json
from datetime import date, timedelta
from functools import lru_cache
from statistics import median

from .replay import saved_reports
from .report import METRICS, REASONS
from .store import ASSETS, DAY, env

WEEK = timedelta(days=7)
FACTOR_KEYS = ("previous_revenue", "payment_count_effect", "average_payment_effect", "current_revenue")
UNITS = {"money": "₽", "percent": "%", "count": ""}
ALERT_TITLES = {
    "revenue": "Падение выручки",
    "average_payment": "Рост среднего платежа",
    "ended_subscriptions": "Рост числа завершённых подписок",
}
ALERT_ACTIONS = {
    "revenue": "Проверьте число успешных платежей и средний платёж.",
    "average_payment": "Проверьте цены тарифов и состав успешных платежей.",
    "ended_subscriptions": "Проверьте причины завершений и затронутые каналы.",
}


def label(day):
    if isinstance(day, str):
        day = date.fromisoformat(day)
    return f"{day:%d.%m.%Y}"


def number(value, digits=0):
    return f"{value:,.{digits}f}".replace(",", " ").replace(".", ",")


def metric_text(metric, period="day"):
    value_key, delta_key = ("week_value", "week_change") if period == "week" else ("value", "change")
    value, change = metric[value_key], metric[delta_key]
    unit = f" {metric['unit']}" if metric["unit"] else ""
    digits = 2 if metric["key"] == "average_payment" or metric["unit"] == "%" else 0
    formatted = "нет данных" if value is None else number(value, digits) + unit
    return formatted, None if change is None else f"{change:+.1f}%".replace(".", ",")


def compare(value, previous):
    if value is None or previous in (None, 0):
        return None
    return (value - previous) / previous * 100


def metric_value(values, key):
    value = values.get(key)
    if value is not None and METRICS[key][1] == "percent":
        return value * 100
    return value


def issues_text(issues):
    return [
        {"date": key if key != "period" else None, "message": REASONS.get(value, value)}
        for key, value in issues.items()
    ]


def _business_event(day, metric, alert, opened):
    # Дата первого сохранённого наблюдения может отличаться от даты открытия.
    return {
        "id": f"{day}:{metric}", "date": day, "last_date": day, "period_end": day,
        "type": "business", "metric": metric, "opened_on": day if opened else None,
        "closed_on": None, "status": "open", "unverified_dates": [],
        "latest_observation": {"date": day, "observed": alert["observed"], "expected": alert["expected"]},
        "opening_channel": {"name": alert["channel"], "count": alert["channel_count"]}
        if opened and "channel" in alert else None,
        "title": ALERT_TITLES.get(metric, metric),
        "action": ALERT_ACTIONS.get(metric, "Посмотрите динамику и данные за эту дату."),
    }


def _business_detail(event):
    observation = event["latest_observation"]
    observed, expected = observation["observed"], observation["expected"]
    metric = event["metric"]
    digits, unit = (0, " подписок") if metric == "ended_subscriptions" else (2, " ₽")
    expected_digits = 1 if metric == "ended_subscriptions" and expected % 1 else digits
    change = compare(observed, expected)
    delta = f" ({change:+.1f}%)".replace(".", ",") if change is not None else ""
    detail = f"{number(observed, digits)}{unit} при обычном значении {number(expected, expected_digits)}{unit}{delta}."
    parts = []
    if event["status"] == "closed":
        parts.append(f"Инцидент завершён: норма подтверждена {label(event['closed_on'])}.")
    elif event["status"] == "ended_unknown":
        parts.append(f"Новый инцидент открыт {label(event['superseded_on'])}; дата завершения предыдущего неизвестна.")
    elif event["status"] == "unverified":
        parts.append("Текущее состояние не проверено; закрытие инцидента не подтверждено.")
    elif event["opened_on"] != event["last_date"]:
        parts.append("Инцидент продолжается.")
    if event["opened_on"] is None:
        parts.append("Дата открытия неизвестна (инцидент уже шёл на первом доступном наблюдении).")
    if event["opened_on"] != observation["date"] or event["status"] != "open":
        parts.append(f"Последнее подтверждение {label(observation['date'])}: {detail}")
    else:
        parts.append(detail)
    channel = event["opening_channel"]
    if channel:
        parts.append(f"Ведущий канал при открытии {label(event['opened_on'])}: {channel['name']} "
                     f"({number(channel['count'])} завершений).")
    missing = event["unverified_dates"]
    if missing:
        dates = ", ".join(label(day) for day in missing[:3])
        if len(missing) > 3:
            dates += f" и ещё {len(missing) - 3} дн."
        parts.append(f"Непроверенные даты: {dates}.")
    return " ".join(parts)


def _unverified(event, day):
    event["status"] = "unverified"
    event["period_end"] = day
    event["unverified_dates"].append(day)


def _events(rows):
    events = []
    previous_day = None
    previous_failures = set()
    quality = None
    business = {}
    new_events = []
    for row in rows:
        day = row["day"]
        consecutive = previous_day == (date.fromisoformat(day) - DAY).isoformat()
        if not consecutive:
            previous_failures = set()
            quality = None
            if previous_day is not None:
                missing = date.fromisoformat(previous_day) + DAY
                while business and missing.isoformat() < day:
                    for event in business.values():
                        _unverified(event, missing.isoformat())
                    missing += DAY
        new_events = []
        failures = [item["name"] for item in row.get("quality_checks", ()) if not item["ok"]]
        failed = set(failures)
        if failures:
            if quality is not None and failed == previous_failures:
                quality["last_date"] = day
            else:
                quality = {
                    "id": f"{day}:quality", "date": day, "last_date": day, "type": "quality",
                    "title": "Неполные или некорректные данные",
                    "detail": ", ".join(failures) + ".",
                    "action": "Проверьте дневные выгрузки.",
                }
                events.append(quality)
                if failed - previous_failures:
                    new_events.append(quality.copy())
        else:
            quality = None
        previous_failures = failed
        previous_day = day

        # Сохранённые оценки описывают каждый день, new_alerts — только начало инцидента.
        new_alerts = {alert["metric"]: alert for alert in row.get("new_alerts", ())}
        assessments = dict(row.get("alert_assessments", {}))
        assessments.update(new_alerts)
        for metric in dict.fromkeys((*business, *assessments)):
            alert = assessments.get(metric, {})
            opened = metric in new_alerts
            status = "anomaly" if opened else alert.get("status")
            previous = business.get(metric)
            if status == "normal":
                if previous is not None:
                    previous.update(status="closed", closed_on=day)
                    del business[metric]
            elif status == "anomaly":
                if previous is not None and not opened:
                    previous.update(status="open", last_date=day, period_end=day,
                                    latest_observation={"date": day, "observed": alert["observed"],
                                                        "expected": alert["expected"]})
                else:
                    if previous is not None:
                        # Новое открытие известно, но дата закрытия в сохранённой истории отсутствует.
                        previous.update(status="ended_unknown", superseded_on=day)
                    event = _business_event(day, metric, alert, opened)
                    events.append(event)
                    business[metric] = event
                    if opened:
                        new_events.append({**event, "detail": _business_detail(event)})
            elif previous is not None:
                # Пропуск, малая история и отсутствие оценки не доказывают норму.
                _unverified(previous, day)
    for event in events:
        if event["type"] == "business":
            event["detail"] = _business_detail(event)
    return events, new_events


@lru_cache(maxsize=1)
def _demo_reports():
    rows = json.loads((ASSETS / "demo_history.json").read_text(encoding="utf-8"))
    for index, row in enumerate(rows):
        complete = row["revenue"] is not None
        row["new_paying_clients"] = 460 + index * 7 if complete else None
        row["failed_payments"] = 810 + index * 9 if complete else None
        row["starting_subscriptions"] = rows[index - 1]["active_subscriptions"] if index else 562200
        row.update(_demo_period([row]))

    demo = []
    for index, row in enumerate(rows):
        day = date.fromisoformat(row["date"])
        recent = rows[max(0, index - 6):index + 1]
        weekly = _demo_period(recent) if len(recent) == 7 else {}
        previous = _demo_period(rows[index - 13:index - 6]) if index >= 13 else {}
        factors = {}
        if weekly.get("revenue") is not None and previous.get("revenue") is not None:
            count = (weekly["payments_count"] - previous["payments_count"]) * previous["average_payment"]
            factors = dict(zip(FACTOR_KEYS, (previous["revenue"], count,
                           weekly["revenue"] - previous["revenue"] - count, weekly["revenue"])))
        checks = [
            {"name": "Покрытие суток", "ok": row["revenue"] is not None,
             "detail": "24 часа UTC" if row["revenue"] is not None else "Нет выгрузки платежей за часть суток."},
            {"name": "Снимок активных подписок", "ok": True, "detail": "Снимок на конец дня доступен."},
        ]
        alerts = []
        assessments = {"ended_subscriptions": {"status": "normal"}}
        if row["date"] in {"2026-08-22", "2026-08-23"}:
            alert = {"metric": "ended_subscriptions", "observed": row["ended_subscriptions"],
                     "expected": median(item["ended_subscriptions"] for item in rows[index - 21:index:7])}
            assessments["ended_subscriptions"] = {**alert, "status": "anomaly"}
            if row["date"] == "2026-08-22":
                alerts.append(alert)
        demo.append({
            "report_date": (day + DAY).isoformat(), "day": day.isoformat(),
            "day_metrics": row, "week_metrics": weekly,
            "factors": factors, "quality_checks": checks, "new_alerts": alerts,
            "alert_assessments": assessments,
        })
    return demo


def _demo_period(rows):
    result = {
        "active_subscriptions": rows[-1]["active_subscriptions"],
        "churn_rate": sum(row["ended_subscriptions"] for row in rows) / rows[0]["starting_subscriptions"],
    }
    if all(row["revenue"] is not None for row in rows):
        revenue = sum(row["revenue"] for row in rows)
        payments = sum(row["payments_count"] for row in rows)
        failed = sum(row["failed_payments"] for row in rows)
        result.update(revenue=revenue, payments_count=payments, average_payment=revenue / payments,
                      new_paying_clients=sum(row["new_paying_clients"] for row in rows),
                      failed_payment_rate=failed / (payments + failed))
    else:
        result["issues"] = {
            key: {row["date"]: "incomplete_coverage" for row in rows if row["revenue"] is None}
            for key in ("revenue", "payments_count", "average_payment", "new_paying_clients", "failed_payment_rate")
        }
    return result


def _render(rows, selected, mode):
    if not rows:
        raise ValueError(
            "В витрине пока нет отчётов. Для первичной загрузки выполните "
            "uv run python -m prime.monitor sync --start 2026-08-08 --end 2026-08-30."
        )
    by_day = {row["day"]: row for row in rows}
    first, last = rows[0], rows[-1]
    latest_complete = next((
        item for item in reversed(rows)
        if item.get("quality_checks") and all(check["ok"] for check in item["quality_checks"])
        and all(metric_value(item["day_metrics"], key) is not None for key in METRICS)
    ), None)
    if selected is None:
        row = latest_complete or last
    else:
        row = by_day.get(selected.isoformat())
        if row is None:
            raise ValueError(f"За {label(selected)} нет сохранённого отчёта. "
                             f"Границы витрины: {label(first['day'])} – {label(last['day'])}.")
    day = date.fromisoformat(row["day"])
    week_start = day - WEEK + DAY
    week_checks = []
    for offset in range(7):
        key = (week_start + offset * DAY).isoformat()
        checks = by_day.get(key, {}).get("quality_checks") or []
        week_checks.append({
            "date": key, "total": len(checks), "failed": [check["name"] for check in checks if not check["ok"]],
        })
    prior = by_day.get((day - DAY).isoformat(), {})
    prior_week = by_day.get((day - WEEK).isoformat(), {})
    previous_day = row.get("previous_day_metrics", prior.get("day_metrics", {}))
    previous_week = row.get("previous_week_metrics", prior_week.get("week_metrics", {}))
    metrics = []
    for key, (name, kind) in METRICS.items():
        current = metric_value(row["day_metrics"], key)
        current_week = metric_value(row["week_metrics"], key)
        metrics.append({
            "key": key, "name": name, "unit": UNITS[kind], "value": current,
            "change": compare(current, metric_value(previous_day, key)),
            "week_value": current_week,
            "week_change": compare(current_week, metric_value(previous_week, key)),
            "issues": issues_text(row["day_metrics"].get("issues", {}).get(key, {})),
            "week_issues": issues_text(row["week_metrics"].get("issues", {}).get(key, {})),
        })

    events, new_events = _events([item for item in rows if item["day"] <= row["day"]])
    history = []
    start = date.fromisoformat(first["day"])
    for offset in range((day - start).days + 1):
        key = (start + timedelta(days=offset)).isoformat()
        values = by_day.get(key, {}).get("day_metrics", {})
        history.append({"date": key, **{metric: metric_value(values, metric) for metric in METRICS}})
    factors = row.get("factors", {})
    series = [factors.get(key) for key in FACTOR_KEYS]
    channel_factors = row.get("channel_factors") or {}
    leading = channel_factors.get("leading") if not channel_factors.get("reason") else None
    factor_issues = [item for section in factors.get("issues", {}).values() for item in issues_text(section)]
    if not factors:
        factor_issues = [{"date": None, "message": "Для сравнения нужны данные за две полные недели."}]
    checks = row.get("quality_checks", [])
    rate = row.get("cbr_rate")
    return {
        "date": row["report_date"], "day": row["day"], "metrics": metrics,
        "mode": mode, "source": "Синтетические данные" if mode == "demo" else "Учебная база ПРАЙМ",
        "cbr": {"rate": rate["rubles_per_usd"], "effective_date": rate["effective_date"]} if rate else None,
        "cbr_status": "ok" if rate else "unavailable",
        "imoex": row.get("imoex"), "channel_factors": row.get("channel_factors"),
        "leading_channel": {"name": leading["channel"], "delta": leading["delta"]}
        if leading and leading.get("channel") is not None and leading.get("delta") is not None
        and all(item is not None for item in series) else None,
        "checks": checks, "week_checks": week_checks, "events": events,
        "new_alerts": new_events,
        "status": "quality" if any(not item["ok"] for item in checks) else
                  "business" if row.get("new_alerts") or
                  any(item["status"] == "anomaly" for item in row.get("alert_assessments", {}).values()) else "normal",
        "history": history, "factors": series if all(item is not None for item in series) else None,
        "factor_issues": factor_issues, "saved_days": list(by_day),
        "latest_complete_day": latest_complete["day"] if latest_complete else None,
        "data_bounds": {"min": first["day"], "max": last["day"]},
    }


def load_data_day(day=None, mode=None):
    if isinstance(day, str):
        day = date.fromisoformat(day)
    mode = mode or ("demo" if env().get("PRIME_SOURCE") == "demo" else "database")
    return _render(_demo_reports() if mode == "demo" else saved_reports(), day, mode)


def load_report(report_date=None, mode=None):
    if isinstance(report_date, str):
        report_date = date.fromisoformat(report_date)
    if report_date == date.min:
        raise ValueError("Дата отчёта должна быть не раньше 0001-01-02: нужны предыдущие сутки данных.")
    return load_data_day(report_date - DAY if report_date else None, mode)
