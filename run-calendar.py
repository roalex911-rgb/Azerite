#!/usr/bin/env python3
"""Launch the shift calendar on this computer and open it in a browser."""

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import webbrowser
from urllib.parse import urlsplit


APP_FILE = Path(__file__).resolve().with_name("shift-calendar.html")
HOST = "127.0.0.1"
PORT = 8765


class CalendarHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        if urlsplit(self.path).path not in ("/", "/shift-calendar.html"):
            self.send_error(404)
            return

        try:
            page = APP_FILE.read_bytes()
        except OSError:
            self.send_error(500, "Calendar page could not be read")
            return

        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(page)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(page)

    def log_message(self, format_string, *args):
        print(f"[calendar] {args[0]}")


def main():
    if not APP_FILE.is_file():
        raise SystemExit(f"Nu găsesc aplicația: {APP_FILE}")

    try:
        server = ThreadingHTTPServer((HOST, PORT), CalendarHandler)
    except OSError as error:
        raise SystemExit(
            f"Nu pot porni calendarul la http://{HOST}:{PORT}/ "
            f"(portul poate fi deja folosit): {error}"
        ) from error

    url = f"http://{HOST}:{PORT}/"
    print(f"Calendarul rulează local: {url}")
    print("Oprește-l cu Ctrl+C.")
    webbrowser.open(url)

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nCalendar oprit.")
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
