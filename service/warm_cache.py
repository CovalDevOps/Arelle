"""
Fill Arelle's web cache for every regime in cache_entrypoints.json, for baking into the sandbox image, and
check the result against the committed file pin list (taxonomy-cache.lock.json).

Runs in CI before the image build (.github/workflows/sandbox-image.yml) and locally:

    .tmp/venv/bin/python service/warm_cache.py --dest .tmp/taxonomy/cache \\
        --report .tmp/taxonomy/cache-manifest.json --lock service/taxonomy-cache.lock.json

Two steps:
  1. fetch_taxonomy.py downloads every file the regimes' entry points reference into --dest, many at a time over
     reused connections. All 15 regimes (173,113 files) took 40 minutes at the defaults, measured 7 December 2026;
     Arelle's own online load took hours per NT release.
  2. Arelle loads every regime's entry points offline from --dest, in parallel (--jobs). Any file Arelle needs
     that the download missed fails the run, so the cache is complete exactly when this passes.
--report records the SHA-256 of every cached file.

--crawl uses Arelle's own online load instead (one file at a time per regime; hours for the NT releases), as a
fallback if the parallel download ever disagrees with Arelle.

With --lock, the run fails if the downloaded files differ from the pin list in any way (a publisher changed,
added or removed a file, or cache_entrypoints.json changed), and prints how to review and accept the change.
The pin list holds one SHA-256 per folder rather than per file (a full per-file list is about 36 MB); the report
is the per-file list. --update-lock accepts a change by rewriting the pin list. --check-report compares an existing
report without warming; --update-lock with --check-report rewrites the pin list from it. --compare-reports OLD NEW
lists the files that differ between two reports.
"""
from __future__ import annotations

import argparse
import filecmp
import hashlib
import json
import os
import shutil
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path

from arelle_cache import _ca_bundle, load_entry_points, load_manifest, manifest_digest, print_result

LOCAL_COMMAND = (
    "rm -rf .tmp/taxonomy && .tmp/venv/bin/python service/warm_cache.py "
    "--dest .tmp/taxonomy/cache --report .tmp/taxonomy/cache-manifest.json "
    "--lock service/taxonomy-cache.lock.json --update-lock"
)


def merge(source: Path, dest: Path) -> list[str]:
    """Copy source into dest. Returns files present in both with different content."""
    conflicts = []
    for path in source.rglob("*"):
        if not path.is_file():
            continue
        target = dest / path.relative_to(source)
        if target.exists():
            if not filecmp.cmp(path, target, shallow=False):
                conflicts.append(str(target.relative_to(dest)))
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(path, target)
    return conflicts


def file_report(cache_dir: Path) -> dict:
    files = []
    for path in sorted(p for p in cache_dir.rglob("*") if p.is_file()):
        files.append({
            "path": path.relative_to(cache_dir).as_posix(),
            "bytes": path.stat().st_size,
            "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
        })
    return {"files": len(files), "bytes": sum(f["bytes"] for f in files), "entries": files}


LOCK_FORMAT = 2


def prefix_of(path: str) -> str:
    """Folder a cached file is pinned under: scheme, host and the first two path segments (never the file name)."""
    parts = path.split("/")
    return "/".join(parts[:min(4, len(parts) - 1)])


def prefix_digests(entries: list[dict]) -> dict[str, dict]:
    """Per folder prefix: file count and SHA-256 over its sorted "path<TAB>sha256" lines."""
    lines: dict[str, list[str]] = {}
    for e in entries:
        lines.setdefault(prefix_of(e["path"]), []).append(f"{e['path']}\t{e['sha256']}\n")
    return {prefix: {"files": len(ls), "sha256": hashlib.sha256("".join(sorted(ls)).encode("utf-8")).hexdigest()}
            for prefix, ls in sorted(lines.items())}


