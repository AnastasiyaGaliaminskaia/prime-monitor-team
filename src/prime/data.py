from datetime import date
import hashlib
import logging
import os
import uuid
from pathlib import Path

import pandas as pd
from sqlalchemy import text

from .config import get_engine
from .market_data import load_cbr_rate

logger = logging.getLogger(__name__)

# Версия кеша намеренно изменена: старые файлы содержат результаты
# с CLIENT_FILTER и не должны использоваться в глобальной аналитике.
CACHE_DIR = Path("data")
CACHE_VERSION = "global_v3"


def prepare_connection(conn, schema: str) -> None:
    """Задать UTC и схему только на время текущей транзакции."""
    conn.execute(text("SET LOCAL TIME ZONE 'UTC'"))
    conn.execute(text("SELECT set_config('search_path', quote_ident(:schema), true)"),
                 {"schema": schema})


def read_sql(conn, query: str, params: dict) -> pd.DataFrame:
    """Общий запрос с параметрами для выгрузок за день и за период."""
    try:
        return pd.read_sql(text(query), conn, params=params)
    except Exception:
        logger.exception("Ошибка SQL-загрузки агрегатов ПРАЙМ")
        raise


def _read_sql(query: str, report_date: str) -> pd.DataFrame:
    """Дневные выгрузки используют таблицы prime и собственный дневной кэш."""
    engine = get_engine()
    try:
        with engine.connect() as conn:
            prepare_connection(conn, "prime")
            return read_sql(conn, query, {"date": report_date})
    finally:
        engine.dispose()


# Отчёт запрашивает весь период за один раз. Функция read учитывает кэш
# агрегатов и позволяет выполнить несколько запросов в одном соединении.
def fetch_daily_payments(read, bounds: dict) -> pd.DataFrame:
    """Платежи, первые плательщики и признаки полноты каждого дня UTC."""
    return read("daily_payments_v2", """
        WITH calendar AS (
            SELECT CAST(g.day AS date) AS day
            FROM generate_series(
                CAST(:start AS timestamp), CAST(:end AS timestamp) - interval '1 day', interval '1 day'
            ) AS g(day)
        ),
        daily_payments AS (
            SELECT CAST(p.paid_at AS date) AS day,
                   count(DISTINCT extract(hour FROM p.paid_at)) AS payment_hours,
                   count(*) FILTER (WHERE p.status = 'success') AS payments_count,
                   coalesce(sum(p.amount) FILTER (WHERE p.status = 'success'), 0) AS total_revenue,
                   count(*) FILTER (WHERE p.status = 'failed') AS failed_attempts,
                   count(*) AS completed_attempts,
                   count(*) FILTER (
                       WHERE p.status = 'success' AND (p.amount IS NULL OR p.amount <= 0)
                   ) AS bad_amounts
            FROM payments p
            WHERE p.paid_at >= :start AND p.paid_at < :end
              AND p.status IN ('success', 'failed', 'refunded')
            GROUP BY 1
        ),
        first_payers AS (
            SELECT s.owner_client_id, min(p.paid_at) AS first_paid_at
            FROM payments p
            JOIN subscriptions s USING (subscription_id)
            WHERE p.status = 'success' AND p.paid_at < :end
              AND s.owner_client_id IS NOT NULL
            GROUP BY s.owner_client_id
            HAVING min(p.paid_at) >= :start
        ),
        new_payers AS (
            SELECT CAST(first_paid_at AS date) AS day, count(*) AS new_paying_clients
            FROM first_payers
            GROUP BY 1
        ),
        coverage AS (
            SELECT CAST(paid_at AS date) AS day, count(*) AS payment_rows
            FROM payments
            WHERE paid_at >= :start AND paid_at < :end
            GROUP BY 1
        ),
        sessions AS (
            SELECT DISTINCT CAST(started_at AS date) AS day
            FROM service_usage
            WHERE started_at >= :start AND started_at < :end
        )
        SELECT calendar.day, coalesce(coverage.payment_rows, 0) AS payment_rows,
               coalesce(daily_payments.payment_hours, 0) AS payment_hours,
               daily_payments.payments_count, daily_payments.total_revenue,
               daily_payments.failed_attempts, daily_payments.completed_attempts,
               coalesce(new_payers.new_paying_clients, 0) AS new_paying_clients,
               daily_payments.bad_amounts,
               sessions.day IS NOT NULL AS has_sessions
        FROM calendar
        LEFT JOIN coverage USING (day)
        LEFT JOIN daily_payments USING (day)
        LEFT JOIN sessions USING (day)
        LEFT JOIN new_payers USING (day)
    """, bounds)


