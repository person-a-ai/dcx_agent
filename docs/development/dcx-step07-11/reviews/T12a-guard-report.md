# T12a-guard 4라운드 최종 구현·검증 보고

상태: **READY_FOR_COMMIT**. 마지막 가드 라운드의 구현·검증을 완료했다. Git 커밋 및 저장소 상태 전환은 수행하지 않았다.

## 정확한 변경 파일

- `backend/tests/test_session_writers.py`
- `docs/development/dcx-step07-11/reviews/T12a-guard-report.md`

제안 커밋 메시지: `test: narrow writer exemptions and reject local worker shadowing`

실제 service와 제품 파일은 수정하지 않았다. 로그는 gitignore된 저장소 루트 `.tmp`에 보존했다.

## RED → GREEN

구현 전에 새 회귀 테스트를 실행했다. 디스크의 임시 저장소에서 실제 가드를 호출하며, 테스트 파일 자체에 fixture·경쟁 주입의 직접 쓰기가 있는 것은 계속 허용한다.

```text
# .tmp/t12a-round4-red.txt
12 failed, 9 passed, 70 deselected, 2 warnings in 1.99s

# .tmp/t12a-round4-green.txt
21 passed, 70 deselected, 2 warnings in 2.83s
```

명령: `cd backend && TMPDIR=$PWD/.tmp ./venv/bin/python -m pytest -q -p no:cacheprovider tests/test_session_writers.py -k round_four`

| 사례 | RED: 수정 전 | GREEN: 수정 후 |
| --- | --- | --- |
| 루트/backend의 uvicorn 모듈·패키지 가리기 4건 | DID NOT RAISE | 격리·직접 쓰기 가드 모두 `로컬 worker 모듈 가리기`로 거부 |
| backend/tests/maintenance.py, __init__.py, helpers/writer.py 직접 쓰기 3건 | DID NOT RAISE | `직접 본문 쓰기`로 거부 |
| WorkingDirectory 삭제 | DID NOT RAISE | `WorkingDirectory 지시어 필수`로 거부 |
| Environment="TZ=Asia/Seoul" | 중복 Environment로 거부 | 기존 PATH 선언과 함께 허용 |
| RestartSec=5 | 현재 값과 달라 거부 | 허용 |
| StandardOutput=append:/var/log/dcx.log | 현재 값과 달라 거부 | 허용 |
| LANG·LC_TIME 복수 환경 변수 | 중복 Environment로 거부 | 허용 |
| PYTHONPATH, PYTHONHOME, GUNICORN_CMD_ARGS, LD_PRELOAD, 변경 PATH, TZ와 PYTHONPATH 혼합 6건 | 거부 | 계속 거부 |
| test_fixture.py, conftest.py, nested/test_race.py 직접 쓰기 3건 | 허용 | 계속 허용 |

GREEN의 운영 설정 4건은 실제 service 원문을 임시 저장소에 복사하여 해당 지시어만 추가·교체한다. WorkingDirectory 삭제도 실제 service 사본에서 해당 줄만 제거한다. RED의 최소 service 재현에서 실제 service 사본 검증으로 강화한 것이다.

원래 구현을 `git show HEAD:backend/tests/test_session_writers.py`로 읽어 별도 메모리 네임스페이스에서 실행한 추가 진단도 남겼다. 임시 저장소에 실제 service 사본, backend/uvicorn/__init__.py, workers.py → tests.maintenance 직접 쓰기를 넣었을 때 두 원래 가드가 각각 통과했다:

```text
# .tmp/t12a-round4-worker-diagnostics.txt
RED original guard: test_legacy_workflow_is_isolated ACCEPTED worker shadow + maintenance writer
RED original guard: test_no_direct_session_body_writes ACCEPTED worker shadow + maintenance writer
```

이는 가드 판정 재현이며 실제 Gunicorn 실행 검증은 아니다. 제품 소스에 임시 우회를 삽입하지 않았다. 임시 진단은 TemporaryDirectory로 정리했고 이번 pytest가 남긴 재현 디렉터리도 삭제했다.

## 구조적 수정

### 검사 제외 축소

`backend/tests`를 디렉터리째 제외하던 처리를 제거했다. 그 하위에서 이름이 `test_*.py` 또는 `conftest.py`인 파일만 제외한다. `maintenance.py`, helper, `__init__.py`는 진입점에서 도달하는지와 무관하게 직접 쓰기 검사 대상이다. 다른 위치의 tests 디렉터리는 계속 검사한다. 기존 명시적 인프라·캐시 디렉터리 제외는 유지한다.

