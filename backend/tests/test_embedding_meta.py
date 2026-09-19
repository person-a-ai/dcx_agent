"""Behavioral Pinecone double: storage, cosine ranking, filtering and patching."""
from copy import deepcopy
from types import SimpleNamespace

import numpy as np
import pytest
from pinecone.models.vectors.responses import ListItem, ListResponse

from app.jobs.manager import job_manager
from app.services import embedding, pinecone_svc


class FakeIndex:
    def __init__(self):
        self.namespaces = {}

    def upsert(self, vectors, namespace=""):
        rows = self.namespaces.setdefault(namespace, {})
        for vector in vectors:
            assert vector["id"].isascii(), "Vector ID must contain only ASCII characters"
            assert all(value is not None for value in vector["metadata"].values())
            rows[vector["id"]] = deepcopy(vector)

    def update(self, id, set_metadata, namespace=""):
        assert all(value is not None for value in set_metadata.values())
        if id in self.namespaces.get(namespace, {}):
            self.namespaces[namespace][id]["metadata"].update(set_metadata)

    def describe_index_stats(self):
        return {"namespaces": {key: {"vector_count": len(rows)}
                               for key, rows in self.namespaces.items() if rows}}

    def list(self, prefix="", namespace=""):
        ids = sorted(id for id in self.namespaces.get(namespace, {}) if id.startswith(prefix))
        for i in range(0, len(ids), 2):
            yield ListResponse(vectors=[ListItem(id=id) for id in ids[i:i + 2]],
                               namespace=namespace)

    def fetch(self, ids, namespace=""):
        return {"vectors": {id: deepcopy(self.namespaces[namespace][id])
                            for id in ids if id in self.namespaces.get(namespace, {})}}

    def delete(self, ids=None, delete_all=False, namespace=""):
        if delete_all:
            self.namespaces.pop(namespace, None)
            return
        for id in ids or []:
            self.namespaces.get(namespace, {}).pop(id, None)

    def query(self, vector, top_k, include_metadata=False, namespace="", filter=None):
        matches = []
        for row in self.namespaces.get(namespace, {}).values():
            if filter and not all(row["metadata"].get(k) == value["$eq"]
                                  for k, value in filter.items()):
                continue
            a, b = np.asarray(vector), np.asarray(row["values"])
            score = float(np.dot(a, b) / (np.linalg.norm(a) * np.linalg.norm(b)))
            matches.append(SimpleNamespace(score=score, metadata=deepcopy(row["metadata"])))
        return SimpleNamespace(matches=sorted(matches, key=lambda m: -m.score)[:top_k])


@pytest.fixture
def env(monkeypatch):
    index = FakeIndex()
    state = SimpleNamespace(index=index, data=[], session={}, texts=[])
    monkeypatch.setattr(pinecone_svc.time, "sleep", lambda seconds: None)
    def embed(texts):
        state.texts.extend(texts)
        return [[1.0, 0.0] for _ in texts]
    monkeypatch.setattr(pinecone_svc, "get_index", lambda sid, create=False: index, raising=False)
    monkeypatch.setattr(embedding, "load_data", lambda prefix: state.data)
    monkeypatch.setattr(embedding, "load_json", lambda key: state.session, raising=False)
    monkeypatch.setattr(embedding, "get_embeddings", embed)
    monkeypatch.setattr(pinecone_svc, "get_embeddings", embed)
    return state


def doc(id="d_1", **fields):
    return {"doc_id": id, "title": "문서", "desc": "본문", "kw": "키워드",
            "cafe": "카페", "date": "2026-09-19", "author_hash": "a_123", **fields}


def run(env):
    embedding.run_embedding({"sid": "t4"})
    status = job_manager.get("embed", "t4")
    assert status["status"] == "done", status
    return status


def test_doc_id_stable_after_reordering_and_reembedding(env):
    env.data = [doc("d_1"), doc("d_2", title="다른 문서")]
    run(env)
    before = deepcopy(env.index.namespaces[""])
    env.data.reverse()
    run(env)
    assert env.index.namespaces[""] == before
    assert set(before) == {"d_1", "d_2"}


