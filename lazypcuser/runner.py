"""Agent runner: wraps browser-use's Tools registry so every action is gated.

The agent runs as one asyncio task on the server's event loop (browser-use,
Playwright and the LangChain OpenAI client are all async-native). The
registry's `execute_action` is wrapped (plain object, instance-attr shadowing)
so that:

- read-only actions (navigate, search, extract, scroll, find_*, …) run freely,
- mutating actions (click, input, select_dropdown, upload_file, close,
  send_keys, evaluate, file writes, …) are held at the web-UI approval gate
  until you approve / edit / deny / cancel,
- sensitive data (passwords, card numbers, verification codes, …) always gates,
- localhost + TRUSTED_DOMAINS skip the gate for non-HIGH risk actions,
- the human's ask_user replies are never written to logs or events.
- the built-in `done` is replaced by one that asks for approval first.

Since 0.10 every task runs inside the ONE shared browser window managed by
browserpool.py — tasks get their own tab in that window instead of each task
launching its own window. Tab management actions stay gated, and navigate is
pinned to the current tab so the agent can never spawn extra windows.

No CAPTCHA-solving or bot-detection evasion exists anywhere in this code.
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import time
import uuid
from urllib.parse import urlsplit

from . import events
from .browserpool import configure_pool
from .config import get_settings
from .gate import (SYSTEM_RULES_PROMPT, Risk, _DESKTOP_MUTATING,
                   build_task_policy, classify, is_desktop_action)
from .instructions import prompt_block as standing_prompt_block
from .session import Session, _FINAL_STATUSES

logger = logging.getLogger(__name__)

BUILTIN_TRUSTED = {"localhost", "127.0.0.1", "::1", "0.0.0.0"}

# browser-use 0.13.x registered actions that are read-only or harmless.
_SAFE_ACTIONS = {
    "navigate", "search", "search_page", "go_back", "find_elements",
    "find_text", "dropdown_options", "extract", "screenshot", "save_as_pdf",
    "scroll", "switch", "wait", "read_file",
}

# browser-use 0.13.x actions that change page/app state. Also gated: anything
# not in _SAFE_ACTIONS (conservative default), and all HIGH-risk actions.
_MUTATING_ACTIONS = {
    "click", "input", "select_dropdown", "upload_file", "send_keys", "close",
    "evaluate", "write_file", "replace_file",
}

# Registered by us and already self-gating inside their handlers - the wrapper
# must let them straight through or they would gate twice.
_SELF_GATING = {"done", "ask_user"}

# Auto mode's middle tier: MEDIUM-risk actions that stay gated even in auto
# mode, because "MEDIUM" is also the classifier's conservative default and
# these act outside the page-sandbox on real files or real code:
#   upload_file / write_file / replace_file - the local filesystem
#   evaluate                               - arbitrary page JS
#   close                                  - can drop another task's tab
# Everything else MEDIUM (click, input, type_text, select_dropdown, scroll,
# send_keys) is the boring browse-and-fill loop auto mode exists to free.
_AUTO_NEVER = {"upload_file", "write_file", "replace_file", "close", "evaluate"}


def _host_of(url: str) -> str:
    try:
        host = (urlsplit(url).hostname or "").lower()
    except ValueError:
        return ""
    return host[4:] if host.startswith("www.") else host


def _domain_matches(host: str, pattern: str) -> bool:
    return host == pattern or host.endswith("." + pattern)


def _is_trusted(url: str, extra: set[str]) -> bool:
    host = _host_of(url)
    if not host:
        return True  # about:blank, chrome://, etc.
    if host in BUILTIN_TRUSTED:
        return True
    return any(_domain_matches(host, pat) for pat in extra if pat)


async def _snapshot_url(agent) -> str:
    try:
        return await agent.browser_session.get_current_page_url() or ""
    except Exception:
        return ""


class _GatedRegistry:
    """Wraps browser-use's Registry.execute_action with the approval gate."""

    def __init__(self, original, session: Session):
        self._original = original
        self._session = session
        # Progress watchdog: fingerprints every action and intervenes when the
        # agent repeats the exact same one without progress (see _StuckWatch).
        self._watch = _StuckWatch(session)

    async def execute_action(self, action_name: str, params: dict | None,
                             browser_session=None, page_extraction_llm=None,
                             file_system=None, sensitive_data=None,
                             available_file_paths=None, extraction_schema=None):
        from browser_use import ActionResult

        session = self._session
        params = dict(params or {})
        if session.stop_requested:
            raise RuntimeError("Stop requested by user")

        # One-tab policy: every navigation reuses the current tab. Prompt
        # rule 7 tells the model, and this choke point enforces it - a small
        # local model will still occasionally emit new_tab=true. This is why
        # tasks move through tabs inside the one window instead of spawning
        # new windows/tabs.
        if action_name == "navigate":
            params["new_tab"] = False

        url = await _snapshot_url(session.agent)

        # Our own done/ask_user handle their approval inside the handler.
        if action_name in _SELF_GATING:
            if action_name == "ask_user":
                # Question cards bypass check() (they gate themselves), so a
                # ask-permission loop would re-card the human forever. The
                # question-streak tracker intervenes: reminder reply -> deny
                # with diagnosis -> clean stop.
                q_verdict = await self._watch.check_question(
                    str(params.get("question") or ""))
                if q_verdict is not None:
                    await session.emit(
                        "action_result", action=action_name, gated=False,
                        seconds=0.0, extracted=_first_extracted(q_verdict))
                    return q_verdict
            result = await self._original(
                action_name, params,
                browser_session=browser_session,
                page_extraction_llm=page_extraction_llm,
                file_system=file_system,
                sensitive_data=sensitive_data,
                available_file_paths=available_file_paths,
                extraction_schema=extraction_schema,
            )
            await session.emit("action_result", action=action_name, gated=False,
                               seconds=0.0, extracted=_first_extracted(result))
            return result

        # The built-in `done` is excluded from Tools and re-registered by us,
        # so it arrives here only via _SELF_GATING above.
        is_mutating = action_name in _MUTATING_ACTIONS or action_name not in _SAFE_ACTIONS
        decision = classify(action_name, params, url=url)
        trusted = _is_trusted(url, get_settings().extra_trusted_domains)
        should_gate = decision.risk == Risk.HIGH or (is_mutating and not trusted)
        if is_desktop_action(action_name) and action_name in _DESKTOP_MUTATING:
            # Desktop mutations are always gated, trusted-domain or not: what
            # page the agent is on says nothing about what is on the screen.
            should_gate = True
        # Auto mode (GATE_MODE=auto / the header pill): MEDIUM-risk mutating
        # actions (clicks, typing, form fills) run without a card, on any
        # site - that everyday browse-and-fill loop is exactly the nagging
        # this mode exists to remove. The floor still always asks: HIGH risk,
        # sensitive data (any key_type - even a lone password field
        # classifies MEDIUM), desktop mutations, and `done`. The middle tier
        # (_AUTO_NEVER: file writes/uploads, evaluate, close) also stays
        # gated in auto mode - MEDIUM is the classifier's conservative
        # default, and these act on real files or real code, not the page.
        auto_ran = (get_settings().gate_mode == "auto" and should_gate
                    and decision.risk == Risk.MEDIUM
                    and not decision.key_type
                    and action_name not in _AUTO_NEVER
                    and action_name not in _SELF_GATING
                    and not (is_desktop_action(action_name)
                             and action_name in _DESKTOP_MUTATING))
        if auto_ran:
            should_gate = False

        if auto_ran:
            await session.emit("action_auto", action=action_name,
                               risk=decision.risk.label, url=url,
                               reasons=decision.reasons)
        elif should_gate:
            await session.emit("action", action=action_name, params=params,
                               risk=decision.risk.label, gated=True,
                               reasons=decision.reasons)
            verdict = await session.request_approval(
                kind="action", action=action_name, params=params,
                decision=decision, url=url)
            choice = verdict.get("action")
            if choice == "cancel":
                comment = verdict.get("comment") or "Cancelled by user"
                session.stop_requested = True
                await session.emit("cancelled", action=action_name, comment=comment)
                # Tools.act() catches plain exceptions and turns them into error
                # ActionResults the agent would happily keep working through -
                # cancel the agent task itself for a real stop.
                task = asyncio.current_task()
                if task is not None:
                    task.cancel()
                raise RuntimeError(comment)
            if choice == "deny":
                reason = (verdict.get("comment")
                          or "Denied by the human - do not retry this action; "
                             "change approach or call done.")
                await session.emit("denied", action=action_name, comment=reason)
                # A real ActionResult (not an exception) so the LLM reads the
                # denial and adapts instead of crashing the step.
                return ActionResult(extracted_content=reason, include_in_memory=True)
            if verdict.get("params"):
                params = verdict["params"]

        # Stuck-run watchdog: intercept exact back-to-back repeats BEFORE the
        # gate so the diagnosis travels in the deny path the agent already
        # understands (and the human is spared card #4 of the same click).
        # _SELF_GATING handled their own flow above.
        if action_name not in _SELF_GATING:
            watch_verdict = await self._watch.check(action_name, params)
            if watch_verdict is not None:
                await session.emit("action_result", action=action_name,
                                   gated=False, seconds=0.0,
                                   extracted=_first_extracted(watch_verdict),
                                   comment=session._last_watch_comment)
                return watch_verdict

        started = time.monotonic()
        try:
            result = await self._original(
                action_name, params,
                browser_session=browser_session,
                page_extraction_llm=page_extraction_llm,
                file_system=file_system,
                sensitive_data=sensitive_data,
                available_file_paths=available_file_paths,
                extraction_schema=extraction_schema,
            )
        except Exception as exc:
            await session.emit("action_error", action=action_name,
                               error=f"{type(exc).__name__}: {exc}")
            raise
        await session.emit("action_result", action=action_name,
                           gated=bool(should_gate),
                           seconds=round(time.monotonic() - started, 2),
                           extracted=_first_extracted(result))
        return result


