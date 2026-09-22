"""The gatekeeper: decides which browser actions are safe and which need a human.

Every action the agent tries to execute passes through `classify`. Anything above
Risk.LOW is held at the approval gate in the web UI before it runs. Sensitive
data (passwords, card numbers, verification codes, ...) always lands at the
gate no matter which action carries it, and multi-field sensitive forms are
escalated to HIGH.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from enum import IntEnum


class Risk(IntEnum):
    LOW = 0
    MEDIUM = 1
    HIGH = 2

    @property
    def label(self) -> str:
        return {0: "low", 1: "medium", 2: "high"}[int(self)]


@dataclass
class Decision:
    risk: Risk
    reasons: list[str] = field(default_factory=list)
    key_type: list[str] | None = None


# (pattern, force_high). Matched case-insensitively as plain substrings, except
# short single words (<=5 chars, no space) which use word boundaries so e.g.
# "pin" doesn't match inside "pinterest".
# force_high=True marks identity / money / verification-code material: even a
# single field with this name is treated as HIGH risk.
_SENSITIVE: tuple[tuple[str, bool], ...] = (
    ("password", False), ("passwd", False), ("pwd", False),
    ("passphrase", True), ("pass phrase", True), ("passcode", True),
    ("pin", False),
    ("security code", True), ("verification code", True), ("verify code", True),
    ("one-time code", True), ("one time code", True), ("one-time password", True),
    ("otp", True), ("2fa", True), ("two-factor", True), ("two factor", True),
    ("twofactor", True), ("email code", True), ("sms code", True),
    ("cvv", True), ("cvc", True), ("card number", True), ("credit card", True),
    ("debit card", True), ("bank account", True), ("routing number", True),
    ("account number", True), ("iban", True), ("sort code", True),
    ("ssn", True), ("social security", True),
    ("api key", False), ("api-key", False), ("apikey", False),
    ("secret", False), ("token", False), ("auth", False), ("credential", False),
    ("license key", False), ("serial number", False),
    ("recovery code", True), ("recovery phrase", True), ("seed phrase", True),
    ("captcha", True),
)

# Actions whose name contains one of these fragments are inherently
# state-changing. First matching fragment wins. Names follow browser-use
# 0.13.x registry actions (click, input, select_dropdown, upload_file, ...);
# fragments are kept loose so custom tools with similar names are covered too.
_ACTION_RULES: tuple[tuple[str, Risk, str], ...] = (
    ("submit", Risk.HIGH, "submits data to a website"),
    ("form", Risk.HIGH, "fills or submits form data"),
    ("delete", Risk.HIGH, "deletes something"),
    ("evaluate", Risk.HIGH, "executes arbitrary JavaScript in the page"),
    ("close_window", Risk.HIGH, "closes a desktop window (possible unsaved data)"),
    ("click", Risk.MEDIUM, "clicking can navigate, submit, or purchase"),
    ("input", Risk.MEDIUM, "types text into a page"),
    ("type", Risk.MEDIUM, "types text into a page"),
    ("write", Risk.MEDIUM, "writes text or files"),
    ("upload", Risk.MEDIUM, "uploads a file from this computer"),
    ("send_keys", Risk.MEDIUM, "sends key presses to the page"),
    ("press_key", Risk.MEDIUM, "sends key presses to the page"),
    ("key", Risk.MEDIUM, "sends key presses to the page"),
    ("select", Risk.MEDIUM, "changes a form control"),
    ("dropdown", Risk.MEDIUM, "changes a form control"),
    ("download", Risk.MEDIUM, "downloads a file to this computer"),
    ("spreadsheet", Risk.HIGH, "writes a file to the real filesystem"),
    ("close", Risk.MEDIUM, "closes a browser tab"),
    ("rename", Risk.MEDIUM, "renames something"),
    ("replace", Risk.MEDIUM, "replaces existing content"),
)

# Actions that are read-only or harmless even though the gatekeeper has no
# specific rule for them. Anything not listed here and not matched above is
# treated as MEDIUM (conservative default).
_KNOWN_SAFE = {
    "navigate", "search", "search_page", "go_back", "find_elements",
    "find_text", "dropdown_options", "extract", "screenshot", "save_as_pdf",
    "scroll", "switch", "wait", "no_op", "done", "complete", "ask_user",
    "read_file", "list_filesystem", "search_web",
    # Desktop read-only probes (registered only when DESKTOP_CONTROL is on).
    "desktop_screen_info", "desktop_list_windows", "desktop_screenshot",
}

# Desktop actions that change something on the real machine. These are always
# gated: the trusted-domain fast-path never applies outside the browser.
_DESKTOP_MUTATING = frozenset({
    "desktop_click", "desktop_type", "desktop_press", "desktop_scroll",
    "desktop_focus_window", "desktop_close_window",
})


def is_desktop_action(action_name: str) -> bool:
    """True for any desktop_* action (read-only or mutating)."""
    return action_name.startswith("desktop_")

# URL/text fragments that indicate accounts-or-payments territory.
_URL_FRAGMENTS = (
    "login", "log-in", "signin", "sign-in", "signup", "sign-up", "register",
    "checkout", "payment", "billing", "purchase", "subscribe", "two-factor",
    "verify-account",
)

SYSTEM_RULES_PROMPT = """

