# Infinity

> **보관됨 (2026-12-14):** 작업 관리는 Linear SAM 팀으로 옮겼습니다. 운영 규칙은 [prompt-archive `skills/custom/infinity`](https://github.com/shdkej/prompt-archive/tree/main/skills/custom/infinity), 주제별 최종본은 [knowledge-lab `source/infinity/final`](https://github.com/shdkej/knowledge-lab/tree/main/source/infinity/final)에 있습니다. 이 저장소는 이력 보관용 읽기 전용입니다.

사용자의 요청을 접수하고, 에이전트의 실행·대기·완료 결과를 추적하는 태스크 관리 도구입니다. 현재 상태는 GitHub `main`의 YAML 원장으로 관리하며, [대시보드](https://infinity.aws.shdkej.com/)에서 확인합니다.

## 사용 흐름

1. **요청:** 원하는 결과와 제약을 전달합니다. SAM이 이미 확인된 맥락을 활용하고, 실행 결과를 바꾸는 불확실성만 질문해 접수합니다.
2. **실행:** 피오가 작업을 진행하고 근거·결과·다음 행동을 같은 Intent에 연결합니다.
3. **판단:** Waiting 카드에서 대기 이유와 필요한 승인·입력을 확인합니다.
4. **결과:** Archive 카드에서 결과 요약, 최종 산출물, Report를 엽니다.

| 상태 | 뜻 | 다음 행동 |
| --- | --- | --- |
| Backlog | 관찰로 모은 검토 후보 | 범위를 선택해 Inbox로 보내거나 거절 |
| Inbox | 접수되어 실행을 기다리는 작업 | 목표·완료 기준·승인 경계를 확인해 착수 |
| Active | 실행 중인 작업 | 현재 증거와 다음 행동 확인 |
| Waiting | 진행 조건이 충족되지 않은 작업 | `waiting_on`과 재개 조건 확인 |
| Archive | 종료 결과와 검증 기록 | 결과 확인, 필요한 후속 작업으로 연결 |

대기 담당은 사용자(`user`), 외부(`external`), 에이전트 재시도(`agent`), 내부 마감 처리(`internal`)로 구분합니다. Active 표시는 실행 세션이 살아 있다는 증거가 아니며, 종료 기록만 남았다고 사용자에게 판단을 돌리지 않습니다.

## 어디서 무엇을 찾나

| 찾는 것 | 정본 |
| --- | --- |
| 현재 태스크·다음 행동 | [`INTENTS.yaml`](INTENTS.yaml)의 `lanes` |
| 완료 목록 | [`intents/archive/`](intents/archive/)의 월별 `YYYY-MM.yaml` |
| 완료 상세·결과 링크 | `intents/archive/{id}.md` |
| 최종 결과물 / 조사·검토 근거 | `artifacts/{id}/final/` / `artifacts/{id}/work/` |
| 실행별 요약 보고 / 인계·검증 이력 | `reports/{id}/` / `data/traces/{id}.json` |
| 승인 대기 / 권한 범위 | [`GATES.md`](GATES.md) / [`PERMISSIONS.md`](PERMISSIONS.md) |

`INTENTS.md`와 완료 주석은 과거 형식입니다. 새 상태는 YAML에 기록하며, 개별 Markdown 파일이나 리포트가 상태 원장을 대신하지 않습니다. `archive.files`에는 월별 YAML만 등록합니다. Infinity는 독립 저장소이며 Knowledge Lab의 submodule pointer를 갱신하지 않습니다. Knowledge Lab에는 선별한 지식만 보관합니다.

## 작업별 읽을 문서

이 README에서 시작하고, 아래에서 현재 작업에 해당하는 문서를 읽습니다. Context Pack의 필수 문서는 필요한 절을 확인하고, `conditional_documents`는 적힌 행동을 시작하기 전에 읽습니다. 접수 중 task-plan을 작성하면 산출물 기준도 그때 적용합니다. 이미 확인한 최신 내용은 재사용합니다.

| 할 일 | 읽을 문서 | 소유 범위 |
| --- | --- | --- |
| 접수·라우팅·승인 경계 판단 | [Infinity 운영 계약](INFINITY_OPERATING_RULES.md) | 저장소 간 운영 기준 |
| 새 Intent 등록·원격 접수 확인 | [infinity-intake-publish](../prompt-archive/skills/custom/infinity-intake-publish/SKILL.md) | 등록 명령·원장 필드·trace·접수 완료 판정 |
| 큐 처리·실행·대기·종료 | [heartbeat.md](heartbeat.md) | 실행 순서 |
| 산출물·task-plan·Report 작성, Archive 구성 | [ARTIFACT_RULES.md](ARTIFACT_RULES.md) | 경로·양식·완료 증거 |
| 에이전트 간 인계 | [AGENT_COLLABORATION.md](AGENT_COLLABORATION.md) | 요청·결과 연결 |
| 대형 작업의 시간·병목 관리 | [EXECUTION_LEARNING_CONTRACT.md](EXECUTION_LEARNING_CONTRACT.md) | 실행 측정·재평가 |
| 참조 이미지 기반 납품 | [VISUAL_DELIVERY_CONTRACT.md](VISUAL_DELIVERY_CONTRACT.md) | 시각 검수 |
| trace 기록 | [Intent trace 계약](docs/intent-trace-contract.md) | 요청·실행·검증 이력 |
| 명령 실행기 사용 | [명령 실행](docs/command-execution.md) | 계획 JSON·등록 명령·dry-run |
| 자동화 점검·개발 | [Dispatcher 구현](docs/dispatcher-implementation.md) | 진입점·잠금·환경변수·실행자 |
| 운영 품질 점검 | [Evaluator](docs/infinity-evaluator.md) | 평가·반복 문제 개선 |

한 규칙은 소유 문서 한 곳에서 수정하고 다른 문서는 링크로 연결합니다. 사건 기록은 해당 실행의 report/artifact에 남깁니다. 새 안내서·누적 교훈 문서·같은 결과의 요약 사본을 늘리지 않습니다. 기존 경로·앵커를 옮길 때는 참조하는 문서와 도구도 함께 확인합니다.

[Prompt Archive의 INFINITY.md](../prompt-archive/INFINITY.md)는 `/infinity` 명령 안내와 설계 배경 참고입니다. 현재 운영은 위 정본을 따릅니다. SAM은 비즈니스실의 접수·승인 경계, CMO는 고객실의 고객·시장 방향, 피오는 제품실의 실행·결과 통합을 맡습니다. 역할 간 인계는 [AGENT DAILY](../knowledge-lab/source/openclaw-system/docs/projects/AGENT_DAILY_OPERATIONS_PRD.md#역할-간-협업과-인계), 공통 행동·승인·Git은 [LLM](../prompt-archive/LLM.md)이 소유합니다.

## 실행·개발·검증

이 저장소는 원장·Python/Bash 실행기·검증 스크립트를 소유합니다. 웹 화면 소스와 배포는 [Space의 Infinity README](../space/infra-aws-static-sites/sites/infinity/README.md)가 소유합니다. 데이터·외부 의존성은 GitHub 원장, OpenClaw/Pio, Knowledge Lab 검색, S3 버튼 큐, 설정된 알림 채널입니다. 세부 설정은 Dispatcher 문서에서 확인합니다.

저장소 루트에서 상태를 바꾸지 않는 점검부터 실행합니다.

```bash
python3 scripts/check_intents_consistency.py INTENTS.yaml
python3 scripts/validate_intent_trace.py --all
python3 scripts/prepare_dispatch_cycle.py --repo . --json
```

원장 검사는 YAML 중복 키를 오류로 처리하며, heartbeat가 읽는 정본에도 같은 엄격한 파싱 기준을 적용합니다.

dispatcher 점검은 exit 0만 보지 말고 JSON의 `invalid_state`를 확인합니다. 로컬 접수 전 검증과 원격 확인 순서는 [접수 절차](heartbeat.md#2-inbox를-실행-가능한-요청으로-만든다)를 따릅니다.

명령 실행은 `python3 scripts/command_runner.py plan.json`의 dry-run으로 검토합니다. 적용 명령과 실제 작업·알림 자동화는 [명령 실행](docs/command-execution.md)과 [Dispatcher 구현](docs/dispatcher-implementation.md)을 따릅니다. 코드 변경은 해당 `scripts/test_*.py`를 실행합니다.

검증한 요청 변경만 기본 브랜치에 commit/push하고 원격 SHA를 확인합니다([공통 Git 기준](../prompt-archive/LLM.md#5-운영-기록과-완료-판정)). Archive 검증은 `python3 scripts/verify_archive_remote.py <intent-id>`와 실제 카드·링크 확인까지 필요합니다. 대시보드 배포는 Space의 별도 절차와 승인 범위를 따릅니다.

## 일일 Threads 실험 감독

이 파일럿은 기존 Intent `miniapp-image-tools-20261118-qa-01`의 `experiment_run`을 사용합니다. 현재 승인 일정과 행동 범위는 [KL PRD](../knowledge-lab/source/openclaw-system/docs/projects/AGENT_DAILY_OPERATIONS_PRD.md), 실행 상태와 과거 결과는 해당 Intent 상세가 소유합니다.

`python3 scripts/miniapp_experiment.py snapshot --remote`는 원격 현재 run의 날짜·구간·준비 작업·종료/잠금 영수증을 읽어 인계 가능 여부를 반환합니다. 직접 상태를 쓰거나 작업을 보내지 않습니다. `normalization_proposals`가 있으면 감독이 같은 ID의 실제 근거를 확인해 원장에 반영·push한 뒤 다시 읽습니다. `planned_tasks_only` 구간에서는 시각이 된 사전 등록 작업만 실행하며, 마지막 관측을 우선하고 기한이 임박하면 새 인계를 막습니다.

`pdca_required` run에서는 이전 관측 task의 실제 종료 근거·Check/Act와 다음 Plan의 변경 연결을 추가 검사합니다. `pdca_close_required_windows`와 `pdca_plan_required_window`는 SAM이 원장에 판단을 반영한 뒤 다시 읽을 신호입니다. 관측 업무와 기존 잠금 보호는 그대로 유지합니다. schema와 판정 기준은 KL PRD를 따릅니다.

검증은 `python3 -m unittest discover -s scripts -p 'test_miniapp_experiment.py'`와 원장/단일 trace 검사입니다. 기존 supervisor와 closeout 예약만 사용하며 보고는 native send의 실제 본문·영수증으로 확인합니다. 중단은 두 예약 disable과 run.enabled=false입니다. 설정·테스트 통과와 실제 구간 이행은 별도로 판정합니다.

## 기존 세션의 야간 Goal 제어

에이전트는 [공통 명령 실행](docs/command-execution.md#일과장기-작업의-공통-절차)의 `teamday.control/step/checkpoint`를 호출합니다. 기존 `scripts/team_day_control.py`는 단계표와 기존 `agent:<agent_id>:main`의 야간 Goal 시작·재개·종료를 구현하며, 이미 등록된 시작·종료 예약과 호환됩니다. SAM은 승인·기획·검수와 전체 단계 기록을 맡습니다. 각 담당자는 자신의 원문 산출물을 보존하고 일정 파일을 직접 수정하지 않습니다. 날짜별 부모의 `dispatcher_excluded: true`는 일반 dispatcher의 중복 배정을 막습니다. 전체 일과와 감독은 [일과 heartbeat](../knowledge-lab/source/openclaw-system/docs/runtime/SAM_TEAM_DAY_HEARTBEAT.md)가 소유합니다.

| 순서 | 담당 절차 | 완료 조건 |
| --- | --- | --- |
| 1. 당일 준비 | SAM이 승인 원장·manifest를 확인한 뒤 `teamday.control(action:prepare) --apply` 실행 | `schedule_steps` 생성. 승인·Goal·예약은 생성하지 않음 |
| 2. 오후 기획·검수 | 기존 담당자의 조사·실험 결과로 Goal 작성, SAM이 완료 기준·범위·근거 검수 | 검수 대상 파일의 SHA와 검수 시각을 `goal_review`에 기록 |
| 3. 야간 시작 | 예약이 `teamday.control(action:start) --apply` 호출 | 활성 승인·허용 시간·주간 중지·검수 상태를 확인하고 실제 Goal/run 영수증 저장 |
| 4. 마감 | 예약이 `teamday.control(action:stop) --apply` 호출 | 소유 Goal pause, 실행 ID별 abort, 정지 재조회. 시작 계약이 미준비여도 마감은 수행 |
| 5. 익일 검수·계승 | SAM이 결과를 회수하고 이어갈 같은 Goal의 실제 영수증 연결 | 다음 날짜에 `resume_goal_id`와 `resume_receipt_file` 지정. 목적 변경은 이 재개 경로로 처리하지 않음 |

```bash
python3 scripts/command_runner.py --command teamday.control \
  --intent-id team-day-plan-20261202 --command-id team-day-plan-20261202:inspect \
  --args-json '{"manifest":"artifacts/team-day-plan-20261202/work/night-control.json","action":"inspect"}'
```

실제 plan ID·manifest를 사용합니다. 같은 형식의 `action`에 `prepare/start/stop/status`를 지정하며 변경은 `--apply`를 붙입니다. 기본값은 dry-run이고 `inspect/status`는 조회만 합니다. `prepare`는 manifest의 시간대를 사용해 다음 단계표를 만듭니다. 각 단계는 `id`, `due_at`, `until`, `kind`, `status`를 가집니다. 같은 `id`·`due_at`의 상태·영수증은 보존하고, 새 단계만 `pending`으로 둡니다. 시각이 됐다는 이유로 승인이나 완료 상태를 만들지 않습니다.

| 단계 ID | 시작 → 처리 상한 | 종류 |
| --- | --- | --- |
| `morning_plan` | 09:00 → 10:00 | prepare |
| `market_research` | 10:00 → 13:00 | work |
| `experiment` | 13:00 → 16:00 | work |
| `night_plan` | 16:00 → 17:55 | prepare |
| `readiness` | 17:55 → `start_at` | prepare |
| `day_close` | 18:00 → `start_at` | review |
| `night_start` | `start_at` → `end_at` | work |
| `night_check` | `start_at`+5분 → `end_at` | review |
| `night_stop` | `end_at` → `review_at`+50분 | review |
| `morning_review` | `review_at` → `review_at`+50분 | review |

`review_at`이 없으면 `morning_review`를 생략하고 `night_stop.until`은 `end_at`+50분입니다. 처리 상한은 늦은 결과 회수 기한이며 작업 종료 시각을 연장하지 않습니다. 단계표는 실행 상태의 정본이고 실제 예약 생성·SAM 인계는 기존 운영 경로가 맡습니다.

Manifest는 `plan_id`, 시간대가 있는 `start_at`·`end_at`, `approval_source`, `enabled`, `targets`를 갖습니다. 각 target은 기존 `agent_id`·`session_key`·`session_id`, `goal_file`, `source_artifacts`를 지정합니다. Goal의 `objective`, `success_criteria`, `scope`, `evidence`는 비어 있지 않은 문자열 또는 문자열 목록이어야 합니다. Goal·근거 경로는 manifest 기준이며 절대경로도 허용합니다.

시작 조건은 최초 제출과 매 재시도 직전에 확인합니다.

- Infinity 부모의 직접 `status`가 `active`이고 `daily_plan.approval_status`가 `approved`, `approved_night`, `approved_day_and_night` 중 하나여야 합니다. 다른 하위 메타데이터의 동명 필드는 승인 판단에 섞지 않습니다.
- 주간 계획은 `weekly_focus_required: true`와 저장소 기준 상대경로 `weekly_focus`를 지정합니다. 주간 정본의 활성 상태·동일 scope의 `latest_stop_state: not_stopped`·최종 실행 기한을 확인합니다. 직접 지시라는 승인 종류만으로 주간 계획을 추정하지 않습니다.
- `require_goal_review: true`이면 target의 `goal_review`에 `status: ready`, 시간대가 있는 `reviewed_at`, 실제 Goal 파일 바이트의 `goal_sha256`이 있어야 합니다. 미래 검수 시각·파일 변경·예전 계약의 재전송은 거절합니다. 기존 일반 manifest는 이 선택 필드 없이 호환됩니다.
- 미완료 Goal·실행 중 세션은 덮어쓰지 않습니다. 목표·근거 미준비는 대상별 `pending`, 승인·검수 실패는 `blocked`로 반환하며 다른 준비된 대상은 계속 처리합니다.

`start --apply`의 `pending`·`blocked`도 exit 1입니다. 호출자는 JSON의 대상별 상태와 실제 `started`·`resumed` 영수증을 회수해야 합니다. exit 0이나 예약 접수만으로 실행 완료를 판정하지 않습니다. 스크립트는 원장 Git 반영·보고 발송·예약 생성을 수행하지 않습니다.

영수증은 기본 `~/.local/state/openclaw/team-day/<plan_id>/`에 잠금·원자적 쓰기·파일 권한 `0600`으로 저장합니다. `--state-dir`은 테스트용 기록 격리에 사용합니다. 동일 요청 재시도는 최대 두 번이며, 기한 뒤 시작·재개를 재전송하지 않습니다. 시작은 `deliver:false`로 보내고 채널 보고는 SAM이 담당합니다.

익일 재개는 이전 controller의 같은 세션·Goal·목적, 마감 pause 응답, `stop_verified.stopped:true`, 변경되지 않은 현재 pause 시각·이유, 남은 예산을 모두 확인합니다. native `sessions.goal.update(action:resume)`에 날짜별 operation과 당일 계약을 보내고 같은 Goal의 새로운 run ID를 저장합니다. 두 pause 응답이 유실됐으면 같은 operation의 실제 영수증을 회수하여 다음 날짜에도 계승합니다. 사용자 중지·무관 Goal·완료·한도 상태를 자동 재개하지 않습니다.

재개 응답 유실 시에는 기존 소유 근거·고유 native note·현재 실행 ID를 대조한 `observed_resume_ownership`으로 마감을 수행할 수 있습니다. 이를 가짜 시작 영수증으로 바꾸지 않습니다. 새 Goal 시작의 응답이 끝내 유실된 경우에는 이 추정 복구를 적용하지 않습니다. 이미 종료를 검증한 날짜의 재호출은 `already_stopped`이며 이후 날짜의 실행을 끊지 않습니다. native API는 목적 revision의 원자적 비교를 제공하지 않으므로 SAM은 같은 Goal의 동시 수정을 피해야 합니다.

검증은 `python3 -m unittest discover -s scripts -p 'test_team_day*.py'`, `python3 -m unittest discover -s scripts -p 'test_command_runner.py'`와 전체 `test_*.py` 테스트입니다. 동시 기록·동일 ID의 입력 충돌·응답 유실·오래된 실행·마감·부분 저장 복구·큰 진행 기록의 보존을 확인합니다. mock 검증과 미래 운영의 실제 착수·마감은 구분합니다.

## 알려진 한계

- 과거 trace에는 삭제된 `INTENTS.md` 참조와 누락 필드가 남아 있습니다. 2026-11-13 문서 정리 전 검사에서 현재 YAML 원장은 통과했지만 전체 trace 검증은 실패했습니다. 과거 증거를 추정해 채우지 않고 실제 원문을 확인할 때 보정합니다.
- 파일·원격 SHA 검증은 실제 화면 검증을 대신하지 않습니다. Report 메타의 표시 한계는 [완료 전달 체크리스트](ARTIFACT_RULES.md#완료-전달-체크리스트-intent--dashboard--skill)에서 확인합니다.