# Legitimately repeatable actions: identical consecutive scrolls/waits are
# normal browsing (paging through a long page), not loops. Everything else
# repeating back-to-back with identical parameters is the no-progress pattern.
_WATCH_EXEMPT = {"scroll", "wait"}


class _StuckWatch:
    """Detects no-progress runs and hands them back to the human.

    Diagnosed from the human test: task 2 clicked a stale element index 3x
    and task 4 attempted create_spreadsheet 7+ times in mangled shapes -
    small models loop on the same (action, params) when the page doesn't
    change or the schema keeps rejecting them. Nothing else in the app
    detects this: approvals record WHAT the human decided, not whether the
    agent is making progress between decisions.

    Detection: a STREAK of the exact same (action, params) back-to-back.
    Any different action in between breaks the streak (the agent demonstrably
    moved on); _WATCH_EXEMPT actions never count. Counting is deliberate
    even when a human would have approved the repeat: the point is to stop
    endless approve-and-retry cycles from exhausting both of them - and the
    question card below is the human's override path.

    Ladder on streak length (limit = STUCK_REPEAT_LIMIT, default 3):
      streak < limit      pass through (the normal gate still sees them)
      streak == limit     deny with a diagnosis comment (the designed
                          feedback path - the agent reads it and changes tack)
      streak == limit+1   question card: the human replies with guidance or
                          cancels; the reply becomes the deny comment
      streak limit+2..stop-1
                          deny again (generic diagnosis)
      streak >= stop_after clean stop (STUCK_STOP_AFTER, default 6):
                          stop_requested + the should_stop_callback picked up
                          by agent.step() raise InterruptedError - which
                          browser-use treats as normal flow, so the run
                          archives as done with the diagnosis in result_text.

    Disabled entirely with STUCK_REPEAT_LIMIT=0.
    """

    def __init__(self, session: Session):
        self.session = session
        self._current: tuple | None = None   # fingerprint of the active streak
        self._streak = 0
        # Parallel tracker for question cards (ask_user): the self-gating
        # branch bypasses check(), so without this a model stuck in a
        # "Do you approve...?" loop would re-card the human forever (the
        # 2026-09-18 eBay incident: the same question asked twice in a row,
        # 14s apart, after the human had already answered it).
        self._q_current: str | None = None   # fingerprint of the active question streak
        self._q_streak = 0

    def note(self, text: str) -> None:
        notes = self.session.watch_notes
        notes.append(text)
        del notes[:-4]  # keep the last four; newest last

    def _fp(self, action: str, params: dict) -> tuple:
        try:
            blob = json.dumps(params, sort_keys=True, default=str)
        except (TypeError, ValueError):
            blob = str(params)
        return (action, blob)

    def _deny(self, action: str, diagnosis: str) -> ActionResult:
        from browser_use import ActionResult

        self.note(f"{action} x{self._streak}: denied - {diagnosis}")
        comment = (f"watchdog: repeated {action} x{self._streak} with no "
                   f"progress - {diagnosis}")
        self.session._last_watch_comment = comment
        return ActionResult(
            extracted_content=(
                f"[watchdog] You have now tried {action} with these exact "
                f"parameters {self._streak} times in a row without progress. "
                f"{diagnosis} Do NOT repeat this exact action - change your "
                "approach (re-find elements, re-extract state, adjust "
                "parameters) or call done with what you have. If you were "
                "asking the human for permission, stop: the approval gate "
                "already handles that - never use ask_user to request "
                "permission to act."
            ),
            include_in_memory=True,
        )

    async def check(self, action: str, params: dict) -> ActionResult | None:
        """None = let the action proceed; an ActionResult = deny with diagnosis."""
        settings = get_settings()
        limit = settings.stuck_repeat_limit
        if limit <= 0 or action in _WATCH_EXEMPT:
            return None
        fp = self._fp(action, params)
        if fp == self._current:
            self._streak += 1
        else:
            self._current = fp
            self._streak = 1
        repeats = self._streak - 1  # repeats beyond the first occurrence
        if repeats < limit:
            return None
        stop_after = max(settings.stuck_stop_after, limit + 2)
        if repeats >= stop_after:
            # Ladder exhausted: end the run cleanly. The agent's next step
            # (via the should-stop callback) raises InterruptedError, which
            # browser-use treats as normal flow - the run archives as done.
            self.session.stop_requested = True
            self.session._watchdog_stopped = True
            self.note("watchdog stopped the run")
            return self._deny(
                action,
                "The watchdog stopped this run: the same action with the "
                "same parameters kept repeating without progress.")
        if repeats == limit + 1:
            # Still looping after a diagnosis denial: wake the human with a
            # real question card. The reply becomes the deny comment (free-form
            # steering); cancel stops the task - the designed verbs.
            self.note(f"asked human about {action} loop")
            await self.session.emit("action", action=action, params=params,
                                    risk="info", gated=True,
                                    reasons=["watchdog: repeated action with no progress"])
            verdict = await self.session.request_approval(
                kind="question", action="ask_user",
                params={"question": (
                    f"The agent is stuck: it has repeated \u201c{action}\u201d "
                    f"{self._streak} times in a row with identical parameters "
                    "without progress. How should it proceed? Reply with "
                    "guidance (e.g. \u201cthe file already saved - call done "
                    "now\u201d, \u201ctry a different page\u201d) and it continues; "
                    "Cancel ends the task."),
                },
                decision=classify("ask_user", {}),
                url=await _snapshot_url(self.session.agent),
            )
            choice = verdict.get("action")
            if choice == "cancel":
                comment = verdict.get("comment") or "Cancelled at the watchdog card"
                self.session.stop_requested = True
                await self.session.emit("cancelled", action=action, comment=comment)
                return self._deny(action, f"human cancelled the task: {comment}")
            guidance = (verdict.get("reply") or verdict.get("comment")
                        or "The human says: keep going, but stop repeating the "
                           "same action unchanged.")
            self.note(f"human guidance: {guidance[:60]}")
            return self._deny(action, f"the human was asked and said: {guidance}")
        # limit+1 < repeats < stop_after: inside the ladder, keep denying.
        return self._deny(action, "the same attempt already failed repeatedly")

    async def check_question(self, question: str) -> ActionResult | None:
        """Streak detection for question cards (ask_user), tuned for cards.

        A CARD costs the human attention, so the rungs are softer than the
        action ladder - intervention starts AT the limit (no extra cards
        stacked in front of the human):
          repeats < limit          pass through (fresh questions are legitimate
                                   - e.g. CAPTCHA, then a credentials ask)
          repeats == limit         inject the reminder answer into the card
                                   (the agent reads it; no extra interruption
                                   is placed in front of the human)
          repeats == limit + 1     deny with a diagnosis and steer to done
          repeats >= limit + 2     clean stop (same machinery as the action
                                   ladder's final rung)
        A different question resets the streak - a loop is back-to-back
        repetition of the same card.
        """
        from browser_use import ActionResult

        settings = get_settings()
        limit = settings.stuck_repeat_limit
        if limit <= 0:
            return None
        if question != self._q_current:
            self._q_current = question
            self._q_streak = 1
        else:
            self._q_streak += 1
        repeats = self._q_streak - 1
        if repeats < limit:
            return None
        if repeats == limit:
            # Same card again: the human has already been shown it `limit`
            # times. Don't stack another card - return the reminder as this
            # invocation's "reply" so the agent reads it and the human is
            # spared card N+1.
            self.note("repeated question card; reminder injected as the reply")
            return ActionResult(
                extracted_content=(
                    "[watchdog] You already asked this exact question and the "
                    "human's answer is on its way. Do NOT re-ask it - work with "
                    "the reply you received, adapt, or call done with what you "
                    "have. If you were asking permission to navigate/click/type: "
                    "the approval gate handles that automatically - just act."),
                include_in_memory=True,
            )
        if repeats == limit + 1:
            self.note("repeated question card; denied with diagnosis")
            await self.session.emit("question_loop", action="ask_user",
                                    repeats=self._q_streak)
            return ActionResult(
                extracted_content=(
                    "[watchdog] You have asked the human this exact question "
                    f"{self._q_streak} times in a row. Re-asking will not change "
                    "the answer. Decide with what you know, or call done with an "
                    "honest summary of what is done and what is blocked."),
                include_in_memory=True,
            )
        # repeats >= limit + 2: the run cannot progress - end it cleanly (the
        # should-stop callback turns this into a done-with-note archive).
        self.session.stop_requested = True
        self.session._watchdog_stopped = True
        self.note("watchdog stopped the run (repeated question cards)")
        return ActionResult(
            extracted_content=(
                "[watchdog] This run is over: the same question was repeated "
                "without progress. Call done with an honest summary."),
            include_in_memory=True,
        )


