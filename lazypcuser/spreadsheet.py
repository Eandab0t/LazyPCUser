"""Gated spreadsheet authoring for LazyPCUser.

Mirrors desktop.py's registration pattern: tools are registered into the same
browser-use registry, so every call flows through _GatedRegistry and hits the
approval gate like any other mutating action.

The tool writes ONLY into the project's Downloads folder (lazypcuser.DOWNLOADS_DIR,
created at import). Filenames are sanitized to a single path component and a
known extension, so the agent can never place files elsewhere or clobber
arbitrary paths. Writing to the real filesystem is HIGH risk in gate.classify
(see the "spreadsheet" rule in gate._ACTION_RULES), which means the approval
gate fires on every write regardless of the browser's trusted domains - a file
write has nothing to do with whatever page the browser happens to be on.
"""
from __future__ import annotations

import csv
import io
import json
import re
from pathlib import Path

from . import DOWNLOADS_DIR


def sanitize_filename(raw: str) -> tuple[str, str | None]:
    """Reduce a user/LLM-supplied filename to a safe single component.

    Returns (name, error). error is None on success. Extension is forced to
    .xlsx or .csv when missing. Any path separators, dot-dot segments, or
    odd characters are stripped, so the result cannot escape DOWNLOADS_DIR.
    """
    name = (raw or "").strip()
    if not name:
        return "", "filename is required"
    name = name.replace("\\", "/").split("/")[-1]  # drop any directory parts
    name = name.split(":")[-1]                     # drive letters
    name = re.sub(r"[^A-Za-z0-9._ -]", "", name).strip(" .")
    if not name:
        return "", f"filename reduced to nothing: {raw!r}"
    if name.startswith("."):
        return "", f"filename may not start with a dot: {raw!r}"
    if not name.lower().endswith((".xlsx", ".csv")):
        name += ".xlsx"
    if len(name) > 120:
        stem, ext = name.rsplit(".", 1)
        name = stem[:115].rstrip(" .") + "." + ext
    return name, None


def _unique_path(directory: Path, name: str) -> Path:
    """Never overwrite an existing file: auto-suffix -2, -3, ... ."""
    target = directory / name
    if not target.exists():
        return target
    stem = target.stem
    ext = target.suffix
    for n in range(2, 1000):
        candidate = directory / f"{stem}-{n}{ext}"
        if not candidate.exists():
            return candidate
    return target  # pathological; last suffix wins the race, still inside the dir


def _normalize_rows(rows):
    """Accept list-of-lists OR list-of-dicts; return cell rows.

    LLMs reliably pass dict rows ("[{"Model": ...}, ...]") even when the
    schema says lists of lists, so dicts are first-class: the union of keys
    (first-seen order) becomes the header row and every row is projected
    onto it. A dict mixed into list-form rows renders as "key: value" cells
    so no data is silently stringified.
    """
    if not isinstance(rows, list) or not rows:
        return [], "rows must be a non-empty list"
    if isinstance(rows[0], dict) and all(isinstance(r, dict) for r in rows):
        headers: list[str] = []
        for r in rows:
            for k in r:
                k = str(k)
                if k not in headers:
                    headers.append(k)
        out = [list(headers)]
        for r in rows:
            out.append([_plain(r.get(k, "")) for k in headers])
        return out, None
    out = []
    for r in rows:
        if isinstance(r, (list, tuple)):
            out.append([_plain(v) for v in r])
        elif isinstance(r, dict):
            out.append([f"{k}: {_plain(v)}" for k, v in r.items()])
        else:
            out.append([_plain(r)])
    return out, None


def _rows_text(rows) -> str:
    """Small preview for the approval card and the extracted content."""
    try:
        return f"{len(rows)} rows x {max((len(r) for r in rows), default=0)} cols"
    except TypeError:
        return "?"


def register_spreadsheet_actions(tools, session) -> None:
    from browser_use import ActionResult

    @tools.action(
        description=(
            "Create a spreadsheet file on the human's computer. Use it to "
            "deliver structured results: product comparisons, price lists, "
            "signup records, scraped tables. Provide `filename` ending in "
            ".xlsx or .csv and `rows` either as a list of dicts (keys "
            "become the header row) or a list of lists (first row = "
            "headers). The file is saved to the LazyPCUser Downloads folder "
            "and the human approves the exact content first."
        ),
    )
    async def create_spreadsheet(
        filename: str,
        # NOTE: browser-use builds the pydantic param model from this
        # signature, so the annotation is the first validation gate. A plain
        # `list[list]` made the model REJECT dict rows (LLMs send those
        # constantly) before our own normalization ever ran - the union below
        # accepts dicts, lists, and a JSON string.
        rows: "list[dict | list] | str",
        sheet_name: str = "Sheet1",
    ) -> ActionResult:
        name, err = sanitize_filename(filename)
        if err:
            return ActionResult(
                extracted_content=f"create_spreadsheet rejected: {err}",
                include_in_memory=True,
            )
        if isinstance(rows, str):
            try:
                rows = json.loads(rows)
            except ValueError:
                return ActionResult(
                    extracted_content="create_spreadsheet rejected: rows must be JSON "
                    "({\"rows\": [...]}) or a Python list, got plain text",
                    include_in_memory=True,
                )
        cells, err = _normalize_rows(rows)
        if err:
            return ActionResult(
                extracted_content=f"create_spreadsheet rejected: {err}",
                include_in_memory=True,
            )
        target = _unique_path(DOWNLOADS_DIR, name)

        if name.lower().endswith(".csv"):
            buf = io.StringIO()
            csv.writer(buf).writerows(cells)
            payload = buf.getvalue()
        else:
            from openpyxl import Workbook

            wb = Workbook()
            ws = wb.active
            ws.title = (sheet_name or "Sheet1")[:31] or "Sheet1"
            for row in cells:
                ws.append(row)
            buf = io.BytesIO()
            wb.save(buf)
            payload = buf.getvalue()

        target.write_bytes(payload.encode("utf-8") if isinstance(payload, str) else payload)

        # The UI's Downloads card listens for this: one event per agent file
        # write, so the card updates live without any polling.
        from . import events as _events
        _events.publish("downloads_changed", action="created",
                        file=target.name, size=target.stat().st_size)

        text = f"Saved spreadsheet: {target} ({_rows_text(cells)})"
        # No extra emit here: _GatedRegistry already publishes action_result
        # with the extracted "Saved spreadsheet: ..." text for the feed.
        return ActionResult(extracted_content=text, include_in_memory=True)

    # The built-in file tools stay registered; create_spreadsheet only ADDS
    # the supervised authoring path.
    return


def _plain(value):
    """openpyxl rejects some Python types; coerce to text instead of failing."""
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    return str(value)
