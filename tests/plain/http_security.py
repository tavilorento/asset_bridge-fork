"""HTTP scheme enforcement, redirects, size caps and concurrent unique temp downloads.

    python tests/plain/http_security.py
"""
import importlib.util
import json
import tempfile
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
spec = importlib.util.spec_from_file_location("ab_http_sec", ROOT / "asset_bridge_fork" / "helpers" / "http.py")
http = importlib.util.module_from_spec(spec)
spec.loader.exec_module(http)

checks = 0


def check(name, condition):
    global checks
    assert condition, name
    checks += 1
    print("PASS:", name)


def raises_oserror(fn):
    try:
        fn()
    except OSError:
        return True
    except Exception:
        return False
    return False


SMALL_JSON = b'{"ok": true}'
PAYLOADS = {}


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.0"
    lock = threading.Lock()
    hits = []
    counter = 0

    def log_message(self, *args):
        pass

    def _note(self):
        with Handler.lock:
            Handler.hits.append(self.path)

    def do_HEAD(self):
        self._note()
        self.send_response(200)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_GET(self):
        self._note()
        if self.path == "/json":
            body = SMALL_JSON
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if self.path == "/json_big":
            body = json.dumps({"data": "x" * 8192}).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if self.path == "/json_huge_len":
            self.send_response(200)
            self.send_header("Content-Length", "999999999")
            self.end_headers()
            self.close_connection = True
            return
        if self.path == "/stream_big":
            # No Content-Length: client must stop on its own streamed byte counter.
            self.send_response(200)
            self.end_headers()
            for _ in range(32):
                self.wfile.write(b"z" * 1024)
            self.wfile.flush()
            self.close_connection = True
            return
        if self.path == "/huge_len":
            self.send_response(200)
            self.send_header("Content-Length", "100000000")
            self.end_headers()
            self.close_connection = True
            return
        if self.path == "/short":
            self.send_response(200)
            self.send_header("Content-Length", "50000")
            self.end_headers()
            self.wfile.write(b"tiny")
            self.wfile.flush()
            self.close_connection = True
            return
        if self.path == "/redir_local":
            self.send_response(302)
            self.send_header("Location", "/json")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if self.path == "/counter_file":
            with Handler.lock:
                Handler.counter += 1
                idx = Handler.counter
            body = bytes([idx % 250 + 1]) * 65536
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            for start in range(0, len(body), 16384):
                self.wfile.write(body[start:start + 16384])
                self.wfile.flush()
                time.sleep(0.003)
            return
        self.send_response(404)
        self.send_header("Content-Length", "0")
        self.end_headers()


server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
threading.Thread(target=server.serve_forever, daemon=True).start()
base = f"http://127.0.0.1:{server.server_address[1]}"