def lock_from_report(report: dict) -> dict:
    return {
        "_comment": [
            "Pins the taxonomy files in the sandbox image's Arelle web cache, as produced by warm_cache.py: one",
            "SHA-256 per folder (scheme, host and two path segments) over the path and SHA-256 of every file in it.",
            "The full per-file list is the cache-manifest.json each CI run uploads (taxonomy-cache-manifest-*).",
            "The image build fails if a fresh warm-up differs. Do not edit by hand: to accept a change, follow the",
            "instructions the failed build prints (warm_cache.py --update-lock).",
        ],
        "format": LOCK_FORMAT,
        "entrypointsSha256": report["entrypointsSha256"],
        "files": report["files"],
        "prefixes": prefix_digests(report["entries"]),
    }


def compare_with_lock(report: dict, lock: dict) -> list[str]:
    """Human-readable differences between a warm-up report and the pin list; empty if identical."""
    if lock.get("format") != LOCK_FORMAT:
        return [f"The pin list is in an older format (per file); it must be rewritten as format {LOCK_FORMAT}."]
    lines = []
    if report["entrypointsSha256"] != lock["entrypointsSha256"]:
        lines.append("cache_entrypoints.json has changed since the pin list was last updated.")
    pinned: dict[str, dict] = lock["prefixes"]
    actual = prefix_digests(report["entries"])
    changed = sorted(p for p in actual.keys() & pinned.keys() if actual[p]["sha256"] != pinned[p]["sha256"])
    for label, prefixes in (
        ("changed (a file in it was added, removed or now has different content)", changed),
        ("new (not in the pin list)", sorted(actual.keys() - pinned.keys())),
        ("missing (pinned but no longer fetched)", sorted(pinned.keys() - actual.keys())),
    ):
        if prefixes:
            lines.append(f"{len(prefixes)} folder(s) {label}:")
            for prefix in prefixes[:50]:
                before = pinned.get(prefix, {}).get("files", 0)
                after = actual.get(prefix, {}).get("files", 0)
                lines.append(f"  {prefix}  ({before} -> {after} files)")
            if len(prefixes) > 50:
                lines.append(f"  ... {len(prefixes) - 50} more")
    return lines


def compare_reports(old: dict, new: dict) -> list[str]:
    """File-level differences between two cache-manifest.json reports, to see what changed inside a folder."""
    before = {e["path"]: e["sha256"] for e in old["entries"]}
    after = {e["path"]: e["sha256"] for e in new["entries"]}
    lines = []
    for label, paths in (
        ("changed", sorted(p for p in before.keys() & after.keys() if before[p] != after[p])),
        ("added", sorted(after.keys() - before.keys())),
        ("removed", sorted(before.keys() - after.keys())),
    ):
        lines.append(f"{len(paths)} file(s) {label}")
        lines += [f"  {p}" for p in paths]
    return lines


def explain_mismatch(differences: list[str], lock_path: Path) -> None:
    text = "\n".join([
        "",
        "TAXONOMY CACHE DOES NOT MATCH THE PIN LIST",
        f"The warm-up result differs from {lock_path}:",
        "",
        *differences,
        "",
        "Nothing was built. Images already pushed are unaffected. To resolve:",
        "",
        "1. Find out why the files changed.",
        "   - If you edited service/cache_entrypoints.json, new and missing files are expected.",
        "   - Otherwise a publisher (ESMA, IFRS Foundation, SBR-NL / nltaxonomie.nl, XBRL International) has",
        "     changed files at the same URLs. Check their release notes or errata before accepting: the facts,",
        "     labels and structures the service returns can change for the same filing.",
        "2. Re-warm locally and rewrite the pin list (about 30 to 60 minutes), from the repository root:",
        "     python3 -m venv .tmp/venv && .tmp/venv/bin/pip install -c requirements.txt -r service/requirements.txt",
        "       (once; skip if .tmp/venv exists)",
        f"     {LOCAL_COMMAND}",
        "3. See which files changed: compare this run's cache-manifest.json with the last accepted one (the",
        "   taxonomy-cache-manifest-* artifact of the last successful CI run):",
        "     .tmp/venv/bin/python service/warm_cache.py \\",
        "       --compare-reports <last accepted>/cache-manifest.json .tmp/taxonomy/cache-manifest.json",
        "   Look a changed file up under .tmp/taxonomy/cache/<path>. Then:  git diff service/taxonomy-cache.lock.json",
        "4. Bump service/VERSION and commit taxonomy-cache.lock.json and VERSION together, stating in the",
        "   commit message which files changed and why.",
        "",
        "If the differences come and go between runs (a publisher serving unstable content), do not accept",
        "them: raise it with the team, as the affected URL needs a fixed source.",
    ])
    print(text, file=sys.stderr)
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as f:
            f.write("### Taxonomy cache does not match the pin list\n\n```\n" + text.strip() + "\n```\n")