def fetch_subscription_movements(read, bounds: dict) -> pd.DataFrame:
    """Остаток на начало периода, открытия и завершения подписок по дням."""
    return read("subscription_movements", """
        WITH relevant_subscriptions AS (
            SELECT started_at, ended_at
            FROM subscriptions
            WHERE started_at < :end
              AND (ended_at IS NULL OR ended_at >= :start)
        ),
        baseline AS (
            SELECT count(*) AS active_at_start
            FROM relevant_subscriptions
            WHERE started_at < :start
              AND (ended_at IS NULL OR ended_at > :start)
        ),
        starts AS (
            SELECT CAST(started_at AS date) AS day, count(*) AS starts
            FROM relevant_subscriptions WHERE started_at >= :start AND started_at < :end GROUP BY 1
        ),
        endings AS (
            SELECT CAST(ended_at AS date) AS day, count(*) AS endings
            FROM relevant_subscriptions WHERE ended_at >= :start AND ended_at < :end GROUP BY 1
        ),
        source_end_days AS (
            SELECT DISTINCT CAST(ended_at AS date) AS day
            FROM subscriptions WHERE ended_at >= :start AND ended_at < :end
        )
        SELECT CAST(g.day AS date) AS day, baseline.active_at_start,
               source_end_days.day IS NOT NULL AS source_has_endings,
               coalesce(starts.starts, 0) AS starts, coalesce(endings.endings, 0) AS ended_subs
        FROM generate_series(
             CAST(:start AS timestamp), CAST(:end AS timestamp) - interval '1 day', interval '1 day'
        ) AS g(day)
        CROSS JOIN baseline
        LEFT JOIN starts ON starts.day = CAST(g.day AS date)
        LEFT JOIN endings ON endings.day = CAST(g.day AS date)
        LEFT JOIN source_end_days ON source_end_days.day = CAST(g.day AS date)
        ORDER BY g.day
    """, bounds)


def fetch_subscription_endings_by_channel(read, bounds: dict) -> pd.DataFrame:
    """Завершения по дням с учётом подписок без известного канала."""
    return read("subscription_endings_by_channel", """
        SELECT CAST(s.ended_at AS date) AS day,
               coalesce(nullif(trim(c.acquisition_channel), ''), 'без канала') AS channel,
               count(*) AS ended_subs
        FROM subscriptions s
        LEFT JOIN clients c ON c.client_id = s.owner_client_id
        WHERE s.started_at < :end
          AND s.ended_at >= :start AND s.ended_at < :end
        GROUP BY 1, 2 ORDER BY 1, 3 DESC, 2
    """, bounds)


def fetch_churn_cohorts(read, starts, ends) -> pd.DataFrame:
    """Активные на начало каждого периода и завершившиеся из их числа."""
    return read("churn_cohorts", """
        WITH periods AS (
            SELECT * FROM unnest(CAST(:starts AS date[]), CAST(:ends AS date[]))
            AS bounds(start_day, end_day)
        ),
        relevant_subscriptions AS (
            SELECT s.started_at, s.ended_at
            FROM subscriptions s
            WHERE s.started_at < :latest_start
              AND (s.ended_at IS NULL OR s.ended_at >= :earliest_start)
        )
        SELECT p.start_day, p.end_day, count(s.started_at) AS active,
               count(*) FILTER (WHERE s.ended_at < p.end_day) AS ended
        FROM periods p
        LEFT JOIN relevant_subscriptions s ON s.started_at < p.start_day
            AND (s.ended_at IS NULL OR s.ended_at > p.start_day)
        GROUP BY p.start_day, p.end_day
    """, {
        "starts": list(starts),
        "ends": list(ends),
        "latest_start": max(starts),
        "earliest_start": min(starts),
    })


def fetch_payment_channels(read, start: date, end: date) -> pd.DataFrame:
    """Число успешных платежей и выручка по дням и каналам."""
    return read("payments_by_channel", """
        SELECT CAST(p.paid_at AS date) AS day,
               coalesce(nullif(trim(c.acquisition_channel), ''), 'без канала') AS channel,
               count(*) AS payments_count, sum(p.amount) AS total_revenue
        FROM payments p
        LEFT JOIN subscriptions s USING (subscription_id)
        LEFT JOIN clients c ON c.client_id = s.owner_client_id
        WHERE p.paid_at >= :start AND p.paid_at < :end AND p.status = 'success'
        GROUP BY 1, 2
    """, {"start": start, "end": end})


