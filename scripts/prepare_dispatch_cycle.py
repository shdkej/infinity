#!/usr/bin/env python3
"""Build a read-only, origin/main-based Infinity dispatcher plan."""
from __future__ import annotations

import argparse
import datetime as dt
import json
import re
import subprocess
import uuid
from pathlib import Path
from typing import Any
import yaml

try:
    from project_executor_registry import resolve_fields
except ModuleNotFoundError:
    from scripts.project_executor_registry import resolve_fields

ROOT = Path(__file__).resolve().parents[1]
LANES = ("Backlog", "Inbox", "Active", "Waiting", "Archive")
MAX_ACTIVE = 3
# A synchronous dispatcher handoff is capped at 8 minutes. Do not let an
# accepted-but-failed handoff suppress the next 10-minute recovery cycle.
FRESH_MINUTES = 8
EXPANSION_TARGET_MIN = 50
EXPANSION_TARGET_MAX = 60

def split_sections(text: str) -> dict[str, str]:
    if text.lstrip().startswith(("version:", "{", "---")):
        data = yaml.safe_load(text) or {}
        sections = {}
        for lane, key in (("Backlog", "backlog"), ("Inbox", "inbox"), ("Active", "active"), ("Waiting", "waiting")):
            blocks = []
            for item in data.get("lanes", {}).get(key, []):
                blocks.append(f"### [{item.get('id')}] {item.get('task_name') or item.get('title')}\n" + "\n".join(f"- {k}: {v}" for k, v in item.items() if k not in {"id", "title", "task_name"}))
            sections[lane] = "\n".join(blocks)
        sections["Archive"] = ""
        return sections
    matches = list(re.finditer(r"^## (Inbox|Active|Waiting|Archive)\s*$", text, re.M))
    return {match.group(1): text[match.end(): matches[i + 1].start() if i + 1 < len(matches) else len(text)] for i, match in enumerate(matches)}

def parse_entries(text: str, lane: str) -> list[dict[str, Any]]:
    if text.lstrip().startswith(("version:", "{", "---")):
        data = yaml.safe_load(text) or {}
        key = {"Backlog": "backlog", "Inbox": "inbox", "Active": "active", "Waiting": "waiting", "Archive": "archive"}[lane]
        rows = data.get("lanes", {}).get(key, []) if key != "archive" else data.get("archive", [])
        return [{"id": str(item.get("id") or ""), "title": str(item.get("task_name") or item.get("title") or ""), "lane": lane, "fields": {str(k): str(v) for k, v in item.items()}} for item in rows]
    starts = list(re.finditer(r"^### \[([^\]]+)\]\s*(.+?)\s*$", text, re.M))
    entries: list[dict[str, Any]] = []
    for i, match in enumerate(starts):
        body = text[match.end(): starts[i + 1].start() if i + 1 < len(starts) else len(text)]
        fields = {f.group(1): f.group(2) for f in re.finditer(r"^- ([a-zA-Z0-9_]+):\s*(.*?)\s*$", body, re.M)}
        entries.append({"id": match.group(1), "title": match.group(2), "lane": lane, "fields": fields})
    return entries

def expected_status(lane: str) -> set[str]:
    return {"Backlog": {"backlog"}, "Inbox": {"", "inbox"}, "Active": {"active"}, "Waiting": {"waiting", "blocked", "deadline_missed", "experiment_failed"}, "Archive": {"archived", "completed", "complete", "done"}}[lane]

def fresh_trace(intent_id: str, repo: Path, reference: dt.datetime, sha: str) -> dict[str, str] | None:
    path = repo / "data" / "traces" / f"{intent_id}.json"
    try:
        raw = path.read_text(encoding="utf-8") if sha == "fixture" else subprocess.check_output(["git", "show", f"origin/main:data/traces/{intent_id}.json"], cwd=repo, text=True)
        parsed = json.loads(raw)
        # Early dispatcher traces were stored as a plain event list.  Treat
        # them as a legacy-compatible read format so one old active Intent
        # cannot abort planning for every current Intent.
        events = parsed.get("events", []) if isinstance(parsed, dict) else parsed if isinstance(parsed, list) else []
    except (json.JSONDecodeError, subprocess.CalledProcessError, FileNotFoundError):
        return None
    for event in reversed(events):
        if event.get("type") not in {"dispatcher_handoff", "execution"}:
            continue
        try:
            at = dt.datetime.fromisoformat(str(event.get("at") or event.get("timestamp") or "").replace("Z", "+00:00"))
        except ValueError:
            continue
        status = str(event.get("status", "")).lower()
        if status in {"", "accepted", "running", "dispatched", "resumed"} and reference - at <= dt.timedelta(minutes=FRESH_MINUTES):
            return {"at": at.isoformat(), "status": status or "execution", "path": str(path.relative_to(repo))}
    return None

