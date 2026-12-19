"""Хранение результатов и последовательный повтор исторических дней."""

import json
import sqlite3
from contextlib import closing
from dataclasses import asdict, is_dataclass
from math import isfinite
from datetime import date, timedelta
from pathlib import Path

from .aggregate_cache import AggregateCache
from .analytics_data import AFTER_LAST_DAY
from .report import format_report, iter_reports, validate_report_range

DEFAULT_STORE = Path("out/prime_global.sqlite3")


def _open_store(path: Path) -> sqlite3.Connection:
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=10)
    try:
        conn.executescript("""
            CREATE TABLE IF NOT EXISTS reports (
                report_date TEXT PRIMARY KEY,
                report TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS report_payloads (
                report_date TEXT PRIMARY KEY,
                payload TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS scheduled_runs (
                run_day TEXT PRIMARY KEY,
                report_date TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS telegram_outbox (
                report_date TEXT PRIMARY KEY
            );
            CREATE TABLE IF NOT EXISTS manual_replay (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                last_date TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS replay_state (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                last_date TEXT NOT NULL,
                incidents TEXT NOT NULL
            );
        """)
    except Exception:
        conn.close()
        raise
    return conn


def _jsonable(value):
    if is_dataclass(value):
        return _jsonable(asdict(value))
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, dict):
        return {_jsonable(key): _jsonable(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_jsonable(item) for item in value]
    if isinstance(value, float) and not isfinite(value):
        return None
    return value


def _save_report(conn: sqlite3.Connection, report_date: date, report: str, row: dict) -> None:
    conn.execute("""
        INSERT INTO reports (report_date, report) VALUES (?, ?)
        ON CONFLICT (report_date) DO UPDATE SET report = excluded.report
    """, (report_date.isoformat(), report))

    conn.execute(
        """INSERT INTO report_payloads VALUES (?, ?)
           ON CONFLICT(report_date) DO UPDATE SET payload=excluded.payload""",
        (report_date.isoformat(), json.dumps(_jsonable(row), ensure_ascii=False, allow_nan=False)),
    )


def save_day(row: dict, path: Path = DEFAULT_STORE) -> str:
    """Сохранить отчёт без продвижения replay."""
    text = format_report(row)
    with closing(_open_store(path)) as conn, conn:
        _save_report(conn, row["report_date"], text, row)
        # Ручной отчёт мог изменить историю уже пройденных дней. Как после
        # частичного backfill, следующий replay восстановит инциденты заново.
        conn.execute(
            "UPDATE replay_state SET incidents = 'null' WHERE id = 1 AND last_date >= ?",
            (row["report_date"].isoformat(),),
        )
    return text


def saved_reports(path: Path = DEFAULT_STORE) -> list[dict]:
    """Прочитать только уже построенные отчёты."""
    if not path.is_file():
        return []
    with closing(sqlite3.connect(path, timeout=10)) as conn:
        if not conn.execute("SELECT 1 FROM sqlite_master WHERE name='report_payloads'").fetchone():
            return []
        rows = conn.execute("SELECT payload FROM report_payloads ORDER BY report_date")
        return [json.loads(payload) for (payload,) in rows]


def pending_deliveries(path: Path = DEFAULT_STORE) -> list[str]:
    with closing(_open_store(path)) as conn:
        return [day for (day,) in conn.execute("SELECT report_date FROM telegram_outbox ORDER BY report_date")]


def mark_delivered(report_date: str, path: Path = DEFAULT_STORE) -> None:
    with closing(_open_store(path)) as conn, conn:
        conn.execute("DELETE FROM telegram_outbox WHERE report_date=?", (report_date,))


def _already_scheduled(conn: sqlite3.Connection, run_day: str | None) -> bool:
    return run_day is not None and conn.execute(
        "SELECT 1 FROM scheduled_runs WHERE run_day=?", (run_day,)
    ).fetchone() is not None


def _state(conn: sqlite3.Connection) -> tuple[str, str] | None:
    return conn.execute("SELECT last_date, incidents FROM replay_state WHERE id = 1").fetchone()


def _manual_position(conn: sqlite3.Connection) -> str | None:
    # Не берём последнюю дату из reports: там могут быть отчёты backfill за будущие дни.
    return conn.execute("""
        SELECT MAX(last_date) FROM (
            SELECT last_date FROM replay_state
            UNION ALL SELECT last_date FROM manual_replay
        )
    """).fetchone()[0]


def run_manual_day(
    start: date, path: Path = DEFAULT_STORE, *, cache: AggregateCache | None = None,
) -> tuple[date, str] | None:
    """Продолжить ручной просмотр, сохранив позицию и очередь рассылки."""
    with closing(_open_store(path)) as conn:
        last = _manual_position(conn)
        day = date.fromisoformat(last) + timedelta(days=1) if last else start
        if last and day > AFTER_LAST_DAY:
            return None
        # Восстанавливаем инциденты из истории независимо от рассылки.
        row, _ = next(iter_reports(day, day, cache=cache))
        report = format_report(row)
        with conn:
            conn.execute("BEGIN IMMEDIATE")
            if _manual_position(conn) != last:
                raise RuntimeError("Другой запуск уже обработал эту дату")
            _save_report(conn, day, report, row)
            conn.execute("INSERT OR REPLACE INTO manual_replay VALUES (1, ?)", (day.isoformat(),))
    return day, report


def run_next_day(
    start: date, path: Path = DEFAULT_STORE, *, cache: AggregateCache | None = None,
    run_day: str | None = None, enqueue_delivery: bool = False,
) -> tuple[date, str] | None:
    """Рассчитать один день и одной транзакцией записать отчёт, дату и инциденты."""
    with closing(_open_store(path)) as conn:
        if _already_scheduled(conn, run_day):
            return None
        state = _state(conn)
        day = date.fromisoformat(state[0]) + timedelta(days=1) if state else start
        if state is None:
            validate_report_range(day, day)
        if day > AFTER_LAST_DAY:
            return None
        saved_incidents = json.loads(state[1]) if state else None
        incidents = set(saved_incidents) if saved_incidents is not None else None
        if cache is not None and (cache.refresh or (state and incidents is None)):
            # После исправления более ранних данных заново проверяем историю и пороги.
            cache = AggregateCache(cache.directory, refresh=True, deferred=True)
        row, open_incidents = next(iter_reports(day, day, open_incidents=incidents, cache=cache))
        report = format_report(row)
        with conn:
            conn.execute("BEGIN IMMEDIATE")
            if _already_scheduled(conn, run_day):
                return None
            if _state(conn) != state:
                raise RuntimeError("Другой запуск уже обработал эту дату")
            _save_report(conn, day, report, row)
            if run_day:
                conn.execute("INSERT INTO scheduled_runs VALUES (?, ?)", (run_day, day.isoformat()))
            if enqueue_delivery:
                conn.execute("INSERT OR IGNORE INTO telegram_outbox VALUES (?)", (day.isoformat(),))
            conn.execute("""
                INSERT INTO replay_state (id, last_date, incidents) VALUES (1, ?, ?)
                ON CONFLICT (id) DO UPDATE SET last_date = excluded.last_date,
                                               incidents = excluded.incidents
            """, (day.isoformat(), json.dumps(sorted(open_incidents))))
            if cache is not None:
                cache.publish()
    return day, report


def run_backfill(
    start: date, end: date, path: Path = DEFAULT_STORE, *, cache: AggregateCache | None = None,
) -> int:
    """Пересчитать диапазон дат отчёта включительно, не продвигая replay."""
    validate_report_range(start, end)
    if cache is not None:
        cache = AggregateCache(cache.directory, refresh=True, deferred=True)
    # Не держим SQLite заблокированной во время запросов к источникам.
    rows = list(iter_reports(start, end, cache=cache))
    with closing(_open_store(path)) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        state = _state(conn)
        current = None
        for row, incidents in rows:
            _save_report(conn, row["report_date"], format_report(row), row)
            if state and row["report_date"].isoformat() == state[0]:
                current = sorted(incidents)
        if state and start.isoformat() <= state[0]:
            # Если пересчёт закончился раньше позиции replay, JSON null означает,
            # что при следующем запуске нужно восстановить инциденты из истории.
            conn.execute("UPDATE replay_state SET incidents=? WHERE id=1", (json.dumps(current),))
        if cache is not None:
            cache.publish()
    return len(rows)