def _first_extracted(result) -> str:
    try:
        item = result[-1] if isinstance(result, list) and result else result
        text = getattr(item, "extracted_content", None) or (str(item) if item else "")
        text = str(text).strip()
        return text[:400] + ("…" if len(text) > 400 else "")
    except Exception:
        return ""


def build_llm():
    # browser-use 0.13 ships its own native provider classes (no LangChain).
    # Any OpenAI-compatible endpoint works: Ollama, LM Studio, vLLM, ...
    from browser_use import ChatOpenAI

    settings = get_settings()
    return ChatOpenAI(
        model=settings.model,
        base_url=settings.base_url,
        api_key=settings.api_key,
        temperature=0.0,
        timeout=180,
        max_retries=2,
        dont_force_structured_output=settings.dont_force_structured_output,
    )


# --------------------------------------------------------------------------- result validation
# Pilo-style validate step: the agent's `done` summary is a self-report, and
# small models report success without having accomplished the goal. Before the
# done card reaches the human, a second LLM call grades the claim against the
# task. PASS -> normal done card. FAIL -> the agent gets the objection (it
# keeps working) and the human sees what was flagged.

class _Validator:
    """Grades the agent's completion claim against the task (independent LLM call)."""

    PROMPT = (
        "You are a strict, skeptical supervisor. The agent was given this task:\n"
        "--- TASK ---\n{task}\n--- END TASK ---\n\n"
        "The agent claims it finished and reports:\n--- CLAIM ---\n{claim}\n--- END CLAIM ---\n\n"
        "Grade ONLY whether the claim shows the task's goal was actually "
        "accomplished. Judge only what the claim itself says happened; do not "
        "invent requirements or demand proof the claim does not mention.\n"
        "Reply with EXACTLY one word:\n"
        "PASS - the claim describes completing the task's goal;\n"
        "FAIL - the claim admits part of the task was not done, hedges, or "
        "describes giving up.\n"
        "Your reply must be the single word PASS or FAIL and nothing else."
    )

    def __init__(self, llm):
        self.llm = llm
        self.last_fail_reason = None

    async def check(self, task: str, claim: str) -> bool:
        # Import at call time but OUTSIDE the try: a missing symbol in a
        # browser-use bump is a code error and must surface, not fail open.
        from browser_use.llm.messages import UserMessage
        messages = [UserMessage(content=self.PROMPT.format(
            task=task[:2000], claim=claim[:2000]))]
        try:
            response = await self.llm.ainvoke(messages)
        except Exception as exc:  # noqa: BLE001
            # A validator OUTAGE must never block a genuinely finished task.
            self.last_fail_reason = f"validator unavailable (fail-open): {type(exc).__name__}"
            return True
        raw = (getattr(response, "completion", "") or "").strip().upper()
        # Tolerant grading: small local models pad their answers ("PASS - the
        # claim is reasonable."). A reply that CONTAINS FAIL is a fail;
        # otherwise only a reply that contains PASS counts. A chatty or
        # scripted non-answer (e.g. JSON) must not fail the claim - an
        # unparseable reply is indistinguishable from an outage, so it
        # fails open with a diagnosable reason.
        if "FAIL" in raw:
            ok = False
        elif "PASS" in raw:
            ok = True
        else:
            ok = True  # fail-open, diagnosable
        self.last_fail_reason = None if ok else (
            raw[:120] or "empty validator reply")
        if ok and "PASS" not in raw:
            self.last_fail_reason = f"unparseable validator reply (fail-open): {raw[:80]}"
        return ok


