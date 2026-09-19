# T2 재리뷰 — PASS

- 대상 범위 `e3d5ac7..7e2ee5a` (직전 FAIL 기록 이후 수정 커밋)
- 리뷰어 독립 Codex 세션 (구현 세션 재사용 안 함) · 읽기 전용
- 판정 **PASS** — 직전 major 2건 해소

## 직전 FAIL 2건의 처리

| 결함 | 수정 | 리뷰어 확인 |
|---|---|---|
| 비원자적 덮어쓰기 — 쓰기 실패 시 원본 소실 | 같은 부모 디렉터리 임시파일에 write → flush → fchmod(원본 권한) → fsync → close → `os.replace` | `migrate_doc_id.py:100-108`. 교체 전 실패는 대상 파일을 건드리지 않음 |
| `body.splitlines()` 가 U+2028·U+0085 에서 분할 | `body.split("\n")` | `:76-85`. 마이그레이션 경로에 `splitlines` 잔존 없음 |

## 중점 확인 항목 (Controller 가 명시 지정)

- **`finally` 의 `temporary.unlink(missing_ok=True)` 가 방금 쓴 파일을 지울 위험** — 없음. `temporary` 는 임시 경로 문자열이고 `os.replace` 가 이 변수를 대상 경로로 바꾸지 않는다. 교체 성공 후의 unlink 는 이미 사라진 경로에 대한 호출이며 `missing_ok=True` 로 무해. `:111`
- **디렉터리 엔트리 fsync 부재** — 사실. `:107` 은 파일 내용만 동기화한다. 일반적인 쓰기 예외에는 충분하지만 **전원 장애 후 교체 유실은 막지 못한다.** 이번 수용 범위 밖으로 남긴다.
- **신규 키에 `path.stat()` 실패** — `:96` 에서 `FileNotFoundError`. 다만 CLI 는 기존 키를 열거 → 읽기 → 같은 키에 저장하므로 정상 경로에 신규 생성이 없다. 실패 지점도 임시파일 생성 이전이라 잔여물이 없다.
- **신규 테스트 5건의 실질성** — 함수 4개 · 매개변수화로 실행 5건. write 실패 케이스는 임시파일에 일부 내용을 쓰고 flush 한 뒤 예외를 던지고, replace 실패 케이스는 임시파일의 JSON·doc_id·대상 경로·교체 전 원본을 모두 검사한 뒤 예외를 던진다. 저장 진입 전에 실패하는 껍데기 테스트가 아니다.
- **`backend/app/**` 미변경** — 이번 커밋과 누적 범위 모두 diff 없음. `s3.py` 포함.

## 수용 기준 10항

10항 전부 충족. 근거는 리뷰어 표 참조 (`M` = `scripts/migrate_doc_id.py`, `T` = `backend/tests/test_migrate.py`).

## 검증 실행 한계 — 기록해 둔다

리뷰어 환경에서 지정 테스트 명령이 **실행되지 않았다.** 21건 전부 `tmp_path` 설정 중 `No usable temporary directory found` 로 중단했고, 리뷰어는 이를 통과로 보고하지 않았다. 대신 인메모리로 변환·Unicode·멱등·dry-run·부분 재실행과 write/flush/fchmod/fsync/close/replace 각 단계 실패 시 제어 흐름을 확인했다.

**실제 파일시스템에서의 실행은 Controller 가 직접 수행했다.**

```
pytest: 47 passed (기존 42 + 신규 5)
compileall: exit 0

[결함2] U+2028 포함 본문 파싱   레코드 1건 · 본문 온전 True
[결함1] os.replace 에 OSError   예외 전파 · 원본 sha256 동일 · 임시파일 정리됨
```

## 남는 위험 (이번 범위 밖 · 후속 판단 필요)

- 디렉터리 fsync 부재 → 전원 장애 시 교체 유실 가능
- 동시 수집·수정에 대한 잠금 부재 (`:132-141`)
- 권한 비트만 보존 · 소유자·ACL 미보존 (`:96,106`)
- 실제 S3 쓰기 실패 경로는 미검증 (로컬 경로만 확인)
- **실데이터 dry-run 미실행** — `--apply` 이전에 반드시 선행
