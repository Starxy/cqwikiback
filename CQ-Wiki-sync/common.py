"""Shared checks and read-only access to the CQ MediaWiki API."""

from __future__ import annotations

import gzip
import hashlib
import http.cookiejar
import json
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
BEIJING = timezone(timedelta(hours=8))
BASE = "https://wiki.biligame.com/cq/"
API = BASE + "api.php"
AGENT = "CQWikiOffline/1.1 (personal read-only incremental mirror; MediaWiki API)"


def require(ok, message):
    if not ok:
        raise ValueError(message)


def log(*args):
    print(*args, flush=True)


def local(ts):
    return datetime.fromisoformat(ts).astimezone(BEIJING).isoformat()


def pretty(ts):
    return local(ts)[:19].replace("T", " ")


def pack(v):
    return json.dumps(v, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def dump(path, obj):
    write(path, pack(obj))


def read(path):
    return json.loads(path.read_text(encoding="utf-8"))


def write(path, s):
    path.write_text(s.rstrip() + "\n", encoding="utf-8", newline="\n")


def lines(path):
    with path.open(encoding="utf-8") as f:
        for line in f:
            yield json.loads(line)


def emit(path, rows):
    with path.open("w", encoding="utf-8", newline="\n") as f:
        for row in rows:
            f.write(pack(row) + "\n")


def digest(path, name="sha256"):
    with path.open("rb") as f:
        return hashlib.file_digest(f, name).hexdigest()


def sha(data):
    return hashlib.sha256(data).hexdigest()


def valid_url(url, api):
    if api:
        return url.startswith(API + "?")
    return bool(
        re.fullmatch(
            r"https://patchwiki\.biligame\.com/images/cq/[0-9a-f]/[0-9a-f]{2}/[a-z0-9]{20,40}\.[a-zA-Z0-9]{1,8}",
            url,
        )
    )


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise ValueError("站点重定向，请检查接口地址。")


class Denied(Exception):
    pass


class Retry(Exception):
    pass


class Missing(Exception):
    pass


class Fetch:
    def __init__(self, interval=6.0):
        self.interval = interval
        self.last = 0
        self.client = urllib.request.build_opener(
            NoRedirect(), urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar())
        )
        self.calls = 0

    def request(self, url, api=False, retries=4, cap=80 * 1024**2):
        require(valid_url(url, api), "不接受该网址 " + str(url)[:100])
        for n in range(retries + 1):
            time.sleep(max(0, self.last + self.interval - time.monotonic()))
            self.last = time.monotonic()
            self.calls += 1
            pause = 0
            try:
                headers = {
                    "User-Agent": AGENT,
                    "Accept": "application/json" if api else "*/*",
                    "Accept-Encoding": "gzip" if api else "identity",
                }
                req = urllib.request.Request(url, headers=headers)
                with self.client.open(req, timeout=55) as r:
                    if r.status != 200:
                        raise Retry("status " + str(r.status))
                    body = r.read(cap + 1)
                    if len(body) > cap:
                        raise ValueError("response exceeds size cap")
                    if r.headers.get("Content-Encoding", "").lower() == "gzip":
                        body = gzip.decompress(body)
                    if not api:
                        return body
                    if not body.lstrip().startswith(b"{"):
                        raise Retry("Non-JSON response " + r.headers.get_content_type())
                    d = json.loads(body)
                    if "error" in d:
                        code = d["error"].get("code")
                        if code in (
                            "maxlag",
                            "readonly",
                            "ratelimited",
                            "internal_api_error_DBQueryError",
                            "internal_api_error_DBConnectionError",
                        ):
                            raise Retry("API " + code)
                        raise ValueError("API " + str(d["error"])[:360])
                    if d.get("warnings"):
                        raise ValueError("API warning " + str(d["warnings"])[:350])
                    if "query" not in d and "batchcomplete" not in d:
                        raise ValueError("Unexpected API response " + str(list(d.keys())))
                    return d
            except urllib.error.HTTPError as exc:
                if exc.code in (401, 403, 451, 567):
                    raise Denied(
                        f"HTTP {exc.code} on {urllib.parse.urlsplit(url).hostname}"
                    ) from exc
                if exc.code in (404, 410):
                    raise Missing("HTTP " + str(exc.code)) from exc
                if exc.code in (400, 405, 413, 414):
                    raise ValueError("HTTP " + str(exc.code)) from exc
                retry = exc.headers.get("retry-after", "")
                if retry.isdigit():
                    pause = max(0, int(retry))
                if exc.code == 429:
                    pause = max(90, pause)
                why = "HTTP " + str(exc.code)
            except (
                Retry,
                OSError,
                EOFError,
                TimeoutError,
                json.JSONDecodeError,
                urllib.error.URLError,
            ) as exc:
                why = repr(exc)[:200]
            if n == retries:
                raise Retry(why)
            wait = max(pause, min(600, 6 * (2**n)))
            log("backoff", why, wait, "s", urllib.parse.urlsplit(url).hostname)
            time.sleep(wait)

    def query(self, **fields):
        params = {
            "action": "query",
            "format": "json",
            "formatversion": 2,
            "maxlag": 5,
            "curtimestamp": 1,
        }
        params.update(fields)
        return self.request(API + "?" + urllib.parse.urlencode(params), api=True)


# Include root-relative links used by local stylesheets, without converting external wiki paths.
MEDIA_PATH = re.compile(
    r"(?:patchwiki\.biligame\.com|(?<![\w./-]))(/images/cq/[0-9a-f]/[0-9a-f]{2}/[a-z0-9]{20,40}\.(?:png|jpe?g|gif|pdf))",
    re.IGNORECASE,
)


def cq_media_urls(source):
    for match in MEDIA_PATH.finditer(source):
        yield "https://patchwiki.biligame.com" + match.group(1)
