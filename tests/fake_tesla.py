"""A stand-in for Tesla's login server, for the tests and the Docker check in validate.yml.

Stricter than Tesla may be: every refresh returns a new refresh token and the old one stops
working at once. It starts with "refresh-0"; any token but the newest gets a 401.

Run it with: python tests/fake_tesla.py [port]
"""
import json
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs


def make_server(host="127.0.0.1", port=0):
    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            body = parse_qs(self.rfile.read(int(self.headers.get("Content-Length") or 0)).decode())
            current = f"refresh-{self.server.refreshes}"
            if self.path != "/token" or body.get("refresh_token") != [current]:
                return self.answer(401, {"error": "login_required"})
            self.server.refreshes += 1
            self.answer(200, {"access_token": "access", "expires_in": 3600,
                              "refresh_token": f"refresh-{self.server.refreshes}"})

        def answer(self, status, body):
            data = json.dumps(body).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, fmt, *args):
            pass

    server = ThreadingHTTPServer((host, port), Handler)
    server.refreshes = 0
    return server


if __name__ == "__main__":
    make_server("0.0.0.0", int(sys.argv[1]) if len(sys.argv) > 1 else 8081).serve_forever()
