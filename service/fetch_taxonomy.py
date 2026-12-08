"""
Fetch taxonomy files into an Arelle web cache directory in parallel, for warm_cache.py.

Arelle's own online load finds and downloads a taxonomy one file at a time over a new connection each time, so an
NT release (about 27,000 files) takes hours. This module does the same discovery itself, many files at once.

Starting from the entry points, every file is parsed for the references XBRL discovery follows (schema imports and
includes, linkbaseRef, roleRef, arcroleRef, locators, xsi:schemaLocation). Each file referenced is fetched, in
parallel, then parsed in turn, until nothing new turns up. For an NT release this finds exactly the files Arelle's
own offline load opens (26,958 for NT21, checked 7 December 2026).

Files go where Arelle's web cache expects them (<cache>/<scheme>/<host>/<path>), so Arelle loads them offline.
This module only fills the cache: warm_cache.py then loads every entry point offline with Arelle, and any file
Arelle needs that this discovery missed fails the warm-up.

Fetching:
  - http:// URLs are fetched over https:// first (the publishers redirect http to https, costing a round trip
    per file), then over http:// if that fails. Files are always stored under the scheme the reference used, as
    Arelle looks them up that way. (All 193 http:// files pinned before 7 December 2026 matched their https://
    copies byte for byte; the pin list check in warm_cache.py catches any that ever differ.)
  - Connections are kept open and reused, one per worker thread and host; at most --per-host requests run at
    once against one host.
  - 429, 5xx and dropped connections are retried with back-off. Any other failure is reported, not retried.
  - A file already in the cache is not fetched again.
  - Uses only the standard library and lxml (already an Arelle requirement).
"""
from __future__ import annotations

import http.client
import os
import posixpath
import queue
import random
import ssl
import sys
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urljoin, urlsplit

from lxml import etree

USER_AGENT = "taxonomy-cache-warmer/1.0"
TIMEOUT_SECONDS = 60
MAX_REDIRECTS = 5
MAX_ATTEMPTS = 5
RETRY_STATUSES = {429, 500, 502, 503, 504}

XLINK = "http://www.w3.org/1999/xlink"
XSD = "http://www.w3.org/2001/XMLSchema"
XSI = "http://www.w3.org/2001/XMLSchema-instance"
XLINK_HREF = f"{{{XLINK}}}href"
XLINK_TYPE = f"{{{XLINK}}}type"
XSI_SCHEMA_LOCATION = f"{{{XSI}}}schemaLocation"
SCHEMA_LOCATION_TAGS = {f"{{{XSD}}}import", f"{{{XSD}}}include", f"{{{XSD}}}redefine"}
# xlink:type values whose href points at another document: linkbaseRef, roleRef, arcroleRef (simple) and locators.
HREF_TYPES = {"simple", "locator"}


def _arelle_web_cache():
    """Arelle's own URL <-> cache path functions, so paths match exactly what Arelle reads offline."""
    app_dir = str(Path(os.environ.get("ARELLE_APP_DIR", Path(__file__).resolve().parent.parent)))
    if app_dir not in sys.path:
        sys.path.append(app_dir)
    from arelle.WebCache import WebCache

    import regex

    # The two patterns WebCache.__init__ sets on Linux and macOS; the methods need nothing else from the instance.
    ns = SimpleNamespace(encodeFileChars=regex.compile(r"[:^]"), decodeFileChars=regex.compile(r"\^[0-9]{3}"))
    ns.encodeForFilename = lambda part: WebCache.encodeForFilename(ns, part)
    return WebCache, ns


def url_to_path(url: str) -> str:
    """Cache-relative path (POSIX) for a URL, e.g. https/www.xbrl.org/2003/xbrl-instance-2003-12-31.xsd."""
    web_cache, ns = _CACHE_FUNCS
    return web_cache.urlToCacheFilepath(ns, url, cacheDir="", useRedirectFallback=False).lstrip(os.sep).replace(
        os.sep, "/")


def path_to_url(path: str) -> str:
    """URL for a cache-relative path; the inverse of url_to_path."""
    web_cache, ns = _CACHE_FUNCS
    return web_cache.cacheFilepathToUrl(ns, os.sep + path.replace("/", os.sep), cacheDir="")


_CACHE_FUNCS = None


def _init_cache_funcs() -> None:
    global _CACHE_FUNCS
    if _CACHE_FUNCS is None:
        _CACHE_FUNCS = _arelle_web_cache()