def check_lock(report: dict, lock_path: Path, update: bool) -> bool:
    if update:
        lock = lock_from_report(report)
        lock_path.write_text(json.dumps(lock, indent=1) + "\n", encoding="utf-8")
        print(f"pin list written: {lock_path} ({report['files']} files in {len(lock['prefixes'])} folders)")
        return True
    if not lock_path.is_file():
        explain_mismatch([f"{lock_path} does not exist yet."], lock_path)
        return False
    differences = compare_with_lock(report, json.loads(lock_path.read_text(encoding="utf-8")))
    if differences:
        explain_mismatch(differences, lock_path)
        return False
    print(f"pin list: all {report['files']} files match {lock_path}")
    return True


def _selected_regimes(args: argparse.Namespace, parser: argparse.ArgumentParser) -> tuple[dict, list[str]]:
    if args.dest.exists() and any(args.dest.iterdir()):
        parser.error(f"{args.dest} already exists and is not empty")
    regimes = load_manifest()
    selected = args.regime or list(regimes)
    unknown = set(selected) - set(regimes)
    if unknown:
        parser.error(f"unknown regimes: {sorted(unknown)}")
    return regimes, selected


def fetch_then_verify(args: argparse.Namespace, regimes: dict, selected: list[str]) -> tuple[bool, dict]:
    """Download every referenced file into args.dest in parallel, then load each regime offline to prove it complete."""
    from fetch_taxonomy import fetch

    entry_points = [ep for r in selected for ep in regimes[r]["entryPoints"]]
    args.dest.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="arelle-fetch-") as work:
        result = fetch(entry_points, args.dest, workers=args.workers, per_host=args.per_host,
                       ca_bundle=_ca_bundle(Path(work)))
    print(f"download: {len(result.files)} files, {result.bytes_fetched / 1024 / 1024:.0f} MB fetched, "
          f"{result.requests} requests, {result.retries} retries, {result.seconds:.0f} s", flush=True)
    for url, reason in sorted(result.failures.items())[:50]:
        print(f"  FAILED {url}: {reason}", file=sys.stderr)
    if len(result.failures) > 50:
        print(f"  ... {len(result.failures) - 50} more", file=sys.stderr)
    ok = result.ok

    def verify(regime: str):
        return load_entry_points(regime, regimes[regime]["entryPoints"], args.dest, online=False)

    with ThreadPoolExecutor(max_workers=args.jobs) as pool:
        for outcome in pool.map(verify, selected):
            print_result(outcome)
            ok &= outcome.ok
    stats = {"seconds": round(result.seconds), "requests": result.requests, "retries": result.retries,
             "failures": len(result.failures)}
    return ok, stats


def crawl(args: argparse.Namespace, regimes: dict, selected: list[str]) -> bool:
    """Arelle's own online load, one cache directory per regime, merged into args.dest."""
    with tempfile.TemporaryDirectory(prefix="arelle-warm-") as work:
        def warm_regime(regime: str):
            cache = Path(work) / regime
            return cache, load_entry_points(regime, regimes[regime]["entryPoints"], cache, online=True)

        with ThreadPoolExecutor(max_workers=args.jobs) as pool:
            outcomes = list(pool.map(warm_regime, selected))

        ok = True
        args.dest.mkdir(parents=True, exist_ok=True)
        for cache, result in outcomes:
            print_result(result)
            ok &= result.ok
            if cache.is_dir():
                for conflict in merge(cache, args.dest):
                    print(f"  WARNING {result.regime}: {conflict} differs from a copy fetched by another regime; "
                          "kept the first", file=sys.stderr)
    return ok