제외된 실제 테스트 모듈을 운영 import 탐색에서 만나면 기존 미수집 로컬 import 검사가 거부한다. 테스트 fixture와 경쟁 주입은 계속 허용되어 기존 테스트 파일에서 거짓 양성이 발생하지 않았다.

### 설치 worker 신뢰 전제 확인

`uvicorn.workers.UvicornWorker`를 허용하기 전에 두 import root(저장소 루트/backend)의 `uvicorn.py` 및 `uvicorn/` 존재를 확인하고 있으면 거부한다. 기본 worker일 때는 같은 기준으로 `gunicorn.py`·`gunicorn/`을 확인한다. 디렉터리는 namespace 형태도 보수적으로 거부한다. package initializer에서 실행되는 코드도 이 차단에 포함된다.

worker를 추가 진입점으로 모델링하지 않았다. 실행 seed는 그대로 `app.main`이며, 설치된 외부 worker를 신뢰할 수 없는 로컬 이름 충돌을 명시적으로 거부한다. 두 가드 모두 이 검사를 먼저 거친다.

### 실행 의미에 따른 systemd 분류

판정 기준은 **Python 코드 선택, import 경로, 추가 명령 실행 또는 실행 컨텍스트를 바꾸는가**다.

| 분류 | 처리와 근거 |
| --- | --- |
| Restart, RestartSec | 재시작 정책·간격이므로 값 고정을 제거 |
| StandardOutput, StandardError, SyslogIdentifier | 출력 목적지·로그 식별이므로 값 고정을 제거 |
| TZ, LANG, LANGUAGE, 명시한 LC_* 변수 | 시간대·locale 설정이므로 값을 허용; 반복 Environment와 복수 할당을 각 항목별로 검사 |
| PATH | 실행 파일 선택에 영향을 주므로 기존 배포 PATH만 허용 |
| 그 밖의 환경 변수 | 실행 의미를 검증하지 못하므로 거부; PYTHONPATH·PYTHONHOME·GUNICORN_CMD_ARGS·LD_PRELOAD 포함 |
| 빈 Environment | 앞선 PATH 등 선언 초기화이므로 거부 |
| WorkingDirectory | import root 분석의 필수 전제; 존재와 기존 절대 경로를 모두 검사 |
| Type, User, Group, EnvironmentFile | 프로세스 실행 방식·계정별 실행 환경·외부 환경 입력 계약으로 기존 값 유지 |
| ExecStart | 단일 Gunicorn app.main:app 계약 유지 |
| 기타 Exec*, 경로 변경 및 알 수 없는 지시어 | 추가 실행 의미를 모델링하지 않으므로 거부 |

Unit의 Description/After와 Install의 WantedBy는 기존대로 값 변경을 허용한다. Environment 외 중복 지시어 거부도 유지한다. 가드는 systemd의 모든 값 유효성을 대신 검증하지 않는다.

Gunicorn의 workers·로그 경로 등 기존 운영 옵션 허용은 유지한다. `-c/--config`, `--pythonpath`, `--chdir`, `-e/--env`, 사용자 worker, reload, 알 수 없는 옵션과 루트/backend의 자동 실행 `gunicorn.conf.py` 거부도 유지한다.

## 회귀·실제 service·성능·pytest

- 실제 `scripts/systemd/dcx-backend.service`: **ACCEPTED**, entrypoints=`['app.main']`. 실제 저장소 격리·직접 쓰기 테스트와 성능 측정에서 확인했다.
- 1라운드 7건: 서비스·루트·scripts 쓰기, 삭제, 직접/전이 import, 진입점 변경 모두 계속 거부.
- 2라운드 루트 패키지 3건: 전이 import, PYTHONPATH 지정, 직접 쓰기 모두 계속 거부.
- 3라운드 실행 경로 6건: ExecStartPre, config의 제외 writer, config의 legacy import, pythonpath namespace, chdir shadow, Environment PYTHONPATH 모두 계속 거부.
- 기존 namespace·package initializer·미수집 import 및 CLI 구문 회귀도 통과. 가상 service fixture는 새 필수 전제인 WorkingDirectory를 기본 제공하며 이전 거부 사유 검증을 유지한다.

```sh
cd backend
TMPDIR=$PWD/.tmp ./venv/bin/python -m pytest -q -p no:cacheprovider tests/test_session_writers.py > ../.tmp/pytest-session-writers.txt 2>&1
TMPDIR=$PWD/.tmp ./venv/bin/python -m pytest -q -p no:cacheprovider > ../.tmp/pytest-full.txt 2>&1
```

```text
# .tmp/pytest-session-writers.txt
91 passed, 2 warnings in 2.04s

# .tmp/pytest-full.txt
875 passed, 3 warnings in 10.47s
```

