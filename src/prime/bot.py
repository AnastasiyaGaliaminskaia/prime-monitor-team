"""Telegram-бот для отчётов ПРАЙМ."""
import argparse
import json
import logging
import time
from datetime import date, datetime, timedelta, timezone
from html import escape
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from .messages import alert_text, factor_text, quality_text, summary_text
from .presentation import label, load_data_day
from .store import DAY, database, env

LOGGER = logging.getLogger(__name__)
MOSCOW = timezone(timedelta(hours=3))
COMMANDS = {
    "start": "Последняя полная сводка",
    "report": "Сводка за день или дату",
    "week": "Сводка за 7 дней",
    "quality": "Проверки данных",
    "factors": "Факторы выручки",
    "alerts": "Последние аномалии",
    "subscribe": "Включить рассылку",
    "unsubscribe": "Выключить рассылку",
    "help": "Как пользоваться ботом",
}


class TelegramError(RuntimeError):
    def __init__(self, message, status=None):
        super().__init__(message)
        self.status = status


class NoSubscribersError(TelegramError):
    def __init__(self):
        super().__init__("Нет подписанных чатов Telegram. Выполните /subscribe и повторите запуск.")


class Telegram:
    def __init__(self, token):
        bot_id, separator, secret = token.partition(":")
        if not separator or not bot_id.isascii() or not bot_id.isdigit() or not secret or any(char not in
                "0123456789abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ_:-" for char in token):
            raise ValueError("Укажите токен BotFather в TELEGRAM_BOT_TOKEN.")
        self.token = token
        self.bot_id = bot_id

    def call(self, method, **payload):
        request = Request(
            f"https://api.telegram.org/bot{self.token}/{method}",
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers={"Content-Type": "application/json"},
        )
        try:
            with urlopen(request, timeout=payload.get("timeout", 0) + 15) as response:
                result = json.load(response)
        except HTTPError as error:
            with error:
                try:
                    detail = json.load(error).get("description", "")
                except (OSError, ValueError):
                    detail = ""
            safe_detail = str(detail).replace(self.token, "[скрыто]").splitlines()
            reason = safe_detail[0][:200] if safe_detail else f"HTTP {error.code}"
            raise TelegramError(f"{method}: {reason}", status=error.code) from None
        except (OSError, URLError, ValueError):
            raise TelegramError(f"{method}: сеть или ответ Telegram недоступны") from None
        if not result.get("ok"):
            detail = str(result.get("description") or "ошибка Telegram").replace(self.token, "[скрыто]")
            raise TelegramError(f"{method}: {detail[:200]}", status=result.get("error_code"))
        return result["result"]

    def message(self, chat_id, body, **options):
        return self.call("sendMessage", chat_id=chat_id, text=body, parse_mode="HTML", **options)


def configured_bot():
    token = env().get("TELEGRAM_BOT_TOKEN", "").strip()
    return Telegram(token) if token else None


def bot_tables(conn):
    conn.execute("""CREATE TABLE IF NOT EXISTS bot_chats (
        bot TEXT, chat INTEGER, subscribed INTEGER DEFAULT 1, PRIMARY KEY (bot, chat)
    )""")
    conn.execute("""CREATE TABLE IF NOT EXISTS bot_deliveries (
        bot TEXT, chat INTEGER, item TEXT, PRIMARY KEY (bot, chat, item)
    )""")


def subscribed_chats(bot):
    with database() as conn:
        bot_tables(conn)
        chat = env().get("PRIME_TELEGRAM_CHAT_ID", "").strip()
        if chat:
            conn.execute("INSERT OR IGNORE INTO bot_chats (bot, chat) VALUES (?, ?)", (bot.bot_id, int(chat)))
        return [row[0] for row in conn.execute(
            "SELECT chat FROM bot_chats WHERE bot=? AND subscribed=1", (bot.bot_id,),
        )]