def warm(args: argparse.Namespace, parser: argparse.ArgumentParser) -> tuple[dict, bool]:
    regimes, selected = _selected_regimes(args, parser)
    started = datetime.now(timezone.utc)
    if args.crawl:
        ok, download = crawl(args, regimes, selected), None
    else:
        ok, download = fetch_then_verify(args, regimes, selected)

    report = {
        "generated": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "passed": ok,
        "method": "crawl" if args.crawl else "parallel download",
        "seconds": round((datetime.now(timezone.utc) - started).total_seconds()),
        **({"download": download} if download else {}),
        "entrypointsSha256": manifest_digest(),
        "regimes": {r: {"entryPoints": len(regimes[r]["entryPoints"])} for r in selected},
        **file_report(args.dest),
    }
    args.report.parent.mkdir(parents=True, exist_ok=True)
    args.report.write_text(json.dumps(report, indent=1) + "\n", encoding="utf-8")
    print(f"cache: {report['files']} files, {report['bytes'] / 1024 / 1024:.0f} MB -> {args.dest} "
          f"({report['seconds']} s)")
    print("warm-up " + ("passed" if ok else "FAILED"))
    return report, ok


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--dest", type=Path, help="Cache directory to create (must not exist).")
    parser.add_argument("--report", type=Path, help="Where to write the cache manifest JSON.")
    parser.add_argument("--jobs", type=int, default=4,
                        help="Regimes loaded at once by Arelle (offline check, or online with --crawl).")
    parser.add_argument("--workers", type=int, default=48, help="Files downloaded at once, across all hosts.")
    parser.add_argument("--per-host", type=int, default=16,
                        help="Files downloaded at once from one host (16 ran unthrottled, 7 December 2026).")
    parser.add_argument("--crawl", action="store_true",
                        help="Use Arelle's own online load instead of the parallel download (slow; fallback).")
    parser.add_argument("--regime", action="append", help="Only these regimes (default: all; not with --lock).")
    parser.add_argument("--lock", type=Path, help="Pin list to check the result against.")
    parser.add_argument("--update-lock", action="store_true", help="Rewrite --lock from this run instead of checking.")
    parser.add_argument("--check-report", type=Path,
                        help="Compare this existing report with --lock (or rewrite --lock from it, with --update-lock) "
                             "without warming.")
    parser.add_argument("--compare-reports", type=Path, nargs=2, metavar=("OLD", "NEW"),
                        help="List the files that differ between two reports, then exit.")
    args = parser.parse_args()

    if args.compare_reports:
        old, new = (json.loads(path.read_text(encoding="utf-8")) for path in args.compare_reports)
        print("\n".join(compare_reports(old, new)))
        return 0

    if args.update_lock and not args.lock:
        parser.error("--update-lock needs --lock")
    if args.lock and args.regime:
        parser.error("--lock covers all regimes; don't combine it with --regime")

    if args.check_report:
        if not args.lock:
            parser.error("--check-report needs --lock")
        report = json.loads(args.check_report.read_text(encoding="utf-8"))
        if args.update_lock and report.get("passed") is not True:
            print(f"pin list not updated: {args.check_report} is not from a passed warm-up", file=sys.stderr)
            return 1
        current = manifest_digest()
        if report["entrypointsSha256"] != current:
            explain_mismatch([f"{args.check_report} was warmed from a different cache_entrypoints.json."],
                             args.lock)
            return 1
        return 0 if check_lock(report, args.lock, update=args.update_lock) else 1

    if not args.dest or not args.report:
        parser.error("--dest and --report are required unless --check-report is given")
    report, ok = warm(args, parser)
    if not ok:
        if args.update_lock:
            print("pin list not updated: the warm-up failed", file=sys.stderr)
        return 1
    if args.lock and not check_lock(report, args.lock, args.update_lock):
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
