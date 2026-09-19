# T4f 독립 리뷰 — FAIL (major 1 · minor 3)

- 범위 `296155b` · 누적 `1fcf1f5..296155b` · 독립 Codex 세션 · 읽기 전용
- **Pinecone 반영 지연에 의존하던 세대·표식 결함 계열은 제거됐다.** 방향 전환은 유효하다.
- 10항 중 7 PASS · 2 부분충족 · 1 FAIL

## M1 — 지문이 선언만 덮고 벡터를 덮지 않는다

`known_baseline.py:54,76,87`

지문은 선언(id·text)만 해싱한다. 벡터는 base64·형상·유한성·영벡터만 검사한다. 따라서 **선언·지문을 그대로 두고 벡터 바이트만 바꾸면 검증을 통과한다.**

컨트롤러 재현:
```
정상 조회       1.0
벡터만 손상 후  0.0   ← 검증 통과, 조용히 틀린 값
```

리뷰어는 부분 쓰기 시나리오도 제시했다 — A 실행이 완전한 아티팩트를 쓴 뒤 B 실행이 앞부분(선언·지문)까지만 쓰고 중단하면, **B 의 선언 + A 의 벡터**를 가진 유효한 JSON 이 남는다. 실제 `save_known_baseline` 산출물 두 개(각 199바이트)를 173바이트 지점에서 결합해 재현했다.

```
mixed declaration: [{'id':'a','text':'new'}] vectors: [[0.0, 1.0]]
mixed artifact score: 0.0 expected: 1.0
```

`s3.py` 의 쓰기 비원자성(T1 확정 영역) 자체에 대한 지적이 아니라, **그것이 만든 손상을 새 검증 계약이 막지 못한다**는 지적이다.

→ 원인은 `CHANGE-007` 의 표현이다. "**선언의** 지문"이라고 적어 payload 를 범위에서 빠뜨렸다. `CHANGE-007 보정 1` 로 고친다.

## m1 — 빈 기준선에서 문서 입력 검증을 우회

`known_baseline.py:99` — `[]` 기준선에서 `[NaN]` 을 넘기면 검증 전에 `0.0` 을 반환한다. 컨트롤러 재현 확인.

## m2 — FakeIndex 가 SDK 가 거부하는 입력을 받아들인다

`test_embedding_meta.py:54-58,85-95`
```
fake top_k=0: []          SDK: PineconeValueError top_k must be between 1 and 10000
fake bad prefix: []       SDK: PineconeValueError prefix must contain only ASCII
```

## m3 — FakeIndex.update 가 입력 참조를 저장한다

`test_embedding_meta.py:47` — upsert/fetch/query 는 deepcopy 하는데 update 만 빠졌다. 호출 후 로컬 리스트를 바꾸면 저장된 값이 따라 바뀐다.

## PASS 항목

지문의 결정론성·순서 불변·text 변경 감지 · 세션 네 갈래 · 로드/계산 분리(문서마다 I/O 없음) · 구 기준선 심볼 완전 삭제 · **문서 경로 AST 동일**(`get_index`·메타 갱신·검색 함수) · 소유 범위.

정상 경로의 조용한 `0.0` 은 없다 — 선언 변경·아티팩트 부재·JSON 파싱 실패·세션 읽기 실패·키 부재 모두 예외다. 정상 빈 선언만 `0.0` 이다.

## FakeIndex 잔여 차이 (요약)

닫힌 것: id 문자열·ASCII·NUL·길이(네 메서드), 배치 전체 검증, sparse 명시적 거부, delete 선택자, list 반환형·빈 페이지, query metadata 플래그, sid 별 인덱스.
남은 것: m2(top_k·prefix 검증) · m3(update 참조 공유) · 메타 직렬화 왕복 미재현 · list 페이지 제어 · query 필터 연산자와 목록 메타 의미 · ANN 근사성 · 서버 한도 · 네트워크 실패 · stats 지연 · 반환 모델(합의된 잔여 차이).

## pytest — 아홉 번째

지정 명령 종료 코드 1. 읽기 전용 옵션: **95 passed / 102 errors**(임시 디렉터리). SDK 계약 파일 단독: **41 passed**.
**컨트롤러의 197 passed 를 독립 통과로 간주하지 않았다.**
