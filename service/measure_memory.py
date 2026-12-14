"""Measure Arelle's peak memory (peak RSS) per taxonomy entry point and per sample filing.

Builds the memory table used to estimate how many filings one sandbox can process at the same time.

  entrypoints  Loads every entry point in service/cache_entrypoints.json in its own fresh Arelle process, offline
               from the warmed cache, and records the process's peak RSS. A filing's memory is dominated by the
               taxonomy its entry point pulls in, so this gives the per-taxonomy cost.
  filings      Starts the CoVal API server once per filing, records its idle RSS, posts the filing, then records the
               peak RSS (VmHWM) and the RSS kept after the request. This is the real request path, including the
               xBRL-JSON output.

Peak RSS is read from the kernel (wait4 rusage for entry points, /proc/<pid>/status for the server). It includes
the Python interpreter and Arelle's own modules, so the 'baseline' row (Arelle started with nothing to load) is the
fixed cost every worker process pays.

Usage:
  python service/measure_memory.py entrypoints --cache-dir CACHE [--jobs 8] [--regime esef-2025 ...]
                                   [--entry REGIME=URL ...] --out FILE
  python service/measure_memory.py filings --cache-dir CACHE --out FILE FILING [FILING ...]
  python service/measure_memory.py table ENTRYPOINTS_JSON [FILINGS_JSON]     (prints the markdown table)
"""
from __future__ import annotations

import argparse
import json
import os
import platform
import socket
import statistics
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path

APP_DIR = Path(os.environ.get("ARELLE_APP_DIR") or Path(__file__).resolve().parent.parent)
SERVICE_DIR = APP_DIR / "service"
ENTRYPOINTS_FILE = SERVICE_DIR / "cache_entrypoints.json"
LOAD_TIMEOUT_SECONDS = 1800
FAILURE_LEVELS = {"error", "critical"}


def _mb(kb: int) -> float:
    return round(kb / 1024, 1)


def _arelle_cmd(cache_dir: Path, *extra: str) -> list[str]:
    return [sys.executable, str(APP_DIR / "arelleCmdLine.py"), "--internetConnectivity", "offline",
            "--cacheDirectory", str(cache_dir), "--httpsRedirectCache", *extra]


