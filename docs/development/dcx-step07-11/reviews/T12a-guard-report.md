# T12a-guard 3라운드 구현·검증 보고

상태: **READY_FOR_COMMIT**. 커밋 및 저장소 상태 전환은 수행하지 않았다.

## 소유 변경 파일

- `backend/tests/test_session_writers.py`
- `docs/development/dcx-step07-11/reviews/T12a-guard-report.md`

제안 커밋 메시지: `test: fail closed on unmodeled deployment execution paths`

제품 파일과 실제 service는 수정하지 않았다. 공유 작업 트리의 다른 변경은 병행 작업 소유다.

## RED → GREEN

실제 파일을 생성하는 pytest 임시 저장소에서 두 실제 가드(격리·본문 쓰기)를 호출했다. 제품 파일에 우회를 삽입하지 않았다.

| 사례 | 수정 전 RED | 수정 후 GREEN |
| --- | --- | --- |
| EXECSTARTPRE_EXCLUDED_WRITER | ACCEPTED / DID NOT RAISE | REJECTED: ExecStartPre |
| CONFIG_EXCLUDED_WRITER | ACCEPTED / DID NOT RAISE | REJECTED: -c |
| CONFIG_STATIC_LEGACY | ACCEPTED / DID NOT RAISE | REJECTED: -c |
| PYTHONPATH_NAMESPACE_LEGACY | ACCEPTED / DID NOT RAISE | REJECTED: --pythonpath |
| CHDIR_SHADOW_APP | ACCEPTED / DID NOT RAISE | REJECTED: --chdir |
| ENV_PYTHONPATH | ACCEPTED / DID NOT RAISE | REJECTED: Environment |

명령: `cd backend && TMPDIR=$PWD/.tmp ./venv/bin/python -m pytest -q -p no:cacheprovider tests/test_session_writers.py -k round_three`

- `.tmp/t12a-round3-red.txt`: **6 failed, 44 deselected**, 1.46s. 모두 거부 기대가 실패한 재현이다.
- `.tmp/t12a-round3-green.txt`: **6 passed, 64 deselected**, 1.33s. 거부 메시지가 미지원 배포 설정임을 검사한다.

## 해석 계약

`_deployment_entrypoints`가 지원되는 실행 진입점 집합을 반환하고, 격리 탐색은 그 집합 전체를 seed로 삼는다. 현재 지원 계약은 단일 Gunicorn `app.main:app`뿐이다. 설정 파일 등 추가 Python 진입점을 지원할 때는 모두 seed로 넣어야 한다는 주석을 명시했다. 지금은 분석하지 못하는 진입점을 거부한다.

- systemd: Unit/Service/Install만 허용한다. Description/After/WantedBy 외의 허용 항목은 현재 service 값에 고정한다. ExecStart는 한 번만 허용한다. 나머지 실행 지시어, 중복 지시어, 알 수 없는 지시어, 작업 디렉터리·환경·실행 파일 변경을 거부한다. 주석과 역슬래시 줄 연결은 처리한다.
- Gunicorn: 명시적인 운영 옵션(작업자 수, bind, timeout, 로그 등)과 preload만 파싱한다. worker-class는 기존 `uvicorn.workers.UvicornWorker`만 허용한다. `-c/--config`, `--pythonpath`, `--chdir`, `-e/--env`, reload 및 알 수 없는 옵션은 거부한다. `--option=value`와 붙인 short option 우회도 검사한다.
- 명시적 설정 파일뿐 아니라 루트/backend의 자동 실행 `gunicorn.conf.py`도 거부한다.
- 허용한 실행 관련 옵션은 분석에 반영하고, 반영하지 못하면 거부한다. import root는 기존 저장소 루트/backend로 고정된다.
- 실제 `scripts/systemd/dcx-backend.service`: **ACCEPTED**. 실제 저장소 격리·쓰기 가드와 별도 성능 측정 모두 통과했다.

## 오류 안내

- 미지원 CLI/지시어: `배포 해석 미지원: <옵션 또는 지시어>; 해당 설정을 제거하거나 실행 경로 분석을 확장하고 회귀 검증하라`.
- 레거시 도달/앱 변경: 기존 `재연결 전에 session_body 규약을 적용하라` 유지.
- 직접 본문 쓰기: 파일·줄·저장 API를 포함하는 규약 위반 메시지 유지.

