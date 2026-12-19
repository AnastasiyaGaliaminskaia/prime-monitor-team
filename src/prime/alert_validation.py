"""Ретроспективная проверка правил на календарной дневной витрине."""
from itertools import product

import pandas as pd

from .alerts import MIN_COMPARABLE_DAYS, RULES

GRID = {
    "ended_subscriptions": (.30, .50, .70),
    "revenue": (.10, .15, .20, .25),
    "average_payment": (.10, .15, .20),
}
# Даты событий UTC, отчёт выходит на следующий день.
EVENTS = {
    "average_payment": ["2026-03-01"],
    "ended_subscriptions": ["2026-08-22", "2026-08-23"],
}


def observations(daily, metric, min_attempts=1000):
    """Достоверные наблюдения. Доля ошибок выражена в процентных пунктах."""
    if metric in RULES:
        quality, valid, direction, _ = RULES[metric]
        values = daily[metric].where(daily[quality].eq(valid))
    elif metric == "failed_payment_rate":
        n = daily.completed_attempts
        ok = daily.payments_complete & n.ge(min_attempts) & daily.failed_attempts.between(0, n)
        if "payments_count" in daily:
            ok &= daily.payments_count.between(0, n - daily.failed_attempts)
        values = 100 * daily.failed_attempts / n.where(ok & n.gt(0))
        direction = "up"
    elif metric == "new_paying_clients":
        ok = daily.payments_complete & daily[metric].ge(0)
        if "payments_count" in daily:
            ok &= daily[metric].le(daily.payments_count)
        values = daily[metric].where(ok)
        direction = "down"
    else:
        raise ValueError(metric)
    sign = 1 if direction == "up" else -1
    return values.sort_index().asfreq("D"), sign


def baseline(values, weeks):
    """Сдвиг на целые недели исключает текущий день и будущее."""
    history = pd.concat([values.shift(7 * i) for i in range(1, weeks + 1)], axis=1)
    enough_history = history.count(axis=1) >= MIN_COMPARABLE_DAYS
    center = history.median(axis=1).where(enough_history)
    deviations = history.sub(center, axis=0).abs()
    mad = deviations.median(axis=1)
    return center, mad


def evaluate(values, center, mad, sign, change, coefficient, *, absolute=False):
    minimum = change if absolute else center.abs() * change
    threshold = (mad * coefficient).clip(lower=minimum)
    checked = values.notna() & center.notna()
    # Как в дневном отчёте, исключаем ошибку float при точном равенстве порогу.
    deviation = (values - center) * sign
    alarm = (deviation - threshold).round(9).gt(0) & checked
    # Пропуск сохраняет состояние. Закрывает только подтверждённая норма.
    last_result = alarm.where(checked).ffill()
    opened = last_result.eq(True).fillna(False)
    new = alarm & ~opened.shift(fill_value=False)
    return pd.DataFrame(dict(actual=values, median=center, limit=center + sign * threshold,
                             checked=checked, alarm=alarm, new=new, opened=opened))


def summarize(trace, metric, mask=None):
    """Длительность в календарных днях внутри окна, включая незакрытый хвост."""
    # Только для ретроспективной оценки учитываем соседние дни за границей окна.
    normal = trace.checked & ~trace.alarm
    isolated = trace.alarm & normal.shift(fill_value=False) & normal.shift(-1, fill_value=False)
    if mask is not None:
        trace = trace[mask]
        isolated = isolated[mask]
    checked = int(trace.checked.sum())
    alarms = int(trace.alarm.sum())
    incident_number = trace.new.cumsum()
    lengths = trace.opened.groupby(incident_number).sum()
    lengths = lengths[lengths > 0]
    known = trace.index.isin(pd.to_datetime(EVENTS.get(metric, [])))
    potential = int((isolated & ~known).sum())
    return dict(checked=checked, alarms=alarms, incidents=int(trace.new.sum()),
                alarm_share=alarms / checked if checked else None,
                mean_days=lengths.mean() if len(lengths) else 0,
                max_days=int(lengths.max()) if len(lengths) else 0,
                control_days=int(known.sum()), hits=int(trace.alarm[known].sum()),
                isolated=potential, isolated_share=potential / checked if checked else None)


def backtest(daily, grid=None, split="2026-01-01", min_attempts=1000):
    """Проверить все сочетания на полной истории и двух временных отрезках."""
    if grid is None:
        grid = GRID
    rows = []
    for metric, changes in grid.items():
        values, sign = observations(daily, metric, min_attempts)
        # История общая для всех настроек. По периодам разделяем только итоги.
        before = values.index < pd.Timestamp(split)
        periods = {"all": None, "train": before, "test": ~before}
        for weeks in (4, 6, 8, 12):
            center, mad = baseline(values, weeks)
            for coefficient, change in product((3, 4, 5), changes):
                trace = evaluate(values, center, mad, sign, change, coefficient,
                                 absolute=metric == "failed_payment_rate")
                for period, mask in periods.items():
                    row = dict(metric=metric, weeks=weeks, coefficient=coefficient,
                               change=change, period=period)
                    row.update(summarize(trace, metric, mask))
                    rows.append(row)
    return pd.DataFrame(rows)
