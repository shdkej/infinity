"""Safety boundaries for the dated Goal controller; never contact OpenClaw."""
from __future__ import annotations

import copy
import hashlib
import io
import sys
from contextlib import redirect_stdout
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
            "hasActiveRun": False, "activeRunIds": [], "goal": None, "isMain": True,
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
            session.update(goal={"id": goal_id, "status": "active", "objective": p["message"]},
                           hasActiveRun=True, activeRunIds=[run_id], status="running")
            receipt = {
                "operationId": operation, "action": "start", "status": "started",
                "sessionId": session["sessionId"], "goalId": goal_id,
                "goal": copy.deepcopy(session["goal"]), "runId": run_id,
            }
            self.operations[operation] = (p, receipt)
        elif method == "sessions.goal.update":
            if p["action"] == "resume":
                operation = p["operationId"]
                if operation in self.operations:
                    old, receipt = self.operations[operation]
                    if p != old:
                        raise AssertionError("same resume operation with changed payload")
                    return copy.deepcopy(receipt)
                if (p["sessionId"] != session["sessionId"] or
                        p["goalId"] != session["goal"]["id"] or
                        session["hasActiveRun"] or session["goal"]["status"] != "paused"):
                    raise RuntimeError("resume admission rejected")
                if len(p.get("note", "")) > 2000:
                    raise AssertionError("native resume note limit exceeded")
                run_id = f"resumed-run-{session['agentId']}"
                session["goal"]["status"] = "active"
                session["goal"]["lastStatusNote"] = p["note"]
                session.update(hasActiveRun=True, activeRunIds=[run_id], status="running")
                receipt = {"operationId": operation, "action": "resume", "status": "started",
                           "sessionId": session["sessionId"], "goalId": session["goal"]["id"],
                           "goal": copy.deepcopy(session["goal"]), "runId": run_id}
                self.operations[operation] = (p, receipt)
                if method in self.lose_once:
                    self.lose_once.remove(method)
                    raise TimeoutError("resume accepted, reply lost")
                return copy.deepcopy(receipt)
            if p["sessionId"] != session["sessionId"] or p["goalId"] != session["goal"]["id"]:
                raise RuntimeError("goal/session changed")
            self.assert_pause(p)
            if p["operationId"] in self.operations:
                old, receipt = self.operations[p["operationId"]]
                if p != old:
                    raise AssertionError("same pause operation with changed payload")
                return copy.deepcopy(receipt)
            session["goal"]["status"] = "paused"
            # Native pausedAt is server time, not the client's issuedAtMs.
            session["goal"]["pausedAt"] = p["issuedAtMs"] + 17
            session["goal"]["lastStatusNote"] = p["note"]
            receipt = {"operationId": p["operationId"], "action": "pause",
                       "status": "updated", "sessionId": session["sessionId"],
                       "goalId": session["goal"]["id"], "goal": copy.deepcopy(session["goal"])}
            self.operations[p["operationId"]] = (p, receipt)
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

    def write_plan(self, status="active", approval="approved_day_and_night"):
        (self.repo / "INTENTS.yaml").write_text(
            f"lanes:\n  active:\n  - id: {self.document['plan_id']}\n"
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

    def prepare_next_day_resume(self):
        self.start()
        self.run_control("stop", now=END)
        previous = next(self.state.glob("*.json"))
        self.document.update(plan_id="team-day-plan-20261201",
                             start_at=(START + timedelta(days=1)).isoformat(),
                             end_at=(END + timedelta(days=1)).isoformat())
        self.document["targets"][0].update(resume_goal_id="goal-marketing",
                                             resume_receipt_file=str(previous))
        self.state = self.repo / "next-day-state"
        self.write_plan()
        self.save()
        self.gateway.calls.clear()
        return previous

    def test_daytime_only_approval_does_not_authorize_night_start(self):
        self.write_plan(approval="approved_daytime")
        result = self.run_control()
        self.assertEqual(result["results"][0].get("reason"), "parent_not_approved_active")
        self.assertFalse(self.gateway.mutations())

    def test_explicit_next_day_resume_preserves_goal_and_owns_new_run_for_stop(self):
        previous = self.prepare_next_day_resume()
        old_bytes = previous.read_bytes()
        result = self.run_control(now=START + timedelta(days=1))
        self.assertEqual(result["results"][0]["status"], "resumed", result)
        request = self.gateway.mutations()[0]
        self.assertEqual(request[0], "sessions.goal.update")
        self.assertEqual(request[1]["action"], "resume")
        self.assertEqual(request[1]["goalId"], "goal-marketing")
        self.assertIn(str(self.repo / "marketing-goal.json"), request[1]["note"])
        receipt = json.loads(next(self.state.glob("*.json")).read_text())["start_receipt"]
        self.assertEqual(receipt["goalId"], "goal-marketing")
        self.assertEqual(receipt["runId"], "resumed-run-marketing")
        self.gateway.calls.clear()
        self.run_control("stop", now=END + timedelta(days=1))
        self.assertEqual([p["runId"] for _, p in self.gateway.mutations("chat.abort")],
                         ["resumed-run-marketing"])
        self.assertEqual(previous.read_bytes(), old_bytes)

    def test_resume_preview_is_read_only(self):
        self.prepare_next_day_resume()
        result = self.run_control(apply=False, now=START + timedelta(days=1))
        self.assertEqual(result["results"][0]["status"], "planned", result)
        self.assertFalse(self.gateway.mutations())
        self.assertFalse(self.state.exists())

    def test_resume_requires_both_explicit_fields_and_verified_controller_stop(self):
        previous = self.prepare_next_day_resume()
        original = json.loads(previous.read_text())
        target = copy.deepcopy(self.document["targets"][0])
        for scenario in ("no_goal_id", "no_receipt", "not_stopped", "wrong_session",
                         "wrong_goal", "missing_pause", "unrelated_objective", "operator_stop"):
            with self.subTest(scenario=scenario):
                record = copy.deepcopy(original)
                self.document["targets"][0] = copy.deepcopy(target)
                if scenario == "no_goal_id":
                    del self.document["targets"][0]["resume_goal_id"]
                elif scenario == "no_receipt":
                    del self.document["targets"][0]["resume_receipt_file"]
                elif scenario == "not_stopped":
                    record["stop_verified"]["stopped"] = False
                elif scenario == "wrong_session":
                    record["target"]["sessionId"] = "foreign-session"
                elif scenario == "wrong_goal":
                    record["start_receipt"]["goalId"] = "foreign-goal"
                elif scenario == "missing_pause":
                    del record["pause_receipt"]
                elif scenario == "unrelated_objective":
                    record["start_receipt"]["goal"]["objective"] = "Unrelated work"
                else:
                    self.gateway.sessions["agent:marketing:main"]["goal"]["pausedAt"] += 1
                previous.write_text(json.dumps(record))
                self.save()
                result = self.run_control(now=START + timedelta(days=1))
                self.assertNotEqual(result["results"][0]["status"], "resumed", result)
                self.assertFalse(self.gateway.mutations(), result)

    def test_resume_rejects_busy_foreign_nonpaused_and_exhausted_goals(self):
        self.prepare_next_day_resume()
        original = copy.deepcopy(self.gateway.sessions["agent:marketing:main"])
        for scenario in ("busy", "foreign", "active", "complete", "blocked", "budget_limited",
                         "usage_limited", "budget_reached"):
            with self.subTest(scenario=scenario):
                session = copy.deepcopy(original)
                if scenario == "busy":
                    session.update(hasActiveRun=True, activeRunIds=["other-run"])
                elif scenario == "foreign":
                    session["goal"]["id"] = "foreign-goal"
                elif scenario == "budget_reached":
                    session["goal"].update(tokenBudget=100, tokensUsed=100)
                else:
                    session["goal"]["status"] = scenario
                self.gateway.sessions["agent:marketing:main"] = session
                result = self.run_control(now=START + timedelta(days=1))
                self.assertFalse(self.gateway.mutations(), result)

    def test_resume_requires_same_purpose_and_current_input_contract(self):
        self.prepare_next_day_resume()
        path = self.repo / "marketing-goal.json"
        goal = json.loads(path.read_text())
        for field, value in (("objective", "Pursue an unrelated purpose"), ("success_criteria", [])):
            with self.subTest(field=field):
                changed = copy.deepcopy(goal)
                changed[field] = value
                path.write_text(json.dumps(changed))
                result = self.run_control(now=START + timedelta(days=1))
                self.assertFalse(self.gateway.mutations(), result)

    def test_resume_lost_reply_and_duplicate_replay_use_one_operation(self):
        self.prepare_next_day_resume()
        self.gateway.lose_once.add("sessions.goal.update")
        result = self.run_control(now=START + timedelta(days=1))
        self.assertEqual(result["results"][0]["status"], "resumed", result)
        self.run_control(now=START + timedelta(days=1, minutes=1))
        resumes = [p for _, p in self.gateway.mutations("sessions.goal.update")]
        self.assertEqual(len(resumes), 2)
        self.assertEqual(resumes[0], resumes[1])

    def test_resume_cannot_start_when_expired_or_only_daytime_approved(self):
        self.prepare_next_day_resume()
        self.run_control(now=END + timedelta(days=1))
        self.write_plan(approval="approved_daytime")
        result = self.run_control(now=START + timedelta(days=1))
        self.assertFalse(self.gateway.mutations(), result)

    def test_verified_previous_deadline_cannot_stop_a_later_resume_of_same_goal(self):
        old_document = copy.deepcopy(self.document)
        old_state = self.state
        self.prepare_next_day_resume()
        self.run_control(now=START + timedelta(days=1))
        self.document = old_document
        self.state = old_state
        self.save()
        self.gateway.calls.clear()
        result = self.run_control("stop", now=START + timedelta(days=1, minutes=1))
        self.assertFalse(self.gateway.mutations(), result)
        self.assertTrue(self.gateway.sessions["agent:marketing:main"]["hasActiveRun"])

    def test_resume_receipt_can_continue_same_goal_for_a_third_date(self):
        self.prepare_next_day_resume()
        self.run_control(now=START + timedelta(days=1))
        self.run_control("stop", now=END + timedelta(days=1))
        previous = next(self.state.glob("*.json"))
        self.document.update(plan_id="team-day-plan-20261202",
                             start_at=(START + timedelta(days=2)).isoformat(),
                             end_at=(END + timedelta(days=2)).isoformat())
        self.document["targets"][0]["resume_receipt_file"] = str(previous)
        self.state = self.repo / "third-day-state"
        self.write_plan()
        self.save()
        self.gateway.calls.clear()
        result = self.run_control(now=START + timedelta(days=2))
        self.assertEqual(result["results"][0]["status"], "resumed", result)
        self.assertEqual(result["results"][0]["goal_id"], "goal-marketing")

    def test_resume_recovers_two_lost_replies_with_same_payload_on_later_invocation(self):
        self.prepare_next_day_resume()
        gateway = self.gateway

        def lost_reply(method, params):
            result = gateway(method, params)
            if method == "sessions.goal.update":
                raise TimeoutError("accepted but response lost")
            return result

        self.gateway = lost_reply
        result = self.run_control(now=START + timedelta(days=1))
        self.assertEqual(result["results"][0]["status"], "unconfirmed", result)
        self.gateway = gateway
        result = self.run_control(now=START + timedelta(days=1, minutes=1))
        self.assertEqual(result["results"][0]["status"], "resumed", result)
        requests = [p for _, p in gateway.mutations("sessions.goal.update")]
        self.assertEqual(len(requests), 3)
        self.assertTrue(all(p == requests[0] for p in requests))

    def test_resume_unconfirmed_request_is_not_replayed_after_deadline(self):
        self.prepare_next_day_resume()
        gateway = self.gateway

        def unavailable(method, params):
            if method == "sessions.goal.update":
                raise TimeoutError("unavailable before admission")
            return gateway(method, params)

        self.gateway = unavailable
        self.run_control(now=START + timedelta(days=1))
        self.gateway = gateway
        result = self.run_control(now=END + timedelta(days=1))
        self.assertFalse(gateway.mutations(), result)

    def test_resume_retry_rechecks_operator_stop_before_every_submission(self):
        self.prepare_next_day_resume()
        gateway = self.gateway
        submissions = []

        def interrupted_before_admission(method, params):
            if method == "sessions.goal.update":
                submissions.append(copy.deepcopy(params))
                gateway.sessions["agent:marketing:main"]["goal"].update(
                    pausedAt=int((START + timedelta(days=1)).timestamp() * 1000),
                    lastStatusNote="User explicitly stopped this work.")
                raise TimeoutError("failed before native admission")
            return gateway(method, params)

        self.gateway = interrupted_before_admission
        result = self.run_control(now=START + timedelta(days=1))
        self.assertEqual(result["results"][0]["reason"], "resume_pause_changed", result)
        self.assertEqual(len(submissions), 1)
        self.gateway = gateway
        result = self.run_control(now=START + timedelta(days=1, minutes=1))
        self.assertEqual(result["results"][0]["reason"], "resume_pause_changed", result)
        self.assertFalse(gateway.mutations())

    def test_cached_resume_does_not_reactivate_changed_status_budget_or_objective(self):
        self.prepare_next_day_resume()
        gateway = self.gateway

        def unavailable(method, params):
            if method == "sessions.goal.update":
                raise TimeoutError("failed before admission")
            return gateway(method, params)

        self.gateway = unavailable
        self.run_control(now=START + timedelta(days=1))
        self.gateway = gateway
        original = copy.deepcopy(gateway.sessions["agent:marketing:main"])
        for scenario in ("complete", "blocked", "budget_limited", "usage_limited", "active", "budget", "objective"):
            with self.subTest(scenario=scenario):
                session = copy.deepcopy(original)
                if scenario == "budget":
                    session["goal"].update(tokenBudget=100, tokensUsed=100)
                elif scenario == "objective":
                    session["goal"]["objective"] = "Changed purpose"
                else:
                    session["goal"]["status"] = scenario
                gateway.sessions["agent:marketing:main"] = session
                result = self.run_control(now=START + timedelta(days=1, minutes=1))
                self.assertFalse(gateway.mutations(), result)

    def test_deadline_recovers_lost_resume_ownership_without_replaying_or_faking_receipt(self):
        self.prepare_next_day_resume()
        gateway = self.gateway

        def lost_reply(method, params):
            result = gateway(method, params)
            if method == "sessions.goal.update":
                raise TimeoutError("accepted but response lost")
            return result

        self.gateway = lost_reply
        self.run_control(now=START + timedelta(days=1))
        self.gateway = gateway
        gateway.calls.clear()
        result = self.run_control("stop", now=END + timedelta(days=1))
        self.assertEqual(result["results"][0]["status"], "stopped", result)
        state = json.loads(next(self.state.glob("*.json")).read_text())
        self.assertNotIn("start_receipt", state)
        observed = state["observed_resume_ownership"]
        self.assertEqual(observed["activeRunIds"], ["resumed-run-marketing"])
        self.assertEqual(observed["operationId"], state["start_payload"]["operationId"])
        self.assertEqual([p["action"] for _, p in gateway.mutations("sessions.goal.update")], ["pause"])
        self.assertFalse(gateway.sessions["agent:marketing:main"]["hasActiveRun"])

    def test_deadline_does_not_claim_another_actors_resume_after_lost_reply(self):
        self.prepare_next_day_resume()
        gateway = self.gateway

        def lost_reply(method, params):
            result = gateway(method, params)
            if method == "sessions.goal.update":
                raise TimeoutError("accepted but response lost")
            return result

        self.gateway = lost_reply
        self.run_control(now=START + timedelta(days=1))
        self.gateway = gateway
        gateway.sessions["agent:marketing:main"]["goal"]["lastStatusNote"] = "Another operator resumed this Goal."
        gateway.calls.clear()
        result = self.run_control("stop", now=END + timedelta(days=1))
        self.assertFalse(gateway.mutations(), result)
        state = json.loads(next(self.state.glob("*.json")).read_text())
        self.assertNotIn("observed_resume_ownership", state)

    def test_recovered_ownership_rechecks_actor_change_before_retrying_stop(self):
        self.prepare_next_day_resume()
        gateway = self.gateway

        def lost_resume_reply(method, params):
            result = gateway(method, params)
            if method == "sessions.goal.update":
                raise TimeoutError("resume accepted but reply lost")
            return result

        self.gateway = lost_resume_reply
        self.run_control(now=START + timedelta(days=1))

        def pause_unavailable(method, params):
            if method == "sessions.goal.update":
                raise TimeoutError("pause not admitted")
            return gateway(method, params)

        self.gateway = pause_unavailable
        self.run_control("stop", now=END + timedelta(days=1))
        state = json.loads(next(self.state.glob("*.json")).read_text())
        self.assertIn("observed_resume_ownership", state)
        self.gateway = gateway
        gateway.sessions["agent:marketing:main"]["goal"]["lastStatusNote"] = "Another operator took over."
        gateway.calls.clear()
        result = self.run_control("stop", now=END + timedelta(days=1, minutes=1))
        self.assertEqual(result["results"][0]["reason"], "resume_ownership_changed", result)
        self.assertFalse(gateway.mutations())

    def test_third_date_inherits_verified_stop_after_lost_resume_replies(self):
        self.prepare_next_day_resume()
        gateway = self.gateway

        def lost_reply(method, params):
            result = gateway(method, params)
            if method == "sessions.goal.update":
                raise TimeoutError("resume accepted but response lost")
            return result

        self.gateway = lost_reply
        self.run_control(now=START + timedelta(days=1))
        self.gateway = gateway
        self.run_control("stop", now=END + timedelta(days=1))
        previous = next(self.state.glob("*.json"))
        original = previous.read_bytes()
        record = json.loads(original)
        self.assertNotIn("start_receipt", record)
        self.assertTrue(record["stop_verified"]["stopped"])
        self.document.update(plan_id="team-day-plan-20261202",
                             start_at=(START + timedelta(days=2)).isoformat(),
                             end_at=(END + timedelta(days=2)).isoformat())
        self.document["targets"][0]["resume_receipt_file"] = str(previous)
        self.state = self.repo / "third-day-state"
        self.write_plan()
        self.save()
        gateway.calls.clear()
        # Observed ownership alone must not authorize a changed objective.
        record["observed_resume_ownership"]["objective_sha256"] = "unverified"
        previous.write_text(json.dumps(record))
        result = self.run_control(now=START + timedelta(days=2))
        self.assertEqual(result["results"][0]["reason"], "resume_ownership_unverified", result)
        self.assertFalse(gateway.mutations())
        previous.write_bytes(original)
        result = self.run_control(now=START + timedelta(days=2))
        self.assertEqual(result["results"][0]["status"], "resumed", result)
        self.assertEqual(result["results"][0]["goal_id"], "goal-marketing")
        self.run_control("stop", now=END + timedelta(days=2))
        self.assertFalse(gateway.sessions["agent:marketing:main"]["hasActiveRun"])
        self.assertEqual(previous.read_bytes(), original)


    def cli_start(self, *, apply=True):
        # Exercise CLI exit handling with the real controller and fake transport.
        run = control.run_control
        argv = ["team_day_control", "start", "--manifest", str(self.manifest)]
        if apply:
            argv.append("--apply")
        def invoke(path, action, **kwargs):
            return run(path, action, apply=kwargs["apply"], state_dir=self.state,
                       rpc=self.gateway, now=START, repo_root=self.repo)
        with patch.object(sys, "argv", argv), patch.object(control, "run_control", side_effect=invoke), redirect_stdout(io.StringIO()):
            return control.main()

    def test_applied_start_pending_or_blocked_is_a_failed_command(self):
        (self.repo / "marketing-goal.json").unlink()
        self.assertEqual(self.cli_start(), 1)
        self.assertEqual(self.cli_start(apply=False), 0)
        self.add_target("genie")
        self.document["enabled"] = False
        self.save()
        self.assertEqual(self.cli_start(), 1)
        self.assertFalse(self.gateway.mutations())

    def test_parent_metadata_status_does_not_change_daily_approval(self):
        path = self.repo / "INTENTS.yaml"
        path.write_text(path.read_text() + "    metadata:\n      status: ready\n      approval_status: pending\n")
        self.assertEqual(self.run_control()["results"][0]["status"], "started")

    def test_parent_requires_one_actual_status_and_daily_approval(self):
        path = self.repo / "INTENTS.yaml"
        original = path.read_text()
        variants = [original.replace("    status: active", "    status: waiting\n    metadata:\n      status: active"),
                    original.replace("      approval_status: approved_day_and_night", "      approval_status: approved_day_and_night\n      approval_status: rejected"),
                    original + "    daily_plan:\n      approval_status: approved_day_and_night\n"]
        for body in variants:
            with self.subTest(body=body):
                path.write_text(body)
                self.assertEqual(self.run_control()["results"][0]["reason"], "parent_not_approved_active")
        self.assertFalse(self.gateway.mutations())

    def set_weekly_focus(self):
        self.document["weekly_focus"] = "focus.json"
        self.document["weekly_focus_required"] = True
        self.document["approval_source"]["kind"] = "direct_codex_user_instruction"
        focus = {"id": "week", "status": "active", "enabled": True,
                 "latest_stop_state": {"scope": "week", "state": "not_stopped"},
                 "deadlines": {"all_new_execution_stop": END.isoformat()}}
        (self.repo / "focus.json").write_text(json.dumps(focus))
        self.save()
        return focus

    def test_weekly_stop_and_closed_state_prevent_new_work(self):
        focus = self.set_weekly_focus()
        variants = [{**focus, "enabled": False}, {**focus, "status": "closed"},
                    {**focus, "latest_stop_state": {"scope": "week", "state": "stopped_by_user"}},
                    {**focus, "deadlines": {"all_new_execution_stop": START.isoformat()}}]
        for value in variants:
            with self.subTest(value=value):
                (self.repo / "focus.json").write_text(json.dumps(value))
                self.assertEqual(self.run_control()["results"][0]["status"], "blocked")
        self.assertFalse(self.gateway.mutations())

    def test_weekly_manifest_requires_explicit_focus_connection(self):
        self.document["weekly_focus_required"] = True
        self.save()
        self.assertEqual(self.run_control()["results"][0].get("reason"), "weekly_focus_required")
        self.assertFalse(self.gateway.mutations())

    def test_weekly_stop_during_admission_prevents_submission(self):
        focus = self.set_weekly_focus()
        gateway = self.gateway
        def rpc(method, params):
            value = gateway(method, params)
            if method == "sessions.describe":
                focus["latest_stop_state"]["state"] = "stopped_by_user"
                (self.repo / "focus.json").write_text(json.dumps(focus))
            return value
        self.gateway = rpc
        self.assertEqual(self.run_control()["results"][0]["status"], "blocked")
        self.assertFalse(gateway.mutations())

    def review_goal(self):
        self.document["require_goal_review"] = True
        self.document["targets"][0]["goal_review"] = {
            "status": "ready", "reviewed_at": START.isoformat(),
            "goal_sha256": hashlib.sha256((self.repo / "marketing-goal.json").read_bytes()).hexdigest()}
        self.save()

    def test_goal_review_requires_ready_current_hash_and_past_timestamp(self):
        self.review_goal()
        valid = copy.deepcopy(self.document["targets"][0]["goal_review"])
        variants = [{}, {**valid, "status": "draft"}, {**valid, "goal_sha256": "0" * 64},
                    {**valid, "reviewed_at": END.isoformat()}, {**valid, "reviewed_at": "invalid"}]
        for review in variants:
            with self.subTest(review=review):
                self.document["targets"][0]["goal_review"] = review
                self.save()
                self.assertEqual(self.run_control()["results"][0]["status"], "blocked")
        self.assertFalse(self.gateway.mutations())
        self.document["targets"][0]["goal_review"] = valid
        self.save()
        self.assertEqual(self.run_control()["results"][0]["status"], "started")

    def test_reviewed_goal_changed_during_admission_does_not_start(self):
        self.review_goal()
        gateway = self.gateway
        def rpc(method, params):
            value = gateway(method, params)
            if method == "sessions.describe":
                with (self.repo / "marketing-goal.json").open("a") as stream:
                    stream.write(" ")
            return value
        self.gateway = rpc
        self.assertEqual(self.run_control()["results"][0]["status"], "blocked")
        self.assertFalse(gateway.mutations())

    def test_stop_ignores_stopped_week_and_unprepared_review(self):
        focus = self.set_weekly_focus()
        self.review_goal()
        self.start()
        focus["enabled"] = False
        (self.repo / "focus.json").write_text(json.dumps(focus))
        self.document["targets"][0]["goal_review"] = {"status": "draft"}
        self.save()
        self.assertEqual(self.run_control("stop", now=END)["results"][0]["status"], "stopped")
        self.assertFalse(self.gateway.sessions["agent:marketing:main"]["hasActiveRun"])

    def test_two_lost_pause_replies_recover_receipt_before_next_day_resume(self):
        self.start()
        gateway = self.gateway
        def lose_replies(method, params):
            result = gateway(method, params)
            if method == "sessions.goal.update" and params.get("action") == "pause":
                raise TimeoutError("pause accepted, reply lost")
            return result
        self.gateway = lose_replies
        self.assertEqual(self.run_control("stop", now=END)["results"][0]["status"], "unconfirmed")
        self.gateway = gateway
        self.assertEqual(self.run_control("stop", now=END + timedelta(seconds=5))["results"][0]["status"], "stopped")
        previous = next(self.state.glob("*.json"))
        self.document.update(plan_id="team-day-plan-20261201",
                             start_at=(START + timedelta(days=1)).isoformat(),
                             end_at=(END + timedelta(days=1)).isoformat())
        self.document["targets"][0].update(resume_goal_id="goal-marketing", resume_receipt_file=str(previous))
        self.state = self.repo / "next-day-state"
        self.write_plan()
        self.save()
        self.assertEqual(self.run_control(now=START + timedelta(days=1))["results"][0]["status"], "resumed")
        pauses = [p for _, p in gateway.mutations("sessions.goal.update") if p["action"] == "pause"]
        self.assertTrue(all(p == pauses[0] for p in pauses))


    def prepare_cli(self, *, apply=False):
        argv = ["team_day_control", "prepare", "--manifest", str(self.manifest), "--state-dir", str(self.state)]
        if apply:
            argv.append("--apply")
        output = io.StringIO()
        with patch.object(sys, "argv", argv), redirect_stdout(output), patch.object(control, "call_rpc", side_effect=AssertionError("prepare must not call native RPC")):
            try:
                code = control.main()
            except SystemExit as exc:
                code = exc.code
        return code, json.loads(output.getvalue()) if output.getvalue().strip() else {}

    def test_prepare_preview_generates_standard_steps_without_writes(self):
        self.document.update(start_at="2026-12-02T22:00:00+09:00", end_at="2026-12-03T08:00:00+09:00",
                             review_at="2026-12-03T08:10:00+09:00")
        self.save()
        before = self.manifest.read_bytes()
        code, result = self.prepare_cli()
        self.assertEqual(code, 0)
        self.assertEqual(self.manifest.read_bytes(), before)
        self.assertFalse(self.state.exists())
        expected = [
            ("morning_plan", "2026-12-02T09:00:00+09:00", "2026-12-02T10:00:00+09:00", "prepare"),
            ("market_research", "2026-12-02T09:00:00+09:00", "2026-12-02T13:00:00+09:00", "work"),
            ("experiment", "2026-12-02T13:00:00+09:00", "2026-12-02T16:00:00+09:00", "work"),
            ("night_plan", "2026-12-02T16:00:00+09:00", "2026-12-02T17:55:00+09:00", "prepare"),
            ("readiness", "2026-12-02T17:55:00+09:00", "2026-12-02T22:00:00+09:00", "prepare"),
            ("day_close", "2026-12-02T18:00:00+09:00", "2026-12-02T22:00:00+09:00", "review"),
            ("night_start", "2026-12-02T22:00:00+09:00", "2026-12-03T08:00:00+09:00", "work"),
            ("night_check", "2026-12-02T22:05:00+09:00", "2026-12-03T08:00:00+09:00", "review"),
            ("night_stop", "2026-12-03T08:00:00+09:00", "2026-12-03T09:00:00+09:00", "review"),
            ("morning_review", "2026-12-03T08:10:00+09:00", "2026-12-03T09:00:00+09:00", "review")]
        self.assertEqual([(s["id"], s["due_at"], s["until"], s["kind"]) for s in result["schedule_steps"]], expected)
        self.assertTrue(all(s["status"] == "pending" for s in result["schedule_steps"]))

    def test_prepare_preserves_only_matching_step_execution_and_never_approves(self):
        self.document.update(start_at="2026-12-02T22:00:00+09:00", end_at="2026-12-03T08:00:00+09:00",
                             review_at="2026-12-03T08:10:00+09:00", enabled=False)
        self.document["schedule_steps"] = [
            {"id": "market_research", "due_at": "2026-12-02T10:00:00+09:00", "status": "running",
             "receipt": {"run_id": "existing"}, "kind": "wrong", "until": "obsolete"},
            {"id": "experiment", "due_at": "2026-12-01T13:00:00+09:00", "status": "done", "receipt": "old"}]
        self.document["require_goal_review"] = True
        self.save()
        code, _ = self.prepare_cli(apply=True)
        self.assertEqual(code, 0)
        saved = json.loads(self.manifest.read_text())
        current = next(s for s in saved["schedule_steps"] if s["id"] == "market_research")
        self.assertEqual(current["status"], "running")
        self.assertEqual(current["receipt"], {"run_id": "existing"})
        self.assertEqual(current["kind"], "work")
        self.assertEqual(current["until"], "2026-12-02T13:00:00+09:00")
        experiment = next(s for s in saved["schedule_steps"] if s["id"] == "experiment")
        self.assertEqual(experiment["status"], "pending")
        self.assertNotIn("receipt", experiment)
        self.assertFalse(saved["enabled"])
        self.assertEqual(saved["approval_source"], self.document["approval_source"])
        self.assertNotIn("goal_review", saved["targets"][0])
        first = self.manifest.read_bytes()
        self.assertEqual(self.prepare_cli(apply=True)[0], 0)
        self.assertEqual(self.manifest.read_bytes(), first)

    def test_prepare_without_next_morning_review_stays_on_final_day(self):
        self.document.update(start_at="2026-12-06T22:00:00+09:00", end_at="2026-12-06T23:59:00+09:00", review_at=None)
        self.save()
        code, result = self.prepare_cli()
        self.assertEqual(code, 0)
        self.assertNotIn("morning_review", [s["id"] for s in result["schedule_steps"]])
        stop = next(s for s in result["schedule_steps"] if s["id"] == "night_stop")
        self.assertEqual(stop["until"], "2026-12-07T00:49:00+09:00")
        self.assertEqual(stop["kind"], "review")

    def test_prepare_opens_unstarted_research_at_nine_and_keeps_ten_checkpoint(self):
        self.document.update(start_at="2026-12-03T22:00:00+09:00", end_at="2026-12-04T08:00:00+09:00")
        self.document["schedule_steps"] = [{
            "id": "market_research", "due_at": "2026-12-03T10:00:00+09:00",
            "until": "2026-12-03T13:00:00+09:00", "kind": "work", "status": "pending",
            "job_id": "existing-ten-am-checkpoint", "custom": "preserve"}]
        self.save()
        control.prepare_manifest(self.manifest, True, state_dir=self.state)
        prepared = json.loads(self.manifest.read_text())
        step = next(s for s in prepared["schedule_steps"] if s["id"] == "market_research")
        self.assertEqual(step["due_at"], "2026-12-03T09:00:00+09:00")
        self.assertEqual(step["job_id"], "existing-ten-am-checkpoint")
        self.assertEqual(step["custom"], "preserve")
        self.assertEqual(prepared["approval_source"], self.document["approval_source"])
        observed = "2026-12-03T09:07:00+09:00"
        result = control.record_step(self.manifest, {
            "operation_id": "approved-morning-research", "expected_revision": hashlib.sha256(self.manifest.read_bytes()).hexdigest(),
            "step_id": "market_research", "event": "started", "run_id": "existing-main-run",
            "observed_at": observed, "evidence": "work/research.md#first-source", "next_action": "두 번째 출처 검수"},
            True, state_dir=self.state, now=datetime.fromisoformat(observed))
        self.assertEqual(result["work_status"], "running")
        self.assertFalse(self.gateway.calls)

    def test_prepare_preserves_research_execution_completion_and_acceptance_time(self):
        self.document.update(start_at="2026-12-02T22:00:00+09:00", end_at="2026-12-03T08:00:00+09:00")
        base = {"id": "market_research", "due_at": "2026-12-02T10:00:00+09:00",
                "until": "2026-12-02T13:00:00+09:00", "kind": "work", "job_id": "ten-am-checkpoint"}
        records = [{"status": "running", "run_id": "real-run", "evidence": "work/research.md"},
                   {"status": "completed", "outcome": "partial", "run_id": "real-run", "evidence": "work/check-act.md"},
                   {"status": "pending", "acceptance": {"handoff_id": "native-receipt", "observed_at": "2026-12-02T09:15:00+09:00"}},
                   {"status": "pending", "receipt": {"run_id": "legacy-receipt"}}]
        for record in records:
            with self.subTest(record=record):
                source = {**base, **record}
                self.document["schedule_steps"] = [source]
                self.save()
                control.prepare_manifest(self.manifest, True, state_dir=self.state)
                saved = json.loads(self.manifest.read_text())
                self.assertEqual(next(s for s in saved["schedule_steps"] if s["id"] == "market_research"), source)
        previous_day = {**base, "due_at": "2026-12-01T10:00:00+09:00", **records[1]}
        self.document["schedule_steps"] = [previous_day]
        fresh = next(s for s in control.schedule_steps(self.document) if s["id"] == "market_research")
        self.assertEqual(fresh["due_at"], "2026-12-02T09:00:00+09:00")
        self.assertEqual(fresh["status"], "pending")
        self.assertNotIn("run_id", fresh)

    def refresh_sessions(self, *, apply=True, now=START, rpc=None):
        return control.prepare_manifest(
            self.manifest, apply=apply, state_dir=self.state, refresh_sessions=True,
            rpc=rpc or self.gateway, repo_root=self.repo, now=now)

    def rollover(self):
        self.gateway.sessions["agent:marketing:main"]["sessionId"] = "new-marketing-session"

    def test_prepare_repairs_idle_main_rollover_then_start_uses_new_identity(self):
        self.rollover()
        self.assertEqual(self.run_control()["results"][0]["reason"], "session_changed")
        original = copy.deepcopy(self.document)
        result = self.refresh_sessions(now=START - timedelta(hours=1))
        self.assertEqual(result["session_bindings"][0]["status"], "refreshed")
        self.assertFalse(self.gateway.mutations())
        saved = json.loads(self.manifest.read_text())
        original["targets"][0]["session_id"] = "new-marketing-session"
        self.assertEqual({k: v for k, v in saved.items() if k != "schedule_steps"}, original)
        self.assertEqual(self.run_control()["results"][0]["status"], "started")
        self.assertEqual(self.gateway.mutations("chat.send")[0][1]["sessionId"], "new-marketing-session")

    def test_prepare_rollover_preview_writes_nothing_and_does_not_review_goal(self):
        self.rollover()
        self.document["require_goal_review"] = True
        self.save()
        (self.repo / "marketing-goal.json").unlink()
        before = self.manifest.read_bytes()
        result = self.refresh_sessions(apply=False)
        self.assertEqual(result["session_bindings"][0]["status"], "planned")
        self.assertEqual(self.manifest.read_bytes(), before)
        self.assertFalse(self.state.exists())
        self.assertFalse(self.gateway.mutations())
        self.refresh_sessions()
        self.assertNotIn("goal_review", json.loads(self.manifest.read_text())["targets"][0])
        self.assertEqual(self.run_control()["results"][0]["reason"], "goal_review_not_ready")

    def test_rollover_rejects_identity_busy_goal_and_unknown_session_states(self):
        self.rollover()
        session = copy.deepcopy(self.gateway.sessions["agent:marketing:main"])
        variants = [
            {"key": "agent:other:main"}, {"agentId": "other"}, {"agentId": None},
            {"isMain": False}, {"isMain": None}, {"spawnedBy": "other"}, {"subagentRole": "worker"},
            {"agentRuntime": {"id": "unsupported"}}, {"sessionId": ""},
            {"hasActiveRun": True}, {"activeRunIds": ["existing-run"]},
            {"status": "queued"}, {"status": "unknown"}, {"hasActiveRun": None},
            {"goal": {"id": "ongoing", "status": "paused"}}, {"goal": "invalid"}]
        for change in variants:
            with self.subTest(change=change):
                self.save()
                self.gateway.sessions["agent:marketing:main"] = {**session, **change}
                result = self.refresh_sessions()
                self.assertEqual(result["session_bindings"][0]["status"], "blocked")
                self.assertEqual(json.loads(self.manifest.read_text())["targets"][0]["session_id"], "session-marketing")
        self.assertFalse(self.gateway.mutations())

    def test_rollover_never_retargets_started_or_unconfirmed_receipts(self):
        self.start()
        key = hashlib.sha256(b"agent:marketing:main").hexdigest()[:16]
        receipt = self.state / (key + ".json")
        started = json.loads(receipt.read_text())
        self.rollover()
        self.gateway.sessions["agent:marketing:main"].update(
            status="done", hasActiveRun=False, activeRunIds=[], goal=None)
        for state in (started, {k: v for k, v in started.items() if k != "start_receipt"}, {}):
            with self.subTest(state_keys=list(state)):
                receipt.write_text(json.dumps(state))
                before = receipt.read_bytes()
                result = self.refresh_sessions()
                self.assertEqual(result["session_bindings"][0]["reason"], "session_binding_has_receipt")
                self.assertEqual(receipt.read_bytes(), before)
                self.assertEqual(json.loads(self.manifest.read_text())["targets"][0]["session_id"], "session-marketing")

    def test_rollover_preserves_pending_resume_target(self):
        self.rollover()
        self.document["targets"][0].update(resume_goal_id="previous", resume_receipt_file="previous.json")
        self.save()
        result = self.refresh_sessions()
        self.assertEqual(result["session_bindings"][0]["reason"], "session_binding_has_resume")
        self.assertEqual(json.loads(self.manifest.read_text())["targets"], self.document["targets"])
        self.assertFalse(self.gateway.mutations())

    def test_rollover_one_busy_target_does_not_block_other_idle_target(self):
        self.add_target("genie")
        self.rollover()
        self.gateway.sessions["agent:marketing:main"].update(status="running", hasActiveRun=True)
        self.gateway.sessions["agent:genie:main"]["sessionId"] = "new-genie-session"
        result = self.refresh_sessions()
        self.assertEqual([s["status"] for s in result["session_bindings"]], ["blocked", "refreshed"])
        self.assertEqual(result["command_status"], "partial")
        self.assertEqual([t["session_id"] for t in json.loads(self.manifest.read_text())["targets"]],
                         ["session-marketing", "new-genie-session"])

    def test_rollover_respects_approval_deadline_and_weekly_stop(self):
        self.rollover()
        before = self.manifest.read_bytes()
        for status, approval in [("waiting", "approved_day_and_night"), ("active", "pending")]:
            self.write_plan(status, approval)
            with self.assertRaisesRegex(control.ControlError, "parent_not_approved_active"):
                self.refresh_sessions()
            self.assertEqual(self.manifest.read_bytes(), before)
        self.write_plan()
        with self.assertRaisesRegex(control.ControlError, "outside_refresh_window"):
            self.refresh_sessions(now=END)
        focus = self.set_weekly_focus()
        focus["latest_stop_state"]["state"] = "stopped_by_user"
        (self.repo / "focus.json").write_text(json.dumps(focus))
        with self.assertRaisesRegex(control.ControlError, "weekly_focus_stopped_or_closed"):
            self.refresh_sessions()
        self.assertFalse(self.gateway.calls)

    def test_rollover_rechecks_manifest_and_approval_after_native_read(self):
        self.rollover()
        gateway = self.gateway
        for change in ("manifest", "approval"):
            with self.subTest(change=change):
                self.save()
                self.write_plan()
                def rpc(method, params):
                    result = gateway(method, params)
                    if change == "manifest":
                        updated = json.loads(self.manifest.read_text())
                        updated["user_note"] = "preserve concurrent edit"
                        self.manifest.write_text(json.dumps(updated))
                    else:
                        self.write_plan(approval="pending")
                    return result
                with self.assertRaises(control.ControlError):
                    self.refresh_sessions(rpc=rpc)
                saved = json.loads(self.manifest.read_text())
                self.assertEqual(saved["targets"][0]["session_id"], "session-marketing")
                if change == "manifest":
                    self.assertEqual(saved["user_note"], "preserve concurrent edit")

    def test_rollover_holds_target_lock_through_manifest_save(self):
        self.rollover()
        save = control.atomic_save
        key = hashlib.sha256(b"agent:marketing:main").hexdigest()[:16]
        observed = []
        def saving(path, value, **kwargs):
            if path == self.manifest:
                with self.assertRaisesRegex(control.ControlError, "target_busy"):
                    with control.target_lock(self.state, key, True):
                        pass
                observed.append(True)
            return save(path, value, **kwargs)
        with patch.object(control, "atomic_save", side_effect=saving):
            self.refresh_sessions()
        self.assertEqual(observed, [True])

    def test_same_incarnation_keeps_busy_owned_goal_unchanged(self):
        self.start()
        receipts = {p.name: p.read_bytes() for p in self.state.glob("*.json")}
        self.gateway.calls.clear()
        result = self.refresh_sessions()
        self.assertEqual(result["session_bindings"][0]["status"], "unchanged")
        self.assertEqual(receipts, {p.name: p.read_bytes() for p in self.state.glob("*.json")})
        self.assertFalse(self.gateway.mutations())

    def test_rollover_completed_goal_is_allowed_but_a_second_rollover_is_still_blocked_at_start(self):
        self.rollover()
        session = self.gateway.sessions["agent:marketing:main"]
        session["goal"] = {"id": "done-goal", "status": "complete"}
        self.assertEqual(self.refresh_sessions()["session_bindings"][0]["status"], "refreshed")
        session["sessionId"] = "third-marketing-session"
        self.assertEqual(self.run_control()["results"][0]["reason"], "session_changed")
        self.assertFalse(self.gateway.mutations())

    def test_rollover_ambiguous_or_foreign_targets_are_never_queried(self):
        original = copy.deepcopy(self.document)
        self.document["targets"].append(copy.deepcopy(self.document["targets"][0]))
        self.save()
        with self.assertRaisesRegex(control.ControlError, "invalid_targets"):
            self.refresh_sessions()
        self.document = original
        self.document["targets"][0]["session_key"] = "agent:marketing:subagent:other"
        self.save()
        self.assertEqual(self.refresh_sessions()["session_bindings"][0]["reason"], "existing_main_target_required")
        self.assertFalse(self.gateway.calls)

    def test_rollover_unavailable_native_state_is_unconfirmed_without_retargeting(self):
        self.rollover()
        self.gateway.fail_describe.add("agent:marketing:main")
        result = self.refresh_sessions()
        self.assertEqual(result["session_bindings"][0]["status"], "unconfirmed")
        self.assertEqual(result["command_status"], "partial")
        self.assertEqual(json.loads(self.manifest.read_text())["targets"], self.document["targets"])
        self.assertFalse(self.gateway.mutations())

    def test_rollover_cannot_pass_live_target_lock(self):
        self.rollover()
        key = hashlib.sha256(b"agent:marketing:main").hexdigest()[:16]
        with control.target_lock(self.state, key, True):
            result = self.refresh_sessions()
        self.assertEqual(result["session_bindings"][0]["reason"], "target_busy")
        self.assertFalse(self.gateway.calls)
        self.assertEqual(json.loads(self.manifest.read_text())["targets"], self.document["targets"])

    def test_rollover_weekly_stop_during_native_read_prevents_save(self):
        self.rollover()
        focus = self.set_weekly_focus()
        before = self.manifest.read_bytes()
        def rpc(method, params):
            result = self.gateway(method, params)
            focus["latest_stop_state"]["state"] = "stopped_by_user"
            (self.repo / "focus.json").write_text(json.dumps(focus))
            return result
        with self.assertRaisesRegex(control.ControlError, "weekly_focus_stopped_or_closed"):
            self.refresh_sessions(rpc=rpc)
        self.assertEqual(self.manifest.read_bytes(), before)

    def test_cli_partial_refresh_fails_and_refresh_cannot_be_added_to_start(self):
        self.rollover()
        self.gateway.sessions["agent:marketing:main"]["hasActiveRun"] = True
        prepare = control.prepare_manifest
        def preparing(path, **kwargs):
            return prepare(path, **kwargs, rpc=self.gateway, repo_root=self.repo, now=START)
        for action, reason in [("prepare", "session_busy"), ("start", "refresh_requires_prepare")]:
            argv = ["team_day_control", action, "--manifest", str(self.manifest),
                    "--state-dir", str(self.state), "--refresh-sessions", "--apply"]
            output = io.StringIO()
            with patch.object(sys, "argv", argv), redirect_stdout(output), patch.object(control, "prepare_manifest", side_effect=preparing):
                self.assertEqual(control.main(), 1)
            result = json.loads(output.getvalue())
            self.assertEqual(result["session_bindings"][0]["reason"] if action == "prepare" else result["reason"], reason)
        self.assertFalse(self.gateway.mutations())


    def test_changed_reviewed_goal_does_not_replay_an_old_start_payload(self):
        self.review_goal()
        gateway = self.gateway
        def unavailable(method, params):
            if method == "chat.send":
                raise TimeoutError("admission unavailable")
            return gateway(method, params)
        self.gateway = unavailable
        self.assertEqual(self.run_control()["results"][0]["status"], "unconfirmed")
        self.gateway = gateway
        path = self.repo / "marketing-goal.json"
        goal = json.loads(path.read_text())
        goal["objective"] = "Use the updated approved improvement."
        path.write_text(json.dumps(goal))
        self.review_goal()
        self.assertEqual(self.run_control()["results"][0]["status"], "blocked")
        self.assertFalse(gateway.mutations())


class StepRecordTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.path = self.root / "night-control.json"
        self.state = self.root / "private"
        self.now = datetime(2026, 12, 2, 3, tzinfo=timezone.utc)
        self.doc = {"plan_id": "team-day-plan-20261202", "enabled": True,
                    "approval_source": {"original": "preserve"}, "custom": ["keep"],
                    "start_at": "2026-12-02T22:00:00+09:00", "end_at": "2026-12-03T08:00:00+09:00",
                    "schedule_steps": [{"id": "market_research", "kind": "work", "status": "pending",
                                        "due_at": "2026-12-02T10:00:00+09:00", "until": "2026-12-02T13:00:00+09:00"}]}
        self.path.write_text(json.dumps(self.doc))
        (self.root / "plan.md").write_text("User-owned plan text.\n")

    def event(self, kind="started", operation="op-1", **changes):
        value = {"operation_id": operation, "expected_revision": hashlib.sha256(self.path.read_bytes()).hexdigest(),
                 "step_id": "market_research", "event": kind, "observed_at": self.now.isoformat(),
                 "evidence": "work/research.md#source-1", "next_action": "Check the next source."}
        if kind != "accepted":
            value["run_id"] = "run-current"
        else:
            value["handoff_id"] = "handoff-current"
        value.update(changes)
        return value

    def record(self, event, apply=True):
        return control.record_step(self.path, event, apply, state_dir=self.state, now=self.now)

    def test_inspect_and_preview_are_read_only(self):
        self.assertTrue(callable(getattr(control, "inspect_manifest", None)))
        before = self.path.read_bytes()
        view = control.inspect_manifest(self.path)
        self.assertEqual(view["revision"], hashlib.sha256(before).hexdigest())
        self.assertEqual(view["stages"][0]["status"], "pending")
        preview = self.record(self.event(), apply=False)
        self.assertEqual(preview["command_status"], "planned")
        self.assertEqual(self.path.read_bytes(), before)
        self.assertFalse(self.state.exists())

    def test_acceptance_does_not_claim_a_run_or_progress(self):
        self.assertTrue(callable(getattr(control, "record_step", None)))
        result = self.record(self.event("accepted"))
        step = json.loads(self.path.read_text())["schedule_steps"][0]
        self.assertEqual(step["status"], "pending")
        self.assertNotIn("run_id", step)
        self.assertNotIn("updated_at", step)
        self.assertEqual(step["acceptance"]["handoff_id"], "handoff-current")
        self.assertEqual(result["work_status"], "pending")
        self.assertEqual(json.loads(self.path.read_text())["custom"], ["keep"])

    def test_replay_is_noop_and_changed_operation_conflicts(self):
        self.assertTrue(callable(getattr(control, "record_step", None)))
        event = self.event()
        self.record(event)
        first = self.path.read_bytes()
        event["expected_revision"] = "0" * 64
        self.assertTrue(self.record(event)["replayed"])
        self.assertEqual(self.path.read_bytes(), first)
        with self.assertRaisesRegex(control.ControlError, "operation_conflict"):
            self.record({**event, "evidence": "different evidence"})

    def test_revision_conflict_can_retry_same_meaning_with_fresh_revision(self):
        self.assertTrue(callable(getattr(control, "record_step", None)))
        event = self.event()
        self.doc["custom"].append("new owner edit")
        self.path.write_text(json.dumps(self.doc))
        with self.assertRaisesRegex(control.ControlError, "revision_conflict"):
            self.record(event)
        event["expected_revision"] = hashlib.sha256(self.path.read_bytes()).hexdigest()
        self.assertEqual(self.record(event)["command_status"], "ok")
        self.assertEqual(json.loads(self.path.read_text())["custom"][-1], "new owner edit")

    def test_old_run_results_cannot_overwrite_new_run(self):
        self.assertTrue(callable(getattr(control, "record_step", None)))
        self.record(self.event())
        self.now += timedelta(minutes=1)
        self.record(self.event(operation="op-new", run_id="run-new"))
        for kind in ("progress", "completed"):
            event = self.event(kind, operation="late-" + kind, outcome="partial")
            if kind != "completed":
                event.pop("outcome")
            with self.assertRaisesRegex(control.ControlError, "run_mismatch"):
                self.record(event)
        self.assertEqual(json.loads(self.path.read_text())["schedule_steps"][0]["run_id"], "run-new")

    def test_late_result_can_close_partial_without_starting_expired_work(self):
        self.assertTrue(callable(getattr(control, "record_step", None)))
        self.record(self.event())
        self.now += timedelta(hours=2)
        with self.assertRaisesRegex(control.ControlError, "outside_step_window"):
            self.record(self.event(operation="expired-start", run_id="new-run"))
        result = self.record(self.event("completed", operation="close", outcome="partial"))
        self.assertEqual(result["command_status"], "ok")
        self.assertEqual(result["work_status"], "partial")
        self.assertEqual(json.loads(self.path.read_text())["schedule_steps"][0]["status"], "completed")

    def test_daytime_experiment_can_start_progress_and_finish_before_checkpoint(self):
        step = self.doc["schedule_steps"][0]
        step.update(id="experiment", due_at="2026-12-02T13:00:00+09:00", until="2026-12-02T16:00:00+09:00")
        self.path.write_text(json.dumps(self.doc))
        self.now = datetime.fromisoformat("2026-12-02T10:30:00+09:00")
        self.assertEqual(self.record(self.event(step_id="experiment"))["work_status"], "running")
        self.now += timedelta(minutes=5)
        with self.assertRaisesRegex(control.ControlError, "run_mismatch"):
            self.record(self.event("progress", operation="wrong-run", step_id="experiment", run_id="old-run"))
        self.assertEqual(self.record(self.event("progress", operation="progress", step_id="experiment"))["work_status"], "running")
        self.now += timedelta(minutes=5)
        result = self.record(self.event("completed", operation="done", step_id="experiment", outcome="completed"))
        self.assertEqual(result["work_status"], "completed")
        saved = json.loads(self.path.read_text())
        self.assertEqual(saved["schedule_steps"][0]["due_at"], step["due_at"])
        self.assertEqual(saved["schedule_steps"][0]["until"], step["until"])
        self.assertEqual(saved["approval_source"], self.doc["approval_source"])

    def test_legacy_research_accepts_nine_am_evidence_without_moving_checkpoint(self):
        self.now = datetime.fromisoformat("2026-12-02T09:30:00+09:00")
        self.assertEqual(self.record(self.event())["work_status"], "running")
        self.assertEqual(json.loads(self.path.read_text())["schedule_steps"][0]["due_at"], "2026-12-02T10:00:00+09:00")

    def test_early_daytime_records_do_not_open_prework_or_night_windows(self):
        cases = [("market_research", "work", 10, 13, "08:30"),
                 ("experiment", "work", 13, 16, "08:30"),
                 ("night_start", "work", 22, 23, "21:00"),
                 ("day_close", "review", 18, 22, "17:00")]
        for step_id, kind, due, until, at in cases:
            for event in ("started", "progress", "completed"):
                with self.subTest(step_id=step_id, event=event):
                    self.doc["schedule_steps"] = [{"id": step_id, "kind": kind, "status": "running", "run_id": "run-current",
                        "due_at": f"2026-12-02T{due:02}:00:00+09:00", "until": f"2026-12-02T{until:02}:00:00+09:00"}]
                    self.path.write_text(json.dumps(self.doc))
                    before = self.path.read_bytes()
                    self.now = datetime.fromisoformat(f"2026-12-02T{at}:00+09:00")
                    changes = {"step_id": step_id, **({"outcome": "partial"} if event == "completed" else {})}
                    with self.assertRaisesRegex(control.ControlError, "outside_step_window|event_before_step"):
                        self.record(self.event(event, **changes))
                    self.assertEqual(self.path.read_bytes(), before)

    def test_early_experiment_start_still_respects_current_time_and_deadline(self):
        self.doc["schedule_steps"][0].update(id="experiment", due_at="2026-12-02T13:00:00+09:00", until="2026-12-02T16:00:00+09:00")
        self.path.write_text(json.dumps(self.doc))
        self.now = datetime.fromisoformat("2026-12-02T10:30:00+09:00")
        with self.assertRaisesRegex(control.ControlError, "invalid_event_time"):
            self.record(self.event(step_id="experiment", observed_at="2026-12-02T10:31:00+09:00"))
        self.now = datetime.fromisoformat("2026-12-02T16:01:00+09:00")
        with self.assertRaisesRegex(control.ControlError, "outside_step_window"):
            self.record(self.event(step_id="experiment", observed_at="2026-12-02T10:30:00+09:00"))

    def test_bad_scope_time_evidence_and_missing_run_are_rejected(self):
        self.assertTrue(callable(getattr(control, "record_step", None)))
        variants = [{"plan_id": "another-plan"}, {"step_id": "unknown"}, {"run_id": ""},
                    {"observed_at": (self.now + timedelta(minutes=1)).isoformat()}, {"evidence": ""},
                    {"next_action": "x" * 501}, {"unexpected": "field"}, {"event": "in_progress"}]
        original = self.path.read_bytes()
        for change in variants:
            with self.subTest(change=change), self.assertRaises(control.ControlError):
                self.record(self.event(**change))
        self.assertEqual(self.path.read_bytes(), original)
        with self.assertRaises(control.ControlError):
            self.record(self.event("completed", outcome="success"))

    def test_view_failure_replay_repairs_only_managed_block(self):
        self.assertTrue(callable(getattr(control, "record_step", None)))
        event = self.event()
        real = control.sync_plan_view
        with patch.object(control, "sync_plan_view", side_effect=OSError("disk unavailable")):
            result = self.record(event)
        self.assertEqual(result["command_status"], "partial")
        applied = self.path.read_bytes()
        self.assertEqual(json.loads(applied)["schedule_steps"][0]["status"], "running")
        (self.root / "plan.md").write_text("User-owned plan text.\nNew user edit.\n")
        with patch.object(control, "sync_plan_view", wraps=real):
            self.assertEqual(self.record(event)["command_status"], "ok")
        text = (self.root / "plan.md").read_text()
        self.assertTrue(text.startswith("<!-- teamday:status:start -->"))
        self.assertIn("User-owned plan text.\nNew user edit.\n", text)
        self.assertEqual(text.count("<!-- teamday:status:start -->"), 1)
        self.assertEqual(self.path.read_bytes(), applied)

    def test_inspect_bounds_evidence_and_total_response(self):
        step = self.doc["schedule_steps"][0]
        self.doc["schedule_steps"] = [{**step, "id": "s" * 77 + f"{i:03}", "evidence": "가" * 2048,
             "next_action": "나" * 500, "run_id": "r" * 256,
             "acceptance": {"handoff_id": "h" * 256, "observed_at": self.now.isoformat(), "evidence": "private" * 500}}
             for i in range(32)]
        self.doc["next_action"] = "다" * 500
        self.path.write_text(json.dumps(self.doc))
        view = control.inspect_manifest(self.path)
        self.assertLessEqual(len(json.dumps(view, ensure_ascii=False).encode()), 8192)
        self.assertEqual(len(view["stages"]), 32)
        self.assertEqual(view["stages"][0]["evidence_chars"], 2048)
        self.assertEqual(view["stages"][0]["evidence_sha256"], hashlib.sha256(("가" * 2048).encode()).hexdigest())
        self.assertNotIn("private", json.dumps(view))

    def test_managed_view_is_first_and_preserves_legacy_body(self):
        (self.root / "plan.md").write_text("# Work plan\n\n## 현재 단계\nOlder body stays.\n\n## Unknown section\nKeep this.\n")
        self.record(self.event())
        text = (self.root / "plan.md").read_text()
        self.assertTrue(text.startswith("<!-- teamday:status:start -->"))
        self.assertIn("## 이전 기록 — 현재 단계\nOlder body stays.", text)
        self.assertIn("## Unknown section\nKeep this.", text)

    def test_malformed_timestamp_is_a_safe_validation_error(self):
        with self.assertRaises(Exception) as caught:
            self.record(self.event(observed_at="not-a-time"))
        self.assertIsInstance(caught.exception, control.ControlError)
        self.assertEqual(str(caught.exception), "invalid_event_time")

    def test_lost_manifest_write_reply_recovers_without_reapplying_event(self):
        event = self.event()
        save = control.atomic_save
        def interrupted(path, value, **kwargs):
            save(path, value, **kwargs)
            if path == self.path:
                raise OSError("manifest committed, response lost")
        with patch.object(control, "atomic_save", side_effect=interrupted), self.assertRaises(OSError):
            self.record(event)
        original = self.path.read_bytes()
        result = self.record(event)
        self.assertTrue(result["replayed"])
        self.assertEqual(result["command_status"], "ok")
        self.assertEqual(self.path.read_bytes(), original)

    def test_concurrent_commands_cannot_both_update_one_revision(self):
        from concurrent.futures import ThreadPoolExecutor
        from threading import Barrier
        barrier = Barrier(2)
        first, second = self.event(operation="first"), self.event(operation="second")
        def worker(event):
            barrier.wait()
            try:
                return self.record(event)["command_status"]
            except control.ControlError as exc:
                return str(exc)
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(worker, [first, second]))
        self.assertEqual(results.count("ok"), 1, results)
        self.assertTrue(any(r in {"target_busy", "revision_conflict"} for r in results), results)
        self.assertEqual(control.inspect_manifest(self.path)["work_status"], "running")

    def test_prepare_and_step_share_one_plan_lock(self):
        self.assertTrue(callable(getattr(control, "record_step", None)))
        with control.target_lock(self.state, "manifest", True):
            with self.assertRaisesRegex(control.ControlError, "target_busy"):
                self.record(self.event())
            with self.assertRaisesRegex(control.ControlError, "target_busy"):
                control.prepare_manifest(self.path, True, state_dir=self.state)


if __name__ == "__main__":
    unittest.main()
