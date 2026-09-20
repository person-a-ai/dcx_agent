# INTEG + RARITY 독립 리뷰 — FAIL

- 범위 `d0aba24` 머지 · `fdb39f7` INTEG · `cf49413` RARITY · 누적 `f038247..7d6465b`
- 독립 Codex 세션 · 읽기 전용 · 판정 **FAIL** (major 1 · minor 1)
- **INTEG 는 커밋 시점에 리뷰가 없었다. 이것이 그 빠진 리뷰다.**

## 12항 — 10항 PASS

머지 충돌 해소 · `update_context_mappings` · 기준선 강화 한정 · 라우터 등록 · 낡은 전제 테스트 수정 · Lane B 소유 범위 · rarity 격리 · 잠정 표시 · rarity 경로 한정 · 검수 문서 — **전부 PASS.**

특히 확인된 것:
- `update_context_mappings` 가 P0 의 `doc_id` 벡터 id 계약에 맞게 해소하고 부분 갱신하며, 각 문서의 scope 를 검색으로 확인한다. 빈 목록은 I/O 없이 반환. **영구 미반영도 잠시 재시도하지만 성공으로 오인하지 않는다.**
- 무필터·빈 dict·키워드 전용 호출은 기준선을 읽지 않고 `include_values=True` 도 보내지 않는다.
- 수정된 Evidence 테스트는 **원인 예외 객체 동일성**까지 확인하며, 동기화를 건너뛰거나 예외를 삼키면 실패한다.

## major — 실제 Evidence 경로는 `KeyError('dims')` 로 여전히 막힌다

`embedding.py:58` 의 STEP 05 메타에 `dims` 가 없고 이번 배선도 만들지 않는다. 그런데 `evidence.py:127` 이 `hit['dims']` 를 **필수로** 읽는다.

재현: 정상 메타·벡터를 가진 `d2` 에 매핑 적용 → 가시성 확인 성공 → 강화 검색으로 `max_sim_to_known`·`combo_rarity` 부착 → `build_package` 호출 → **`KeyError: 'dims'`**.

**컨트롤러의 통합 테스트(`test_integration_wiring.py:174`)가 `dims` 를 직접 주입해 이 누락을 가렸다.** 따라서 "RARITY 로 실제 Evidence 수집을 뚫었다"는 결론은 성립하지 않는다.

### 원인 — 설계와 계획서의 불일치

```
02-design.md:54  메타 확장에 dims 포함
03-plan.md:36    T4 RED 에서 dims 누락
```

컨트롤러가 계획서를 따라 T4 를 지시했고 `dims` 가 빠졌다. **`combo_rarity` 와 같은 계열이다 — 설계에 있는데 생산자가 없는 개념.**

## minor — 키워드 필터의 값 검증 누락

`pinecone_svc.py:178` 이 dict 값만 검증한다.
```
context_id=''                              → 검색 실행 후 []
filters={'cluster_id':'CL0'}, context_id=' ' → 강화 검색 실행 후 []
filters={'context_id':''}                  → 검색 전 ValueError
```
범위가 넓어지지는 않지만 **같은 잘못된 입력이 전달 방식에 따라 정상 빈 결과로 처리된다.**

## 10번(퇴화 경우) 판단 — 잠정 수용

`[{'kw':'alpha'}, {}] → [1.0, 0.0]`. 비교 가능한 어휘가 하나뿐인데 최대 가점을 준다. 지표 해석상 문제는 있으나 **문서화·테스트 고정됐고 사용자가 승인한 잠정 범위**라 차단 결함으로 분류하지 않는다.

**실측 검수 시 우선 판단할 것**: 빈 어휘를 비교 모집단에서 제외하고, 유효 표본이 1 이하면 `0.0` 으로 처리할지.

## pytest

지정 명령은 임시 디렉터리 생성 실패로 수집 전 중단. **`.tmp/pytest-full.txt` 의 445 passed 는 컨트롤러 실행 결과이며 독립 통과로 주장하지 않았다.** 리뷰어는 실제 함수 본문을 추출해 메모리에서 위 결함들을 재현했다.
