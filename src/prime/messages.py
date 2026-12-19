"""Тексты сводок для консоли и Telegram."""
from datetime import date
from html import escape

from .presentation import WEEK, label, metric_text, number
from .store import DAY


def period_label(report, period):
    if period == "day":
        return f"Данные за {label(report['day'])} (UTC)"
    selected = date.fromisoformat(report["date"])
    return f"{label(selected - WEEK)} – {label(selected - DAY)} (UTC)"


def summary_text(report, period="day", html=False):
    title = "ПРАЙМ за 7 дней" if period == "week" else "ПРАЙМ за день"
    heading = f"<b>{title}</b>" if html else title
    lines = [heading, period_label(report, period)]
    if not html or report["mode"] == "demo":
        lines.append(report["source"])
    lines.append("Изменения к предыдущим 7 дням" if period == "week" else "Изменения к предыдущему дню")
    lines.append("")
    for metric in report["metrics"]:
        if metric["key"] == "active_subscriptions":
            lines.append("")
        value, change = metric_text(metric, period)
        suffix = f" ({change})" if change is not None else ""
        value = f"<b>{escape(value)}</b>" if html else value
        lines.append(f"{metric['name']} – {value}{suffix}")
    issues_key = "week_issues" if period == "week" else "issues"
    issues = dict.fromkeys(item["message"] for metric in report["metrics"] for item in metric[issues_key])
    if issues:
        explanation = ", ".join(issues)
        lines.extend(("", "Причины пропусков – " + (escape(explanation) if html else explanation)))
    if not any(metric["week_change" if period == "week" else "change"] is not None
               for metric in report["metrics"]):
        lines.extend(("", "Сравнение с предыдущим периодом недоступно."))
    if report["mode"] == "database":
        cbr = report.get("cbr")
        lines.append("")
        if cbr:
            lines.append(f"Курс ЦБ на дату отчёта – {number(cbr['rate'], 4)} ₽ за 1 USD ({label(cbr['effective_date'])})")
        else:
            lines.append("Курс ЦБ недоступен.")
        index = report.get("imoex")
        if index:
            latest = index["latest"]
            lines.append(f"IMOEX – {number(latest['value'], 2)} п. ({label(latest['trade_date'])})")
        else:
            lines.append("Индекс IMOEX недоступен.")
    return "\n".join(lines)


def alert_text(event, source, html=False):
    kind = "Качество данных" if event["type"] == "quality" else "Аномалия"
    title = f"{kind} / {event['title']}"
    if html:
        title = f"<b>{escape(title)}</b>"
    detail = escape(event["detail"]) if html else event["detail"]
    action = escape(event["action"]) if html else event["action"]
    return "\n".join((title, f"{label(event['date'])} (UTC)", source, "", detail, action))


def quality_text(report, period="day"):
    lines = ["<b>Качество данных</b>", period_label(report, period)]
    if report["mode"] == "demo":
        lines.append(report["source"])
    if period == "week":
        days = report["week_checks"]
        covered = sum(day["total"] > 0 for day in days)
        lines.extend(("", f"Результаты проверок за {covered} из 7 дней"))
        for day in days:
            if day["failed"]:
                result = "Не пройдены – " + escape(", ".join(day["failed"]))
            elif day["total"]:
                result = "Все проверки пройдены"
            else:
                result = "Результатов проверок нет"
            lines.append(f"{label(day['date'])} – {result}")
        return "\n".join(lines)
    checks = report["checks"]
    if not checks:
        return "\n".join((*lines, "", "В отчёте нет результатов проверок."))
    passed = [check for check in checks if check["ok"]]
    lines.extend(("", f"Пройдено {len(passed)} из {len(checks)}"))
    for check in checks:
        if not check["ok"]:
            lines.extend(("", f"✕ <b>{escape(check['name'])}</b>", escape(check["detail"])))
    if passed:
        lines.append("")
        lines.extend(f"✓ {escape(check['name'])}" for check in passed)
    return "\n".join(lines)


def factor_text(report):
    end = date.fromisoformat(report["date"])
    heading = [
        "<b>Факторы выручки за 7 дней</b>",
        f"Текущая неделя {label(end - WEEK)} – {label(end - DAY)} (UTC)",
        f"Предыдущая неделя {label(end - 2 * WEEK)} – {label(end - WEEK - DAY)} (UTC)",
    ]
    if report["mode"] == "demo":
        heading.append(report["source"])
    if not report["factors"]:
        reasons = list(dict.fromkeys(
            (label(item["date"]) + " – " if item["date"] else "") + item["message"]
            for item in report["factor_issues"]
        ))
        return "\n".join([*heading, "", *map(escape, reasons or ["Разложение выручки отсутствует."])])
    previous, count, average, current = report["factors"]
    def signed(value):
        return ("+" if value > 0 else "") + number(value, 2)
    lines = [*heading, "",
             f"Предыдущая неделя – {number(previous, 2)} ₽",
             f"Число платежей – {signed(count)} ₽",
             f"Средний платёж – {signed(average)} ₽",
             f"Текущая неделя – {number(current, 2)} ₽",
             "", f"Итого – <b>{signed(current - previous)} ₽</b>"]
    leading = report.get("leading_channel")
    if leading:
        lines.append(f"Ведущий канал по изменению выручки – {escape(leading['name'])}: {signed(leading['delta'])} ₽")
    return "\n".join(lines)