def publish(bot, report):
    """Повторный запуск пропускает уже доставленные сводки и алёрты."""
    chats = subscribed_chats(bot)
    if not chats:
        raise NoSubscribersError()
    messages = [(f"report:{report['date']}", summary_text(report, html=True))]
    messages += [(f"alert:{event['id']}", alert_text(event, report["source"], html=True))
                 for event in report["new_alerts"]]
    delivered = 0
    failures = 0
    for chat in chats:
        for item, body in messages:
            key = (bot.bot_id, chat, f"{report['mode']}:{item}")
            with database() as conn:
                conn.execute("BEGIN IMMEDIATE")
                if conn.execute("SELECT 1 FROM bot_deliveries WHERE bot=? AND chat=? AND item=?", key).fetchone():
                    continue
                try:
                    options = {"reply_markup": menu(report, "report")} if item.startswith("report:") else {}
                    bot.message(chat, body, **options)
                except TelegramError as error:
                    unavailable = error.status == 403 or (
                        error.status == 400 and "chat not found" in str(error).lower()
                    )
                    if unavailable:
                        conn.execute("UPDATE bot_chats SET subscribed=0 WHERE bot=? AND chat=?", (bot.bot_id, chat))
                        LOGGER.warning("Чат недоступен (%s), подписка отключена. Не доставлено: %s", error.status, item)
                    else:
                        LOGGER.warning("Не доставлено в Telegram: %s (код %s). Требуется повтор доставки.",
                                       item, error.status)
                    failures += 1
                    break
                conn.execute("INSERT INTO bot_deliveries VALUES (?, ?, ?)", key)
                delivered += 1
                LOGGER.info("Доставлено в Telegram: %s", item)
    if failures:
        # Уже отправленные сообщения записаны и будут пропущены при повторе.
        raise TelegramError(f"Рассылка не завершена для {failures} чатов")
    return delivered


REPORT_ACTIONS = {"report", "week", "quality", "factors", "alerts"}


def menu(report, active, period="day"):
    day = report["day"]
    days = report["saved_days"]
    index = days.index(day)

    def button(title, action, target=day, scope=period):
        return {"text": title, "callback_data": f"{scope}:{action}:{target}"}

    def tab(title, action):
        return button(("✓ " if action == active else "") + title, action)

    # Два коротких пункта в строке помещаются и в узком окне Telegram.
    rows = [
        [tab("Сводка", "report"), tab("Качество", "quality")],
        [tab("Аномалии", "alerts"), tab("Факторы (7 дн.)", "factors")],
        [button("Последний полный день" if report["latest_complete_day"] else "Последний отчёт",
                active, "latest")],
    ]
    if active != "factors":
        rows.insert(0, [
            button(("✓ " if period == scope else "") + title, active, scope=scope)
            for title, scope in (("За день", "day"), ("За 7 дней", "week"))
        ])
    navigation = [
        button(title, active, days[target])
        for title, target in (("‹ Раньше", index - 1), ("Позже ›", index + 1))
        if 0 <= target < len(days)
    ]
    if navigation:
        rows.append(navigation)

    return {"inline_keyboard": rows}


def event_list(report, period):
    day = date.fromisoformat(report["day"])
    start = (day - 6 * DAY).isoformat() if period == "week" else report["day"]
    events = [event for event in report["events"]
              if event.get("period_end", event["last_date"]) >= start and event["date"] <= report["day"]]
    dates = label(start) if period == "day" else f"{label(start)} – {label(day)}"
    lines = ["<b>Аномалии и события качества</b>", f"{dates} (UTC)"]
    if report["mode"] == "demo":
        lines.append(report["source"])
    coverage = sum(start <= saved <= report["day"] for saved in report["saved_days"])
    if period == "week" and coverage < 7:
        lines.append(f"Сохранены отчёты за {coverage} из 7 дней.")
    if not events:
        return "\n".join((*lines, "", "В сохранённых отчётах за этот период событий нет."))
    if len(events) > 5:
        lines.append(f"Показаны 5 последних событий из {len(events)}.")
    for event in reversed(events[-5:]):
        first, last = max(event["date"], start), min(event.get("period_end", event["last_date"]), report["day"])
        dates = label(first) if first == last else f"{label(first)} – {label(last)}"
        lines.extend(("", f"{dates} / <b>{escape(event['title'])}</b>",
                      escape(event["detail"]), escape(event["action"])))
    return "\n".join(lines)