def _validator(session) -> _Validator:
    """Per-session validator (cached), or None when disabled."""
    if not get_settings().result_validation:
        return None
    v = getattr(session, "_validator", None)
    if v is None:
        v = _Validator(build_llm())
        session._validator = v
    return v


def build_tools(session: Session):
    from browser_use import ActionResult, Tools

    tools = Tools()

    # Registering `done` again overwrites the built-in with our gated version
    # (exclude_actions would also block our own re-registration).
    @tools.action(
        description="Complete the task. Only report actions you performed and "
                    "data you extracted. Requires the human's confirmation, so "
                    "make the summary useful: what you did, what you found, "
                    "what is left.",
        terminates_sequence=True,
    )
    async def done(text: str = "Task finished.", success: bool = True) -> ActionResult:
        # Independent validation BEFORE the human sees the card: a self-reported
        # "done" from a small model often hedges or admits partial work. A FAIL
        # bounces back to the agent with the objection (the human only sees the
        # flagged card if the agent still insists afterwards).
        validator = _validator(session)
        if validator is not None and success:
            ok = await validator.check(session.task, text)
            if not ok:
                reason = (
                    "Your completion claim did not pass validation "
                    f"(flag: {validator.last_fail_reason}). Re-check the actual "
                    "goal: finish the missing part, or report honestly what is "
                    "done and what is not."
                )
                await session.emit("validation_failed", action="done",
                                   reason=validator.last_fail_reason)
                return ActionResult(is_done=False, success=False,
                                    extracted_content=reason, include_in_memory=True)
        verdict = await session.request_approval(
            kind="action", action="done",
            params={"summary": text},
            decision=classify("done", {}),
            url=await _snapshot_url(session.agent),
        )
        if verdict.get("action") == "cancel":
            comment = verdict.get("comment") or "Cancelled at the done card"
            session.stop_requested = True
            await session.emit("cancelled", action="done", comment=comment)
            task = asyncio.current_task()
            if task is not None:
                task.cancel()
            raise RuntimeError(comment)
        if verdict.get("action") == "deny":
            reason = (verdict.get("comment")
                      or "Denied - do not finish yet. Continue working, change "
                         "approach, or explain what is blocking you.")
            await session.emit("denied", action="done", comment=reason)
            return ActionResult(is_done=False, success=False,
                                extracted_content=reason, include_in_memory=True)
        session.result_text = text
        return ActionResult(is_done=True, success=bool(success),
                            extracted_content=text, long_term_memory=text,
                            include_in_memory=True)

    @tools.action(
        description="Ask the human supervisor a question, or request a value only "
                    "the human should provide (passwords, PINs, one-time codes, "
                    "2FA/email verification). ALWAYS call this when a CAPTCHA, "
                    "2FA prompt or email/SMS verification appears so the human can "
                    "complete it manually, and never guess credentials.",
    )
    async def ask_user(question: str) -> str:
        verdict = await session.request_approval(
            kind="question", action="ask_user",
            params={"question": question},
            decision=classify("ask_user", {}),
            url=await _snapshot_url(session.agent),
        )
        if verdict.get("action") == "cancel":
            # "Cancel task" on a question card means stop the run - exactly
            # like the done card. The old code silently swallowed the cancel
            # (returned an empty reply) and the agent just kept going.
            comment = verdict.get("comment") or "Cancelled at the question card"
            session.stop_requested = True
            await session.emit("cancelled", action="ask_user", comment=comment)
            task = asyncio.current_task()
            if task is not None:
                task.cancel()
            raise RuntimeError(comment)
        return str(verdict.get("reply", "")).strip()

    # Opt-in desktop control: register into the same registry, so every
    # desktop_* action flows through the same gate wrapper as browser actions.
    if get_settings().desktop_control:
        from .desktop import register_desktop_actions

        register_desktop_actions(tools, session)

    # Spreadsheet authoring (always registered): gated HIGH-risk writes into
    # the project's Downloads folder, same registry/gate wrapper as the rest.
    from .spreadsheet import register_spreadsheet_actions

    register_spreadsheet_actions(tools, session)

    registry = tools.registry
    registry.execute_action = _GatedRegistry(
        registry.execute_action, session).execute_action
    return tools