def intent_deadline(entry: dict[str, Any]) -> dt.datetime | None:
    """Parse the canonical Intent deadline only when it is timezone-aware."""
    raw_deadline = entry["fields"].get("deadline", "").strip()
    if not raw_deadline:
        return None
    try:
        deadline = dt.datetime.fromisoformat(raw_deadline.replace("Z", "+00:00"))
        if deadline.tzinfo is None or deadline.utcoffset() is None:
            return None
        return deadline
    except (TypeError, ValueError):
        return None

def explicit_future_deadline(entry: dict[str, Any], reference: dt.datetime) -> dt.datetime | None:
    """Return a recorded canonical deadline only while it is still future."""
    deadline = intent_deadline(entry)
    return deadline if deadline is not None and reference < deadline else None

def task_plan_state(entry: dict[str, Any], repo: Path, sha: str, reference: dt.datetime) -> dict[str, Any]:
    """Return the currently executable task from the canonical task plan.

    An Active Intent without an active plan task is not an execution resume.
    It must first activate one pending task (or report that its plan is
    malformed), otherwise a dispatcher can repeatedly hand it off without
    doing work.
    """
    path = entry["fields"].get("task_plan", "")
    if not path:
        if entry["fields"].get("research_mode", "").strip().lower() == "exploratory_research":
                # Exploratory research does not require a task plan or a
                # deadline. A deadline gates automatic leaf expansion, not
                # the initial execution of a user-approved research intent.
                return {"state": "exploratory"}
        return {"state": "missing_plan"}
    try:
        raw = (repo / path).read_text(encoding="utf-8") if sha == "fixture" else subprocess.check_output(
            ["git", "show", f"origin/main:{path}"], cwd=repo, text=True
        )
        plan = json.loads(raw)
        tasks = plan.get("tasks", [])
    except (OSError, json.JSONDecodeError, subprocess.CalledProcessError):
        return {"state": "unreadable_plan", "path": path}
    if plan.get("cycle_contract_version") == 1:
        violations = []
        for task in tasks:
            if str(task.get("status", "")).lower() in {"done", "completed", "skipped"}:
                continue
            missing = [field for field in ("cycle_id", "cycle_goal", "validation", "closure_check", "evidence") if not task.get(field)]
            try:
                timebox_valid = 0 < int(task.get("max_minutes", 0)) <= 30
            except (TypeError, ValueError):
                timebox_valid = False
            if missing or not timebox_valid:
                violations.append({"task_id": task.get("id"), "missing": missing, "invalid_timebox": not timebox_valid})
        if violations:
            return {"state": "cycle_contract_violation", "violations": violations}
    done_states = {"done", "completed", "skipped"}
    by_id = {str(task.get("id")): task for task in tasks}
    active = next((task for task in tasks if str(task.get("status", "")).lower() == "active"), None)
    if active:
        try:
            started = dt.datetime.fromisoformat(str(active.get("started_at", "")).replace("Z", "+00:00"))
            maximum = int(active.get("max_minutes", 0))
            if maximum > 0 and dt.datetime.now(dt.timezone.utc) >= started + dt.timedelta(minutes=maximum):
                return {"state": "timebox_expired", "task_id": active.get("id"), "task_title": active.get("title"), "max_minutes": maximum}
        except (TypeError, ValueError):
            pass
        return {"state": "active", "task_id": active.get("id"), "task_title": active.get("title")}
    def dependencies_done(task: dict[str, Any]) -> bool:
        dependencies = task.get("depends_on", [])
        if isinstance(dependencies, str):
            dependencies = [dependencies]
        return all(str(by_id.get(str(dependency), {}).get("status", "")).lower() in done_states for dependency in dependencies)
    pending = next((task for task in tasks if str(task.get("status", "")).lower() == "pending" and dependencies_done(task)), None)
    if pending:
        return {"state": "activate_pending", "task_id": pending.get("id"), "task_title": pending.get("title")}
    if any(str(task.get("status", "")).lower() == "pending" for task in tasks):
        return {"state": "blocked_dependencies"}
    return {"state": "complete_or_invalid"}

