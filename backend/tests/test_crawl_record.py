import asyncio
import copy
import hashlib
import importlib
import re
import sys
from types import ModuleType, SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from app.services import crawling, naver

LINK = "https://cafe.naver.com/example/123"
AUTHOR = "비공개작성자123"


@pytest.fixture
def crawler_service(monkeypatch):
    fake = ModuleType("crawl4ai")
    fake.AsyncWebCrawler = Mock()
    fake.BrowserConfig = Mock()
    fake.CrawlerRunConfig = Mock()
    monkeypatch.setitem(sys.modules, "crawl4ai", fake)
    sys.modules.pop("app.services.crawl4ai_svc", None)
    module = importlib.import_module("app.services.crawl4ai_svc")
    yield module
    sys.modules.pop("app.services.crawl4ai_svc", None)


@pytest.fixture
def run_crawl(monkeypatch):
    saved = {}
    snapshots = []
    item = {
        "title": "제품 후기", "description": "제품 설명", "link": LINK,
        "cafename": "소비자카페", "postdate": "20260502",
    }
    monkeypatch.setattr(crawling, "search_naver_cafe", lambda *args: {"items": [item]})
    monkeypatch.setattr(crawling.time, "sleep", lambda _: None)
    manager = Mock()
    manager.is_stop_requested.return_value = False
    monkeypatch.setattr(crawling, "job_manager", manager)

    def save(key, records):
        saved[key] = copy.deepcopy(records)
        snapshots.extend(copy.deepcopy(records))

    monkeypatch.setattr(crawling, "save_jsonl", save)
    monkeypatch.setattr(crawling, "load_data", lambda _: copy.deepcopy([r for batch in saved.values() for r in batch]))
    monkeypatch.setattr(crawling, "list_objects", lambda _: [{"Key": k} for k in saved])
    monkeypatch.setattr(crawling, "delete_object", lambda key: saved.pop(key))

    def run(mode="api_only", **overrides):
        saved.clear()
        config = {"sid": "test", "bk": "제품", "keywords": ["후기"], "target": 1, "mode": mode}
        config.update(overrides)
        assert crawling.crawl_keywords(config) == 1
        return next(iter(saved.values()))[0]

    return SimpleNamespace(run=run, item=item, snapshots=snapshots, manager=manager)


def test_api_record_fields_and_preservation(run_crawl):
    record = run_crawl.run()
    assert {"doc_id", "author_hash", "date"} <= record.keys()
    assert record["date"] == "2026-05-02"
    assert record["author_hash"] is None
    assert {k: record[k] for k in ("kw", "title", "desc", "link", "cafe", "body")} == {
        "kw": "후기", "title": "제품 후기", "desc": "제품 설명",
        "link": LINK, "cafe": "소비자카페", "body": "",
    }


def test_doc_id_pure_stable_and_fixed_format(monkeypatch):
    expected = "d_" + hashlib.sha256(LINK.encode("utf-8")).hexdigest()
    assert naver.make_doc_id(LINK) == expected
    monkeypatch.setenv("DCX_AUTHOR_SALT", "another-salt")
    assert all(naver.make_doc_id(LINK) == expected for _ in range(10))
    assert re.fullmatch(r"d_[0-9a-f]{64}", expected)
    assert naver.make_doc_id(LINK + "4") != expected


def test_recrawl_stability(run_crawl):
    first = run_crawl.run(sid="first")
    second = run_crawl.run(sid="second", keywords=["다른검색어"])
    assert first["doc_id"] == second["doc_id"] == naver.make_doc_id(LINK)


@pytest.mark.parametrize("raw, expected", [
    ("20260502", "2026-05-02"), ("2026-05-02", "2026-05-02"),
    ("2024.02.29. 14:32", "2024-02-29"), ("2026-05-02T14:32:00", "2026-05-02"),
    ("", None), (None, None), ("20260230", None), ("어제", None),
])
def test_normalize_date(raw, expected):
    assert naver.normalize_post_date(raw) == expected


def test_author_salted_sha256(monkeypatch):
    monkeypatch.setenv("DCX_AUTHOR_SALT", "test-salt")
    expected = "a_" + hashlib.sha256(("test-salt:" + AUTHOR).encode("utf-8")).digest()[:8].hex()
    assert naver.hash_author(AUTHOR) == expected
    assert re.fullmatch(r"a_[0-9a-f]{16}", naver.hash_author(AUTHOR))


def test_author_uses_default_salt_when_unset(monkeypatch):
    monkeypatch.delenv("DCX_AUTHOR_SALT", raising=False)
    expected = "a_" + hashlib.sha256(("dcx-author-v1:" + AUTHOR).encode("utf-8")).digest()[:8].hex()
    assert naver.hash_author(AUTHOR) == expected


