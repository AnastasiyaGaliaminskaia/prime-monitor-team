"""Команды интеграции отчётов с Telegram и диагностика."""
import argparse
import json
import logging
from datetime import date, datetime
from pathlib import Path

from .aggregate_cache import AggregateCache
from .analytics_data import AFTER_LAST_DAY
from .bot import MOSCOW, TelegramError, configured_bot, publish, subscribed_chats
from .config import get_engine, load_replay_start
from .market_data import load_cbr_rate, load_imoex
from .messages import summary_text
from .presentation import load_report
from .replay import mark_delivered, pending_deliveries, run_backfill, run_next_day, save_day, saved_reports
from .report import build_day
from .store import DAY, env

LOGGER = logging.getLogger(__name__)


def configure_logging():
    path = Path(env().get("PRIME_LOG_FILE", "logs/monitor.log"))
    path.parent.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s",
                        handlers=[logging.FileHandler(path, encoding="utf-8"), logging.StreamHandler()])


def replay(bot=None, scheduled_day=None):
    """Запустить replay команды и доставить всё, что осталось в очереди."""
    result = run_next_day(load_replay_start(), cache=AggregateCache(),
                          run_day=scheduled_day, enqueue_delivery=bot is not None)
    if result is None:
        LOGGER.info("Нет нового отчёта: день уже обработан или история закончилась")
    else:
        LOGGER.info("Отчёт %s сохранён", result[0])
    if bot is not None:
        _deliver_pending(bot)
    return load_report(result[0], "database") if result else None


def _deliver_pending(bot):
    failed = []
    for selected in pending_deliveries():
        try:
            publish(bot, load_report(selected, "database"))
        except TelegramError:
            failed.append(selected)
            LOGGER.warning("Отчёт %s остался в очереди Telegram", selected)
        else:
            mark_delivered(selected)
    if failed:
        # Ненулевой код запуска активирует сообщение оператору через OnFailure.
        raise TelegramError(f"Не завершена доставка отчётов: {', '.join(failed)}")


def connection_issue(error):
    # Соединение может содержать секрет в исключении, выводим только тип проблемы.
    while error:
        detail = str(error).lower()
        if any(marker in detail for marker in ("10013", "отказано в доступе", "permission denied", "forbidden by its access permissions")):
            return "доступ к сетевому сокету запрещён"
        if any(marker in detail for marker in ("getaddrinfo", "name resolution", "11001", "11004")):
            return "не удалось определить сетевой адрес (DNS)"
        if "password authentication failed" in detail or getattr(error, "status", None) == 401:
            return "ошибка авторизации"
        if "timeout" in detail or "timed out" in detail:
            return "истекло время ожидания"
        error = getattr(error, "orig", None) or error.__cause__ or error.__context__
    return "подключение недоступно"


def check_connections(day):
    """Проверить источники и токен без отправки сообщений."""
    days = [row['day'] for row in saved_reports()]
    if days:
        print(f"SQLite: {len(days)} дней, {min(days)} – {max(days)}")
    else:
        print("SQLite: витрина пока пуста")

    checks = []
    if env().get("PRIME_DSN"):
        try:
            engine = get_engine()
            try:
                with engine.connect() as conn:
                    conn.exec_driver_sql("SELECT 1")
            finally:
                engine.dispose()
        except Exception as error:
            print(f"PostgreSQL: {connection_issue(error)}")
            checks.append(False)
        else:
            print("PostgreSQL: подключение работает")
            checks.append(True)
    else:
        print("PostgreSQL: PRIME_DSN не задан")

    cbr_ok = load_cbr_rate(day) is not None
    print(f"Банк России за {day}: " + ("курс получен" if cbr_ok else "курс не получен после двух попыток"))
    checks.append(cbr_ok)
    moex_ok = load_imoex(day + DAY) is not None
    print(f"Мосбиржа на {day}: " + ("индекс получен" if moex_ok else "индекс недоступен"))

    if env().get("TELEGRAM_BOT_TOKEN"):
        try:
            configured_bot().call("getMe")
        except Exception as error:
            print(f"Telegram: {connection_issue(error)}")
            checks.append(False)
        else:
            print("Telegram: токен принят, Bot API доступен")
            checks.append(True)
    else:
        print("Telegram: TELEGRAM_BOT_TOKEN не задан")

    return all(checks)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    report = commands.add_parser("report", help="Рассчитать и сохранить отчёт")
    report.add_argument("--date", type=date.fromisoformat, required=True)
    report.add_argument("--json", action="store_true", help="Показать JSON для дашборда")
    report.add_argument("--send", action="store_true", help="Отправить подписанным чатам")
    step = commands.add_parser("replay", help="Обработать следующую историческую дату")
    step.add_argument("--send", action="store_true", help="Отправить подписанным чатам")
    step.add_argument("--scheduled", action="store_true", help="Не продвигать replay дважды за сутки МСК")
    sync = commands.add_parser("sync", aliases=["backfill"], help="Сохранить отчёты за дни данных включительно")
    sync.add_argument("--start", type=date.fromisoformat, required=True)
    sync.add_argument("--end", type=date.fromisoformat, required=True)
    doctor = commands.add_parser("doctor", help="Проверить источники и Telegram")
    doctor.add_argument("--day", type=date.fromisoformat, default=AFTER_LAST_DAY - DAY)
    commands.add_parser("notify-failure", help="Сообщить оператору о сбое автоматического отчёта")
    args = parser.parse_args()
    configure_logging()
    try:
        if args.command == "notify-failure":
            bot = configured_bot()
            chat = env().get("PRIME_ADMIN_CHAT_ID", "").strip()
            if not bot or not chat:
                raise ValueError("Для оповещения нужны TELEGRAM_BOT_TOKEN и PRIME_ADMIN_CHAT_ID")
            bot.message(int(chat), "ПРАЙМ: автоматический отчёт завершился ошибкой. Проверьте logs/monitor.log.")
            return 0
        if args.command == "doctor":
            return 0 if check_connections(args.day) else 1
        if args.command in {"sync", "backfill"}:
            count = run_backfill(args.start + DAY, args.end + DAY, cache=AggregateCache())
            LOGGER.info("Сохранено отчётов: %d", count)
            return 0
        bot = configured_bot() if args.send else None
        if args.send and not bot:
            parser.error("--send требует токен Telegram")
        if args.send and args.command == "report" and not subscribed_chats(bot):
            parser.error("--send требует хотя бы один чат с /subscribe")
        if args.command == "replay":
            scheduled = datetime.now(MOSCOW).date().isoformat() if args.scheduled else None
            result = replay(bot, scheduled)
            if result:
                print(summary_text(result))
            return 0
        if env().get("PRIME_SOURCE") == "demo":
            if args.send:
                parser.error("Рассылка демоданных отключена")
            result = load_report(args.date, "demo")
            text = summary_text(result)
        else:
            text = save_day(build_day(args.date, cache=AggregateCache()))
            result = load_report(args.date, "database")
        if bot:
            publish(bot, result)
        print(json.dumps(result, ensure_ascii=False, allow_nan=False) if args.json else text)
        return 0
    except ValueError as error:
        LOGGER.error("%s", error)
        return 1
    except Exception as error:
        LOGGER.error("Ошибка %s (%s). Состояние отправки проверьте в журнале.",
                     args.command, type(error).__name__)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