SUPERVISION RULES (mandatory):
1. The gate shows your mutating actions (clicks, typing, form fills) to the human AUTOMATICALLY - never announce them, never ask permission for them, and never call ask_user to request approval: if a click/typing/navigation step needs approval, the UI already shows that card by itself. Requests may be APPROVED, EDITED, DENIED, or CANCELLED by the human. If an action is denied, never retry it or work around it - change approach or call done.
2. Never solve CAPTCHAs, never bypass bot detection, and never automate 2FA/verification codes. If a CAPTCHA, 2FA prompt, email/SMS verification, or payment step appears, call ask_user and wait for the human to handle it.
3. Use ask_user whenever you need credentials (passwords, PINs, codes) or are unsure what to do. Never guess credentials.
4. Use the search action for web searches instead of navigating to a search engine and typing a query.
5. When the task is complete - or impossible - call done with a short summary of what you did and what is left.
6. If desktop_* actions are available, they move the REAL mouse, type into REAL windows and focus/close REAL apps. Use them only when the task truly needs the desktop, probe first with desktop_screenshot / desktop_screen_info / desktop_list_windows, aim desktop_click at coordinates returned by desktop_screenshot rather than guessing, never press ctrl+alt+delete or similar system shortcuts, and never type credentials - use ask_user and let the human type them.
7. Work inside the ONE browser window that was opened for you. Never pass new_tab=true to navigate - stay in the current tab (the human watches that window). Do not open, focus or close browser windows or other tabs; the human closes tabs themselves. If a page needs to be revisited, navigate the current tab instead of opening another one.
8. ask_user is ONLY for questions a human must answer or values only a human may type (passwords, PINs, verification codes, a choice the task text does not settle). NEVER use ask_user to ask whether you may navigate, click, fill a form, or continue - just do it. The approval gate handles permission; a "Do you approve...?" ask_user question is always wrong and will be auto-denied.
"""

_TASK_TRIGGERS: tuple[tuple[str, str], ...] = (
    (r"\b(buy|purchas\w*|checkout|order|pay)\b", "purchases/payments"),
    (r"\b(sign ?up|register|create (an )?account|new account)\b", "account creation"),
    (r"\b(delete|remove|deactivate|unsubscribe)\b", "deletion/removal"),
    (r"\b(log ?in|sign ?in|password)\b", "logins"),
    (r"\b(submit|apply|enroll|send)\b", "form submissions"),
)


def build_task_policy(task_text: str) -> str:
    """Task-aware policy bullets injected into the agent's task prompt."""
    low = (task_text or "").lower()
    hits = [label for pattern, label in _TASK_TRIGGERS if re.search(pattern, low)]
    bullets: list[str] = []
    if hits:
        bullets.append(
            "This task involves " + ", ".join(sorted(set(hits)))
            + ". Every related action will be shown to the human for approval - never try to bypass, autocomplete, or retry around a denial."
        )
    if re.search(r"\b(sign ?up|register|create (an )?account)\b", low):
        bullets.append(
            "For account creation: fill fields one at a time, and let the human type passwords and verification values - call ask_user for any secret."
        )
    if re.search(r"captcha|bypass|stealth|undetected|anti-?bot|bot detection|evade", low):
        bullets.append(
            "Do NOT attempt to solve CAPTCHAs or evade bot detection. When a CAPTCHA/verification appears, call ask_user and wait for the human to handle it manually."
        )
    if re.search(r"password|passphrase|api key|credit card|cvv|ssn", low):
        bullets.append(
            "The task text mentions sensitive data - never repeat secret values in your output or logs; use ask_user to let the human provide them."
        )
    if not bullets:
        return ""
    return "TASK-SPECIFIC POLICY:\n" + "\n".join(f"- {b}" for b in bullets) + "\n"