def task_plan_expansion(entry: dict[str, Any], repo: Path, sha: str, reference: dt.datetime) -> dict[str, Any] | None:
    """Return bounded replenishment only for an explicitly deadline-bound plan still before deadline."""
    deadline = explicit_future_deadline(entry, reference)
    if deadline is None:
        return None
    path = entry["fields"].get("task_plan", "")
    if not path:
        return None
    try:
        raw = (repo / path).read_text(encoding="utf-8") if sha == "fixture" else subprocess.check_output(
            ["git", "show", f"origin/main:{path}"], cwd=repo, text=True
        )
        plan = json.loads(raw)
    except (OSError, json.JSONDecodeError, subprocess.CalledProcessError):
        return None
    policy = plan.get("expansion_policy")
    if not isinstance(policy, dict) or not policy.get("enabled"):
        return None
    try:
        target = int(policy.get("target_total_tasks"))
        batch = int(policy.get("batch_size"))
        minimum = int(policy.get("min_ready_tasks"))
    except (TypeError, ValueError):
        return {"state": "invalid_expansion_policy"}
    if not (EXPANSION_TARGET_MIN <= target <= EXPANSION_TARGET_MAX) or not (1 <= batch <= 10) or not (1 <= minimum <= 10):
        return {"state": "invalid_expansion_policy"}
    brief = str(policy.get("expansion_brief", "")).strip()
    if not brief:
        return {"state": "invalid_expansion_policy"}
    tasks = plan.get("tasks", [])
    leaf_tasks = [task for task in tasks if re.fullmatch(r"T\d+\.\d+", str(task.get("id", "")))]
    total = len(leaf_tasks)
    ready = sum(str(task.get("status", "")).lower() in {"pending", "active"} for task in leaf_tasks)
    if total < target and ready < minimum:
        task_plan_doc = entry["fields"].get("task_plan_doc", "")
        if not task_plan_doc:
            return {"state": "invalid_expansion_policy"}
        return {"state": "replenish", "deadline": deadline.isoformat(), "task_plan": path, "task_plan_doc": task_plan_doc, "target_total_tasks": target, "batch_size": min(batch, target - total), "current_total_tasks": total, "current_leaf_ids": sorted(str(task.get("id")) for task in leaf_tasks), "ready_tasks": ready, "expansion_brief": brief}
    return None

def canonical(repo: Path, intents: Path | None) -> tuple[str, str]:
    if intents:
        return intents.read_text(encoding="utf-8"), "fixture"
    subprocess.run(["git", "fetch", "origin", "main"], cwd=repo, check=True, capture_output=True, text=True)
    sha = subprocess.check_output(["git", "rev-parse", "origin/main"], cwd=repo, text=True).strip()
    return subprocess.check_output(["git", "show", "origin/main:INTENTS.yaml"], cwd=repo, text=True), sha

def priority(entry: dict[str, Any]) -> tuple[int, str, str]:
    rank = {"critical": 0, "high": 1, "normal": 2, "low": 3}.get(entry["fields"].get("priority", "normal").lower(), 2)
    return rank, entry["fields"].get("requested", ""), entry["id"]


def project_executor(entry: dict[str, Any]) -> dict[str, Any] | None:
    """Resolve a domain executor while keeping Genie as Infinity owner."""
    resolved = resolve_fields(entry["fields"])
    return resolved.get("executor") if resolved.get("status") == "resolved" else None