def test_missing_doc_id_skipped_and_counted_without_embedding(env):
    env.data = [doc(), doc(None), doc(""), doc("  "), {"title": "missing"}]
    status = run(env)
    assert status["skipped_missing_doc_id"] == 4
    assert status["embedded"] == 1
    assert len(env.texts) == 1
    assert set(env.index.namespaces[""]) == {"d_1"}


def test_step05_metadata_omits_step07_08_keys_and_null_author(env):
    env.data = [doc(), doc("d_2", author_hash=None)]
    run(env)
    keys = {"doc_id", "author_hash", "date", "title", "desc", "kw", "cafe", "cluster"}
    assert set(env.index.namespaces[""]["d_1"]["metadata"]) == keys
    assert set(env.index.namespaces[""]["d_2"]["metadata"]) == keys - {"author_hash"}


def test_step07_08_patch_preserves_metadata_and_vector(env):
    env.data = [doc()]
    run(env)
    before = deepcopy(env.index.namespaces[""]["d_1"])
    fields = {"cluster_id": "CL0", "persona_id": "CL0-P1", "context_id": "C1",
              "dist_centroid": 0.12, "band": "core"}
    pinecone_svc.update_doc_metadata("t4", "d_1", fields)
    after = env.index.namespaces[""]["d_1"]
    assert after["metadata"] == {**before["metadata"], **fields}
    assert after["values"] == before["values"]


def test_three_key_filter_isolates_each_dimension_and_default_search(env):
    env.data = [doc(f"d_{i}") for i in range(4)]
    run(env)
    scopes = [("CL0", "P0", "C0"), ("CL1", "P0", "C0"),
              ("CL0", "P1", "C0"), ("CL0", "P0", "C1")]
    pinecone_svc.update_doc_metadata_batch("t4", [
        (f"d_{i}", dict(zip(("cluster_id", "persona_id", "context_id"), scope)))
        for i, scope in enumerate(scopes)])
    hits = pinecone_svc.search_similar("t4", "질문", 10,
                                     cluster_id="CL0", persona_id="P0", context_id="C0")
    assert [hit["doc_id"] for hit in hits] == ["d_0"]
    assert len(pinecone_svc.search_similar("t4", "질문", 10)) == 4


def test_known_namespace_isolation_opaque_ids_and_removed_insights(env):
    env.data = [doc("opaque/id")]
    env.session = {"known_insights": [{"id": "opaque/id", "text": "이미 아는 사실"}]}
    run(env)
    known = env.index.namespaces["known_insights"]
    assert set(known) == {"opaque/id"}
    assert known["opaque/id"]["metadata"]["text"] == "이미 아는 사실"
    assert [m["doc_id"] for m in pinecone_svc.search_similar("t4", "질문")] == ["opaque/id"]
    assert pinecone_svc.max_sim_to_known([1.0, 0.0], "t4") == 1.0
    env.session = {"known_insights": []}
    run(env)
    assert pinecone_svc.max_sim_to_known([1.0, 0.0], "t4") == 0.0
    assert len(pinecone_svc.search_similar("t4", "질문")) == 1


@pytest.mark.parametrize("vector,expected", [([1., 0.], 1.), ([-1., 0.], 0.),
                                                            ([0., 1.], 0.), ([3., 4.], .6)])
def test_max_sim_to_known_range_and_negative_clipping(env, vector, expected):
    env.index.upsert([{"id": "ki", "values": [1., 0.], "metadata": {}}], namespace="known_insights")
    pinecone_svc.mark_known_baseline(env.index, "complete", 1)
    result = pinecone_svc.max_sim_to_known(vector, "t4")
    assert 0.0 <= result <= 1.0
    assert result == pytest.approx(expected)


def test_qa_edge_002_empty_known_zero_penalty_quality_equals_relevance(env):
    env.session = {"known_insights": []}
    run(env)
    similarity = pinecone_svc.max_sim_to_known([1., 0.], "t4")
    assert similarity == 0.0
    # QA-EDGE-002: no known penalty; with rarity bonus inactive quality == relevance.
    relevance, alpha = .7, .5
    assert relevance * (1 - alpha * similarity) == relevance


