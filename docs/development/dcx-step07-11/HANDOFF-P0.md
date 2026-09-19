# 인계 — P0 (T1~T5) 완료분

브랜치 `impl/dcx-step07-11` · HEAD `6ebc529` · 테스트 **267 passed**
작성 2026-09-19 · 대상: STEP 07 이후를 별도로 개발한 쪽

---

## 1. 브랜치가 둘이다

| 브랜치 | 위치 | 내용 |
|---|---|---|
| `impl/dcx-step07-11` | `.worktrees/dcx-step07-11` | **이 문서의 대상.** T1~T5 백엔드 |
| `feat/dcx-step07-11` | 메인 체크아웃 | 목업·인터랙티브 프로토타입 설계 (`ccb42dc` 까지) |

합칠 때 두 갈래를 모두 고려해야 한다.

---

## 2. STEP 07 이후가 **반드시** 맞춰야 할 계약

### 2-1. STEP 06 산출물 — 파일이 셋이다 (⚠️ 계약 변경)

```
classified/{sid}/relevant_{ts}.jsonl     decision 이 auto | human 인 것만
classified/{sid}/irrelevant_{ts}.jsonl   동일
classified/{sid}/escalated_{ts}.jsonl    신설 · 검수 큐 · label_status="provisional"
classified/{sid}/run_{ts}.json           사이드카
```

**이전에는 `escalated` 가 잠정 라벨을 달고 `relevant_` 에 섞여 있었다.** `clustering.py:20` 과 `embedding.py:29` 가 `decision` 을 거르지 않고 읽어 **사람 검수 없는 문서가 임베딩·군집에 들어갔다.** 산출물 쪽에서 분리했으므로 소비자 코드는 고치지 않아도 된다 — 다만 **받는 문서 수가 줄어든다.**

**`counts` 의미 변경**

| 키 | 이전 | 현재 |
|---|---|---|
| `relevant` · `irrelevant` | 잠정 라벨 포함 | **확정 파일의 실제 저장 건수** |
| `escalated` | (없음) | 검수 큐 건수 · 큐 파일 건수와 일치 |
| `auto` · `human` | (없음) | 판정 경로별 건수 |

`total = auto + escalated + human` · `relevant + irrelevant = 확정분` · 세 파일 합 = 입력 수.

**기존 오염 산출물은 자동 정리되지 않는다.** 과거 `relevant_*.jsonl` 에 escalated 가 섞여 있다.

### 2-2. 레코드 필드

수집(T1) → 판정(T5) 을 거치면 레코드에 다음이 있다.

| 필드 | 출처 | 비고 |
|---|---|---|
| `doc_id` | T1 | `d_` + link 의 SHA-256 전체 hex (66자) |
| `author_hash` | T1 | `a_` + salted SHA-256 앞 8바이트. **원문이 없으면 `null`. 추측 금지** |
| `date` | T1 | `YYYY-MM-DD`. 불가면 `null` |
| `decision` | T5 | `auto` \| `escalated` \| `human` |
| `label` | T5 | `relevant` \| `irrelevant`. escalated 는 **검수 전 잠정값** |
| `reviewed_by` | T5 | 없으면 `null` |
| `relevance_score` | T5 | **relevant·irrelevant 양쪽에 붙는다** (이전에는 relevant 에만) |

`DCX_AUTHOR_SALT` 기본값은 공개 고정 문자열 `dcx-author-v1` 이다. **운영 배포에서 반드시 환경변수로 지정해야 한다.**

### 2-3. Pinecone — 메타 확장은 07/08 이 완성해야 한다

STEP 05 업서트는 **그 시점에 아는 것만** 쓴다.

```
벡터 id = doc_id                      (이전의 위치 기준 doc_{i+j} 를 대체)
메타     doc_id · author_hash · date + 기존 title · desc · kw · cafe · cluster
```

`cluster_id`(07) · `persona_id`(08) · `context_id` · `dist_centroid` · `band` 는 **아직 아무도 붙이지 않는다.** Pinecone 메타가 `None` 을 거부하므로 자리표시자도 두지 않았다.

**07/08 이 호출해야 할 것**

```python
pinecone_svc.update_doc_metadata(sid, doc_id, fields)
pinecone_svc.update_doc_metadata_batch(sid, [(doc_id, fields), ...])
```

부분 갱신이라 기존 메타와 벡터를 보존한다. 갱신 후 `fetch` 로 존재를 확인한다 — **Pinecone 은 없는 id 에도 200 을 돌려주므로** 이 확인이 없으면 실패를 성공으로 오인한다.

**이걸 연결하지 않으면 STEP 09 의 3키 필터가 빈 결과를 낸다.**

`context_id` 를 **어느 단계가 확정하는지 아직 정해지지 않았다.** 후속 계약으로 넘어간 항목이다.

### 2-4. known_insights 기준선 — Pinecone 이 아니다 (⚠️)

일곱 라운드에 걸쳐 Pinecone 에서 **분리**했다. 옛 네임스페이스를 가정한 코드가 있으면 거기서 깨진다.

```
sessions/{sid}/known_baseline.json
  version · dtype("<f4") · shape · insights[{id,text}] · fingerprint · integrity · vectors(base64)
```

**STEP 09 가 쓸 API**

```python
baseline = known_baseline.load_known_baseline(sid)      # 루프 밖에서 한 번
score    = known_baseline.similarity_to_known(vec, baseline)   # 문서마다, I/O 없음
```

`max_sim_to_known(vec, sid)` 는 호출마다 I/O 다. **루프에 넣지 마라.**

