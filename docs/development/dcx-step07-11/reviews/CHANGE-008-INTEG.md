# CHANGE-008 · 계획 추가 — 통합 배선과 잠정 산식

2026-09-20 · 사용자 결정 · 계기: P0(레인 A)와 Lane B 의 병렬 개발 결과를 합치는 과정에서 계획에 없던 작업이 발생

---

## 왜 이 문서가 필요한가

승인된 `03-plan.md` 는 T1~T13 을 정의한다. 그런데 아래 두 작업은 **그 목록에 없다.**

| 커밋 | 작업 | 계획 |
|---|---|---|
| `d0aba24` · `fdb39f7` | P0 ↔ Lane B 머지와 배선(INTEG) | **없음** |
| `cf49413` | `combo_rarity` 잠정 산식(RARITY) | **없음** |

계획 밖 작업을 기록 없이 넣으면 나중에 "이건 누가 왜 승인했나"를 추적할 수 없다. 이 문서가 그 기록이다.

---

## 추가 1 · INTEG — P0 ↔ Lane B 배선

### 왜 필요했나

P0(T1~T5)와 Lane B(T6~T11)가 **서로 다른 base(`65e5b14`)에서 병렬 개발**됐다. Lane B 브랜치 전부가 P0 커밋을 하나도 포함하지 않는다. 텍스트 충돌은 4개 파일로 작았지만 **의미가 맞지 않았다.**

### 무엇을 했나

| 항목 | 내용 |
|---|---|
| 테스트 import | Lane B 가 `tests/__init__.py` 를 추가해 `tests` 가 패키지가 되면서 P0 의 `test_pinecone_sdk.py` 가 깨졌다. **24건 실패의 전부** |
| 라우터 등록 | `evidence`·`cam`·`insight` 를 `main.py` 에 등록. Lane B 노트가 요구한 항목 |
| `update_context_mappings` | Lane B 가 남긴 `NotImplementedError` 스텁을 P0 의 `update_doc_metadata_batch` 위에 구현 |
| `search_similar` 시그니처 | Lane B 는 `filters` dict, P0 는 키워드 인자 → **양쪽을 다 받고 충돌 검출** |
| `max_sim_to_known` 강화 | 검색 히트에 실어 준다. **`filters` 있는 경로로만 한정** — 무필터 호출(`chat.py`·`search.py`)이 기준선 예외로 깨지지 않게 |
| 낡은 전제 테스트 1건 | `test_evidence.py` 의 `implemented=False` 갈래가 "스텁이 아직 있다"를 검증했다. 이번 통합이 그 전제를 의도적으로 무효화 → 갈래를 유지하되 실패 주입으로 전환 |

### 머지 충돌 해소

- `conftest.py` — Lane B 판 채택(수집 시점 가드·환경 격리·골든 픽스처 경로가 상위집합)
- `requirements.txt` — 공백 차이
- `pinecone_svc.py` — P0 구현 유지 + Lane B 가 정의한 계약 보존

---

## 추가 2 · RARITY — `combo_rarity` 잠정 산식

### 왜 필요했나

`evidence.py:126` 이 `hit['combo_rarity']` 를 읽는데 **산식이 저장소 어디에도 없었다.** 골든 픽스처에 값이 입력으로 주어져 테스트는 통과하지만 **실제 Evidence 수집이 `KeyError` 로 막혔다.**

설계 문서에는 `combo_rarity_threshold = 0.60` 이 **STEP 07** 상수로 있으나 T6(군집)이 그 값을 만들지 않는다. 양쪽 레인 모두 이 값을 남의 몫으로 두었다.

### 사용자 결정

> **"combo_rarity는 일단 그냥 임의로 지정해주고, 문서에 나중에 검수해야한다고 알려줘."** (2026-09-20)

정교함보다 **격리와 정직한 표시**를 우선한다.

### 채택한 잠정 산식

```
rarity_i = clip(1 − mean_j≠i Jaccard(V_i, V_j), 0, 1)
V = tokens(kw, title, desc) — 소문자화 · [^\W_]+ · 1글자 제외
```

범위는 3키로 좁혀진 검색 결과 집합. 히트 1개·빈 어휘는 `0.0`.

**격리** — `pinecone_svc.provisional_combo_rarities(hits)` 한 함수. docstring 첫 단어가 `잠정`. 통째로 교체 가능.

### 검수해야 할 것

`PROVISIONAL-combo-rarity.md` 에 질문 목록을 남겼다. 핵심:

- Jaccard 가 "조합 희소성"의 옳은 대리지표인가
- 어휘를 `kw`·`title`·`desc` 로 잡은 게 맞나 — `body` 는? c-TF-IDF 상위 어휘는?
- 범위를 검색 결과 집합으로 잡은 게 맞나 — 클러스터 전체가 아니라
- **설계는 이 상수를 STEP 07 소관으로 두었는데 현재 STEP 09 검색 시점에 계산한다** — 이 불일치를 어떻게 정리할 것인가
- `combo_rarity_threshold = 0.60` 을 현재 쓰지 않는다

---

## 하네스 상태 — 정직하게

| | |
|---|---|
| `phase` | `build` (review·browser-qa·verification·uat-gate 미실행) |
| `retry` | **3/3 소진.** 새 FAIL 을 기록할 수 없다 |
| 독립 리뷰 | T1~T5 전부 완료. **INTEG·RARITY 는 미실행 → 이 문서와 함께 즉시 착수** |
| 원장 | 18건 기록 |

**INTEG 는 독립 리뷰 없이 게이트를 통과해 커밋됐다.** T1~T5 에서 매 라운드 리뷰가 컨트롤러가 못 본 결함을 잡아냈다는 점을 생각하면 감수할 만한 생략이 아니었다. 사용자 지시("리뷰 포함해서 하네스대로 진행")에 따라 두 작업을 묶어 리뷰를 건다.

---

## 이 문서가 대체하는 것

없다. `03-plan.md` 의 T1~T13 은 그대로 유효하다. 이 문서는 **그 목록에 없던 두 작업을 추가로 기록**할 뿐이다.