def _find_sensitive(text: str) -> tuple[list[str], list[str]]:
    low = (text or "").lower()
    keys: list[str] = []
    strict: list[str] = []
    for pattern, force_high in _SENSITIVE:
        if len(pattern) <= 5 and " " not in pattern:
            hit = re.search(rf"\b{re.escape(pattern)}\b", low)
        else:
            hit = pattern in low
        if hit:
            (strict if force_high else keys).append(pattern)
    # Raw values: long digit runs look like card/account numbers regardless of
    # field names (13-19 digits, optionally space/dash separated). More gating
    # on false positives is acceptable; missing one is not.
    if re.search(r"\b\d(?:[ -]?\d){12,18}\b", low):
        strict.append("long digit sequence (card/account number?)")
    return keys, strict


def classify(action_name: str, params: dict | None, url: str = "") -> Decision:
    """Risk-score one agent action.

    HIGH always gates. MEDIUM gates unless the browser is currently on a
    trusted domain. LOW (read-only browsing/searching/scrolling) runs freely.
    """
    params_text = json.dumps(params, default=str) if params else ""
    keys, strict = _find_sensitive(params_text)
    url_keys, url_strict = _find_sensitive(url)
    keys += url_keys
    strict += url_strict

    reasons: list[str] = []
    key_type: list[str] | None = None
    risk = Risk.LOW

    if strict:
        key_type = sorted(set(strict + keys))
        risk = Risk.HIGH
        reasons.append("handles sensitive data: " + ", ".join(key_type))
    elif keys:
        key_type = sorted(set(keys))
        risk = Risk.HIGH if len(key_type) > 1 else Risk.MEDIUM
        reasons.append("handles sensitive data: " + ", ".join(key_type))

    name = action_name.lower()
    if name in _DESKTOP_MUTATING:
        reasons.append("controls the real desktop (keyboard/mouse/windows)")
    if name == "done":
        # Always gated by the runner (nothing finishes silently).
        return Decision(risk=Risk.MEDIUM,
                        reasons=["completes the task (always requires your confirmation)"],
                        key_type=None)
    for fragment, rule_risk, why in _ACTION_RULES:
        if fragment in name:
            if rule_risk > risk:
                risk = rule_risk
            reasons.append(why)
            break
    else:
        if name not in _KNOWN_SAFE:
            risk = max(risk, Risk.MEDIUM)
            reasons.append("unrecognized action - treated as potentially state-changing")

    url_hit: str | None = None
    haystack = params_text + " " + (url or "").lower()
    for fragment in _URL_FRAGMENTS:
        if fragment in haystack.lower():
            url_hit = fragment
            if risk < Risk.MEDIUM:
                risk = Risk.MEDIUM
            reasons.append(f"references an accounts/payments area (\"{fragment}\")")
            break

    # Typing into a login/checkout/register page escalates to HIGH: whatever
    # the value is, that is where credentials and payment details belong.
    if url_hit and risk < Risk.HIGH and any(f in name for f in ("input", "type", "write", "key")):
        risk = Risk.HIGH
        reasons.append("typing into an accounts/payments page")

    return Decision(risk=risk, reasons=reasons, key_type=key_type)
