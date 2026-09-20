# 독립 리뷰 — CHANGE-013 (5ed4fe2) · **PASS**

누적 `1d6ecb5..5ed4fe2` · 리뷰어: Codex (fresh, read-only) · 구현 세션 아님

## 판정

**PASS — major 0 · minor 2. T12a 를 닫는다.**

여덟 라운드 만의 첫 PASS. 리뷰어가 능동적으로 새 순서를 찾았고 **찾지 못했다**:
pin 이후 DELETE, 읽기–commit 지연, 재시도 중 삭제·재생성을 주입했으나
현재 운영 경로에서 미고정 본문을 만드는 반례는 나오지 않았다.

```text
PIN_THEN_DELETE_THEN_CAS: body=True pin=True
ABSENT_FLAGS False False FileNotFoundError
ABSENT_FLAGS False True created_pinned
ABSENT_FLAGS True False FileNotFoundError
ABSENT_FLAGS True True FileNotFoundError
RETRY_RECREATE: confirmed {...} pin=True
BODY_UNKNOWN: cas_calls=1 artifact=draft
MANUAL_RETRY: known_count=1 artifact=confirmed
EXHAUSTION: artifact=draft
ARTIFACT_UNKNOWN: persisted=confirmed
```

## 항목별

| 항목 | 판정 | 요지 |
|---|---|---|
| 1. 미고정 본문 생성 | **PASS** | 새 반례 없음. 생성 전 pin + 영구 보존 + 관찰 토큰 CAS 가 함께 작동 |
| 2. 규약의 구조적 강제 | **minor 1** | 모듈 내부는 강제. 외부의 직접 `save_json`·`put_object` 는 못 막는다 |
| 3. `allow_create` 비대칭 | PASS | 부재 시 4조합 확인. 생성은 `require_existing=False, allow_create=True` 에서만 |
| 4. 아티팩트 상태 | 범위 한정 PASS | 본문 단계 실패는 draft 유지. `_save` 자체가 응답을 잃으면 confirmed 잔존 가능 |
| 5. 프런트 실패 노출 | PASS | **미수정 화면**(labeling)의 실제 핸들러에 충돌 주입 → 거부·이동 차단·배너·초안 보관 확인 |
| 6. Unknown·중복 추가 | PASS | 자동 재시도 없음. 수동 재시도에서 인사이트 1개. 동일 ID·동일 text 멱등 |
| 7. fail closed | PASS | strict 읽기 오류가 부재로 바뀌지 않는다. pin 실패 후 본문 쓰기 fallback 없음 |
| 8. 기존 세션 보호 | PASS | 기존 갱신은 live registry 불요. 구 세션을 현재 설정으로 재고정하지 않는다 |
| 9. 회귀 | PASS(범위 명시) | CAS 결합·스냅샷 보존·목록 필터·S3 분류·감사·상수 10개·어드민 계약 유지 |
| 10. 소유 범위 | PASS / 보고 minor 2 | `1d6ecb5..5ed4fe2` 는 정확히 16개 파일. 구현 보고 목록은 15개 |

## minor 1 — 규약의 강제력과 레거시 writer

`session_body.py:31` 을 통과하면 생성 허용·선행 pin·관찰 토큰 CAS 가 **코드로** 강제된다.
그러나 세 번째 writer 가 저장 API 를 직접 부르는 것은 막지 못한다. `Observation` 도
외부에서 구성 가능하다. **docstring 만으로 장기 강제력은 부족하다.**

### 컨트롤러 정정 — 내 전수 조사가 틀렸다

라운드 7 에서 "본문 writer 는 정확히 둘, 세 번째는 없다"고 단언했으나
**검색 범위를 `backend/app` 과 `scripts` 로 좁혀놓고 전체에 대한 단언으로 보고했다.**

저장소 루트 `workflow.py:842` 에 레거시 Flask `save_session` 이 있다:

```python
s3.put_object(Bucket=S3_BUCKET, Key=f"sessions/{sid}/session.json", ...)
```

CAS 도 고정도 없다. 운영 진입점은 `scripts/systemd/dcx-backend.service:18` 의
`app.main:app` 이므로 **현재 살아 있지 않다** — 따라서 반례로 계산하지 않는다.

**그러나 이 파일을 다시 운영에 연결하면 그 전에 반드시 규약을 적용해야 한다.**

### 권고 (후속)

직접 본문 쓰기를 검사하는 CI 규칙 또는 저장 API 경계의 제한.
사람이 매번 전수 조사를 정확히 해낸다는 가정에 의존하지 않게 한다.

## minor 2 — 구현 보고서 파일 목록

"직전 리뷰 문서는 포함하지 않았다"는 설명과 실제 16개 파일 diff 가 다르다.
게이트 보고서는 16개로 정확하다.

## 리뷰어가 좁힌 두 표현

- "저장소 전체에 writer 가 둘뿐" → **현재 FastAPI 운영 경로에 한해** 둘
- "모든 확정 실패에서 draft 유지" → **본문 단계** 실패에 한해 유지.
  아티팩트 `_save` 적용 후 응답 유실 시 confirmed 잔존 가능. 전체 트랜잭션 보장 아님

## 한 객체 전환

**지금 T12a 종료의 필요조건이 아니다.** 현재 규약과 스냅샷 영구 보존으로
두 객체에서도 신규 본문 고정 불변식이 유지된다. 한 객체로 합쳐도 직접 무조건 쓰기·
오래된 payload·생명주기 식별 문제는 따로 풀어야 한다.

→ 컨트롤러의 "두 객체라서 불가능하다" 진단은 **최종적으로 기각**. 원인은 규약 미준수였다.

## T12b 이후로 넘기는 위험

- ABA · 재생성 후 병합(생명주기 분리 미보장)
- 본문–아티팩트 다중 객체 트랜잭션 부재
- 오래된 클라이언트 payload 덮어쓰기 · 여러 탭 초안 경쟁(localStorage 비원자적)
- 레거시 Flask writer 재연결 시 규약 적용 (재연결 전 필수)
- CI 강제 규칙 (minor 1)

## 검증 범위

- 리뷰어 pytest 직접 실행: 임시 디렉터리 생성 실패로 **수집 전 종료**
- 컨트롤러 실행 인용: 루트 `.tmp/pytest-full.txt` **714 passed, 2 warnings in 13.20s**
  (이번 라운드에 경로 교정됨 — 리뷰어가 직접 읽어 확인)
- 리뷰어 프런트 테스트 **직접 실행: 7 passed / 0 failed**
- 리뷰어 백엔드 검증은 실제 `session_body`·registry·insight 코드를 쓰되
  저장 바이트·잠금·최종 쓰기 경계를 메모리로 대체. 디스크·AWS 통합 테스트 아님
- 소스 수정·커밋·보안 스캐너 실행 없음