try:
    check("default JSON and download caps exist", http.MAX_JSON_BYTES == 16 * 1024 * 1024 and http.MAX_DOWNLOAD_BYTES > 0)
    http._validate_url("https://example.com/a")
    check("https:// passes pure URL validation", True)
    check("http:// fails URL validation by default", raises_oserror(lambda: http._validate_url(base + "/json")))
    check("https to loopback http rejected even with opt-in", raises_oserror(
        lambda: http._validate_url(base + "/json", allow_local_http=True, from_https=True)
    ))
    check("non-loopback http rejected even with opt-in", raises_oserror(
        lambda: http._validate_url("http://example.com/file", allow_local_http=True)
    ))
    check("file:// rejected by URL validation even with opt-in", raises_oserror(
        lambda: http._validate_url("file:///etc/passwd", allow_local_http=True)
    ))

    hits_before = len(Handler.hits)
    check("open_url blocks http:// without opt-in", raises_oserror(lambda: http.open_url(base + "/json")))
    check("get_json blocks http:// without opt-in", raises_oserror(lambda: http.get_json(base + "/json")))
    with tempfile.TemporaryDirectory() as folder:
        blocked_dest = Path(folder) / "blocked.bin"
        check("download_to blocks http:// without opt-in", raises_oserror(
            lambda: http.download_to(base + "/file", blocked_dest)
        ))
        check("file:// download_to blocked even with opt-in", raises_oserror(
            lambda: http.download_to("file:///etc/passwd", blocked_dest, allow_local_http=True)
        ))
        check("blocked downloads leave no destination file", not blocked_dest.exists())
    check("is_online returns False for disallowed http without opt-in", http.is_online(base + "/json") is False)
    check("blocked URLs never reach the network server", len(Handler.hits) == hits_before)

    check("get_json works on loopback http with explicit opt-in",
          http.get_json(base + "/json", allow_local_http=True) == {"ok": True})
    check("get_json rejects JSON larger than cap", raises_oserror(
        lambda: http.get_json(base + "/json_big", allow_local_http=True, max_bytes=1024)
    ))
    check("get_json rejects huge Content-Length before reading", raises_oserror(
        lambda: http.get_json(base + "/json_huge_len", allow_local_http=True, max_bytes=4096)
    ))

    # Redirect policy: direct unit checks on redirect_request (no external network).
    redirector = http._SafeRedirectHandler(allow_local_http=False)
    local_redirector = http._SafeRedirectHandler(allow_local_http=True)
    https_req = urllib.request.Request("https://example.com/start")
    check("redirect https -> http downgrade rejected", raises_oserror(
        lambda: redirector.redirect_request(https_req, None, 302, "Found", {}, "http://example.com/file")
    ))
    check("redirect https -> loopback http also rejected with local opt-in", raises_oserror(
        lambda: local_redirector.redirect_request(https_req, None, 302, "Found", {}, base + "/json")
    ))
    check("redirect https -> file:// rejected even with local opt-in", raises_oserror(
        lambda: local_redirector.redirect_request(https_req, None, 302, "Found", {}, "file:///etc/passwd")
    ))
    check("redirect https -> https allowed", local_redirector.redirect_request(
        https_req, None, 302, "Found", {}, "https://example.com/next"
    ).full_url == "https://example.com/next")

    with tempfile.TemporaryDirectory() as folder:
        folder = Path(folder)
        redir_file = folder / "redir.json"
        http.download_to(base + "/redir_local", redir_file, allow_local_http=True)
        check("local http -> local http redirect works with opt-in", redir_file.read_bytes() == SMALL_JSON)

        for route, limit, label in (
            ("/stream_big", 4096, "streamed byte counter cap"),
            ("/huge_len", 4096, "Content-Length precheck cap"),
            ("/short", 10**9, "short download"),
        ):
            dest = folder / f"{label.replace(' ', '_')}.bin"
            ok = raises_oserror(lambda d=dest, r=route, l=limit: http.download_to(
                base + r, d, allow_local_http=True, max_bytes=l
            ))
            leftovers = list(folder.glob(f".{dest.name}.*"))
            check(f"{label}: rejected and leaves no partial temp files", ok and not dest.exists() and not leftovers)

        # Concurrent downloads to the exact same destination use distinct temp files.
        target = folder / "concurrent.bin"
        errors = []

        def worker():
            try:
                http.download_to(base + "/counter_file", target, allow_local_http=True)
            except Exception as exc:  # pragma: no cover - failure reporting
                errors.append(exc)

        threads = [threading.Thread(target=worker) for _ in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(20)

        final = target.read_bytes() if target.exists() else b""
        uniform = len(final) == 65536 and len(set(final)) == 1
        check("concurrent writers all succeed without exception", not errors)
        check("concurrent target is one complete uncorrupted file", uniform)
        check("concurrent downloads leave no temp files behind",
              sorted(p.name for p in folder.iterdir()) == sorted([
                  "redir.json", target.name,
              ]))
finally:
    server.shutdown()
    server.server_close()

print(f"ALL {checks} CHECKS PASSED")
