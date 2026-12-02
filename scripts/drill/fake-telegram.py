"""Local failure drill only: stands in for the Telegram Bot API and prints every message it gets.

`docker compose --profile drill logs -f fake-telegram` shows who sent what: the bot token in the
path tells the senders apart (each drill service uses its own made-up token).
"""
import json
from http.server import BaseHTTPRequestHandler, HTTPServer


class Handler(BaseHTTPRequestHandler):
    def do_POST(self) -> None:
        body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
        sender = self.path.split("/")[1].removeprefix("bot")
        try:
            text = json.loads(body).get("text", "")
        except ValueError:
            text = body.decode(errors="replace")
        print(f"TELEGRAM from={sender} text={text!r}", flush=True)
        reply = b'{"ok":true,"result":{}}'
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(reply)))
        self.end_headers()
        self.wfile.write(reply)

    def log_message(self, *_args) -> None:
        pass


HTTPServer(("0.0.0.0", 8080), Handler).serve_forever()
