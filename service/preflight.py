"""
Access checks run at the start of the sandbox image workflow (.github/workflows/sandbox-image.yml), so a missing or
expired credential fails the run in seconds rather than after an hour of warm-up and build.

    python3 service/preflight.py registry vcr.vercel.com/<team>/<project>/<repository>
        Needs a `docker login` to the registry first (vercel/vcr-action/login). Proves push rights on that exact
        repository by opening a blob upload session (the registry grants it only with push access) and cancelling
        it. Nothing is written to the repository.

    python3 service/preflight.py publishers
        Fetches one entry point per publisher host in cache_entrypoints.json over https://, with the CA bundle the
        warm-up uses. Run before a warm-up (cache miss) only.

The config store check is upload_config_manifest.py --check (it runs with the store token, in its own job).
Standard library only. Exits non-zero, with the reason, on any failure.
"""
from __future__ import annotations

import json
import re
import ssl
import sys
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

TIMEOUT_SECONDS = 30
USER_AGENT = "taxonomy-cache-warmer/1.0"


class CheckError(Exception):
    pass


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def _open(request: urllib.request.Request) -> tuple[int, dict[str, str], bytes]:
    opener = urllib.request.build_opener(_NoRedirect)
    try:
        with opener.open(request, timeout=TIMEOUT_SECONDS) as response:
            return response.status, dict(response.headers), response.read()
    except urllib.error.HTTPError as exc:
        return exc.code, dict(exc.headers), exc.read()
    except urllib.error.URLError as exc:
        raise CheckError(f"{request.full_url}: {exc.reason}") from exc


def _docker_credentials(registry: str) -> str:
    """The base64 user:password `docker login` stored for registry."""
    config = Path.home() / ".docker" / "config.json"
    try:
        auths = json.loads(config.read_text(encoding="utf-8")).get("auths", {})
    except (OSError, ValueError) as exc:
        raise CheckError(f"no docker login found ({config}: {exc})") from exc
    for key in (registry, f"https://{registry}", f"https://{registry}/v1/"):
        if auths.get(key, {}).get("auth"):
            return auths[key]["auth"]
    raise CheckError(f"no docker login for {registry} in {config} (credential helpers are not supported here)")


def _bearer_token(challenge: str, basic: str, repository: str) -> str:
    """Exchange the login for a token scoped to push on repository (Docker registry token authentication)."""
    params = dict(re.findall(r'(\w+)="([^"]*)"', challenge))
    if "realm" not in params:
        raise CheckError(f"registry sent an authentication challenge without a realm: {challenge}")
    query = {"scope": f"repository:{repository}:push,pull"}
    if "service" in params:
        query["service"] = params["service"]
    request = urllib.request.Request(f"{params['realm']}?{urllib.parse.urlencode(query)}",
                                     headers={"Authorization": f"Basic {basic}"})
    status, _, body = _open(request)
    if status != 200:
        raise CheckError(f"registry refused a push token for {repository}: HTTP {status} {body[:500]!r}")
    data = json.loads(body)
    token = data.get("token") or data.get("access_token")
    if not token:
        raise CheckError(f"registry token response had no token: {body[:500]!r}")
    return token


def check_registry(image: str) -> str:
    registry, _, repository = image.partition("/")
    if not repository:
        raise CheckError(f"expected <registry>/<repository>, got {image!r}")
    basic = _docker_credentials(registry)
    upload_url = f"https://{registry}/v2/{repository}/blobs/uploads/"

    # No body and no Content-Type, as Docker sends it: urllib would add an x-www-form-urlencoded Content-Type to
    # any data (even b""), which VCR rejects with 415. http.client sends Content-Length: 0 for a bodiless POST.
    def open_upload(authorization: str):
        return _open(urllib.request.Request(upload_url, method="POST", headers={"Authorization": authorization}))

    authorization = f"Basic {basic}"
    status, headers, body = open_upload(authorization)
    challenge = headers.get("WWW-Authenticate") or headers.get("Www-Authenticate") or ""
    if status == 401 and challenge.lower().startswith("bearer"):
        authorization = f"Bearer {_bearer_token(challenge, basic, repository)}"
        status, headers, body = open_upload(authorization)
    if status != 202:
        raise CheckError(f"no push access to {image}: opening an upload returned HTTP {status} {body[:500]!r}")

    location = headers.get("Location")
    if location:  # cancel the empty upload session; the registry discards it on its own otherwise
        _open(urllib.request.Request(urllib.parse.urljoin(upload_url, location), method="DELETE",
                                     headers={"Authorization": authorization}))
    return f"registry: push access to {image} confirmed"


def check_publishers() -> str:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from arelle_cache import _ca_bundle, load_manifest

    first_per_host: dict[str, str] = {}
    for regime in load_manifest().values():
        for url in regime["entryPoints"]:
            host = urllib.parse.urlsplit(url).netloc
            first_per_host.setdefault(host, "https://" + url.split("://", 1)[1])
    with tempfile.TemporaryDirectory() as work:
        context = ssl.create_default_context(cafile=str(_ca_bundle(Path(work))))
        failures, lines = [], []
        for host, url in sorted(first_per_host.items()):
            request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
            try:
                with urllib.request.urlopen(request, timeout=TIMEOUT_SECONDS, context=context) as response:
                    lines.append(f"  {host}: HTTP {response.status}")
            except urllib.error.HTTPError as exc:
                failures.append(f"  {host}: HTTP {exc.code} for {url}")
            except (urllib.error.URLError, OSError) as exc:
                failures.append(f"  {host}: {getattr(exc, 'reason', exc)} for {url}")
    if failures:
        raise CheckError("publishers unreachable:\n" + "\n".join(failures + lines))
    return "publishers: all reachable\n" + "\n".join(lines)


def main() -> int:
    if len(sys.argv) < 2 or sys.argv[1] not in ("registry", "publishers"):
        print(__doc__, file=sys.stderr)
        return 2
    try:
        if sys.argv[1] == "registry":
            if len(sys.argv) != 3:
                raise CheckError("usage: preflight.py registry <registry>/<repository>")
            print(check_registry(sys.argv[2]))
        else:
            print(check_publishers())
    except CheckError as exc:
        print(f"PREFLIGHT FAILED: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