def test_all_missing_ids_are_counted_and_known_only_session_still_embeds(env):
    env.data = [doc(None)]
    assert run(env)["skipped_missing_doc_id"] == 1
    env.data = []
    env.session = {"known_insights": [{"id": "external", "text": "사실"}]}
    assert run(env)["known_insights_embedded"] == 1


def test_failed_known_embedding_preserves_previous_baseline(env, monkeypatch):
    env.session = {"known_insights": [{"id": "external", "text": "사실"}]}
    run(env)
    before = deepcopy(env.index.namespaces)
    monkeypatch.setattr(embedding, "get_embeddings", lambda texts: [[0., 0.] for _ in texts])
    embedding.run_embedding({"sid": "t4"})
    assert job_manager.get("embed", "t4")["status"] == "error"
    assert env.index.namespaces["known_insights"] == before["known_insights"]
    with pytest.raises(ValueError, match="baseline"):
        pinecone_svc.max_sim_to_known([1., 0.], "t4")


def test_patch_omits_none_and_rejects_changed_identity(env):
    env.data = [doc()]
    run(env)
    pinecone_svc.update_doc_metadata("t4", "d_1", {"band": "edge", "persona_id": None})
    assert "persona_id" not in env.index.namespaces[""]["d_1"]["metadata"]
    with pytest.raises(ValueError, match="doc_id"):
        pinecone_svc.update_doc_metadata("t4", "d_1", {"doc_id": "d_2"})


def test_known_similarity_takes_maximum_and_does_not_hide_index_errors(env, monkeypatch):
    env.index.upsert([
        {"id": "opposite", "values": [-1., 0.], "metadata": {}},
        {"id": "near", "values": [3., 4.], "metadata": {}},
    ], namespace="known_insights")
    pinecone_svc.mark_known_baseline(env.index, "complete", 2)
    assert pinecone_svc.max_sim_to_known([1., 0.], "t4") == pytest.approx(.6)
    monkeypatch.setattr(pinecone_svc, "get_index", lambda sid: None)
    with pytest.raises(ValueError, match="index not found"):
        pinecone_svc.max_sim_to_known([1., 0.], "t4")


def test_t4c_upsert_failure_preserves_baseline(env, monkeypatch):
    env.session = {"known_insights": [{"id": "old", "text": "old"}]}
    run(env)
    old = deepcopy(env.index.namespaces["known_insights"])
    original = env.index.upsert
    def fail(vectors, namespace=""):
        if namespace == "known_insights":
            raise RuntimeError("upsert failed")
        return original(vectors, namespace)
    monkeypatch.setattr(env.index, "upsert", fail)
    env.session = {"known_insights": [{"id": "new", "text": "new"}]}
    embedding.run_embedding({"sid": "t4"})
    assert job_manager.get("embed", "t4")["status"] == "error"
    assert env.index.namespaces.get("known_insights", {}) == old
    with pytest.raises(ValueError, match="baseline"):
        pinecone_svc.max_sim_to_known([1., 0.], "t4")


@pytest.mark.parametrize("session", [None, {}])
def test_t4c_unreadable_or_missing_preserves_baseline(env, session):
    env.data = [doc()]
    env.session = {"known_insights": [{"id": "old", "text": "old"}]}
    run(env)
    before = deepcopy(env.index.namespaces)
    env.session = session
    status = run(env)
    assert env.index.namespaces == before
    if session is None:
        assert status["known_insights_skipped"] == "session_unreadable"


def test_t4c_legacy_cleanup(env):
    env.index.upsert([{"id": id, "values": [1., 0.], "metadata": {}}
                      for id in ["doc_0", "doc_123", "doc_other", "doc_1x"]])
    env.data = [doc()]
    run(env)
    assert set(env.index.namespaces[""]) == {"d_1", "doc_other", "doc_1x"}


