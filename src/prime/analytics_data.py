"""Дневные агрегаты учебной базы для отчёта и аналитических ноутбуков ПРАЙМ."""
import os
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager
from datetime import date
from hashlib import sha256

import pandas as pd

from . import checks, data
from .aggregate_cache import AggregateCache
from .config import get_engine, load_schema

FIRST_DAY = date(2025, 1, 6)
AFTER_LAST_DAY = date(2026, 8, 31)


@contextmanager
def _read_aggregates(
    cache: AggregateCache | None,
) -> Iterator[Callable[[str, str, dict], pd.DataFrame]]:
    """Открыть соединение только при первом запросе, которого нет в кэше."""
    with ExitStack() as stack:
        conn = None
        schema = load_schema()
        dsn = os.getenv("PRIME_DSN", "")
        # У разных баз бывает одинаковое имя схемы. Строку подключения в файлы не пишем.
        source = sha256(dsn.encode()).hexdigest()[:16] if dsn else ""

        def read(name: str, sql: str, params: dict) -> pd.DataFrame:
            def fetch() -> pd.DataFrame:
                nonlocal conn
                if conn is None:
                    engine = get_engine()
                    stack.callback(engine.dispose)
                    conn = stack.enter_context(engine.connect())
                    data.prepare_connection(conn, schema)
                return data.read_sql(conn, sql, params)

            cache_name = name if schema == "prime" else f"{name}-{schema}"
            if source:
                cache_name = f"{cache_name}-{source}"
            return fetch() if cache is None else cache.read(cache_name, params, fetch)

        yield read


def load_daily(
    start: date, end: date, *, subscriptions: bool = False, cache: AggregateCache | None = None,
):
    """Вернуть дневную витрину и разбивку завершений за интервал [start, end) UTC."""
    if not FIRST_DAY <= start < end <= AFTER_LAST_DAY:
        raise ValueError("Интервал должен лежать внутри истории ПРАЙМ")
    bounds = {"start": start, "end": end}
    with _read_aggregates(cache) as read:
        payments = data.fetch_daily_payments(read, bounds)

        ended_by_channel = pd.DataFrame(columns=["day", "channel", "ended_subs"])
        if subscriptions:
            movements = data.fetch_subscription_movements(read, bounds)
            ended_by_channel = data.fetch_subscription_endings_by_channel(read, bounds)

    calendar = pd.date_range(start, pd.Timestamp(end) - pd.Timedelta(days=1), name="day")
    payments["day"] = pd.to_datetime(payments["day"])
    daily = payments.set_index("day").reindex(calendar)
    daily["payment_quality"] = checks.payment_quality(daily)
    daily["payments_complete"] = daily["payment_quality"].eq("ok")
    columns = ["payments_count", "total_revenue", "failed_attempts", "completed_attempts", "new_paying_clients"]
    daily[columns] = daily[columns].where(daily["payments_complete"], axis=0)
    daily["revenue"] = daily["total_revenue"]
    daily["average_payment"] = daily["total_revenue"].div(daily["payments_count"].where(daily["payments_count"].gt(0)))

    if subscriptions:
        movements["day"] = pd.to_datetime(movements["day"])
        movements = movements.set_index("day").reindex(calendar)
        daily["new_subscriptions"] = movements["starts"]
        daily["ended_subs"] = movements["ended_subs"]
        daily["ended_subscriptions"] = daily["ended_subs"]
        # После пропуска неизвестен и остаток каждого следующего дня этого диапазона.
        change = movements["starts"] - movements["ended_subs"]
        daily["active_subs_eod"] = movements["active_at_start"] + change.cumsum(skipna=False)
        # Календарь и сверка двух независимых агрегаций завершений.
        ended_by_channel["day"] = pd.to_datetime(ended_by_channel["day"])
        channel_totals = ended_by_channel.groupby("day")["ended_subs"].sum().reindex(calendar, fill_value=0)
        _, daily["subscription_quality"] = checks.subscription_quality(movements, channel_totals)
    return daily, ended_by_channel


def load_churn_cohorts(
    periods: list[tuple[date, date]], *, cache: AggregateCache | None = None,
) -> dict[tuple[date, date], tuple[int, int]]:
    """Посчитать стартовую когорту и её завершения для каждого периода UTC."""
    if not periods:
        return {}
    if any(not FIRST_DAY <= start < end <= AFTER_LAST_DAY for start, end in periods):
        raise ValueError("Интервал должен лежать внутри истории ПРАЙМ")

    starts, ends = zip(*dict.fromkeys(periods))
    with _read_aggregates(cache) as read:
        rows = data.fetch_churn_cohorts(read, starts, ends)

    return {(start, end): (active, ended) for start, end, active, ended in rows.itertuples(index=False, name=None)}


def load_payment_channels(
    start: date, end: date, *, cache: AggregateCache | None = None,
) -> pd.DataFrame:
    """Вернуть дневную выручку и число успешных платежей по каналам UTC."""
    if not FIRST_DAY <= start < end <= AFTER_LAST_DAY:
        raise ValueError("Интервал должен лежать внутри истории ПРАЙМ")

    with _read_aggregates(cache) as read:
        channels = data.fetch_payment_channels(read, start, end)

    channels["day"] = pd.to_datetime(channels["day"])
    return channels
