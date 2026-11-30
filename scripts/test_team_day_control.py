"""Safety boundaries for the dated Goal controller; never contact OpenClaw."""
from __future__ import annotations

import copy
import json
import tempfile
import unittest
from unittest.mock import patch
from datetime import datetime, timedelta, timezone
from pathlib import Path

try:
    import team_day_control as control
except ModuleNotFoundError as exc:
    if exc.name != "team_day_control":
        raise
    control = None


START = datetime(2026, 11, 30, 13, tzinfo=timezone.utc)
END = datetime(2026, 11, 30, 23, tzinfo=timezone.utc)


class Gateway:
    """In-memory transport with real RPC boundary shapes and lost replies."""

    def __init__(self):
        self.sessions = {}
        self.calls = []
        self.operations = {}
        self.fail_describe = set()
        self.lose_once = set()

    def add(self, agent):
        self.sessions[f"agent:{agent}:main"] = {
            "key": f"agent:{agent}:main", "agentId": agent,
            "sessionId": f"session-{agent}", "status": "done",
            "hasActiveRun": False, "activeRunIds": [], "goal": None,
        }

    def __call__(self, method, params):
        p = copy.deepcopy(params)
        self.calls.append((method, p))
        key = p.get("sessionKey", p.get("key"))
        session = self.sessions[key]
        if method == "sessions.describe":
            if key in self.fail_describe:
                raise RuntimeError("gateway unavailable")
            return {"session": copy.deepcopy(session)}
        if method == "chat.send":
            operation = p["idempotencyKey"]
            if operation in self.operations:
                old, receipt = self.operations[operation]
                if p != old:
                    raise AssertionError("same operation ID with changed payload")
                return copy.deepcopy(receipt)
            if p["sessionId"] != session["sessionId"]:
                raise RuntimeError("session incarnation changed")
            if session["goal"] is not None and session["goal"]["status"] != "complete":
                raise RuntimeError("goal already exists")
            goal_id = f"goal-{session['agentId']}"
            run_id = f"run-{session['agentId']}"
            session.update(goal={"id": goal_id, "status": "active"},
                           hasActiveRun=True, activeRunIds=[run_id], status="running")
            receipt = {
                "operationId": operation, "action": "start", "status": "started",
                "sessionId": session["sessionId"], "goalId": goal_id,
                "goal": copy.deepcopy(session["goal"]), "runId": run_id,
            }
            self.operations[operation] = (p, receipt)
        elif method == "sessions.goal.update":
            if p["sessionId"] != session["sessionId"] or p["goalId"] != session["goal"]["id"]:
                raise RuntimeError("goal/session changed")
            self.assert_pause(p)
            session["goal"]["status"] = "paused"
            receipt = {"operationId": p["operationId"], "action": "pause",
                       "status": "updated", "sessionId": session["sessionId"],
                       "goalId": session["goal"]["id"], "goal": copy.deepcopy(session["goal"])}
        elif method == "chat.abort":
            if not p.get("runId"):
                raise AssertionError("sessionId requires an exact runId")
            if p["sessionId"] != session["sessionId"]:
                raise RuntimeError("session incarnation changed")
            if p["runId"] not in session["activeRunIds"]:
                raise RuntimeError("runId does not match live run")
            session["activeRunIds"].remove(p["runId"])
            session.update(hasActiveRun=bool(session["activeRunIds"]),
                           status="running" if session["activeRunIds"] else "killed")
            receipt = {"ok": True, "aborted": True, "runIds": [p["runId"]]}
        else:
            raise AssertionError(f"Unexpected RPC: {method}")
        if method in self.lose_once:
            self.lose_once.remove(method)
            raise TimeoutError("request accepted, reply lost")
        return copy.deepcopy(receipt)

    @staticmethod
    def assert_pause(params):
        if params["action"] != "pause":
            raise AssertionError("deadline must not complete or clear an unfinished Goal")

    def mutations(self, method=None):
        return [(m, p) for m, p in self.calls
                if m != "sessions.describe" and (method is None or m == method)]


