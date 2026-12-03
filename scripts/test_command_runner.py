import json
import io
import multiprocessing
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

import command_runner


class CommandRunnerTests(unittest.TestCase):
    def plan(self, commands):
        return {"version": 1, "intent_id": "general-1", "judgment": {"alternatives": ["A"], "dissent": [], "questions": []}, "commands": commands}

    def test_unregistered_command_is_rejected(self):
        result = command_runner.run(self.plan([{"command_id": "x", "name": "shell.exec", "args": {}}]), False)
        self.assertEqual(result["status"], "rejected")

    def test_dry_run_preserves_ai_judgment_and_does_not_write(self):
        with tempfile.TemporaryDirectory() as directory:
            log = Path(directory) / "runs.jsonl"
            with patch.object(command_runner, "RUN_LOG", log):
                result = command_runner.run(self.plan([{"command_id": "x", "name": "role.fanout", "args": {"intent_id": "general-1", "shared_contract": {"goal": "g", "success_evidence": ["e"]}}}]), False)
            self.assertEqual(result["status"], "pass")
            self.assertFalse(log.exists())

    def test_fanout_requires_all_four_roles(self):
        with self.assertRaises(ValueError):
            command_runner.role_fanout({"intent_id": "general-1", "roles": ["planner"], "shared_contract": {"goal": "g", "success_evidence": ["e"]}})

    def test_duplicate_command_id_is_rejected(self):
        command = {"command_id": "same", "name": "role.fanout", "args": {"intent_id": "general-1", "shared_contract": {"goal": "g", "success_evidence": ["e"]}}}
        result = command_runner.run(self.plan([command, dict(command)]), False)
        self.assertEqual(result["status"], "rejected")

    def test_permission_is_enforced_from_registry(self):
        plan = self.plan([{"command_id": "x", "name": "role.fanout", "args": {"intent_id": "general-1", "shared_contract": {"goal": "g", "success_evidence": ["e"]}}}])
        plan["permission"] = "L0"
        result = command_runner.run(plan, False)
        self.assertEqual(result["status"], "rejected")

    def test_registry_handlers_are_all_implemented(self):
        commands = command_runner.load_commands()
        self.assertEqual(set(commands), {"intent.register", "intent.move", "intent.archive", "role.fanout", "trace.record", "context.pack.build", "trace.execution.record", "dispatcher.cycle", "git.verify", "teamday.control", "teamday.step", "teamday.checkpoint"})
        self.assertTrue(all(spec["handler"] in command_runner.HANDLERS for spec in commands.values()))

    def test_context_pack_command_is_dry_run_safe(self):
        result = command_runner.run(self.plan([{"command_id": "x", "name": "context.pack.build", "args": {"intent_id": "general-1", "route": "infinity", "request": "query", "output_path": "intents/context/general-1.json"}}]), False)
        self.assertEqual(result["status"], "pass")
        self.assertEqual(result["results"][0]["status"], "dry_run")

    def test_context_pack_keeps_request_and_passes_core_query_without_shell(self):
        from subprocess import CompletedProcess
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            output = root / "intents/context/general-1.json"
            query = '여행 일정 $(not-a-command)'
            request = '여행 일정 정리. 예약은 하지 마.'

            def build(argv, **kwargs):
                self.assertEqual(argv[argv.index("--request") + 1], request)
                self.assertEqual(argv[argv.index("--query") + 1], query)
                self.assertNotIn("shell", kwargs)
                output.write_text(json.dumps({"selected_context": [], "preflight": {
                    "tool": "zg", "query": query, "result_count": 0
                }}))
                return CompletedProcess(argv, 0, "", "")

            with patch.object(command_runner, "ROOT", root), patch.object(command_runner.subprocess, "run", side_effect=build):
                result = command_runner.context_pack_build({"intent_id": "general-1", "route": "travel",
                    "request": request, "query": query, "output_path": "intents/context/general-1.json"})
            self.assertEqual(result["query"], query)


