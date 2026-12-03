#!/usr/bin/env python3
"""Controlled validator fixtures for the trace contract."""
from __future__ import annotations

import importlib.util
import json
import tempfile
from argparse import Namespace
from pathlib import Path

MODULE_PATH = Path(__file__).with_name("validate_intent_trace.py")
spec = importlib.util.spec_from_file_location("trace_validator", MODULE_PATH)
validator = importlib.util.module_from_spec(spec)
assert spec.loader
spec.loader.exec_module(validator)

writer_spec = importlib.util.spec_from_file_location("trace_writer", Path(__file__).with_name("record_intent_trace.py"))
writer = importlib.util.module_from_spec(writer_spec)
assert writer_spec.loader
writer_spec.loader.exec_module(writer)


def record(status: str = "active") -> dict:
    events = [{"type": "intake", "at": "2026-09-02T00:00:00Z", "context_pack": "intents/context/infinity-trace-contract-01.json"}]
    events.append({"type": "execution", "at": "2026-09-02T00:00:30Z", "context_pack": "intents/context/infinity-trace-contract-01.json", "evidence_paths": ["README.md"], "searches": ["fixture search"]})
    if status == "archived":
        events.append({"type": "archive", "at": "2026-09-02T00:01:00Z", "report_path": "README.md", "verification": {"red_status": "pass", "red_report_path": "README.md", "remote_verified": "pass", "remote_proof_path": "README.md"}})
    return {"schema_version": 2, "intent_id": "fixture", "status": status, "trace_completeness": "complete", "request": {"raw": {"status": "recorded", "value": "raw"}, "normalized_query": {"status": "recorded", "value": "query"}, "user_intent": {"status": "recorded", "value": "purpose"}, "desired_outcome": {"status": "recorded", "value": "outcome"}, "out_of_scope": {"status": "recorded", "value": "excluded"}, "success_evidence": {"status": "recorded", "value": "evidence"}}, "events": events, "artifacts": [], "verifications": [], "next_decision": {"status": "continue", "value": "next"}}


def run_case(name: str, data: dict, expected_ok: bool) -> None:
    with tempfile.TemporaryDirectory() as directory:
        trace = Path(directory) / "fixture.json"
        trace.write_text(json.dumps(data), encoding="utf-8")
        errors = validator.validate(trace)
        assert bool(errors) is not expected_ok, f"{name}: {errors}"
    print(f"PASS {name}")


run_case("active-valid", record(), True)
run_case("archive-valid", record("archived"), True)
exploratory_archive = record("archived")
exploratory_archive["events"][-1]["research_mode"] = "exploratory_research"
exploratory_archive["events"][-1]["at"] = "2026-11-14T00:00:00Z"
run_case("exploratory-archive-valid-with-red-pass", exploratory_archive, True)
exploratory_without_status = record("archived")
exploratory_without_status["events"][-1]["research_mode"] = "exploratory_research"
exploratory_without_status["events"][-1]["at"] = "2026-11-14T00:00:00Z"
exploratory_without_status["events"][-1]["verification"].pop("red_status")
run_case("exploratory-archive-requires-red-pass", exploratory_without_status, False)
exploratory_without_report = record("archived")
exploratory_without_report["events"][-1]["research_mode"] = "exploratory_research"
exploratory_without_report["events"][-1]["at"] = "2026-11-14T00:00:00Z"
exploratory_without_report["events"][-1]["verification"].pop("red_report_path")
run_case("exploratory-archive-requires-red-report", exploratory_without_report, False)
legacy_exploratory_archive = record("archived")
legacy_exploratory_archive["events"][-1]["research_mode"] = "exploratory_research"
legacy_exploratory_archive["events"][-1]["verification"]["red_status"] = "not_required"
legacy_exploratory_archive["events"][-1]["verification"].pop("red_report_path")
run_case("legacy-exploratory-archive-preserves-historical-status", legacy_exploratory_archive, True)
broken = record("archived")
broken["events"] = broken["events"][:-1]
run_case("archive-requires-event", broken, False)
duplicate = record()
duplicate["events"].insert(1, duplicate["events"][0].copy())
run_case("exactly-one-intake", duplicate, False)
execution_missing_search = record()
execution_missing_search["events"][1].pop("searches")
run_case("execution-needs-context-search-evidence", execution_missing_search, False)
archive_missing_proof = record("archived")
archive_missing_proof["events"][-1]["verification"].pop("remote_verified")
run_case("archive-needs-report-and-remote-proof", archive_missing_proof, False)
archive_missing_evidence = record("archived")
archive_missing_evidence["events"][-1]["verification"].pop("red_report_path")
run_case("archive-pass-needs-red-evidence", archive_missing_evidence, False)
try:
    writer.parser().parse_args(["archive", "--intent-id", "fixture", "--report-path", "README.md", "--next-decision", "next"])
