# T12a-guard 2라운드 구현·검증 보고

상태: **READY_FOR_COMMIT**. 커밋 및 저장소 상태 전환은 수행하지 않았다.

## 정확한 변경 파일

- `backend/tests/test_session_writers.py`
- `docs/development/dcx-step07-11/reviews/T12a-guard-report.md`

제안 커밋 메시지: `test: collect root Python packages and parse guard entrypoint options`

작업 시작 시 `git status --short`는 비어 있었다. 서비스·라우터·스키마·프롬프트·프런트·`workflow.py`를 수정하지 않았다. 이전 라운드 변경은 이미 기준 상태에 포함되어 있으며 이번 변경 목록에 포함하지 않는다.

## 수정 전 RED

실제 파일을 가진 pytest `tmp_path` 저장소를 만들고 기존 `_production_sources`와 격리/쓰기 가드를 그대로 호출했다. 운영 진입점, 루트 `workflow.py`, `backend/app/main.py`, 새 루트 `review_bridge/__init__.py`를 생성했다. 메모리 AST만 덧붙이는 검사가 아니므로 수집 누락 자체를 재현한다. T12b와 충돌하지 않도록 실제 제품 파일은 임시 수정하지 않았다.

재현 내용:

1. main의 `import review_bridge` → 루트 패키지의 `import workflow`.
2. 위 경로에 `ExecStart=gunicorn app.main:app --pythonpath /home/ubuntu/dcx_agent` 적용.
3. 루트 패키지에 `s3.save_json(f"sessions/{sid}/session.json", {})` 삽입.
4. `ExecStart=gunicorn --workers 2 app.main:app` 적용.

명령: `cd backend && TMPDIR=$PWD/.tmp ./venv/bin/python -m pytest -q -p no:cacheprovider tests/test_session_writers.py -k 'root_package or options_before_app'`

수정 전 전체 출력: `.tmp/t12a-round2-red.txt`.

```text
ROOT_PACKAGE_TRANSITIVE:     Failed: DID NOT RAISE AssertionError
ROOT_PACKAGE_WITH_PYTHONPATH: Failed: DID NOT RAISE AssertionError
ROOT_PACKAGE_WRITER:         Failed: DID NOT RAISE AssertionError
OPTIONS_BEFORE_APP: AssertionError: 운영 진입점 변경: [['gunicorn', '--workers', '2', 'app.main:app']]
4 failed, 21 deselected, 2 warnings in 2.01s
```

앞의 세 실패는 **위반을 거부해야 한다는 회귀 테스트가 실패**한 것이며, 기존 가드는 위반을 허용했다. 마지막 실패는 정상 진입점 거짓 양성이다.

## 수정 후 GREEN

동일 네 테스트, 동일 명령의 출력: `.tmp/t12a-round2-green.txt`.

```text
4 passed, 21 deselected, 2 warnings in 1.57s
```

추가로 현재 파일에서 실제 가드 정의를 읽어 독립 임시 저장소에 적용한 진단 출력 (`.tmp/t12a-round2-diagnostics.txt`):

```text
ROOT_PACKAGE_TRANSITIVE: REJECTED
레거시 도달 경로: app.main -> review_bridge -> workflow; 재연결 전에 session_body 규약을 적용하라
ROOT_PACKAGE_WITH_PYTHONPATH: REJECTED
레거시 도달 경로: app.main -> review_bridge -> workflow; 재연결 전에 session_body 규약을 적용하라
ROOT_PACKAGE_WRITER: REJECTED
session_body 규약 밖 직접 본문 쓰기:
review_bridge/__init__.py:1: save_json
OPTIONS_BEFORE_APP: ACCEPTED
```

## 수집 범위와 미수집 import