def fetch_daily_revenue(report_date: str) -> pd.DataFrame:
    """Глобальная дневная выручка и количество успешных платежей."""
    query = """
        SELECT
            CAST(p.paid_at AS DATE) AS payment_date,
            COUNT(p.payment_id) AS payments_count,
            SUM(p.amount) AS total_revenue
        FROM prime.payments AS p
        JOIN prime.subscriptions AS s
            ON s.subscription_id = p.subscription_id
        WHERE p.status = 'success'
          AND p.paid_at >= CAST(:date AS DATE)
          AND p.paid_at < CAST(:date AS DATE) + INTERVAL '1 day'
        GROUP BY CAST(p.paid_at AS DATE)
    """
    logger.info("Загрузка глобальной выручки за %s", report_date)
    return _read_sql(query, report_date)


def fetch_daily_new_clients(report_date: str) -> pd.DataFrame:
    """Глобальное количество новых клиентов за день."""
    query = """
        SELECT
            CAST(registered_at AS DATE) AS registration_date,
            COUNT(client_id) AS new_clients_count
        FROM prime.clients
        WHERE registered_at >= CAST(:date AS DATE)
          AND registered_at < CAST(:date AS DATE) + INTERVAL '1 day'
        GROUP BY CAST(registered_at AS DATE)
    """
    logger.info("Загрузка глобальных новых клиентов за %s", report_date)
    return _read_sql(query, report_date)


def fetch_new_clients(report_date: str) -> pd.DataFrame:
    """
    Совместимость со старым именем функции.
    Возвращает колонку new_clients, как в прежней реализации.
    """
    df = fetch_daily_new_clients(report_date)
    return df.rename(columns={"new_clients_count": "new_clients"})


def fetch_daily_sessions(report_date: str) -> pd.DataFrame:
    """Глобальное количество сессий за день."""
    query = """
        SELECT
            CAST(started_at AS DATE) AS session_date,
            COUNT(*) AS sessions_count
        FROM prime.service_usage
        WHERE started_at >= CAST(:date AS DATE)
          AND started_at < CAST(:date AS DATE) + INTERVAL '1 day'
        GROUP BY CAST(started_at AS DATE)
    """
    logger.info("Загрузка глобальных сессий за %s", report_date)
    return _read_sql(query, report_date)


def fetch_active_subscriptions(report_date: str) -> pd.DataFrame:
    """Глобальное количество подписок, активных хотя бы часть дня."""

    query = """
        SELECT
            CAST(:date AS DATE) AS report_date,
            COUNT(subscription_id) AS active_subs
        FROM prime.subscriptions
        WHERE started_at < CAST(:date AS DATE) + INTERVAL '1 day'
          AND (
                ended_at IS NULL
                OR ended_at > CAST(:date AS DATE)
          )
    """

    logger.info(
        "Загрузка глобальных активных подписок за %s",
        report_date
    )

    return _read_sql(query, report_date)


def fetch_churn(report_date: str) -> pd.DataFrame:
    """Глобальное количество отмен за день; сохраняет прежнюю форму результата."""
    query = """
        SELECT
            CAST(ended_at AS DATE) AS churn_date,
            COUNT(DISTINCT subscription_id) AS churned_subs
        FROM prime.subscriptions
        WHERE ended_at >= CAST(:date AS DATE)
          AND ended_at < CAST(:date AS DATE) + INTERVAL '1 day'
        GROUP BY CAST(ended_at AS DATE)
    """
    logger.info("Загрузка глобального оттока за %s", report_date)
    return _read_sql(query, report_date)


def fetch_churn_by_channel(report_date: str) -> pd.DataFrame:
    """
    Глобальный отток по каналам привлечения.
    NULL-каналы сохраняются как отдельная категория.
    """
    query = """
        SELECT
            CAST(s.ended_at AS DATE) AS churn_date,
            COALESCE(NULLIF(TRIM(c.acquisition_channel), ''), 'без канала')
                AS acquisition_channel,
            COUNT(DISTINCT s.subscription_id) AS churned_subs
        FROM prime.subscriptions AS s
        LEFT JOIN prime.clients AS c
            ON c.client_id = s.owner_client_id
        WHERE s.ended_at >= CAST(:date AS DATE)
          AND s.ended_at < CAST(:date AS DATE) + INTERVAL '1 day'
        GROUP BY
            CAST(s.ended_at AS DATE),
            COALESCE(NULLIF(TRIM(c.acquisition_channel), ''), 'без канала')
        ORDER BY churned_subs DESC
    """
    logger.info("Загрузка глобального оттока по каналам за %s", report_date)
    return _read_sql(query, report_date)