def references(content: bytes, url: str) -> set[str]:
    """Absolute http(s) URLs (without fragments) of the documents this XML document makes part of the DTS."""
    try:
        root = etree.fromstring(content, parser=etree.XMLParser(resolve_entities=False, no_network=True,
                                                                huge_tree=True))
    except etree.XMLSyntaxError:
        return set()
    found = []
    for element in root.iter(tag=etree.Element):
        if element.tag in SCHEMA_LOCATION_TAGS:
            found.append(element.get("schemaLocation"))
        if element.get(XLINK_TYPE) in HREF_TYPES:
            found.append(element.get(XLINK_HREF))
        schema_location = element.get(XSI_SCHEMA_LOCATION)
        if schema_location:
            found += schema_location.split()[1::2]  # namespace, location pairs
    result = set()
    for ref in found:
        if not ref:
            continue
        absolute = urljoin(url, ref.strip()).partition("#")[0]
        if absolute.startswith(("http://", "https://")):
            result.add(_normalise(absolute))
    return result


def _normalise(url: str) -> str:
    """Collapse ./ and ../ segments, as Arelle does before looking a URL up."""
    parts = urlsplit(url)
    path = posixpath.normpath(parts.path) if parts.path else "/"
    if parts.path.endswith("/") and not path.endswith("/"):
        path += "/"
    return f"{parts.scheme}://{parts.netloc}{path}" + (f"?{parts.query}" if parts.query else "")


class FetchError(Exception):
    pass


class Fetcher:
    """HTTP GET with one persistent connection per (thread, scheme, host) and a cap on requests per host."""

    def __init__(self, ssl_context: ssl.SSLContext, per_host: int):
        self._ssl = ssl_context
        self._per_host = per_host
        self._local = threading.local()
        self._host_limits: dict[str, threading.Semaphore] = {}
        self._lock = threading.Lock()
        self.requests = 0
        self.retries = 0

    def _limit(self, host: str) -> threading.Semaphore:
        with self._lock:
            if host not in self._host_limits:
                self._host_limits[host] = threading.BoundedSemaphore(self._per_host)
            return self._host_limits[host]

    def _connection(self, scheme: str, netloc: str) -> http.client.HTTPConnection:
        conns = self._local.__dict__.setdefault("conns", {})
        key = (scheme, netloc)
        if key not in conns:
            if scheme == "https":
                conns[key] = http.client.HTTPSConnection(netloc, timeout=TIMEOUT_SECONDS, context=self._ssl)
            else:
                conns[key] = http.client.HTTPConnection(netloc, timeout=TIMEOUT_SECONDS)
        return conns[key]

    def _drop(self, scheme: str, netloc: str) -> None:
        conn = self._local.__dict__.get("conns", {}).pop((scheme, netloc), None)
        if conn is not None:
            conn.close()

    def get(self, url: str) -> bytes:
        for _ in range(MAX_REDIRECTS + 1):
            status, location, body = self._get_once(url)
            if status == 200:
                return body
            if status in (301, 302, 303, 307, 308) and location:
                url = urljoin(url, location)
                continue
            raise FetchError(f"HTTP {status} for {url}")
        raise FetchError(f"too many redirects for {url}")

    def _get_once(self, url: str) -> tuple[int, str | None, bytes]:
        parts = urlsplit(url)
        target = (parts.path or "/") + (f"?{parts.query}" if parts.query else "")
        last_error: Exception | None = None
        for attempt in range(MAX_ATTEMPTS):
            if attempt:
                with self._lock:
                    self.retries += 1
                time.sleep(min(30.0, 0.5 * 2 ** attempt) * (0.5 + random.random()))
            with self._limit(parts.netloc):
                conn = self._connection(parts.scheme, parts.netloc)
                try:
                    with self._lock:
                        self.requests += 1
                    conn.request("GET", target, headers={"User-Agent": USER_AGENT, "Accept-Encoding": "identity"})
                    response = conn.getresponse()
                    body = response.read()
                except (OSError, http.client.HTTPException) as error:
                    # Includes a server closing an idle kept-alive connection: reconnect and retry.
                    self._drop(parts.scheme, parts.netloc)
                    last_error = error
                    continue
            if response.getheader("Connection", "").lower() == "close":
                self._drop(parts.scheme, parts.netloc)
            if response.status in RETRY_STATUSES:
                last_error = FetchError(f"HTTP {response.status} for {url}")
                continue
            return response.status, response.getheader("Location"), body
        raise FetchError(f"{url}: {last_error}")


def _looks_like_html(body: bytes) -> bool:
    head = body[:512].lstrip().lower()
    return head.startswith(b"<!doctype html") or head.startswith(b"<html")


