# WSL 원본 ↔ Infinity 원격 바이트 대조 (2026-12-01)

- 비교 대상 원격 커밋: `76720934591a537f169af3ce00b667d9dcfefedc` (`origin/main`에서 당시 확인). 변경 기준: `6487e8978c71808324416c6ae3838c1f8a668b4a`. **변경 경로 12개 중 로컬 원본과 1:1 대조 가능한 것은 9개**(MD 1, PNG 7, 최초 receipt 1)이며, 나머지 3개는 그 원본을 인덱싱하기 위해 수정한 Infinity 문서다. 뒤따르는 SAM 커밋은 이 시점의 비교 커밋에 포함하지 않는다.
- 로컬 원본: `/home/sam/workspace/outputs/managed/2026-12-01/teamday-genie/`. 대상 사본: `artifacts/team-day-plan-20261201/work/genie-public-navigation/`. `git show <commit>:<path>`에서 읽은 Git tree 바이트와 WSL 원본 바이트를 `sha256`으로 각각 계산했고 **9/9 동일**했다. PNG 7개는 시그니처 확인, 커밋에서 모두 `100644` 모드 확인. 이 비교는 공개 페이지의 현재 상태를 재조사한 것이 아니다.

| 원본명 | 원본 SHA-256 = 해당 커밋의 사본 SHA-256 |
| --- | --- |
| `.managed-output.json` | `841fb9e2693162d0f8702feea35786b58d72477a1d8edc71cfae65a0dbcd8608` |
| `bizinfo-agency-direct.png` | `c0abc171bf91ccc07fab4f86e6f806998d65d598d1f829fef1d7118c8d8d6ea6` |
| `bizinfo-agency.png` | `f886ca78a008bed491dd7e162af8bfb9f6c52702f3ea5171c6a68a208384c728` |
| `bizinfo-detail.png` | `35fe275273f43d655e3b6ba01bdcdb28c30ac99c610647a1d5655dd42a4356a0` |
| `bizinfo-search.png` | `438de4be38ab183be3e1fb815cfdce53fe39c594071edaadef354f593a0b8f11` |
| `kstartup-agency.png` | `f28e9e3d19f1e4380975b1068389800552a4bd37ebf811dd60d0edaa32b7f1ed` |
| `kstartup-detail.png` | `e69e36f7a7c15d9b20624c1fddc4571b987a6d4a2ab7dc97af564c82141959f3` |
| `kstartup-search.png` | `ee55b407eebefc0c441422feea3b815b49d5b381fc6d410662ce5a532dbff437` |
| `source-navigation-evidence.md` | `efd0cb459cfcb01217b73a153605aabf186781ef2eed5068e3c81d466b58b977` |

원본이 없는 인덱스 변경 3개는 `INTENTS.yaml` SHA-256 `1dd6c9955f31ddc6bc99eba8ec2226fe7e90ca3bfe5c743b01ff5c1b3f6b7cd2`, `artifacts/team-day-plan-20261201/work/plan.md` SHA-256 `a466d6fab1a13eed797e8f34a3b0cb0bd8f9096ed1dfe87923a69302c9cf21b5`, `intents/active/team-day-plan-20261201.md` SHA-256 `ecb9fba2dae513d657d2f127c8770811950245f2e6bb336a8b2c682423711dea`이다. 모두 위 고정 커밋의 값이며 후속 커밋 값과 혼동하지 않는다.

재현 명령(읽기 전용; 이 WSL에서만 로컬 원본 접근 가능). 원격 `main`은 후속 커밋으로 진행할 수 있으므로 현재 HEAD와 다르더라도 아래 **고정 H의 tree**를 비교한다.

```bash
cd /home/sam/workspace/infinity
git diff --name-only 6487e8978c71808324416c6ae3838c1f8a668b4a 76720934591a537f169af3ce00b667d9dcfefedc
git ls-remote origin refs/heads/main
/usr/bin/python3 - <<'PY'
import pathlib, hashlib, subprocess
r=pathlib.Path('/home/sam/workspace/infinity')
s=pathlib.Path('/home/sam/workspace/outputs/managed/2026-12-01/teamday-genie')
h='76720934591a537f169af3ce00b667d9dcfefedc'
d='artifacts/team-day-plan-20261201/work/genie-public-navigation'
names=['.managed-output.json','source-navigation-evidence.md']+sorted(p.name for p in s.glob('*.png'))
assert len(names)==9
for n in names:
    original=(s/n).read_bytes()
    remote=subprocess.check_output(['git','show',f'{h}:{d}/{n}'],cwd=r)
    a,b=hashlib.sha256(original).hexdigest(),hashlib.sha256(remote).hexdigest()
    print(n,a,b,'MATCH' if a==b else 'MISMATCH')
    assert a==b
PY
```

**분리된 상태:** 이 manifest는 Infinity 원격 바이트 보존과 WSL 원본의 대조이지 SAM의 독립 원본 접근, Knowledge Lab 취합·검수 receipt, 별도 Windows 원격 실행 귀속이나 실제 고객 효과의 증거가 아니다. 최초 `.managed-output.json`은 `review_status: pending_SAM_review` 및 `remote_preservation: not_verified`의 당시 스냅샷이고, KL 취합기에 필요한 `task_id`·`revision`·`status: completed`와 안전 보호용 `protect: true`는 **현재 원본에 없다**. 따라서 이 상태로 `--prepare`를 실행해도 해당 결과는 후보에 들어오지 않는다. 이 파일을 보호 상태라고 기술할 때는 *미검수·미취합이라 정리 대상 아님*이라는 뜻이며 실제 `protect` 필드가 이미 존재한다는 뜻이 아니다. KL `source/openclaw-system/data/agent-daily-results/2026-12-01.md`의 이 결과에 대한 PASS/remote receipt는 아직 확인되지 않았다. 원본·캡처를 이동·삭제하지 않는다.
