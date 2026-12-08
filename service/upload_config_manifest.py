"""
Uploads coval-taxonomies.json (written by taxonomy_manifest.py) to a Vercel Global Config (Edge Config) store, so
callers can check the bundled taxonomies without starting a sandbox. CI only; not part of the image.

Writes one key per name given with --key-suffix, plus one for the image version, in a single all-or-nothing PATCH:

    <TAXONOMY_KEY_PREFIX><version>   e.g. coval-taxonomies-0_2_0   (dots become "_": keys allow [A-Za-z0-9_-])
    <TAXONOMY_KEY_PREFIX><suffix>    e.g. coval-taxonomies-qa

Each value is a JSON string: the manifest file's exact bytes, gzip-compressed (no timestamp, so the same manifest
always gives the same string) and base64-encoded. To read it back:

    JSON.parse(zlib.gunzipSync(Buffer.from(value, "base64")).toString("utf8"))        (Node)
    json.loads(gzip.decompress(base64.b64decode(value)))                              (Python)

Environment:
    VERCEL_CONFIG_STORE          Store ID (ecfg_...) or the store's connection string; only the ID is used.
    TAXONOMY_KEY_PREFIX          Prefix for the keys; letters, digits, "_" and "-" only.
    VERCEL_TOKEN                 Vercel access token allowed to write to the store. The connection string's token is
                                 read-only and can't be used.
    VERCEL_TEAM_ID               Team that owns the store (optional for a personal account).
    VERCEL_API_URL               API base URL, default https://api.vercel.com (for testing).

    python service/upload_config_manifest.py --manifest coval-taxonomies.json --key-suffix qa [--dry-run]
    python service/upload_config_manifest.py --check

--check proves the token can write to the store before the image is built: it upserts one key, PREFLIGHT_KEY
(outside TAXONOMY_KEY_PREFIX, so callers never read it), holding the time of the check and the CI run.
"""
from __future__ import annotations

import argparse
import base64
import gzip
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

KEY_PATTERN = re.compile(r"^[A-Za-z0-9_-]{1,256}$")
STORE_ID_PATTERN = re.compile(r"ecfg_[A-Za-z0-9]+")
STORE_LIMIT_BYTES = 1024 * 1024  # whole store, all keys and values


class UploadError(Exception):
    pass


def encode(raw: bytes) -> str:
    return base64.b64encode(gzip.compress(raw, compresslevel=9, mtime=0)).decode("ascii")


def key_part(value: str) -> str:
    return re.sub(r"[^A-Za-z0-9_-]", "_", value)


def build_items(manifest_path: Path, prefix: str, suffixes: list[str],
                version_key: bool = True) -> tuple[list[dict], int]:
    raw = manifest_path.read_bytes()
    manifest = json.loads(raw)
    version = manifest.get("build", {}).get("version")
    if not version or version == "dev":
        raise UploadError(f"{manifest_path} has no image version (build.version); generate it with --version.")
    value = encode(raw)
    if gzip.decompress(base64.b64decode(value)) != raw:
        raise UploadError("Encoded value doesn't decode back to the manifest.")

    keys = ([prefix + key_part(version)] if version_key else []) + [prefix + key_part(s) for s in suffixes]
    if not keys:
        raise UploadError("No keys to write: give --key-suffix when using --no-version-key.")
    for key in keys:
        if not KEY_PATTERN.match(key):
            raise UploadError(f"Invalid key {key!r}: use letters, digits, '_' and '-' only, up to 256 characters.")
    keys = list(dict.fromkeys(keys))
    size = sum(len(k) + len(json.dumps(value)) for k in keys)
    if size >= STORE_LIMIT_BYTES:
        raise UploadError(f"{size:,} bytes would exceed the store's 1 MB limit on their own.")
    return [{"operation": "upsert", "key": key, "value": value} for key in keys], size


def store_id(config_store: str) -> str:
    match = STORE_ID_PATTERN.search(config_store)
    if not match:
        raise UploadError("VERCEL_CONFIG_STORE must be a store ID (ecfg_...) or a connection string containing one.")
    return match.group(0)