@dataclass
class FetchResult:
    files: set[str] = field(default_factory=set)  # cache-relative paths of every file in the discovered set
    fetched: int = 0
    reused: int = 0
    bytes_fetched: int = 0
    requests: int = 0
    retries: int = 0
    seconds: float = 0.0
    failures: dict[str, str] = field(default_factory=dict)  # URL -> reason

    @property
    def ok(self) -> bool:
        return not self.failures


def fetch(entry_points: list[str], cache_dir: Path, workers: int = 48, per_host: int = 16,
          ca_bundle: Path | None = None, progress: bool = True) -> FetchResult:
    """Fill cache_dir with every file discovered from entry_points."""
    _init_cache_funcs()
    ssl_context = ssl.create_default_context(cafile=str(ca_bundle) if ca_bundle else None)
    fetcher = Fetcher(ssl_context, per_host)
    result = FetchResult()
    result_lock = threading.Lock()
    started = time.monotonic()

    def store(path: str, body: bytes) -> None:
        target = cache_dir / path
        target.parent.mkdir(parents=True, exist_ok=True)
        temp = target.with_name(f".{target.name}.{threading.get_ident()}.part")
        temp.write_bytes(body)
        os.replace(temp, target)

    def obtain(url: str) -> bytes:
        """The file's content, from the cache if it is already there, otherwise fetched."""
        path = url_to_path(url)
        target = cache_dir / path
        if target.is_file():
            with result_lock:
                result.reused += 1
            return target.read_bytes()
        candidates = [url]
        if url.startswith("http://"):
            candidates.insert(0, "https://" + url[len("http://"):])
        body, problems = None, []
        for candidate in candidates:
            try:
                fetched = fetcher.get(candidate)
            except FetchError as error:
                problems.append(str(error))
                continue
            if _looks_like_html(fetched):
                problems.append(f"{candidate} returned an HTML page")
                continue
            body = fetched
            break
        if body is None:
            raise FetchError("; ".join(problems))
        store(path, body)
        with result_lock:
            result.fetched += 1
            result.bytes_fetched += len(body)
        return body

    def visit(url: str) -> set[str]:
        body = obtain(url)
        with result_lock:
            result.files.add(url_to_path(url))
        return references(body, url)

    # A fixed set of worker threads on one queue: discovery queues hundreds of thousands of URLs at once, which
    # one future per URL (and waiting on them all) turns into a CPU-bound loop.
    seen: set[str] = set()
    work: queue.Queue[str | None] = queue.Queue()

    def enqueue(urls) -> None:
        with result_lock:
            new = [u for u in urls if u not in seen]
            seen.update(new)
        for u in new:
            work.put(u)

    def worker() -> None:
        while True:
            url = work.get()
            if url is None:
                work.task_done()
                return
            try:
                enqueue(visit(url))
            except FetchError as error:
                with result_lock:
                    result.failures[url] = str(error)
            except Exception as error:  # a bug here must fail the run, not hang it
                with result_lock:
                    result.failures[url] = f"{type(error).__name__}: {error}"
            finally:
                work.task_done()

    def report_progress(stop: threading.Event) -> None:
        while not stop.wait(30):
            print(f"  {len(result.files)} files discovered, {work.qsize()} queued, {result.fetched} fetched, "
                  f"{fetcher.retries} retries, {time.monotonic() - started:.0f} s", flush=True)

    threads = [threading.Thread(target=worker, daemon=True) for _ in range(workers)]
    for thread in threads:
        thread.start()
    stop = threading.Event()
    if progress:
        threading.Thread(target=report_progress, args=(stop,), daemon=True).start()
    enqueue(dict.fromkeys(_normalise(u) for u in entry_points))
    work.join()
    stop.set()
    for _ in threads:
        work.put(None)
    for thread in threads:
        thread.join()

    result.requests, result.retries = fetcher.requests, fetcher.retries
    result.seconds = time.monotonic() - started
    return result


def main() -> int:
    """Stand-alone use, for trying discovery on a few entry points: fetch_taxonomy.py <cache dir> <url>..."""
    import argparse

    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("cache_dir", type=Path)
    parser.add_argument("entry_points", nargs="+")
    parser.add_argument("--workers", type=int, default=48)
    parser.add_argument("--per-host", type=int, default=16)
    args = parser.parse_args()
    result = fetch(args.entry_points, args.cache_dir, workers=args.workers, per_host=args.per_host)
    print(f"{len(result.files)} files, {result.fetched} fetched ({result.bytes_fetched / 1e6:.1f} MB), "
          f"{result.reused} reused, {result.requests} requests, {result.retries} retries, {result.seconds:.0f} s")
    for url, reason in sorted(result.failures.items())[:50]:
        print(f"  FAILED {url}: {reason}", file=sys.stderr)
    return 0 if result.ok else 1


if __name__ == "__main__":
    sys.exit(main())
