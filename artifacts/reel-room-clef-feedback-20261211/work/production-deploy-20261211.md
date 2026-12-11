# 릴룸 Clef 피드백 운영 배포 영수증 (2026-12-11)

- 요청: SAM 인계(마스터 배포 승인), 대상 소스 `a7d521c1b7204564c031dfac821a24c8104191e0`만. 새 코드 변경·비용 없음.
- 실행: Windows 지니(Hermes, WSL). 관측 2026-12-11 05:25–05:35 UTC.
- 결과: **배포 완료.** 필수 점검 전부 통과, 차단 조건 해당 없음.

## 배포 전 기준 (롤백)
- Space 원격 선언 `bd724020c3cd3bf601103a9dac8cb4c53627677c` 확인, Deployment revision 94, Pod 1개(oracle-arm-1, 재시작 0).
- 실행 imageID `ghcr.io/shdkej/video-automation@sha256:df8d6a15da7ccd3330b4ef8352fb4ea1ce1c1747bae3f7d5adb51ce2d88a87e0`. GHCR의 `bd72402` 태그도 같은 digest.
- 롤백: `kubectl set image deploy/reel-room app=ghcr.io/shdkej/video-automation@sha256:df8d6a15…a87e0` 후 Space manifest를 bd72402로 되돌려 커밋. 볼륨·`feedback-picks/` 보존. (롤백 리허설은 하지 않음 — 추가 다운타임 회피)

## 필수 점검
- 전체 테스트: a7d521c 깨끗한 worktree에서 **244 passed**.
- 볼륨 쓰기: 운영 Pod(root)에서 studio 볼륨 쓰기·읽기·삭제 확인, 잔여 파일 없음.
- 경고 로그 노출: Dockerfile과 같은 `python -m uvicorn web.app:app`을 비루트로 실행, 피드백 폴더 쓰기 차단 시 `Could not record Clef feedback decision`+traceback이 stderr에 출력, 공용 보드 결정은 200 저장. 운영 이미지에서도 uvicorn 로깅 설정 적용 후 같은 로거 경고가 stderr로 출력.
- 프록시 토큰 헤더 미기록: ingress-nginx 기본 로그 형식(ConfigMap 비어 있음, 스니펫 없음). 고유 가짜 토큰을 담아 인증 없는 API(401)와 `/favicon.ico`(앱 도달)로 요청 → ingress·앱 로그에 요청 줄은 있고 가짜 토큰 문자열 0건.
- 폐기 토큰 기록 무효화: `verified.json` 삭제 시 즉시 조회·기록 0건(로컬 테스트 및 운영 합성 조합으로 확인). 토큰 원문을 알아야 해당 폴더를 특정 가능, 모르면 전체 초기화만 가능. 순서는 Cloudflare 폐기 → 파일 삭제.
- 운영 격리 요건: 소스 README "개인 단일 사용자용, Basic Auth 뒤, 다중 사용자 인가/계정 분리 미제공", Basic Auth 항목 1개. 사람 단위 격리·즉시 폐기 차단은 요구 사항이 아니라고 판단. Basic Auth를 여러 사람이 쓰게 되면 재심사.

## 배포
- Space `16dbcf7ae8927b6fac5d1267882d60370d41f293`: deployment.yaml 이미지 한 줄 + README 복구 기준. server dry-run 통과.
- Argo CD가 정상(Synced/Healthy)이라 수동 apply 없이 Git 동기화로 반영. 결과 기록 커밋 `4683a93d2fc65c046a58fe3576a8090ca19b610a`(README만).
- revision **95**, ready 1/1, 재시작 0, oracle-arm-1, imageID `ghcr.io/shdkej/video-automation@sha256:931b25ac13e72cc4a07e5540095d3611f30fe0849be425f0b7e56b4b230408a0` = GHCR `a7d521c` 태그 digest. CI 48690502872 성공.

## 배포 후 검증 (유료 호출 0)
- 기존 데이터: studio 볼륨의 sqlite 제외 파일 40개 SHA256이 배포 전·후·화면 조회 후 모두 동일. 배포 전에 둔 표식 파일이 새 Pod에서 그대로 읽혀 같은 hostPath 유지 확인 후 삭제.
- 저장/조회: 가짜 계정·토큰 조합의 합성 `verified.json`+과거 날짜 기록을 만들고 12-06 보드를 조회 → 기록 1건, 가점 7, 앞당김 3. 헤더 없는 조회는 0/0/0(기존 순서). 합성 데이터·`feedback-picks/` 폴더 삭제 완료. 사용자 보드에 결정을 쓰는 경로는 실행하지 않음.
- 화면: 같은 운영 Pod를 port-forward로 렌더(브라우저에 Basic Auth 자격이 없어 외부 주소는 미확인, 외부 401은 확인). `?mode=today&day=2026-12-06` 100편 보드 1440/375px 가로 넘침 없음, 스튜디오(프로젝트 7개)·`?mode=cut` 정상.
- 로그: 배포 후 Traceback·피드백 경고·가짜 토큰 0건.

## 미검증
- 실제 Clef 분류·도입부 검토 성공으로 `verified.json`이 생기고, 실제 '제작' 결정이 다음 날 순위에 반영되는 운영 흐름(유료 Clef 호출 및 사용자 보드 쓰기 필요).
- 인증된 외부 주소에서의 화면(자격 증명 미보유), 롤백 리허설, 실사용 성과.

## 역할 검토 (Hermes delegate_task, Codex 경로 아님)
- 1차 `deleg_83a87437`: Planner GO(단일 사용자 전제), Developer GO(이미지 한 줄), Marketer 차단 없음, Operator 조건부 GO(작업 없음 확인·로그 보관·점검표).
- 교차 `deleg_c06cf4d3`: Planner는 세 점검을 배포 전 필수로 정정, Developer는 digest 대조·비루트 재현·고유 가짜 토큰 제안, Marketer는 미검증을 결론 바로 뒤에 둘 것, Operator는 앱 경로 대신 표식 파일·노드 동일성 확인을 제안. 모두 반영.
- 보류(별도 승인): 화면에 토큰 교체·폐기 안내와 반영 꺼짐 표시 추가, verified 만료(TTL).
