#!/usr/bin/env python3
"""Internal HTTP pairing endpoint serving the server's SSH public key.

Intended to listen ONLY on the private encrypted Docker Swarm overlay network
(never published in stack.yml ports). Allows agents to automatically fetch and
rotate the server's public key when the server node is moved or recreated,
removing the need to manually provision Docker secrets.
"""

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import hmac
import os
import signal
import sys
from datetime import datetime, timezone


def log(level: str, msg: str) -> None:
    ts = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    sys.stderr.write(f"[{ts}] [{level}] [pairing-server] {msg}\n")
    sys.stderr.flush()


def load_cluster_token() -> str:
    token = os.environ.get("CLUSTER_TOKEN", "").strip()
    if token:
        return token
    token_file = os.environ.get("CLUSTER_TOKEN_FILE", "/run/secrets/cluster_token")
    if token_file and os.path.isfile(token_file):
        try:
            with open(token_file, "r", encoding="utf-8") as fh:
                return fh.read().strip()
        except OSError as exc:
            log("WARN", f"Could not read CLUSTER_TOKEN_FILE '{token_file}': {exc}")
    return ""


def make_handler(pubkey_path: str, expected_token: str):
    class PairingHandler(BaseHTTPRequestHandler):
        def log_message(self, fmt: str, *args) -> None:
            # Keep logs concise and avoid logging request headers/tokens
            log("INFO", f"{self.client_address[0]} {fmt % args}")

        def _check_auth(self) -> bool:
            if not expected_token:
                return True
            provided = self.headers.get("X-DisasterMan-Token", "").strip()
            return bool(provided) and hmac.compare_digest(provided, expected_token)

        def do_GET(self) -> None:
            if self.path == "/health":
                body = b"ok\n"
                self.send_response(200)
                self.send_header("Content-Type", "text/plain; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return

            if self.path != "/server.pub":
                self.send_response(404)
                self.end_headers()
                return

            if not self._check_auth():
                self.send_response(401)
                self.end_headers()
                return

            try:
                with open(pubkey_path, "r", encoding="utf-8") as fh:
                    key_text = fh.read().strip() + "\n"
            except OSError as exc:
                log("ERROR", f"Failed to read public key '{pubkey_path}': {exc}")
                self.send_response(500)
                self.end_headers()
                return

            body = key_text.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    return PairingHandler


def main() -> int:
    bind_host = os.environ.get("PAIRING_BIND_HOST", "0.0.0.0")
    port_raw = os.environ.get("PAIRING_PORT", "8081")
    pubkey_path = os.environ.get("SERVER_SSH_PUB_FILE", "")

    if not pubkey_path or not os.path.isfile(pubkey_path):
        log("ERROR", f"SERVER_SSH_PUB_FILE '{pubkey_path}' does not exist.")
        return 1

    try:
        port = int(port_raw)
        if not (1 <= port <= 65535):
            raise ValueError("out of range")
    except ValueError:
        log("ERROR", f"Invalid PAIRING_PORT '{port_raw}'.")
        return 1

    expected_token = load_cluster_token()
    token_mode = "token-protected" if expected_token else "overlay-network-only"

    server = ThreadingHTTPServer((bind_host, port), make_handler(pubkey_path, expected_token))
    server.daemon_threads = True

    def _stop(signum, _frame):
        log("INFO", f"Received signal {signum}, shutting down pairing server...")
        raise SystemExit(0)

    signal.signal(signal.SIGINT, _stop)
    signal.signal(signal.SIGTERM, _stop)

    log("INFO", f"Listening on {bind_host}:{port} ({token_mode}), serving '{pubkey_path}'.")
    try:
        server.serve_forever(poll_interval=0.5)
    except SystemExit:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
