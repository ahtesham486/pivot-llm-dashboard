"""Local-only Flutter build server with explicit OAuth SPA return routes."""

from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parent.parent / "frontend" / "build" / "web"


class Handler(SimpleHTTPRequestHandler):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=str(ROOT), **kwargs)

    def do_GET(self):
        # OAuth returns to this exact origin so same-tab session storage survives.
        if self.headers.get("Host") == "localhost:3000":
            self.send_response(302)
            self.send_header("Location", "http://127.0.0.1:3000" + self.path)
            self.end_headers()
            return
        if urlsplit(self.path).path in {"/connect/success", "/connect/error"}:
            self.path = "/index.html"
        super().do_GET()

    def end_headers(self):
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Referrer-Policy", "no-referrer")
        super().end_headers()

    def log_message(self, *_):
        pass  # Never write OAuth session query strings to access logs.


if __name__ == "__main__":
    if not (ROOT / "index.html").is_file():
        raise SystemExit("Build Flutter Web before starting the local frontend server.")
    print("Pivot frontend: http://127.0.0.1:3000", flush=True)
    ThreadingHTTPServer(("127.0.0.1", 3000), Handler).serve_forever()
