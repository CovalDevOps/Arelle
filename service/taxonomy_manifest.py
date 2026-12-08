"""
Writes coval-taxonomies.json: the taxonomies bundled in the sandbox image, in a compact form that callers can check
without starting a sandbox (e.g. "is this filing's taxonomy supported?").

Built only from files the image build has already checked:
  - the cache manifest written by warm_cache.py (checked against service/taxonomy-cache.lock.json), which says
    which regimes were warmed into the image, and
  - service/cache_entrypoints.json, which lists each regime's entry points.
It refuses to write anything if the two disagree (entry point list changed since the warm-up, or a regime missing).

    python service/taxonomy_manifest.py --cache-manifest .tmp/taxonomy/cache-manifest.json \
        --out .tmp/coval-taxonomies.json [--version 0.2.0 --git-sha <sha>]

Output (JSON, keys in this order):
    schemaVersion     2; bumped on any incompatible change to this layout (2: disclosureSystems and each regime's
                      disclosureSystem removed, as the service no longer validates filings).
    build             version, git_sha, taxonomy_cache_manifest_sha256: the same fields and values as the image's
                      /app/BUILD_INFO.json (returned by GET /health as "build"), so the file can be matched to an
                      image.
    generated         UTC time this file was written.
    regimes           { <regime>: { "entryPoints": [url, ...] } } for every regime bundled. entryPoints are the
                      taxonomy entry points (schemas and linkbases) loaded into the cache; Arelle cached each one's
                      full DTS with it.
    registries        XBRL International registry entry points (units, data types, roles) that filings import
                      directly. Not a filing regime.
    cache             files and bytes in the bundled taxonomy cache.
    urlMatching       How to compare URLs against entryPoints (see URL_MATCHING).
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

from arelle_cache import MANIFEST_FILE, load_manifest, manifest_digest

SCHEMA_VERSION = 2
REGISTRIES = "registries"
URL_MATCHING = (
    "Compare without the URL scheme: the server runs with --httpsRedirectCache, so http:// and https:// references "
    "to the same file resolve to the same cached copy."
)


class ManifestError(Exception):
    pass


def build_manifest(cache_manifest_path: Path, entrypoints_path: Path, version: str, git_sha: str) -> dict:
    cache_manifest_bytes = cache_manifest_path.read_bytes()
    cache_manifest = json.loads(cache_manifest_bytes)
    regimes = load_manifest(entrypoints_path)

    expected = manifest_digest(entrypoints_path)
    if cache_manifest.get("entrypointsSha256") != expected:
        raise ManifestError(
            f"{cache_manifest_path} was warmed from a different entry point list than {entrypoints_path} "
            f"({cache_manifest.get('entrypointsSha256')} vs {expected}). Re-run service/warm_cache.py."
        )
    warmed = cache_manifest.get("regimes", {})
    if set(warmed) != set(regimes):
        raise ManifestError(
            f"Regimes in the cache ({', '.join(sorted(warmed))}) differ from {entrypoints_path} "
            f"({', '.join(sorted(regimes))}). A partial warm-up (--regime) can't be published."
        )

    out_regimes: dict[str, dict] = {}
    for name in sorted(regimes):
        regime = regimes[name]
        entry_points = sorted(set(regime["entryPoints"]))
        if warmed[name].get("entryPoints") != len(regime["entryPoints"]):
            raise ManifestError(
                f"Regime {name}: cache manifest records {warmed[name].get('entryPoints')} entry points, "
                f"{entrypoints_path} lists {len(regime['entryPoints'])}."
            )
        if name == REGISTRIES:
            continue
        out_regimes[name] = {"entryPoints": entry_points}

    return {
        "schemaVersion": SCHEMA_VERSION,
        "build": {
            "version": version,
            "git_sha": git_sha,
            # Same value the build passes to the image as TAXONOMY_CACHE_SHA256.
            "taxonomy_cache_manifest_sha256": hashlib.sha256(cache_manifest_bytes).hexdigest(),
        },
        "generated": datetime.now(timezone.utc).replace(microsecond=0).isoformat(),
        "regimes": out_regimes,
        "registries": sorted(set(regimes.get(REGISTRIES, {}).get("entryPoints", []))),
        "cache": {"files": cache_manifest["files"], "bytes": cache_manifest["bytes"]},
        "urlMatching": URL_MATCHING,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--cache-manifest", type=Path, required=True,
                        help="cache-manifest.json written by warm_cache.py for the image's taxonomy cache.")
    parser.add_argument("--entrypoints", type=Path, default=MANIFEST_FILE,
                        help="Entry point list (default: service/cache_entrypoints.json).")
    parser.add_argument("--out", type=Path, required=True, help="Where to write coval-taxonomies.json.")
    parser.add_argument("--version", default="dev", help="Image version (service/VERSION).")
    parser.add_argument("--git-sha", default="unknown", help="Commit the image is built from.")
    parser.add_argument("--indent", type=int, help="Pretty-print with this indent (default: compact).")
    args = parser.parse_args()

    try:
        manifest = build_manifest(args.cache_manifest, args.entrypoints, args.version, args.git_sha)
    except (ManifestError, OSError, ValueError, KeyError) as exc:
        print(f"taxonomy_manifest: {exc}", file=sys.stderr)
        return 1

    separators = None if args.indent is not None else (",", ":")
    text = json.dumps(manifest, ensure_ascii=False, indent=args.indent, separators=separators) + "\n"
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(text, encoding="utf-8")
    entry_points = sum(len(r["entryPoints"]) for r in manifest["regimes"].values())
    print(f"Wrote {args.out} ({len(text.encode('utf-8')):,} bytes): {len(manifest['regimes'])} regimes "
          f"({', '.join(manifest['regimes'])}), {entry_points} entry points, "
          f"{len(manifest['registries'])} registry entry points.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