AGENT_TASK_TEMPLATE = """{task}

{policy}{standing}{rules}
First break the task into steps, then proceed. Prefer read-only actions (navigate, search, find, extract) whenever possible. The human approves your mutating actions in real time - if a denial comment suggests a different approach, follow it.
"""


def setup_pool() -> None:
    """Wire the shared-browser pool with this process's settings.

    Called once at server startup. The pool keeps ONE Chromium window alive
    across every task; each task gets its own tab in that window. With
    PARALLEL_TABS>=2 (opt-in, no persistent profile) up to N tasks run at
    once in parallel tabs of that one window.
    """
    settings = get_settings()
    if settings.parallel_tabs > 1 and settings.browser_profile_dir:
        logger.warning(
            "PARALLEL_TABS=%d requested but BROWSER_PROFILE_DIR is set - "
            "parallel mode needs an exclusive profile; running serial.",
            settings.parallel_tabs)
    configure_pool(lambda: _browser_kwargs(settings),
                   persistent_profile=bool(settings.browser_profile_dir),
                   parallel_tabs=settings.parallel_tabs)


# Persistent-profile sessions must not overlap: Chromium-family browsers allow
# only one process per user-data-dir, and a second task would corrupt the
# profile. The pool lock already serializes tasks, but a leftover browser from
# a crashed previous server process must also be gone before a new one starts.
_profile_lock = asyncio.Lock()


class _BrowserLostRetry(Exception):
    """Internal: the run died to a browser loss and wants ONE more attempt.
    Never escapes _agent_main; plain errors (LLM, site, denials) never raise it."""


# Browser losses are flaky by nature (window closed by hand, CDP hiccup, the
# ~1-in-a-dozen Chromium startup crash): exactly ONE clean retry, then the
# task really fails. Bounded so a persistently broken browser can't loop.
_MAX_ATTEMPTS = 2