소유 테스트 **70 → 91**, 전체 **854 → 875**로 각각 21건 증가했다. 기존 테스트를 제거하지 않았다. 경고는 기존 Starlette/Pydantic deprecation 및 joblib CPU 조회 경고다. `git diff --check` 통과.

수집 + 격리 탐색 + 직접 쓰기 스캔을 실제 저장소에서 10회 측정했다. `.tmp/t12a-round4-performance.txt`:

```text
actual service: ['app.main']
milliseconds: 147.9, 184.3, 143.5, 138.2, 194.9, 139.1, 143.4, 142.6, 142.0, 146.0
min=138.2 median=143.4 max=194.9 ms
```

직전 중앙값 137.9ms 대비 약 **4.0% 증가**했다. 단일 로컬 측정이며 환경 잡음을 포함한다.

## 남은 한계 — 최종 목록

1. **외부 배포 신뢰 경계**: `/home/ubuntu/dcx_agent/.env`, 설치된 Gunicorn/uvicorn과 외부 의존성, systemd manager 상속 환경, **drop-in**은 분석 대상이 아니다. drop-in은 이번 범위 밖으로 남기며 모델링하지 않았다. 외부 .env의 PYTHONPATH/GUNICORN_CMD_ARGS까지 안전하다는 보장은 없다. 지정 service 이외 배포 파일·실제 호스트 설정도 검사하지 않는다.
2. **정적 Python 분석 한계**: 계산된 동적 import, exec/runpy, 별칭·파일 로더, sys.path 변경, 외부 패키지 내부 실행을 완전히 해석하지 않는다. 일반 로컬 모듈 충돌과 실제 sys.path 우선순위도 완전하게 모델링하지 않는다. worker 가리기 검사는 두 고정 import root의 Python 파일·동명 디렉터리에 한정되며 네이티브 확장·바이트코드 등 모든 로더 형식의 증명은 아니다.
3. **쓰기 탐지 한계**: 알려진 저장 API 호출의 literal/f-string 키 중심이다. 변수 키, 사용자 래퍼, 직접 파일 쓰기 등은 놓칠 수 있다. workflow.py는 배포·도달성 검사를 통과해야 예외를 유지하며, session_body.py와 s3.py는 의도된 저장 계층 예외다.
4. **수집과 테스트 경계**: test_*.py·conftest.py라는 이름 규칙은 실제 pytest 수집 여부의 증명이 아니다. 그 파일을 실행하는 미모델링 외부 경로까지 보장하지 않는다. 명시적 인프라·캐시 제외와 디렉터리 symlink 전수 수집 부재도 남는다.
5. **보수적 거부 및 설정 파서 범위**: dead branch import나 비실행 예제, 실제로 설치 패키지를 가리지 않는 namespace 디렉터리도 거부할 수 있다. systemd 전체 문법·specifier·실행 의미를 재현하는 파서가 아니다. 알려진 운영 설정은 값 변경을 허용하지만 새로운 지시어·환경 변수·CLI는 실행 의미를 검토하기 전까지 거부한다. locale/TZ를 사용자 코드가 실행 분기에 사용하는 임의 동작까지 해석하지 않는다.
6. **프로토콜 범위**: ABA와 다중 객체 트랜잭션은 이번 가드 수정 범위 밖이다. 이 가드는 모든 쓰기가 규약을 따른다는 완전한 증명이 아니다.

---

# 최종 리뷰 (20cafbb) · **PASS** — 한계 목록 정정·확정

독립 리뷰어가 4라운드를 PASS 시켰다. **"고쳐야 함" 항목은 없다.** 아래는 리뷰어가
다시 작성한 최종 한계 목록이며, 이 문서의 앞부분과 충돌하는 경우 **아래가 우선한다.**

## 컨트롤러 보고의 정정

앞부분의 "고정 설정 유지" 서술은 **과장이다.** 가드는 `WorkingDirectory` 의 존재와
값을 강제하지만, **다음 지시어의 삭제는 통과한다:**

`User` · `Group` · `Type` · `EnvironmentFile` · PATH 를 담은 `Environment`

따라서 **"기존 배포 계약 전체가 고정된다"고 말해서는 안 된다.**

### 이 중 하나는 보안 함의가 있다

**시스템 서비스에서 `User` 행이 삭제되면 기본값은 root 실행이다.**

현재 `scripts/systemd/dcx-backend.service` 는 `User=ubuntu` 를 갖고 있고 변경되지
않았다. 가드의 목적은 세션 본문 쓰기 규약이지 배포 하드닝이 아니므로 이번 범위에
넣지 않는다. **그러나 배포 파일을 수정할 때 이 가드가 `User` 삭제를 잡아주지 않는다는
사실을 알고 있어야 한다.** 배포 검토는 사람이 해야 한다.

