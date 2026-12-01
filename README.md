# Infinity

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

`INTENTS.md`와 완료 주석은 과거 형식입니다. 새 상태는 YAML에 기록하며, 개별 Markdown 파일이나 리포트가 상태 원장을 대신하지 않습니다. `archive.files`에는 월별 YAML만 등록합니다. Knowledge Lab에는 선별한 지식만 보관합니다.

## 작업별 읽을 문서

이 README에서 시작하고, 아래에서 현재 작업에 해당하는 문서를 읽습니다. Context Pack이 지정한 필수 문서는 별도로 확인합니다.

| 할 일 | 읽을 문서 | 소유 범위 |
| --- | --- | --- |
| 접수·라우팅·승인 경계 판단 | [KL 운영 계약](../knowledge-lab/source/openclaw-system/docs/INFINITY_OPERATING_RULES.md) | 저장소 간 운영 기준 |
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

`prompt-archive/INFINITY.md`는 초기 설계 참고입니다. 현재 운영은 위 정본을 따릅니다. SAM은 비즈니스실의 접수·승인 경계, CMO는 고객실의 고객·시장 방향, 피오는 제품실의 실행·결과 통합을 맡습니다. 세부 역할은 [OpenClaw 공통 계약](../knowledge-lab/source/openclaw-system/docs/OPENCLAW_COMMON.md)에 둡니다.

## 실행·개발·검증

이 저장소는 원장·Python/Bash 실행기·검증 스크립트를 소유합니다. 웹 화면 소스와 배포는 [Space의 Infinity README](../space/infra-aws-static-sites/sites/infinity/README.md)가 소유합니다. 데이터·외부 의존성은 GitHub 원장, OpenClaw/Pio, Knowledge Lab 검색, S3 버튼 큐, 설정된 알림 채널입니다. 세부 설정은 Dispatcher 문서에서 확인합니다.

저장소 루트에서 상태를 바꾸지 않는 점검부터 실행합니다.

```bash
python3 scripts/check_intents_consistency.py INTENTS.yaml
python3 scripts/validate_intent_trace.py --all
python3 scripts/prepare_dispatch_cycle.py --repo . --json
```