async def _agent_main(session: Session, task_text: str) -> None:
    settings = get_settings()
    persistent = bool(settings.browser_profile_dir)
    attempt = 0
    try:
        while attempt < _MAX_ATTEMPTS:
            attempt += 1
            try:
                if persistent:
                    await session.emit("status", status="queued",
                                       detail="waiting for the persistent-profile browser to be free")
                    await _profile_lock.acquire()
                try:
                    await _run_agent_once(session, task_text, settings, persistent, attempt)
                    return
                finally:
                    if persistent:
                        _profile_lock.release()
            except _BrowserLostRetry:
                if attempt >= _MAX_ATTEMPTS:
                    # Archived now (past the pool CM, so the provenance carries
                    # its finished stamp); error/status were already emitted.
                    _archive(session)
                    return
                # The dead session is already discarded and the loss flagged on
                # the task's provenance; the re-claim opens a fresh window.
                session.error = None  # the retry is a clean slate
                await session.emit("status", status="queued",
                                   detail="browser was lost mid-run - retrying once with a fresh window")
                try:
                    await asyncio.sleep(1.5)  # let the window/port settle
                except asyncio.CancelledError:
                    # User stop landed between attempts (outside the attempt's
                    # own cancel handler): end the session cleanly, don't leave
                    # it stuck at "queued".
                    session.status = "stopped"
                    await session.emit("cancelled", comment="Stopped by user")
                    _archive(session)
                    raise
    except asyncio.CancelledError:
        # The attempt-while-running path has its own handler, so a cancel here
        # happened BEFORE the agent started: the session is still 'starting'
        # and owns no browser. End it cleanly - otherwise Stop during the pool
        # wait leaves it 'starting' forever (the queue worker then waits on it
        # eternally and never launches the next queued item).
        if session.status not in _FINAL_STATUSES:
            session.status = "stopped"
            await session.emit("cancelled", comment="Stopped by user (before the browser was claimed)")
            _archive(session)
        raise


def _browser_kwargs(settings) -> dict:
    """BrowserSession options: one app-like window, reused tabs, no orphans."""
    return dict(
        headless=settings.headless,
        # The pool closes the browser explicitly on shutdown; inside the pool's
        # lifetime the window must survive across tasks, so keep_alive=True is
        # correct here (browser-use's agent.close() would otherwise kill the
        # shared window after the FIRST task finished).
        keep_alive=True,
        user_data_dir=settings.browser_profile_dir or None,  # persistent logins only when BROWSER_PROFILE_DIR is set
        executable_path=settings.browser_executable or None,
        # One normal (not maximized/fullscreen) agent window, top-left-ish so
        # it never covers the whole desktop. All navigation happens INSIDE this
        # one window as tabs; tasks reuse the window, never spawn new ones.
        window_size={"width": 1280, "height": 900},
        window_position={"width": 40, "height": 40},
        # No per-action delay: actions already wait at the human gate, which
        # dwarfs any pacing benefit and made runs feel glacial.
        wait_between_actions=0.0,
    )


