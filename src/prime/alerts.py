"""Правила бизнес-алёртов для дневной витрины ПРАЙМ."""

from datetime import date

import pandas as pd

LOOKBACK_WEEKS = 8
MIN_COMPARABLE_DAYS = 4
MAD_MULTIPLIER = 4
RULES = {
    "ended_subscriptions": ("subscription_quality", "reconciled", "up", 0.50),
    "revenue": ("payments_complete", True, "down", 0.20),
    "average_payment": ("payments_complete", True, "up", 0.15),
}
DEFAULT_THRESHOLDS = {metric: change for metric, (_, _, _, change) in RULES.items()}


def _baseline_days(day: pd.Timestamp) -> list[pd.Timestamp]:
    return [day - pd.Timedelta(weeks=n) for n in range(1, LOOKBACK_WEEKS + 1)]


def detect_anomalies(daily: pd.DataFrame, day: date, thresholds: dict[str, float] | None = None) -> dict:
    """Сравнить день с предыдущими восемью одноимёнными днями недели."""
    day = pd.Timestamp(day)
    current = daily.reindex([day]).iloc[0]
    same_weekday = daily.reindex(_baseline_days(day))
    if thresholds is None:
        thresholds = DEFAULT_THRESHOLDS
    result = {}

    for metric, (quality, valid, direction, _) in RULES.items():
        observed = current[metric]
        if pd.isna(current[quality]) or current[quality] != valid or pd.isna(observed):
            result[metric] = {"status": "missing_data"}
            continue
        history = same_weekday.loc[same_weekday[quality].eq(valid), metric].dropna()
        if len(history) < MIN_COMPARABLE_DAYS:
            result[metric] = {"status": "insufficient_history"}
            continue

        expected = history.median()
        mad = (history - expected).abs().median()
        minimum = abs(expected) * thresholds[metric]
        threshold = max(minimum, MAD_MULTIPLIER * mad)
        deviation = observed - expected if direction == "up" else expected - observed
        result[metric] = {
            # Погрешность float при точном равенстве порогу не должна открывать инцидент.
            "status": "anomaly" if round(deviation - threshold, 9) > 0 else "normal",
            "observed": float(observed),
            "expected": float(expected),
            "threshold": float(threshold),
        }
    return result


def update_incidents(
    assessments: dict, open_incidents: set[str]
) -> tuple[set[str], list[str]]:
    """Открыть новый инцидент или закрыть его после подтверждённой нормы."""
    still_open = open_incidents.copy()
    new_incidents = []
    for metric, result in assessments.items():
        if result["status"] == "anomaly" and metric not in still_open:
            still_open.add(metric)
            new_incidents.append(metric)
        elif result["status"] == "normal":
            still_open.discard(metric)
    return still_open, new_incidents


def _leading_channel(daily: pd.DataFrame, channels: pd.DataFrame, day: date) -> dict:
    """Выбрать канал с наибольшим превышением собственной медианы."""
    current = pd.Timestamp(day)
    window = daily.reindex([current, *_baseline_days(current)])
    valid = window["subscription_quality"].eq("reconciled") & window["ended_subscriptions"].notna()
    totals = window.loc[valid, "ended_subscriptions"]
    rows = channels.loc[channels["day"].isin(totals.index)]
    invalid = (rows.duplicated(["day", "channel"], keep=False)
               | rows["channel"].isna() | rows["ended_subs"].isna() | rows["ended_subs"].lt(0))
    invalid_days = rows.loc[invalid, "day"]
    rows = rows.loc[~rows["day"].isin(invalid_days)]
    if rows.empty or current not in totals.index:
        return {}

    # Отсутствие канала означает ноль только за сутки с полной разбивкой.
    counts = rows.pivot(index="day", columns="channel", values="ended_subs").fillna(0)
    complete = counts.sum(axis=1).eq(totals.reindex(counts.index))
    counts = counts.loc[complete]
    if current not in counts.index or len(counts) - 1 < MIN_COMPARABLE_DAYS:
        return {}

    observed = counts.loc[current]
    expected = counts.drop(index=current).median()
    excess = (observed - expected).clip(lower=0)
    positive_total = excess.sum()
    if positive_total == 0:
        return {}

    # При равенстве вкладов выбираем первый канал по алфавиту.
    top = excess.sort_index().idxmax()
    return {
        "channel": str(top),
        "channel_count": int(observed[top]),
        "channel_expected": float(expected[top]),
        "channel_excess": float(excess[top]),
        "channel_contribution": float(excess[top] / positive_total),
    }


def alert_details(
    assessments: dict, new: list[str], channels: pd.DataFrame, *, daily: pd.DataFrame, day: date,
) -> list[dict]:
    """Дополнить только новые инциденты, не меняя правила их открытия."""
    alerts = [{"metric": metric, **assessments[metric]} for metric in new]
    for alert in alerts:
        if alert["metric"] == "ended_subscriptions":
            alert.update(_leading_channel(daily, channels, day))
    return alerts