- 저장소 루트부터 재귀적으로 모든 `.py`를 수집한다. Git 추적 여부나 `__init__.py` 존재 여부에 의존하지 않는다. 새 루트 패키지, namespace 패키지, 중첩 디렉터리, docs/resources/frontend의 Python도 검사한다.
- fixture·경쟁 주입을 위한 **정확한 `backend/tests` 경로 제외 및 기존 의도 주석을 유지**했다. 다른 곳의 `tests` 디렉터리는 제외하지 않는다.
- 어느 깊이에서든 정확히 `venv`, `.venv`, `node_modules`, `__pycache__`, `.tmp`, `.git`, `.pytest_cache`, `.mypy_cache`, `.ruff_cache`인 디렉터리만 추가 제외한다. 모든 숨김 디렉터리나 모든 ignored 파일을 제외하지 않는다.
- import 후보 및 각 부모 경로를 저장소 루트와 `backend` import root에서 확인한다. 대응 `.py` 또는 `__init__.py`가 실제로 존재하면서 수집 목록에 없으면 `미수집 로컬 import`로 실패한다. 제외된 `backend/tests`를 운영 코드에서 import하는 경우에도 실패한다.
- `from package import attribute`를 모듈 누락으로 오인하지 않도록 대응 로컬 Python 파일이 없는 이름은 외부 모듈/속성 후보로 남긴다. namespace 디렉터리는 실행할 초기화 파일이 없으므로 존재 자체만으로 실패시키지 않고 하위 모듈을 추적한다.
- 기존 직접 본문 변경 탐지 및 `workflow.py`의 조건부 격리 예외는 유지한다.

Gunicorn 명령은 `shlex`와 명시적 `argparse` 옵션 목록으로 앱 positional 인자를 식별한다. 현재 배포 옵션, `--pythonpath`, `--workers 2`, `--workers=2`, `-w2`, 지원되는 값 없는 플래그를 처리한다. 앱 앞뒤 옵션, 역슬래시 줄바꿈, 주석 처리된 `ExecStart`를 검증했다. 알 수 없는 옵션·누락된 값·추가 앱 인자·바뀐 진입점은 거부한다.

## 회귀 및 전체 검증

기존 21개 테스트를 삭제하지 않고 23개를 추가했다. 첫 라운드의 `SERVICE_WRITE / ROOT_WRITE / SCRIPTS_WRITE / DELETE / DIRECT_IMPORT / TRANSITIVE_IMPORT / ENTRYPOINT_WORKFLOW`를 디스크 fixture로 각각 다시 검증했다. 모두 위반을 거부한다. namespace 패키지 재연결, 제외되거나 의도적으로 수집 목록에서 빠진 로컬 import, 수집 제외 경계 및 Gunicorn 구문도 검사한다.

기존 읽기 7곳은 변경하지 않았다: `training.py:52`, `evidence.py:210`, `embedding.py:32`, `known_baseline.py:80`, `routers/sessions.py:104`, `:117`, `:148`. 실제 저장소 전체 쓰기 가드가 이 파일들을 수집한 상태로 통과한다.

```sh
cd backend
TMPDIR=$PWD/.tmp ./venv/bin/python -m pytest -q -p no:cacheprovider tests/test_session_writers.py > ../.tmp/pytest-session-writers.txt 2>&1
TMPDIR=$PWD/.tmp ./venv/bin/python -m pytest -q -p no:cacheprovider > ../.tmp/pytest-full.txt 2>&1
```

