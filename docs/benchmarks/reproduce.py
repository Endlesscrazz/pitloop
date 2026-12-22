"""Run local benchmark reports against a disposable SQLite backup."""
import argparse
from contextlib import closing
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("--mine", action="store_true", help="Write proposals on the disposable copy")
    args = parser.parse_args()
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        copy = root / "ledger.db"
        with closing(sqlite3.connect(args.source.resolve().as_uri() + "?mode=ro", uri=True)) as live:
            with closing(sqlite3.connect(copy)) as fixture:
                live.backup(fixture)
        env = {
            "PATH": os.environ["PATH"], "HOME": tmp,
            "PYTHONPATH": str(Path(__file__).resolve().parents[2] / "src"),
            "PITLOOP_PROFILES_PATH": str(root / "profiles.toml"),
            "OCX_DB_PATH": str(copy), "OCX_STATE_PATH": str(root / "state.json"),
        }
        command = ["learn", "--mine"] if args.mine else ["insights", "--no-sync"]
        subprocess.run([sys.executable, "-B", "-m", "pitloop.cli", "--db", str(copy), *command, "--json"],
                       check=True, env=env, cwd=tmp)


if __name__ == "__main__":
    main()
