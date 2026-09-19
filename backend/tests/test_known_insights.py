import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.routers.sessions import router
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
    assert read(client) == {**data, "known_insights_seq": 7}


def test_delete_middle_then_append_keeps_identity(client):
    save(client, {"known_insights": [{"text": text} for text in ["첫째", "둘째", "셋째"]]})
    original = read(client)["known_insights"]
    assert [row["id"] for row in original] == ["ki_01", "ki_02", "ki_03"]
    kept = [original[0], original[2]]
    save(client, {"known_insights": kept})
    assert read(client)["known_insights"] == kept
    save(client, {"known_insights": [*kept, {"text": "넷째"}]})
    assert read(client)["known_insights"] == [*kept, {"id": "ki_04", "text": "넷째"}]


def test_existing_max_and_incoming_ids_reserved_before_allocation(client):
    save(client, {"known_insights": [{"id": "ki_41", "text": "이전"}]})
    save(client, {"known_insights": [{"text": "새 항목"}, {"id": "custom", "text": "사용자 ID"}]})
    assert read(client)["known_insights"] == [
        {"id": "ki_42", "text": "새 항목"}, {"id": "custom", "text": "사용자 ID"}]
    save(client, {"known_insights": [{"text": "추가"}, {"id": "ki_99", "text": "보존"}]})
    assert read(client)["known_insights"][0]["id"] == "ki_100"


@pytest.mark.parametrize("count", [0, 4, 5, 7, 10, 12])
def test_count_warning_is_nonblocking(client, count):
    result = save(client, {"known_insights": [{"text": str(n)} for n in range(count)]})
    assert result == {"status": "saved", "warnings": [] if 5 <= count <= 10 else [out_of_range(count)]}
    assert len(read(client)["known_insights"]) == count


def test_missing_key_stays_missing(client):
    save(client, {"known_insights": [{"id": "ki_04", "text": "이전"}]})
    assert save(client, {"unknown": [1, 2]}) == {"status": "saved", "warnings": []}
    assert read(client) == {"unknown": [1, 2]}


@pytest.mark.parametrize("value", [None, "text", {}, 12, False])
def test_non_list_is_discarded_with_warning(client, value):
    result = save(client, {"known_insights": value, "other": "keep"})
    assert result["warnings"] == [{"code": "known_insights_invalid_type"}, out_of_range(0)]
    assert read(client) == {"known_insights": [], "known_insights_seq": 0, "other": "keep"}


def test_bad_items_and_text_are_discarded_individually(client):
    values = [None, "bad", 7, [], {}, {"text": None}, {"text": 42}, {"text": " valid "}]
    result = save(client, {"known_insights": values})
    assert result["warnings"] == [
        {"code": "known_insight_invalid_item", "index": n} for n in range(7)
    ] + [out_of_range(1)]
    assert read(client)["known_insights"] == [{"id": "ki_01", "text": "valid"}]


def test_trim_and_drop_blank_before_counting(client):
    result = save(client, {"known_insights": [
        {"text": " \n\t "}, {"id": "external", "text": "  사실\n원문  ", "extra": True}, {"text": ""}]})
    assert result["warnings"] == [out_of_range(1)]
    assert read(client)["known_insights"] == [{"id": "external", "text": "사실\n원문", "extra": True}]


def test_session_numbering_is_isolated(client):
    save(client, {"known_insights": [{"id": "ki_90", "text": "다른 세션"}]}, "other")
    save(client, {"known_insights": [{"text": "첫 항목"}]})
    assert read(client)["known_insights"][0]["id"] == "ki_01"


def test_deleted_highest_id_is_never_reissued_across_saves(client):
    save(client, {"known_insights": [{"text": text} for text in ["첫째", "둘째", "셋째"]]})
    original = read(client)["known_insights"]
    assert [row["id"] for row in original] == ["ki_01", "ki_02", "ki_03"]
    kept = original[:2]
    for expected_id in ["ki_04", "ki_05"]:
        save(client, {"known_insights": kept})
        save(client, {"known_insights": [*kept, {"text": "완전히 다른 새 문장"}]})
        assert read(client)["known_insights"] == [
            *kept, {"id": expected_id, "text": "완전히 다른 새 문장"}]


@pytest.mark.parametrize("sequence", [None, "40", 40.5, True, [], {}])
def test_invalid_stored_counter_falls_back_to_existing_max(client, sequence):
    s3.save_json("sessions/known/session.json", {
        "known_insights_seq": sequence,
        "known_insights": [{"id": "ki_08", "text": "이전"}],
    })
    save(client, {"known_insights": [{"text": "추가"}]})
    assert read(client)["known_insights"] == [{"id": "ki_09", "text": "추가"}]
    assert read(client)["known_insights_seq"] == 9


def test_legacy_session_without_counter(client):
    s3.save_json("sessions/known/session.json", {
        "known_insights": [{"id": "ki_08", "text": "이전"}],
    })
    save(client, {"known_insights": [{"text": "추가"}]})
    assert read(client)["known_insights_seq"] == 9
    assert read(client)["known_insights"][0]["id"] == "ki_09"


def test_counter_survives_empty_list_and_ignores_client_counter(client):
    save(client, {"known_insights": [{"id": "ki_20", "text": "이전"}]})
    save(client, {"known_insights": [], "known_insights_seq": 0})
    assert read(client)["known_insights_seq"] == 20
    save(client, {"known_insights": [{"text": "추가"}], "known_insights_seq": 1})
    assert read(client)["known_insights_seq"] == 21
    assert read(client)["known_insights"][0]["id"] == "ki_21"


@pytest.mark.parametrize("identifier", [None, 3, False, [], {}])
def test_non_string_id_is_allocated(client, identifier):
    save(client, {"known_insights": [{"id": identifier, "text": "사실"}]})
    assert read(client)["known_insights"] == [{"id": "ki_01", "text": "사실"}]


def test_duplicate_ids_warn_without_blocking_or_rewriting(client):
    rows = [{"id": "custom", "text": "첫째"}, {"id": "custom", "text": "둘째"},
            {"id": "ki_09", "text": "셋째"}, {"id": "ki_09", "text": "넷째"}, {"text": "다섯째"}]
    result = save(client, {"known_insights": rows})
    assert result["warnings"] == [
        {"code": "known_insight_duplicate_id", "index": 1, "id": "custom"},
        {"code": "known_insight_duplicate_id", "index": 3, "id": "ki_09"},
    ]
    assert read(client)["known_insights"] == [*rows[:4], {"id": "ki_10", "text": "다섯째"}]


def test_missing_key_does_not_read_previous_session(client, monkeypatch):
    def unexpected_read(key):
        pytest.fail("Missing known_insights must not read the previous session")
    monkeypatch.setattr("app.routers.sessions.load_json", unexpected_read)
    assert save(client, {"other": True}) == {"status": "saved", "warnings": []}
