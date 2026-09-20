# STORAGE-fix 재리뷰 — FAIL (major 1)

- 범위 `3b1a1bd` · 누적 `4971ada..3b1a1bd` · 독립 Codex 세션 · 읽기 전용
- **로컬 임시파일 은폐는 보완됐으나 S3 갈래가 통째로 빠졌다.**

## PASS 항목

| | |
|---|---|
| 잠금 위치 | 데이터 루트 안 `.storage-locks/`. 부모 쓰기 권한 불필요. 잠금 파일도 로컬 읽기에서 숨겨짐 |
| 권한 보존 | `stat.S_IMODE` → `os.fchmod` → fsync 순서가 `migrate_doc_id.py` 와 **같다**. 새 파일은 통상 0600, umask 로 더 제한될 수 있음. 소유자·ACL 보존은 아님 |
| 교체 후 fsync 실패 | **수용 가능** — 아래 판단 참조 |
| `StorageOutcomeUnknown` | **보수적 분류로 안전.** 아래 판단 참조 |
| 거짓 docstring | `StorageConflict`·`save_json_cas` 의 무조건 미적용 보장 제거됨. 같은 보장이 남은 곳 없음 |
| README | 감사 삭제·CAS 부재 설명 교체. 구 워커 전부 종료·이전 잠금 위치 사용 워커 포함·코드만 롤백 불가 명시 |
| 회귀 | 로컬 잠금 안 비교·교체, S3 조건부 PUT, 감사 intent 보존과 `applied_audits` 동시 저장, 엄격 읽기 실패 전파 유지 |
| 소유 범위 | 3개 파일뿐 |

## major — S3 읽기·목록·변경 경로에 예약 이름 처리가 없다

누락: `_s3_load_data`·`_s3_load_json`·`_s3_list_objects`·`_s3_list_prefixes`·공개 별칭·`load_json_versioned`·`list_objects_strict`·`save_json_cas`.

리뷰어가 메모리 S3 대역으로 확인:
```
_s3_load_data        → [{'internal': True}]
_s3_list_objects     → [{'Key': 'x/.storage-orphan'}]
_s3_list_prefixes    → ['x/.storage-locks/']
load_json_strict     → {'internal': True}
load_json_versioned  → ({'internal': True}, '"v"')
list_objects_strict  → [{'Key': 'x/.storage-orphan'}]
```
`x/.storage-middle/a.json` 처럼 **중간 구성요소가 예약 이름인 키**도 S3 저장·CAS·삭제에 그대로 전달된다.

`list_prefixes_strict` 는 **정의되어 있지 않다.**

**단, S3 저장 구현 자체는 로컬 임시파일을 만들지 않는다.** 정상 S3 저장만으로 문서가 두 배가 되지는 않는다. 위험은 같은 이름 객체가 외부에서 반입되거나 이미 존재하는 경우, 그리고 백엔드 간 계약 불일치다.

## 5번 판단 — 성공 반환 + 내구성 경고는 수용 가능

`os.replace` 이후에는 새 값이 이미 보인다. 이를 평범한 실패로 반환하면 호출자가 재실행해 **버전·감사를 중복 생성**할 수 있다.

다만 경고를 놓친 호출자는 영구 저장 완료로 오해할 수 있다. 감사와 상태가 별도 파일이라 크래시 후 복구 결과도 달라질 수 있다.
향후에는 `applied=true, durability=unknown` 같은 **구조화된 결과**가 로그 경고보다 낫다. **일반 실패 예외로 되돌리는 것은 개선이 아니다.**

## 6번 판단 — 안전하나 정확한 적용 판정기는 아니다

botocore `endpoint.py` 가 정상 응답 처리에서 `attempts - 1` 을 `RetryAttempts` 에 기록한다.

- `RetryAttempts == 0` 은 **그 SDK 호출**의 재전송이 없었다는 근거다. 이전 호출자의 시도까지 설명하지 않는다.
- 메타데이터가 모든 예외·대역에서 존재하지는 않는다. 누락 시 unknown 처리는 타당하다.
- 첫 시도가 연결 전 실패하고 두 번째가 412 면 **실제로는 미적용인데 unknown** 이 된다 — 불필요한 재조회를 부르는 보수적 오분류.
- 최종 적용 여부는 상태·감사 ID 로 대조해야 한다.

## 후방 호환 — 실제 위험이다

기존 저장 API 는 `.storage-*` 를 거부하지 않았으므로 **외부 적재 데이터에는 있을 수 있다.** 앱 생성 키에서는 충돌을 못 찾았으나 운영 데이터 부재를 입증한 것은 아니다. **전환 전 기존 키 점검이 필요하다.**

## 성능

반복 측정 기준 약 **50~92% 증가**. 저장당 파일·디렉터리 fsync, 레지스트리 편집당 감사와 상태 두 번 저장이 비용을 늘리는 구조는 맞다.
다만 전체 테스트 시간만으로 fsync 가 원인이라 확정하거나 실사용 장애라고 판정할 수 없다. **빈번한 동일 키 저장이나 느린 디스크에서는 잠금 대기가 누적될 수 있으므로 실제 저장량에서 측정이 필요하다.** 별도 major 로 지정하지는 않는다.

## pytest

지정 명령은 임시 디렉터리 실패로 수집 전 중단. **`.tmp/pytest-full.txt` 의 563 passed 는 컨트롤러 실행 결과이며 독립 통과가 아니다.**
