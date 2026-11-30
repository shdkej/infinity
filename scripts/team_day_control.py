#!/usr/bin/env python3
"""Bounded, receipt-backed controls for existing sessions. Dry-run by default."""
from __future__ import annotations

import argparse
from contextlib import contextmanager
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


def atomic_save(path, value):
    fd, temporary = tempfile.mkstemp(prefix=".receipt-", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            os.fchmod(stream.fileno(), 0o600)
            json.dump(value, stream, ensure_ascii=False, sort_keys=True)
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
        for child in lines[i + 1:]:
            if child.strip() and len(child) - len(child.lstrip()) <= indent:
                break
            scalar = re.fullmatch(r"\s+(status|approval_status):\s*['\"]?([a-z_]+)['\"]?\s*", child)
            if scalar:
                fields.setdefault(scalar[1], []).append(scalar[2])
        records.append(fields)
    if len(records) != 1 or records[0].get("status") != ["active"]:
        return False
    approvals = records[0].get("approval_status", [])
    return len(approvals) == 1 and approvals[0] in {
        "approved", "approved_daytime", "approved_night", "approved_day_and_night"}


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
        payload = state.get("start_payload")
        if not payload:
            try:
                message = goal_message(target, manifest, base)
            except ControlError as exc:
                return {"status": "pending", "reason": str(exc)}
            session = describe(rpc, target)
            if current_goal(session) and current_goal(session).get("status") != "complete":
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
            if not apply:
                return {"status": "planned", "operation_id": payload["idempotencyKey"]}
            state = {"plan_id": manifest["plan_id"], "target": identity(target), "start_payload": payload}
            atomic_save(state_path, state)
        elif not apply:
            return {"status": "pending", "reason": "start_receipt_unconfirmed"}
        else:
            # A lost response may already have created a Goal. Replay the exact
            # request to recover its durable receipt, never infer ownership.
            describe(rpc, target)
        response = retry_rpc(rpc, "chat.send", payload, lambda: start_guard(target))
        if (response.get("sessionId") != target["session_id"] or
                response.get("operationId") != payload["idempotencyKey"] or
                not response.get("goalId") or not response.get("runId")):
            return {"status": "unconfirmed", "reason": "start_receipt_incomplete"}
        state["start_receipt"] = response
        atomic_save(state_path, state)
        return {"status": "started", "goal_id": response["goalId"], "run_id": response["runId"]}

    session = describe(rpc, target)
    goal = current_goal(session)
    if action == "status":
        return {"status": "observed", "goal_status": goal.get("status"),
                "has_active_run": active(session), "owned": bool(receipt and goal.get("id") == receipt.get("goalId")),
                "receipt_present": bool(receipt)}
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
    if goal.get("status") != "paused":
        payload = state.get("pause_payload")
        if not payload:
            payload = {**identity(target), "goalId": goal["id"], "action": "pause",
                       "operationId": "teamday-pause-" + hashlib.sha256((manifest["plan_id"] + goal["id"]).encode()).hexdigest(),
                       "issuedAtMs": int(now.timestamp() * 1000),
                       "note": "User-specified daily work deadline reached: " + manifest["end_at"]}
            state["pause_payload"] = payload
            atomic_save(state_path, state)
        state["pause_receipt"] = retry_rpc(rpc, "sessions.goal.update", payload)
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


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("start", "stop", "status"))
    parser.add_argument("--manifest", required=True, type=Path)
    parser.add_argument("--state-dir", type=Path)
    parser.add_argument("--apply", action="store_true", help="apply mutations; default is read-only dry-run")
    args = parser.parse_args()
    try:
        result = run_control(args.manifest, args.action, apply=args.apply, state_dir=args.state_dir)
    except Exception as exc:
        result = {"action": args.action, "status": "error", "reason": str(exc) if isinstance(exc, ControlError) else "invalid_manifest"}
    print(json.dumps(result, ensure_ascii=False, sort_keys=True))
    return int(result.get("status") == "error" or any(x["status"] in {"error", "unconfirmed", "mismatch"} for x in result.get("results", [])))


if __name__ == "__main__":
    raise SystemExit(main())
