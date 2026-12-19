"""Проверки дневных выгрузок, витрины и отчёта ПРАЙМ."""

import logging

import pandas as pd

logger = logging.getLogger(__name__)

QUALITY_REASONS = {
    "invalid_payment_totals": "сумма и число успешных платежей не согласуются",
    "no_endings_in_source": "в источнике нет завершений подписок",
    "reconciliation_failed": "число завершений не сходится с разбивкой по каналам",
    "missing_daily_payment_data": "нет дневных данных о платежах",
}


def check_data_not_empty(report_date: str, df: pd.DataFrame, data_name: str) -> bool:
    """Есть ли строки в дневной выгрузке."""
    if df.empty:
        logger.warning("[ПРОВЕРКА ДАННЫХ] Данные '%s' за %s пусты!", data_name, report_date)
        return False
    return True


def valid_revenue(amounts: pd.Series) -> pd.Series:
    """Выручка за день известна и неотрицательна."""
    return amounts.ge(0).fillna(False)


def check_negative_revenue(report_date: str, df_revenue: pd.DataFrame) -> bool:
    """Проверить дневную выручку на отрицательные значения."""
    if not check_data_not_empty(report_date, df_revenue, "выручка"):
        return False
    if not valid_revenue(df_revenue["total_revenue"]).all():
        logger.error("[ПРОВЕРКА ДАННЫХ] Некорректная выручка за %s!", report_date)
        return False
    return True


def check_sessions_not_zero(report_date, df_sessions) -> bool:
    """Принять выгрузку с числом сессий или признак их наличия из витрины."""
    if isinstance(df_sessions, pd.DataFrame):
        if not check_data_not_empty(report_date, df_sessions, "сессии"):
            return False
        count = df_sessions["sessions_count"].iloc[0]
    else:
        count = df_sessions
    if pd.isna(count) or count <= 0:
        logger.warning("[ПРОВЕРКА ДАННЫХ] Нет сессий за %s.", report_date)
        return False
    return True


def check_sessions_drop(report_date: str, df_sessions: pd.DataFrame) -> bool:
    return check_sessions_not_zero(report_date, df_sessions)


# Эти два учебных порога проверяют отдельные выгрузки. В отчёте
# бизнес-алерты рассчитываются относительно истории в alerts.py.
def check_churn_spike(report_date: str, df_churn: pd.DataFrame) -> bool:
    """Проверить порог завершений за день."""
    if not df_churn.empty and df_churn['churned_subs'].iloc[0] > 1000:
        logger.warning(f"[ПРОВЕРКА ДАННЫХ] Аномальный отток ({df_churn['churned_subs'].iloc[0]}) за {report_date}!")
        return False
    return True


def check_new_clients_spike(report_date: str, df_clients: pd.DataFrame) -> bool:
    """Проверить порог регистраций за день."""
    if not df_clients.empty and df_clients['new_clients'].iloc[0] > 10000:
        logger.warning(f"[ПРОВЕРКА ДАННЫХ] Аномальный всплеск регистраций ({df_clients['new_clients'].iloc[0]}) за {report_date}!")
        return False
    return True


def invalid_payment_totals(counts: pd.Series, amounts: pd.Series) -> pd.Series:
    """Нулевая выручка допустима только при нуле успешных платежей."""
    return counts.lt(0) | ~valid_revenue(amounts) | (counts.eq(0) != amounts.eq(0))


def payment_quality(daily: pd.DataFrame) -> pd.Series:
    """Проверить исходные значения до того, как витрина скроет неполные дни."""
    status = pd.Series("ok", index=daily.index, dtype="str")
    if "payments_count" in daily and "total_revenue" in daily:
        counts = daily["payments_count"]
        amounts = daily["total_revenue"]
        status.loc[invalid_payment_totals(counts, amounts)] = "invalid_payment_totals"
        status.loc[counts.isna() | amounts.isna()] = "missing_daily_payment_data"
    status.loc[~daily["bad_amounts"].eq(0).fillna(False)] = "invalid_amount"
    status.loc[~daily["has_sessions"].eq(True).fillna(False)] = "no_sessions_in_source"
    hours = daily["payment_hours"].fillna(0)
    status.loc[hours.ne(24)] = "incomplete_coverage"
    status.loc[hours.eq(0)] = "no_payments_in_source"
    if "payment_rows" in daily:
        has_rows = daily["payment_rows"].gt(0).fillna(False)
        status.loc[~has_rows] = "no_payments_in_source"
        status.loc[hours.eq(0) & has_rows] = "no_completed_payment_attempts"
    return status


def subscription_quality(movements: pd.DataFrame, channel_totals: pd.Series) -> tuple[pd.Series, pd.Series]:
    """Сверить итоги с каналами и отдельно отметить отсутствие завершений в источнике."""
    complete = movements["ended_subs"].eq(channel_totals)
    status = pd.Series("reconciled", index=movements.index, dtype="str")
    status.loc[~movements["source_has_endings"].eq(True).fillna(False)] = "no_endings_in_source"
    status.loc[~complete.fillna(False)] = "reconciliation_failed"
    return complete, status


def day_checks(row: pd.Series) -> list[dict]:
    """Показать исходные проверки платёжного дня и сверку подписок."""
    subscription_status = row.get("subscription_quality")
    payment_status = row.get("payment_quality")
    checks = [
        ("Платежи в источнике", "payment_rows" if "payment_rows" in row else "payment_hours", lambda v: v > 0,
         "Есть записи о попытках списания.", "Записей о попытках списания нет."),
        ("Покрытие суток", "payment_hours", lambda v: v == 24,
         "Завершённые попытки есть во всех 24 часах UTC.", "Завершённые попытки есть за {value} из 24 часов UTC."),
        ("Записи о сессиях", "has_sessions", lambda v: check_sessions_not_zero(row.name, v),
         "За день есть записи о сессиях.", "За день нет записей о сессиях."),
        ("Суммы успешных платежей", "bad_amounts", lambda v: v == 0,
         "Неположительных и пустых сумм нет.", "Некорректных сумм платежей: {value}."),
    ]
    items = []
    for name, field, passed, success, failure in checks:
        value = row.get(field)
        available = pd.notna(value)
        ok = available and passed(value)
        detail = success if ok else failure.format(value=int(value)) if available else "Нет данных для проверки."
        if field == "bad_amounts" and pd.notna(payment_status) and payment_status in (
            "invalid_payment_totals", "missing_daily_payment_data"
        ):
            ok = False
            detail = QUALITY_REASONS[payment_status]
        items.append({"name": name, "ok": bool(ok), "detail": detail})
    reconciled = bool(pd.notna(subscription_status) and subscription_status == "reconciled")
    items.append({"name": "Завершения подписок", "ok": reconciled,
                  "detail": "Число завершений сверено по каналам." if reconciled else
                  QUALITY_REASONS.get(subscription_status, "Нет результатов сверки числа завершений.")})
    return items
