#!/usr/bin/env python3
"""Bounded, receipt-backed controls for existing sessions. Dry-run by default."""
from __future__ import annotations

import argparse
from contextlib import ExitStack, contextmanager
from datetime import datetime, timedelta, timezone
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
import time


class ControlError(Exception):
    """A safe machine-readable reason; never includes RPC output."""


def parse_time(value):
    result = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if result.tzinfo is None:
        raise ControlError("timezone_required")
    return result


def call_rpc(method, params):
    try:
        result = subprocess.run(
            ["openclaw", "gateway", "call", method, "--json", "--timeout", "15000",
             "--params", json.dumps(params, ensure_ascii=False)],
            capture_output=True, text=True, timeout=20, check=False)
        if result.returncode:
            raise ControlError("rpc_failed")
        value = json.loads(result.stdout)
        if not isinstance(value, dict):
            raise ControlError("rpc_invalid_response")
        return value
    except (OSError, subprocess.TimeoutExpired, ValueError) as exc:
        raise ControlError("rpc_unavailable") from exc


def retry_rpc(rpc, method, params, before_attempt=None):
    # The same immutable mutation payload is retried, at most twice.
    for attempt in range(2):
        if before_attempt:
            before_attempt()
        try:
            return rpc(method, params)
        except Exception:
            if attempt:
                raise ControlError("rpc_unconfirmed") from None


def read_json(path):
    value = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        raise ControlError("invalid_json_object")
    return value