def _run_measured(cmd: list[str], work: Path) -> tuple[int, int, float]:
    """Run cmd; return (exit code, peak RSS in KB, seconds). ru_maxrss is in KB on Linux."""
    env = {**os.environ, "XDG_CONFIG_HOME": str(work / "config"), "ARELLE_WORK_OFFLINE": "true"}
    started = time.monotonic()
    proc = subprocess.Popen(cmd, cwd=APP_DIR, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    _, status, usage = os.wait4(proc.pid, 0)
    proc.returncode = os.waitstatus_to_exitcode(status)
    return proc.returncode, usage.ru_maxrss, time.monotonic() - started


def measure_entry_point(cache_dir: Path, regime: str, entry_point: str | None) -> dict:
    with tempfile.TemporaryDirectory(prefix="arelle-mem-") as tmp:
        work = Path(tmp)
        log_file = work / "log.json"
        if entry_point is None:
            cmd = _arelle_cmd(cache_dir, "--logFile", str(log_file), "--logLevel", "warning")
        else:
            cmd = _arelle_cmd(cache_dir, "--file", entry_point, "--logFile", str(log_file), "--logLevel", "warning")
        code, peak_kb, seconds = _run_measured(cmd, work)
        errors = []
        if log_file.is_file():
            text = log_file.read_text(encoding="utf-8") or '{"log": []}'
            errors = [f"[{e['code']}] {e['message']['text'][:200]}" for e in json.loads(text)["log"]
                      if e["level"] in FAILURE_LEVELS]
    return {"regime": regime, "entryPoint": entry_point, "peakMB": _mb(peak_kb), "seconds": round(seconds, 1),
            "exitCode": code, "errors": errors[:3], "errorCount": len(errors)}


def cmd_entrypoints(args: argparse.Namespace) -> int:
    regimes = json.loads(ENTRYPOINTS_FILE.read_text(encoding="utf-8"))["regimes"]
    selected = args.regime or list(regimes)
    if args.entry:
        tasks = [("baseline", None)] + [tuple(e.split("=", 1)) for e in args.entry]
    else:
        tasks = [("baseline", None)] + [(r, ep) for r in selected for ep in regimes[r]["entryPoints"]]
    print(f"{len(tasks)} loads, {args.jobs} at a time", flush=True)
    results = []
    with ThreadPoolExecutor(max_workers=args.jobs) as pool:
        for i, res in enumerate(pool.map(lambda t: measure_entry_point(args.cache_dir, *t), tasks), 1):
            results.append(res)
            ok = res["errorCount"] == 0 and (res["exitCode"] == 0 or res["entryPoint"] is None)
            flag = "" if ok else f"  exit={res['exitCode']} errors={res['errorCount']}"
            print(f"[{i}/{len(tasks)}] {res['regime']:<15} {res['peakMB']:>8.1f} MB {res['seconds']:>6.1f} s  "
                  f"{(res['entryPoint'] or '(nothing loaded)').rsplit('/', 1)[-1]}{flag}", flush=True)
    _write(args.out, "entrypoints", args, results)
    return 0


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _proc_status(pid: int) -> dict[str, int]:
    """VmRSS and VmHWM in KB, from /proc."""
    out = {}
    for line in Path(f"/proc/{pid}/status").read_text().splitlines():
        key, _, value = line.partition(":")
        if key in ("VmRSS", "VmHWM"):
            out[key] = int(value.split()[0])
    return out


def _post_filing(port: int, token: str, path: Path) -> tuple[int, dict | None, float]:
    boundary = uuid.uuid4().hex
    body = (f"--{boundary}\r\nContent-Disposition: form-data; name=\"file\"; filename=\"{path.name}\"\r\n"
            "Content-Type: application/octet-stream\r\n\r\n").encode() + path.read_bytes() + f"\r\n--{boundary}--\r\n".encode()
    req = urllib.request.Request(f"http://127.0.0.1:{port}/v1/xbrl-json", data=body, method="POST", headers={
        "Authorization": f"Bearer {token}", "Content-Type": f"multipart/form-data; boundary={boundary}"})
    started = time.monotonic()
    try:
        with urllib.request.urlopen(req, timeout=LOAD_TIMEOUT_SECONDS) as resp:
            status, payload = resp.status, json.loads(resp.read())
    except urllib.error.HTTPError as exc:
        status, payload = exc.code, None
    return status, payload, time.monotonic() - started


def measure_filing(cache_dir: Path, path: Path, repeats: int) -> dict:
    token = uuid.uuid4().hex
    port = _free_port()
    with tempfile.TemporaryDirectory(prefix="arelle-mem-srv-") as tmp:
        env = {**os.environ, "ARELLE_APP_DIR": str(APP_DIR), "ARELLE_PYTHON": sys.executable,
               "ARELLE_CACHE_DIR": str(cache_dir), "XDG_CONFIG_HOME": str(Path(tmp) / "config"),
               "PORT": str(port), "COVAL_API_TOKEN": token}
        server = subprocess.Popen([str(SERVICE_DIR / "start_server.sh")], env=env,
                                  stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            deadline = time.monotonic() + 120
            while True:
                try:
                    with urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=2):
                        break
                except OSError:
                    if time.monotonic() > deadline or server.poll() is not None:
                        raise RuntimeError("server did not start")
                    time.sleep(0.5)
            idle = _proc_status(server.pid)
            runs = []
            for _ in range(repeats):
                status, payload, seconds = _post_filing(port, token, path)
                after = _proc_status(server.pid)
                facts = sum(len(r.get("facts", {})) for r in (payload or {}).get("reports", []))
                runs.append({"status": status, "seconds": round(seconds, 1), "facts": facts,
                             "peakMB": _mb(after["VmHWM"]), "retainedMB": _mb(after["VmRSS"])})
        finally:
            server.terminate()
            server.wait(timeout=30)
    return {"filing": path.name, "sizeMB": round(path.stat().st_size / 1024 / 1024, 2),
            "idleMB": _mb(idle["VmRSS"]), "runs": runs}


def cmd_filings(args: argparse.Namespace) -> int:
    results = []
    for path in args.filings:
        res = measure_filing(args.cache_dir, path, args.repeats)
        results.append(res)
        print(json.dumps(res), flush=True)
    _write(args.out, "filings", args, results)
    return 0


def _write(out: Path, kind: str, args: argparse.Namespace, results: list[dict]) -> None:
    meta = {"kind": kind, "measured": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "host": {"machine": platform.machine(), "cpus": os.cpu_count(), "python": platform.python_version()},
            "jobs": getattr(args, "jobs", 1)}
    out.write_text(json.dumps({**meta, "results": results}, indent=1) + "\n", encoding="utf-8")
    print(f"wrote {out}")


def cmd_table(args: argparse.Namespace) -> int:
    data = json.loads(args.entrypoints.read_text(encoding="utf-8"))["results"]
    base = next(r["peakMB"] for r in data if r["regime"] == "baseline")
    print(f"Baseline (Arelle started, nothing loaded): {base:,.0f} MB\n")
    print("| Regime | Entry points | Min MB | Median MB | Max MB | Largest entry point | Load errors |")
    print("|---|---:|---:|---:|---:|---|---:|")
    by_regime: dict[str, list[dict]] = {}
    for r in data:
        if r["regime"] != "baseline":
            by_regime.setdefault(r["regime"], []).append(r)
    for regime, rows in by_regime.items():
        peaks = [r["peakMB"] for r in rows]
        top = max(rows, key=lambda r: r["peakMB"])
        bad = sum(1 for r in rows if r["exitCode"] or r["errorCount"])  # baseline exits 2 (no file): not listed
        print(f"| {regime} | {len(rows)} | {min(peaks):,.0f} | {statistics.median(peaks):,.0f} | {max(peaks):,.0f} "
              f"| `{top['entryPoint'].rsplit('/', 1)[-1]}` | {bad} |")
    if args.filings:
        print("\n| Filing | Size MB | Idle MB | Peak MB | Retained MB | Seconds | Facts |")
        print("|---|---:|---:|---:|---:|---:|---:|")
        for f in json.loads(args.filings.read_text(encoding="utf-8"))["results"]:
            for i, run in enumerate(f["runs"], 1):
                print(f"| {f['filing']} (request {i}) | {f['sizeMB']} | {f['idleMB']:,.0f} | {run['peakMB']:,.0f} "
                      f"| {run['retainedMB']:,.0f} | {run['seconds']} | {run['facts']} |")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = parser.add_subparsers(dest="command", required=True)
    ep = sub.add_parser("entrypoints")
    ep.add_argument("--cache-dir", type=Path, required=True)
    ep.add_argument("--jobs", type=int, default=8)
    ep.add_argument("--regime", action="append")
    ep.add_argument("--entry", action="append", help="REGIME=URL: measure only these entry points")
    ep.add_argument("--out", type=Path, required=True)
    fi = sub.add_parser("filings")
    fi.add_argument("--cache-dir", type=Path, required=True)
    fi.add_argument("--repeats", type=int, default=2, help="requests per server, to show memory kept between them")
    fi.add_argument("--out", type=Path, required=True)
    fi.add_argument("filings", type=Path, nargs="+")
    tb = sub.add_parser("table")
    tb.add_argument("entrypoints", type=Path)
    tb.add_argument("filings", type=Path, nargs="?")
    args = parser.parse_args()
    return {"entrypoints": cmd_entrypoints, "filings": cmd_filings, "table": cmd_table}[args.command](args)


if __name__ == "__main__":
    sys.exit(main())
