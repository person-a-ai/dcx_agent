# T12a-guard 구현·검증 보고

상태: READY_FOR_COMMIT. 커밋과 저장소 상태 전환은 수행하지 않았다.

## 변경 범위 — 정확히 5개 파일

1. `backend/app/services/session_body.py` — 기존 본문 DELETE와 스냅샷 보존 이유를 `delete(sid)`로 이동. 기존 read/commit/CAS/pin 계약 유지.
2. `backend/app/routers/sessions.py` — 삭제 경로에서 `session_body.delete(sid)` 호출. 응답·오류 처리 유지.
3. `backend/tests/test_session_writers.py` — 직접 본문 변경 금지 및 레거시 격리 가드, 탐지기의 양성·음성 검증 추가.
4. `backend/tests/test_admin_registry.py` — 기존 두 삭제 주입 지점을 서비스의 저장 원시로 이동. 기존 삭제 회귀 검증에 목록 제외·재삭제 검증 추가.
5. `docs/development/dcx-step07-11/reviews/T12a-guard-report.md` — 이 보고서.

제안 커밋 메시지: `test: enforce session body mutation protocol and legacy isolation`

`session_body` 삭제 함수 및 라우터 최소 수정은 사용자의 후속 지시로 허용된 범위다.
`workflow.py`, 운영 서비스 파일, 프런트, CI 설정의 최종 변경은 없다.

## 가드의 실제 범위

- 저장소 루트 `*.py`, `backend/`와 `scripts/` 아래 Python 소스를 탐색한다. 추적되지 않은 새 Python 파일도 포함한다.
- 구 세션 준비·경쟁 주입이 필요한 정확한 `backend/tests/` 경로만 테스트 소스로 제외한다. 임의의 `tests` 이름을 일괄 제외하지 않는다. 가상환경 `backend/venv/`, 임시 산출물 `backend/.tmp/`, 바이트코드 캐시는 실행 소스가 아니므로 제외한다.
- AST의 mutation 호출 인자에서 `sessions/<sid>/session.json` 리터럴·f-string을 찾는다. `save_json`, `save_json_cas`, `save_jsonl`, `put_object`, `delete_object`, `delete_objects`, `copy_object`, `upload_file`, `upload_fileobj`를 검사한다. 읽기 호출은 금지하지 않는다.
- 규약 허용 파일은 `session_body.py` 하나다. 키를 결정하지 않는 저장 원시 `s3.py`는 검사 대상에서 제외한다.
- 루트 `workflow.py`도 파싱·탐색한다. 해당 레거시의 직접 변경은 격리 검사 성공을 조건으로만 허용한다. 직접 쓰기 가드 자체도 먼저 격리 검사를 실행하므로 격리 테스트만 선택 해제해 우회할 수 없다.
- systemd `ExecStart`가 `gunicorn app.main:app`인지 확인한다. `app.main`에서 로컬 전이적 import, 상대 import, 패키지 초기화, 리터럴 `import_module`/`__import__`를 따라간다. `workflow.py` 도달 또는 운영 진입점 변경 시 “재연결 전에 session_body 규약을 적용하라”로 실패한다.

## RED — 실제 임시 소스 변경 후 pytest 실패

아래 각 실험은 `tests/test_session_writers.py`의 해당 가드를 `-k`로 선택하여 실행했다.
공통 명령은 `cd backend && TMPDIR=$PWD/.tmp ./venv/bin/python -m pytest -q -p no:cacheprovider tests/test_session_writers.py -k <가드>`다.
모든 실험은 pytest 종료 코드 **1**을 확인했고, `try/finally`에서 원본 바이트 복원 또는 임시 파일 삭제를 수행했다.

### 직접 본문 쓰기

임시 위반 3개를 동시에 만들었다:

```python
# t12a_guard_probe.py
s3.put_object(Key=f"sessions/{sid}/session.json", Body=b"{}")
# backend/t12a_guard_probe.py
save_json_cas("sessions/probe/session.json", {}, None)
# scripts/t12a_guard_probe.py
delete_object(f"sessions/{sid}/session.json")
```

`-k no_direct_session_body_writes` 출력 발췌:

```text
E       AssertionError: session_body 규약 밖 직접 본문 쓰기:
E         backend/t12a_guard_probe.py:1: save_json_cas
E         scripts/t12a_guard_probe.py:1: delete_object
E         t12a_guard_probe.py:1: put_object
FAILED tests/test_session_writers.py::test_no_direct_session_body_writes - As...
1 failed, 20 deselected, 2 warnings in 2.04s
```

전체 출력: 저장소 루트 `.tmp/t12a-red-writers.txt`.
또한 이동 전 실제 기존 라우터의 DELETE도 실패했다 (`.tmp/t12a-red-existing-delete.txt`):