def atomic_save(path, value, *, pretty=False):
    fd, temporary = tempfile.mkstemp(prefix=".receipt-", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            os.fchmod(stream.fileno(), 0o600)
            json.dump(value, stream, ensure_ascii=False, sort_keys=not pretty,
                      indent=2 if pretty else None)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


@contextmanager
def target_lock(directory, key, apply):
    if not apply:
        yield
        return
    if directory.is_symlink():
        raise ControlError("state_directory_symlink")
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(directory, 0o700)
    fd = os.open(directory / (key + ".lock"), os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    try:
        os.fchmod(fd, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ControlError("target_busy") from None
        yield
    finally:
        os.close(fd)


def parent_ready(repo_root, plan_id):
    """Read Infinity's canonical plain-scalar record, failing closed on ambiguity.

    This is deliberately not a general YAML parser. It accepts the registry's
    existing list record format; aliases, duplicate records, and complex scalars
    cannot authorize work. No third-party YAML dependency or registry write.
    """
    lines = (repo_root / "INTENTS.yaml").read_text(encoding="utf-8").splitlines()
    records = []
    for i, line in enumerate(lines):
        match = re.fullmatch(r"(\s*)- id:\s*['\"]?([A-Za-z0-9_.-]+)['\"]?\s*", line)
        if not match or match[2] != plan_id:
            continue
        indent = len(match[1])
        fields = {}
        daily_plan = False
        plan_count = 0
        for child in lines[i + 1:]:
            depth = len(child) - len(child.lstrip())
            if child.strip() and depth <= indent:
                break
            if not child.strip():
                continue
            if depth == indent + 2:
                daily_plan = child.strip() == "daily_plan:"
                plan_count += int(daily_plan)
            key = "status" if depth == indent + 2 else "approval_status" if daily_plan and depth == indent + 4 else None
            if key and child.lstrip().startswith(key + ":"):
                scalar = re.fullmatch(key + r":\s*['\"]?([a-z_]+)['\"]?\s*", child.lstrip())
                fields.setdefault(key, []).append(scalar[1] if scalar else None)
        if plan_count != 1:
            return False
        records.append(fields)
    if len(records) != 1 or records[0].get("status") != ["active"]:
        return False
    approvals = records[0].get("approval_status", [])
    return len(approvals) == 1 and approvals[0] in {
        "approved", "approved_night", "approved_day_and_night"}


def check_weekly_scope(manifest, repo, now):
    """Apply the same current weekly stop/deadline to preparation and admission."""
    focus_path = manifest.get("weekly_focus")
    if not focus_path and manifest.get("weekly_focus_required") is True:
        raise ControlError("weekly_focus_required")
    if focus_path:
        try:
            path = Path(focus_path)
            if path.is_absolute() or not (repo / path).resolve().is_relative_to(repo.resolve()):
                raise ValueError()
            focus = read_json(repo / path)
            stop = focus.get("latest_stop_state") or {}
            deadline = parse_time(focus["deadlines"]["all_new_execution_stop"])
            if (focus.get("enabled") is not True or focus.get("status") != "active" or
                    not focus.get("id") or stop.get("scope") != focus["id"] or
                    stop.get("state") != "not_stopped" or now >= deadline):
                raise ControlError("weekly_focus_stopped_or_closed")
        except ControlError:
            raise
        except (OSError, ValueError, TypeError, KeyError, AttributeError):
            raise ControlError("weekly_focus_invalid") from None


def check_start_contract(manifest, target, base, repo, now):
    """Read current approval scope and reviewed Goal bytes before admission."""
    check_weekly_scope(manifest, repo, now)
    if manifest.get("require_goal_review") is True:
        review = target.get("goal_review") or {}
        try:
            reviewed = parse_time(review["reviewed_at"])
            digest = hashlib.sha256((base / target["goal_file"]).read_bytes()).hexdigest()
            ready = (review.get("status") == "ready" and reviewed <= now and
                     review.get("goal_sha256") == digest)
        except (OSError, ValueError, TypeError, KeyError, AttributeError, ControlError):
            ready = False
        if not ready:
            raise ControlError("goal_review_not_ready")


def content(value):
    if isinstance(value, str) and value.strip():
        return value.strip()
    if isinstance(value, list) and value and all(isinstance(x, str) and x.strip() for x in value):
        return "\n".join("- " + x.strip() for x in value)
    raise ControlError("goal_incomplete")


def goal_message(target, manifest, base):
    try:
        goal = read_json(base / target["goal_file"])
    except (FileNotFoundError, KeyError):
        raise ControlError("goal_pending") from None
    parts = [content(goal.get("objective"))]
    for key in ("success_criteria", "scope", "evidence"):
        parts.extend([key + ":", content(goal.get(key))])
    sources = target.get("source_artifacts")
    if not isinstance(sources, list) or not sources:
        raise ControlError("source_artifacts_pending")
    paths = []
    for source in sources:
        if not isinstance(source, str) or not (base / source).is_file():
            raise ControlError("source_artifacts_pending")
        paths.append(str((base / source).resolve()))
    parts.extend(["Continue the existing daytime work using these source artifacts:", *paths,
                  "Work only within the approved scope. Save evidence and the next action.",
                  "Scheduled end: " + manifest["end_at"] + ". The operator controls the stop."])
    message = "\n\n".join(parts)
    if len(message) > 16000:
        raise ControlError("goal_too_long")
    return message


def describe(rpc, target):
    response = retry_rpc(rpc, "sessions.describe", {
        "key": target["session_key"], "agentId": target["agent_id"]})
    session = response.get("session")
    if not isinstance(session, dict) or session.get("sessionId") != target["session_id"]:
        raise ControlError("session_changed")
    if (session.get("key", target["session_key"]) != target["session_key"] or
            session.get("agentId", target["agent_id"]) != target["agent_id"]):
        raise ControlError("session_changed")
    return session


def current_goal(session):
    return session.get("goal") or {}


def active(session):
    return bool(session.get("hasActiveRun") or session.get("activeRunIds") or
                session.get("status") in {"running", "queued", "starting"})


def identity(target):
    return {"sessionKey": target["session_key"], "agentId": target["agent_id"],
            "sessionId": target["session_id"]}


def resume_payload(target, manifest, base, session, now, operation, *, admitted=False):
    """Only continue the exact Goal paused by a previous controller deadline."""
    goal_id, source = target.get("resume_goal_id"), target.get("resume_receipt_file")
    if not isinstance(goal_id, str) or not goal_id or not isinstance(source, str) or not source:
        raise ControlError("resume_contract_incomplete")
    path = base / source
    if path.is_symlink():
        raise ControlError("resume_receipt_symlink")
    try:
        previous = read_json(path)
    except (OSError, ValueError):
        raise ControlError("resume_receipt_invalid") from None
    goal = current_goal(session)
    receipt = previous.get("start_receipt") or {}
    pause = previous.get("pause_payload") or {}
    paused = previous.get("pause_receipt") or {}
    stopped = previous.get("stop_verified") or {}
    ownership = receipt
    original = (receipt.get("goal") or {}).get("objective")
    ownership_verified = bool(receipt.get("runId"))
    if not receipt:
        # A deadline may have recovered ownership by native observation after
        # both resume replies were lost. Its real pause receipt and observed
        # objective hash can carry that same Goal into the following day.
        ownership = previous.get("observed_resume_ownership") or {}
        pending = previous.get("start_payload") or {}
        original = (paused.get("goal") or {}).get("objective")
        old_operation = "teamday-resume-" + hashlib.sha256(
            (str(previous.get("plan_id", "")) + "\0" + target["session_key"] + "\0" + target["session_id"]).encode()).hexdigest()
        runs = ownership.get("activeRunIds")
        ownership_verified = (
            previous.get("start_method") == "sessions.goal.update" and
            pending.get("action") == "resume" and pending.get("goalId") == goal_id and
            ownership.get("operationId") == pending.get("operationId") == old_operation and
            str(pending.get("note", "")).startswith("Resume operation: " + old_operation + ".\n") and
            all(ownership.get(key) == pending.get(key) == value for key, value in identity(target).items()) and
            isinstance(runs, list) and all(isinstance(run, str) and run for run in runs) and
            isinstance(original, str) and ownership.get("objective_sha256") == hashlib.sha256(original.encode()).hexdigest() and
            bool(ownership.get("observed_at")) and bool(stopped.get("at")) and
            parse_time(ownership["observed_at"]) <= parse_time(stopped["at"]))
    if (not previous.get("plan_id") or previous["plan_id"] == manifest["plan_id"] or
            previous.get("target") != identity(target) or ownership.get("sessionId") != target["session_id"] or
            ownership.get("goalId") != goal_id or not ownership_verified or
            stopped.get("stopped") is not True or not stopped.get("at") or
            parse_time(stopped["at"]) > parse_time(manifest["start_at"]) or
            any(pause.get(key) != value for key, value in identity(target).items()) or
            pause.get("goalId") != goal_id or pause.get("action") != "pause" or
            not pause.get("operationId") or
            not str(pause.get("note", "")).startswith("User-specified daily work deadline reached: ") or
            paused.get("sessionId") != target["session_id"] or paused.get("goalId") != goal_id or
            paused.get("action") != "pause" or
            paused.get("operationId") != pause.get("operationId") or
            (paused.get("goal") or {}).get("status") != "paused"):
        raise ControlError("resume_ownership_unverified")
    if goal.get("id") != goal_id:
        raise ControlError("resume_goal_changed")
    contract = read_json(base / target["goal_file"])
    objective = content(contract.get("objective"))
    if (not isinstance(original, str) or original != goal.get("objective") or
            not original.startswith(objective + "\n\nsuccess_criteria:\n\n")):
        raise ControlError("resume_objective_changed")
    # Native sessions.goal.update resumes through normal chat admission and
    # returns the same Goal ID and a new run ID. The public chat.send schema
    # accepts session-goal-start only; session-goal-resume is an internal intent.
    operation_id = "teamday-resume-" + operation
    note = ("Resume operation: " + operation_id + ".\n"
            "The prior scheduled end in the retained Goal is historical; this approved window replaces it. "
            "Keep its objective and scope unchanged except for narrower limits in today's contract. Read " +
            str((base / target["goal_file"]).resolve()) + " and its source artifacts before work:\n" +
            "\n".join(str((base / source).resolve()) for source in target["source_artifacts"]) +
            "\nScheduled end: " + manifest["end_at"] + ". The operator controls the stop.")
    if len(note) > 2000:
        raise ControlError("resume_note_too_long")
    if goal.get("status") == "paused":
        if (not goal.get("pausedAt") or goal["pausedAt"] != (paused.get("goal") or {}).get("pausedAt") or
                goal.get("lastStatusNote") != pause["note"]):
            raise ControlError("resume_pause_changed")
        budget, used = goal.get("tokenBudget"), goal.get("tokensUsed")
        if budget is not None and (not isinstance(budget, (int, float)) or
                                   not isinstance(used, (int, float)) or used >= budget):
            raise ControlError("resume_budget_unverified_or_reached")
        if active(session):
            raise ControlError("session_busy")
    elif not (admitted and goal.get("status") == "active" and goal.get("lastStatusNote") == note):
        raise ControlError("resume_goal_not_paused")
    return {**identity(target), "goalId": goal_id, "action": "resume",
            "operationId": operation_id,
            "issuedAtMs": int(now.timestamp() * 1000), "note": note}


def check_pending_resume(target, manifest, base, session, payload):
    """Revalidate before every replay, or identify an admitted lost-reply run."""
    goal_message(target, manifest, base)
    operation = hashlib.sha256((manifest["plan_id"] + "\0" + target["session_key"] + "\0" + target["session_id"]).encode()).hexdigest()
    checked = resume_payload(target, manifest, base, session,
                             datetime.fromtimestamp(payload["issuedAtMs"] / 1000, timezone.utc),
                             operation, admitted=True)
    if checked != payload:
        raise ControlError("resume_request_changed")


def process_target(target, manifest, base, state_path, action, apply, rpc, now, repo_root, start_guard):
    if (not isinstance(target.get("agent_id"), str) or
            target.get("session_key") != "agent:" + target["agent_id"] + ":main" or
            not isinstance(target.get("session_id"), str) or not target["session_id"]):
        raise ControlError("existing_main_target_required")
    if state_path.is_symlink():
        raise ControlError("state_file_symlink")
    state = read_json(state_path) if state_path.exists() else {}
    if state and (state.get("plan_id") != manifest["plan_id"] or
                  state.get("target") != identity(target)):
        raise ControlError("receipt_target_changed")
    receipt = state.get("start_receipt")
    if action == "start":
        if receipt:
            return {"status": "already_started", "goal_id": receipt["goalId"], "run_id": receipt["runId"]}
        if manifest.get("enabled") is not True:
            return {"status": "blocked", "reason": "disabled"}
        if not manifest.get("approval_source") or not parent_ready(repo_root, manifest["plan_id"]):
            return {"status": "blocked", "reason": "parent_not_approved_active"}
        if not parse_time(manifest["start_at"]) <= now < parse_time(manifest["end_at"]):
            return {"status": "pending", "reason": "outside_start_window"}
        check_start_contract(manifest, target, base, repo_root, now)
        payload = state.get("start_payload")
        method = state.get("start_method", "chat.send")
        if not payload:
            try:
                message = goal_message(target, manifest, base)
            except ControlError as exc:
                return {"status": "pending", "reason": str(exc)}
            session = describe(rpc, target)
            resuming = "resume_goal_id" in target or "resume_receipt_file" in target
            if not resuming and current_goal(session) and current_goal(session).get("status") != "complete":
                return {"status": "blocked", "reason": "existing_goal"}
            if active(session):
                return {"status": "blocked", "reason": "session_busy"}
            runtime = session.get("agentRuntime")
            if runtime and (not isinstance(runtime, dict) or runtime.get("id") not in {"codex", "pi"}):
                return {"status": "blocked", "reason": "unsupported_runtime"}
            if session.get("isMain") is False or session.get("subagentRole") or session.get("spawnedBy"):
                return {"status": "blocked", "reason": "hidden_subagent"}
            operation = hashlib.sha256((manifest["plan_id"] + "\0" + target["session_key"] + "\0" + target["session_id"]).encode()).hexdigest()
            payload = {**identity(target), "message": message, "deliver": False,
                       "intent": {"kind": "session-goal-start", "version": 1,
                                  "issuedAtMs": int(now.timestamp() * 1000)},
                       "idempotencyKey": "teamday-start-" + operation}
            if resuming:
                payload = resume_payload(target, manifest, base, session, now, operation)
                method = "sessions.goal.update"
            if not apply:
                return {"status": "planned", "operation_id": payload.get("idempotencyKey", payload.get("operationId"))}
            state = {"plan_id": manifest["plan_id"], "target": identity(target),
                     "start_payload": payload, "start_method": method}
            atomic_save(state_path, state)
        elif not apply:
            return {"status": "pending", "reason": "start_receipt_unconfirmed"}
        else:
            # A lost response may already have created a Goal. Replay the exact
            # request to recover its durable receipt, never infer ownership.
            session = describe(rpc, target)
            if method == "sessions.goal.update" and current_goal(session).get("id") != payload.get("goalId"):
                raise ControlError("resume_goal_changed")
        if method not in {"chat.send", "sessions.goal.update"} or (
                method == "sessions.goal.update" and payload.get("action") != "resume"):
            raise ControlError("start_receipt_invalid_method")
        def before_submission():
            start_guard(target)
            if (method == "chat.send" and manifest.get("require_goal_review") is True and
                    payload.get("message") != goal_message(target, manifest, base)):
                raise ControlError("reviewed_goal_request_changed")
            if method == "sessions.goal.update":
                check_pending_resume(target, manifest, base, describe(rpc, target), payload)
                start_guard(target)
        response = retry_rpc(rpc, method, payload, before_submission)
        if (response.get("sessionId") != target["session_id"] or
                response.get("operationId") != payload.get("idempotencyKey", payload.get("operationId")) or
                (method == "sessions.goal.update" and (response.get("goalId") != payload["goalId"] or
                                                       response.get("action") != "resume")) or
                not response.get("goalId") or not response.get("runId")):
            return {"status": "unconfirmed", "reason": "start_receipt_incomplete"}
        state["start_receipt"] = response
        atomic_save(state_path, state)
        return {"status": "resumed" if method == "sessions.goal.update" else "started",
                "goal_id": response["goalId"], "run_id": response["runId"]}

    session = describe(rpc, target)
    goal = current_goal(session)
    observed_ownership = state.get("observed_resume_ownership")
    if action == "status":
        return {"status": "observed", "goal_status": goal.get("status"),
                "has_active_run": active(session),
                "owned": bool((receipt or observed_ownership) and goal.get("id") == (receipt or observed_ownership).get("goalId")),
                "ownership_observed": bool(observed_ownership),
                "receipt_present": bool(receipt)}
    # A previous day's completed stop must not stop the same Goal after a
    # later day's explicitly authorized resume transferred control.
    if (state.get("stop_verified") or {}).get("stopped") is True:
        return {"status": "already_stopped", "goal_id": receipt.get("goalId") if receipt else None}
    if not receipt and observed_ownership:
        resume = state.get("start_payload") or {}
        own_pause = state.get("pause_payload") or {}
        objective_hash = hashlib.sha256(str(goal.get("objective", "")).encode()).hexdigest()
        if (observed_ownership.get("operationId") != resume.get("operationId") or
                observed_ownership.get("objective_sha256") != objective_hash or
                (goal.get("status") != "complete" and not (
                    (goal.get("status") == "active" and goal.get("lastStatusNote") == resume.get("note")) or
                    (goal.get("status") == "paused" and own_pause.get("goalId") == goal.get("id") and
                     goal.get("lastStatusNote") == own_pause.get("note"))))):
            raise ControlError("resume_ownership_changed")
        receipt = observed_ownership
    if (not receipt and state.get("start_method") == "sessions.goal.update" and
            now >= parse_time(manifest["end_at"])):
        payload = state.get("start_payload") or {}
        check_pending_resume(target, manifest, base, session, payload)
        runs = session.get("activeRunIds")
        if (goal.get("status") != "active" or goal.get("lastStatusNote") != payload.get("note") or
                not isinstance(runs, list) or any(not isinstance(run, str) or not run for run in runs) or
                (active(session) and not runs)):
            raise ControlError("resume_ownership_unconfirmed")
        receipt = {**identity(target), "goalId": goal["id"], "operationId": payload["operationId"],
                   "observed_at": now.isoformat(), "activeRunIds": runs,
                   "objective_sha256": hashlib.sha256(goal["objective"].encode()).hexdigest(),
                   "source_receipt_file": target["resume_receipt_file"]}
        # This is an observation of the unique native operation marker, never a
        # fabricated RPC receipt. Do not resend resume after the deadline.
        state["observed_resume_ownership"] = receipt
        if apply:
            atomic_save(state_path, state)
    if not receipt:
        return {"status": "pending", "reason": "no_owned_goal_receipt"}
    if goal.get("id") != receipt.get("goalId"):
        return {"status": "mismatch", "reason": "goal_changed"}
    if goal.get("status") == "complete":
        return {"status": "complete", "goal_id": goal["id"]}
    if now < parse_time(manifest["end_at"]):
        return {"status": "pending", "reason": "before_deadline"}
    if not apply:
        return {"status": "planned", "goal_id": goal["id"], "action": "stop"}
    payload = state.get("pause_payload")
    recover_pause = (goal.get("status") == "paused" and not state.get("pause_receipt") and
                     payload and payload.get("goalId") == goal.get("id") and
                     goal.get("pausedAt") and
                     goal.get("lastStatusNote") == payload.get("note"))
    if goal.get("status") != "paused" or recover_pause:
        if not payload:
            payload = {**identity(target), "goalId": goal["id"], "action": "pause",
                       "operationId": "teamday-pause-" + hashlib.sha256((manifest["plan_id"] + goal["id"]).encode()).hexdigest(),
                       "issuedAtMs": int(now.timestamp() * 1000),
                       "note": "User-specified daily work deadline reached: " + manifest["end_at"]}
            state["pause_payload"] = payload
            atomic_save(state_path, state)
        response = retry_rpc(rpc, "sessions.goal.update", payload)
        if recover_pause and (response.get("goal") or {}).get("pausedAt") != goal["pausedAt"]:
            raise ControlError("pause_ownership_changed")
        state["pause_receipt"] = response
        atomic_save(state_path, state)
    session = describe(rpc, target)
    if current_goal(session).get("id") != receipt["goalId"]:
        return {"status": "mismatch", "reason": "goal_changed_before_abort"}
    if current_goal(session).get("status") == "complete":
        return {"status": "complete", "goal_id": receipt["goalId"]}
    if current_goal(session).get("status") != "paused":
        return {"status": "unconfirmed", "reason": "pause_not_confirmed"}
    if active(session):
        run_ids = session.get("activeRunIds") or []
        if not run_ids:
            return {"status": "unconfirmed", "reason": "active_run_identity_missing"}
        for run_id in run_ids:
            result = retry_rpc(rpc, "chat.abort", {**identity(target), "runId": run_id, "userInitiated": True})
            state.setdefault("abort_receipts", {})[run_id] = result
            atomic_save(state_path, state)
    observed = describe(rpc, target)
    if current_goal(observed).get("id") != receipt["goalId"]:
        return {"status": "mismatch", "reason": "goal_changed_after_abort"}
    stopped = not active(observed) and current_goal(observed).get("status") in {"paused", "complete"}
    state["stop_verified"] = {"at": now.isoformat(), "stopped": stopped}
    atomic_save(state_path, state)
    return {"status": "stopped" if stopped else "unconfirmed", "goal_id": receipt["goalId"]}


def run_control(manifest_path, action, *, apply=False, state_dir=None, rpc=call_rpc, now=None, repo_root=None):
    live_clock = now is None
    now = now or datetime.now(timezone.utc)
    began = time.monotonic()
    if now.tzinfo is None:
        raise ControlError("timezone_required")
    manifest_path = Path(manifest_path).resolve()
    manifest = read_json(manifest_path)
    plan_id = manifest.get("plan_id", "")
    if not isinstance(plan_id, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", plan_id):
        raise ControlError("invalid_plan_id")
    if action not in {"start", "stop", "status"}:
        raise ControlError("invalid_action")
    if parse_time(manifest["start_at"]) >= parse_time(manifest["end_at"]):
        raise ControlError("invalid_window")
    targets = manifest.get("targets")
    if not isinstance(targets, list):
        raise ControlError("invalid_targets")
    directory = Path(state_dir).expanduser() if state_dir else Path.home() / ".local/state/openclaw/team-day" / plan_id
    repo = Path(repo_root) if repo_root else Path(__file__).resolve().parents[1]
    def start_guard(target):
        # Cancellation or deadline changes during a slow RPC read must take
        # effect before both the initial submission and any lost-reply replay.
        fresh = read_json(manifest_path)
        current = datetime.now(timezone.utc) if live_clock else now + timedelta(seconds=time.monotonic() - began)
        if (fresh.get("plan_id") != plan_id or fresh.get("enabled") is not True or
                not fresh.get("approval_source") or target not in fresh.get("targets", []) or
                not parse_time(fresh["start_at"]) <= current < parse_time(fresh["end_at"]) or
                not parent_ready(repo, plan_id)):
            raise ControlError("start_authorization_changed")
        check_start_contract(fresh, target, manifest_path.parent, repo, current)
    results = []
    for target in targets:
        row = {"agent_id": target.get("agent_id") if isinstance(target, dict) else None}
        try:
            key = hashlib.sha256(target["session_key"].encode()).hexdigest()[:16]
            with target_lock(directory, key, apply and action != "status"):
                row.update(process_target(target, manifest, manifest_path.parent, directory / (key + ".json"),
                                          action, apply, rpc, now, repo, start_guard))
        except ControlError as exc:
            row.update(status="unconfirmed" if str(exc) == "rpc_unconfirmed" else "blocked", reason=str(exc))
        except Exception:
            row.update(status="error", reason="invalid_target_or_state")
        results.append(row)
    return {"plan_id": plan_id, "action": action, "apply": apply, "results": results}


def schedule_steps(manifest):
    """Build the daily timetable while retaining evidence for unchanged steps."""
    start, end = parse_time(manifest["start_at"]), parse_time(manifest["end_at"])
    if start >= end:
        raise ControlError("invalid_window")
    review = parse_time(manifest["review_at"]) if manifest.get("review_at") else None
    if review and review < end:
        raise ControlError("invalid_review_time")
    def clock(hour, minute=0):
        return start.replace(hour=hour, minute=minute, second=0, microsecond=0)
    close = (review or end) + timedelta(minutes=50)
    slots = [
        ("morning_plan", clock(9), clock(10), "prepare"),
        ("market_research", clock(9), clock(13), "work"),
        ("experiment", clock(13), clock(16), "work"),
        ("night_plan", clock(16), clock(17, 55), "prepare"),
        ("readiness", clock(17, 55), start, "prepare"),
        ("day_close", clock(18), start, "review"),
        ("night_start", start, end, "work"),
        ("night_check", start + timedelta(minutes=5), end, "review"),
        ("night_stop", end, close, "review")]
    if review:
        slots.append(("morning_review", review, close, "review"))
    previous = {}
    for step in manifest.get("schedule_steps", []):
        key = (step["id"], step["due_at"])
        if key in previous:
            raise ControlError("duplicate_schedule_step")
        previous[key] = step
    research = [step for step in previous.values() if step["id"] == "market_research" and
                parse_time(step["due_at"]).astimezone(start.tzinfo).date() == start.date()]
    if len(research) > 1:
        raise ControlError("duplicate_schedule_step")
    result = []
    for key, due, until, kind in slots:
        due_at = due.isoformat()
        prior = previous.get((key, due_at), {"status": "pending"})
        if key == "market_research" and research:
            prior = research[0]
            # Move only unused research windows. Native 10:00 checkpoint IDs and
            # all prior evidence stay attached; receipt timestamps never move.
            recorded = prior.get("status", "pending") != "pending" or any(field in prior for field in (
                "acceptance", "receipt", "run_id", "last_event", "evidence", "updated_at", "started_at", "completed_at"))
            if recorded:
                due_at = prior["due_at"]
        result.append({**prior, "id": key, "due_at": due_at, "until": until.isoformat(), "kind": kind})
    return result


def manifest_snapshot(path):
    path = Path(path)
    if path.is_symlink():
        raise ControlError("manifest_symlink")
    raw = path.read_bytes()
    manifest = json.loads(raw)
    plan_id = manifest.get("plan_id", "")
    if not isinstance(plan_id, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", plan_id):
        raise ControlError("invalid_plan_id")
    return manifest, hashlib.sha256(raw).hexdigest()


def plan_directory(plan_id, state_dir=None):
    return Path(state_dir).expanduser() if state_dir else Path.home() / ".local/state/openclaw/team-day" / plan_id


def canonical_steps(manifest):
    steps = manifest.get("schedule_steps", [])
    if not isinstance(steps, list) or len(steps) > 32:
        raise ControlError("invalid_schedule_steps")
    result, seen = [], set()
    for source in steps:
        if not isinstance(source, dict):
            raise ControlError("invalid_schedule_step")
        step = dict(source)
        if step.get("status") == "in_progress":
            step["status"] = "running"
        if (not isinstance(step.get("id"), str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,80}", step["id"]) or
                step["id"] in seen or step.get("status") not in {"pending", "running", "completed"} or
                step.get("kind") not in {"work", "prepare", "review"}):
            raise ControlError("invalid_schedule_step")
        if parse_time(step["due_at"]) >= parse_time(step["until"]):
            raise ControlError("invalid_schedule_window")
        seen.add(step["id"])
        result.append(step)
    return result


def inspect_manifest(path):
    manifest, revision = manifest_snapshot(path)
    steps = canonical_steps(manifest)
    statuses = [step["status"] for step in steps]
    work = "running" if "running" in statuses else "pending" if "pending" in statuses or not statuses else "completed"
    if work == "completed":
        work = "blocked" if any(s.get("outcome") == "blocked" for s in steps) else "partial" if any(s.get("outcome") == "partial" for s in steps) else work
    view = {"command_status": "ok", "work_status": work, "plan_id": manifest["plan_id"], "revision": revision,
            "summary": f"전체 {len(steps)}단계 중 종료 {statuses.count('completed')}개, 실행 중 {statuses.count('running')}개",
            "next_action": str(manifest.get("next_action", ""))[:120]}
    fields = ("id", "status", "kind", "due_at", "until", "run_id", "updated_at", "outcome")
    for limit in (512, 128, 32, 0):
        compact = []
        for step in steps:
            row = {key: step[key] for key in fields if key in step}
            evidence = step.get("evidence", "")
            if isinstance(evidence, str) and evidence:
                row.update(evidence=evidence[:limit], evidence_chars=len(evidence),
                           evidence_sha256=hashlib.sha256(evidence.encode()).hexdigest())
            acceptance = step.get("acceptance") or {}
            if isinstance(acceptance, dict):
                row["acceptance"] = {k: acceptance[k] for k in ("handoff_id", "observed_at") if k in acceptance}
                if not row["acceptance"]:
                    row.pop("acceptance")
            if limit == 0:
                row = {k: v for k, v in row.items() if k in {"id", "status", "outcome", "evidence_chars", "evidence_sha256"}}
            compact.append(row)
        view["stages"] = compact
        if limit < 512 or any(len(str(s.get("evidence", ""))) > limit for s in steps):
            view["details_omitted"] = True
        if len(json.dumps(view, ensure_ascii=False).encode()) <= 7600:
            break
    # Keep every stage identity/state even for an unusually large legacy plan.
    for row in reversed(view["stages"]):
        if len(json.dumps(view, ensure_ascii=False).encode()) <= 7600:
            break
        row.pop("evidence_sha256", None)
        view["details_omitted"] = True
    return view


def sync_plan_view(path, view):
    """Update one derived block; the manifest remains authoritative on failure."""
    plan = Path(path).parent / "plan.md"
    if not plan.exists():
        return "absent"
    if plan.is_symlink():
        raise ControlError("plan_view_symlink")
    original = plan.read_text(encoding="utf-8")
    begin, end = "<!-- teamday:status:start -->", "<!-- teamday:status:end -->"
    if original.count(begin) != original.count(end) or original.count(begin) > 1:
        raise ControlError("plan_view_marker_conflict")
    def line(value):
        return " ".join(str(value).split()).replace("|", r"\|").replace("<", "&lt;")
    rows = [begin, "현재 단계 (manifest 자동 표시)", "", "| 단계 | 상태 | 결과 |", "| --- | --- | --- |"]
    rows += [f"| {line(s['id'])} | {line(s['status'])} | {line(s.get('outcome', ''))} |" for s in view["stages"]]
    rows += ["", "다음 행동: " + line(view["next_action"]), end]
    block = "\n".join(rows)
    if begin in original:
        left, right = original.index(begin), original.index(end)
        if right < left:
            raise ControlError("plan_view_marker_conflict")
        text = original[:left] + block + original[right + len(end):]
    else:
        original_body = re.sub(r"(?m)^## 현재 단계[ \t]*$", "## 이전 기록 — 현재 단계", original)
        text = block + "\n\n" + original_body
    if text == original:
        return "synced"
    fd, temporary = tempfile.mkstemp(prefix=".teamday-view-", dir=plan.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            os.fchmod(stream.fileno(), plan.stat().st_mode & 0o777)
            stream.write(text)
            stream.flush()
            os.fsync(stream.fileno())
        if plan.read_text(encoding="utf-8") != original:
            raise ControlError("plan_view_changed")
        os.replace(temporary, plan)
        descriptor = os.open(plan.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)
    return "synced"


def validate_step_event(event):
    required = {"operation_id", "expected_revision", "step_id", "event", "observed_at", "evidence", "next_action"}
    optional = {"run_id", "handoff_id", "outcome", "plan_id"}
    if not isinstance(event, dict) or not required <= event.keys() or event.keys() - required - optional:
        raise ControlError("invalid_step_event")
    limits = {"operation_id": 128, "expected_revision": 64, "step_id": 80, "event": 16,
              "observed_at": 64, "evidence": 2048, "next_action": 500, "run_id": 256,
              "handoff_id": 256, "outcome": 16, "plan_id": 128}
    for key, value in event.items():
        if (not isinstance(value, str) or not value.strip() or len(value) > limits[key] or
                any(ord(c) < 32 and c not in "\n\t" for c in value)):
            raise ControlError("invalid_step_event_field")
    if (not re.fullmatch(r"[A-Za-z0-9_.:-]{1,128}", event["operation_id"]) or
            not re.fullmatch(r"[a-f0-9]{64}", event["expected_revision"]) or
            event["event"] not in {"accepted", "started", "progress", "completed"}):
        raise ControlError("invalid_step_event")
    if event["event"] == "accepted" and (not event.get("handoff_id") or event.get("run_id")):
        raise ControlError("acceptance_requires_handoff_only")
    if event["event"] in {"started", "progress"} and not event.get("run_id"):
        raise ControlError("run_id_required")
    if event["event"] == "completed":
        if event.get("outcome") not in {"completed", "partial", "blocked"}:
            raise ControlError("completion_outcome_required")
    elif "outcome" in event:
        raise ControlError("unexpected_outcome")
    try:
        parse_time(event["observed_at"])
    except (ValueError, ControlError):
        raise ControlError("invalid_event_time") from None
    return hashlib.sha256(json.dumps({k: v for k, v in event.items() if k != "expected_revision"},
                                     sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def record_step(path, event, apply=False, *, state_dir=None, now=None):
    """Record supplied evidence, never dispatch work or infer native acceptance."""
    path = Path(path)
    meaning = validate_step_event(event)
    manifest, _ = manifest_snapshot(path)
    plan_id = manifest["plan_id"]
    directory = plan_directory(plan_id, state_dir)
    with target_lock(directory, "manifest", apply):
        manifest, revision = manifest_snapshot(path)
        if manifest["plan_id"] != plan_id or event.get("plan_id", plan_id) != plan_id:
            raise ControlError("plan_scope_mismatch")
        steps = canonical_steps(manifest)
        matches = [i for i, s in enumerate(steps) if s["id"] == event["step_id"]]
        if len(matches) != 1:
            raise ControlError("step_scope_mismatch")
        index, operation = matches[0], event["operation_id"]
        step = steps[index]
        record_path = directory / ("step-" + hashlib.sha256(operation.encode()).hexdigest() + ".json")
        if record_path.is_symlink():
            raise ControlError("receipt_symlink")
        receipt = read_json(record_path) if record_path.exists() else None
        if receipt and (receipt.get("event_hash") != meaning or receipt.get("manifest") != str(path.resolve())):
            raise ControlError("operation_conflict")
        marker = step.get("last_event") or {}
        applied = bool(receipt and (receipt.get("status") == "committed" or revision == receipt.get("after_revision") or
                       (marker.get("operation_id") == operation and marker.get("event_hash") == meaning)))
        if not applied:
            if revision != event["expected_revision"]:
                raise ControlError("revision_conflict")
            current = now or datetime.now(timezone.utc)
            observed = parse_time(event["observed_at"])
            if current.tzinfo is None or observed > current:
                raise ControlError("invalid_event_time")
            due, until = parse_time(step["due_at"]), parse_time(step["until"])
            # Daytime research/experiments can advance after the morning plan;
            # their due_at remains the checkpoint, not a dispatch permission.
            earliest = (due.replace(hour=9, minute=0, second=0, microsecond=0)
                        if step["kind"] == "work" and step["id"] in {"market_research", "experiment"} else due)
            kind = event["event"]
            if kind == "started" and not (earliest <= observed < until and earliest <= current < until):
                raise ControlError("outside_step_window")
            if kind != "accepted" and observed < earliest:
                raise ControlError("event_before_step")
            previous_time = step.get("updated_at")
            if previous_time and observed < parse_time(previous_time):
                raise ControlError("stale_step_event")
            if kind in {"progress", "completed"} and step.get("run_id") and event.get("run_id") != step["run_id"]:
                raise ControlError("run_mismatch")
            if kind == "progress" and (step["status"] != "running" or not step.get("run_id")):
                raise ControlError("progress_without_started_run")
            if step["status"] == "completed":
                raise ControlError("step_already_completed")
            step["next_action"] = event["next_action"]
            if kind == "accepted":
                step["acceptance"] = {k: event[k] for k in ("operation_id", "handoff_id", "observed_at", "evidence")}
            else:
                step.update(status="completed" if kind == "completed" else "running",
                            evidence=event["evidence"], updated_at=event["observed_at"])
                if event.get("run_id"):
                    step["run_id"] = event["run_id"]
                if kind == "completed":
                    step["outcome"] = event["outcome"]
            step["last_event"] = {"operation_id": operation, "event_hash": meaning}
            # Replace only the addressed step; preserve all unrelated/unknown fields.
            manifest["schedule_steps"][index] = step
            manifest["next_action"] = event["next_action"]
            encoded = (json.dumps(manifest, ensure_ascii=False, indent=2) + "\n").encode()
            receipt = {"plan_id": plan_id, "manifest": str(path.resolve()), "operation_id": operation,
                       "event_hash": meaning, "before_revision": revision,
                       "after_revision": hashlib.sha256(encoded).hexdigest(), "status": "prepared"}
            if not apply:
                return {"command_status": "planned", "work_status": step.get("outcome", step["status"]),
                        "summary": "단계 기록을 검증했습니다. 아직 적용하지 않았습니다.", "next_action": event["next_action"],
                        "revision": revision, "plan_id": plan_id, "operation_id": operation, "replayed": False}
            atomic_save(record_path, receipt)
            if manifest_snapshot(path)[1] != revision:
                raise ControlError("revision_conflict")
            atomic_save(path, manifest, pretty=True)
        view = inspect_manifest(path)
        result = {**view, "operation_id": operation, "replayed": applied,
                  "work_status": step.get("outcome", step["status"]), "summary": "접수 기록만 저장했습니다." if event["event"] == "accepted" else "단계 실행 근거를 기록했습니다."}
        if apply:
            try:
                result["plan_view"] = sync_plan_view(path, view)
                atomic_save(record_path, {**receipt, "status": "committed"})
            except (OSError, ControlError):
                result.update(command_status="partial", summary="단계 기록은 반영했으며 상태 표시 갱신을 재시도해야 합니다.", plan_view="pending")
        return result


def check_refresh_scope(manifest, repo, now):
    if manifest.get("enabled") is not True:
        raise ControlError("disabled")
    if not manifest.get("approval_source") or not parent_ready(repo, manifest["plan_id"]):
        raise ControlError("parent_not_approved_active")
    if now.tzinfo is None:
        raise ControlError("timezone_required")
    if now >= parse_time(manifest["end_at"]):
        raise ControlError("outside_refresh_window")
    check_weekly_scope(manifest, repo, now)


def refreshed_binding(target, directory, rpc):
    """Resolve an unused, idle incarnation of the exact approved main key.

    This never migrates a Goal or recovers a lost execution receipt. The start
    command still verifies the pinned incarnation before any native mutation.
    The caller holds this target's controller lock until the manifest is saved.
    """
    agent = target.get("agent_id")
    if (not isinstance(agent, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,80}", agent) or
            target.get("session_key") != "agent:" + agent + ":main" or
            not isinstance(target.get("session_id"), str) or not target["session_id"]):
        raise ControlError("existing_main_target_required")
    response = retry_rpc(rpc, "sessions.describe", {"key": target["session_key"], "agentId": agent})
    session = response.get("session") if isinstance(response, dict) else None
    if (not isinstance(session, dict) or session.get("key") != target["session_key"] or
            session.get("agentId") != agent or not isinstance(session.get("sessionId"), str) or
            not re.fullmatch(r"[A-Za-z0-9_.:-]{1,256}", session["sessionId"])):
        raise ControlError("session_identity_unconfirmed")
    if session["sessionId"] == target["session_id"]:
        return target
    key = hashlib.sha256(target["session_key"].encode()).hexdigest()[:16]
    receipt = directory / (key + ".json")
    if receipt.is_symlink() or receipt.exists():
        raise ControlError("session_binding_has_receipt")
    if "resume_goal_id" in target or "resume_receipt_file" in target:
        raise ControlError("session_binding_has_resume")
    if session.get("isMain") is not True or session.get("subagentRole") or session.get("spawnedBy"):
        raise ControlError("hidden_subagent")
    runtime = session.get("agentRuntime")
    if runtime and (not isinstance(runtime, dict) or runtime.get("id") not in {"codex", "pi"}):
        raise ControlError("unsupported_runtime")
    if active(session):
        raise ControlError("session_busy")
    if (session.get("hasActiveRun") is not False or session.get("activeRunIds") != [] or
            session.get("status") not in {"idle", "done", "killed", "error", "aborted", "completed"}):
        raise ControlError("session_idle_unconfirmed")
    goal = session.get("goal")
    if goal is not None and (not isinstance(goal, dict) or goal.get("status") != "complete"):
        raise ControlError("existing_goal")
    return {**target, "session_id": session["sessionId"]}


def prepare_manifest(path, apply=False, *, state_dir=None, refresh_sessions=False,
                     rpc=call_rpc, repo_root=None, now=None):
    path = Path(path)
    initial, _ = manifest_snapshot(path)
    directory = plan_directory(initial["plan_id"], state_dir)
    repo = Path(repo_root) if repo_root else Path(__file__).resolve().parents[1]
    if not isinstance(refresh_sessions, bool):
        raise ControlError("invalid_refresh_sessions")
    def observed_now():
        return now if now is not None else datetime.now(timezone.utc)
    with target_lock(directory, "manifest", apply), ExitStack() as locks:
        manifest, revision = manifest_snapshot(path)
        if manifest["plan_id"] != initial["plan_id"]:
            raise ControlError("plan_scope_mismatch")
        steps = schedule_steps(manifest)
        result = {"plan_id": manifest["plan_id"], "action": "prepare", "apply": apply,
                  "schedule_steps": steps}
        prepared = {**manifest, "schedule_steps": steps}
        if refresh_sessions:
            check_refresh_scope(manifest, repo, observed_now())
            targets = manifest.get("targets")
            if (not isinstance(targets, list) or not targets or
                    any(not isinstance(t, dict) or not isinstance(t.get("session_key"), str) for t in targets) or
                    len({t["session_key"] for t in targets}) != len(targets)):
                raise ControlError("invalid_targets")
            prepared["targets"], bindings = [], []
            for target in targets:
                row = {"agent_id": target.get("agent_id")}
                updated = target
                try:
                    key = hashlib.sha256(target["session_key"].encode()).hexdigest()[:16]
                    locks.enter_context(target_lock(directory, key, apply))
                    updated = refreshed_binding(target, directory, rpc)
                    row["status"] = "unchanged" if updated is target else "refreshed" if apply else "planned"
                    if updated is not target:
                        row.update(previous_session_id=target["session_id"], session_id=updated["session_id"])
                except ControlError as exc:
                    row.update(status="unconfirmed" if str(exc) == "rpc_unconfirmed" else "blocked", reason=str(exc))
                prepared["targets"].append(updated)
                bindings.append(row)
            failed = any(r["status"] in {"blocked", "unconfirmed"} for r in bindings)
            result.update(session_bindings=bindings, command_status="partial" if failed else "ok" if apply else "planned",
                          work_status="unknown", summary="기존 담당자 세션 연결을 확인했습니다. 업무를 새로 시작하지 않았습니다.")
        if apply:
            if manifest_snapshot(path)[1] != revision:
                raise ControlError("manifest_changed")
            if refresh_sessions:
                check_refresh_scope(manifest, repo, observed_now())
            atomic_save(path, prepared, pretty=True)
        return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("prepare", "inspect", "start", "stop", "status"))
    parser.add_argument("--manifest", required=True, type=Path)
    parser.add_argument("--state-dir", type=Path)
    parser.add_argument("--apply", action="store_true", help="apply mutations; default is read-only dry-run")
    parser.add_argument("--refresh-sessions", action="store_true",
                        help="prepare only: refresh unused, idle approved main session bindings")
    args = parser.parse_args()
    try:
        if args.refresh_sessions and args.action != "prepare":
            raise ControlError("refresh_requires_prepare")
        if args.action == "prepare":
            result = prepare_manifest(args.manifest, apply=args.apply, state_dir=args.state_dir,
                                      refresh_sessions=args.refresh_sessions)
        elif args.action == "inspect":
            result = inspect_manifest(args.manifest)
        else:
            result = run_control(args.manifest, args.action, apply=args.apply, state_dir=args.state_dir)
    except Exception as exc:
        result = {"action": args.action, "status": "error", "reason": str(exc) if isinstance(exc, ControlError) else "invalid_manifest"}
    print(json.dumps(result, ensure_ascii=False, sort_keys=True))
    failed = {"error", "unconfirmed", "mismatch"}
    if args.apply and args.action == "start":
        failed.update({"pending", "blocked"})
    return int(result.get("status") == "error" or result.get("command_status") == "partial" or
               any(x["status"] in failed for x in result.get("results", [])))


if __name__ == "__main__":
    raise SystemExit(main())
