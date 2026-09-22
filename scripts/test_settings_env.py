"""Tests for the Phase 5 Settings page backend: safe .env editing.

Run:  .venv/Scripts/python scripts/test_settings_env.py

Everything runs against a temp .env (env_path is monkeypatched) - the real
.env is never touched. Covers: tolerant parsing, per-key validation,
all-or-nothing writes, timestamped backups, duplicate-key hygiene, comment/
order preservation, the /api/env* endpoints, config_changed events, and the
restart-diff computation.
"""
from __future__ import annotations

import os
import re
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))  # noqa: E402
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))  # noqa: E402

_CHECKS = 0


def check(cond: bool, what: str) -> None:
    global _CHECKS
    _CHECKS += 1
    if not cond:
        print(f"FAIL: {what}")
        raise SystemExit(1)


def active_lines(text: str, key: str) -> list[str]:
    return [l for l in text.splitlines() if l.strip().startswith(key + "=")]


def main() -> int:
    from lazypcuser import envfile, events

    real_env_path = envfile.env_path  # captured BEFORE sandboxing

    tmp = Path(tempfile.mkdtemp(prefix="lpu-settings-test-"))
    envp = tmp / ".env"
    envp.write_text(
        "# my hand comment\n"
        "MAX_STEPS=25\n"
        "\n"
        "# group\n"
        "HEADLESS=false\n"
        "MAX_STEPS=99\n",
        encoding="utf-8",
    )
    envfile.env_path = lambda: envp  # sandbox: never the real .env

    # ------------------------------------------------------------- parsing
    vals, order = envfile.parse(envp.read_text(encoding="utf-8"))
    check(vals == {"MAX_STEPS": "25", "HEADLESS": "false"}, "parse: first occurrence wins")
    check(order == ["MAX_STEPS", "HEADLESS"], "parse: order preserved")

    v2, _ = envfile.parse('[TEMPLATE]\nexport FOO="bar baz" # note\nQ=')
    check(v2 == {"FOO": "bar baz", "Q": ""}, f"parse: tolerant forms (got {v2})")
    check(envfile.parse("A='x # y'")[0]["A"] == "x # y", "parse: quoted value keeps hash")
    check(envfile.parse("A=1 # comment")[0]["A"] == "1", "parse: unquoted inline comment cut")

    # ---------------------------------------------------------- validation
    for key, val in [("PORT", "99999"), ("PORT", "0"), ("MAX_STEPS", "abc"),
                     ("OLLAMA_BASE_URL", "notaurl"),
                     ("TRUSTED_DOMAINS", "ok.com, bad_domain"), ("NOPE_KEY", "1")]:
        try:
            envfile.update_env({key: val}, backup=False)
            check(False, f"validation rejected {key}={val}")
        except ValueError:
            check(True, f"validation rejected {key}={val}")

    # all-or-nothing: a rejected save leaves the file byte-identical
    check(envp.read_text(encoding="utf-8").startswith("# my hand comment"),
          "all-or-nothing: nothing written after invalid save")

    # ------------------------------------------------------- update + backup
    res = envfile.update_env(
        {"MAX_STEPS": "60", "PARALLEL_TABS": "2", "HEADLESS": "true"}, backup=True)
    out = envp.read_text(encoding="utf-8")
    check(bool(res["backup"]) and Path(res["backup"]).exists(), "update: backup written")
    check(re.search(r"\.env\.bak\.\d{8}-\d{6}$", res["backup"] or "") is not None,
          "update: timestamped backup name")
    check(active_lines(out, "MAX_STEPS") == ["MAX_STEPS=60"],
          "update: value replaced in place, duplicate neutralized")
    check("# duplicate removed by Settings page: MAX_STEPS=99" in out,
          "update: duplicate commented out, not deleted")
    check("# added via Settings page" in out and active_lines(out, "PARALLEL_TABS") == ["PARALLEL_TABS=2"],
          "update: absent key appended under marker")
    check(active_lines(out, "HEADLESS") == ["HEADLESS=true"], "update: existing key replaced")
    check("# my hand comment" in out, "update: comments preserved")

    # idempotent second save: no duplicate append block
    envfile.update_env({"MAX_STEPS": "60"}, backup=False)
    out2 = envp.read_text(encoding="utf-8")
    check(active_lines(out2, "MAX_STEPS") == ["MAX_STEPS=60"] and out2.count("# added via") == 1,
          "update: second save is a no-op rewrite")

    # round-trip: parse sees exactly the new values
    vals3, _ = envfile.parse(out2)
    check(vals3.get("MAX_STEPS") == "60" and vals3.get("PARALLEL_TABS") == "2",
          "round-trip: parse(update(x)) == x")

    # --------------------------------------------------------- read_env
    data = envfile.read_env()
    check(data["exists"] and data["path"].endswith(".env"), "read_env: path/exists")
    gids = [g["id"] for g in data["groups"]]
    check(gids == ["model", "server", "agent", "browser", "desktop", "safety"],
          f"read_env: groups (got {gids})")
    flat = {k["key"]: k for g in data["groups"] for k in g["keys"]}
    check(flat["MAX_STEPS"]["value"] == "60" and flat["MAX_STEPS"]["in_file"],
          "read_env: in-file value")
    check(flat["TRUSTED_DOMAINS"]["in_file"] is False and flat["TRUSTED_DOMAINS"]["value"] == "",
          "read_env: absent key shows default")
    check(flat["BROWSER_PROFILE_DIR"]["risky"] and flat["PARALLEL_TABS"]["risky"]
          and flat["DESKTOP_CONTROL"]["risky"], "read_env: risky flags")
    check(flat["OLLAMA_API_KEY"]["kind"] == "secret", "read_env: secret kind")
    check(data["unknown_keys"] == [], "read_env: no unknown keys here")

    # unknown keys in the file are surfaced, never hidden or removed
    envp.write_text("MAX_STEPS=25\nMY_CUSTOM_FLAG=1\n", encoding="utf-8")
    data = envfile.read_env()
    check(data["unknown_keys"] == ["MY_CUSTOM_FLAG"], "read_env: unknown keys surfaced")
    envp.write_text("MAX_STEPS=25\n", encoding="utf-8")

    # ------------------------------------------------------ restart diffs
    diffs = envfile.describe_effective_vs_env()
    check(all(set(d) == {"key", "running", "in_env"} for d in diffs), "diffs: shape")
    keys = {d["key"] for d in diffs}
    check("MAX_STEPS" in keys, "diffs: process/env mismatch listed (running 40, env 25)")

    envp.write_text("MAX_STEPS=40\n", encoding="utf-8")  # match the process default
    diffs = envfile.describe_effective_vs_env()
    check("MAX_STEPS" not in {d["key"] for d in diffs}, "diffs: matching value not listed")

    # ------------------------------------------------------ endpoints
    from fastapi.testclient import TestClient
    from lazypcuser.main import app

    with TestClient(app) as client:
        r = client.get("/api/env")
        check(r.status_code == 200, "GET /api/env: 200")
        data = r.json()
        check(set(data) >= {"path", "exists", "groups", "unknown_keys"}, "GET /api/env: shape")

        seq0 = events.current_seq()
        r = client.post("/api/env", json={"updates": {"PORT": "70000"}})
        check(r.status_code == 400 and "PORT" in r.json()["detail"], "POST /api/env: 400 on bad value")
        check(envp.read_text(encoding="utf-8") == "MAX_STEPS=40\n",
              "POST /api/env: file untouched on 400")
        check(events.current_seq() == seq0, "POST /api/env: no event on failure")

        r = client.post("/api/env", json={"updates": {"MADE_UP": "1"}})
        check(r.status_code == 400 and "unknown" in r.json()["detail"], "POST /api/env: 400 on unknown key")

        r = client.post("/api/env", json={"updates": {"MAX_STEPS": "30", "HEADLESS": "true"}})
        check(r.status_code == 200, "POST /api/env: 200 on valid save")
        res = r.json()
        check(sorted(res["changed"]) == ["HEADLESS", "MAX_STEPS"], "POST /api/env: changed list")
        check(res["backup"] and Path(res["backup"]).exists(), "POST /api/env: backup path returned")
        got = [e for e in events.snapshot(seq0) if e["kind"] == "config_changed"]
        check(bool(got) and got[-1].get("restart_required") is True,
              "POST /api/env: config_changed broadcast with restart_required")
        check("MAX_STEPS" in got[-1]["changed"], "POST /api/env: event carries changed keys")

        r = client.get("/api/env/diff")
        check(r.status_code == 200, "GET /api/env/diff: 200")
        dd = {d["key"]: d for d in r.json()["diffs"]}
        check(dd.get("MAX_STEPS", {}).get("in_env") == "30", "GET /api/env/diff: env value shown")

        r = client.get("/api/env/groups")
        check(r.status_code == 200, "GET /api/env/groups: 200")
        groups = r.json()["groups"]
        check(all("value" not in k for g in groups for k in g["keys"]),
              "GET /api/env/groups: metadata only, no live values")

    # final: the real project .env was never the target
    check(str(real_env_path()) != str(envp), "sandbox: real .env untouched")

    print(f"SETTINGS/ENV PASS ({_CHECKS} checks)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
