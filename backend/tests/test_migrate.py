import importlib.util
from contextlib import contextmanager
import io
import json
from pathlib import Path
from unittest.mock import Mock

import pytest

from app.services.naver import make_doc_id
from app.services import s3


@pytest.fixture
def migration(tmp_path, monkeypatch):
    path = Path(__file__).resolve().parents[2] / "scripts/migrate_doc_id.py"
    spec = importlib.util.spec_from_file_location("migrate_doc_id", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.setattr(s3, "_DATA_DIR", tmp_path)
    return module


def test_backfill_matches_t1_and_preserves_fields(migration):
    original = {"link": "https://cafe.naver.com/a/1/?x=한글", "date": "20260502",
                "text": "본문", "nested": {"tags": [1, 2]}}
    result, status = migration.migrate_record(original)
    assert status == "assigned"
    assert result == {**original, "doc_id": make_doc_id(original["link"]),
                      "author_hash": None, "date": "2026-05-02"}
    assert "doc_id" not in original


def test_existing_values_and_idempotence(migration):
    record = {"link": "url", "doc_id": "existing", "author_hash": "a_existing",
              "date": "2026-05-02"}
    assert migration.migrate_record(record) == (record, "preserved")
    first, _ = migration.migrate_record({"link": "url"})
    assert migration.migrate_record(first) == (first, "preserved")


@pytest.mark.parametrize("value, expected", [
    ("20260502", "2026-05-02"), ("2026-05-02", "2026-05-02"),
    ("20260230", None), ("garbage", None), (None, None), (20260502, None),
])
def test_dates(migration, value, expected):
    result, _ = migration.migrate_record({"link": "url", "date": value})
    assert result["date"] == expected


@pytest.mark.parametrize("record", [{}, {"link": ""}, {"link": None},
                                     {"link": "  "}, {"doc_id": "keep"}])
def test_missing_link_is_untouched(migration, record):
    assert migration.migrate_record(record) == (record, "skipped")


def test_cli_dry_run_apply_summary_and_exact_artifacts(migration, capsys):
    keys = ["crawl/s1/1.jsonl", "crawl/s1/2.jsonl", "preprocessed/s1/1.jsonl",
            "classified/s1/relevant_1.jsonl", "classified/s1/irrelevant_1.jsonl",
            "clusters/s1/cluster_0_1.jsonl", "clusters_refined/s1/data_1.jsonl"]
    for key in keys:
        s3.save_jsonl(key, [{"link": key}, {"link": key, "doc_id": "keep"}, {}])
    s3.save_jsonl("crawl/s2/1.jsonl", [{"link": "other"}])
    s3.save_jsonl("classified/s1/metadata.jsonl", [{"link": "ignored"}])
    before = {p: p.read_bytes() for p in s3._DATA_DIR.rglob("*") if p.is_file()}
    assert migration.main(["--session", "s1"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["summary"] == {"artifacts": 7, "records": 21, "assigned": 7,
                                  "preserved": 7, "skipped": 7, "changed": 14}
    assert report["dry_run"] is True
    assert all(p.read_bytes() == body for p, body in before.items())
    assert migration.main(["--session", "s1", "--apply"]) == 0
    capsys.readouterr()
    for key in keys:
        rows = [json.loads(line) for line in (s3._DATA_DIR / key).read_text().splitlines()]
        assert len(rows) == 3
        assert rows[0]["doc_id"] == make_doc_id(key)
        assert rows[1]["doc_id"] == "keep"
        assert rows[2] == {}
    once = {p: p.read_bytes() for p in before}
    migration.main(["--session", "s1", "--apply"])
    assert json.loads(capsys.readouterr().out)["summary"]["changed"] == 0
    assert all(p.read_bytes() == body for p, body in once.items())
    for key in ["crawl/s2/1.jsonl", "classified/s1/metadata.jsonl"]:
        assert (s3._DATA_DIR / key).read_bytes() == before[s3._DATA_DIR / key]


def test_invalid_json_never_overwrites(migration):
    path = s3._DATA_DIR / "crawl/s1/1.jsonl"
    path.parent.mkdir(parents=True)
    body = '{"link":"url"}\nBROKEN'
    path.write_text(body)
    with pytest.raises(ValueError):
        migration.main(["--apply"])
    assert path.read_text() == body


def test_s3_paginated_listing_and_exact_read(migration, monkeypatch):
    client = Mock()
    client.get_paginator.return_value.paginate.return_value = [
        {"Contents": [{"Key": "crawl/s1/1.jsonl"}]},
        {"Contents": [{"Key": "crawl/s1/2.jsonl"}]}]
    client.get_object.return_value = {"Body": io.BytesIO(b'{"link":"url"}')}
    monkeypatch.setattr(s3, "_USE_LOCAL", False)
    monkeypatch.setattr(s3, "s3", client)
    assert list(migration.list_keys("crawl/")) == ["crawl/s1/1.jsonl", "crawl/s1/2.jsonl"]
    assert migration.read_records("crawl/s1/1.jsonl") == [{"link": "url"}]
    client.get_object.assert_called_once_with(Bucket=s3.settings.s3_bucket, Key="crawl/s1/1.jsonl")


def disk_snapshot(root):
    return {str(path.relative_to(root)): path.read_bytes() if path.is_file() else None
            for path in root.rglob("*")}


def test_unicode_line_separators_remain_one_record(migration, capsys):
    key = "crawl/s1/1.jsonl"
    record = {"link": "https://x/1", "body": "앞줄\u2028중간\u0085뒷줄"}
    s3.save_jsonl(key, [record])
    path = s3._DATA_DIR / key
    path.write_bytes(b"\n" + path.read_bytes() + b"\n\n")
    assert migration.read_records(key) == [record]
    assert migration.main(["--apply"]) == 0
    assert json.loads(capsys.readouterr().out)["summary"]["assigned"] == 1
    assert migration.read_records(key) == [
        {**record, "doc_id": make_doc_id(record["link"]), "author_hash": None, "date": None}]


@pytest.mark.parametrize("failure_stage", ["write", "replace"])
def test_atomic_write_failure_preserves_original(migration, monkeypatch, failure_stage):
    key = "crawl/s1/1.jsonl"
    s3.save_jsonl(key, [{"link": "https://x/1", "body": "원본"}])
    path = s3._DATA_DIR / key
    before = disk_snapshot(s3._DATA_DIR)
    original = path.read_bytes()
    attempts = []

    if failure_stage == "write":
        real_temporary_file = migration.tempfile.NamedTemporaryFile

        @contextmanager
        def failing_temporary_file(*args, **kwargs):
            with real_temporary_file(*args, **kwargs) as stream:
                real_write = stream.write

                def partial_write(body):
                    real_write(body[:10])
                    stream.flush()
                    attempts.append(Path(stream.name).read_bytes())
                    assert path.read_bytes() == original
                    raise OSError("injected partial write failure")

                stream.write = partial_write
                yield stream

        monkeypatch.setattr(migration.tempfile, "NamedTemporaryFile", failing_temporary_file)
    else:
        def failing_replace(source, destination):
            assert Path(source).parent == path.parent
            assert Path(destination) == path
            rows = [json.loads(line) for line in Path(source).read_text().split("\n")]
            assert rows[0]["doc_id"] == make_doc_id("https://x/1")
            attempts.append(Path(source).read_bytes())
            assert path.read_bytes() == original
            raise OSError("injected replace failure")

        monkeypatch.setattr(migration.os, "replace", failing_replace)

    with pytest.raises(OSError, match="injected"):
        migration.main(["--apply"])
    assert attempts and attempts[0]
    assert path.read_bytes() == original
    assert disk_snapshot(s3._DATA_DIR) == before  # No temporary files or backups.


def test_rerun_recovers_after_partial_artifact_failure(migration, monkeypatch, capsys):
    keys = [f"crawl/s1/{index}.jsonl" for index in range(3)]
    for key in keys:
        s3.save_jsonl(key, [{"link": key, "body": "보존할 본문"}])
    before = disk_snapshot(s3._DATA_DIR)
    real_replace = migration.os.replace

    def fail_second_artifact(source, destination):
        if Path(destination) == s3._DATA_DIR / keys[1]:
            raise OSError("injected second artifact failure")
        real_replace(source, destination)

    with monkeypatch.context() as patch:
        patch.setattr(migration.os, "replace", fail_second_artifact)
        with pytest.raises(OSError, match="second artifact"):
            migration.main(["--apply"])

    partial = disk_snapshot(s3._DATA_DIR)
    assert partial.keys() == before.keys()
    assert partial[keys[0]] != before[keys[0]]
    assert all(partial[key] == before[key] for key in keys[1:])
    assert migration.main(["--apply"]) == 0
    summary = json.loads(capsys.readouterr().out)["summary"]
    assert summary["assigned"] == 2
    assert summary["preserved"] == 1
    assert (s3._DATA_DIR / keys[0]).read_bytes() == partial[keys[0]]
    for key in keys:
        assert migration.read_records(key) == [{"link": key, "body": "보존할 본문",
            "doc_id": make_doc_id(key), "author_hash": None, "date": None}]


def test_dry_run_keeps_entire_disk_snapshot(migration, capsys):
    s3.save_jsonl("crawl/s1/1.jsonl", [{"link": "https://x/1"}])
    s3.save_jsonl("preprocessed/s2/1.jsonl", [{"link": "https://x/2"}])
    (s3._DATA_DIR / "empty").mkdir()
    (s3._DATA_DIR / "unrelated.bin").write_bytes(b"\x00\xff")
    before = disk_snapshot(s3._DATA_DIR)
    assert migration.main([]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["dry_run"] is True
    assert report["summary"]["assigned"] == 2
    assert disk_snapshot(s3._DATA_DIR) == before