## 최종 한계 목록 (리뷰어 작성)

| # | 한계 | 분류 |
|---|---|---|
| 1 | 고정 지시어의 존재를 모두 강제하지 않는다 — `User`·`Group`·`Type`·`EnvironmentFile`·PATH `Environment` 삭제가 통과. `User` 삭제는 root 실행으로 이어질 수 있다 | major · 기록 |
| 2 | 외부 배포 입력은 신뢰 경계 — 외부 `.env` 내용, 상속 환경, systemd drop-in, 다른 배포 파일, 실제 호스트 설정, 설치된 패키지 내용을 검증하지 않는다. 외부 `PYTHONPATH`·`GUNICORN_CMD_ARGS` 가 안전하다는 보장은 없다 | 기록 |
| 3 | worker 가리기 검사는 **선택된 패키지에 한정** — uvicorn worker 지정 시 `uvicorn` 만, 생략 시 `gunicorn` 만 검사한다. uvicorn 지정 상태에서 로컬 `backend/gunicorn/__init__.py` 를 추가하는 프로브는 통과했다(검사 누락 범위의 확인이며 실제 실행 우회 재현은 아니다) | 기록 |
| 4 | 정적 import 분석은 실행 의미 전체를 증명하지 않는다 — 계산된 동적 import, 상대 동적 import, 별칭, `exec`·`runpy`, 파일 로더, `sys.path` 변경, 외부 패키지 내부 실행. `--preload` 는 허용하지만 fork 전후 동등성을 검증하지 않는다 | 기록 |
| 5 | 테스트 면제는 **파일명 규칙이며 내용 제한이 없다** — `test_*.py`·`conftest.py` 에 비-테스트 함수나 최상위 직접 쓰기가 들어갈 수 있다. 단, 분석되는 앱 경로에서 정적 import 하면 미수집 import 로 거부된다. 디렉터리 symlink 미순회도 남는다 | 기록 |
| 6 | 쓰기 검사는 **알려진 API 이름과 키 표현에 한정** — 변수·조립 키, 별칭·래퍼, 다른 저장 API, 직접 파일 쓰기를 놓친다. `session_body.py`·`s3.py` 는 의도적 면제이며 내부 구현의 규약 준수를 증명하지 않는다 | 기록 |
| 7 | 출력·로그·PID 경로의 **파일 쓰기 부작용을 검증하지 않는다** — `StandardOutput` 을 세션 본문 경로의 `append:` 로 바꾼 프로브가 통과했다. "출력 설정은 실행 경로와 무관"은 일반적 로그 목적지 변경에 대한 분류일 뿐, 데이터 파일을 훼손하지 않는다는 보장이 아니다 | 기록 |
| 8 | 보수적 거부로 인한 운영 오탐 — `LimitNOFILE` · `TimeoutStopSec` · `Nice` · `UMask` · `RuntimeDirectory` · `Environment="LOG_LEVEL=info"` 가 거부된다. **일반 운영 변경을 모두 허용하는 가드가 아니다.** 운영 변경 시 가드 검토 비용이 발생한다 | minor · 기록 |
| 9 | **프로토콜의 완전성은 별도 문제** — ABA·다중 객체 트랜잭션과 모든 writer 의 규약 준수를 이 가드가 증명하지 않는다. 기존 프로토콜 검증을 대체하는 안전성 증명으로 사용하면 안 된다 | 기록 |

## 리뷰어가 직접 확인한 것

- 1라운드 7건 · 2라운드 루트 패키지 3건 · 3라운드 배포 실행 경로 6건 — **전부 거부 유지**
- `WorkingDirectory` 는 존재와 **정확한 값** 모두 검사한다(`/tmp/other` 변경 프로브 거부)
- `-c` 와 자동 config 는 거부. `--preload` 를 붙여도 정적 import 검사는 유지
- 성능 10회: 최소 135.6ms / 중앙값 140.0ms / 최대 151.9ms, 수집 대상 50개
- 가드 테스트 함수 87개를 메모리 파일시스템으로 직접 실행해 통과

## 검증 출처

리뷰어의 전체 pytest 는 임시 파일 생성 불가로 **수집 전 실패**했다.
**875 passed, 2 warnings, 11.45s 는 컨트롤러 실행**이며 리뷰어가 로그를 직접 읽어
확인했다. 이 문서 앞부분의 `3 warnings · 10.47s` 는 **다른 실행 회차**다.

## 판정

**T12 를 종료한다.** 추가 코드 수정이 필요한 차단 결함은 없다.
