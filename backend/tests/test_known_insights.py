import re
import secrets

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.routers.sessions import _normalize_known_insights, router
from app.services import s3


@pytest.fixture
def client(tmp_path, monkeypatch):
    # conftest selects local storage and blocks network, as in test_migrate.
    monkeypatch.setattr(s3, "_DATA_DIR", tmp_path)
    app = FastAPI()
    app.include_router(router)
    with TestClient(app) as client:
        yield client


def save(client, data, sid="known"):
    response = client.post("/save-session", json={"sid": sid, "data": data})
    assert response.status_code == 200
    assert response.json()["status"] == "saved"
    return response.json()


def read(client, sid="known"):
    response = client.get(f"/session/{sid}")
    assert response.status_code == 200
    assert response.json()["status"] == "ok"
    return response.json()["data"]


def out_of_range(count):
    return {"code": "known_insights_out_of_range", "count": count, "expected": [5, 10]}


def test_round_trip_and_unknown_fields(client):
    data = {"bk": "워치", "future": {"values": [None, False, "원문"]},
            "known_insights": [{"id": f"ki_{n:02d}", "text": f"사실 {n}"} for n in range(1, 8)]}
    assert save(client, data) == {"status": "saved", "warnings": []}
    assert read(client) == data
    save(client, read(client))
    assert read(client) == data


def assert_generated_ids(rows):
    ids = [row["id"] for row in rows]
    assert all(re.fullmatch(r"^ki_[0-9a-f]{16}$", identifier) for identifier in ids)
    assert len(ids) == len(set(ids))


def test_delete_then_append_keeps_identity(client):
    save(client, {"known_insights": [{"text": text} for text in ["첫째", "둘째", "셋째"]]})
    original = read(client)["known_insights"]
    assert_generated_ids(original)
    save(client, {"known_insights": original})
    assert read(client)["known_insights"] == original
    for kept in [original[:2], original[::2], []]:
        save(client, {"known_insights": kept})
        save(client, {"known_insights": [*kept, {"text": "새 문장"}]})
        rows = read(client)["known_insights"]
        assert rows[:-1] == kept
        assert_generated_ids(rows)
        assert rows[-1]["id"] not in {row["id"] for row in kept}


def test_generated_collision_retries(client, monkeypatch):
    values = iter(["1234abcd1234abcd", "1234abcd1234abcd", "8765abcd8765abcd"])
    sizes = []
    def token_hex(size):
        sizes.append(size)
        return next(values)
    monkeypatch.setattr(secrets, "token_hex", token_hex)
    save(client, {"known_insights": [{"text": "첫째"}, {"text": "둘째"}]})
    rows = read(client)["known_insights"]
    assert [row["id"] for row in rows] == ["ki_1234abcd1234abcd", "ki_8765abcd8765abcd"]
    assert_generated_ids(rows)
    assert sizes == [8, 8, 8]


def test_client_ids_reserved_before_allocation(client, monkeypatch):
    values = iter(["1234abcd1234abcd", "8765abcd8765abcd", "fedcba98fedcba98"])
    monkeypatch.setattr(secrets, "token_hex", lambda size: next(values))
    supplied = [{"id": "ki_01", "text": "레거시"},
                {"id": "ki_1234abcd1234abcd", "text": "새 형식"},
                {"id": "", "text": "빈 문자열 id 발급"}]
    save(client, {"known_insights": [{"text": "발급"}, *supplied]})
    rows = read(client)["known_insights"]
    assert rows == [{"id": "ki_8765abcd8765abcd", "text": "발급"}, *supplied[:2],
                    {"id": "ki_fedcba98fedcba98", "text": "빈 문자열 id 발급"}]
    save(client, {"known_insights": rows})
    assert read(client)["known_insights"] == rows


@pytest.mark.parametrize("count", [0, 4, 5, 7, 10, 12])
def test_count_warning_is_nonblocking(client, count):
    result = save(client, {"known_insights": [{"text": str(n)} for n in range(count)]})
    assert result == {"status": "saved", "warnings": [] if 5 <= count <= 10 else [out_of_range(count)]}
    assert len(read(client)["known_insights"]) == count


def test_missing_key_stays_missing(client):
    assert save(client, {"unknown": [1, 2]}) == {"status": "saved", "warnings": []}
    assert read(client) == {"unknown": [1, 2]}


@pytest.mark.parametrize("value", [None, "text", {}, 12, False])
def test_non_list_is_discarded_with_warning(client, value):
    result = save(client, {"known_insights": value, "other": "keep"})
    assert result["warnings"] == [{"code": "known_insights_invalid_type"}, out_of_range(0)]
    assert read(client) == {"known_insights": [], "other": "keep"}


