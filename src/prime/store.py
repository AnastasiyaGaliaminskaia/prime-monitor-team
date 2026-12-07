"""Локальная конфигурация и состояние Telegram."""
import os
import sqlite3
from contextlib import contextmanager
from datetime import timedelta
from pathlib import Path

from dotenv import find_dotenv, load_dotenv

ASSETS = Path(__file__).with_name("preview_assets")
DAY = timedelta(days=1)


def env():
    load_dotenv(find_dotenv(usecwd=True))
    return os.environ


@contextmanager
def database():
    path = Path(env().get("PRIME_MONITOR_DB", "data/monitor.sqlite3"))
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=45)
    try:
        with conn:
            yield conn
    finally:
        conn.close()
