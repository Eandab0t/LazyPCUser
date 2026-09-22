"""Build a zip built for an AI to READ: source + docs + tests, nothing else.

Same exclusions as make_archive.py (.venv/logs/.git/__pycache__/...) plus,
for the AI-handoff variant:

  - generated artifacts: scripts/ui_preview.html, dist/, __pycache__ anywhere
  - every .env* file (the real .env AND .env.bak.* - the backups carry the
    same local config the .env.example documents); .env.example stays in
  - binary media (icons/images) an AI cannot read anyway

Usage:
    .venv/Scripts/python scripts/make_ai_handoff.py
    .venv/Scripts/python scripts/make_ai_handoff.py -o out.zip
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
# Files that never belong in a share archive (env backups included: they
# carry the same local config the .env.example documents).
EXCLUDE_FILES = {".env", ".DS_Store"}
# Suffix-based exclusions: env backups + binaries an AI can't read.
EXCLUDE_SUFFIXES = (".env.bak.", ".png", ".jpg", ".jpeg", ".ico", ".gif",
                    ".icns", ".pdf")
# Generated artifacts: present on disk, reproducible, not worth shipping.
EXCLUDE_PATHS = {Path("scripts/ui_preview.html"), Path(".freebuff-stamp.js")}


def _excluded(rel: Path) -> bool:
    if any(part in EXCLUDE_DIRS for part in rel.parts):
        return True
    if rel.name in EXCLUDE_FILES or rel in EXCLUDE_PATHS:
        return True
    if str(rel).startswith(".env.bak."):
        return True
    return rel.suffix.lower() in EXCLUDE_SUFFIXES


def _walk() -> list[Path]:
    out: list[Path] = []
    for path in ROOT.rglob("*"):
        if path.is_dir():
            continue
        rel = path.relative_to(ROOT)
        if not _excluded(rel):
            out.append(path)
    return sorted(out)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("-o", "--output", default=None,
                    help="output zip path (default dist/lazypcuser-ai-<date>.zip)")
    args = ap.parse_args()

    out = (Path(args.output) if args.output
           else ROOT / "dist" / f"lazypcuser-ai-{date.today().isoformat()}.zip")
    out.parent.mkdir(parents=True, exist_ok=True)
    files = _walk()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as zf:
        for path in files:
            zf.write(path, path.relative_to(ROOT))
    size_kb = out.stat().st_size / 1e3
    print(f"wrote {out} ({len(files)} files, {size_kb:.0f} KB)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
