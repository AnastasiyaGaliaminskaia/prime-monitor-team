"""Один формат сохранённых отчётов для веба и Telegram."""
import json
from datetime import date, timedelta
from functools import lru_cache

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


def _events(rows):
    events = []
    quality = None
    for row in rows:
        day = row["day"]
        failures = [item["name"] for item in row.get("quality_checks", ()) if not item["ok"]]
        if failures:
            if quality is not None and date.fromisoformat(day) - DAY == date.fromisoformat(quality["last_date"]):
                quality["last_date"] = day
            else:
                quality = {
                    "id": f"{day}:quality", "date": day, "last_date": day, "type": "quality",
                    "title": "Неполные или некорректные данные", "detail": ", ".join(failures) + ".",
                    "action": "Проверьте дневную выгрузку за эту дату.",
                }
                events.append(quality)
        else:
            quality = None
        for alert in row.get("new_alerts", ()):
            key = alert["metric"]
            detail = f"{number(alert['observed'], 2)} при обычном значении {number(alert['expected'], 2)}."
            if "channel" in alert:
                detail += f" Ведущий канал: {alert['channel']} ({alert['channel_count']} завершений)."
            events.append({
                "id": f"{day}:{key}", "date": day, "last_date": day, "type": "business",
                "title": ALERT_TITLES.get(key, key), "detail": detail,
                "action": "Посмотрите динамику и данные за эту дату.",
            })
    return events


@lru_cache(maxsize=1)
def _demo_reports():
    rows = json.loads((ASSETS / "demo_history.json").read_text(encoding="utf-8"))
    demo = []
    for index, row in enumerate(rows):
        day = date.fromisoformat(row["date"])
        recent = rows[max(0, index - 6):index + 1]
        complete = len(recent) == 7 and all(item["revenue"] is not None for item in recent)
        revenue = sum(item["revenue"] for item in recent) if complete else None
        payments = sum(item["payments_count"] for item in recent) if complete else None
        demo.append({
            "report_date": (day + DAY).isoformat(), "day": day.isoformat(),
            "day_metrics": row,
            "week_metrics": {
                "revenue": revenue, "payments_count": payments,
                "average_payment": revenue / payments if payments else None,
                "active_subscriptions": row["active_subscriptions"] if len(recent) == 7 else None,
            },
            "quality_checks": [{"name": "Покрытие суток", "ok": row["revenue"] is not None,
                                "detail": "Демонстрационная проверка платежей."}],
        })
    return demo


def _render(rows, selected, mode):
    if not rows:
        raise ValueError("Нет готовых отчётов. Выполните prime backfill --start 2026-08-19 --end 2026-08-24.")
    by_day = {row["day"]: row for row in rows}
    first, last = rows[0], rows[-1]
    if selected is None:
        row = next((item for item in reversed(rows)
                    if item.get("quality_checks") and all(check["ok"] for check in item["quality_checks"])), last)
    else:
        row = by_day.get(selected.isoformat())
        if row is None:
            raise ValueError(f"За {label(selected)} нет сохранённого отчёта. "
                             f"Границы витрины: {label(first['day'])} – {label(last['day'])}.")
    day = date.fromisoformat(row["day"])
    prior = by_day.get((day - DAY).isoformat(), {})
    prior_week = by_day.get((day - WEEK).isoformat(), {})
    metrics = []
    for key, (name, kind) in METRICS.items():
        current = metric_value(row["day_metrics"], key)
        current_week = metric_value(row["week_metrics"], key)
        metrics.append({
            "key": key, "name": name, "unit": UNITS[kind], "value": current,
            "change": compare(current, metric_value(prior.get("day_metrics", {}), key)),
            "week_value": current_week,
            "week_change": compare(current_week, metric_value(prior_week.get("week_metrics", {}), key)),
            "issues": issues_text(row["day_metrics"].get("issues", {}).get(key, {})),
            "week_issues": issues_text(row["week_metrics"].get("issues", {}).get(key, {})),
        })

    events = _events([item for item in rows if item["day"] <= row["day"]])
    history = []
    start = date.fromisoformat(first["day"])
    for offset in range((day - start).days + 1):
        key = (start + timedelta(days=offset)).isoformat()
        values = by_day.get(key, {}).get("day_metrics", {})
        history.append({"date": key, **{metric: metric_value(values, metric) for metric in METRICS}})
    factors = row.get("factors", {})
    series = [factors.get(key) for key in FACTOR_KEYS]
    factor_issues = [item for section in factors.get("issues", {}).values() for item in issues_text(section)]
    if not factors:
        factor_issues = [{"date": None, "message": "Факторы доступны в отчётах учебной базы."}]
    checks = row.get("quality_checks", [])
    rate = row.get("cbr_rate")
    return {
        "date": row["report_date"], "day": row["day"], "metrics": metrics,
        "mode": mode, "source": "Синтетические данные" if mode == "demo" else "Учебная база ПРАЙМ",
        "cbr": {"rate": rate["rubles_per_usd"], "effective_date": rate["effective_date"]} if rate else None,
        "cbr_status": "ok" if rate else "unavailable",
        "imoex": row.get("imoex"), "channel_factors": row.get("channel_factors"),
        "checks": checks, "events": events, "new_alerts": [item for item in events if item["date"] == row["day"]],
        "status": "quality" if any(not item["ok"] for item in checks) else
                  "business" if any(item["status"] == "anomaly" for item in row.get("alert_assessments", {}).values()) else "normal",
        "history": history, "factors": series if all(item is not None for item in series) else None,
        "factor_issues": factor_issues, "data_bounds": {"min": first["day"], "max": last["day"]},
    }


def load_data_day(day=None, mode=None):
    if isinstance(day, str):
        day = date.fromisoformat(day)
    mode = mode or ("demo" if env().get("PRIME_SOURCE") == "demo" else "database")
    return _render(_demo_reports() if mode == "demo" else saved_reports(), day, mode)


def load_report(report_date=None, mode=None):
    if isinstance(report_date, str):
        report_date = date.fromisoformat(report_date)
    return load_data_day(report_date - DAY if report_date else None, mode)
