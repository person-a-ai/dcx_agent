#!/usr/bin/env python3
"""Backfill existing JSONL artifacts. Dry-run by default; --apply writes changes.

Run from backend: ./venv/bin/python ../scripts/migrate_doc_id.py [--session SID]
Local relative data paths are resolved against backend, independently of cwd.
The JSON report includes per-artifact counts and an aggregate summary. Skipped
records are retained verbatim as objects. Invalid JSON aborts before that file
is written; earlier successfully written files can safely be rerun.
"""

import argparse
import json
import os
from pathlib import Path
import re
import stat
import sys
import tempfile

BACKEND = Path(__file__).resolve().parents[1] / "backend"
sys.path.insert(0, str(BACKEND))

from app.services.naver import make_doc_id, hash_author, normalize_post_date
from app.services import s3 as storage


PATTERNS = {
    "crawl": r"[^/]+\.jsonl",
    "preprocessed": r"[^/]+\.jsonl",
    "classified": r"(?:relevant|irrelevant)_[^/]+\.jsonl",
    "clusters": r"cluster_[^/]+_[^/]+\.jsonl",
    "clusters_refined": r"data_[^/]+\.jsonl",
}


def migrate_record(record: dict) -> tuple[dict, str]:
    link = record.get("link")
    if not isinstance(link, str) or not link.strip():
        return dict(record), "skipped"
    result = dict(record)
    status = "preserved" if "doc_id" in record else "assigned"
    if status == "assigned":
        result["doc_id"] = make_doc_id(link)
    if "author_hash" not in result:
        # No observed author is available in legacy records. Never infer one.
        result["author_hash"] = hash_author(None)
    value = record.get("date")
    result["date"] = normalize_post_date(value) if isinstance(value, str) else None
    return result, status


def list_keys(prefix: str):
    if storage._USE_LOCAL:
        for item in storage.list_objects(prefix):
            yield item["Key"]
    else:
        # The public list_objects helper only returns the first S3 page.
        paginator = storage.s3.get_paginator("list_objects_v2")
        for page in paginator.paginate(Bucket=storage.settings.s3_bucket, Prefix=prefix):
            for item in page.get("Contents", []):
                yield item["Key"]


def read_records(key: str) -> list[dict]:
    # load_data is a prefix reader (locally it reads all sibling files) and
    # silently drops malformed lines. Neither behavior is safe for migration.
    if storage._USE_LOCAL:
        body = (storage._DATA_DIR / key).read_text(encoding="utf-8")
    else:
        stream = storage.s3.get_object(Bucket=storage.settings.s3_bucket, Key=key)["Body"]
        try:
            body = stream.read().decode("utf-8")
        finally:
            stream.close()
    records = []
    for number, line in enumerate(body.split("\n"), 1):
        if not line.strip():
            continue
        try:
            record = json.loads(line)
        except ValueError as exc:
            raise ValueError(f"{key}:{number}: invalid JSON; artifact not written") from exc
        if not isinstance(record, dict):
            raise ValueError(f"{key}:{number}: expected an object; artifact not written")
        records.append(record)
    return records


def save_records(key: str, records: list[dict]) -> None:
    if not storage._USE_LOCAL:
        storage.save_jsonl(key, records)
        return

    path = storage._DATA_DIR / key
    body = "\n".join(json.dumps(record, ensure_ascii=False) for record in records)
    mode = stat.S_IMODE(path.stat().st_mode)
    temporary = None
    try:
        # Same directory guarantees replacement stays on the same filesystem.
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", newline="\n",
                                         dir=path.parent, prefix=f".{path.name}.",
                                         suffix=".tmp", delete=False) as stream:
            temporary = Path(stream.name)
            stream.write(body)
            stream.flush()
            os.fchmod(stream.fileno(), mode)
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--session", help="Only migrate this session ID (default: all sessions)")
    parser.add_argument("--apply", action="store_true", help="Write changed artifacts (default: dry-run)")
    args = parser.parse_args(argv)
    if args.session is not None and (not args.session or args.session in {".", ".."}
                                     or "/" in args.session or "\\" in args.session):
        parser.error("--session must be a single session ID")
    if storage._USE_LOCAL and not storage._DATA_DIR.is_absolute():
        storage._DATA_DIR = BACKEND / storage._DATA_DIR

    summary = dict(artifacts=0, records=0, assigned=0, preserved=0, skipped=0, changed=0)
    artifacts = []
    for stage, pattern in PATTERNS.items():
        prefix = f"{stage}/" + (f"{args.session}/" if args.session else "")
        for key in sorted(set(list_keys(prefix))):
            if not key.startswith(prefix) or not re.fullmatch(f"{stage}/[^/]+/{pattern}", key):
                continue
            records = read_records(key)
            counts = dict(records=len(records), assigned=0, preserved=0, skipped=0, changed=0)
            migrated = []
            for record in records:
                result, status = migrate_record(record)
                migrated.append(result)
                counts[status] += 1
                counts["changed"] += result != record
            if args.apply and counts["changed"]:
                save_records(key, migrated)
            artifacts.append({"key": key, **counts})
            summary["artifacts"] += 1
            for name, value in counts.items():
                summary[name] += value
    print(json.dumps({"dry_run": not args.apply, "summary": summary, "artifacts": artifacts},
                     ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
