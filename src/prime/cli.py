"""Команды отчёта и повторного прогона ПРАЙМ."""

import argparse
import logging
import sys
from datetime import date
from pathlib import Path

from .aggregate_cache import AggregateCache, CacheRefreshError
from .config import load_replay_start
from .replay import DEFAULT_STORE, run_backfill, run_manual_day, save_day
from .report import ReportDateError, build_day
from .store import env

log = logging.getLogger("prime")


def main() -> int:
    parser = argparse.ArgumentParser(prog="prime")
    commands = parser.add_subparsers(dest="command", required=True)
    report = commands.add_parser("report", help="отчёт ПРАЙМ за дату")
    report.add_argument("--date", type=date.fromisoformat, required=True, help="ГГГГ-ММ-ДД")
    commands.add_parser("replay", help="обработать следующую дату отчёта")
    backfill = commands.add_parser("backfill", help="пересчитать диапазон дат отчёта включительно")
    backfill.add_argument("--start", type=date.fromisoformat, required=True, help="ГГГГ-ММ-ДД")
    backfill.add_argument("--end", type=date.fromisoformat, required=True, help="ГГГГ-ММ-ДД")
    args = parser.parse_args()
    if env().get("PRIME_SOURCE") == "demo":
        parser.error("Для демоданных используйте prime.monitor report или prime.preview.")

    try:
        path = Path("logs/prime.log")
        path.parent.mkdir(exist_ok=True)
        logging.basicConfig(
            filename=path,
            encoding="utf-8",
            level=logging.INFO,
            format="%(asctime)s %(levelname)s %(name)s %(message)s",
        )
        log.info("Запуск: %s", args)
        cache = AggregateCache()
        if args.command == "report":
            print(save_day(build_day(args.date, cache=cache)))
        elif args.command == "replay":
            result = run_manual_day(load_replay_start(), cache=cache)
            if result:
                day, report_text = result
                log.info("Replay: отчёт сохранён за %s", day)
                print(report_text)
            else:
                print("История ПРАЙМ обработана до конца.")
        else:
            saved = run_backfill(args.start, args.end, cache=cache)
            log.info("Backfill: сохранено отчётов: %d", saved)
            print(f"Пересчитано отчётов: {saved}. Результаты сохранены в {DEFAULT_STORE}.")
    except (ReportDateError, CacheRefreshError) as error:
        log.error("%s", error)
        print(error, file=sys.stderr)
        return 1
    except Exception as error:
        log.error("Команда %s завершилась с ошибкой (%s)", args.command, type(error).__name__)
        print(f"Не удалось выполнить команду ({type(error).__name__}).", file=sys.stderr)
        return 1

    return 0


if __name__ == "__main__":
    sys.exit(main())
