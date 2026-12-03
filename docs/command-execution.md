# AI 계획과 Infinity 명령 실행

## 목적

AI는 자연어를 해석하고 의견·대안·반대 근거를 제시합니다. 파일 이동, Intent 상태 전이, Archive, trace 기록, 4역할 병렬 계획은 결정론적 실행기가 처리합니다. 이 분리를 통해 AI의 탐색 폭은 넓히고 실행 결과는 재현 가능하게 유지합니다.

## 계획 계약

계획은 JSON 객체입니다.

- `version`: `1`
- `intent_id`: 프로젝트와 무관하게 작업을 묶는 안정적인 ID
- `judgment`: `hypotheses`, `alternatives`, `dissent`, `questions`, `evidence`, `next_decision` 등 AI 판단
- `permission`: 계획이 허용하는 최고 권한(`L0`~`L3`); 명령 레지스트리의 권한보다 낮으면 거부
- `commands`: 레지스트리에 등록된 명령 목록
- 각 명령의 `command_id`: 재시도·중복 실행을 막는 멱등성 키

판단 필드는 실행기가 해석하거나 삭제하지 않습니다. 다만 실제 변경 명령은 레지스트리의 필수 입력·권한·계획 내 중복 ID를 검증합니다. AI가 새로운 행동을 제안해도 레지스트리에 없는 명령은 자동 실행하지 않고 제안/질문으로 남깁니다.

## 실행

```bash
python3 scripts/command_runner.py plan.json
python3 scripts/command_runner.py plan.json --apply
```

첫 명령은 검증과 dry-run만 수행합니다. `--apply`는 등록된 명령만 실행하고 `data/command-runs.jsonl`에 실행 전·후 영수증을 기록합니다. 같은 `command_id`와 같은 업무 입력은 이전 결과를 회수하며, ID만 같고 대상·업무 내용이 다르면 거절합니다. 응답 유실은 `unconfirmed`이며 복구가 명시된 명령만 같은 ID로 회수합니다. 실패는 nonzero로 반환합니다. Git push·공개 발송·비용·권한 변경·삭제는 기존 승인 경계를 따릅니다.

명령 하나는 같은 검증 경로의 짧은 형식으로 호출할 수 있습니다. `command_id`는 임의 재시도마다 바꾸지 않고 해당 단계·결과 버전에서 유지합니다.

```bash
python3 scripts/command_runner.py --command teamday.control \
  --intent-id team-day-plan-20261202 --command-id inspect-20261202 \
  --args-json '{"manifest":"artifacts/team-day-plan-20261202/work/night-control.json","action":"inspect"}'
```

## 명령 표면

- `intent.register`: 프로젝트가 있든 없든 Inbox에 Intent 등록
- `intent.move`: Inbox·Active·Waiting 사이의 명시적 상태 전이
- `intent.archive`: 열린 Intent를 월별 Archive로 이동
- `role.fanout`: Planner·Developer·Marketer·Operator 병렬 작업 계약 기록
- `trace.record`: 실행·판단·근거 이벤트 추가
- `context.pack.build`: 기존 Context Pack builder를 호출해 `zg` preflight·검색어·선택 경로를 생성하고 검증
- `trace.execution.record`: 실제 Context Pack·검색어·Wiki/운영 로그·근거 경로를 표준 execution trace에 기록
- `git.verify`: 로컬 HEAD와 `origin/main` SHA 비교
- `teamday.control`: 기존 일과 manifest의 `inspect/prepare/status/start/stop`. 밤 시작·마감은 기존 `team_day_control.py`의 승인·기한·세션·영수증 검사를 재사용
- `teamday.step`: 같은 manifest의 접수·실제 착수·진척·검수 결과를 잠금·revision 검사 후 기록하고 기존 `plan.md`의 현재 상태 표시 갱신
- `teamday.checkpoint`: 지원되는 automation scratch API로 현재 상태를 짧게 조회하거나 같은 revision에 부분 병합. 전체 원문·이전 근거는 코드 안에서 보존

## 일과·장기 작업의 공통 절차