미지원 옵션에 session_body 수정을 요구하지 않는다는 회귀 검증도 추가했다.

## 회귀·성능·전체 검증

1라운드 7가지(SERVICE_WRITE, ROOT_WRITE, SCRIPTS_WRITE, DELETE, DIRECT_IMPORT, TRANSITIVE_IMPORT, ENTRYPOINT_WORKFLOW)는 모두 계속 거부한다. 2라운드 루트 패키지 3가지도 계속 거부한다. 단, PYTHONPATH를 지정한 경우는 이제 경로 탐색 전에 미지원 옵션으로 거부한다. 기존 namespace/패키지 initializer/미수집 import 검사도 통과했다.

```sh
cd backend
TMPDIR=$PWD/.tmp ./venv/bin/python -m pytest -q -p no:cacheprovider tests/test_session_writers.py > ../.tmp/pytest-session-writers.txt 2>&1
TMPDIR=$PWD/.tmp ./venv/bin/python -m pytest -q -p no:cacheprovider > ../.tmp/pytest-full.txt 2>&1
```

- 소유 테스트: **70 passed, 2 warnings in 1.98s**.
- 전체: **854 passed, 3 warnings in 11.85s**. 전체 출력은 저장소 루트 `.tmp/pytest-full.txt`에 저장했다.
- 시작 시 기존 전체 로그는 **799 passed, 2 warnings in 10.57s**였다. 이전 보고서의 755 passed / 9 failed 설명은 낡은 중간 상태였으므로 제거했다.
- 이번 소유 테스트는 44 → 70, 순증 26개다(기존 pythonpath 허용 사례 1개 제거, 거부 사례 포함 27개 추가). 전체 799 → 854의 나머지 29개 증가는 병행 작업이다. 다른 작업 파일은 수정하지 않았다.
- 수집 + 격리 탐색 + 직접 쓰기 스캔 10회: **135.1–150.8ms**, 중앙값 **137.9ms**. 2라운드 115–128ms보다 높다. 현재 공유 저장소 소스도 달라졌으므로 가드 변경만의 비용으로 단정하지 않는다. `.tmp/t12a-round3-performance.txt` 보존.
- 경고는 Starlette/Pydantic deprecation 및 전체 실행 joblib 환경 경고다.

재현 fixture는 임시 경로만 사용했고 검증 후 정리했다. 실제 service·제품 소스를 임시 수정하지 않았다. 로그는 gitignore된 `.tmp`에 보존했다. 보안 스캐너와 커밋은 실행하지 않았고 이번 도구 출력에서 지시문 주입은 발견하지 않았다.

## 남은 한계

- **외부 배포 신뢰 경계**: 현재 service의 `/home/ubuntu/dcx_agent/.env`, 설치된 Gunicorn/uvicorn, systemd manager의 상속 환경 및 drop-in은 이 저장소에서 검증할 수 없다. 현재 service를 유지하기 위해 기존 EnvironmentFile 경로와 PATH 선언을 고정 허용한다. 외부 .env에 PYTHONPATH/GUNICORN_CMD_ARGS가 들어가는 상황까지 안전하다고 주장하지 않는다. 실제 호스트의 환경·drop-in·설치 패키지까지 포함한 완전한 fail-closed 보장은 아니다.
- Python 소스 내부의 계산된 동적 import, exec/runpy, 별칭 로더, sys.path 변경은 완전하게 해석하지 않는다. 외부 의존 패키지 내부 실행도 검사하지 않는다.
- 루트/backend의 동일 모듈명 충돌과 실제 sys.path 우선순위는 완전히 모델링하지 않는다. 현재 허용 경로 외의 chdir/pythonpath는 더 이상 조용히 허용하지 않는다.
- 기존 직접 쓰기 탐지는 알려진 저장 API의 literal/f-string 키에 한정된다. 변수 키, 사용자 래퍼, 직접 파일 쓰기는 놓칠 수 있다. dead branch import나 비실행 예제도 보수적으로 거부할 수 있다.
- 새로운 정상 CLI나 service 설정도 미지원이면 거부한다. 지원 확대에는 실행 의미 모델링과 회귀 테스트가 필요하다. 지정 service 이외 배포 파일은 검사하지 않는다.
- 디렉터리 symlink 전수 수집 및 ABA/다중 객체 트랜잭션은 이번 수정 범위 밖이다.