@pytest.mark.parametrize("left,right", [("A", "a-559aead0"), ("A", "a"), ("a_b", "a-b"),
                                        ("a" * 42 + "1", "a" * 42 + "2")])
def test_t4c_index_name_collision(left, right):
    assert pinecone_svc.index_name_for(left) != pinecone_svc.index_name_for(right)
    assert len(pinecone_svc.index_name_for(left)) <= 45
    assert pinecone_svc.index_name_for("simple-id") == "cx-simple-id"


def test_t4c_missing_patch_is_reported(env):
    with pytest.raises(ValueError, match="d_missing"):
        pinecone_svc.update_doc_metadata("t4", "d_missing", {"band": "core"})


def test_t4c_uninitialized_baseline_rejected(env):
    with pytest.raises(ValueError, match="baseline"):
        pinecone_svc.max_sim_to_known([1., 0.], "t4")


def test_t4c_document_failure_keeps_legacy(env, monkeypatch):
    env.index.upsert([{"id": "doc_0", "values": [1., 0.], "metadata": {}}])
    env.data = [doc()]
    def fail(*args, **kwargs):
        raise RuntimeError("document upsert failed")
    monkeypatch.setattr(env.index, "upsert", fail)
    embedding.run_embedding({"sid": "t4"})
    assert job_manager.get("embed", "t4")["status"] == "error"
    assert "doc_0" in env.index.namespaces[""]


def test_t4c_fake_rejects_non_ascii():
    with pytest.raises(AssertionError, match="ASCII"):
        FakeIndex().upsert([{"id": "고객통찰", "values": [1.], "metadata": {}}])


def test_t4c_replacement_order_and_delete_failure(env, monkeypatch):
    env.session = {"known_insights": [{"id": "old", "text": "old"}]}
    run(env)
    def fail(ids=None, namespace="", **kwargs):
        assert set(env.index.namespaces["known_insights"]) == {"old", "new"}
        assert ids == ["old"]
        raise RuntimeError("delete failed")
    monkeypatch.setattr(env.index, "delete", fail)
    env.session = {"known_insights": [{"id": "new", "text": "new"}]}
    embedding.run_embedding({"sid": "t4"})
    assert job_manager.get("embed", "t4")["status"] == "error"
    with pytest.raises(ValueError, match="baseline"):
        pinecone_svc.max_sim_to_known([1., 0.], "t4")


def test_t4c_nonempty_replacement_removes_only_stale_ids(env):
    env.session = {"known_insights": [{"id": id, "text": id} for id in ["a", "b", "c"]]}
    run(env)
    env.session = {"known_insights": [{"id": id, "text": id} for id in ["b", "new"]]}
    run(env)
    assert set(env.index.namespaces["known_insights"]) == {"b", "new"}
    assert pinecone_svc.max_sim_to_known([1., 0.], "t4") == 1.


def test_t4c_completed_nonempty_but_missing_vectors_rejected(env):
    pinecone_svc.mark_known_baseline(env.index, "complete", 1)
    with pytest.raises(ValueError, match="baseline"):
        pinecone_svc.max_sim_to_known([1., 0.], "t4")


@pytest.mark.parametrize("failure", ["second_batch", "completion_marker"])
def test_t4c_partial_write_failure_is_not_readable(env, monkeypatch, failure):
    env.session = {"known_insights": [{"id": "old", "text": "old"}]}
    run(env)
    original = env.index.upsert
    calls = 0
    def upsert(vectors, namespace=""):
        nonlocal calls
        if namespace == "known_insights":
            calls += 1
            if failure == "second_batch" and calls == 2:
                raise RuntimeError("second batch failed")
        if (failure == "completion_marker" and namespace == pinecone_svc.KNOWN_STATE_NAMESPACE
                and vectors[0]["metadata"]["state"] == "complete"):
            raise RuntimeError("completion marker failed")
        return original(vectors, namespace)
    monkeypatch.setattr(env.index, "upsert", upsert)
    env.session = {"known_insights": [{"id": f"new{i}", "text": "new"} for i in range(51)]}
    embedding.run_embedding({"sid": "t4"})
    assert job_manager.get("embed", "t4")["status"] == "error"
    if failure == "second_batch":
        assert "old" in env.index.namespaces["known_insights"]
    with pytest.raises(ValueError, match="baseline"):
        pinecone_svc.max_sim_to_known([1., 0.], "t4")