1. **조회:** `teamday.control`의 `inspect`로 단계·revision·다음 행동을 읽고 기존 native 경로로 승인·중지·실제 run을 확인합니다. 조회 성공은 업무 완료가 아닙니다.
2. **기획·실행:** SAM이 질문·가설·완료 기준을 확인한 뒤 기존 담당자·세션에 한 번 인계합니다. `teamday.step`의 `accepted`는 접수 영수증만 남깁니다. 실제 run·첫 행동이 확인되면 `started`, 새 진척 근거가 있으면 `progress`를 기록합니다.
3. **검수·이관:** 결과와 기준을 대조해 `completed`를 기록하고 `outcome`을 `completed/partial/blocked`로 구분합니다. 슬롯 종료는 목표 달성이 아닙니다. 낮 조사·실험의 `due_at`은 점검 기준이며 실제 착수·진척·완료 근거는 당일09시부터 기록할 수 있습니다. 단계별 `until`과 야간 시작·낮 마감의 시간 경계는 유지합니다. 미완료·남은 근거·다음 행동을 다음 단계로 넘기며 기한을 늘리지 않습니다.
4. **기록·재진입:** `teamday.checkpoint`로 cursor·현재 검수 상태를 저장합니다. 다음 호출은 같은 기록과 실행 영수증부터 읽습니다. 긴 대화 전체·같은 실패를 반복 조회하지 않습니다.

SAM만 일정 전체의 단계를 기록합니다. 각 담당자는 자신의 산출물·실행 근거·다음 행동을 제출하며 다른 담당자의 단계를 완료 처리하지 않습니다. 실행 ID·원문 근거의 진위와 결과의 품질 판정은 SAM의 검수 책임입니다. 명령은 이를 창작하거나 승인으로 바꾸지 않습니다.

`teamday.control`의 `action:prepare`에 `refresh_sessions:true`를 주면 같은 승인 담당자의 현재 main 세션 연결을 확인합니다. 승인 Active 계획에서 실제 idle·미완료 Goal 없음·해당 계획 시작/종료/재개 영수증 없음이 확인된 대상만 갱신합니다. 실행이나 Goal을 새로 시작하지 않으며, 이미 시작된 대상·미확정 영수증·재개 연결은 보존합니다. 대상별 `session_bindings`와 `command_status`를 확인하고, 일부 차단을 전체 성공으로 보고하지 않습니다. 기본 prepare는 세션 조회 없이 기존 단계표만 준비합니다.

에이전트는 `night-control.json`과 `plan.md`의 현재 상태 영역을 인라인 Python·문자열 치환으로 고치지 않습니다. `teamday.step` 입력은 다음 형식입니다. `event`의 `operation_id`는 실행기가 `command_id`로 주입합니다.

```json
{
  "manifest": "artifacts/team-day-plan-20261202/work/night-control.json",
  "event": {
    "expected_revision": "inspect가 반환한 실제 SHA256",
    "step_id": "experiment",
    "event": "started",
    "run_id": "실제 착수한 기존 실행 ID",
    "observed_at": "실제 첫 행동을 확인한 시간대 포함 시각",
    "evidence": "검수한 원문·산출물 위치와 확인 결과",
    "next_action": "같은 담당자가 할 다음 행동 하나"
  }
}
```

`accepted`에는 `run_id` 대신 실제 `handoff_id`를, `completed`에는 `outcome`을 추가합니다. 오래된 revision/run 결과는 덮어쓰지 않습니다. revision 충돌은 최신 상태를 다시 읽고 같은 의미·같은 command ID로 한 번만 재시도합니다. 입력 내용 자체를 바꾸는 판단은 새 operation입니다. manifest 저장 뒤 표시 갱신만 실패한 경우에도 같은 operation으로 회수하며 새 업무를 보내지 않습니다.

진행 캐시는 `teamday.checkpoint`에 `manifest`, 해당 예약의 `job_id`를 주어 조회합니다. 쓰기는 조회된 `expected_revision`과 `patch`를 함께 넣고 `--apply`를 사용합니다. 허용 patch는 `slack_cursor/slack_cursors/handoff_receipts/work_watch/fingerprint`뿐입니다. 이전 notes·미상 필드는 보존하며, 잘린 응답을 재구성하거나 파일/DB 직접 쓰기로 우회하지 않습니다. 큰 원문은 모델에 출력하지 않습니다.

```bash
python3 scripts/command_runner.py --command teamday.checkpoint \
  --intent-id team-day-plan-20261202 --command-id team-day-plan-20261202:checkpoint-read \
  --args-json '{"manifest":"artifacts/team-day-plan-20261202/work/night-control.json","job_id":"82bca5ad-0b2e-4a31-a0c1-3dd24f23add4"}'
```

실제 당일 plan과 현재 job을 사용합니다. `action`은 `teamday.control`에만 있으며 checkpoint 조회에는 넣지 않습니다. 쓰기 command ID는 검수한 결과 버전마다 정하고 재시도할 때 유지합니다.
checkpoint 쓰기의 `--args-json`에는 `manifest`, `job_id`, `expected_revision`, `patch`만 넣습니다. 내부 함수용 `operation_id`를 추가하지 않습니다. 실행기가 CLI의 `--command-id`를 내부 operation으로 연결합니다.