dispatcher 점검은 exit 0만 보지 말고 JSON의 `invalid_state`를 확인합니다. 로컬 접수 전 검증과 원격 확인 순서는 [접수 절차](heartbeat.md#2-inbox를-실행-가능한-요청으로-만든다)를 따릅니다.

명령 실행은 `python3 scripts/command_runner.py plan.json`의 dry-run으로 검토합니다. 적용 명령과 실제 작업·알림 자동화는 [명령 실행](docs/command-execution.md)과 [Dispatcher 구현](docs/dispatcher-implementation.md)을 따릅니다. 코드 변경은 해당 `scripts/test_*.py`를 실행합니다.

검증한 요청 변경만 기본 브랜치에 commit/push하고 원격 SHA를 확인합니다([공통 Git 기준](../prompt-archive/LLM.md#5-운영-기록과-완료-판정)). Archive 검증은 `python3 scripts/verify_archive_remote.py <intent-id>`와 실제 카드·링크 확인까지 필요합니다. 대시보드 배포는 Space의 별도 절차와 승인 범위를 따릅니다.

## 일일 Threads 실험 감독

이 파일럿은 기존 Intent `miniapp-image-tools-20261118-qa-01`의 `experiment_run`을 사용합니다. 현재 승인 일정과 행동 범위는 [KL PRD](../knowledge-lab/source/openclaw-system/docs/projects/AGENT_DAILY_OPERATIONS_PRD.md), 실행 상태와 과거 결과는 해당 Intent 상세가 소유합니다.

`python3 scripts/miniapp_experiment.py snapshot --remote`는 원격 현재 run의 날짜·구간·준비 작업·종료/잠금 영수증을 읽어 인계 가능 여부를 반환합니다. 직접 상태를 쓰거나 작업을 보내지 않습니다. `normalization_proposals`가 있으면 감독이 같은 ID의 실제 근거를 확인해 원장에 반영·push한 뒤 다시 읽습니다. `planned_tasks_only` 구간에서는 시각이 된 사전 등록 작업만 실행하며, 마지막 관측을 우선하고 기한이 임박하면 새 인계를 막습니다.

`pdca_required` run에서는 이전 관측 task의 실제 종료 근거·Check/Act와 다음 Plan의 변경 연결을 추가 검사합니다. `pdca_close_required_windows`와 `pdca_plan_required_window`는 SAM이 원장에 판단을 반영한 뒤 다시 읽을 신호입니다. 관측 업무와 기존 잠금 보호는 그대로 유지합니다. schema와 판정 기준은 KL PRD를 따릅니다.

검증은 `python3 -m unittest discover -s scripts -p 'test_miniapp_experiment.py'`와 원장/단일 trace 검사입니다. 기존 supervisor와 closeout 예약만 사용하며 보고는 native send의 실제 본문·영수증으로 확인합니다. 중단은 두 예약 disable과 run.enabled=false입니다. 설정·테스트 통과와 실제 구간 이행은 별도로 판정합니다.

## 기존 세션의 야간 Goal 제어

SAM이 조정하는 Active 하루 계획의 `dispatcher_excluded: true`는 일반 Pio 배정과 카드 진단으로 인한 dispatcher 호출을 모두 제외합니다. 해당 계획의 승인·시각·현재 실행·결과 회수는 기존 SAM coordinator와 [일과 heartbeat](../knowledge-lab/source/openclaw-system/docs/runtime/SAM_TEAM_DAY_HEARTBEAT.md)가 검수합니다. 검증은 `python3 scripts/test_prepare_dispatch_cycle.py`와 현재 원장의 `prepare_dispatch_cycle.py --repo . --json`에서 해당 부모의 중복 배정이 없는지 대조합니다.

`scripts/team_day_control.py`는 오후 산출물로 확정한 목표를 기존 `agent:<agent_id>:main` 세션에서 시작하고, 지정한 종료 시각 뒤 해당 Goal만 멈춥니다. 기본값은 상태를 쓰지 않는 dry-run입니다. `start`와 `stop`에 `--apply`를 붙여야 변경하며, `status`는 항상 조회만 합니다.

```bash
python3 scripts/team_day_control.py start --manifest /absolute/path/night-control.json
python3 scripts/team_day_control.py start --manifest /absolute/path/night-control.json --apply
python3 scripts/team_day_control.py stop --manifest /absolute/path/night-control.json --apply
python3 scripts/team_day_control.py status --manifest /absolute/path/night-control.json
```

Manifest JSON은 `plan_id`, 시간대가 있는 `start_at`·`end_at`, `approval_source`, `enabled`, `targets`를 가집니다. 각 target은 `agent_id`, 기존 `session_key`·`session_id`, `goal_file`, `source_artifacts` 목록을 지정합니다. 파일 경로는 manifest 디렉터리 기준이며 절대경로도 가능합니다. Goal JSON의 `objective`, `success_criteria`, `scope`, `evidence`에는 비어 있지 않은 문자열 또는 문자열 목록을 씁니다. 목표나 근거 파일이 없으면 해당 항목만 `pending`이며 다른 준비된 업무는 진행합니다.

시작은 현재 Infinity 부모가 `active`·승인 상태이고 manifest가 활성화된 시간 구간에서만 허용합니다. 미완료 Goal이나 실행 중인 세션은 덮어쓰지 않습니다. 전날 완료된 Goal은 같은 세션에서 새 목표로 교체할 수 있습니다. 시작 요청은 `deliver:false`로 보내며 채널 보고는 SAM이 담당합니다. 발행 요청과 Goal ID·세션 ID·run ID 영수증은 기본 `~/.local/state/openclaw/team-day/<plan_id>/`에 잠금과 원자적 쓰기, 파일 권한 `0600`으로 저장합니다. `--state-dir`로 검증 기록을 분리할 수 있습니다. 응답 유실은 같은 요청으로 최대 두 번 재시도하며, 종료 시각 이후에는 시작을 재전송하지 않습니다. 영수증이 불명확하면 소유 Goal을 추정해 중단하지 않습니다.

종료는 저장된 Goal·세션이 일치할 때 pause 후 현재 실행 ID별 abort를 요청하고, 실행이 멈췄는지 다시 조회합니다. 완료 Goal과 다른 Goal은 건드리지 않습니다. 시작이 비활성화돼도 기존 Goal의 마감은 진행합니다. 이 스크립트는 예약·원장 Git 반영·보고 발송을 하지 않으므로 SAM의 기존 운영 예약이 시작·종료 호출과 결과 회수를 담당합니다. JSON 출력의 대상별 상태를 확인해야 하며 exit 0만으로 착수·종료를 판정하지 않습니다. 검증: `python3 -m unittest discover -s scripts -p test_team_day_control.py`.

## 알려진 한계

- 과거 trace에는 삭제된 `INTENTS.md` 참조와 누락 필드가 남아 있습니다. 2026-11-13 문서 정리 전 검사에서 현재 YAML 원장은 통과했지만 전체 trace 검증은 실패했습니다. 과거 증거를 추정해 채우지 않고 실제 원문을 확인할 때 보정합니다.
- 파일·원격 SHA 검증은 실제 화면 검증을 대신하지 않습니다. Report 메타의 표시 한계는 [완료 전달 체크리스트](ARTIFACT_RULES.md#완료-전달-체크리스트-intent--dashboard--skill)에서 확인합니다.
