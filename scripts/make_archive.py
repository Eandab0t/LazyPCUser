"""Build a share/backup zip of the project WITHOUT the heavy junk.

The previous shared archive unpacked to 597 MB because .venv/ and logs/ rode
along. This script packages only source + docs, respecting the same exclusions
.gitignore uses for the big directories:

    .venv/  logs/  .git/  __pycache__/  user_data/  browser_data/

Usage:
    .venv/Scripts/python scripts/make_archive.py            # dist/lazypcuser-<date>.zip
    .venv/Scripts/python scripts/make_archive.py -o out.zip # explicit output

(One-liner equivalent without this script:
    git archive -o lazypcuser.zip HEAD          # tracked files only, or
    zip -r lazypcuser.zip . -x ".venv/*" "logs/*" ".git/*" )
"""
from __future__ import annotations

import argparse
import zipfile
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

# Directory names excluded wherever they appear (top level or nested).
EXCLUDE_DIRS = {
    ".venv", "venv", "__pycache__", ".git", ".mypy_cache", ".pytest_cache",
    "logs", "user_data", "browser_data", "node_modules", "dist",
}
# Files that never belong in a share archive.
EXCLUDE_FILES = {".env", ".DS_Store"}

# Small binaries that ARE part of the app (tray icon etc.) stay included.


def _walk() -> list[Path]:
    out: list[Path] = []
    for path in ROOT.rglob("*"):
        if path.is_dir():
            continue
        rel = path.relative_to(ROOT)
        if any(part in EXCLUDE_DIRS for part in rel.parts):
            continue
        if path.name in EXCLUDE_FILES:
            continue
        out.append(path)
    return sorted(out)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("-o", "--output", default=None,
                    help="output zip path (default dist/lazypcuser-<date>.zip)")
    args = ap.parse_args()

    out = Path(args.output) if args.output else ROOT / "dist" / f"lazypcuser-{date.today().isoformat()}.zip"
    out.parent.mkdir(parents=True, exist_ok=True)
    files = _walk()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as zf:
        for path in files:
            zf.write(path, path.relative_to(ROOT))
    size_mb = out.stat().st_size / 1e6
    print(f"wrote {out} ({len(files)} files, {size_mb:.1f} MB)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