- 반환은 `[0,1]`. 음수 코사인은 0 으로 절단.
- `known_insights` 가 비면 `0.0` — 정상이며 이때 `quality == relevance` (QA-EDGE-002).
- 아티팩트 부재·손상·선언 불일치는 **예외**다. 조용한 `0.0` 은 없다.
- 선언을 고치고 STEP 05 를 다시 안 돌리면 `fingerprint mismatch` 로 거부된다.
- 로드된 기준선은 **배치 시작 시점의 스냅샷**이다. 배치 중 선언이 바뀌어도 감지하지 않는다.

`known_insights` 의 id 는 `ki_` + 16자리 hex. 클라이언트 id 는 **1~512자 ASCII·NUL 없음**일 때만 보존된다.

### 2-5. 인덱스 이름

```
무손실 sid   cx-{slug}            (기존 인덱스 보존)
손실 있음    cxh-{sha256(sid)[:8]}-{slug}
```

접두사가 달라 구조적으로 충돌하지 않는다. 이전에는 `A`/`a`, `a_b`/`a-b`, 42자 초과가 같은 인덱스로 뭉개졌다.

### 2-6. STEP 06 임계는 주입 불가

`escalate_threshold` 는 `alpha` 에서 split conformal 로 계산된다. **body·query·서비스 config 어디로도 주입할 수 없다** (422 / error).
`POST /api/train` 은 `alpha` 를 받는다(`0 < α < 1`, 기본 0.03).

**보장의 성격** — 교환가능성을 전제한 **주변(marginal) 커버리지**다. `P(Y∉C(X)) ≤ α` 이지 `P(오판 | auto) ≤ α` 가 **아니다.** α 를 "자동 판정분의 오류율"로 읽으면 검수 예산을 잘못 잡는다.
사이드카의 `guarantee_assumptions_verified` 는 **항상 false** 다 — 교환가능성은 검증한 적 없다.

---

## 3. 마이그레이션 (병합 전에 실행)

| 대상 | 조치 |
|---|---|
| 기존 수집 레코드 | `scripts/migrate_doc_id.py` — **dry-run 완료(6,102건 · skipped 0), `--apply` 미실행** |
| 기존 Pinecone 기준선 | `known_insights` 네임스페이스·세대·표식 **수동 삭제.** 아무도 읽지 않으므로 무해하나 잔존 |
| 기존 `known_baseline.json` | `integrity` 필드가 없으면 거부된다 → STEP 05 재실행 |
| 이름이 바뀌는 세션 | 대문자·언더스코어·42자 초과 sid 는 새 인덱스로 재임베딩. 구 인덱스 수동 폐기 |
| 레거시 `doc_N` 벡터 | STEP 05 재실행 시 자동 정리 |
| 오염된 `relevant_*.jsonl` | escalated 가 섞여 있음. 재실행 또는 수동 정리 |

현재 실데이터는 `test_` 세션 6개뿐이라 실질 영향은 작다.

---

## 4. 환경

```bash
# 두 venv 모두 pinecone 10.0.0 으로 교체됨 (pinecone-client 6.0.0 은 import 시 예외를 던지는 스텁)
# requirements.txt: pinecone>=10,<11
```

메인 체크아웃은 Python 3.12.3, 워크트리는 3.13.13 이다. 메인 체크아웃에 `requests` 의존성 버전 경고가 있다(미해결).

---

## 5. 이월된 위험

- **실제 Pinecone 서버 연동 미검증.** API 키가 없어 호출 형태·반환형까지만 맞췄다. 키가 있는 환경에서 한 번 돌려봐야 한다.
- **실데이터 마이그레이션 `--apply` 미실행.**
- **프런트엔드 UI 는 브라우저 QA 대기.** 테스트 러너가 없어 `tsc` + `eslint` 로만 막혔다. `QA-E2E-002`(known_insights 재진입) 미검증.
- **리뷰어 환경에서 pytest 실행 불가** — Codex 샌드박스가 읽기 전용 리뷰 작업에 워크스페이스를 읽기 전용으로 마운트한다. 모든 테스트 근거는 컨트롤러 실행 결과다.
- `s3.py` 의 쓰기가 원자적이지 않다(T1 확정 영역). 기준선 아티팩트는 무결성 값으로 **검출**하지만 **방지**하지는 못한다.
- 검수 큐를 소비해 사람 판정을 되먹이는 경로가 없다. 큐 파일만 만들어 둔 상태다.
- α 0.03 의 실측 근거 없음 · 캘리브레이션 표본 층화 정책 미정 — 목업이 **미결**로 표시한 항목이며 발명하지 않았다.
- 프런트 `start/page.tsx` 에만 Person A 토큰을 지역 정의했다. 앱 전체는 Tailwind stone/indigo 라 이 구획만 톤이 다르다.

---

## 6. 계획 개정 이력

승인된 `03-plan.md`·`QA_PLAN` 은 하네스가 해시로 고정하므로 덮어쓰지 않았다. 아래가 정본이다.

| 문서 | 내용 |
|---|---|
| `CHANGE-001-T1` | author_hash 4→8바이트 · 기준 6을 메타 필드로 축소 · doc_id 66자 유지 |
| `CHANGE-002-T3` | known_insights id 를 순차 카운터에서 불투명 id 로 |
| `CHANGE-003-T3` | id 64비트 확대 · 유일성 계약 명시 |
| `CHANGE-004-T4` | 기준선 교체 안전성 · id ASCII · 고아 벡터 정리 · 인덱스 이름 |
| `CHANGE-005-T4` | SDK 반환형 · 반영 지연 감수 · 검증 분리 |
| `CHANGE-006-T4` | 세대 네임스페이스 (이후 CHANGE-007 로 폐기) |
| `CHANGE-007-T4` | **기준선을 Pinecone 에서 분리** + 보정 1(무결성이 payload 까지) |

각 Task 의 리뷰 기록은 `reviews/` 에 있다.
