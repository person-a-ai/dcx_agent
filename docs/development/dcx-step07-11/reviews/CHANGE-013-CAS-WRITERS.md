# CHANGE-013 — READY_FOR_COMMIT

구현·검증 완료. 커밋과 Git 상태 전이는 수행하지 않았다.
제안 커밋 메시지: `fix: unify session body CAS writes and surface save failures`

## major 1: 재현과 수정

`tests/test_session_writers.py`는 실제 FastAPI 라우터와 실제 로컬 파일,
실제 `load_json_versioned` / `save_json_cas` 비교·잠금·쓰기를 사용한다.
저장 함수를 가짜 성공으로 대체하지 않는다. 원본 함수를 호출하는 wrapper와
Event는 쓰기 직전 및 신규 저장의 부재 관찰 직후에 실행을 정지시키는 용도다.

수정 전 RED (`.tmp/change013-backend-red.txt`):

```text
AssertionError: {"sid":"race", ... "status":"confirmed"}
assert 200 == 404
FAILED ...test_confirm_cannot_resurrect_deleted_legacy_session[False]
FAILED ...test_confirm_cannot_resurrect_deleted_legacy_session[True]
2 failed, 2 warnings in 2.65s
```

수정 후 첫 GREEN은 동일한 2개 재현 테스트 모두 통과했다.
기존 인사이트 동시성 테스트의 주입 경계를 CAS로 옮긴 뒤의 기록
(`.tmp/change013-backend-green.txt`):

```text
27 passed, 2 warnings in 7.38s
```

이후 strict 읽기 실패 및 공통 경로의 암묵적 생성 금지 테스트 2개를 추가했다.
최종 전체 실행에는 모두 포함되어 있다.

4단계 순서의 현재 결과:

1. 스냅샷 없는 구 세션과 draft 인사이트를 디스크에 준비한다.
2. 실제 confirm 라우터가 구 본문/버전을 읽고 본문 CAS 직전에 정지한다.
3. 실제 DELETE 라우터가 본문을 지운다.
4. confirm을 재개하면 **CAS가 기존 버전과 부재의 불일치로 거부한다.**
   재시도 읽기에서 부재를 확인하고 404로 종료한다. 본문은 없으며
   인사이트 아티팩트는 draft다. 확인 후 무조건 쓰는 창이 없어졌다.

교차형은 DELETE → 관리자 API로 alpha=.09 변경 → 신규 save의 부재 관찰 후
정지 → 지연 confirm 재개 → 신규 save 재개 순서다. confirm은 404/draft이고,
신규 save는 saved다. 최종 본문은 정확히 `{"step":"new"}`이며 해당 신규
세션 스냅샷의 alpha는 .09다. 구 본문 부활과 실패한 저장의 소급 고정은 없다.

공통 프로토콜은 `app/services/session_body.py`의 `read`와 `commit`이다.
Observation이 SID·본문·읽은 opaque version을 함께 운반한다. commit은 그
version을 그대로 CAS에 넘긴다. 생성은 기본적으로 금지하고, 명시적으로
허용한 신규 저장도 공통 모듈 내부에서 start_session을 완료해야 쓸 수 있다.
생성자가 pin 절차를 callback으로 우회하는 경로도 두지 않았다.
`/save-session`과 `_merge_known`은 모두 이 모듈을 쓴다.

인사이트는 충돌만 최대 5회 재시도한다. 부재, strict 읽기 오류, 알 수 없는
저장 결과는 성공으로 취급하지 않는다. 소진 시 confirmed를 쓰지 않는다.
기존 동시성 테스트의 개수는 유지했다. 옛 load/save 모킹을 실제 로컬 CAS
경계의 경쟁 주입으로 바꿨다. subprocess의 remote 모드는 인사이트 외부 잠금
없이 CAS를 검증하는 시뮬레이션이며 실제 AWS 통합 검증은 아니다.

## major 2: 재현과 수정

수정 전 RED (`.tmp/change013-frontend-red.txt`):

```text
not ok 1 - unsuccessful body rejects and prevents continuation ...
error: 'Missing expected rejection.'
not ok 2 - failure is shared, full draft survives reload ...
error: 'Missing expected rejection.'
# tests 3
# pass 0
# fail 3
```

세 번째 RED는 새 공용 오류 모듈이 아직 없어서 실패했다. 앞의 두 개는 실제
기존 saveSession이 error 응답을 성공 Promise로 반환하는 동작을 검증한 실패다.

최종 GREEN (`node --test frontend/tests/session-save.test.cjs`,
`.tmp/change013-frontend-green.txt`):

```text
# tests 7
# pass 7
# fail 0
```

- api.saveSession은 status가 saved가 아니면 SessionSaveError로 거부한다.
  네트워크/JSON 오류도 같은 경로로 간다. 기존 await 뒤의 router.push는 실행되지 않는다.
- 같은 탭/SID의 요청은 직렬화한다. 앞 요청이 실패하면 이미 대기 중인 요청도
  보내지 않고 실패시킨다. 충돌 직후 뒤 요청이 자동으로 덮어쓰지 않는다.
- 모든 저장 시도에서 전체 JSON payload를 먼저 메모리 및 localStorage에
  보관한다. 성공한 최신 시도만 해당 SID의 초안을 지운다. 복원 시 서버보다
  미저장 초안을 우선하고 오류 상태도 다시 표시한다.