def show(bot, chat, action, selected, message_id=None, period="day"):
    notice = ""
    try:
        report = load_data_day(selected)
    except ValueError as error:
        if message_id is not None or selected is None:
            raise
        report = load_data_day()
        notice = f"{escape(str(error))}\n\n"
        if report["latest_complete_day"]:
            notice += "<b>Последний полный день</b>\n\n"
    if (selected is None or notice) and report["latest_complete_day"] is None:
        notice += "Полных дней пока нет. Открыт последний сохранённый отчёт.\n\n"
    if action == "week":  # Команда /week и кнопки в старых сообщениях.
        action, period = "report", "week"
    if action == "report":
        text = summary_text(report, period, html=True)
    elif action == "factors":
        text = factor_text(report)
    else:
        formatter = {"quality": quality_text, "alerts": event_list}[action]
        text = formatter(report, period)
    markup = menu(report, action, period)
    if message_id is None:
        bot.message(chat, notice + text, reply_markup=markup)
        return
    try:
        bot.call("editMessageText", chat_id=chat, message_id=message_id,
                 text=notice + text, parse_mode="HTML", reply_markup=markup)
    except TelegramError as error:
        if error.status != 400 or "message is not modified" not in str(error).lower():
            raise


HELP = (
    "<b>Отчёты ПРАЙМ</b>\n\n"
    "/start – сводка за последний полный день. При первом запуске сначала появится эта справка.\n"
    "/report – показатели за указанную дату UTC. Пример: <code>/report 2026-08-23</code>.\n"
    "/today – проверить, есть ли данные за сегодня.\n"
    "/week – сводка за 7 дней до выбранной даты включительно.\n"
    "Период меняет сводку, качество и аномалии. Факторы выручки сравнивают две недели.\n\n"
    "/subscribe и /unsubscribe управляют исторической рассылкой."
)


def send_first_start_help(bot, chat_id):
    key = (bot.bot_id, chat_id, "onboarding:help")
    with database() as conn:
        bot_tables(conn)
        conn.execute("BEGIN IMMEDIATE")
        if conn.execute("SELECT 1 FROM bot_deliveries WHERE bot=? AND chat=? AND item=?", key).fetchone():
            return
        bot.message(chat_id, HELP)
        conn.execute("INSERT INTO bot_deliveries VALUES (?, ?, ?)", key)