def due_autonomous_retry(entry: dict[str, Any], reference: dt.datetime) -> bool:
    fields = entry["fields"]
    if fields.get("waiting_on", "").lower() != "agent" or fields.get("retry_policy", "").lower() != "autonomous":
        return False
    deadline = intent_deadline(entry)
    if deadline is not None and reference >= deadline:
        return False
    # `waiting_on: agent` means that the dispatcher owns the next move.  A
    # retry timestamp can postpone that move, but its absence must not turn an
    # agent-owned blocker into a permanent queue orphan.
    raw_retry_at = fields.get("next_retry_at", "").strip()
    if not raw_retry_at:
        return True
    try:
        retry_at = dt.datetime.fromisoformat(raw_retry_at.replace("Z", "+00:00"))
    except ValueError:
        return False
    if retry_at > reference:
        return False
    return True

def waiting_closeout_reason(entry: dict[str, Any], repo: Path, sha: str, reference: dt.datetime) -> str | None:
    """Identify completed work held only by an internal archive record."""
    fields = entry["fields"]
    if fields.get("waiting_on", "").lower() != "internal":
        return None
    if task_plan_state(entry, repo, sha, reference).get("state") == "complete_or_invalid":
        return "completed_plan_has_only_internal_closeout_work"
    return None

def card_contract_errors(entry: dict[str, Any]) -> list[str]:
    """Keep deadline-bound Active cards observable through every state transition."""
    if (entry["lane"] != "Active" or not entry["fields"].get("deadline")
            or entry["fields"].get("research_mode", "").strip().lower() == "exploratory_research"):
        return []
    fields = entry["fields"]
    required = (
        "deadline_local", "task_plan", "trace", "notification_channel",
        "notification_target", "notification_reply_to", "task_plan_doc", "task_plan_template",
    )
    return [field for field in required if not fields.get(field)]

def human_plan_format_errors(entry: dict[str, Any], repo: Path, sha: str) -> list[str]:
    """Enforce the canonical human task-timeline contract for deadline work."""
    if (sha == "fixture" or entry["lane"] != "Active" or not entry["fields"].get("deadline")
            or entry["fields"].get("research_mode", "").strip().lower() == "exploratory_research"):
        return []
    path = entry["fields"].get("task_plan_doc", "")
    try:
        text = subprocess.check_output(["git", "show", f"origin/main:{path}"], cwd=repo, text=True)
    except subprocess.CalledProcessError:
        return ["unreadable_task_plan_doc"]
    required = {
        "timeline_title": r"(?m)^# .+ — 실행 타임라인$",
        "summary": r"(?m)^`마감: .+` · `실행: .+` · `태스크: .+`$",
        "tree_fence": r"(?ms)^```text\n[●◐○] T\d+.*?^```$",
        "tree": r"(?m)^[●◐○] T\d+",
        "leaf": r"(?m)^│  [●◐○] T\d+\.\d+",
        "estimate": r"예상/최대",
        "evidence": r"증거:",
        "timing": r"시작/완료/실제:",
        "deviation": r"(?m)^├─ — .+",
        "boundary": r"└─ — 보호 경계",
        "next_action": r"\*\*지금 다음 행동:\*\*",
    }
    return [name for name, pattern in required.items() if not re.search(pattern, text)]