async def _run_agent_once(session: Session, task_text: str, settings,
                          persistent: bool, attempt: int = 1) -> None:
    """One full attempt: claim the browser, run the agent, archive the outcome.
    Raises _BrowserLostRetry (after archiving) if the browser died mid-run and
    the caller should retry."""
    from browser_use import Agent

    session.attempt = attempt

    async def _stop_check() -> bool:
        # Polled by browser-use before every step. Returns True ONLY for the
        # stuck-run watchdog's final rung: raising InterruptedError there is
        # treated by browser-use as normal flow, so the run ends cleanly and
        # archives as done-with-note. User stops keep their own mechanics
        # (task.cancel() -> CancelledError -> "stopped") so they are never
        # reclassified as a completed run.
        return bool(getattr(session, "_watchdog_stopped", False))

    agent_kwargs = dict(
        task=AGENT_TASK_TEMPLATE.format(
            task=task_text,
            policy=build_task_policy(task_text),
            standing=standing_prompt_block(),
            rules=SYSTEM_RULES_PROMPT,
        ),
        llm=build_llm(),
        tools=build_tools(session),
        use_vision=settings.use_vision,
        max_steps=settings.max_steps,
        # No step timeout by default: the approval gate waits INSIDE a step, so
        # a timeout here would kill the run while it is legitimately paused
        # waiting for the human (approvals and ask_user can take as long as
        # they take). STEP_TIMEOUT>0 re-enables a cap for unattended runs.
        step_timeout=(settings.step_timeout
                      if settings.step_timeout > 0 else 60 * 60 * 24 * 7),
        register_should_stop_callback=_stop_check,
    )

    # Shared browser: one window for the whole app, one tab per task. The pool
    # context also cleans the tab (cookies/storage/parked page) after the task
    # so the next task never inherits this one's state.
    from .browserpool import (pool, pool_events_since, _pool_event_cursor,
                              POOL_WARN_KINDS, record_pool_event)

    async with pool.session() as browser_session:
        # Attribute this task to its pool slot: the History entry records the
        # mode (serial/parallel), which tab ran it, and any pool recoveries
        # (relaunches, CDP drops) that happened while it owned the browser.
        info = pool.pool_info_for(browser_session)
        prev = session.pool_info
        if attempt > 1 and prev is not None and info is not None and info is not prev:
            # Browser-loss retry (same session id => one History entry): keep
            # attempt 1's record as the base (it carries the browser_lost
            # incident) and fold attempt 2's fresh record into it, so the
            # entry shows the loss AND the re-run in one place.
            prev["attempt"] = attempt
            prev["retried"] = True
            prev["mode"] = info.get("mode", prev.get("mode"))
            prev["tab_id"] = info.get("tab_id")
            if info.get("tab_short"):
                prev["tab_short"] = info["tab_short"]
            prev["started"] = info.get("started", prev.get("started"))
            for inc in info.get("incidents", []):
                if inc not in prev["incidents"]:
                    prev["incidents"].append(inc)
            pool.swap_pool_info(browser_session, prev)
            info = prev
            session.steps = 0  # the retry's own step count, not attempt 1's
            record_pool_event("task_retry", session_id=session.id, attempt=attempt)
        session.pool_info = info
        agent_kwargs["browser_session"] = browser_session

        # Name this task's tab: the shared window hosts every task, so the
        # window/tab title carries a short "[task…]" prefix. Re-stamped after
        # every step below (sites rewrite document.title on navigation).
        task_label = " ".join((task_text or "").split())
        if len(task_label) > 48:
            task_label = task_label[:48].rstrip() + "…"
        with contextlib.suppress(Exception):
            await pool.set_task_label(task_label, session=browser_session)

        # Chromium sometimes exits during startup before the CDP port answers
        # (~once per dozen launches, worse right after boot). That killed the
        # task at step 0 before; one clean retry makes it a non-event.
        last_exc: Exception | None = None
        for try_n in (1, 2):
            try:
                session.agent = Agent(**agent_kwargs)
                break
            except Exception as exc:
                last_exc = exc
                if try_n == 2:
                    break
                await session.emit("status", status="queued",
                                   detail=f"agent setup failed ({type(exc).__name__}) - retrying")
                await asyncio.sleep(2.0)
        if session.agent is None:
            session.error = f"agent setup failed - {type(last_exc).__name__}: {last_exc}"
            session.status = "error"
            await session.emit("error", error=session.error)
            _archive(session)
            return

        session.status = "running"
        session.persistent_profile = persistent
        await session.emit("status", status="running")

        # Pool recoveries surface in the LIVE feed too: a cursor into the
        # pool's event ring; after each step, brand-new events (relaunch,
        # CDP drop, retry) are mirrored into this session's stream so the UI
        # explains flakes inline.
        pool_event_cursor = _pool_event_cursor()

        async def _pump_pool_events():
            nonlocal pool_event_cursor
            for ev in pool_events_since(pool_event_cursor):
                if ev.get("session") and ev.get("session") != session.id:
                    continue  # another task's incident
                pool_event_cursor = max(pool_event_cursor, ev.get("n", 0))
                await session.emit("pool_event", event=ev.get("kind", "?"),
                                   detail=ev.get("detail"),
                                   warn=ev.get("kind") in POOL_WARN_KINDS)

        async def _on_step_end(agent):
            state = getattr(agent, "state", None)
            session.steps = getattr(state, "n_steps", session.steps + 1)
            # The session feed gets every step (the UI's progress bar and
            # status line render from it); the global bus only gets the
            # lightweight count. Emitted BEFORE the label/focus work below so
            # the UI shows the new step number while that work runs.
            await session.emit("step", n=session.steps,
                               max_steps=getattr(settings, "max_steps", None),
                               url=await _snapshot_url(agent))
            events.publish("session_event", session_id=session.id,
                           event_kind="step", step=session.steps)
            # Keep the tab's task label on top: navigations within the last
            # step reset document.title to the page's own title. Parallel
            # slots also re-assert their tab pin here so nothing can drag
            # this agent into a sibling task's tab between steps.
            with contextlib.suppress(Exception):
                await pool.set_task_label(task_label, session=browser_session)
                await pool.reassert_focus(browser_session)
            with contextlib.suppress(Exception):
                await _pump_pool_events()

        try:
            history = await session.agent.run(on_step_end=_on_step_end)
        except asyncio.CancelledError:
            # Real user stop (or shutdown): status first, then re-raise so the
            # task ends cancelled. agent.close() in the finally below closes
            # the LLM client etc.; the shared WINDOW survives for the next task.
            session.status = "stopped"
            await session.emit("cancelled", comment="Stopped by user")
            _archive(session)
            raise
        except Exception as exc:
            # Broken browser (user closed the window, CDP dropped, crash)?
            # Drop the pool's dead session so the next task gets a fresh
            # window instead of every later task failing forever. Also flag
            # the loss on this task's pool provenance so History shows the
            # flake instead of a bare "error".
            if _pool_dead_session(exc):
                with contextlib.suppress(Exception):
                    pool.record_browser_loss(browser_session, source="agent_run",
                                             error=f"{type(exc).__name__}: {exc}",
                                             session_id=session.id)
                    await pool.discard_session()
                # Mark the attempt's failure BEFORE raising so a final
                # (non-retried) attempt ends with a proper error, and a
                # retried one shows the loss in the live feed while it
                # re-queues. NOT archived here: the attempt loop retries
                # with a fresh window (same session id), and only the final
                # outcome is archived - after the pool CM has stamped
                # "finished" on the provenance. Plain errors are NOT retried.
                session.error = f"{type(exc).__name__}: {exc}"
                session.status = "error"
                await session.emit("error", error=session.error)
                raise _BrowserLostRetry() from exc
            session.error = f"{type(exc).__name__}: {exc}"
            session.status = "error"
            await session.emit("error", error=session.error)
            _archive(session)
            return

        # A dead browser doesn't always RAISE: browser-use often absorbs the
        # loss (its per-action timeout fires, then its consecutive-failure
        # stop ends the run) and returns an UNFINISHED history - sometimes
        # with loss signatures in errors(), sometimes with no error text at
        # all. Check signatures first, then confirm with the pool's real
        # liveness probe (PID + CDP round trip). A run that finished with a
        # real result recovered from any hiccup and is never retried.
        lost = _history_says_browser_lost(history)
        if not lost:
            try:
                done = history.is_done()
            except Exception:
                done = False
            if not done:
                try:
                    alive = await asyncio.wait_for(
                        pool._browser_alive(browser_session), timeout=6.0)
                except Exception:
                    alive = False  # an unanswered probe is bad news
                lost = not alive
        if lost:
            with contextlib.suppress(Exception):
                pool.record_browser_loss(browser_session, source="agent_run",
                                         error="browser lost mid-run (absorbed by the agent)",
                                         session_id=session.id)
                await pool.discard_session()
            session.error = "browser lost mid-run (the agent absorbed the failure)"
            session.status = "error"
            await session.emit("error", error=session.error)
            raise _BrowserLostRetry()

        final = session.result_text or _final_text(history)
        if session.result_text is None:
            session.result_text = final
        _annotate_watchdog_stop(session)
        session.status = "done"
        await session.emit("done", result=final)
        _archive(session)

    # Out of the pool context: the tab is parked and its title reset to the
    # idle marker by the pool's cleanup, so the shared window always shows
    # what is currently running.