def fetch_daily_payments_by_method(report_date: str) -> pd.DataFrame:
    """Глобальные успешные платежи в разрезе метода оплаты."""
    query = """
        SELECT
            p.payment_method,
            COUNT(p.payment_id) AS payments_count,
            SUM(p.amount) AS total_amount
        FROM prime.payments AS p
        JOIN prime.subscriptions AS s
            ON s.subscription_id = p.subscription_id
        WHERE p.status = 'success'
          AND p.paid_at >= CAST(:date AS DATE)
          AND p.paid_at < CAST(:date AS DATE) + INTERVAL '1 day'
        GROUP BY p.payment_method
        ORDER BY total_amount DESC
    """
    logger.info("Загрузка глобальных платежей по методам за %s", report_date)
    return _read_sql(query, report_date)


def fetch_cbr_currency_rate(report_date: str) -> pd.DataFrame:
    """Исторический USD/RUB через официальный API Банка России."""
    columns = ["date", "currency", "rate", "effective_date"]
    rate = load_cbr_rate(date.fromisoformat(report_date))
    if rate is None:
        return pd.DataFrame(columns=columns)
    return pd.DataFrame([{
        "date": report_date,
        "currency": "USD",
        "rate": rate.rubles_per_usd,
        "effective_date": rate.effective_date.isoformat(),
    }], columns=columns)


def _get_cached_or_fetch(report_date: str, metric_name: str, fetch_func, *, cache_empty=True, **kwargs) -> pd.DataFrame:
    """
    Читает или создаёт дневной Parquet-кеш.

    В имени файла есть версия global_v2, поэтому старые кеши,
    созданные с CLIENT_FILTER, не будут случайно использованы.
    Запись сначала идёт во временный файл, затем атомарно переименовывается.
    """
    CACHE_DIR.mkdir(parents=True, exist_ok=True)

    # Один и тот же metric/date в разных БД не должен читать общий кеш.
    # Пароль в идентификатор не попадает.
    engine = get_engine()
    try:
        database_identity = engine.url.render_as_string(hide_password=True)
    finally:
        engine.dispose()
    cache_namespace = hashlib.sha256(
        f"{database_identity}|prime".encode("utf-8")
    ).hexdigest()[:12]

    file_path = CACHE_DIR / (
        f"{CACHE_VERSION}_{cache_namespace}_{metric_name}_{report_date}.parquet"
    )

    if file_path.exists():
        logger.info("[CACHE] Чтение %s", file_path)
        return pd.read_parquet(file_path)

    logger.info("[DB] Загрузка %s за %s", metric_name, report_date)
    df = fetch_func(report_date, **kwargs)
    if df.empty and not cache_empty:
        return df
    
    # 3. Сохраняем в кэш
    temp_path = CACHE_DIR / (
        f".{CACHE_VERSION}_{metric_name}_{report_date}_"
        f"{uuid.uuid4().hex}.tmp.parquet"
    )

    try:
        df.to_parquet(temp_path, index=False)
        os.replace(temp_path, file_path)
    finally:
        if temp_path.exists():
            temp_path.unlink()

    logger.info("[CACHE] Сохранено %s", file_path)

    return df

# Публичные функции кеширования — сохраняют привычные имена,
# чтобы не пришлось менять импорты в остальных модулях проекта.

def get_daily_revenue_cached(report_date: str) -> pd.DataFrame:
    return _get_cached_or_fetch(report_date, "revenue", fetch_daily_revenue)


def get_active_subscriptions_cached(report_date: str) -> pd.DataFrame:
    return _get_cached_or_fetch(
        report_date, "active_subs", fetch_active_subscriptions
    )


def get_churn_cached(report_date: str) -> pd.DataFrame:
    return _get_cached_or_fetch(report_date, "churn", fetch_churn)


def get_churn_by_channel_cached(report_date: str) -> pd.DataFrame:
    return _get_cached_or_fetch(
        report_date, "churn_by_channel", fetch_churn_by_channel
    )


def get_new_clients_cached(report_date: str) -> pd.DataFrame:
    return _get_cached_or_fetch(report_date, "new_clients", fetch_new_clients)


def get_sessions_cached(report_date: str) -> pd.DataFrame:
    return _get_cached_or_fetch(
        report_date, "sessions", fetch_daily_sessions
    )


def get_daily_payments_by_method_cached(report_date: str) -> pd.DataFrame:
    return _get_cached_or_fetch(
        report_date, "payments_by_method", fetch_daily_payments_by_method
    )


def get_cbr_rate_cached(report_date: str) -> pd.DataFrame:
    return _get_cached_or_fetch(report_date, "cbr_official_rate", fetch_cbr_currency_rate, cache_empty=False)
