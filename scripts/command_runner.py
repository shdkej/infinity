#!/usr/bin/env python3
"""Execute validated Infinity commands emitted by an AI planner.

The planner may be expansive: assumptions, alternatives, dissent, questions and
evidence are preserved in the plan. Only the small, registered command surface
can mutate Infinity state.
"""
from __future__ import annotations

import argparse
import datetime as dt
import fcntl
import hashlib
import json
import os
import subprocess
import sys
import re
from contextlib import ExitStack, contextmanager
from pathlib import Path
from typing import Any

import yaml

from intent_registry import append_archive, find_open, load_registry, normalize_entry, save_registry

ROOT = Path(__file__).resolve().parents[1]
KNOWLEDGE_LAB = ROOT.parent / "knowledge-lab"
CONTEXT_PACK_BUILDER = KNOWLEDGE_LAB / "scripts" / "build_context_pack.py"
TRACE_WRITER = ROOT / "scripts" / "record_intent_trace.py"
REGISTRY = ROOT / "data" / "command-registry.yaml"
RUN_LOG = ROOT / "data" / "command-runs.jsonl"
LANES = ("inbox", "active", "waiting")
ROLES = ("planner", "developer", "marketer", "operator")
SAFE_ID = re.compile(r"^[a-z][a-z0-9]*(?:-[a-z0-9]+)+$")
PERMISSION_RANK = {"L0": 0, "L1": 1, "L2": 2, "L3": 3}
SUCCESS_STATUSES = {"pass", "changed", "noop", "accepted", "dry_run"}


def now() -> str:
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def load_commands() -> dict[str, Any]:
    data = yaml.safe_load(REGISTRY.read_text(encoding="utf-8")) or {}
    if data.get("version") != 1 or not isinstance(data.get("commands"), dict):
        raise ValueError("invalid command registry")
    return data["commands"]


def load_runs() -> dict[str, dict[str, Any]]:
    if not RUN_LOG.exists():
        return {}
    with file_lock(".journal.lock", shared=True, blocking=True):
        result = {}
        for line in RUN_LOG.read_text(encoding="utf-8").splitlines():
            if line.strip():
                item = json.loads(line)
                result[str(item["command_id"])] = item
        return result


@contextmanager
def file_lock(suffix: str, *, shared: bool = False, blocking: bool = False):
    RUN_LOG.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(RUN_LOG) + suffix, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        mode = fcntl.LOCK_SH if shared else fcntl.LOCK_EX
        fcntl.flock(fd, mode if blocking else mode | fcntl.LOCK_NB)
        yield
    finally:
        os.close(fd)