class TeamDayControlTests(unittest.TestCase):
    def setUp(self):
        self.assertTrue(callable(getattr(control, "run_control", None)),
                        "dated Goal controller is not implemented")
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.repo = Path(self.temp.name)
        self.manifest = self.repo / "night.json"
        self.state = self.repo / "private-state"
        self.gateway = Gateway()
        self.document = {
            "plan_id": "team-day-plan-20261130", "enabled": True,
            "start_at": START.isoformat(), "end_at": END.isoformat(),
            "approval_source": {"message_id": "owner-approval", "revision": "r1"},
            "targets": [],
        }
        self.write_plan()
        self.add_target("marketing")

    def write_plan(self, status="active", approval="approved"):
        (self.repo / "INTENTS.yaml").write_text(
            f"lanes:\n  active:\n  - id: team-day-plan-20261130\n"
            f"    status: {status}\n    daily_plan:\n      approval_status: {approval}\n"
            "      revision: r1\n", encoding="utf-8")

    def add_target(self, agent):
        self.gateway.add(agent)
        (self.repo / f"{agent}-evidence.md").write_text("Existing daytime findings.")
        (self.repo / f"{agent}-goal.json").write_text(json.dumps({
            "objective": "Verify the approved improvement against existing evidence.",
            "success_criteria": ["Evidence and result agree."],
            "scope": ["Local analysis only; no publication or account changes."],
            "evidence": [f"{agent}-evidence.md"],
        }))
        self.document["targets"].append({
            "agent_id": agent, "session_key": f"agent:{agent}:main",
            "session_id": f"session-{agent}", "goal_file": f"{agent}-goal.json",
            "source_artifacts": [f"{agent}-evidence.md"],
        })
        self.save()

    def save(self):
        self.manifest.write_text(json.dumps(self.document))

    def run_control(self, action="start", *, apply=True, now=START):
        return control.run_control(self.manifest, action, apply=apply,
                                   state_dir=self.state, rpc=self.gateway,
                                   now=now, repo_root=self.repo)

    def start(self):
        result = self.run_control()
        self.assertEqual(len(self.gateway.mutations("chat.send")), 1, result)
        return result

    def test_morning_missing_goal_is_pending_and_dry_run_writes_nothing(self):
        (self.repo / "marketing-goal.json").unlink()
        result = self.run_control(apply=False, now=START - timedelta(hours=12))
        self.assertFalse(self.gateway.mutations(), result)
        self.assertFalse(self.state.exists(), "preview must not create private state/locks")
        self.assertNotIn("error", [r["status"] for r in result["results"]])

    def test_dry_run_ready_goal_does_not_write_or_start(self):
        self.run_control(apply=False)
        self.assertFalse(self.gateway.mutations())
        self.assertFalse(self.state.exists())

    def test_disabled_cancelled_unapproved_and_expired_never_start(self):
        for scenario in ("disabled", "cancelled", "unapproved", "expired", "early"):
            with self.subTest(scenario=scenario):
                self.document["enabled"] = scenario != "disabled"
                self.write_plan("cancelled" if scenario == "cancelled" else "active",
                                "pending" if scenario == "unapproved" else "approved")
                self.save()
                now = END if scenario == "expired" else START - timedelta(seconds=1) if scenario == "early" else START
                self.run_control(now=now)
                self.assertFalse(self.gateway.mutations())

    def test_missing_afternoon_goal_does_not_block_an_independent_ready_target(self):
        self.add_target("genie")
        (self.repo / "marketing-goal.json").unlink()
        self.run_control()
        sends = self.gateway.mutations("chat.send")
        self.assertEqual([p["agentId"] for _, p in sends], ["genie"])

    def test_start_preserves_session_and_duplicate_invocation_does_not_restart(self):
        self.start()
        self.run_control(now=START + timedelta(minutes=1))
        sends = self.gateway.mutations("chat.send")
        self.assertEqual(len(sends), 1)
        self.assertEqual(sends[0][1]["sessionId"], "session-marketing")
        self.assertEqual(sends[0][1]["intent"]["kind"], "session-goal-start")

    def test_start_receipts_are_private(self):
        self.start()
        receipts = list(self.state.glob("*.json"))
        self.assertTrue(receipts)
        self.assertTrue(all(path.stat().st_mode & 0o077 == 0 for path in receipts))

    def test_slow_admission_cannot_start_goal_after_deadline(self):
        class Clock(datetime):
            current = END - timedelta(seconds=1)

            @classmethod
            def now(cls, tz=None):
                return cls.current

        def delayed_gateway(method, params):
            result = self.gateway(method, params)
            if method == "sessions.describe":
                Clock.current = END + timedelta(seconds=1)
            return result

        with patch.object(control, "datetime", Clock):
            control.run_control(self.manifest, "start", apply=True,
                                state_dir=self.state, rpc=delayed_gateway,
                                repo_root=self.repo)
        self.assertFalse(self.gateway.mutations("chat.send"))

    def test_cancellation_during_admission_prevents_start(self):
        def cancelling_gateway(method, params):
            result = self.gateway(method, params)
            if method == "sessions.describe":
                self.document["enabled"] = False
                self.save()
            return result

        control.run_control(self.manifest, "start", apply=True,
                            state_dir=self.state, rpc=cancelling_gateway,
                            now=START, repo_root=self.repo)
        self.assertFalse(self.gateway.mutations("chat.send"))

    def test_corrupt_start_ownership_record_is_preserved_and_does_not_abort(self):
        self.start()
        receipts = list(self.state.glob("*.json"))
        self.assertTrue(receipts)
        for path in receipts:
            path.write_text("incomplete receipt")
        self.gateway.calls.clear()
        self.run_control("stop", now=END)
        self.assertFalse(self.gateway.mutations())
        self.assertTrue(all(path.read_text() == "incomplete receipt" for path in receipts))

    def test_lost_start_response_reuses_original_payload_or_reconciles_without_new_start(self):
        self.gateway.lose_once.add("chat.send")
        self.run_control()
        self.run_control(now=START + timedelta(minutes=1))
        sends = [p for _, p in self.gateway.mutations("chat.send")]
        self.assertTrue(sends)
        self.assertTrue(all(p == sends[0] for p in sends))
        self.assertEqual(len(self.gateway.operations), 1)
        self.run_control("stop", now=END)
        self.assertFalse(self.gateway.sessions["agent:marketing:main"]["hasActiveRun"])

    def test_existing_foreign_goal_is_not_replaced_or_adopted(self):
        self.gateway.sessions["agent:marketing:main"]["goal"] = {"id": "unrelated", "status": "paused"}
        self.run_control()
        self.run_control("stop", now=END)
        self.assertFalse(self.gateway.mutations())

    def test_start_explicitly_disables_unsolicited_channel_delivery(self):
        self.start()
        payload = self.gateway.mutations("chat.send")[0][1]
        self.assertIs(payload.get("deliver"), False)

    def test_completed_previous_goal_does_not_block_next_day_goal(self):
        self.gateway.sessions["agent:marketing:main"]["goal"] = {
            "id": "completed-previous-day", "status": "complete"}
        self.start()
        self.assertNotEqual(self.gateway.sessions["agent:marketing:main"]["goal"]["id"],
                            "completed-previous-day")

    def test_busy_session_does_not_start_goal(self):
        self.gateway.sessions["agent:marketing:main"].update(hasActiveRun=True, activeRunIds=["other-run"])
        self.run_control()
        self.assertFalse(self.gateway.mutations())

    def test_goal_without_verifiable_success_criteria_does_not_start(self):
        goal_path = self.repo / "marketing-goal.json"
        goal = json.loads(goal_path.read_text())
        goal["success_criteria"] = []
        goal_path.write_text(json.dumps(goal))
        self.run_control()
        self.assertFalse(self.gateway.mutations())

    def test_missing_source_evidence_does_not_start(self):
        (self.repo / "marketing-evidence.md").unlink()
        self.run_control()
        self.assertFalse(self.gateway.mutations())

    def test_deadline_pauses_before_aborting_and_verifies_stopped(self):
        self.start()
        self.gateway.calls.clear()
        self.run_control("stop", now=END)
        self.assertEqual([m for m, _ in self.gateway.mutations()], ["sessions.goal.update", "chat.abort"])
        self.assertEqual(self.gateway.calls[-1][0], "sessions.describe")
        self.assertEqual(self.gateway.sessions["agent:marketing:main"]["goal"]["status"], "paused")
        self.assertFalse(self.gateway.sessions["agent:marketing:main"]["hasActiveRun"])

    def test_stop_before_deadline_does_not_interrupt_work(self):
        self.start()
        self.gateway.calls.clear()
        self.run_control("stop", now=END - timedelta(seconds=1))
        self.assertFalse(self.gateway.mutations())

    def test_reset_session_and_replacement_goal_are_never_stopped(self):
        self.start()
        original = copy.deepcopy(self.gateway.sessions["agent:marketing:main"])
        for change in ("session", "goal"):
            with self.subTest(change=change):
                current = copy.deepcopy(original)
                if change == "session":
                    current["sessionId"] = "new-session"
                else:
                    current["goal"]["id"] = "new-goal"
                self.gateway.sessions["agent:marketing:main"] = current
                self.gateway.calls.clear()
                self.run_control("stop", now=END)
                self.assertFalse(self.gateway.mutations())

    def test_paused_goal_with_live_run_still_aborts(self):
        self.start()
        self.gateway.sessions["agent:marketing:main"]["goal"]["status"] = "paused"
        self.gateway.calls.clear()
        self.run_control("stop", now=END)
        self.assertEqual([m for m, _ in self.gateway.mutations()], ["chat.abort"])
        self.assertFalse(self.gateway.sessions["agent:marketing:main"]["hasActiveRun"])

    def test_stop_pins_each_observed_run_and_session_incarnation(self):
        self.start()
        self.gateway.sessions["agent:marketing:main"]["activeRunIds"] = ["run-marketing", "run-secondary"]
        self.gateway.calls.clear()
        self.run_control("stop", now=END)
        aborts = [p for _, p in self.gateway.mutations("chat.abort")]
        self.assertEqual({p["runId"] for p in aborts}, {"run-marketing", "run-secondary"})
        self.assertTrue(all(p["sessionId"] == "session-marketing" for p in aborts))
        self.assertFalse(self.gateway.sessions["agent:marketing:main"]["activeRunIds"])

    def test_completed_goal_is_not_relabelled_or_interrupted(self):
        self.start()
        self.gateway.sessions["agent:marketing:main"].update(
            goal={"id": "goal-marketing", "status": "complete"}, hasActiveRun=False, activeRunIds=[])
        self.gateway.calls.clear()
        self.run_control("stop", now=END)
        self.assertFalse(self.gateway.mutations())

    def test_one_target_failure_does_not_prevent_other_target_start(self):
        self.add_target("genie")
        self.gateway.fail_describe.add("agent:marketing:main")
        self.run_control()
        self.assertEqual([p["agentId"] for _, p in self.gateway.mutations("chat.send")], ["genie"])

    def test_one_target_failure_does_not_prevent_other_target_deadline_stop(self):
        self.add_target("genie")
        self.run_control()
        self.gateway.fail_describe.add("agent:marketing:main")
        self.gateway.calls.clear()
        self.run_control("stop", now=END)
        self.assertFalse(self.gateway.sessions["agent:genie:main"]["hasActiveRun"])
        self.assertEqual([p["agentId"] for _, p in self.gateway.mutations("chat.abort")], ["genie"])

    def test_lost_pause_reply_does_not_leave_live_run_at_next_stop_attempt(self):
        self.start()
        self.gateway.calls.clear()
        self.gateway.lose_once.add("sessions.goal.update")
        self.run_control("stop", now=END)
        self.run_control("stop", now=END + timedelta(seconds=5))
        pauses = [p for _, p in self.gateway.mutations("sessions.goal.update")]
        self.assertTrue(pauses)
        self.assertTrue(all(p == pauses[0] for p in pauses))
        self.assertFalse(self.gateway.sessions["agent:marketing:main"]["hasActiveRun"])

    def test_stop_runs_even_if_new_starts_have_been_disabled(self):
        self.start()
        self.document["enabled"] = False
        self.save()
        self.gateway.calls.clear()
        self.run_control("stop", now=END)
        self.assertFalse(self.gateway.sessions["agent:marketing:main"]["hasActiveRun"])


if __name__ == "__main__":
    unittest.main()