Windows 지니의 후속 요청은 모든 일과 예약이 중앙 15분 heartbeat의 위 `job_id`에 있는 `handoff_receipts.genie-remote`를 공유합니다. 담당자별 `plan_id/task_id/request_id`로 중복을 확인하며 다른 담당자의 실행은 지니 후속을 막지 않습니다. 전송을 확인한 `message_ts/requested_at`, 실제 응답·착수 시각, `status/next_check_at`을 남기고 15분 안에 오는 다음 기존 15분 예약 시각에 재확인합니다. 전송 응답이 불명확하면 원문 스레드에서 도착 여부부터 확인하며 자동 재전송하지 않습니다.

조회에는 요청 본문·긴 근거를 제외한 담당자별 인계 정보가 포함됩니다. 지니를 우선하여 최대 8명·6KiB만 표시하며, 잘린 경우 `handoff_receipts_truncated`를 반환합니다. 잘린 식별자로 중복·완료를 판정하지 않고 해당 원문을 확인합니다. 이 요약은 새 원장이 아니라 기존 native scratch의 제한된 조회입니다.

같은 계획의 명령은 동시에 쓰지 않으며 다른 계획·dispatcher의 긴 작업은 별도로 진행합니다. 실행 원장 잠금은 영수증을 읽고 쓸 때만 잡습니다. checkpoint의 응답이 유실되면 기존 private receipt 영역에서 같은 요청의 결과를 회수합니다. 다른 요청이 뒤이어 저장된 경우 옛 patch를 최신 revision에 다시 적용하지 않고 `unconfirmed`로 남겨 현재 상태를 다시 검수합니다.

[장기 작업 계획](../ARTIFACT_RULES.md#대형-작업-태스크-계획)의 작은 완료 단위·의존성·실제 근거·변경 이력·다음 행동 하나를 재사용합니다. task-plan의 `pending/active/done/skipped`는 계획 상태이고, schedule_steps의 `pending/running/completed`는 시간표 처리 상태입니다. 둘을 같은 필드로 쓰지 않습니다. 실행 영수증이나 단계 종료만으로 leaf를 done으로 바꾸지 않으며, JSON과 Markdown의 leaf ID·집계는 일치해야 합니다. 자동 확장에는 사용자가 명시한 유효 deadline이 필요하고, 일과에 50~60개 태스크를 일률적으로 강제하지 않습니다.

사용자 알림은 `command_status` 대신 실제 `work_status`와 검수 근거로 작성합니다. `unknown`을 실패나 실행 중으로 단정하지 않고, 담당자·결과·남은 영향·다음 행동만 짧은 한국어로 전합니다. 상세 표현은 기존 [AGENT DAILY 채팅 가이드](../../knowledge-lab/source/openclaw-system/docs/projects/AGENT_DAILY_OPERATIONS_PRD.md#채팅보고인계-가이드)가 소유합니다.

상태 원장은 계속 `INTENTS.yaml` 하나이며, 명령 실행기는 기존 dispatcher를 우회하지 않습니다. `role.fanout`은 네 역할의 공유 계약과 회수 지점을 고정하고, dispatcher/Genie가 네 역할을 실제로 병렬 인계한 뒤 synthesis·Red가 결과를 닫습니다.

10분 주기의 Infinity dispatcher는 OpenClaw automation에서 `scripts/run_registered_dispatcher_cycle.sh`를 통해 `dispatcher.cycle` 등록 명령으로 진입합니다. 이 명령은 canonical `main` checkout과 `origin/main` SHA를 확인하고, 원격 동기화·계획·Genie 인계를 레지스트리·권한·command_id·실행 원장 경계 안에서 수행합니다. bootstrap이나 handoff 검증 실패는 nonzero exit로 OpenClaw 실행 이력에 남습니다. 사용자 상태/완료 알림은 별도 호스트 알림 크론이 담당합니다.
`context.pack.build`는 Knowledge Lab의 정본 builder를 호출합니다. `request`에 원래 요청·제약을 보존하고 `query`에는 작업 대상을 첫 단어로, 이어서 문제의 핵심어를 전달합니다. `query`를 생략한 기존 명령은 요청 전체로 검색합니다. 결과의 `query`, `result_count`, `selected_paths`는 생성 영수증이며, 후속 `trace.execution.record`는 실제 읽은 `wiki_pages`와 `evidence_paths`를 별도로 남깁니다. Pack v4는 초기 필수 문서와 행동 시점별 `conditional_documents`를 구분합니다([형식·읽기 기준](../../knowledge-lab/source/openclaw-system/docs/DOCUMENT_SEARCH_PIPELINE.md#b-context-pack-생성)).