def build_plan(text: str, sha: str, repo: Path) -> dict[str, Any]:
    sections = split_sections(text)
    # Backlog is a human-review queue and older fixtures may not declare it.
    # Treat an absent backlog as empty so the dispatcher contract stays
    # backwards compatible while new registries expose the lane explicitly.
    missing = [lane for lane in LANES if lane != "Backlog" and lane not in sections]
    sections.setdefault("Backlog", "")
    if missing:
        raise ValueError("missing_lanes:" + ",".join(missing))
    entries = [entry for lane in LANES for entry in parse_entries(sections[lane], lane)]
    invalid = []
    for entry in entries:
        if (entry["lane"] == "Active" and
                entry["fields"].get("dispatcher_excluded", "").strip().lower() == "true"):
            # The owning coordinator validates these cards. A diagnostic here
            # must not wake the general dispatcher for excluded parent work.
            continue
        status = entry["fields"].get("status", "")
        if status.lower() not in expected_status(entry["lane"]):
            invalid.append({"intent_id": entry["id"], "lane": entry["lane"], "status": status, "reason": "lane_status_mismatch"})
        missing = card_contract_errors(entry)
        if missing:
            invalid.append({"intent_id": entry["id"], "lane": entry["lane"], "status": status, "reason": "missing_card_contract", "missing_fields": missing})
        format_errors = human_plan_format_errors(entry, repo, sha)
        if format_errors:
            invalid.append({"intent_id": entry["id"], "lane": entry["lane"], "status": status, "reason": "task_plan_format_violation", "missing_fields": format_errors})
    backlog = [e for e in entries if e["lane"] == "Backlog"]
    inbox = [e for e in entries if e["lane"] == "Inbox"]
    active = [e for e in entries if e["lane"] == "Active"]
    waiting = [e for e in entries if e["lane"] == "Waiting"]
    reference = dt.datetime.now(dt.timezone.utc)
    live, resume, plan_activation, missing_plan_repair, timebox_reassessment, dependency_blocked, terminalization, waiting_closeout, expansion = [], [], [], [], [], [], [], [], []
    for entry in active:
        if entry["fields"].get("dispatcher_excluded", "").strip().lower() == "true":
            # SAM-coordinated parent plans stay observable in the registry but
            # are handed off through their saved coordinator, not the general
            # Pio dispatcher. Keep them out of every automatic candidate lane.
            continue
        deadline = intent_deadline(entry)
        if deadline is not None and reference >= deadline:
            item = {"intent_id": entry["id"], "title": entry["title"], "evidence": fresh_trace(entry["id"], repo, reference, sha), "task_state": {"state": "deadline_reached", "deadline": deadline.isoformat()}}
            terminalization.append(item)
            continue
        task_state = task_plan_state(entry, repo, sha, reference)
        item = {"intent_id": entry["id"], "title": entry["title"], "evidence": fresh_trace(entry["id"], repo, reference, sha), "task_state": task_state}
        if entry["fields"].get("deadline", "").strip() and deadline is None:
            item["deadline_issue"] = "invalid_or_timezone_naive_canonical_deadline_suppresses_expansion"
        executor = project_executor(entry)
        if executor:
            item["project_executor"] = executor
            item["project_task_id"] = entry["fields"].get("project_task_id") or entry["id"]
        expansion_state = task_plan_expansion(entry, repo, sha, reference)
        if expansion_state and expansion_state["state"] == "invalid_expansion_policy":
            invalid.append({"intent_id": entry["id"], "lane": entry["lane"], "status": entry["fields"].get("status", ""), "reason": "invalid_expansion_policy"})
        elif expansion_state and expansion_state["state"] == "replenish":
            expansion.append({**item, "expansion": expansion_state})
        if task_state["state"] == "activate_pending":
            plan_activation.append(item)
        elif task_state["state"] == "missing_plan":
            # Do not manufacture the first evidence-bearing leaf for a task
            # without an explicit future deadline. Close out from existing
            # artifacts instead; user/external boundaries remain for closeout.
            if explicit_future_deadline(entry, reference):
                missing_plan_repair.append(item)
            else:
                item["task_state"] = {"state": "no_deadline_missing_plan"}
                terminalization.append(item)
        elif task_state["state"] in {"active", "exploratory"}:
            (live if item["evidence"] else resume).append(item)
        elif task_state["state"] == "timebox_expired":
            item["timebox_reassessment"] = {"allow_split": explicit_future_deadline(entry, reference) is not None}
            timebox_reassessment.append(item)
        elif task_state["state"] == "blocked_dependencies":
            dependency_blocked.append(item)
        elif task_state["state"] == "complete_or_invalid":
            # A fully completed task plan is a terminal transition, not an
            # invalid Active intent. Hand it back once so the executor can
            # perform the contract-gated Archive/Waiting decision.
            terminalization.append(item)
        elif task_state["state"] == "cycle_contract_violation":
            invalid.append({"intent_id": entry["id"], "lane": entry["lane"], "status": entry["fields"].get("status", ""), "reason": "cycle_contract_violation", "task_state": task_state})
        else:
            invalid.append({"intent_id": entry["id"], "lane": entry["lane"], "status": entry["fields"].get("status", ""), "reason": "task_plan_has_no_active_or_pending_task", "task_state": task_state})
    for entry in waiting:
        reason = waiting_closeout_reason(entry, repo, sha, reference)
        if reason:
            waiting_closeout.append({"intent_id": entry["id"], "title": entry["title"], "target_agent": "genie", "reason": reason})
    slots = max(0, MAX_ACTIVE - len(active))
    waiting_retry = [{"intent_id": e["id"], "title": e["title"], "target_agent": "genie", "reason": "autonomous_retry_due"} for e in sorted(waiting, key=priority) if due_autonomous_retry(e, reference)][:slots]
    remaining_slots = max(0, slots - len(waiting_retry))
    promote = []
    for e in sorted(inbox, key=priority)[:remaining_slots]:
        if e["fields"].get("target_agent", "genie") != "genie":
            continue
        item = {"intent_id": e["id"], "title": e["title"], "target_agent": "genie", "reason": "available_active_slot"}
        executor = project_executor(e)
        if executor:
            item["project_executor"] = executor
            item["project_task_id"] = e["fields"].get("project_task_id") or e["id"]
        promote.append(item)
    invalid_ids = {e["intent_id"] for e in invalid}
    raw_handoff = waiting_closeout + waiting_retry + promote + expansion + missing_plan_repair + plan_activation + timebox_reassessment + terminalization + resume
    handoff = []
    seen_handoffs: set[str] = set()
    for item in raw_handoff:
        if item["intent_id"] in seen_handoffs or (item["intent_id"] in invalid_ids and item not in waiting_closeout):
            continue
        seen_handoffs.add(item["intent_id"])
        handoff.append(item)
    followups = []
    for entry in entries:
        if entry["lane"] != "Archive":
            continue
        report = entry["fields"].get("report", "")
        # Some intentionally lightweight exploratory research records use a
        # descriptive sentinel instead of a report file.  Only repository-local
        # report paths are eligible for follow-up parsing; passing a sentinel to
        # ``git show`` emits a misleading fatal diagnostic on every cron cycle.
        report_path = Path(report)
        if not report or report_path.is_absolute() or ".." in report_path.parts or not report_path.suffix:
            continue
        try:
            report_text = (repo / report_path).read_text(encoding="utf-8") if sha == "fixture" else subprocess.check_output(["git", "show", f"origin/main:{report_path.as_posix()}"], cwd=repo, text=True)
        except (OSError, subprocess.CalledProcessError):
            continue
        ids = re.search(r"(?mi)^\s*(?:- )?follow_up_intent_ids:\s*(.+?)\s*$", report_text)
        reasons = re.search(r"(?mi)^\s*(?:- )?follow_up_not_created_reasons:\s*(.+?)\s*$", report_text)
        if ids or reasons:
            followups.append({"intent_id": entry["id"], "report": report, "follow_up_intent_ids": ids.group(1) if ids else "", "follow_up_not_created_reasons": reasons.group(1) if reasons else ""})
    dispatch_required = bool(handoff or followups or invalid)
    return {"schema_version": 1, "run_id": "dispatch-" + uuid.uuid4().hex, "at": reference.replace(microsecond=0).isoformat().replace("+00:00", "Z"), "canonical_sha": sha, "counts": {"backlog": len(backlog), "inbox": len(inbox), "active": len(active), "waiting": len(waiting), "archive": sum(e["lane"] == "Archive" for e in entries)}, "invalid_state": invalid, "live_active": live, "resume_candidates": resume, "expansion_candidates": expansion, "missing_plan_repair_candidates": missing_plan_repair, "plan_activation_candidates": plan_activation, "timebox_reassessment_candidates": timebox_reassessment, "terminalization_candidates": terminalization, "waiting_closeout_candidates": waiting_closeout, "dependency_blocked": dependency_blocked, "waiting_retry_candidates": waiting_retry, "promote_candidates": promote, "handoff_candidates": handoff, "follow_up_candidates": followups, "dispatch_required": dispatch_required, "no_work": not dispatch_required and not invalid}

def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--repo", type=Path, default=ROOT)
    parser.add_argument("--intents", type=Path)
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args()
    try:
        text, sha = canonical(args.repo, args.intents)
        plan = build_plan(text, sha, args.repo)
    except Exception as error:
        print(json.dumps({"error": str(error)}, ensure_ascii=False))
        return 2
    print(json.dumps(plan, ensure_ascii=False, indent=2 if args.json else None))
    return 0

if __name__ == "__main__":
    raise SystemExit(main())