def test_bad_items_and_text_are_discarded_individually(client):
    values = [None, "bad", 7, [], {}, {"text": None}, {"text": 42}, {"text": " valid "}]
    result = save(client, {"known_insights": values})
    assert result["warnings"] == [
        {"code": "known_insight_invalid_item", "index": n} for n in range(7)
    ] + [out_of_range(1)]
    rows = read(client)["known_insights"]
    assert rows[0]["text"] == "valid"
    assert_generated_ids(rows)


def test_trim_and_drop_blank_before_counting(client):
    result = save(client, {"known_insights": [
        {"text": " \n\t "}, {"id": "external", "text": "  사실\n원문  ", "extra": True}, {"text": ""}]})
    assert result["warnings"] == [out_of_range(1)]
    assert read(client)["known_insights"] == [{"id": "external", "text": "사실\n원문", "extra": True}]


@pytest.mark.parametrize("legacy_value", [None, "40", 40.5, True, [], {}, 2**60])
def test_legacy_key_round_trips_as_unknown_data(client, legacy_value):
    data = {"known_insights_seq": legacy_value, "other": {"keep": True},
            "known_insights": [{"text": "추가"}]}
    save(client, data)
    saved = read(client)
    assert saved["known_insights_seq"] == legacy_value
    assert saved["other"] == data["other"]
    assert_generated_ids(saved["known_insights"])
    save(client, saved)
    assert read(client) == saved


@pytest.mark.parametrize("identifier", [None, 3, False, [], {}, "", " ", " \n\t "])
def test_missing_or_blank_id_is_allocated(client, identifier):
    save(client, {"known_insights": [{"id": identifier, "text": "사실"}]})
    rows = read(client)["known_insights"]
    assert rows[0]["text"] == "사실"
    assert_generated_ids(rows)


def test_duplicate_ids_preserve_first_and_reissue_later(client, monkeypatch):
    values = iter(["1234abcd1234abcd", "8765abcd8765abcd", "fedcba98fedcba98"])
    monkeypatch.setattr(secrets, "token_hex", lambda size: next(values))
    rows = [{"id": "custom", "text": "첫째"}, {"id": "custom", "text": "둘째"},
            {"id": "ki_1234abcd1234abcd", "text": "셋째"}, {"id": "four", "text": "넷째"},
            {"text": "다섯째"}]
    result = save(client, {"known_insights": rows})
    assert result["warnings"] == [
        {"code": "known_insight_duplicate_id", "index": 1, "id": "custom"},
    ]
    saved = read(client)["known_insights"]
    assert saved == [rows[0], {"id": "ki_8765abcd8765abcd", "text": "둘째"},
                     *rows[2:4], {"id": "ki_fedcba98fedcba98", "text": "다섯째"}]
    assert len({row["id"] for row in saved}) == len(saved)
    save(client, {"known_insights": saved})
    assert read(client)["known_insights"] == saved


@pytest.mark.parametrize("value", [[], [{"text": "사실"}], None])
def test_known_insights_does_not_read_previous_session(client, monkeypatch, value):
    def unexpected_read(key):
        pytest.fail("Saving known_insights must not read the previous session")
    monkeypatch.setattr("app.routers.sessions.load_json", unexpected_read)
    save(client, {"known_insights": value})


def test_missing_key_does_not_read_previous_session(client, monkeypatch):
    def unexpected_read(key):
        pytest.fail("Missing known_insights must not read the previous session")
    monkeypatch.setattr("app.routers.sessions.load_json", unexpected_read)
    assert save(client, {"other": True}) == {"status": "saved", "warnings": []}


def test_allocation_collision_limit(monkeypatch):
    calls = 0

    def token_hex(size):
        nonlocal calls
        calls += 1
        if calls > 1000:
            pytest.fail("Allocation exceeded 1000 attempts without raising")
        return "1234abcd1234abcd"

    monkeypatch.setattr(secrets, "token_hex", token_hex)
    with pytest.raises(RuntimeError, match="Unable to allocate known insight ID after 1000 attempts"):
        _normalize_known_insights({"known_insights": [
            {"text": "발급"}, {"id": "ki_1234abcd1234abcd", "text": "예약"},
        ]})
    assert calls == 1000


@pytest.mark.parametrize("identifier", ["고객통찰", "café", "😀", "\u3000"])
def test_t4c_non_ascii_id_reissued(client, identifier):
    result = save(client, {"known_insights": [{"id": identifier, "text": "고객 원문"}]})
    rows = read(client)["known_insights"]
    assert_generated_ids(rows)
    assert rows[0]["text"] == "고객 원문"
    assert {"code": "known_insight_non_ascii_id", "index": 0, "id": identifier} in result["warnings"]