def handle(bot, update):
    callback = update.get("callback_query")
    message = callback.get("message", {}) if callback else update.get("message", {})
    chat = message.get("chat", {})
    if chat.get("type") != "private":
        return
    chat_id = chat["id"]
    if callback:
        callback_data = callback.get("data", "")
        scope, _, payload = callback_data.partition(":")
        direct_day = scope in {"day", "week"} and ":" in payload
        command, _, argument = (payload if direct_day else callback_data).partition(":")
        if command == "widget":
            command = "report"
        notice = None
        try:
            if command in REPORT_ACTIONS and "message_id" in message:
                selected = None if argument == "latest" else date.fromisoformat(argument)
                if selected is not None and not direct_day:
                    selected -= DAY
                show(bot, chat_id, command, selected, message["message_id"],
                     period=scope if direct_day else "day")
        except ValueError as error:
            notice = str(error)[:200]
        except TelegramError:
            notice = "Сводку не удалось обновить. Откройте её заново через /report."
            raise
        finally:
            options = {"text": notice} if notice else {}
            bot.call("answerCallbackQuery", callback_query_id=callback["id"], **options)
        return

    command, _, argument = message.get("text", "").strip().partition(" ")
    if not command.startswith("/"):
        return
    command = command[1:].split("@")[0].lower()
    argument = argument.strip()

    if command in {"subscribe", "unsubscribe"}:
        enabled = command == "subscribe"
        with database() as conn:
            bot_tables(conn)
            conn.execute("INSERT OR REPLACE INTO bot_chats (bot, chat, subscribed) VALUES (?, ?, ?)",
                         (bot.bot_id, chat_id, enabled))
        bot.message(chat_id, "Рассылка включена." if enabled else "Рассылка выключена.")
        return

    if command == "start":
        send_first_start_help(bot, chat_id)
        command, argument = "report", ""
    elif command == "today":
        command, argument = "report", "today"
    elif command == "widget":
        command = "report"
    if command not in REPORT_ACTIONS:
        bot.message(chat_id, HELP)
        return
    try:
        if argument.lower() in {"today", "сегодня"}:
            selected = datetime.now(timezone.utc).date()
        else:
            selected = date.fromisoformat(argument) if argument else None
    except ValueError:
        bot.message(chat_id, "Дата в формате ГГГГ-ММ-ДД. Пример: <code>/report 2026-08-23</code>.")
        return
    try:
        show(bot, chat_id, command, selected)
    except ValueError as error:
        bot.message(chat_id, escape(str(error)))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    timer = parser.add_mutually_exclusive_group()
    timer.add_argument("--daily-at", type=time_of_day, default="09:00", metavar="ЧЧ:ММ")
    timer.add_argument("--replay-every", type=int, metavar="СЕКУНДЫ")
    timer.add_argument("--no-schedule", action="store_true")
    args = parser.parse_args()
    if args.replay_every is not None and args.replay_every < 60:
        parser.error("--replay-every должен быть не меньше 60 секунд.")
    try:
        bot = configured_bot()
        if bot is None:
            parser.error("Укажите TELEGRAM_BOT_TOKEN в .env.")
        identity = bot.call("getMe")
        bot.call("setMyCommands", commands=[
            {"command": command, "description": description} for command, description in COMMANDS.items()
        ])
    except (ValueError, TelegramError) as error:
        parser.exit(1, f"{error}\n")
    from .monitor import configure_logging, replay

    configure_logging()
    print(f"Бот @{identity['username']} готов. Откройте чат и нажмите Start.", flush=True)
    schedule_enabled = not args.no_schedule and env().get("PRIME_SOURCE") != "demo"
    offset, next_replay = 0, time.monotonic()
    try:
        while True:
            try:
                updates = bot.call("getUpdates", offset=offset, timeout=10,
                                   allowed_updates=["message", "callback_query"])
            except TelegramError as error:
                LOGGER.warning("%s", error)
                time.sleep(10)
                continue
            for update in updates:
                try:
                    handle(bot, update)
                except TelegramError as error:
                    LOGGER.error("Ошибка Telegram: %s", error)
                except Exception as error:
                    LOGGER.error("Ошибка обработки команды (%s)", type(error).__name__)
                offset = update["update_id"] + 1
            now = datetime.now(MOSCOW)
            if not schedule_enabled or time.monotonic() < next_replay or not subscribed_chats(bot):
                continue
            if args.replay_every is None and now.strftime("%H:%M") < args.daily_at:
                continue
            next_replay = time.monotonic() + (args.replay_every or 60)
            try:
                replay(bot, scheduled_day=None if args.replay_every else now.date().isoformat())
            except Exception as error:
                LOGGER.error("Ошибка обработки даты (%s). Следующая попытка по расписанию.", type(error).__name__)
    except KeyboardInterrupt:
        pass


def time_of_day(value):
    try:
        return datetime.strptime(value, "%H:%M").strftime("%H:%M")
    except ValueError:
        raise argparse.ArgumentTypeError("Укажите время в формате ЧЧ:ММ.") from None


if __name__ == "__main__":
    main()