- 소유 테스트: **44 passed**, 종료 코드 0. 전체 출력 `.tmp/pytest-session-writers.txt`.
- 첫 전체 실행: **754 passed, 3 warnings in 11.08s**, 종료 코드 0 (터미널 출력 확인). 기준 731개에 이번 23개 추가와 일치한다.
- 최신 전체 실행: **755 passed, 9 failed, 3 warnings in 11.12s**, 종료 코드 1. 전체 원문은 요청한 저장소 루트 **`.tmp/pytest-full.txt`**에 보존했다. 첫 실행 후 새로 나타난 `backend/tests/test_session_consumption.py`가 테스트 10개를 추가했으며, 9개 실패는 모두 이 병행 작업 파일에서 발생했다.
- 실패 근거: `app.services.session_config` 모듈 부재 3건, 필수 constants 인자 TypeError 미발생 5건, `/train` 클라이언트 override가 기대한 422 대신 200 반환 1건. 이번 가드 소유 파일의 실패는 없다. 다른 작업 파일은 수정·삭제하지 않았다.
- 병행 작업 테스트만 제외해 확인하려 했으나 실행 도중 서비스·라우터·스키마·프롬프트와 기존 테스트도 변경됐다. 이 보조 실행은 **621 passed, 133 failed**이며 `.tmp/pytest-baseline-without-concurrent-t12b.txt`에 보존했다. 예: `describe_cam`의 새 필수 인자 누락, 프롬프트 개수 기대값 7 대 실제 8. 따라서 이 로그를 안정된 기준 회귀 결과로 간주할 수 없다. 첫 전체 통과 이후 공유 작업 트리가 바뀌었으며, 최신 공유 상태의 전체 GREEN은 주장하지 않는다.
- 경고는 기존 Starlette/Pydantic deprecation과 전체 실행의 joblib 코어 감지 fallback이다.
- `git diff --check` 통과. 최종 status에는 위 소유 파일 두 개 외에 병행 작업의 서비스·라우터·스키마·프롬프트·테스트 변경과 새 `session_config.py`, `test_session_consumption.py`가 있다. 관측 목록은 `.tmp/t12a-round2-final-status.txt`에 보존했다. 다른 작업 파일을 정리해 status를 강제로 비우지 않았다.

임시 저장소는 pytest의 임시 디렉터리 또는 `TemporaryDirectory`에서 생성했다. 이번 가드 재현용 pytest 임시 저장소는 검증 후 삭제했고, 진단용 `TemporaryDirectory`는 컨텍스트 종료 시 삭제됐다. 실제 소스에 위반 파일을 남기지 않았다. `.tmp/`의 보존된 텍스트 로그는 gitignore된 검증 산출물이다.

## 남은 한계

- 완전한 Python import 실행 모델은 아니다. 모듈 이름은 저장소 루트와 `backend` 두 import root에서만 해석한다. `--pythonpath`/`--chdir` 값에서 임의의 추가 import root를 도출하거나 Gunicorn 설정 파일·환경변수·훅 코드를 실행해 해석하지 않는다. 루트 자체를 pythonpath에 추가한 이번 재현은 지원하지만, 예컨대 `resources/lib`를 새 import root로 쓰는 경우 그 아래 파일의 쓰기는 수집해도 축약된 import 이름의 전이 연결은 놓칠 수 있다.
- 같은 모듈 이름이 두 import root에 존재하면 현재 인덱스는 한 경로로 결정된다. 실제 sys.path 우선순위와 shadowing까지 증명하지 않는다.
- 디렉터리 symlink는 따라 걷지 않는다. 지원하는 import root에서 해당 파일이 실제로 찾아지는 정적 import는 미수집 오류로 거부하지만, 도달 불가능한 symlink 디렉터리의 모든 쓰기를 전수 검사하지는 않는다. 저장소 외부 의존 패키지 내부도 검사하지 않는다.
- 계산된 동적 import, 별칭 import 함수, 상대 동적 import, `exec`/`runpy`/파일 로더와 런타임 `sys.path` 변경은 놓칠 수 있다. 반대로 dead branch 및 TYPE_CHECKING import도 따라가므로 보수적 거부가 가능하다.
- Gunicorn 전체 CLI를 재구현하지 않았다. 명시적 지원 목록 밖의 유효 옵션도 안전하게 거부하므로 새 옵션 도입 때 가드 목록 검토가 필요하다. 지정 systemd 파일 밖의 다른 배포 명령은 검증하지 않는다.
- 변수·조립된 키, writer 별칭/사용자 정의 래퍼, 목록 밖 저장 API, 직접 파일 쓰기는 여전히 탐지하지 못할 수 있다. 인자 payload에 본문 키 형태의 문자열이 있는 경우 보수적으로 오탐할 수 있다.
- 수집 범위를 넓혔으므로 docs 등의 실행되지 않는 Python 예제도 파싱·쓰기 검사 대상이다. 문법 오류나 본문 쓰기 예제 역시 실패할 수 있다. 이는 숨은 수집 예외를 늘리는 대신 선택한 보수적 범위다.
- ABA와 본문–아티팩트 다중 객체 트랜잭션은 이번 정적 가드 수정의 해결 범위가 아니다.
