"""Throwaway: resolve the pending approval cards on one session, atomically.

Reads /api/sessions/<id> for the CURRENT approval object and posts the verdict
in the same process, retrying on stale-card 409s. Questions get a go-ahead
reply; action/done cards get approved.
"""
import json
import sys
import time
import urllib.request

BASE = "http://127.0.0.1:8765"
SID = sys.argv[1] if len(sys.argv) > 1 else ""
REPLY = ("Yes, go ahead. Only proceed if it is a legitimate free or "
         "paid download; if it needs payment or login, tell me and stop.")


def get(path: str):
    with urllib.request.urlopen(BASE + path, timeout=10) as r:
        return json.loads(r.read())


def post(path: str, body: dict):
    data = json.dumps(body).encode()
    req = urllib.request.Request(BASE + path, data=data,
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return json.loads(r.read()), None
    except urllib.error.HTTPError as e:
        return None, e.read().decode()


def main() -> int:
    resolved = 0
    for _ in range(30):
        s = get(f"/api/sessions/{SID}")
        ap = s.get("approval")
        if not ap:
            print(f"no pending card (status={s.get('status')})")
            return 0
        aid = ap.get("approval_id")
        kind = ap.get("kind")
        body = ({"approval_id": aid, "action": "reply", "reply": REPLY}
                if kind == "question"
                else {"approval_id": aid, "action": "approve"})
        out, err = post(f"/api/sessions/{SID}/approval", body)
        if out:
            resolved += 1
            print(f"resolved {kind}: {str(ap.get('params'))[:70]}")
            time.sleep(2)  # let the agent take its next step
        else:
            print(f"stale ({err[:60] if err else '?'}) - retrying")
            time.sleep(0.5)
    print(f"resolved {resolved} cards, still hitting churn - giving up")
    return 1


if __name__ == "__main__":
    sys.exit(main())