except SystemExit as exc:
    assert exc.code == 2
else:
    raise AssertionError("archive writer accepted a pass without evidence paths")
print("PASS archive-writer-requires-evidence-paths")
legacy = record("archived")
legacy["trace_completeness"] = "partial"
legacy["request"]["raw"] = {"status": "missing", "reason": "no original intake record"}
run_case("legacy-missing-is-explicit", legacy, True)
handoff = record()
handoff["events"].append({"type": "dispatcher_handoff", "timestamp": "2026-09-02T00:00:45Z", "run_id": "dispatch-fixture", "canonical_sha": "a" * 40, "agent": "genie", "session_key": "agent:genie:test", "status": "accepted"})
run_case("dispatcher-handoff-is-auditable", handoff, True)
naive_handoff = record()
naive_handoff["events"].append({"type": "dispatcher_handoff", "timestamp": "2026-09-02T00:00:45", "run_id": "dispatch-fixture", "canonical_sha": "a" * 40, "agent": "genie", "session_key": "agent:genie:test", "status": "accepted"})
run_case("dispatcher-handoff-rejects-naive-time", naive_handoff, False)
invalid_sha_handoff = record()
invalid_sha_handoff["events"].append({"type": "dispatcher_handoff", "timestamp": "2026-09-02T00:00:45Z", "run_id": "dispatch-fixture", "canonical_sha": "abc123", "agent": "genie", "session_key": "agent:genie:test", "status": "accepted"})
run_case("dispatcher-handoff-rejects-invalid-sha", invalid_sha_handoff, False)
with tempfile.TemporaryDirectory() as directory:
    previous_traces = writer.TRACES
    writer.TRACES = Path(directory)
    try:
        target = writer.trace_path("fixture")
        target.write_text(json.dumps(record()), encoding="utf-8")
        writer.dispatcher_handoff(Namespace(intent_id="fixture", run_id="dispatch-fixture", canonical_sha="a" * 40, agent="genie", session_key="agent:genie:test", at="2026-09-02T00:00:45Z"))
        writer.dispatcher_handoff(Namespace(intent_id="fixture", run_id="dispatch-fixture", canonical_sha="a" * 40, agent="genie", session_key="agent:genie:test", at="2026-09-02T00:00:45Z"))
        stored = json.loads(target.read_text(encoding="utf-8"))
        handoffs = [event for event in stored["events"] if event["type"] == "dispatcher_handoff"]
        assert len(handoffs) == 1
        run_case("dispatcher-writer-produces-auditable-handoff", stored, True)
    finally:
        writer.TRACES = previous_traces
print("TRACE VALIDATOR FIXTURES PASSED (17)")

with tempfile.TemporaryDirectory() as directory:
    pack_path = Path(directory) / "pack.json"
    def selected_pages(payload):
        pack_path.write_text(json.dumps(payload))
        return validator.selected_wiki_pages(str(pack_path))

    empty = {"context_pack_version": 4, "status": "ready", "selected_context_required": True,
             "selected_context": [], "preflight": {"status": "no-wiki-match", "result_count": 0}}
    assert selected_pages(empty) == [], "v4 explicit no-match must not invent Wiki evidence"
    assert selected_pages({**empty, "context_pack_version": 3}) is None, "historical contract remains unchanged"
    assert selected_pages({**empty, "preflight": {"result_count": 0}}) is None, "empty selection needs a no-match receipt"
    assert selected_pages({**empty, "preflight": {"status": "no-wiki-match", "result_count": 2}}) is None
    assert selected_pages({**empty, "selected_context": [{}]}) is None
    assert selected_pages({**empty, "selected_context": [{"path": "agent-wiki/content/docs/outputs/Travel.mdx"}]}) == ["agent-wiki/content/docs/outputs/Travel.mdx"]
print("CONTEXT PACK V4 FIXTURES PASSED (6)")
