"""
Checks run inside the built sandbox image (CI runs it with `docker run --network none`; the post-push smoke
test runs it inside a real Vercel Sandbox):

1. Every file listed in the cache manifest is in the image with the recorded checksum.
2. Every regime's entry points load from the cache with Arelle offline, with no missing files.
3. The Arelle config directory (XDG_CONFIG_HOME) is writable.
4. The REST API (start_server.sh) starts, requires its token, has the stock Arelle routes switched off, and returns
   xBRL-JSON for an inline document against a cached taxonomy.

Exits non-zero on any failure.
"""
from __future__ import annotations

import hashlib
import json
import os
import secrets
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from arelle_cache import APP_DIR, load_entry_points, load_manifest, print_result

CACHE_DIR = Path(os.environ.get("ARELLE_CACHE_DIR", "/opt/arelle/cache"))
CACHE_MANIFEST = Path(os.environ.get("ARELLE_CACHE_MANIFEST", "/opt/arelle/cache-manifest.json"))

# A one-fact inline document against the cached NL 2025 taxonomy, for the API check.
API_SAMPLE = """<?xml version="1.0" encoding="UTF-8"?>
<html xmlns="http://www.w3.org/1999/xhtml" xmlns:ix="http://www.xbrl.org/2013/inlineXBRL"
 xmlns:xbrli="http://www.xbrl.org/2003/instance" xmlns:link="http://www.xbrl.org/2003/linkbase"
 xmlns:xlink="http://www.w3.org/1999/xlink" xmlns:iso4217="http://www.xbrl.org/2003/iso4217"
 xmlns:ixt="http://www.xbrl.org/inlineXBRL/transformation/2020-02-12"
 xmlns:bw2-titel9-cor="https://www.nltaxonomie.nl/bw2-titel9/2025-12-31/bw2-titel9-cor" xml:lang="en">
<head><title>API check</title></head><body><div style="display:none"><ix:header>
<ix:references><link:schemaRef xlink:type="simple"
 xlink:href="https://www.nltaxonomie.nl/kvk/2025-12-31/kvk-annual-report-nlgaap-ext.xsd"/></ix:references>
<ix:resources><xbrli:context id="c1"><xbrli:entity><xbrli:identifier scheme="http://www.kvk.nl/kvk-id">00000000</xbrli:identifier>
</xbrli:entity><xbrli:period><xbrli:startDate>2025-01-01</xbrli:startDate><xbrli:endDate>2025-12-31</xbrli:endDate>
</xbrli:period></xbrli:context><xbrli:unit id="EUR"><xbrli:measure>iso4217:EUR</xbrli:measure></xbrli:unit></ix:resources>
</ix:header></div><p><ix:nonFraction id="f1" name="bw2-titel9-cor:NetRevenue" contextRef="c1" unitRef="EUR"
 decimals="0" format="ixt:num-dot-decimal">1,000</ix:nonFraction></p></body></html>
"""


def check_cache_files() -> list[str]:
    report = json.loads(CACHE_MANIFEST.read_text(encoding="utf-8"))
    errors = []
    for entry in report["entries"]:
        path = CACHE_DIR / entry["path"]
        if not path.is_file():
            errors.append(f"missing cached file {path}")
        elif hashlib.sha256(path.read_bytes()).hexdigest() != entry["sha256"]:
            errors.append(f"checksum mismatch {path}")
    print(f"cache files: {report['files'] - len(errors)}/{report['files']} match the manifest", flush=True)
    return errors


def check_writable_config() -> list[str]:
    config_home = os.environ.get("XDG_CONFIG_HOME")
    if not config_home:
        return ["XDG_CONFIG_HOME is not set"]
    try:
        Path(config_home).mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=config_home):
            pass
    except OSError as exc:
        return [f"XDG_CONFIG_HOME {config_home} is not writable: {exc}"]
    return []


def _request(url: str, data: bytes | None = None, headers: dict[str, str] | None = None) -> tuple[int, bytes]:
    req = urllib.request.Request(url, data=data, headers=headers or {}, method="POST" if data is not None else "GET")
    try:
        with urllib.request.urlopen(req, timeout=300) as resp:
            return resp.status, resp.read()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read()


def check_api() -> list[str]:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    token = secrets.token_urlsafe(24)
    base = f"http://127.0.0.1:{port}"
    env = {**os.environ, "PORT": str(port), "COVAL_API_TOKEN": token}
    server = subprocess.Popen([str(APP_DIR / "service" / "start_server.sh")], env=env,
                              stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    errors: list[str] = []
    try:
        for _ in range(120):
            if server.poll() is not None:
                return [f"API server exited {server.returncode}: {(server.stdout.read() if server.stdout else '')[-2000:]}"]
            try:
                if _request(f"{base}/health")[0] == 200:
                    break
            except OSError:
                pass
            time.sleep(0.5)
        else:
            return ["API server did not answer /health within 60 s"]

        for path in ("/rest/configure?plugins=show", "/rest/stopWebServer", "/rest/xbrl/open?file=/etc/hostname"):
            if (status := _request(base + path)[0]) != 404:
                errors.append(f"API: stock route {path} returned {status}, expected 404")

        boundary = secrets.token_hex(16)
        body = (f"--{boundary}\r\nContent-Disposition: form-data; name=\"file\"; filename=\"check.xhtml\"\r\n"
                f"Content-Type: application/xhtml+xml\r\n\r\n{API_SAMPLE}\r\n--{boundary}--\r\n").encode("utf-8")
        headers = {"Content-Type": f"multipart/form-data; boundary={boundary}"}
        if (status := _request(f"{base}/v1/xbrl-json", body, headers)[0]) != 401:
            errors.append(f"API: request without token returned {status}, expected 401")
        status, raw = _request(f"{base}/v1/xbrl-json", body, {**headers, "Authorization": f"Bearer {token}"})
        result = json.loads(raw) if raw else {}
        facts = [f for r in result.get("reports", []) for f in r.get("facts", {}).values()]
        if status != 200 or result.get("errorCount") or [f["dimensions"].get("concept") for f in facts] != ["bw2-titel9-cor:NetRevenue"]:
            errors.append(f"API: unexpected xbrl-json result (HTTP {status}): {raw[:2000]!r}")
        print("API check: " + ("FAILED" if errors else "passed"), flush=True)
    finally:
        server.terminate()
        try:
            server.wait(timeout=10)
        except subprocess.TimeoutExpired:
            server.kill()
    return errors


def main() -> int:
    build_info = APP_DIR / "BUILD_INFO.json"
    if build_info.is_file():
        print(build_info.read_text(encoding="utf-8").strip())

    errors = check_cache_files() + check_writable_config() + check_api()
    regimes = load_manifest()
    # CPU-bound (each entry point parses its full DTS), so one Arelle process per regime in parallel.
    with ThreadPoolExecutor(max_workers=os.cpu_count() or 2) as pool:
        results = list(pool.map(
            lambda item: load_entry_points(item[0], item[1]["entryPoints"], CACHE_DIR, online=False),
            regimes.items()))
    for regime, result in zip(regimes, results):
        print_result(result)
        errors += [f"{regime}: {p}" for p in result.problems]
        if result.returncode != 0:
            errors.append(f"{regime}: arelleCmdLine exited {result.returncode}")

    for error in errors[:50]:
        print(f"ERROR {error}", file=sys.stderr)
    print("image verification " + ("FAILED" if errors else "passed"))
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main())
