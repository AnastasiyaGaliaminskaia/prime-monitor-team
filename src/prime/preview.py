"""Локальный дашборд мониторинга ПРАЙМ."""
import argparse
import json
import logging
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from .messages import alert_text, summary_text
from .presentation import load_data_day, load_report
from .store import ASSETS

LOGGER = logging.getLogger(__name__)
STATIC = {
    "/": ("dashboard.html", "text/html"),
    "/preview.css": ("preview.css", "text/css"),
    "/preview.js": ("preview.js", "text/javascript"),
}


class PreviewHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        url = urlsplit(self.path)
        query = parse_qs(url.query, keep_blank_values=True)
        if url.path in STATIC:
            name, mime = STATIC[url.path]
            self.respond(HTTPStatus.OK, mime, (ASSETS / name).read_text(encoding="utf-8"))
            return
        if url.path != "/report.json":
            self.respond(HTTPStatus.NOT_FOUND, "text/plain", "Страница не найдена.")
            return
        try:
            if "day" in query or "date" not in query:
                report = load_data_day(query.get("day", [None])[0])
            else:
                report = load_report(query["date"][0])
        except ValueError as error:
            self.respond(HTTPStatus.BAD_REQUEST, "text/plain", str(error))
            return
        except Exception as error:
            LOGGER.error("Отчёт недоступен (%s)", type(error).__name__)
            self.respond(HTTPStatus.INTERNAL_SERVER_ERROR, "text/plain", "Не удалось прочитать локальную витрину.")
            return
        self.respond(HTTPStatus.OK, "application/json", json.dumps(report, ensure_ascii=False, allow_nan=False))

    def respond(self, status, mime, body):
        data = body.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", f"{mime}; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, format, *args):
        LOGGER.debug(format, *args)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--summary", metavar="YYYY-MM-DD")
    parser.add_argument("--log-file", type=Path)
    args = parser.parse_args()
    if args.summary:
        try:
            report = load_report(args.summary)
        except ValueError as error:
            parser.error(str(error))
        print(summary_text(report))
        for event in report["new_alerts"]:
            print("\n" + alert_text(event, report["source"]))
        return

    handlers = [logging.StreamHandler()]
    if args.log_file:
        args.log_file.parent.mkdir(parents=True, exist_ok=True)
        handlers.append(logging.FileHandler(args.log_file, encoding="utf-8"))
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s", handlers=handlers)
    with ThreadingHTTPServer(("127.0.0.1", args.port), PreviewHandler) as server:
        print(f"ПРАЙМ – http://127.0.0.1:{server.server_port}", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass


if __name__ == "__main__":
    main()
