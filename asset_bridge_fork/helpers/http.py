"""Small HTTP client on the standard library. No Blender imports, so it can be tested alone.

Every call has a timeout, so a slow or dead server cannot hang a thread for ever.
The timeout applies to each wait on the socket (connecting, then each read), not to the
whole transfer: a big download that keeps making progress is never cut off.

Only https:// URLs are allowed (both directly and across redirects). Tests that talk to a
loopback mock server on http://127.0.0.1 must pass allow_local_http=True explicitly.

Blocking calls must not run on Blender's main thread: use them from worker threads.
"""
import http.client
import json
import os
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from contextlib import suppress
from pathlib import Path

USER_AGENT = "asset_bridge_fork (https://github.com/tavilorento/asset_bridge-fork)"
DEFAULT_TIMEOUT = 30
MAX_JSON_BYTES = 16 * 1024 * 1024
MAX_DOWNLOAD_BYTES = 4 * 1024 * 1024 * 1024
DOWNLOAD_CHUNK_BYTES = 256 * 1024
MAX_REDIRECTS = 5
LOCAL_HTTP_HOSTS = {"127.0.0.1", "localhost"}


class HttpError(OSError):
    """The server answered with an error status (404, 503, ...)."""

    def __init__(self, url, status, reason=""):
        super().__init__(f"HTTP {status} {reason}".strip() + f" for {url}")
        self.url = url
        self.status = status
        self.reason = reason


class HttpSecurityError(OSError):
    """The URL or redirect target violates the HTTP(S) scheme policy."""


def _validate_url(url: str, allow_local_http: bool = False, from_https: bool = False):
    """Allow https:// URLs, plus loopback http:// URLs only when explicitly opted in."""
    try:
        parts = urllib.parse.urlsplit(str(url))
    except ValueError as error:
        raise HttpSecurityError(f"Invalid URL: {url!r}") from error
    scheme = parts.scheme.lower()
    host = (parts.hostname or "").lower()

    if scheme == "https" and host:
        return
    if (
        scheme == "http"
        and host in LOCAL_HTTP_HOSTS
        and allow_local_http
        and not from_https
    ):
        return
    raise HttpSecurityError(f"Unsafe URL scheme or redirect blocked: {url}")


class _SafeRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Follow redirects only to https:// (never downgrades, file:// or other schemes)."""

    max_redirections = MAX_REDIRECTS

    def __init__(self, allow_local_http=False):
        super().__init__()
        self.allow_local_http = allow_local_http

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        from_https = req.full_url.lower().startswith("https://")
        target = urllib.parse.urljoin(req.full_url, newurl)
        _validate_url(target, allow_local_http=self.allow_local_http, from_https=from_https)
        new_request = super().redirect_request(req, fp, code, msg, headers, newurl)
        if new_request is None:
            return None
        _validate_url(
            new_request.full_url,
            allow_local_http=self.allow_local_http,
            from_https=from_https,
        )
        # Never forward credentials to another host, even if one is added later.
        if urllib.parse.urlsplit(new_request.full_url).netloc != urllib.parse.urlsplit(req.full_url).netloc:
            new_request.remove_header("Authorization")
        return new_request


def _content_length(response):
    value = response.headers.get("Content-Length") if response.headers else None
    if value is None:
        return None
    try:
        size = int(value)
    except (TypeError, ValueError) as error:
        raise OSError(f"Invalid Content-Length header {value!r}") from error
    if size < 0:
        raise OSError(f"Invalid negative Content-Length header {size}")
    return size


def open_url(url, timeout=DEFAULT_TIMEOUT, method="GET", *, allow_local_http=False):
    """Open an https:// URL (or loopback http with opt-in) and return the response.

    Raises HttpError for an error status, HttpSecurityError for disallowed schemes or
    redirects, and OSError (URLError, TimeoutError) when the server cannot be reached."""
    _validate_url(url, allow_local_http=allow_local_http)
    opener = urllib.request.build_opener(_SafeRedirectHandler(allow_local_http))
    request = urllib.request.Request(url, method=method, headers={"User-Agent": USER_AGENT})
    try:
        return opener.open(request, timeout=timeout)
    except urllib.error.HTTPError as error:
        error.close()
        raise HttpError(url, error.code, str(error.reason)) from None


def get_json(url, timeout=DEFAULT_TIMEOUT, *, allow_local_http=False, max_bytes=None):
    limit = MAX_JSON_BYTES if max_bytes is None else max_bytes
    with open_url(url, timeout, allow_local_http=allow_local_http) as response:
        expected = _content_length(response)
        if expected is not None and expected > limit:
            raise OSError(f"JSON response too large ({expected} bytes > {limit}) from {url}")
        raw = response.read(limit + 1)
        if len(raw) > limit:
            raise OSError(f"JSON response exceeds {limit} bytes from {url}")
        return json.loads(raw.decode("utf-8"))


def iter_lines(url, timeout=DEFAULT_TIMEOUT, encoding="utf-8", *, allow_local_http=False):
    """Yield the decoded lines of a (possibly large) text response, without keeping it all."""
    with open_url(url, timeout, allow_local_http=allow_local_http) as response:
        for line in response:
            yield line.decode(encoding)


def download_to(url, destination, timeout=DEFAULT_TIMEOUT, *, allow_local_http=False, max_bytes=None):
    """Download a file atomically to `destination` only once complete.

    Each call writes to its own unique temporary file in destination.parent and renames it
    into place with os.replace(), so concurrent downloads never share a partial file.
    Total size is capped by max_bytes (default MAX_DOWNLOAD_BYTES)."""
    limit = MAX_DOWNLOAD_BYTES if max_bytes is None else max_bytes
    destination = Path(destination)
    if not destination.name or destination.name in {".", ".."}:
        raise OSError(f"Invalid download destination: {destination}")
    destination.parent.mkdir(parents=True, exist_ok=True)

    tmp = tempfile.NamedTemporaryFile(
        mode="wb",
        prefix=f".{destination.name}.",
        suffix=".part",
        dir=destination.parent,
        delete=False,
    )
    partial = Path(tmp.name)
    try:
        with tmp:
            with open_url(url, timeout, allow_local_http=allow_local_http) as response:
                expected = _content_length(response)
                if expected is not None and expected > limit:
                    raise OSError(f"Download too large ({expected} bytes > {limit}) from {url}")
                total = 0
                try:
                    while True:
                        chunk = response.read(DOWNLOAD_CHUNK_BYTES)
                        if not chunk:
                            break
                        total += len(chunk)
                        if total > limit:
                            raise OSError(f"Download from {url} exceeds maximum size of {limit} bytes")
                        tmp.write(chunk)
                except http.client.IncompleteRead as error:
                    raise OSError(f"The connection closed before {url} was complete") from error

                if expected is not None and total != expected:
                    raise OSError(f"Incomplete download of {url}: got {total} of {expected} bytes")
        os.replace(partial, destination)
    finally:
        with suppress(OSError):
            partial.unlink(missing_ok=True)

    return destination


def is_online(url="https://www.google.com/", timeout=3, *, allow_local_http=False):
    """Whether a server can be reached. Any answer counts, even an error status."""
    try:
        open_url(url, timeout, method="HEAD", allow_local_http=allow_local_http).close()
    except HttpError:
        return True
    except OSError:
        return False
    return True
