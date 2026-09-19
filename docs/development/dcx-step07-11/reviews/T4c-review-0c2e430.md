# T4c 재리뷰 — FAIL

- 범위 `0c2e430` · 누적 `1e0f945..a009d80` · 독립 Codex 세션 · 읽기 전용
- 판정 **FAIL** — 결정 8건의 수정은 들어갔으나 **실제 SDK 반환형 불일치로 정상 데이터 경로가 런타임에 깨진다**

## major 1 (차단) — `Index.list()` 반환형 불일치

`pinecone_svc.py:23` · `embedding.py:90`

실제 SDK:
```python
def __iter__(self) -> Iterator[ListItem]:
    return iter(self.vectors)
```

`for id in page` 는 **`ListItem` 객체**를 내놓는다. 문자열이 아니다. 공식 예제도 `[item.id for item in page.vectors]` 다.

```
known_ids     TypeError: unhashable type: 'ListItem'
replace       TypeError: unhashable type: 'ListItem'
legacy_regex  TypeError: expected string or bytes-like object, got 'ListItem'
```

영향:
- 기존 기준선이 있는 상태의 교체는 `incomplete` 를 남긴 뒤 실패한다. 재실행해도 같은 지점에서 막힌다.
- 빈 기준선에 처음 넣는 것은 되지만 이후 `max_sim_to_known` 의 건수 확인이 실패한다.
- `doc_N` 레거시가 있으면 정리 중 예외로 작업이 `error` 가 된다.

**`FakeIndex` 가 문자열 배열을 내놓아 이 결함을 가렸다**(`test_embedding_meta.py:31`). 가짜의 존재 이유가 충실도인데 반환 형태를 맞추지 않았다 — 컨트롤러가 지시에서 형태를 명시하지 않은 것이 원인이다.

## major 2 — 완료 표식·건수로는 최신성을 보장하지 못한다

`embedding.py:32` · `pinecone_svc.py:122`

같은 id 의 내용만 바꾸면 건수도 표식도 정상인데 검색에는 이전 벡터가 보일 수 있다. 지연 응답을 주입한 재현에서 `0.0` 이어야 할 유사도가 `1.0` 이었다.

Pinecone 은 최신성을 건수로 증명할 수 없다고 문서화하고 있다(LSN 은 네임스페이스별). **교체 중 비원자성이 아니라 완료 후에도 이전 기준선이 반환되는 문제다.**

→ `CHANGE-005` 결정 4로 **문서화하고 감수**한다(사용자 결정).

## major 3 — 해시 접미사 이름이 일반 sid 와 충돌

`pinecone_svc.py:14`
```
A          → cx-a-559aead0
a-559aead0 → cx-a-559aead0     충돌
```
두 세션이 같은 인덱스·네임스페이스를 쓴다. 문서가 섞이고 한쪽의 기준선 교체가 다른 쪽을 지울 수 있다.

## minor

- **건수 검사 오탐** (`pinecone_svc.py:127`) — 표식이 먼저 보이고 id 목록 반영이 늦으면 정상 쓰기도 즉시 거부된다. 재시도·대기가 없다. 명시적 0건도 삭제 반영 전에는 일시적으로 예외다.
- **성능** — `max_sim_to_known` 이 문서마다 클라이언트 생성·`list_indexes`·표식 fetch·전체 목록·query 를 반복한다. 기준선이 5~10건이라 목록 크기보다 **왕복 횟수**가 문제다. T8 에서 반드시 처리해야 한다.
- **마이그레이션 절차 부재** — 정본에 규칙은 있으나 기존 세션 재생성 절차·이름 변경 인덱스 폐기 절차가 없다.

## 확인된 정상 항목

- 표식 벡터가 유사도 계산에 섞이는 경로는 **없다**(네임스페이스 3개가 모두 명시적).
- 시작 표식 쓰기 실패 시 기준선 변경 전에 중단한다.
- 결정 1(ASCII)·3(세션 네 갈래)·7(없는 문서 갱신 감지)·8(버전 범위)은 정상 반영.
- `VectorFactory.build` 테스트는 실제 검증 본문을 실행하는 실질적 테스트다. 반면 `list` 테스트는 시그니처 바인딩뿐이라 이번 결함을 못 잡았다(`test_pinecone_sdk.py:42,54,68`).
- FakeIndex 의 없는 id 갱신 통과·ASCII 검사·`fetch` 반환 구조는 실제와 맞다. **`list` 페이지 원소 타입만 다르다.**

## pytest 실행 — 여섯 번째 실패

컨트롤러가 워크스페이스 안에 만든 `.tmp` 를 지정했으나 **이번 세션은 워크스페이스까지 읽기 전용**이었다.
```
FileNotFoundError: No usable temporary directory found in
['.../.tmp', '/tmp', '/var/tmp', '/usr/tmp', '.../backend']
```
캡처·캐시·바이트코드 쓰기를 끈 대체 실행: 전체 75 passed / 63 errors, 대상 2파일 48 passed.
**컨트롤러의 138 passed 를 독립 통과로 간주하지 않았다** — 올바른 판단이다.

## 소유 범위

`0c2e430` 은 정확히 지정 7개 파일. 누적은 `.gitignore` 포함 8개. 금지 영역에 diff 없음.