class DurableCommandRunnerTests(unittest.TestCase):
    plan = CommandRunnerTests.plan

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.log = self.root / "runs.jsonl"
        self.effects = self.root / "effects"
        self.spec = {"permission": "L1", "idempotency": "command_id", "handler": "test_handler", "required": []}
        self.specs = {"test.execute": self.spec, "teamday.step": self.spec}
        self.handler_result = {"status": "changed"}
        self.addCleanup(patch.stopall)
        patch.object(command_runner, "RUN_LOG", self.log).start()
        patch.object(command_runner, "load_commands", return_value=self.specs).start()
        patch.dict(command_runner.HANDLERS, test_handler=self.effect).start()

    def effect(self, args):
        with self.effects.open("a") as handle:
            handle.write("effect\n")
        return self.handler_result

    def command(self, *, name="test.execute", command_id="operation-1", args=None):
        return {"command_id": command_id, "name": name, "args": args or {"target": "one"}}

    def invoke(self, command=None, *, intent="general-1", apply=True):
        plan = self.plan([command or self.command()])
        plan["intent_id"] = intent
        return command_runner.run(plan, apply)

    def count(self):
        return len(self.effects.read_text().splitlines()) if self.effects.exists() else 0

    def test_started_is_durable_before_effect_and_result_is_durable_after(self):
        observed = []
        original_fsync = os.fsync
        def fsync(fd):
            observed.append(self.count())
            return original_fsync(fd)
        seen = []
        def handler(args):
            seen.extend(json.loads(line).get("state") for line in self.log.read_text().splitlines()) if self.log.exists() else None
            return self.effect(args)
        with patch.dict(command_runner.HANDLERS, test_handler=handler), patch("os.fsync", side_effect=fsync):
            result = self.invoke()
        self.assertEqual(seen, ["started"])
        self.assertEqual(result["status"], "pass")
        self.assertIn(0, observed)
        self.assertIn(1, observed)
        self.assertEqual([json.loads(line)["state"] for line in self.log.read_text().splitlines()], ["started", "completed"])

    def test_same_operation_returns_receipt_without_duplicate_effect(self):
        self.invoke()
        result = self.invoke()
        self.assertEqual(self.count(), 1)
        self.assertEqual(result["results"][0]["status"], "noop")
        self.assertEqual(result["results"][0]["result"]["status"], "changed")

    def test_same_id_changed_business_args_name_or_intent_is_rejected(self):
        self.invoke()
        for command, intent in [(self.command(args={"target": "two"}), "general-1"), (self.command(name="teamday.step"), "general-1"), (self.command(), "other-1")]:
            with self.subTest(command=command, intent=intent):
                result = self.invoke(command, intent=intent)
                self.assertEqual(result["status"], "rejected")
        self.assertEqual(self.count(), 1)

    def test_only_known_cas_positions_are_excluded_from_semantic_identity(self):
        first = self.command(name="teamday.step", args={"expected_revision": "a", "manifest": "one", "event": {"expected_revision": "a", "step_id": "research"}})
        self.invoke(first)
        changed_cas = self.command(name="teamday.step", args={"event": {"step_id": "research", "expected_revision": "b"}, "manifest": "one", "expected_revision": "b"})
        self.assertEqual(self.invoke(changed_cas)["status"], "pass")
        changed_cas["args"]["event"]["step_id"] = "experiment"
        self.assertEqual(self.invoke(changed_cas)["status"], "rejected")
        other = self.command(command_id="other", args={"event": {"expected_revision": "a"}})
        self.invoke(other)
        other["args"]["event"]["expected_revision"] = "b"
        self.assertEqual(self.invoke(other)["status"], "rejected")
        self.assertEqual(self.count(), 2)

    def test_none_idempotency_reads_again_and_still_rejects_changed_args(self):
        self.spec["idempotency"] = "none"
        self.invoke()
        self.invoke()
        self.assertEqual(self.count(), 2)
        self.assertEqual(self.invoke(self.command(args={"target": "two"}))["status"], "rejected")
        self.assertEqual(self.count(), 2)

    def test_failure_and_nonzero_are_not_pass_or_successful_noop(self):
        for index, result in enumerate([{"status": "fail"}, {"status": "pending"}, {"status": "blocked"}, {"status": "pass", "returncode": 1}, {"status": "changed", "exit_code": 9}]):
            with self.subTest(result=result):
                self.handler_result = result
                command = self.command(command_id=f"failure-{index}")
                self.assertNotEqual(self.invoke(command)["status"], "pass")
                self.assertNotEqual(self.invoke(command)["status"], "pass")
        self.assertEqual(self.count(), 5)

    def test_failure_stops_dependent_commands(self):
        self.handler_result = {"status": "blocked"}
        result = command_runner.run(self.plan([self.command(), self.command(command_id="next")]), True)
        self.assertNotEqual(result["status"], "pass")
        self.assertEqual(self.count(), 1)

    def test_lost_response_is_unconfirmed_and_not_reexecuted_without_recovery_contract(self):
        def handler(args):
            self.effect(args)
            raise TimeoutError("PRIVATE42")
        with patch.dict(command_runner.HANDLERS, test_handler=handler):
            result = self.invoke()
        retry = self.invoke()
        self.assertEqual(result["results"][0]["status"], "unconfirmed")
        self.assertEqual(retry["results"][0]["status"], "unconfirmed")
        self.assertEqual(self.count(), 1)
        self.assertNotIn("PRIVATE42", self.log.read_text() + json.dumps(result))

    def test_declared_recovery_safe_handler_can_reconcile_lost_response(self):
        self.spec["recovery_safe"] = True
        def lost(args):
            self.effect(args)
            raise TimeoutError()
        with patch.dict(command_runner.HANDLERS, test_handler=lost):
            self.invoke()
        def reconcile(args):
            return {"status": "noop", "reason": "effect_verified"} if self.effects.exists() else self.effect(args)
        with patch.dict(command_runner.HANDLERS, test_handler=reconcile):
            result = self.invoke()
        self.assertEqual(result["status"], "pass")
        self.assertEqual(result["results"][0]["reason"], "effect_verified")
        self.assertEqual(self.count(), 1)

    def test_result_write_failure_never_repeats_effect_without_recovery_proof(self):
        original_fsync = os.fsync
        def fail_after_effect(fd):
            if self.effects.exists():
                raise OSError("disk failure")
            return original_fsync(fd)
        with patch("os.fsync", side_effect=fail_after_effect):
            result = self.invoke()
        self.assertEqual(result["results"][0]["status"], "unconfirmed")
        self.invoke()
        self.assertEqual(self.count(), 1)

    def test_preexecution_receipt_failure_prevents_effect(self):
        with patch("os.fsync", side_effect=OSError("disk failure")):
            result = self.invoke()
        self.assertNotEqual(result["status"], "pass")
        self.assertEqual(self.count(), 0)

    def test_legacy_receipt_without_hash_never_reexecutes(self):
        self.log.write_text(json.dumps({"command_id": "operation-1", "name": "test.execute", "result": {"status": "changed"}}) + "\n")
        for mode in ["command_id", "none"]:
            self.spec["idempotency"] = mode
            result = self.invoke()
            self.assertNotEqual(result["status"], "pass")
            self.assertEqual(result["results"][0]["reason"], "legacy_receipt_unverified")
        self.assertEqual(self.count(), 0)

    def test_declared_cas_conflict_retries_only_when_revision_changes(self):
        self.spec.update(recovery_safe=True, retryable_results=["revision_conflict"])
        self.handler_result = {"status": "rejected", "reason": "revision_conflict"}
        first = self.command(args={"target": "one", "expected_revision": "a"})
        self.invoke(first)
        self.invoke(first)
        self.assertEqual(self.count(), 1)
        self.handler_result = {"status": "changed"}
        result = self.invoke(self.command(args={"target": "one", "expected_revision": "b"}))
        self.assertEqual(result["status"], "pass")
        self.assertEqual(self.count(), 2)

    def test_cas_retry_requires_both_explicit_declarations(self):
        for index, overrides in enumerate([{"recovery_safe": True}, {"retryable_results": ["revision_conflict"]}]):
            self.spec.pop("recovery_safe", None)
            self.spec.pop("retryable_results", None)
            self.spec.update(overrides)
            self.handler_result = {"status": "rejected", "reason": "revision_conflict"}
            self.invoke(self.command(command_id=f"cas-{index}", args={"expected_revision": "a"}))
            self.handler_result = {"status": "changed"}
            self.assertNotEqual(self.invoke(self.command(command_id=f"cas-{index}", args={"expected_revision": "b"}))["status"], "pass")
        self.assertEqual(self.count(), 2)

    def test_concurrent_processes_cannot_duplicate_or_interleave_effects(self):
        ctx = multiprocessing.get_context("fork")
        entered, release = ctx.Event(), ctx.Event()
        def handler(args):
            result = self.effect(args)
            entered.set()
            if not release.wait(5):
                raise TimeoutError("test did not release child")
            return result
        def worker():
            with patch.dict(command_runner.HANDLERS, test_handler=handler):
                self.invoke()
        process = ctx.Process(target=worker)
        process.start()
        try:
            self.assertTrue(entered.wait(3))
            self.assertNotEqual(self.invoke()["status"], "pass")
            self.assertNotEqual(self.invoke(self.command(command_id="other"))["status"], "pass")
            self.assertEqual(self.count(), 1)
        finally:
            release.set()
            process.join(5)
            if process.is_alive():
                process.terminate()
                process.join()
        self.assertEqual(process.exitcode, 0)
        self.assertEqual(self.invoke()["status"], "pass")
        self.assertEqual(self.count(), 1)

    def test_context_builder_uses_sibling_knowledge_lab(self):
        self.assertEqual(command_runner.KNOWLEDGE_LAB, command_runner.ROOT.parent / "knowledge-lab")
        self.assertEqual(command_runner.CONTEXT_PACK_BUILDER, command_runner.ROOT.parent / "knowledge-lab/scripts/build_context_pack.py")

    def test_command_execution_success_preserves_separate_work_status(self):
        self.handler_result = {"command_status": "succeeded", "work_status": "accepted", "summary": "handoff received"}
        result = self.invoke()
        self.assertEqual(result["status"], "pass")
        self.assertEqual(result["results"][0]["work_status"], "accepted")
        self.handler_result = {"command_status": "conflict", "work_status": "not_started", "reason": "revision_conflict"}
        self.assertNotEqual(self.invoke(self.command(command_id="second"))["status"], "pass")

    def test_command_status_cannot_hide_nonzero_or_error(self):
        for index, result in enumerate([{"command_status": "succeeded", "returncode": 1}, {"command_status": "succeeded", "status": "fail"}, {"status": "pass", "ok": False}, {"status": "pass", "error": {"code": "failure"}}]):
            self.handler_result = result
            with self.subTest(result=result):
                self.assertNotEqual(self.invoke(self.command(command_id=f"bad-{index}"))["status"], "pass")

    def test_missing_result_after_abrupt_exit_remains_unconfirmed(self):
        def exit_after_effect(args):
            self.effect(args)
            raise SystemExit(9)
        with patch.dict(command_runner.HANDLERS, test_handler=exit_after_effect), self.assertRaises(SystemExit):
            self.invoke()
        self.assertEqual(self.invoke()["results"][0]["status"], "unconfirmed")
        self.assertEqual(self.count(), 1)

    def test_result_append_failure_leaves_started_and_prevents_reexecution(self):
        original = command_runner.append_run
        def append(record):
            if record["state"] != "started":
                raise OSError("result unavailable")
            return original(record)
        with patch.object(command_runner, "append_run", side_effect=append):
            result = self.invoke()
        self.assertEqual(result["results"][0]["status"], "unconfirmed")
        self.assertEqual(json.loads(self.log.read_text())["state"], "started")
        self.assertEqual(self.invoke()["results"][0]["status"], "unconfirmed")
        self.assertEqual(self.count(), 1)

    def test_malformed_receipt_prevents_execution_without_exposing_content(self):
        self.log.write_text('{"command_id":"PRIVATE42"')
        result = self.invoke()
        self.assertNotEqual(result["status"], "pass")
        self.assertEqual(self.count(), 0)
        self.assertNotIn("PRIVATE42", json.dumps(result))

    def cli(self, args, stdin=""):
        stdout = io.StringIO()
        with patch.object(sys, "argv", ["command_runner.py", *args]), patch.object(sys, "stdin", io.StringIO(stdin)), redirect_stdout(stdout):
            code = command_runner.main()
        return code, json.loads(stdout.getvalue())

    def test_cli_shorthand_uses_same_validated_dry_run_and_apply(self):
        args = ["--command", "test.execute", "--intent-id", "general-1", "--command-id", "cli-1", "--args-json", '{"target":"one"}']
        code, result = self.cli(args)
        self.assertEqual(code, 0)
        self.assertEqual(result["results"][0]["status"], "dry_run")
        self.assertFalse(self.log.exists())
        self.assertEqual(self.cli([*args, "--apply"])[0], 0)
        self.assertEqual(self.cli([*args, "--apply"])[0], 0)
        self.assertEqual(self.count(), 1)
        args[-1] = '{"target":"two"}'
        self.assertEqual(self.cli([*args, "--apply"])[0], 2)

    def test_cli_file_and_stdin_still_work_and_failure_exits_nonzero(self):
        plan = self.plan([self.command()])
        source = json.dumps(plan)
        path = self.root / "plan.json"
        path.write_text(source)
        self.assertEqual(self.cli([str(path)])[0], 0)
        self.assertEqual(self.cli([], source)[0], 0)
        self.handler_result = {"status": "blocked"}
        self.assertEqual(self.cli([str(path), "--apply"])[0], 2)
        self.assertEqual(self.count(), 1)

    def test_cli_shorthand_requires_explicit_id_and_rejects_ambiguous_mode(self):
        for args in [["--command", "test.execute", "--intent-id", "general-1", "--args-json", "{}"], ["plan.json", "--command", "test.execute"], ["--command-id", "unexpected"]]:
            with self.subTest(args=args), redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as error:
                self.cli(args)
            self.assertEqual(error.exception.code, 2)
        self.assertEqual(self.count(), 0)

    def register_teamday(self):
        patch.object(command_runner, "ROOT", self.root).start()
        patch.object(command_runner, "teamday_execute", self.effect).start()
        patch.dict(command_runner.HANDLERS, teamday_execute=self.effect).start()
        self.specs["teamday.control"] = {"permission": "L1", "idempotency": "none", "handler": "teamday_execute", "required": ["manifest", "action"]}
        for intent in ("general-1", "other-1"):
            manifest = self.root / f"artifacts/{intent}/work/night-control.json"
            manifest.parent.mkdir(parents=True)
            manifest.write_text(json.dumps({"plan_id": intent, "schedule_steps": []}))

    def teamday_command(self, intent="general-1", command_id="daily-1"):
        return self.command(name="teamday.control", command_id=command_id,
                            args={"manifest": f"artifacts/{intent}/work/night-control.json", "action": "inspect"})

    def hold_running_command(self, command, *, intent="general-1"):
        ctx = multiprocessing.get_context("fork")
        entered, release = ctx.Event(), ctx.Event()
        handler_name = self.specs[command["name"]]["handler"]
        def handler(args):
            result = self.effect(args)
            entered.set()
            if not release.wait(5):
                raise TimeoutError("test did not release child")
            return result
        def worker():
            with patch.dict(command_runner.HANDLERS, {handler_name: handler}):
                self.invoke(command, intent=intent)
        process = ctx.Process(target=worker)
        process.start()
        def cleanup():
            release.set()
            process.join(5)
            if process.is_alive():
                process.terminate()
                process.join()
            self.assertEqual(process.exitcode, 0)
        self.addCleanup(cleanup)
        self.assertTrue(entered.wait(3))
        return release, process

    def test_long_legacy_dispatch_does_not_block_daily_inspect_or_write(self):
        self.register_teamday()
        self.hold_running_command(self.command())
        self.assertEqual(self.invoke(self.teamday_command(), apply=False)["status"], "pass")
        self.assertEqual(self.invoke(self.teamday_command())["status"], "pass")
        self.assertEqual(self.invoke(self.command(command_id="legacy-2"))["status"], "blocked")

    def test_daily_plan_read_and_write_are_serialized_but_other_plan_can_run(self):
        self.register_teamday()
        self.hold_running_command(self.teamday_command())
        self.assertEqual(self.invoke(self.teamday_command(command_id="daily-read"), apply=False)["status"], "blocked")
        self.assertEqual(self.invoke(self.teamday_command(command_id="daily-write"))["status"], "blocked")
        self.assertEqual(self.invoke(self.teamday_command("other-1", "other-operation"), intent="other-1")["status"], "pass")

    def test_same_command_id_cannot_execute_in_different_plan_concurrently(self):
        self.register_teamday()
        release, process = self.hold_running_command(self.teamday_command(command_id="shared-id"))
        other = self.teamday_command("other-1", "shared-id")
        self.assertEqual(self.invoke(other, intent="other-1")["status"], "blocked")
        release.set()
        process.join(5)
        self.assertEqual(self.invoke(other, intent="other-1")["status"], "rejected")
        self.assertEqual(self.count(), 1)

    def test_mixed_plan_also_holds_daily_plan_lock_before_any_effect(self):
        self.register_teamday()
        self.hold_running_command(self.teamday_command())
        mixed = self.plan([self.command(), self.teamday_command(command_id="second-daily")])
        self.assertEqual(command_runner.run(mixed, True)["status"], "blocked")
        self.assertEqual(self.count(), 1)

    def test_journal_reader_waits_for_complete_record(self):
        ctx = multiprocessing.get_context("fork")
        partial, release, reading, done = (ctx.Event() for _ in range(4))
        output = ctx.Queue()
        original = os.fdopen
        class PartialWrite:
            def __init__(self, handle):
                self.handle = handle
            def __enter__(self):
                return self
            def __exit__(self, *args):
                self.handle.close()
            def __getattr__(self, name):
                return getattr(self.handle, name)
            def write(self, payload):
                split = len(payload) // 2
                self.handle.write(payload[:split])
                self.handle.flush()
                partial.set()
                if not release.wait(5):
                    raise TimeoutError("test did not finish record")
                return self.handle.write(payload[split:])
        def writer():
            with patch("os.fdopen", side_effect=lambda *a, **k: PartialWrite(original(*a, **k))):
                command_runner.append_run({"command_id": "journal-1", "state": "started"})
        def reader():
            reading.set()
            try:
                output.put(command_runner.load_runs())
            except Exception as exc:
                output.put(type(exc).__name__)
            finally:
                done.set()
        writing = ctx.Process(target=writer)
        loading = ctx.Process(target=reader)
        writing.start()
        try:
            self.assertTrue(partial.wait(3))
            loading.start()
            self.assertTrue(reading.wait(3))
            self.assertFalse(done.wait(0.1), "reader consumed an unfinished JSON line")
        finally:
            release.set()
            writing.join(5)
            if loading.pid:
                loading.join(5)
            for process in (writing, loading):
                if process.pid and process.is_alive():
                    process.terminate()
                    process.join()
        self.assertEqual(writing.exitcode, 0)
        self.assertEqual(loading.exitcode, 0)
        self.assertEqual(output.get(timeout=1)["journal-1"]["state"], "started")


if __name__ == "__main__":
    unittest.main()
