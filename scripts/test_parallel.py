#!/usr/bin/env python3
"""Zero-dependency parallel unittest runner with per-worker hermetic isolation."""

from __future__ import annotations

from concurrent.futures import ProcessPoolExecutor, as_completed
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time


def _run_module(args: tuple[str, str, str]) -> dict[str, object]:
    repo_root, src_dir, test_file = args
    started = time.perf_counter()
    with tempfile.TemporaryDirectory(prefix="pitloop-test-") as td:
        tmp = Path(td)
        env = dict(os.environ)
        for inherited in ("HERDR_PANE_ID", "HERDR_SESSION", "OCX_PLANNER_PANE", "OCX_PLANNER_SESSION", "PITLOOP_PROFILE"):
            env.pop(inherited, None)
        env.update({
            "PYTHONPATH": src_dir,
            "PYTHONDONTWRITEBYTECODE": "1",
            "XDG_DATA_HOME": str(tmp / "xdg"),
            "XDG_CONFIG_HOME": str(tmp / "cfg"),
            "OCX_DB_PATH": str(tmp / "ocx.db"),
            "OCX_STATE_PATH": str(tmp / "state.json"),
            "OCX_DIAGNOSTICS_PATH": str(tmp / "diag.jsonl"),
            "OCX_MODELS_PATH": str(tmp / "models.toml"),
            "OCX_CONFIG_PATH": str(tmp / "config.json"),
            "OCX_ACTIVE_OVERRIDE_PATH": str(tmp / "active-override.json"),
            "PITLOOP_PROFILES_PATH": str(tmp / "profiles.toml"),
            "PITLOOP_MAX_PARALLEL_TESTS": "0",
            "OCX_DISABLE_PLANNER_NOTIFY": "1",
        })
        proc = subprocess.run(
            [sys.executable, "-m", "unittest", "discover", "-s", "tests", "-p", test_file],
            cwd=repo_root,
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
    elapsed = time.perf_counter() - started
    ran = 0
    for line in (proc.stderr or "").splitlines():
        if line.startswith("Ran ") and " test" in line:
            parts = line.split()
            if len(parts) >= 2 and parts[1].isdigit():
                ran = int(parts[1])
    return {
        "file": test_file,
        "returncode": proc.returncode,
        "ran": ran,
        "elapsed": elapsed,
        "stdout": proc.stdout,
        "stderr": proc.stderr,
    }


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    workers = min(os.cpu_count() or 4, 6)
    if args and args[0] == "--workers" and len(args) >= 2:
        workers = max(1, int(args[1]))

    repo_root = Path(__file__).resolve().parents[1]
    src_dir = str(repo_root / "src")
    tests_dir = repo_root / "tests"
    test_files = sorted(p.name for p in tests_dir.glob("test_*.py"))
    if not test_files:
        print("No test_*.py files found.", file=sys.stderr)
        return 1

    started = time.perf_counter()
    results: list[dict[str, object]] = []
    with ProcessPoolExecutor(max_workers=workers) as pool:
        futures = [
            pool.submit(_run_module, (str(repo_root), src_dir, tf))
            for tf in test_files
        ]
        for fut in as_completed(futures):
            res = fut.result()
            results.append(res)
            status = "OK" if res["returncode"] == 0 else "FAIL"
            print(f"[{status:4s}] {res['file']:40s} ({res['ran']:3d} tests, {res['elapsed']:.2f}s)")

    total_ran = sum(int(r["ran"]) for r in results)
    failures = [r for r in results if r["returncode"] != 0]
    elapsed = time.perf_counter() - started
    print(f"\nRan {total_ran} tests across {len(results)} modules in {elapsed:.2f}s ({workers} workers).")
    if failures:
        for f in failures:
            print(f"\n=== FAILURE: {f['file']} ===", file=sys.stderr)
            if f["stdout"]:
                print(f["stdout"], file=sys.stderr)
            if f["stderr"]:
                print(f["stderr"], file=sys.stderr)
        return 1
    print("OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
