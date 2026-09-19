import importlib.util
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