def patch(api_url: str, store: str, team_id: str, token: str, items: list[dict]) -> None:
    url = f"{api_url.rstrip('/')}/v1/global-config/{store}/items"
    if team_id:
        url += "?" + urllib.parse.urlencode({"teamId": team_id})
    request = urllib.request.Request(
        url,
        data=json.dumps({"items": items}).encode("utf-8"),
        method="PATCH",
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(request, timeout=60) as response:
            body = response.read().decode("utf-8", "replace")
            status = response.status
    except urllib.error.HTTPError as exc:
        raise UploadError(f"Vercel API returned {exc.code}: {exc.read().decode('utf-8', 'replace')[:2000]}") from exc
    except urllib.error.URLError as exc:
        raise UploadError(f"Vercel API request failed: {exc.reason}") from exc
    if status != 200:
        raise UploadError(f"Vercel API returned {status}: {body[:2000]}")


PREFLIGHT_KEY = "ci-preflight"


def check(api_url: str, store: str, team_id: str, token: str, prefix: str) -> str:
    if PREFLIGHT_KEY.startswith(prefix):
        raise UploadError(f"TAXONOMY_KEY_PREFIX {prefix!r} would cover the check key {PREFLIGHT_KEY!r}.")
    value = {"checkedAt": datetime.now(timezone.utc).isoformat(timespec="seconds"),
             "run": f"{os.environ.get('GITHUB_SERVER_URL', '')}/{os.environ.get('GITHUB_REPOSITORY', '')}"
                    f"/actions/runs/{os.environ.get('GITHUB_RUN_ID', 'local')}"}
    patch(api_url, store, team_id, token, [{"operation": "upsert", "key": PREFLIGHT_KEY, "value": value}])
    return f"config store: write access to {store} confirmed (upserted {PREFLIGHT_KEY})"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--check", action="store_true",
                        help="Only prove write access to the store (upserts the check key), then exit.")
    parser.add_argument("--manifest", type=Path, help="coval-taxonomies.json to upload.")
    parser.add_argument("--key-suffix", action="append", default=[],
                        help="Extra key to write besides the version, e.g. qa. Repeatable.")
    parser.add_argument("--no-version-key", action="store_true",
                        help="Write only the --key-suffix keys, not <prefix><version> (e.g. for a local test).")
    parser.add_argument("--dry-run", action="store_true", help="Check inputs and print the keys; send nothing.")
    args = parser.parse_args()

    prefix = os.environ.get("TAXONOMY_KEY_PREFIX", "").strip()
    config_store = os.environ.get("VERCEL_CONFIG_STORE", "").strip()
    token = os.environ.get("VERCEL_TOKEN", "").strip()
    try:
        if not prefix:
            raise UploadError("TAXONOMY_KEY_PREFIX is not set.")
        if args.check:
            if not config_store:
                raise UploadError("VERCEL_CONFIG_STORE is not set.")
            if not token:
                raise UploadError("VERCEL_TOKEN is not set.")
            print(check(os.environ.get("VERCEL_API_URL") or "https://api.vercel.com", store_id(config_store),
                        os.environ.get("VERCEL_TEAM_ID", "").strip(), token, prefix))
            return 0
        if not args.manifest:
            raise UploadError("--manifest is required (unless --check).")
        items, size = build_items(args.manifest, prefix, args.key_suffix, not args.no_version_key)
        keys = ", ".join(item["key"] for item in items)
        if args.dry_run:
            print(f"Dry run: would upsert {keys} ({size:,} bytes).")
            return 0
        if not config_store:
            raise UploadError("VERCEL_CONFIG_STORE is not set.")
        if not token:
            raise UploadError("VERCEL_TOKEN is not set.")
        store = store_id(config_store)
        patch(os.environ.get("VERCEL_API_URL") or "https://api.vercel.com", store,
              os.environ.get("VERCEL_TEAM_ID", "").strip(), token, items)
    except (UploadError, OSError, ValueError) as exc:
        print(f"upload_config_manifest: {exc}", file=sys.stderr)
        return 1
    print(f"Upserted {keys} in {store} ({size:,} bytes).")
    return 0


if __name__ == "__main__":
    sys.exit(main())
