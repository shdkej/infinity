#!/usr/bin/env python3
import importlib.util
import json
import tempfile
import unittest
from pathlib import Path

spec = importlib.util.spec_from_file_location("prepare", Path(__file__).with_name("prepare_dispatch_cycle.py"))
prepare = importlib.util.module_from_spec(spec)
assert spec and spec.loader
spec.loader.exec_module(prepare)

def block(intent_id, status, extra=""):
    return f"### [{intent_id}] task\n- status: {status}\n- target_agent: genie\n{extra}"

def deadline_fields(deadline):
    return "".join([
        f"- deadline: {deadline}\n", "- deadline_local: fixture UTC\n",
        "- task_plan: artifacts/work-1/task-plan.json\n",
        "- task_plan_doc: artifacts/work-1/task-plan.md\n",
        "- task_plan_template: ARTIFACT_RULES.md#대형-작업-태스크-계획\n",
        "- trace: data/traces/work-1.json\n", "- notification_channel: slack\n",
        "- notification_target: channel:C0\n", "- notification_reply_to: 1.2\n",
    ])

class PlanTests(unittest.TestCase):
    def test_metadata_is_not_an_intent_count(self):
        text = "## Inbox\n" + block("work-1", "inbox") + "\n## Active\n" + block("work-2", "active", "- goal: x\n" * 23) + "\n## Waiting\n\n## Archive\n"
        plan = prepare.build_plan(text, "fixture", Path(tempfile.mkdtemp()))
        self.assertEqual(plan["counts"]["active"], 1)
        self.assertEqual(len(plan["promote_candidates"]), 1)

    def test_slots_are_capped_at_three(self):
        text = "## Inbox\n" + "\n".join(block(f"work-{n}", "inbox") for n in range(4)) + "\n## Active\n" + "\n".join(block(f"active-{n}", "active") for n in range(2)) + "\n## Waiting\n\n## Archive\n"
        plan = prepare.build_plan(text, "fixture", Path(tempfile.mkdtemp()))
        self.assertEqual(len(plan["promote_candidates"]), 1)

    def test_lane_status_mismatch_is_not_dispatched(self):
        text = "## Inbox\n" + block("work-1", "inbox") + "\n## Active\n" + block("bad-1", "archived") + "\n## Waiting\n\n## Archive\n"
        plan = prepare.build_plan(text, "fixture", Path(tempfile.mkdtemp()))
        self.assertEqual(plan["invalid_state"][0]["intent_id"], "bad-1")
        self.assertNotIn("bad-1", [item["intent_id"] for item in plan["handoff_candidates"]])
        self.assertTrue(plan["dispatch_required"])

    def test_deadline_active_card_requires_observability_fields(self):
        text = "## Inbox\n\n## Active\n" + block("work-1", "active", "- deadline: 2026-09-05T06:00:00Z\n") + "\n## Waiting\n\n## Archive\n"
        plan = prepare.build_plan(text, "fixture", Path(tempfile.mkdtemp()))
        invalid = [item for item in plan["invalid_state"] if item["intent_id"] == "work-1"]
        self.assertEqual(invalid[0]["reason"], "missing_card_contract")
        self.assertIn("task_plan", invalid[0]["missing_fields"])

    def test_exploratory_research_skips_deadline_plan_contract_and_dispatches(self):
        text = "## Inbox\n\n## Active\n" + block(
            "research-1", "active",
            "- deadline: 2099-09-05T06:00:00Z\n- research_mode: exploratory_research\n",
        ) + "\n## Waiting\n\n## Archive\n"
        plan = prepare.build_plan(text, "fixture", Path(tempfile.mkdtemp()))
        self.assertFalse(plan["invalid_state"])
        self.assertEqual(plan["handoff_candidates"][0]["intent_id"], "research-1")

    def test_no_deadline_exploratory_intent_remains_resumable_without_replenishment(self):
        text = "## Inbox\n\n## Active\n" + block(
            "research-1", "active", "- research_mode: exploratory_research\n"
        ) + "\n## Waiting\n\n## Archive\n"
        plan = prepare.build_plan(text, "fixture", Path(tempfile.mkdtemp()))
        self.assertFalse(plan["expansion_candidates"])
        self.assertFalse(plan["terminalization_candidates"])
        self.assertEqual([item["intent_id"] for item in plan["resume_candidates"]], ["research-1"])
        self.assertEqual([item["intent_id"] for item in plan["handoff_candidates"]], ["research-1"])

    def test_no_deadline_missing_plan_routes_to_closeout_not_leaf_repair(self):
        text = "## Inbox\n\n## Active\n" + block("work-1", "active") + "\n## Waiting\n\n## Archive\n"
        plan = prepare.build_plan(text, "fixture", Path(tempfile.mkdtemp()))
        self.assertFalse(plan["missing_plan_repair_candidates"])
        self.assertEqual(plan["terminalization_candidates"][0]["task_state"]["state"], "no_deadline_missing_plan")
        self.assertEqual(plan["handoff_candidates"][0]["intent_id"], "work-1")

    def test_dispatcher_excluded_active_parent_is_not_handed_off(self):
        text = "## Inbox\n\n## Active\n" + block("team-day", "active", "- dispatcher_excluded: true\n") + "\n## Waiting\n\n## Archive\n"
        plan = prepare.build_plan(text, "fixture", Path(tempfile.mkdtemp()))
        self.assertEqual(plan["counts"]["active"], 1)
        self.assertFalse(plan["handoff_candidates"])
        self.assertFalse(plan["terminalization_candidates"])
        self.assertFalse(plan["dispatch_required"])

    def test_excluded_parent_deadline_diagnostics_do_not_wake_dispatcher(self):
        text = "## Inbox\n\n## Active\n" + block("team-day", "active",
            "- dispatcher_excluded: true\n- deadline: 2020-01-01T00:00:00Z\n") + "\n## Waiting\n\n## Archive\n"
        plan = prepare.build_plan(text, "fixture", Path(tempfile.mkdtemp()))
        self.assertEqual(plan["counts"]["active"], 1)
        self.assertFalse(plan["invalid_state"])
        self.assertFalse(plan["handoff_candidates"])
        self.assertFalse(plan["terminalization_candidates"])
        self.assertFalse(plan["dispatch_required"])

    def test_excluded_flag_does_not_mask_invalid_inbox_status(self):
        text = "## Inbox\n" + block("invalid", "archived",
            "- dispatcher_excluded: true\n") + "\n## Active\n\n## Waiting\n\n## Archive\n"
        plan = prepare.build_plan(text, "fixture", Path(tempfile.mkdtemp()))
        self.assertTrue(plan["invalid_state"])
        self.assertFalse(plan["handoff_candidates"])

    def test_deadline_active_card_with_observability_fields_is_valid(self):
        extra = "".join([
            "- deadline: 2026-09-05T06:00:00Z\n", "- deadline_local: 2026-09-05 08:00 Europe/Rome (CEST)\n",
            "- task_plan: artifacts/work-1/work/task-plan.json\n", "- task_plan_doc: artifacts/work-1/work/task-plan.md\n", "- task_plan_template: ARTIFACT_RULES.md#대형-작업-태스크-계획\n", "- trace: data/traces/work-1.json\n",
            "- notification_channel: slack\n", "- notification_target: channel:C0\n", "- notification_reply_to: 1.2\n",
        ])
        text = "## Inbox\n\n## Active\n" + block("work-1", "active", extra) + "\n## Waiting\n\n## Archive\n"
        repo = Path(tempfile.mkdtemp())
        (repo / "artifacts" / "work-1" / "work").mkdir(parents=True)
        (repo / "artifacts" / "work-1" / "work" / "task-plan.json").write_text(json.dumps({"tasks": [{"id": "T1", "status": "active"}]}))
        plan = prepare.build_plan(text, "fixture", repo)
        self.assertFalse(plan["invalid_state"])

    def test_pending_task_is_explicitly_activated_before_handoff(self):
        repo = Path(tempfile.mkdtemp())
        (repo / "artifacts" / "work-1").mkdir(parents=True)
        (repo / "artifacts" / "work-1" / "task-plan.json").write_text(json.dumps({"tasks": [{"id": "T1", "title": "검증", "status": "pending"}]}))
        text = "## Inbox\n\n## Active\n" + block("work-1", "active", "- task_plan: artifacts/work-1/task-plan.json\n- task_plan_doc: artifacts/work-1/task-plan.md\n") + "\n## Waiting\n\n## Archive\n"
        plan = prepare.build_plan(text, "fixture", repo)
        self.assertEqual(plan["plan_activation_candidates"][0]["task_state"]["task_id"], "T1")
        self.assertEqual(plan["handoff_candidates"][0]["intent_id"], "work-1")

    def test_dependencies_gate_pending_task_activation(self):
        repo = Path(tempfile.mkdtemp())
        (repo / "artifacts" / "work-1").mkdir(parents=True)
        tasks = {"tasks": [
            {"id": "T1", "title": "선행", "status": "pending"},
            {"id": "T2", "title": "후행", "status": "pending", "depends_on": ["T1"]},
        ]}
        (repo / "artifacts" / "work-1" / "task-plan.json").write_text(json.dumps(tasks))
        text = "## Inbox\n\n## Active\n" + block("work-1", "active", "- task_plan: artifacts/work-1/task-plan.json\n") + "\n## Waiting\n\n## Archive\n"
        plan = prepare.build_plan(text, "fixture", repo)
        self.assertEqual(plan["plan_activation_candidates"][0]["task_state"]["task_id"], "T1")

    def test_timebox_expiry_requires_reassessment(self):
        repo = Path(tempfile.mkdtemp())
        (repo / "artifacts" / "work-1").mkdir(parents=True)
        tasks = {"tasks": [{
            "id": "T1", "title": "시간 제한 작업", "status": "active",
            "started_at": "2020-01-01T00:00:00Z", "max_minutes": 10,
        }]}
        (repo / "artifacts" / "work-1" / "task-plan.json").write_text(json.dumps(tasks))
        text = "## Inbox\n\n## Active\n" + block("work-1", "active", "- task_plan: artifacts/work-1/task-plan.json\n") + "\n## Waiting\n\n## Archive\n"
        plan = prepare.build_plan(text, "fixture", repo)
        self.assertEqual(plan["timebox_reassessment_candidates"][0]["task_state"]["task_id"], "T1")
        self.assertFalse(plan["timebox_reassessment_candidates"][0]["timebox_reassessment"]["allow_split"])

    def test_explicit_future_deadline_allows_timebox_split_reassessment(self):
        repo = Path(tempfile.mkdtemp())
        (repo / "artifacts" / "work-1").mkdir(parents=True)
        tasks = {"tasks": [{
            "id": "T1", "title": "시간 제한 작업", "status": "active",
            "started_at": "2020-01-01T00:00:00Z", "max_minutes": 10,
        }]}
        (repo / "artifacts" / "work-1" / "task-plan.json").write_text(json.dumps(tasks))
        text = "## Inbox\n\n## Active\n" + block("work-1", "active", deadline_fields("2099-01-01T00:00:00Z")) + "\n## Waiting\n\n## Archive\n"
        plan = prepare.build_plan(text, "fixture", repo)
        self.assertTrue(plan["timebox_reassessment_candidates"][0]["timebox_reassessment"]["allow_split"])

    def test_completed_plan_is_terminalization_candidate(self):
        repo = Path(tempfile.mkdtemp())
        (repo / "artifacts" / "work-1").mkdir(parents=True)
        (repo / "artifacts" / "work-1" / "task-plan.json").write_text(json.dumps({"tasks": [{"id": "T1", "title": "마감", "status": "done"}]}))
        text = "## Inbox\n\n## Active\n" + block("work-1", "active", "- task_plan: artifacts/work-1/task-plan.json\n") + "\n## Waiting\n\n## Archive\n"
        plan = prepare.build_plan(text, "fixture", repo)
        self.assertFalse(plan["invalid_state"])
        self.assertEqual(plan["terminalization_candidates"][0]["intent_id"], "work-1")
        self.assertEqual(plan["handoff_candidates"][0]["intent_id"], "work-1")

    def waiting_plan(self, waiting_on: str):
        repo = Path(tempfile.mkdtemp())
        (repo / "artifacts" / "work-1").mkdir(parents=True)
        (repo / "artifacts" / "work-1" / "task-plan.json").write_text(json.dumps({"tasks": [{"id": "T1", "title": "마감", "status": "done"}]}))
        extra = "- task_plan: artifacts/work-1/task-plan.json\n"
        if waiting_on:
            extra += f"- waiting_on: {waiting_on}\n"
        text = "## Inbox\n\n## Active\n\n## Waiting\n" + block("work-1", "waiting", extra) + "\n## Archive\n"
        return prepare.build_plan(text, "fixture", repo)

    def test_internal_completed_waiting_plan_is_closeout_candidate(self):
        plan = self.waiting_plan("internal")
        self.assertEqual(plan["waiting_closeout_candidates"][0]["intent_id"], "work-1")
        self.assertEqual(plan["handoff_candidates"][0]["intent_id"], "work-1")

    def test_user_or_external_completed_waiting_plan_is_not_auto_closed(self):
        for waiting_on in ("user", "external"):
            plan = self.waiting_plan(waiting_on)
            self.assertFalse(plan["waiting_closeout_candidates"])
            self.assertFalse(plan["handoff_candidates"])

    def test_missing_waiting_owner_is_not_auto_closed(self):
        plan = self.waiting_plan("")
        self.assertFalse(plan["waiting_closeout_candidates"])
        self.assertFalse(plan["handoff_candidates"])

    def test_pending_replan_leaves_prevent_early_terminalization(self):
        """A deadline intent stays active while its explicit replan leaves remain."""
        repo = Path(tempfile.mkdtemp())
        (repo / "artifacts" / "work-1").mkdir(parents=True)
        tasks = {"tasks": [
            {"id": "T1.1", "title": "prior work", "status": "done"},
            {"id": "T4.3", "title": "prior closure", "status": "done"},
            {"id": "T5.1", "title": "regression", "status": "done", "depends_on": ["T4.3"]},
            {"id": "T5.2", "title": "Red", "status": "pending", "depends_on": ["T5.1"]},
            {"id": "T5.3", "title": "budget", "status": "pending", "depends_on": ["T5.2"]},
            {"id": "T6.1", "title": "terminal evidence", "status": "pending", "depends_on": ["T5.3"]},
        ]}
        (repo / "artifacts" / "work-1" / "task-plan.json").write_text(json.dumps(tasks))
        extra = "".join([
            "- deadline: 2099-01-01T00:00:00Z\n", "- deadline_local: 2099-01-01 09:00 Asia/Seoul (KST)\n",
            "- task_plan: artifacts/work-1/task-plan.json\n", "- task_plan_doc: artifacts/work-1/task-plan.md\n",
            "- task_plan_template: ARTIFACT_RULES.md#대형-작업-태스크-계획\n", "- trace: data/traces/work-1.json\n",
            "- notification_channel: slack\n", "- notification_target: channel:C0\n", "- notification_reply_to: 1.2\n",
        ])
        text = "## Inbox\n\n## Active\n" + block("work-1", "active", extra) + "\n## Waiting\n\n## Archive\n"
        plan = prepare.build_plan(text, "fixture", repo)
        self.assertFalse(plan["terminalization_candidates"])
        self.assertEqual(len(plan["plan_activation_candidates"]), 1)
        self.assertEqual(
            [(item["intent_id"], item["task_state"]["task_id"])
            for item in plan["plan_activation_candidates"]],
            [("work-1", "T5.2")],
        )
        self.assertEqual(plan["handoff_candidates"][0]["intent_id"], "work-1")

    def test_cycle_contract_rejects_unbounded_leaf(self):
        repo = Path(tempfile.mkdtemp())
        (repo / "artifacts" / "work-1").mkdir(parents=True)
        tasks = {"cycle_contract_version": 1, "tasks": [{"id": "T1", "title": "기능", "status": "pending", "max_minutes": 45}]}
        (repo / "artifacts" / "work-1" / "task-plan.json").write_text(json.dumps(tasks))
        text = "## Inbox\n\n## Active\n" + block("work-1", "active", "- task_plan: artifacts/work-1/task-plan.json\n") + "\n## Waiting\n\n## Archive\n"
        plan = prepare.build_plan(text, "fixture", repo)
        self.assertEqual(plan["invalid_state"][0]["reason"], "cycle_contract_violation")

    def test_opted_in_long_run_plan_replenishes_a_bounded_batch(self):
        repo = Path(tempfile.mkdtemp())
        (repo / "artifacts" / "work-1").mkdir(parents=True)
        tasks = {"tasks": [{"id": "T1.1", "title": "완료", "status": "done"}], "expansion_policy": {
            "enabled": True, "target_total_tasks": 60, "batch_size": 6,
            "min_ready_tasks": 3, "expansion_brief": "다음 근거 공백을 검증 가능한 leaf로 분해",
        }}
        (repo / "artifacts" / "work-1" / "task-plan.json").write_text(json.dumps(tasks))
        text = "## Inbox\n\n## Active\n" + block("work-1", "active", deadline_fields("2099-01-01T00:00:00Z")) + "\n## Waiting\n\n## Archive\n"
        plan = prepare.build_plan(text, "fixture", repo)
        candidate = plan["expansion_candidates"][0]
        self.assertEqual(candidate["expansion"]["batch_size"], 6)
        self.assertEqual(candidate["expansion"]["target_total_tasks"], 60)
        self.assertEqual(candidate["expansion"]["current_leaf_ids"], ["T1.1"])
        self.assertEqual(candidate["expansion"]["task_plan_doc"], "artifacts/work-1/task-plan.md")
        self.assertEqual(candidate["expansion"]["deadline"], "2099-01-01T00:00:00+00:00")
        self.assertEqual([item["intent_id"] for item in plan["handoff_candidates"]], ["work-1"])

    def test_no_deadline_suppresses_replenishment_and_completed_plan_terminalizes(self):
        repo = Path(tempfile.mkdtemp())
        (repo / "artifacts" / "work-1").mkdir(parents=True)
        tasks = {"tasks": [{"id": "T1.1", "title": "완료", "status": "done"}], "expansion_policy": {
            "enabled": True, "target_total_tasks": 60, "batch_size": 6,
            "min_ready_tasks": 3, "expansion_brief": "다음 근거 공백을 검증 가능한 leaf로 분해",
        }}
        (repo / "artifacts" / "work-1" / "task-plan.json").write_text(json.dumps(tasks))
        text = "## Inbox\n\n## Active\n" + block("work-1", "active", "- task_plan: artifacts/work-1/task-plan.json\n- task_plan_doc: artifacts/work-1/task-plan.md\n") + "\n## Waiting\n\n## Archive\n"
        plan = prepare.build_plan(text, "fixture", repo)
        self.assertFalse(plan["expansion_candidates"])
        self.assertEqual([item["intent_id"] for item in plan["terminalization_candidates"]], ["work-1"])
        self.assertEqual([item["intent_id"] for item in plan["handoff_candidates"]], ["work-1"])

    def test_deadline_must_be_valid_timezone_aware_and_future_for_expansion(self):
        for deadline in ("", "not-a-date", "2099-01-01", "2000-01-01T00:00:00Z"):
            with self.subTest(deadline=deadline):
                repo = Path(tempfile.mkdtemp())
                (repo / "artifacts" / "work-1").mkdir(parents=True)
                tasks = {"tasks": [{"id": "T1.1", "title": "완료", "status": "done"}], "expansion_policy": {
                    "enabled": True, "target_total_tasks": 60, "batch_size": 6,
                    "min_ready_tasks": 3, "expansion_brief": "다음 근거 공백을 검증 가능한 leaf로 분해",
                }}
                (repo / "artifacts" / "work-1" / "task-plan.json").write_text(json.dumps(tasks))
                extra = deadline_fields(deadline) if deadline else "- task_plan: artifacts/work-1/task-plan.json\n"
                text = "## Inbox\n\n## Active\n" + block("work-1", "active", extra) + "\n## Waiting\n\n## Archive\n"
                plan = prepare.build_plan(text, "fixture", repo)
                self.assertFalse(plan["expansion_candidates"])
                self.assertEqual([item["intent_id"] for item in plan["terminalization_candidates"]], ["work-1"])
                if deadline and deadline != "2000-01-01T00:00:00Z":
                    self.assertEqual(plan["terminalization_candidates"][0]["deadline_issue"], "invalid_or_timezone_naive_canonical_deadline_suppresses_expansion")

    def test_expired_deadline_stops_existing_active_leaf_and_terminalizes(self):
        repo = Path(tempfile.mkdtemp())
        (repo / "artifacts" / "work-1").mkdir(parents=True)
        tasks = {"tasks": [{"id": "T1", "title": "현재 leaf", "status": "active"}], "expansion_policy": {
            "enabled": True, "target_total_tasks": 60, "batch_size": 6,
            "min_ready_tasks": 3, "expansion_brief": "다음 근거 공백을 검증 가능한 leaf로 분해",
        }}
        (repo / "artifacts" / "work-1" / "task-plan.json").write_text(json.dumps(tasks))
        text = "## Inbox\n\n## Active\n" + block("work-1", "active", deadline_fields("2000-01-01T00:00:00Z")) + "\n## Waiting\n\n## Archive\n"
        plan = prepare.build_plan(text, "fixture", repo)
        self.assertFalse(plan["expansion_candidates"])
        self.assertFalse(plan["live_active"])
        self.assertFalse(plan["plan_activation_candidates"])
        self.assertEqual(plan["terminalization_candidates"][0]["task_state"]["state"], "deadline_reached")

    def test_no_deadline_does_not_replenish_while_existing_leaf_is_pending(self):
        repo = Path(tempfile.mkdtemp())
        (repo / "artifacts" / "work-1").mkdir(parents=True)
        tasks = {"tasks": [{"id": "T1.1", "title": "기존 작업", "status": "pending"}], "expansion_policy": {
            "enabled": True, "target_total_tasks": 60, "batch_size": 6,
            "min_ready_tasks": 3, "expansion_brief": "다음 근거 공백을 검증 가능한 leaf로 분해",
        }}
        (repo / "artifacts" / "work-1" / "task-plan.json").write_text(json.dumps(tasks))
        text = "## Inbox\n\n## Active\n" + block("work-1", "active", "- task_plan: artifacts/work-1/task-plan.json\n") + "\n## Waiting\n\n## Archive\n"
        plan = prepare.build_plan(text, "fixture", repo)
        self.assertFalse(plan["expansion_candidates"])
        self.assertEqual(plan["plan_activation_candidates"][0]["task_state"]["task_id"], "T1.1")

    def test_expansion_never_exceeds_its_target(self):
        repo = Path(tempfile.mkdtemp())
        (repo / "artifacts" / "work-1").mkdir(parents=True)
        tasks = {"tasks": [{"id": f"T{n}.1", "title": "완료", "status": "done"} for n in range(60)], "expansion_policy": {
            "enabled": True, "target_total_tasks": 60, "batch_size": 6,
            "min_ready_tasks": 3, "expansion_brief": "후속 근거 검증",
        }}
        (repo / "artifacts" / "work-1" / "task-plan.json").write_text(json.dumps(tasks))
        text = "## Inbox\n\n## Active\n" + block("work-1", "active", deadline_fields("2099-01-01T00:00:00Z")) + "\n## Waiting\n\n## Archive\n"
        plan = prepare.build_plan(text, "fixture", repo)
        self.assertFalse(plan["expansion_candidates"])

    def test_invalid_expansion_policy_blocks_dispatch(self):
        repo = Path(tempfile.mkdtemp())
        (repo / "artifacts" / "work-1").mkdir(parents=True)
        tasks = {"tasks": [{"id": "T1.1", "title": "완료", "status": "done"}], "expansion_policy": {
            "enabled": True, "target_total_tasks": 61, "batch_size": 6,
            "min_ready_tasks": 3, "expansion_brief": "후속 근거 검증",
        }}
        (repo / "artifacts" / "work-1" / "task-plan.json").write_text(json.dumps(tasks))
        text = "## Inbox\n\n## Active\n" + block("work-1", "active", deadline_fields("2099-01-01T00:00:00Z")) + "\n## Waiting\n\n## Archive\n"
        plan = prepare.build_plan(text, "fixture", repo)
        self.assertEqual(plan["invalid_state"][0]["reason"], "invalid_expansion_policy")
        self.assertNotIn("work-1", [item["intent_id"] for item in plan["handoff_candidates"]])

    def test_timestamp_handoff_is_live_evidence(self):
        repo = Path(tempfile.mkdtemp())
        (repo / "data" / "traces").mkdir(parents=True)
        (repo / "data" / "traces" / "work-1.json").write_text('{"events":[{"type":"dispatcher_handoff","timestamp":"2026-09-02T09:41:00Z","status":"accepted"}]}')
        reference = prepare.dt.datetime(2026, 9, 2, 9, 42, tzinfo=prepare.dt.timezone.utc)
        self.assertIsNotNone(prepare.fresh_trace("work-1", repo, reference, "fixture"))

    def test_archive_followup_fields_are_exposed(self):
        repo = Path(tempfile.mkdtemp())
        (repo / "reports").mkdir()
        (repo / "reports" / "done.md").write_text(
            "follow_up_intent_ids: next-1\nfollow_up_not_created_reasons: approval: publish\n"
        )
        text = "## Inbox\n\n## Active\n\n## Waiting\n\n## Archive\n" + block(
            "done-1", "archived", "- report: reports/done.md\n"
        )
        plan = prepare.build_plan(text, "fixture", repo)
        self.assertEqual(plan["follow_up_candidates"][0]["follow_up_intent_ids"], "next-1")
        self.assertEqual(plan["follow_up_candidates"][0]["follow_up_not_created_reasons"], "approval: publish")
        self.assertTrue(plan["dispatch_required"])

    def test_archive_report_sentinel_is_not_treated_as_a_repository_path(self):
        text = "## Inbox\n\n## Active\n\n## Waiting\n\n## Archive\n" + block(
            "exploratory-1", "archived", "- report: not_required (exploratory_research)\n"
        )
        plan = prepare.build_plan(text, "fixture", Path(tempfile.mkdtemp()))
        self.assertFalse(plan["follow_up_candidates"])
        self.assertFalse(plan["dispatch_required"])

if __name__ == "__main__":
    unittest.main()
