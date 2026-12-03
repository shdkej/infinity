# Intent trace contract

`data/traces/{intent-id}.json` is the durable, dashboard-readable timeline for one
Infinity intent.  It supplements `INTENTS.yaml`; it does not replace lane state
or the final HTML report.

## Required shape

```json
{
  "schema_version": 2,
  "intent_id": "example-01",
  "status": "active",
  "trace_completeness": "complete",
  "request": {
    "raw": {"status": "recorded", "value": "user wording"},
    "normalized_query": {"status": "recorded", "value": "work query"},
    "user_intent": {"status": "recorded", "value": "what the user is trying to achieve"},
    "desired_outcome": {"status": "recorded", "value": "what the user should receive"},
    "out_of_scope": {"status": "recorded", "value": "what must not be done"},
    "success_evidence": {"status": "recorded", "value": "direct evidence that proves success"}
  },
  "events": [
    {"type": "intake", "at": "2026-09-02T00:00:00Z", "context_pack": "intents/context/example.json"},
    {"type": "execution", "at": "2026-09-02T00:01:00Z", "context_pack": "intents/context/example.json", "evidence_paths": ["reports/example/run.html"], "searches": ["declared knowledge search"], "wiki_pages": ["agent-wiki/content/docs/insights/example.mdx"]},
    {"type": "archive", "at": "2026-09-02T00:02:00Z", "report_path": "reports/example/final.html", "verification": {"red_status": "pass", "remote_verified": "pass"}}
  ],
  "artifacts": [],
  "verifications": [],
  "next_decision": {"status": "continue", "value": "next action"}
}
```

`status` is one of `inbox`, `active`, `waiting`, or `archived`. Schema v2 is
used for new intakes; schema v1 remains readable for historical traces. Every trace has
**exactly one** intake event and recorded raw/normalized request values plus the
user's intent, desired outcome, out-of-scope boundary, and success evidence for
new intakes. These four fields are the handoff contract Red uses for the final
"does this match the user's intent?" judgment. Every execution event has a Context Pack, one or more actual search
terms, and one or more evidence paths. Context Pack v2+ execution records also
list every `selected_context` path under `wiki_pages`; this rejects treating a
directory declaration or README as proof that task-specific Wiki pages were
read. When a current Context Pack has matched `selected_operational_logs`, the
execution event must list every used log path under `operational_log_sections`.
This keeps KL operational history outside the Wiki index while making its use
auditable. An archive event has the final
`report_path`, Red pass, and remote verification pass; an archived trace has
exactly one archive event. Active traces must not pretend they are archived.

Context Pack v4 can have no relevant Wiki sections: `selected_context: []` is
valid only with `status: ready`, `preflight.status: no-wiki-match`, and
`preflight.result_count: 0`. Do not invent an index-page read to fill that gap.
Nonempty selections still require every selected path in `wiki_pages`, and
search/evidence requirements remain in force. Earlier Pack contracts are
unchanged. Conditional documents are read before the action named by `when`;
the actual read is recorded with that action, not preclaimed at intake.

## Recording commands

Use the writer rather than hand-editing a new timeline, then validate it:

```bash
python3 scripts/record_intent_trace.py intake --intent-id example-01 \
  --raw 'user request' --query 'normalized task' \
  --user-intent 'the user purpose' \
  --desired-outcome 'the result the user should receive' \
  --out-of-scope 'public posting and payment' \
  --success-evidence 'final artifact and direct verification' \
  --context-pack intents/context/example-01.json --evidence INTENTS.yaml \
  --next-decision 'Start Planner review'
python3 scripts/record_intent_trace.py execution --intent-id example-01 \
  --context-pack intents/context/example-01.json --evidence reports/example/run.html \
  --search 'declared knowledge query' --wiki-page agent-wiki/content/docs/insights/example.mdx \
  --operational-log logs/agent-wiki-query.md \
  --next-decision 'Request Red review'
python3 scripts/record_intent_trace.py archive --intent-id example-01 \
  --report-path reports/example/final.html --artifact 'final report=reports/example/final.html' \
  --research-mode decision_research --red-report-path artifacts/example/red.md \
  --remote-proof-path artifacts/example/remote-proof.md --next-decision 'Monitor the implemented result'
python3 scripts/validate_intent_trace.py --all
```

The writer does not move an `INTENTS.yaml` lane or assert a remote commit; it
records the proof supplied by the workflow. Record the archive event only after
the normal Archive remote-verification gate has passed.

For default `exploratory_research`, pass `--research-mode exploratory_research`; the trace writer requires the final report, Red report, and remote proof, and records `red_status: pass`. Archive events dated 2026-11-14 or later require Red evidence for every research mode. Earlier archive events retain their historical status; do not fabricate Red results retroactively. The review scope differs by mode: exploratory Red checks evidence, scope, uncertainty, readability, and rendered presentation without forcing a recommendation; decision research also checks decision logic and counterevidence. The overall delivery still requires the HTML report and report validation in [ARTIFACT_RULES.md](../ARTIFACT_RULES.md#리서치-최종본-품질-계약); trace validation alone does not prove completion.

Dispatcher acceptance is recorded as a `dispatcher_handoff` event. It contains
the dispatcher `run_id`, `canonical_sha`, `agent`, `session_key`, UTC
`timestamp` (UTC `Z` suffix), a 40-character lowercase Git SHA, and
`status: "accepted"`; it documents custody without changing the intent
lifecycle. The dashboard renders this event in the separate **운영 인계**
trace stage as a custody record.

For the Flow layer, every active workflow must also record a `role_review`
verification for each completed role boundary. Use the writer rather than
hand-editing a trace:

```bash
python3 scripts/record_intent_trace.py role-review --intent-id example-01 \
  --role planner --role developer --role marketer --role operator \
  --evidence artifacts/example/role-review.md --next-role operator
```

The dashboard treats `planner`, `developer`, `marketer`, and `operator` as the
required roles. An active intent without any role review is a Flow failure; an
intent with incomplete role coverage is a warning. This is a compact execution
receipt, not a raw transcript: keep the role decision and evidence path in the
artifact, and do not copy private conversation contents into the trace.

If a legacy card reaches the dispatcher without a trace, the handoff writer
creates a `partial` trace first. Its single intake event records both request
fields as `missing`, sets `backfill_source: "dispatcher_missing_trace"`, and
sets `context_pack_status: "missing"` with a concrete
`context_pack_reason`; its `context_pack` value is empty, never invented. This
exception is valid only when a subsequent `dispatcher_handoff` exists. It is a
recovery record only—the next execution still needs a real Context Pack and
evidence paths, and recovery records cannot be archived before such an
execution exists.

An archive writer cannot infer a pass: callers must supply existing
`--red-report-path` and `--remote-proof-path` files. The archive event stores
both paths alongside its `pass` values, and the validator rejects a terminal
pass without those local evidence records. Historical `partial` backfills may
preserve an explicitly documented missing proof; they cannot be written by the
current archive writer.

## Historical backfill

For a legacy intent, a field whose original source cannot be proved is an
object with `status: "missing"` and a concrete `reason`; it is never invented.
Set `trace_completeness` to `partial` and include a `backfill` event that names
the source records used.  Existing artifact, report, and Red paths remain
recordable when they exist.

Run `python3 scripts/validate_intent_trace.py --all` after recording a trace.
The validator checks schema shape, event ordering, terminal-state consistency,
and referenced local evidence paths.  It deliberately derives no business
facts from a dashboard render.