def test_t4c_missing_patch_collects_all_ids(env):
    env.data = [doc()]
    run(env)
    with pytest.raises(ValueError) as exc:
        pinecone_svc.update_doc_metadata_batch("t4", [
            (id, {"band": "core"}) for id in ["missing1", "d_1", "missing2"]])
    assert "missing1" in str(exc.value) and "missing2" in str(exc.value)
    assert env.index.namespaces[""]["d_1"]["metadata"]["band"] == "core"


@pytest.mark.parametrize("count", [0, 1])
@pytest.mark.parametrize("converges", [True, False])
def test_t4d_count_visibility_retry(env, monkeypatch, count, converges):
    pinecone_svc.mark_known_baseline(env.index, "complete", count)
    calls, waits = [], []

    def delayed_list(prefix="", namespace=""):
        assert namespace == pinecone_svc.KNOWN_NAMESPACE
        calls.append(namespace)
        visible_count = count if converges and len(calls) == 3 else 1 - count
        yield ListResponse(vectors=[ListItem(id="ki")] if visible_count else [])

    monkeypatch.setattr(env.index, "list", delayed_list)
    if converges:
        baseline = pinecone_svc.validate_known_baseline(
            "t4", retries=2, retry_interval=.025, sleep=waits.append)
        assert baseline.index is env.index and baseline.count == count
    else:
        with pytest.raises(ValueError, match="count mismatch"):
            pinecone_svc.validate_known_baseline(
                "t4", retries=2, retry_interval=.025, sleep=waits.append)
    assert len(calls) == 3
    assert waits == [.025, .025]


@pytest.mark.parametrize("count", [0, 1])
def test_t4d_validate_once_query_many(env, monkeypatch, count):
    from unittest.mock import Mock

    if count:
        env.index.upsert([{"id": "ki", "values": [1., 0.], "metadata": {}}],
                         namespace=pinecone_svc.KNOWN_NAMESPACE)
    pinecone_svc.mark_known_baseline(env.index, "complete", count)
    client = Mock(return_value=env.index)
    monkeypatch.setattr(pinecone_svc, "get_index", client)
    spies = {}
    for name in ("fetch", "list", "query"):
        spies[name] = Mock(wraps=getattr(env.index, name))
        monkeypatch.setattr(env.index, name, spies[name])
    waits = []
    baseline = pinecone_svc.validate_known_baseline("t4", sleep=waits.append)
    assert [pinecone_svc.query_known_similarity(v, baseline)
            for v in ([1., 0.], [0., 1.], [-1., 0.])] == [float(count), 0., 0.]
    client.assert_called_once_with("t4")
    assert spies["fetch"].call_count == spies["list"].call_count == 1
    assert spies["query"].call_count == (3 if count else 0)
    assert waits == []


def test_t4d_retry_does_not_hide_sdk_errors(env, monkeypatch):
    pinecone_svc.mark_known_baseline(env.index, "complete", 1)
    waits = []

    def fail(**kwargs):
        raise RuntimeError("list unavailable")

    monkeypatch.setattr(env.index, "list", fail)
    with pytest.raises(RuntimeError, match="list unavailable"):
        pinecone_svc.validate_known_baseline("t4", sleep=waits.append)
    assert waits == []


@pytest.mark.parametrize("sid", ["A", "a_b", "a" * 43, "한글", "---"])
def test_t4d_lossy_name_format(sid):
    import hashlib
    import re

    name = pinecone_svc.index_name_for(sid)
    assert name.startswith(f"cxh-{hashlib.sha256(sid.encode()).hexdigest()[:8]}-")
    assert len(name) <= 45
    assert re.fullmatch(r"[a-z0-9][a-z0-9-]*[a-z0-9]", name)
    assert pinecone_svc.index_name_for("a" * 42) == "cx-" + "a" * 42