def _annotate_watchdog_stop(session: Session) -> None:
    """Append the watchdog wrap-up note to result_text when the stuck-run
    watchdog ended the run, so History and the summary say WHY it finished."""
    if getattr(session, "_watchdog_stopped", False):
        note = ("Run ended by the stuck-run watchdog: the agent kept repeating "
                "the same action without progress. Any partial results above "
                "are the last good state.")
        base = session.result_text or ""
        session.result_text = f"{base}\n\n[{note}]" if base else f"[{note}]"


def _pool_dead_session(exc: Exception) -> bool:
    text = f"{type(exc).__name__}: {exc}".lower()
    return any(k in text for k in (
        "websocket", "target closed", "browser has been closed",
        "connection refused", "expected at least one handler",
    ))


def _history_says_browser_lost(history) -> bool:
    """True when a RETURNED (not raised) agent history shows the browser died
    mid-run. Only failure-stopped runs count: a run that finished with a real
    result recovered from any transient hiccup and must not be retried."""
    try:
        if history.is_done():
            return False
        errs = " | ".join(e for e in (history.errors() or []) if e).lower()
        return any(k in errs for k in (
            "websocket", "target closed", "browser has been closed",
            "connection refused", "expected at least one handler",
        ))
    except Exception:
        return False


def _archive(session: Session) -> None:
    """Persist the session summary into the cross-restart history index."""
    try:
        import lazypcuser
        lazypcuser.append_history(session.history_summary())
        events.publish("history_changed", session_id=session.id,
                       reason="archived", status=session.status)
    except Exception:
        pass


def _final_text(history) -> str:
    try:
        if history.is_done():
            return str(history.final_result() or "Task finished.")
        errs = [e for e in (history.errors() or []) if e]
        joined = " | ".join(errs)[-500:]
        low = joined.lower()
        if any(k in low for k in (
                "websocket", "expected at least one handler", "reconnection",
                "target closed", "browser has been closed", "connection refused")):
            return ("The browser window was closed or lost connection mid-run. "
                    "The window is shared between tasks - if you closed it, just "
                    "start a new task and it will reopen. (Tip: during CAPTCHA/2FA "
                    "pauses, work in the page the agent opened instead of closing it.)")
        return f"Stopped before completion ({len(errs)} error(s)). Last error: {joined[:300]}"
    except Exception:
        return "Finished."


def start_session(task_text: str) -> Session:
    """Create a session and schedule its agent task. Must run on the server loop."""
    session = Session(session_id=uuid.uuid4().hex[:12], task=task_text)
    task = asyncio.get_running_loop().create_task(_agent_main(session, task_text))

    def _on_task_done(t: asyncio.Task) -> None:
        if not t.cancelled() and t.exception() is not None:
            exc = t.exception()
            session.error = session.error or f"{type(exc).__name__}: {exc}"
            if session.status not in ("error", "stopped", "done"):
                session.status = "error"

    task.add_done_callback(_on_task_done)
    session.task_ref = task
    return session


# ---------------------------------------------------------------------------
# Orphan browser janitor: if the whole app died hard (power loss, kill -9,
# bluescreen) a previous agent Chromium can survive with no owner. On startup
# we sweep for Chromium processes launched with our automation flags and no
# --remote-debugging-port owned by a live parent... too fragile; instead we
# target processes whose command line contains the browser-use temp profile
# prefix, which only automation windows carry.
def _is_automation_browser(cmdline: list[str]) -> bool:
    """True only for a Chromium process actually RUNNING on one of the
    browser-use automation profiles.

    Matched against the real `--user-data-dir=` flag value (not a substring
    of the joined command line, which would also match unrelated processes
    that merely mention the prefix - e.g. this app's own wrapper scripts).
    """
    for arg in cmdline:
        if arg.startswith("--user-data-dir="):
            value = arg[len("--user-data-dir="):]
            return ("browser-use-user-data-dir-" in value
                    or "browseruse-tmp-" in value)
    return False


def _sweep_orphan_browsers() -> None:
    """Kill leftover automation browsers from a crashed previous server run.

    Scoped to Chromium processes actually running on browser-use's own temp
    profile dirs, so the user's normal browser windows (and any process that
    merely mentions those paths) are never touched. Runs synchronously at
    startup, before the first task can start.
    """
    try:
        import psutil
    except ImportError:
        return
    me = os.getpid()
    for proc in psutil.process_iter(["pid", "name", "cmdline"]):
        try:
            if proc.info["pid"] == me:
                continue
            name = (proc.info.get("name") or "").lower()
            # Chromium-family executables only: chrome, msedge, chromium, brave.
            if not any(k in name for k in ("chrome", "msedge", "chromium", "brave")):
                continue
            if _is_automation_browser(proc.info.get("cmdline") or []):
                logger.warning(
                    "orphan janitor: killing leftover automation browser pid=%s",
                    proc.info["pid"])
                proc.kill()
        except Exception:
            continue


def run_orphan_sweep() -> None:
    with contextlib.suppress(Exception):
        _sweep_orphan_browsers()