- PipelineLayout의 SessionSaveBoundary가 모든 화면과 메뉴를 감싼다.
  저장 중 또는 오류가 남아 있으면 내부를 inert로 만들고 공용 상태 영역을
  표시한다. 개별 화면이 catch를 빠뜨려도 오류가 보인다. 예상된 저장 오류의
  미처리 rejection만 공용 표면이 맡고, 다른 오류는 가리지 않는다.
- storage_conflict는 “다른 요청이 먼저 저장했습니다”로 표시한다.
  다시 저장하면 현재 입력으로 덮어쓸 수 있음을 알리고, 입력 내용 내려받기와
  명시적 재저장을 제공한다. 일반 오류는 연결 확인과 재저장으로 안내한다.
- localStorage가 실패하면 메모리 초안을 유지하며 탭을 닫기 전에 내려받으라는
  안내를 추가한다. 저장 중/실패 상태의 문서 이탈에는 beforeunload를 등록한다.
- useSessionStore.setPendingKw와 그 호출자는 저장을 await한다.
  19개 호출부를 각각 수정하지 않았다.

테스트는 API 거부/이후 진행 차단, 초안 복원, 오류 구분, 요청 직렬화,
미await 호출, quota 실패, reload 복원, 공용 alert 및 inert 렌더링을 다룬다.
렌더링 테스트는 실제 오류 스토어 snapshot을 SSR용 hook adapter에 전달한다.
브라우저 상호작용 테스트로 주장하지 않는다.

## 최종 검증

```text
cd backend && TMPDIR=$PWD/.tmp ./venv/bin/python -m pytest -q -p no:cacheprovider
714 passed, 3 warnings in 14.15s
```

전체 stdout/stderr는 **저장소 루트 `.tmp/pytest-full.txt`**에 저장했다.
710개 기준에서 4개 증가했으며 제외하거나 skip으로 돌린 테스트는 없다.

```text
cd frontend && ./node_modules/.bin/tsc --noEmit
src/app/pipeline/crawling/page.tsx(96,34): error TS2322:
Type '{ value: number; }' is not assignable to type 'IntrinsicAttributes & ProgressBarProps'.
```

tsc는 기존 오류 때문에 exit 2이며 변경 파일의 새 오류는 없다.
crawling/page.tsx와 StepBar.tsx는 수정하지 않았다. `git diff --check` 통과.

실제 화면 검증을 위해 Next dev를 127.0.0.1:3013으로 실행했으나 환경이
`listen EPERM`으로 포트 바인딩을 거부했다. 브라우저에서 배너 표시, 포커스,
다운로드, 화면 이동을 직접 확인하지 못했다.

## 남는 한계

- 본문 CAS는 하나의 쓰기 시점을 보호한다. 본문과 insight 아티팩트는 여전히
  별도 객체이며 둘을 원자적으로 확정하는 트랜잭션은 아니다. CAS 성공 이후
  DELETE가 실행되면 본문이 없는 confirmed 아티팩트가 남을 수 있다.
- 로컬 content-hash/S3 ETag는 세션 생명주기 ID가 아니다. 동일 바이트로
  삭제·재생성하는 ABA를 구분하지 않는다. 재시도 전에 같은 SID가 재생성되면
  새 본문에 병합할 수 있다. 이번 재현은 삭제 후 부재가 유지되는 시점을 검증한다.
- save API에는 클라이언트가 관찰한 버전이 없다. 서버 읽기 전에 발생한 변경을
  오래된 클라이언트 전체 payload가 덮는 경우까지 차단하지 않는다. 명시적
  충돌 재저장도 병합이 아닌 전체 교체다. UI에 이를 안내한다.
- 스냅샷 영구 예약, 같은 SID 재사용 시 옛 설정 상속, 최초 스냅샷 게시자와
  본문 저장 승자의 불일치 계약은 CHANGE-012 그대로다.
- 저장 payload만 복구한다. 저장 호출 전의 모든 입력을 자동 저장하는 기능은
  아니다. 브라우저 저장소 삭제·quota·탭 종료에 대한 절대적 복구 보장은 없다.
  여러 탭의 localStorage 초안 map 갱신은 트랜잭션이 아니며 탭 간 동시 편집
  조정 기능도 없다. 이 탭의 메모리 초안은 유지되지만 탭 간 영속 사본 경쟁은 남는다.
- 실제 AWS 장애/경쟁, 실제 브라우저 접근성·이동·다운로드는 이번 환경에서
  검증하지 않았다. HTTP 409 전환과 7개 읽기 경로, T12b는 범위 밖이다.

## 정확한 변경 파일

```text
backend/app/routers/sessions.py
backend/app/services/insight.py
backend/app/services/session_body.py
backend/tests/test_admin_registry.py
backend/tests/test_insight.py
backend/tests/test_session_writers.py
frontend/src/app/pipeline/keywords/page.tsx
frontend/src/app/pipeline/layout.tsx
frontend/src/components/SessionSaveBoundary.tsx
frontend/src/lib/api.ts
frontend/src/lib/sessionPersist.ts
frontend/src/lib/sessionSaveState.ts
frontend/src/stores/useSessionStore.ts
frontend/tests/session-save.test.cjs
docs/development/dcx-step07-11/reviews/CHANGE-013-CAS-WRITERS.md
```

검증 산출물(루트 .tmp, Git ignore 대상):
`pytest-full.txt`, `change013-backend-red.txt`, `change013-backend-green.txt`,
`change013-frontend-red.txt`, `change013-frontend-green.txt`, `change013-tsc.txt`.

작업 시작부터 있던 untracked `CHANGE-012-review-1d6ecb5.md`는 읽기만 했으며
이번 변경 파일 목록에 포함하지 않았다.
