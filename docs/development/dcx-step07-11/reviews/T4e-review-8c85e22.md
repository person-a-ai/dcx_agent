# T4e 재리뷰 — FAIL

- 범위 `8c85e22` · 누적 `fce7c1f..8c85e22` · 독립 Codex 세션 · 읽기 전용
- 판정 **FAIL** — major 2건. FakeIndex 8항목 중 6항목 충족.

## 결정 4건

| | 판정 |
|---|---|
| 1 세대 전환 | **FAIL** — 표식·통계 지연 시 단일 작성자도 세대 번호를 재사용 |
| 2 id 계약 | PASS — 1~512자 ASCII·NUL 제외, `reserved_ids` 동일 적용 |
| 3 FakeIndex 8항목 | **미완료** — 6항목 충족. `fetch`·`delete` id 검증 누락, 통계의 네임스페이스 출현 지연 미표현 |
| 4 핸들 수명 | **FAIL** — 낡은 표식이 보이면 빈 핸들이 전환 후에도 `0.0` |

## major 1 — 단일 작성자 연속 실행에서 세대 번호 재사용

`pinecone_svc.py:53` · `embedding.py:16`

1. 빈 인덱스에 `old` 동기화 → 세대 1
2. 다음 실행의 `fetch` 가 이전 표식을, `describe_index_stats` 가 새 네임스페이스를 아직 반환하지 않음
3. `new` 동기화 → allocator 가 **다시 1** 선택 → 같은 네임스페이스에 추가, 표식은 `ids=["new"]`
4. cleanup 은 활성 세대 1을 제외하므로 `old` 를 안 지움

```
reuse marker: {'state':'complete','count':1,'ids':['new'],'generation':1}
reuse stored: ['new', 'old']
ValueError Known insight baseline ID set mismatch
ValueError Known insight baseline ID set mismatch     ← 지연 해소 후에도 복구 안 됨
```

**동시 작성자를 전제하지 않는다.** 코드 주석의 "이전 표식이 보일 때까지 기다린다"는 조건을 실제 호출 경로가 수행하지 않는다.

## major 2 — 낡은 표식 + 빈 기준선이 정상 `0.0`

`pinecone_svc.py:213,224`

`[]` 로 빈 기준선 세대 1 생성 → 표식 fetch 지연 → `new` 로 세대 2 전환 완료 → 옛 빈 핸들 조회 또는 낡은 표식으로 새 핸들 검증

```
empty old handle: 0.0
fresh validation stale marker: 0.0
```

`count == 0` 이면 실제 조회 없이 반환하므로 전환을 감지할 근거가 없다. 전환 후 무효화가 **"최신 표식을 관측했을 때만"** 보장된다.

## FakeIndex 잔여 차이 (핵심만)

| | |
|---|---|
| ① id 검증 | `upsert`·`update` 는 닫힘. **`fetch`·`delete` 누락** |
| ⑧ 지연 모형 | **미완료** — stats 가 항상 현재 네임스페이스를 반환해 새 네임스페이스 출현 지연을 표현 못 함. **major 1 을 숨겼다** |
| ②③④⑤⑥⑦ | 충족 |
| sparse 입력 | factory 가 받아들인 뒤 저장 시 `sparse_values` 를 버린다 — 조용한 손실 |
| 반환형 차이 | 합의된 잔여 차이로 인정 |

## 회귀

3키 필터 · 네임스페이스 격리 · `doc_id` 안정성 · `author_hash=None` · 세션 네 갈래 · 레거시 `doc_N` · `cx-`/`cxh-` · 없는 문서 갱신 감지 — **전부 통과.**
id 집합 비교는 같은 건수·다른 id 를 정확히 거부한다.

## pytest — 여덟 번째

지정 명령 종료 코드 1(임시 디렉터리). 읽기 전용 옵션: 전체 **135 passed / 63 errors**, 대상 2파일 **108 passed**.
**컨트롤러의 198 passed 를 독립 통과로 간주하지 않았다.**

## 판단 — 문제 선택이 틀렸다

T4 는 다섯 라운드에 계획 개정 3회(`CHANGE-004`·`005`·`006`)를 썼고, 결함은 매번 **같은 계열**이다 — CAS 도 read-your-writes 보장도 없고 실물 검증도 불가능한 저장소 위에 선형화된 포인터 전환을 쌓는 것.

**기준선은 5~10문장이고 원본은 이미 `session.json` 에 권위 있게 있다.** 10건짜리 데이터의 진실 원천을 Pinecone 으로 삼은 것이 원인이다.

→ `CHANGE-007` 로 기준선을 Pinecone 에서 뺀다(사용자 결정).
