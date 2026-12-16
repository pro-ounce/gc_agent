#!/usr/bin/env python3
"""
GC Agent deploy webhook receiver (push-triggered deploy — the event-driven replacement
for the gc-agent-autopull.timer poll).

Design goals:
  * stdlib only (no pip deps) — runs under the app venv or system python3.
  * Binds to localhost; apache terminates TLS and reverse-proxies the public path to it.
  * Authenticates every delivery with GitHub's HMAC-SHA256 signature (X-Hub-Signature-256)
    using a shared secret — an unsigned or mis-signed request is rejected (401) and does
    NOT deploy. This is the only trust gate; never run deploy on an unverified request.
  * Acts ONLY on `push` events to the configured branch (default main). Everything else
    (pings, other branches, other events) is acknowledged 204 and ignored.
  * Returns within milliseconds (GitHub times out a webhook at ~10s) and runs deploy.sh
    in the background, serialized by a lock so overlapping pushes don't race; a push that
    arrives mid-deploy sets a "pending" flag so exactly one more deploy runs afterwards
    (bursts coalesce).

Config (env):
  WEBHOOK_PORT         listen port on 127.0.0.1           (default 9008)
  WEBHOOK_SECRET       HMAC secret (shared with the GitHub webhook)   [or WEBHOOK_SECRET_FILE]
  WEBHOOK_SECRET_FILE  path to a 0600 file holding the secret (preferred over inline env)
  DEPLOY_BRANCH        branch whose pushes trigger a deploy (default main)
  DEPLOY_SCRIPT        deploy entrypoint (default: <this dir>/../deploy.sh)

Never logs the secret or the raw payload. Run it as the same user that owns the checkout
(gcusr) so deploy.sh's passwordless `sudo supervisorctl restart` works.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

_HERE = os.path.dirname(os.path.abspath(__file__))

PORT = int(os.environ.get("WEBHOOK_PORT", "9008"))
BRANCH = os.environ.get("DEPLOY_BRANCH", "main")
DEPLOY_SCRIPT = os.environ.get("DEPLOY_SCRIPT", os.path.join(_HERE, "..", "deploy.sh"))
MAX_BODY = 2 * 1024 * 1024  # GitHub push payloads are well under this; cap to be safe.


def _load_secret() -> bytes:
    path = os.environ.get("WEBHOOK_SECRET_FILE")
    if path:
        with open(path, "rb") as fh:
            return fh.read().strip()
    val = os.environ.get("WEBHOOK_SECRET", "")
    return val.strip().encode()


SECRET = _load_secret()
if not SECRET:
    sys.stderr.write("FATAL: no WEBHOOK_SECRET / WEBHOOK_SECRET_FILE set — refusing to start.\n")
    sys.exit(2)


def _log(msg: str) -> None:
    # journald captures stdout; keep it one line, never include secret/payload.
    sys.stdout.write(msg.rstrip("\n") + "\n")
    sys.stdout.flush()


class _Deployer:
    """Serializes deploys; coalesces a burst of pushes into one trailing deploy."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._running = False
        self._pending = False

    def trigger(self) -> None:
        with self._lock:
            if self._running:
                self._pending = True   # a deploy is in flight — run exactly one more after
                _log("webhook: deploy in progress — queued a follow-up run")
                return
            self._running = True
        threading.Thread(target=self._run_loop, daemon=True).start()

    def _run_loop(self) -> None:
        while True:
            try:
                _log(f"webhook: starting deploy ({DEPLOY_SCRIPT})")
                rc = subprocess.call(["bash", DEPLOY_SCRIPT], cwd=os.path.dirname(DEPLOY_SCRIPT) or None)
                _log(f"webhook: deploy finished rc={rc}")
            except Exception as exc:  # noqa: BLE001 — never let a deploy error kill the loop
                _log(f"webhook: deploy raised {type(exc).__name__}: {exc}")
            with self._lock:
                if self._pending:
                    self._pending = False
                    continue           # a push landed mid-deploy — run once more
                self._running = False
                return


DEPLOYER = _Deployer()


class Handler(BaseHTTPRequestHandler):
    server_version = "gc-agent-webhook/1.0"

    def _reply(self, code: int, text: str = "") -> None:
        body = text.encode()
        self.send_response(code)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if body:
            self.wfile.write(body)

    def log_message(self, fmt: str, *args) -> None:  # route access logs through _log
        _log("webhook: " + (fmt % args))

    def do_GET(self) -> None:  # simple health probe for apache/monitoring
        if self.path.rstrip("/").endswith("/health"):
            self._reply(200, "ok")
        else:
            self._reply(404, "not found")

    def do_POST(self) -> None:
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            return self._reply(400, "bad length")
        if length <= 0 or length > MAX_BODY:
            return self._reply(400, "bad length")
        body = self.rfile.read(length)

        # 1. Authenticate: HMAC-SHA256 over the raw body, constant-time compare.
        sig = self.headers.get("X-Hub-Signature-256", "")
        expected = "sha256=" + hmac.new(SECRET, body, hashlib.sha256).hexdigest()
        if not sig or not hmac.compare_digest(sig, expected):
            _log("webhook: REJECTED — bad or missing signature")
            return self._reply(401, "bad signature")

        # 2. Only push events to the target branch deploy.
        event = self.headers.get("X-GitHub-Event", "")
        if event == "ping":
            return self._reply(204)
        if event != "push":
            _log(f"webhook: ignoring event={event!r}")
            return self._reply(204)
        try:
            payload = json.loads(body.decode())
        except (ValueError, UnicodeDecodeError):
            return self._reply(400, "bad json")
        ref = payload.get("ref", "")
        if ref != f"refs/heads/{BRANCH}":
            _log(f"webhook: ignoring ref={ref!r} (want refs/heads/{BRANCH})")
            return self._reply(204)

        after = str(payload.get("after", ""))[:8]
        _log(f"webhook: push to {BRANCH} ({after}) — triggering deploy")
        # 3. Ack fast; deploy runs in the background (GitHub times out at ~10s).
        self._reply(202, "accepted")
        DEPLOYER.trigger()


def main() -> None:
    srv = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    _log(f"webhook: listening on 127.0.0.1:{PORT} (branch={BRANCH}, deploy={DEPLOY_SCRIPT})")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()


if __name__ == "__main__":
    main()