def test_same_author_changes_hash_with_salt(monkeypatch):
    monkeypatch.setenv("DCX_AUTHOR_SALT", "test-salt")
    first = naver.hash_author(AUTHOR)
    monkeypatch.setenv("DCX_AUTHOR_SALT", "different")
    second = naver.hash_author(AUTHOR)
    assert second == "a_" + hashlib.sha256(("different:" + AUTHOR).encode("utf-8")).digest()[:8].hex()
    assert first != second


@pytest.mark.parametrize("author", [None, "", "   "])
def test_missing_author(author):
    assert naver.hash_author(author) is None


@pytest.mark.parametrize("author", [AUTHOR, None])
def test_enrichment_preserves_fields_and_drops_raw_author(run_crawl, crawler_service, author):
    body = f"안녕하세요 {AUTHOR}입니다. 제품에 대한 충분히 긴 원문 본문입니다."
    headings = [f"{AUTHOR}의 후기"]
    crawler_service.crawl_cafe_posts = AsyncMock(return_value=[{
        "url": LINK, "body": body,
        "meta": {"author": author, "crawl_status": "success", "body_length": len(body),
                 "view_count": 7, "headings": headings},
    }])
    record = run_crawl.run("api_crawl4ai")
    assert record["doc_id"] == naver.make_doc_id(LINK)
    assert record["author_hash"] == naver.hash_author(author)
    assert record["date"] == "2026-05-02"
    assert record["body"] == body
    assert record["meta"]["headings"] == headings
    assert record["meta"]["view_count"] == 7
    assert "author" not in record["meta"]
    # CHANGE-001: inspect author metadata fields, not names in source text.
    assert all("author" not in snapshot and "author" not in snapshot.get("meta", {})
               for snapshot in run_crawl.snapshots)
    assert all(k in record for k in ("kw", "title", "desc", "link", "cafe", "body"))
    assert any(call.kwargs.get("meta_summary", {}).get("unique_authors") == (1 if author else 0)
               for call in run_crawl.manager.update.call_args_list)


@pytest.mark.parametrize("author", [AUTHOR, None])
def test_crawl4ai_extract_hashes_before_return(crawler_service, monkeypatch, author):
    monkeypatch.setattr(crawler_service.asyncio, "sleep", AsyncMock())
    body = f"안녕하세요 {AUTHOR}입니다. 충분히 긴 게시물 원문 내용입니다."
    headings = [f"{AUTHOR}의 후기"]
    crawler = SimpleNamespace(arun=AsyncMock(side_effect=[
        SimpleNamespace(js_result=LINK),
        SimpleNamespace(js_result={"body": body, "author": author, "headings": headings,
                                   "date_raw": "2026.05.02. 14:32"}),
    ]))
    result = asyncio.run(crawler_service._crawl_single(LINK, crawler, asyncio.Semaphore(1), []))
    assert result["meta"]["crawl_status"] == "success"
    assert result["meta"]["author_hash"] == naver.hash_author(author)
    assert "author" not in result["meta"]
    assert "author" not in result
    assert result["body"] == body
    assert result["meta"]["headings"] == headings


def test_failed_enrichment_keeps_api_record(run_crawl, crawler_service):
    crawler_service.crawl_cafe_posts = AsyncMock(side_effect=RuntimeError("crawler unavailable"))
    record = run_crawl.run("api_crawl4ai")
    assert record["doc_id"] == naver.make_doc_id(LINK)
    assert record["author_hash"] is None
    assert record["date"] == "2026-05-02"
    assert record["body"] == ""


def test_hashed_enrichment_and_date_fallback(run_crawl, crawler_service):
    run_crawl.item.pop("postdate")
    author_hash = naver.hash_author(AUTHOR)
    crawler_service.crawl_cafe_posts = AsyncMock(return_value=[{
        "url": LINK, "body": "원문 본문을 그대로 보존합니다.",
        "meta": {"author_hash": author_hash, "written_at": "2026-05-02T14:32:00",
                 "crawl_status": "success"},
    }])
    record = run_crawl.run("api_crawl4ai")
    assert record["author_hash"] == author_hash
    assert record["date"] == "2026-05-02"
    assert all("author" not in snapshot and "author" not in snapshot.get("meta", {})
               for snapshot in run_crawl.snapshots)


@pytest.mark.parametrize("postdate", ["20260502", "2026-05-02"])
def test_date_filter_still_accepts_boundary(run_crawl, postdate):
    run_crawl.item["postdate"] = postdate
    record = run_crawl.run(dateFrom="2026-05-02", dateTo="2026-05-02")
    assert record["date"] == "2026-05-02"


def test_failed_crawl4ai_result_keeps_required_fields(run_crawl, crawler_service):
    crawler_service.crawl_cafe_posts = AsyncMock(return_value=[{
        "url": LINK, "body": None, "meta": {"author_hash": None, "crawl_status": "failed"},
    }])
    record = run_crawl.run("api_crawl4ai")
    assert record["doc_id"] == naver.make_doc_id(LINK)
    assert record["author_hash"] is None
    assert record["body"] == ""
    assert record["date"] == "2026-05-02"