```text
E         backend/app/routers/sessions.py:134: delete_object
1 failed, 14 deselected, 2 warnings in 2.16s
```

### 레거시 재연결 — 전이적 경로

`app/main.py` 끝에 아래 구문을 임시 추가하고, 중간 서비스 모듈을 임시 생성했다.
`if False`는 Flask 앱의 실제 실행 없이 재연결의 정적 import 경로를 흉내 낸다. 가드는 조건과 무관하게 검사한다.

```python
# backend/app/main.py
if False:
    from app.services import t12a_guard_probe
# backend/app/services/t12a_guard_probe.py
import workflow
```

`-k legacy_workflow_is_isolated` 출력 발췌:

```text
E           AssertionError: 레거시 도달 경로: app.main -> app.services.t12a_guard_probe -> workflow; 재연결 전에 session_body 규약을 적용하라
FAILED tests/test_session_writers.py::test_legacy_workflow_is_isolated - Asse...
1 failed, 20 deselected, 2 warnings in 1.61s
```

전체 출력: 저장소 루트 `.tmp/t12a-red-reconnect.txt`.

### 운영 진입점 변경

서비스 파일의 `app.main:app`을 일시적으로 `workflow:app`으로 치환했다.
동일 격리 가드 출력 발췌:

```text
E       AssertionError: 운영 진입점 변경: [['/home/ubuntu/dcx_agent/backend/venv/bin/gunicorn', 'workflow:app', '--worker-class', 'uvicorn.workers.UvicornWorker', '--workers', '2', '--bind', '127.0.0.1:8000', '--timeout', '300', '--graceful-timeout', '30', '--access-logfile', '-', '--error-logfile', '-']]; 재연결 전에 session_body 규약을 적용하라
FAILED tests/test_session_writers.py::test_legacy_workflow_is_isolated - Asse...
1 failed, 20 deselected, 2 warnings in 1.32s
```

전체 출력: 저장소 루트 `.tmp/t12a-red-entrypoint.txt`.

## GREEN — 임시 위반 복원 후 전체 검증

실행 명령:

```sh
cd backend
TMPDIR=$PWD/.tmp ./venv/bin/python -m pytest -q -p no:cacheprovider > ../.tmp/pytest-full.txt 2>&1
```

종료 코드 **0**, 최종 출력:

```text
731 passed, 3 warnings in 10.04s
```

전체 출력은 요청대로 **저장소 루트 `.tmp/pytest-full.txt`**에 있다. 기준 714개에서 삭제 없이 17개 증가했다:
실제 저장소 가드 2개, 직접 변경 탐지 5개, 읽기·sidecar 허용 4개, import 재연결 검증 6개.
두 실제 가드 모두 이 전체 GREEN에 포함된다. 기존 DELETE 회귀 테스트는 본문 삭제, 스냅샷 보존, 목록 제외, 재삭제 `ok`를 검증한다. 기존 삭제 오류 및 저장/삭제 경쟁 테스트도 통과했다.
경고는 Starlette/Pydantic deprecation 2건과 joblib 물리 코어 수 감지 fallback 1건이다.
`git diff --check`도 통과했다. 임시 probe 소스는 제거됐고 `workflow.py`와 서비스 파일의 최종 diff는 없다.
`.tmp/` 출력 파일은 gitignore 대상인 검증 산출물로 위 5개 변경 파일과 구분한다.

## 남은 한계

이 검사는 완전한 데이터 흐름 분석이나 Python import 실행 모델이 아니다. 한계는 가드 바로 위 주석에도 명시했다.

- 변수에 담거나 여러 조각으로 조립한 키, 사용자 정의 writer, 함수 별칭, 목록에 없는 저장 API, 파일시스템 직접 쓰기 등은 놓칠 수 있다.
- mutation 인자 전체에서 키 형태를 찾으므로, 키가 아닌 payload에 같은 문자열을 넣는 경우 보수적으로 오탐할 수 있다.
- 계산된 동적 import, 별칭으로 호출한 import 함수, 상대 경로 동적 import, `exec`/`runpy`/파일 로더, `sys.path` 조작, 외부 패키지를 통한 연결은 완전히 추적하지 못한다. 제외된 테스트·가상환경 소스를 통한 연결도 분석하지 않는다.
- 조건부·실행되지 않는 import도 포함하므로 정적 도달 가능성은 보수적이다. 새 운영 명령 형식으로 바꾸는 경우 검사를 검토해야 한다.
- 점검하는 배포 설정은 지정된 systemd 파일이다. 저장소 밖의 실제 서버 설정이나 다른 배포 수단까지 증명하지 않는다.
- 가드는 흔한 리터럴 직접 변경과 정적 재연결의 회귀를 막는다. ABA, 본문–아티팩트 다중 객체 트랜잭션 등의 기존 한계는 해결하지 않는다.
