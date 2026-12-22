#!/usr/bin/env python3
"""On-demand, strictly read-only live snapshot HTTP server for the 7 Kalshi paper bots.

Listens on 127.0.0.1:8787. Every GET /snapshot (also / and /live_snapshot.json) calls
publish_snapshot.build_snapshot() live (2s in-memory micro-cache only). Never writes to
any bot directory; never signals or restarts any bot. Does not write live_snapshot.json.
Optional ?push=1 also triggers an async background Gist update (via publish_snapshot.sync_once).
"""
import json, os, sys, threading, time, traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs

ROOT = "/workspace/kalshi-paper"
sys.path.insert(0, ROOT)
import publish_snapshot as ps  # noqa: E402

HOST, PORT = "127.0.0.1", 8787
CACHE_TTL = 2.0
GIST_ID = "ff3e5f7bcbb392cc39b25a2c74dac305"
URL_FILE = os.path.join(ROOT, "logs", "live_endpoint_url.txt")

_lock = threading.Lock()
_cache = {"t": 0.0, "body": None, "updatedAt": None}
_push_lock = threading.Lock()
_last_push = 0.0


def log(msg):
    print("[%s] %s" % (time.strftime("%Y-%m-%d %H:%M:%S %Z"), msg), flush=True)


def live_endpoint():
    try:
        u = open(URL_FILE).read().strip()
        return u or None
    except OSError:
        return None


def build_live():
    """Build a fresh snapshot; retry once after 50ms if any bot was mid-write."""
    snap = ps.build_snapshot()
    bad = [a for a in snap.get("accounts", []) if a.get("status") == "read_error"]
    if bad or snap.get("errors"):
        time.sleep(0.05)
        snap2 = ps.build_snapshot()
        if len([a for a in snap2.get("accounts", []) if a.get("status") == "read_error"]) <= len(bad):
            snap = snap2
    ep = live_endpoint()
    if ep:
        snap["liveEndpoint"] = ep.rstrip("/") + "/snapshot"
    snap["source"] = "on-demand"
    return snap


def get_body():
    with _lock:
        now = time.monotonic()
        if _cache["body"] is not None and now - _cache["t"] < CACHE_TTL:
            return _cache["body"], True
        snap = build_live()
        body = json.dumps(snap, ensure_ascii=False).encode("utf-8")
        _cache.update(t=time.monotonic(), body=body, updatedAt=snap.get("updatedAt"))
        return body, False


def background_push():
    global _last_push
    if not _push_lock.acquire(blocking=False):
        return
    try:
        if time.time() - _last_push < 30:
            return
        _last_push = time.time()
        ok = ps.sync_once(GIST_ID)
        log("push=1 gist sync %s" % ("ok" if ok else "FAILED"))
    except Exception:
        traceback.print_exc()
    finally:
        _push_lock.release()


class H(BaseHTTPRequestHandler):
    server_version = "kalshi-live-snapshot/1"

    def _cors(self):
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "*")
        self.send_header("Cache-Control", "no-store, max-age=0")

    def _send(self, code, body=b"", ctype="application/json", extra=None):
        self.send_response(code)
        self._cors()
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD" and body:
            self.wfile.write(body)

    def do_OPTIONS(self):
        self.send_response(204)
        self._cors()
        self.send_header("Access-Control-Max-Age", "86400")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_HEAD(self):
        self.do_GET()

    def do_GET(self):
        u = urlparse(self.path)
        path = u.path.rstrip("/") or "/"
        if path == "/health":
            self._send(200, b'{"ok": true}')
            return
        if path in ("/", "/snapshot", "/live_snapshot.json"):
            t0 = time.time()
            try:
                body, cached = get_body()
            except Exception as e:
                traceback.print_exc()
                self._send(503, json.dumps({"ok": False, "error": "%s: %s" % (type(e).__name__, e)}).encode())
                return
            self._send(200, body, extra={"X-Snapshot-Cache": "hit" if cached else "miss",
                                         "X-Build-Ms": str(int((time.time() - t0) * 1000))})
            q = parse_qs(u.query)
            if q.get("push", ["0"])[0] in ("1", "true", "yes"):
                threading.Thread(target=background_push, daemon=True).start()
            log("GET %s -> 200 %s %dms" % (self.path, "cache" if cached else "live", int((time.time() - t0) * 1000)))
            return
        self._send(404, b'{"ok": false, "error": "not found"}')

    def log_message(self, fmt, *args):
        pass


if __name__ == "__main__":
    srv = ThreadingHTTPServer((HOST, PORT), H)
    srv.daemon_threads = True
    log("live_server listening on http://%s:%d pid %d" % (HOST, PORT, os.getpid()))
    srv.serve_forever()