@contextmanager
def run_lock(plan: dict[str, Any], commands: dict[str, Any], *, apply: bool):
    """Daily plans proceed independently of long shared-ledger dispatcher work."""
    managed = [commands[item["name"]]["handler"] == "teamday_execute" for item in plan["commands"]]
    if not apply and not any(managed):
        yield
        return
    with ExitStack() as locks:
        if apply and not all(managed):
            locks.enter_context(file_lock(".lock"))
        if any(managed):
            key = hashlib.sha256(plan["intent_id"].encode()).hexdigest()
            locks.enter_context(file_lock(f".plan-{key}.lock"))
        # One fixed file holds byte-range locks for command IDs across all plans.
        # This fences load/check/start without a growing file per operation, and
        # avoids holding the journal lock during handlers or native RPC calls.
        RUN_LOG.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(str(RUN_LOG) + ".commands.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        locks.callback(os.close, fd)
        offsets = {int.from_bytes(hashlib.sha256(str(item["command_id"]).encode()).digest()[:7], "big")
                   for item in plan["commands"]}
        for offset in sorted(offsets):
            fcntl.lockf(fd, fcntl.LOCK_EX | fcntl.LOCK_NB, 1, offset, os.SEEK_SET)
        yield


def append_run(record: dict[str, Any]) -> None:
    """A receipt must reach disk before crossing the next side-effect boundary."""
    payload = json.dumps(record, ensure_ascii=False, allow_nan=False) + "\n"
    with file_lock(".journal.lock", blocking=True):
        fd = os.open(RUN_LOG, os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "a", encoding="utf-8") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        directory = os.open(RUN_LOG.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)


def command_hashes(command: dict[str, Any], intent_id: str) -> tuple[str, str]:
    args = dict(command.get("args") or {})
    identity = {"command_id": str(command["command_id"]), "name": command["name"], "intent_id": intent_id, "args": args}
    def digest():
        return hashlib.sha256(json.dumps(identity, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False).encode()).hexdigest()
    request_hash = digest()
    # These are concurrency preconditions, not permission to change the target/work.
    args.pop("expected_revision", None)
    if command["name"] == "teamday.step" and isinstance(args.get("event"), dict):
        args["event"] = dict(args["event"])
        args["event"].pop("expected_revision", None)
    return digest(), request_hash


def successful(result: dict[str, Any]) -> bool:
    if "command_status" in result:
        ok = result["command_status"] in {"succeeded", "noop", "dry_run", "accepted"}
        ok = ok and result.get("status", "pass") in SUCCESS_STATUSES
    else:
        ok = result.get("status") in SUCCESS_STATUSES
    return ok and result.get("ok") is not False and not result.get("error") and all(result.get(key) in (None, 0) for key in ("returncode", "exit_code"))


def previous_result(previous: dict[str, Any], spec: dict[str, Any], request_hash: str) -> dict[str, Any] | None:
    """None permits one handler call; every other value is a receipt to return."""
    if not previous.get("semantic_hash"):
        return {"status": "unconfirmed", "reason": "legacy_receipt_unverified"}
    if spec.get("idempotency") == "none":
        return None
    if previous.get("state") in {"started", "unconfirmed"}:
        if spec.get("recovery_safe") is True:
            return None
        return {"status": "unconfirmed", "reason": "execution_unconfirmed"}
    result = previous.get("result")
    if previous.get("state") != "completed" or not isinstance(result, dict):
        return {"status": "unconfirmed", "reason": "receipt_unverified"}
    error = result.get("error")
    reason = result.get("reason") or (error.get("code") if isinstance(error, dict) else None)
    if (not successful(result) and spec.get("recovery_safe") is True
            and reason in spec.get("retryable_results", [])
            and previous.get("request_hash") and previous["request_hash"] != request_hash):
        return None
    if successful(result):
        return {"status": "noop", "reason": "already_run", "result": result}
    return {**result, "replayed": True}


def validate_plan(plan: dict[str, Any], commands: dict[str, Any]) -> list[str]:
    errors = []
    if plan.get("version") != 1:
        errors.append("plan.version must be 1")
    plan_intent_id = str(plan.get("intent_id") or "").strip()
    if not plan_intent_id:
        errors.append("plan.intent_id is required")
    elif not SAFE_ID.fullmatch(plan_intent_id):
        errors.append("plan.intent_id must be a safe kebab-case id")
    if not isinstance(plan.get("judgment"), dict):
        errors.append("plan.judgment is required; AI reasoning belongs here")
    if not isinstance(plan.get("commands"), list) or not plan["commands"]:
        errors.append("plan.commands must be a non-empty list")
    plan_permission = str(plan.get("permission", "L1")).upper()
    if plan_permission not in PERMISSION_RANK:
        errors.append("plan.permission must be L0, L1, L2 or L3")
    seen_command_ids: set[str] = set()
    for index, command in enumerate(plan.get("commands", [])):
        name = command.get("name") if isinstance(command, dict) else None
        spec = commands.get(name or "")
        if not spec:
            errors.append(f"commands[{index}]: unregistered command {name!r}")
            continue
        command_id = str(command.get("command_id") or "").strip()
        if not command_id:
            errors.append(f"commands[{index}]: command_id is required")
        elif command_id in seen_command_ids:
            errors.append(f"commands[{index}]: duplicate command_id {command_id!r} in plan")
        else:
            seen_command_ids.add(command_id)
        required_permission = str(spec.get("permission", "L3")).upper()
        if plan_permission in PERMISSION_RANK and required_permission in PERMISSION_RANK and PERMISSION_RANK[required_permission] > PERMISSION_RANK[plan_permission]:
            errors.append(f"commands[{index}]: {name} requires {required_permission}, plan allows {plan_permission}")
        args = command.get("args") or {}
        if not isinstance(args, dict):
            errors.append(f"commands[{index}]: args must be an object")
            continue
        for field in spec.get("required", []):
            if field not in args or args[field] in (None, "", []):
                errors.append(f"commands[{index}]: missing args.{field}")
        if "intent_id" in args and not SAFE_ID.fullmatch(str(args["intent_id"])):
            errors.append(f"commands[{index}]: args.intent_id must be a safe kebab-case id")
        if spec.get("handler") == "teamday_execute":
            try:
                teamday_arguments(name, args, plan_intent_id, command_id)
            except (ValueError, OSError, TypeError, KeyError):
                errors.append(f"commands[{index}]: invalid teamday arguments or manifest scope")
    return errors


def intent_register(args: dict[str, Any]) -> dict[str, Any]:
    data = load_registry()
    intent_id = str(args["intent_id"])
    if not SAFE_ID.fullmatch(intent_id):
        raise ValueError("intent_id must be a safe kebab-case id")
    if find_open(data, intent_id):
        return {"status": "noop", "reason": "already_open", "intent_id": intent_id}
    item = normalize_entry({
        "id": intent_id, "title": args["title"], "task_name": args["task_name"],
        "goal": args["goal"], "user_intent": args["user_intent"],
        "desired_outcome": args["desired_outcome"], "out_of_scope": args["out_of_scope"],
        "success_evidence": args["success_evidence"],
        "status": "inbox", "target_agent": args.get("target_agent", "genie"),
        "priority": args.get("priority", "normal"), "projects": args.get("projects", []),
        "task_type": args.get("task_type", "implementation"),
        "ai_judgment": args.get("ai_judgment", {}),
        "notification_channel": args.get("notification_channel", "telegram"),
        "notification_target": args.get("notification_target", "telegram:433493318"),
    }, "inbox")
    data["lanes"]["inbox"].append(item)
    save_registry(data)
    return {"status": "changed", "intent_id": intent_id, "lane": "inbox"}


def intent_move(args: dict[str, Any]) -> dict[str, Any]:
    data = load_registry()
    intent_id, source, target = str(args["intent_id"]), args["from_lane"], args["to_lane"]
    if source not in LANES or target not in LANES:
        raise ValueError("from_lane and to_lane must be inbox, active or waiting")
    found = find_open(data, intent_id)
    if not found:
        raise ValueError(f"intent not open: {intent_id}")
    actual_source, item = found
    if actual_source != source:
        raise ValueError(f"intent is in {actual_source}, not {source}")
    data["lanes"][source] = [x for x in data["lanes"][source] if x.get("id") != intent_id]
    moved = normalize_entry(dict(item), target)
    moved["transitioned_at"] = now()
    if args.get("reason"):
        moved["transition_reason"] = args["reason"]
    data["lanes"][target].append(moved)
    save_registry(data)
    return {"status": "changed", "intent_id": intent_id, "from": source, "to": target}


def intent_archive(args: dict[str, Any]) -> dict[str, Any]:
    data = load_registry()
    found = find_open(data, str(args["intent_id"]))
    if not found:
        return {"status": "noop", "reason": "already_archived_or_missing", "intent_id": args["intent_id"]}
    lane, item = found
    data["lanes"][lane] = [x for x in data["lanes"][lane] if x.get("id") != args["intent_id"]]
    item = dict(item)
    item.update({"status": "archived", "completed_at": args.get("completed_at", now()), "archive_reason": args["reason"]})
    save_registry(data)
    archive_path = append_archive(item)
    return {"status": "changed", "intent_id": args["intent_id"], "archive": str(archive_path.relative_to(ROOT))}


def role_fanout(args: dict[str, Any]) -> dict[str, Any]:
    if not SAFE_ID.fullmatch(str(args["intent_id"])):
        raise ValueError("intent_id must be a safe kebab-case id")
    roles = args.get("roles", list(ROLES))
    if tuple(roles) != ROLES:
        raise ValueError(f"role.fanout requires exactly {ROLES} in order")
    contract = args["shared_contract"]
    if not isinstance(contract, dict) or not contract.get("goal") or not contract.get("success_evidence"):
        raise ValueError("shared_contract requires goal and success_evidence")
    path = ROOT / "artifacts" / str(args["intent_id"]) / "work" / "role-fanout.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {"version": 1, "intent_id": args["intent_id"], "mode": "parallel", "roles": list(roles), "shared_contract": contract, "created_at": now()}
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return {"status": "changed", "artifact": str(path.relative_to(ROOT)), "roles": list(roles), "mode": "parallel"}


def trace_record(args: dict[str, Any]) -> dict[str, Any]:
    if not SAFE_ID.fullmatch(str(args["intent_id"])):
        raise ValueError("intent_id must be a safe kebab-case id")
    path = ROOT / "data" / "traces" / f"{args['intent_id']}.json"
    payload = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {"version": 1, "intent_id": args["intent_id"], "events": []}
    payload.setdefault("events", []).append({"type": args["event"], "at": now(), "data": args.get("data", {})})
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return {"status": "changed", "trace": str(path.relative_to(ROOT)), "event": args["event"]}


def safe_repo_path(value: str, *, required_prefix: str) -> Path:
    """Resolve a command path without allowing writes outside Infinity."""
    candidate = Path(str(value))
    if candidate.is_absolute() or ".." in candidate.parts:
        raise ValueError("path must be relative and stay inside Infinity")
    if not str(candidate).startswith(required_prefix):
        raise ValueError(f"path must be under {required_prefix}")
    return ROOT / candidate


def context_pack_build(args: dict[str, Any]) -> dict[str, Any]:
    intent_id = str(args["intent_id"])
    if not SAFE_ID.fullmatch(intent_id):
        raise ValueError("intent_id must be a safe kebab-case id")
    output = safe_repo_path(str(args["output_path"]), required_prefix="intents/context/")
    output.parent.mkdir(parents=True, exist_ok=True)
    command = [sys.executable, str(CONTEXT_PACK_BUILDER), "--route", str(args["route"]),
               "--request", str(args["request"]), "--output", str(output)]
    if "query" in args:
        command.extend(["--query", str(args["query"])])
    completed = subprocess.run(
        command,
        cwd=KNOWLEDGE_LAB, text=True, capture_output=True,
    )
    if completed.returncode:
        detail = (completed.stdout or completed.stderr).strip()
        raise RuntimeError(f"context pack build failed: {detail}")
    payload = json.loads(output.read_text(encoding="utf-8"))
    preflight = payload.get("preflight", {})
    selected_paths = [item.get("path") for item in payload.get("selected_context", []) if item.get("path")]
    return {
        "status": "changed", "context_pack": str(output.relative_to(ROOT)),
        "tool": preflight.get("tool"), "query": preflight.get("query"),
        "result_count": preflight.get("result_count", 0), "selected_paths": selected_paths,
    }


def trace_execution_record(args: dict[str, Any]) -> dict[str, Any]:
    intent_id = str(args["intent_id"])
    if not SAFE_ID.fullmatch(intent_id):
        raise ValueError("intent_id must be a safe kebab-case id")
    context_pack = safe_repo_path(str(args["context_pack"]), required_prefix="intents/context/")
    if not context_pack.is_file():
        raise ValueError(f"context pack does not exist: {args['context_pack']}")
    command = [sys.executable, str(TRACE_WRITER), "execution", "--intent-id", intent_id,
               "--context-pack", str(args["context_pack"]), "--next-decision", str(args["next_decision"])]
    for value in args["evidence_paths"]: command += ["--evidence", str(value)]
    for value in args["searches"]: command += ["--search", str(value)]
    for value in args.get("wiki_pages", []): command += ["--wiki-page", str(value)]
    for value in args.get("operational_log_sections", []): command += ["--operational-log", str(value)]
    if args.get("note"): command += ["--note", str(args["note"])]
    completed = subprocess.run(command, cwd=ROOT, text=True, capture_output=True)
    if completed.returncode:
        raise RuntimeError(f"trace execution record failed: {(completed.stderr or completed.stdout).strip()}")
    return {"status": "changed", "trace": f"data/traces/{intent_id}.json", "context_pack": str(args["context_pack"]), "searches": args["searches"], "wiki_pages": args.get("wiki_pages", []), "evidence_paths": args["evidence_paths"]}


def dispatcher_cycle(_: dict[str, Any]) -> dict[str, Any]:
    """Run the single canonical Infinity dispatcher through a registered command."""
    script = ROOT / "scripts" / "run_dispatcher_cycle.sh"
    completed = subprocess.run(["bash", str(script)], cwd=ROOT, text=True, capture_output=True)
    output = (completed.stdout or completed.stderr).strip()
    if completed.returncode:
        raise RuntimeError(f"dispatcher cycle failed: {output[-2000:]}")
    return {"status": "changed", "dispatcher": "scripts/run_dispatcher_cycle.sh", "output": output[-2000:]}


def git_verify(_: dict[str, Any]) -> dict[str, Any]:
    local = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip()
    remote = subprocess.check_output(["git", "ls-remote", "origin", "refs/heads/main"], cwd=ROOT, text=True).split()[0]
    return {"status": "pass" if local == remote else "fail", "local_sha": local, "remote_sha": remote}


def teamday_arguments(name, args, intent_id, command_id):
    """Bind every daily operation to the existing manifest of this plan."""
    allowed = {"teamday.control": {"manifest", "action", "refresh_sessions"},
               "teamday.step": {"manifest", "event"},
               "teamday.checkpoint": {"manifest", "job_id", "patch", "expected_revision"}}
    if name not in allowed or not isinstance(args, dict) or args.keys() - allowed[name]:
        raise ValueError("invalid_teamday_arguments")
    relative = Path(args.get("manifest", ""))
    expected = Path("artifacts") / intent_id / "work" / "night-control.json"
    path = ROOT / relative
    if relative != expected or path.is_symlink() or not path.resolve().is_relative_to(ROOT.resolve()):
        raise ValueError("manifest_scope_mismatch")
    manifest = json.loads(path.read_text())
    if manifest.get("plan_id") != intent_id:
        raise ValueError("plan_scope_mismatch")
    if name == "teamday.control" and args.get("action") not in {"inspect", "prepare", "status", "start", "stop"}:
        raise ValueError("invalid_control_action")
    if name == "teamday.control" and "refresh_sessions" in args and (
            args["action"] != "prepare" or not isinstance(args["refresh_sessions"], bool)):
        raise ValueError("invalid_refresh_sessions")
    if name == "teamday.step":
        from team_day_control import ControlError, validate_step_event
        event = {**args.get("event", {}), "operation_id": command_id}
        if args.get("event", {}).get("operation_id", command_id) != command_id:
            raise ValueError("operation_scope_mismatch")
        try:
            validate_step_event(event)
        except ControlError as exc:
            raise ValueError(str(exc)) from None
    if name == "teamday.checkpoint":
        jobs = {s.get("job_id") for s in manifest.get("schedule_steps", []) if isinstance(s, dict)}
        jobs.add("82bca5ad-0b2e-4a31-a0c1-3dd24f23add4")
        if not args.get("job_id") or args["job_id"] not in jobs:
            raise ValueError("checkpoint_job_scope_mismatch")
    return path


def teamday_execute(args):
    from team_day_control import ControlError, inspect_manifest, prepare_manifest, record_step, run_control
    from team_day_checkpoint import checkpoint
    name, apply = args["_command"], args["_apply"]
    supplied = {k: v for k, v in args.items() if not k.startswith("_")}
    try:
        path = teamday_arguments(name, supplied, args["_intent_id"], args["_command_id"])
        if name == "teamday.step":
            result = record_step(path, {**supplied["event"], "operation_id": args["_command_id"]}, apply=apply)
        elif name == "teamday.checkpoint":
            result = checkpoint({**supplied, "operation_id": args["_command_id"]}, apply=apply)
        elif supplied["action"] == "inspect":
            result = inspect_manifest(path)
        elif supplied["action"] == "prepare":
            options = {"refresh_sessions": supplied["refresh_sessions"]} if "refresh_sessions" in supplied else {}
            prepared = prepare_manifest(path, apply=apply, **options)
            result = inspect_manifest(path)
            result.update({key: prepared[key] for key in (
                "session_bindings", "command_status", "work_status", "summary") if key in prepared})
            if not apply and prepared.get("command_status") != "partial":
                result["command_status"] = "dry_run"
        else:
            result = run_control(path, supplied["action"], apply=apply)
            bad = any(r.get("status") in {"error", "unconfirmed", "mismatch", "blocked", "pending"}
                      for r in result.get("results", []))
            result["command_status"] = "unconfirmed" if bad else "succeeded" if apply or supplied["action"] == "status" else "dry_run"
            result["work_status"] = "unknown"
        result["command_status"] = {"ok": "succeeded", "planned": "dry_run", "partial": "unconfirmed"}.get(
            result.get("command_status"), result.get("command_status", "succeeded"))
        return result
    except ControlError as exc:
        reason = str(exc)
        uncertain = reason.startswith("rpc_") or reason == "checkpoint_write_unconfirmed"
        return {"command_status": "unconfirmed" if uncertain else "conflict" if reason == "revision_conflict" else "rejected",
                "reason": reason, "retryable": reason == "revision_conflict", "work_status": "unknown",
                "summary": "기록이 바뀌었습니다. 최신 상태를 확인한 뒤 같은 요청으로 다시 시도해야 합니다."
                           if reason == "revision_conflict" else "처리 여부를 확인하지 못했습니다. 기존 영수증을 다시 조회해야 합니다."
                           if uncertain else "요청 조건을 확인하지 못해 처리하지 않았습니다."}


HANDLERS = {"intent_register": intent_register, "intent_move": intent_move, "intent_archive": intent_archive, "role_fanout": role_fanout, "trace_record": trace_record, "context_pack_build": context_pack_build, "trace_execution_record": trace_execution_record, "dispatcher_cycle": dispatcher_cycle, "git_verify": git_verify, "teamday_execute": teamday_execute}


def execute_plan(plan: dict[str, Any], commands: dict[str, Any], apply: bool) -> dict[str, Any]:
    try:
        prior = load_runs()
    except (OSError, ValueError, KeyError, TypeError):
        return {"status": "error", "reason": "run_log_unreadable"}
    # Check the entire batch before executing its first command.
    hashes = {}
    for command in plan["commands"]:
        command_id = str(command["command_id"])
        hashes[command_id] = command_hashes(command, plan["intent_id"])
        previous = prior.get(command_id)
        if previous and previous.get("semantic_hash") and previous["semantic_hash"] != hashes[command_id][0]:
            return {"status": "rejected", "reason": "command_id_conflict", "command_id": command_id}
    results = []
    for command in plan["commands"]:
        command_id = str(command["command_id"])
        spec = commands[command["name"]]
        semantic_hash, request_hash = hashes[command_id]
        previous = prior.get(command_id)
        result = previous_result(previous, spec, request_hash) if previous else None
        invocation = command.get("args") or {}
        managed = spec.get("handler") == "teamday_execute"
        if managed:
            invocation = {**invocation, "_command": command["name"], "_intent_id": plan["intent_id"],
                          "_command_id": command_id, "_apply": apply}
        if result is None and not apply:
            result = teamday_execute(invocation) if managed and (
                command["name"] != "teamday.control" or invocation["action"] in {"inspect", "prepare", "status"}) else {
                "status": "dry_run", "name": command["name"]}
        if result is None:
            receipt = {"command_id": command_id, "name": command["name"], "intent_id": plan["intent_id"], "semantic_hash": semantic_hash, "request_hash": request_hash}
            try:
                append_run({**receipt, "state": "started", "at": now()})
            except (OSError, ValueError, TypeError):
                result = {"status": "error", "reason": "started_receipt_write_failed"}
            else:
                try:
                    result = HANDLERS[spec["handler"]](invocation)
                    if not isinstance(result, dict):
                        raise TypeError("handler result must be an object")
                    if result.get("status") in SUCCESS_STATUSES and not successful(result):
                        result = {**result, "status": "fail"}
                except Exception as exc:
                    # The handler may have acted before its response failed. Never
                    # print raw exception text or assume this means nothing happened.
                    result = {"status": "unconfirmed", "reason": "handler_response_failed", "error_type": type(exc).__name__}
                state = "unconfirmed" if result.get("status") == "unconfirmed" or result.get("command_status") == "unconfirmed" else "completed"
                try:
                    append_run({**receipt, "state": state, "at": now(), "result": result})
                except (OSError, ValueError, TypeError):
                    result = {"status": "unconfirmed", "reason": "result_receipt_write_failed"}
        results.append({**result, "command_id": command_id})
        if not successful(result):
            return {"status": "fail", "intent_id": plan["intent_id"], "results": results}
    return {"status": "pass", "intent_id": plan["intent_id"], "results": results}


def run(plan: dict[str, Any], apply: bool) -> dict[str, Any]:
    commands = load_commands()
    errors = validate_plan(plan, commands)
    if errors:
        return {"status": "rejected", "errors": errors}
    try:
        with run_lock(plan, commands, apply=apply):
            return execute_plan(plan, commands, apply)
    except BlockingIOError:
        return {"status": "blocked", "reason": "runner_busy"}
    except OSError:
        return {"status": "error", "reason": "runner_storage_unavailable"}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("plan", nargs="?", help="JSON plan path; stdin when omitted")
    parser.add_argument("--command", help="one registered command, using the same plan validation")
    parser.add_argument("--intent-id")
    parser.add_argument("--command-id", help="caller-owned stable operation id; never generated")
    parser.add_argument("--args-json", help="JSON object for the registered command")
    parser.add_argument("--apply", action="store_true", help="apply commands; default is validation/dry-run")
    args = parser.parse_args()
    if args.command:
        if args.plan or not args.intent_id or not args.command_id or args.args_json is None:
            parser.error("--command requires --intent-id, --command-id and --args-json, without a plan file")
        try:
            command_args = json.loads(args.args_json)
        except ValueError:
            parser.error("--args-json must be a JSON object")
        if not isinstance(command_args, dict):
            parser.error("--args-json must be a JSON object")
        plan = {"version": 1, "intent_id": args.intent_id, "judgment": {}, "commands": [{"command_id": args.command_id, "name": args.command, "args": command_args}]}
    else:
        if any(value is not None for value in (args.intent_id, args.command_id, args.args_json)):
            parser.error("--intent-id, --command-id and --args-json require --command")
        raw = Path(args.plan).read_text(encoding="utf-8") if args.plan else sys.stdin.read()
        plan = json.loads(raw)
    result = run(plan, args.apply)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result["status"] in {"pass", "dry_run"} else 2


if __name__ == "__main__":
    raise SystemExit(main())
