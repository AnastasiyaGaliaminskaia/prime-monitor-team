"""Подключение к учебной базе ПРАЙМ.

Строка подключения живёт в файле .env, а не в коде. Причина простая:
ноутбук вы покажете преподавателю, выложите на GitHub, отправите
однокурснику — и пароль поедет вместе с ним. Файл .env закрыт
в .gitignore и не уедет никуда.
"""

import os
import re
from datetime import date
from math import isfinite

from dotenv import find_dotenv, load_dotenv
from sqlalchemy import Engine, create_engine


def load_schema() -> str:
    load_dotenv(find_dotenv(usecwd=True))
    schema = os.getenv("PRIME_SCHEMA", "prime")
    if not re.fullmatch(r"[a-zA-Z_][a-zA-Z_0-9]{0,62}", schema):
        raise ValueError("PRIME_SCHEMA должна быть именем схемы PostgreSQL.")
    return schema


def load_alert_thresholds(defaults: dict[str, float]) -> dict[str, float]:
    load_dotenv(find_dotenv(usecwd=True))
    thresholds = {}
    for metric, default in defaults.items():
        name = f"PRIME_ALERT_{metric.upper()}_PCT"
        value = float(os.getenv(name, str(default * 100)))
        if not isfinite(value) or value <= 0:
            raise ValueError(f"{name} должен быть положительным числом.")
        thresholds[metric] = value / 100
    return thresholds


def get_engine() -> Engine:
    """Вернуть движок SQLAlchemy к базе ПРАЙМ.

    Файл .env ищется вверх по дереву от текущей папки, поэтому функция
    работает и из корня проекта, и из notebooks/.
    """
    load_dotenv(find_dotenv(usecwd=True))

    dsn = os.environ.get("PRIME_DSN")
    if not dsn:
        raise RuntimeError(
            "Не найдена переменная PRIME_DSN. "
            "Скопируйте .env.example в .env и впишите строку, "
            "которую выдал бот курса по команде /db."
        )

    return create_engine(dsn, connect_args={'connect_timeout': 8})


def load_replay_start() -> date:
    """Прочитать первую дату отчёта для replay."""
    load_dotenv(find_dotenv(usecwd=True))
    return date.fromisoformat(os.getenv("PRIME_REPLAY_START", "2026-08-20"))
