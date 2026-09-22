"""Checks _title_stamp_js() output runs correctly in node (document shimmed).

Covers: stamping, restamping (no stacking), replacing an existing prefix,
empty label, quote/backslash escaping, and the 48-char truncation.

Run:  .venv/Scripts/python scripts/test_tab_title_stamp.py
"""
import os
import subprocess
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from lazypcuser.browserpool import _title_stamp_js  # noqa: E402


def main() -> int:
    long_label = "Search eBay for a used ThinkPad T480 under fifty dollars"  # 59 chars -> truncated
    truncated_label = long_label[:48].rstrip() + "…"
    script = f"""
globalThis.document = {{ title: 'Example Domain - some site' }};
{_title_stamp_js('eBay ThinkPad hunt')}
console.log('stamped :', document.title);
document.title = 'Another Page Title';
{_title_stamp_js('Renamed task')}
console.log('restamp :', document.title);
globalThis.document = {{ title: '[Old task name] Leftover title' }};
{_title_stamp_js('Second task')}
console.log('replaced:', document.title);
globalThis.document = {{ title: 'No prior prefix' }};
{_title_stamp_js('')}
console.log('empty   :', document.title);
globalThis.document = {{ title: '[A] B' }};
{_title_stamp_js('quote " and \\ backslash')}
console.log('quotes  :', document.title);
globalThis.document = {{ title: 'Long' }};
{_title_stamp_js(long_label)}
console.log('trunc   :', document.title);
"""
    with tempfile.NamedTemporaryFile("w", suffix=".js", delete=False,
                                     encoding="utf-8") as fh:
        fh.write(script)
        path = fh.name
    try:
        out = subprocess.run(
            ["node", path], capture_output=True, timeout=30,
            encoding="utf-8", errors="replace")
        print(out.stdout)
        if out.returncode != 0:
            print(out.stderr)
            return 1
        expected = [
            "stamped : [eBay ThinkPad hunt] Example Domain - some site",
            "restamp : [Renamed task] Another Page Title",
            "replaced: [Second task] Leftover title",
            "empty   : No prior prefix",
            'quotes  : [quote " and \\ backslash] B',
            f"trunc   : [{truncated_label}] Long",
        ]
        problems = []
        lines = [ln for ln in out.stdout.splitlines() if ln.strip()]
        for want, got in zip(expected, lines):
            if got != want:
                problems.append(f"  expected {want!r}\n  got      {got!r}")
        if problems or len(lines) != len(expected):
            print("STAMP FAIL:\n" + "\n".join(problems))
            return 1
        print("STAMP PASS")
        return 0
    finally:
        os.unlink(path)


if __name__ == "__main__":
    sys.exit(main())
