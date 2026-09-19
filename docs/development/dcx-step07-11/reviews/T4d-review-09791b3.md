# T4d 재리뷰 — FAIL

- 범위 `09791b3` · 누적 `ffb1c0f..09791b3` · 독립 Codex 세션 · 읽기 전용
- 판정 **FAIL** — 직전 `ListItem` 결함은 해소. 새 major 2건.

## 결정 7건

1 `item.id` **PASS** · 3 이름 규칙 **PASS**(`4+8+1+32=45`자, 해시 미절단) · 4 지연 주석 **PASS** · 5 재시도 **구현 PASS** · 6 함수 분리 **PASS**(수명 제약 있음) · 7 마이그레이션 **PASS**
2 FakeIndex 충실도 **미충족** — 아래 major 1 및 잔여 차이표

## major 1 — ASCII 검사만으로는 SDK 계약을 만족하지 못한다

`sessions.py:52` · `embedding.py:19` · `test_embedding_meta.py:17`

```
'ki\x00bad'   isascii() True  → SDK 거부: Vector ID must not contain null characters
513자 ASCII    isascii() True  → VectorFactory 는 통과하나 공식 계약은 1–512
```

NUL 이 든 id 는 세션 정규화를 통과하고 FakeIndex 도 받아준다. 실제로는 `incomplete` 표식만 남기고 업서트가 터지며, **같은 입력으로 재실행해도 반복된다.**

## major 2 (차단) — 목록 지연이 영구 고아 벡터를 남긴다

`embedding.py:20,32`

순서: 이전 실행의 `old` 존재 → 교체 시 `list()` 지연으로 `old_ids` 가 빈 집합으로 관측 → `new` 업서트 → 삭제 대상 없음 → `complete/count=1` 기록 → 지연 해소 후 실제는 `{old, new}`.

컨트롤러 재현:
```
1차        ['ki_old00000000001']
교체 후    ['ki_new00000000001', 'ki_old00000000001']   old 미삭제
조회       ValueError — count mismatch
재조회     ValueError — count mismatch                  영구 거부
```

**감수한 "일시적 옛 벡터 조회"보다 나쁘다.** 지연이 끝나도 기준선이 계속 거부되고 재시도로 복구되지 않는다.

→ 원인은 컨트롤러의 설계 선택이다. T4 첫 리뷰가 "새 세대 네임스페이스 완성 후 포인터 전환"을 제안했으나 더 간단한 "선 업서트 후 차집합 삭제"를 골랐다. `CHANGE-006` 으로 세대 방식으로 전환한다(사용자 결정).

## FakeIndex ↔ 실제 SDK 잔여 차이 (리뷰어 전수 대조)

| 영역 | 차이 |
|---|---|
| 인자 규약 | SDK 는 키워드 전용 · Fake 는 위치 인자 허용. `timeout` 등 미지원. **현재 제품 호출은 키워드라 직접 불일치 없음** |
| `list()` 페이지네이션 | Fake 는 처음 얻은 목록을 2개씩 분할, `pagination` 항상 `None`. `limit`·prefix 검증·페이지 간 변경 미모사 |
| 지연 테스트 빈 페이지 | `test_embedding_meta.py:364` 가 0건일 때 **빈 `ListResponse` 를 yield.** 실제는 빈 페이지를 건너뛴다 |
| `fetch()` | Fake 는 중첩 dict · SDK 는 `FetchResponse`/`Vector`. 현재 접근 경로는 실제 모델로 확인됨 |
| `query()` | Fake 는 `SimpleNamespace` · `include_metadata=False` 여도 metadata 반환 · id/sparse 조회, 필터 연산자 미지원 · 정확한 cosine 이라 서버 근사성 미표현 |
| `upsert()` | 반환형 `None` vs `UpsertResponse`. metadata 생략·`Vector`·tuple·sparse 입력 미지원. **행별 검증이라 뒤 행 실패 시 앞 행이 남음** — SDK 는 배치 전체를 먼저 변환 |
| `upsert()` 검증 | **NUL 허용(major 1)**, 빈 벡터·메타 타입 미검사. 반대로 Fake 는 metadata 의 `None` 을 거부하나 SDK 는 허용 |
| `update()` | 반환형 차이. 없는 id 무시는 일치. id 검증·filter·dry_run 미지원 |
| `delete()` | 반환값·없는 id 무시 일치. **선택자 없는 호출과 `ids`+`delete_all` 동시 지정을 허용**(SDK 는 거부). `delete_all` 이 namespace 자체를 제거(실제는 유지) |
| `describe_index_stats()` | 최소 dict. 현재 제품 경로에서 미사용 |
| 검증·오류 | `AssertionError`/`KeyError` 가 SDK 예외와 다름. 차원·요청 크기·메타 크기 미모사. fixture 의 2차원 벡터는 1024차원 검증 통과 증거가 아님 |
| 가시성 | Fake 의 쓰기는 즉시 반영. **메서드별·namespace 별 지연이 없어 major 2 를 숨겼다** |
| 클라이언트 fixture | `test_embedding_meta.py:70` 이 **모든 sid 에 같은 FakeIndex 를 반환.** 세션별 인덱스 선택·부재 처리를 검증하지 못함 |

## 검증 핸들의 남은 한계

- `count=0` 핸들 생성 후 기준선을 추가해도 기존 핸들은 계속 `0.0` 을 반환한다.
- 양수 핸들 생성 후 교체가 실패해 표식이 `incomplete` 가 돼도 기존 핸들은 표식을 재확인하지 않는다.
- 검증은 건수만 본다 — **같은 건수로 다른 id 가 섞여도 통과한다.**

## 회귀

3키 필터 격리 · 네임스페이스 격리 · `doc_id` 안정성 · `author_hash=None` 생략 · 비ASCII 차단 · 세션 네 갈래 · 표식 기반 거부 · 레거시 `doc_N` 정리 — **전부 통과.**

## pytest — 일곱 번째

지정 명령 종료 코드 1(임시 디렉터리). 읽기 전용 옵션 재시도: 전체 **89 passed / 63 errors**, 대상 2파일 **62 passed**.
**컨트롤러의 152 passed 를 독립 통과로 간주하지 않았다.**

## 소유 범위

지정 4개 파일뿐. 금지 영역·`frontend/**` diff 없음.
