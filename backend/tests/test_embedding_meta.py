"""Behavioral Pinecone double: storage, cosine ranking, filtering and patching."""
from copy import deepcopy
from types import SimpleNamespace

import numpy as np
import pytest
from pinecone.models.vectors.responses import ListItem, ListResponse

from app.jobs.manager import job_manager
from app.services import embedding, pinecone_svc


class FakeIndex:
    """Offline behavioral subset, not a full server emulator.

    Return models (upsert/update/fetch/query/stats) intentionally remain simplified:
    product ignores mutation returns; SDK response access is tested separately.
    No dimension/request/metadata-size limits, ANN approximation, general filters,
    sparse querying, timeout options, or changing-page pagination are simulated.
    """
    def __init__(self):
        self.namespaces = {}
        self.delays = {}

    def delay_visibility(self, method, namespace, *, calls, rows=None):
        """Freeze one read method/namespace at its pre-write view for N calls."""
        assert method in {"list", "fetch", "query", "describe_index_stats"}
        self.delays[method, namespace] = [calls, deepcopy(
            self.namespaces.get(namespace, {}) if rows is None else rows)]

    def _visible(self, method, namespace):
        delay = self.delays.get((method, namespace))
        if delay and delay[0] > 0:
            delay[0] -= 1
            return delay[1]
        return self.namespaces.get(namespace, {})

    def upsert(self, vectors, namespace=""):
        from pinecone._internal.vector_factory import VectorFactory, PineconeValueError
        # SDK converts the entire batch before submission. Add server ID length
        # validation, which VectorFactory 10.0.0 does not implement.
        converted = [VectorFactory.build(vector) for vector in vectors]
        for vector in converted:
            VectorFactory.build({"id": vector.id, "values": [1.]})
            if not 1 <= len(vector.id) <= 512:
                raise PineconeValueError("Vector ID length must be 1–512")
        rows = self.namespaces.setdefault(namespace, {})
        for vector in converted:
            rows[vector.id] = deepcopy({"id": vector.id, "values": vector.values,
                                       "metadata": {k: v for k, v in (vector.metadata or {}).items()
                                                    if v is not None}})

    def update(self, id, set_metadata, namespace=""):
        from pinecone._internal.vector_factory import VectorFactory
        VectorFactory.build({"id": id, "values": [1.], "metadata": set_metadata})
        if not 1 <= len(id) <= 512:
            raise ValueError("Vector ID length must be 1–512")
        if id in self.namespaces.get(namespace, {}):
            self.namespaces[namespace][id]["metadata"].update(
                {k: v for k, v in set_metadata.items() if v is not None})

    def describe_index_stats(self):
        return {"namespaces": {key: {"vector_count": len(self._visible("describe_index_stats", key))}
                               for key in self.namespaces}}

    def list(self, prefix="", namespace=""):
        ids = sorted(id for id in self._visible("list", namespace) if id.startswith(prefix))
        for i in range(0, len(ids), 2):
            yield ListResponse(vectors=[ListItem(id=id) for id in ids[i:i + 2]],
                               namespace=namespace)

    def fetch(self, ids, namespace=""):
        rows = self._visible("fetch", namespace)
        return {"vectors": {id: deepcopy(rows[id]) for id in ids if id in rows}}

    def delete(self, ids=None, delete_all=False, namespace=""):
        from pinecone._internal.validation import require_delete_selectors
        require_delete_selectors(ids=ids, delete_all=delete_all, filter=None)
        if delete_all:
            self.namespaces.setdefault(namespace, {}).clear()
            return
        for id in ids or []:
            self.namespaces.get(namespace, {}).pop(id, None)

    def query(self, vector, top_k, include_metadata=False, namespace="", filter=None):
        matches = []
        for row in self._visible("query", namespace).values():
            if filter and not all(row["metadata"].get(k) == value["$eq"]
                                  for k, value in filter.items()):
                continue
            a, b = np.asarray(vector), np.asarray(row["values"])
            score = float(np.dot(a, b) / (np.linalg.norm(a) * np.linalg.norm(b)))
            matches.append(SimpleNamespace(id=row["id"], score=score,
                                           metadata=deepcopy(row["metadata"]) if include_metadata else None))
        return SimpleNamespace(matches=sorted(matches, key=lambda m: -m.score)[:top_k])


@pytest.fixture
def env(monkeypatch):
    index = FakeIndex()
    indexes = {"t4": index}
    state = SimpleNamespace(index=index, indexes=indexes, data=[], session={}, texts=[])
    monkeypatch.setattr(pinecone_svc.time, "sleep", lambda seconds: None)
    def embed(texts):
        state.texts.extend(texts)
        return [[1.0, 0.0] for _ in texts]
    def get_index(sid, create=False):
        if create and sid not in indexes:
            indexes[sid] = FakeIndex()
        return indexes.get(sid)
    monkeypatch.setattr(pinecone_svc, "get_index", get_index)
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
    known = env.index.namespaces["known_insights_v1"]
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
    env.index.upsert([{"id": "ki", "values": [1., 0.], "metadata": {}}], namespace="known_insights_v1")
    pinecone_svc.mark_known_baseline(env.index, "complete", 1, generation=1, ids=["ki"])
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
    assert env.index.namespaces["known_insights_v1"] == before["known_insights_v1"]
    assert pinecone_svc.max_sim_to_known([1., 0.], "t4") == 1.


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
    ], namespace="known_insights_v1")
    pinecone_svc.mark_known_baseline(env.index, "complete", 2, generation=1, ids=["opposite", "near"])
    assert pinecone_svc.max_sim_to_known([1., 0.], "t4") == pytest.approx(.6)
    monkeypatch.setattr(pinecone_svc, "get_index", lambda sid: None)
    with pytest.raises(ValueError, match="index not found"):
        pinecone_svc.max_sim_to_known([1., 0.], "t4")


def test_t4c_upsert_failure_preserves_baseline(env, monkeypatch):
    env.session = {"known_insights": [{"id": "old", "text": "old"}]}
    run(env)
    old = deepcopy(env.index.namespaces["known_insights_v1"])
    original = env.index.upsert
    def fail(vectors, namespace=""):
        if namespace.startswith("known_insights_v"):
            raise RuntimeError("upsert failed")
        return original(vectors, namespace)
    monkeypatch.setattr(env.index, "upsert", fail)
    env.session = {"known_insights": [{"id": "new", "text": "new"}]}
    embedding.run_embedding({"sid": "t4"})
    assert job_manager.get("embed", "t4")["status"] == "error"
    assert env.index.namespaces.get("known_insights_v1", {}) == old
    assert pinecone_svc.max_sim_to_known([1., 0.], "t4") == 1.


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
    with pytest.raises(ValueError, match="ASCII"):
        FakeIndex().upsert([{"id": "고객통찰", "values": [1.], "metadata": {}}])


def test_t4c_replacement_order_and_delete_failure(env, monkeypatch):
    env.session = {"known_insights": [{"id": "old", "text": "old"}]}
    run(env)
    original = env.index.delete
    def fail(ids=None, namespace="", **kwargs):
        assert pinecone_svc.read_known_marker(env.index)["generation"] == 2
        assert namespace == "known_insights_v1" and kwargs["delete_all"]
        raise RuntimeError("delete failed")
    monkeypatch.setattr(env.index, "delete", fail)
    env.session = {"known_insights": [{"id": "new", "text": "new"}]}
    run(env)
    assert pinecone_svc.max_sim_to_known([1., 0.], "t4") == 1.
    assert "old" in env.index.namespaces["known_insights_v1"]
    monkeypatch.setattr(env.index, "delete", original)
    run(env)
    assert not env.index.namespaces["known_insights_v1"]
    assert not env.index.namespaces["known_insights_v2"]


def test_t4c_nonempty_replacement_removes_only_stale_ids(env):
    env.session = {"known_insights": [{"id": id, "text": id} for id in ["a", "b", "c"]]}
    run(env)
    env.session = {"known_insights": [{"id": id, "text": id} for id in ["b", "new"]]}
    run(env)
    assert set(env.index.namespaces["known_insights_v2"]) == {"b", "new"}
    assert pinecone_svc.max_sim_to_known([1., 0.], "t4") == 1.


def test_t4c_completed_nonempty_but_missing_vectors_rejected(env):
    pinecone_svc.mark_known_baseline(env.index, "complete", 1, generation=1, ids=["ki"])
    with pytest.raises(ValueError, match="baseline"):
        pinecone_svc.max_sim_to_known([1., 0.], "t4")


@pytest.mark.parametrize("failure", ["second_batch", "completion_marker"])
def test_t4c_partial_write_failure_keeps_previous_generation(env, monkeypatch, failure):
    env.session = {"known_insights": [{"id": "old", "text": "old"}]}
    run(env)
    original = env.index.upsert
    calls = 0
    def upsert(vectors, namespace=""):
        nonlocal calls
        if namespace.startswith("known_insights_v"):
            calls += 1
            if failure == "second_batch" and calls == 2:
                raise RuntimeError("second batch failed")
        if (failure == "completion_marker" and namespace == pinecone_svc.KNOWN_STATE_NAMESPACE
                and vectors[0]["metadata"].get("generation") == 2):
            raise RuntimeError("completion marker failed")
        return original(vectors, namespace)
    monkeypatch.setattr(env.index, "upsert", upsert)
    env.session = {"known_insights": [{"id": f"new{i}", "text": "new"} for i in range(51)]}
    embedding.run_embedding({"sid": "t4"})
    assert job_manager.get("embed", "t4")["status"] == "error"
    if failure == "second_batch":
        assert "old" in env.index.namespaces["known_insights_v1"]
    assert pinecone_svc.max_sim_to_known([1., 0.], "t4") == 1.
    monkeypatch.setattr(env.index, "upsert", original)
    env.session = {"known_insights": [{"id": "final", "text": "final"}]}
    run(env)
    assert pinecone_svc.read_known_marker(env.index)["generation"] == 3
    assert set(env.index.namespaces["known_insights_v3"]) == {"final"}
    assert not env.index.namespaces["known_insights_v2"]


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
def test_t4d_id_set_visibility_retry(env, monkeypatch, count, converges):
    pinecone_svc.mark_known_baseline(env.index, "complete", count, generation=1, ids=["ki"] if count else [])
    calls, waits = [], []

    def delayed_list(prefix="", namespace=""):
        assert namespace == pinecone_svc.known_namespace(1)
        calls.append(namespace)
        visible_count = count if converges and len(calls) == 3 else 1 - count
        if visible_count:
            yield ListResponse(vectors=[ListItem(id="ki")])

    monkeypatch.setattr(env.index, "list", delayed_list)
    if converges:
        baseline = pinecone_svc.validate_known_baseline(
            "t4", retries=2, retry_interval=.025, sleep=waits.append)
        assert baseline.index is env.index and baseline.count == count
    else:
        with pytest.raises(ValueError, match="ID set mismatch"):
            pinecone_svc.validate_known_baseline(
                "t4", retries=2, retry_interval=.025, sleep=waits.append)
    assert len(calls) == 3
    assert waits == [.025, .025]


@pytest.mark.parametrize("count", [0, 1])
def test_t4d_validate_once_query_many(env, monkeypatch, count):
    from unittest.mock import Mock

    if count:
        env.index.upsert([{"id": "ki", "values": [1., 0.], "metadata": {}}],
                         namespace=pinecone_svc.known_namespace(1))
    pinecone_svc.mark_known_baseline(env.index, "complete", count, generation=1, ids=["ki"] if count else [])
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
    assert spies["fetch"].call_count == 2 + (6 if count else 3)
    assert spies["list"].call_count == 1
    assert spies["query"].call_count == (3 if count else 0)
    assert waits == []


def test_t4d_retry_does_not_hide_sdk_errors(env, monkeypatch):
    pinecone_svc.mark_known_baseline(env.index, "complete", 1, generation=1, ids=["ki"])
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


@pytest.mark.parametrize("identifier", ["ki\x00bad", "x" * 513, ""])
def test_t4e_fake_id_contract(identifier):
    with pytest.raises(ValueError):
        FakeIndex().upsert([{"id": identifier, "values": [1.], "metadata": {}}])


def test_t4e_fake_batch_validation_is_atomic():
    index = FakeIndex()
    with pytest.raises(Exception):
        index.upsert([{"id": "valid", "values": [1.], "metadata": {}},
                      {"id": "한글", "values": [1.], "metadata": {}}])
    assert not index.namespaces.get("")


@pytest.mark.parametrize("metadata", [None, {"tag": None}])
def test_t4e_fake_accepts_null_metadata(metadata):
    FakeIndex().upsert([{"id": "ki", "values": [1.], "metadata": metadata}])


@pytest.mark.parametrize("kwargs", [{}, {"ids": ["ki"], "delete_all": True}])
def test_t4e_fake_delete_selectors(kwargs):
    with pytest.raises(ValueError):
        FakeIndex().delete(**kwargs)


def test_t4e_fake_delete_all_retains_namespace():
    index = FakeIndex()
    index.upsert([{"id": "ki", "values": [1.], "metadata": {}}])
    index.delete(delete_all=True)
    assert index.namespaces == {"": {}}


def test_t4e_fake_query_metadata_flag():
    index = FakeIndex()
    index.upsert([{"id": "ki", "values": [1.], "metadata": {"text": "secret"}}])
    assert getattr(index.query(vector=[1.], top_k=1).matches[0], "metadata", None) is None


def test_t4e_fixture_session_isolation(env):
    assert pinecone_svc.get_index("other") is None
    other = pinecone_svc.get_index("other", create=True)
    assert other is not env.index
    assert pinecone_svc.get_index("other") is other


@pytest.mark.parametrize("identifier", ["ki\x00bad", "x" * 513])
def test_t4e_normalization_rejects_invalid_ids(identifier):
    from app.routers.sessions import _normalize_known_insights
    result, warnings = _normalize_known_insights({"known_insights": [{"id": identifier, "text": "fact"}]})
    assert result["known_insights"][0]["id"] != identifier
    assert any(w["code"] == "known_insight_invalid_id" for w in warnings)


def test_t4e_list_delay_does_not_poison_replacement(env, monkeypatch):
    embedding._sync_known_insights(env.index, [{"id": "old", "text": "old"}])
    def delayed(*args, **kwargs):
        return iter(())  # Real SDK skips empty pages.
    with monkeypatch.context() as patch:
        patch.setattr(env.index, "list", delayed)
        embedding._sync_known_insights(env.index, [{"id": "new", "text": "new"}])
    # Both attempts fail forever under the old single-namespace implementation.
    errors = []
    for _ in range(2):
        try:
            assert pinecone_svc.max_sim_to_known([1., 0.], "t4") == 1.
        except ValueError as exc:
            errors.append(str(exc))
    assert errors == [], (errors, env.index.namespaces)


def test_t4e_fake_delay_is_scoped_and_has_no_empty_pages():
    index = FakeIndex()
    index.delay_visibility("list", "lagging", calls=2)
    for ns in ("lagging", "fresh"):
        index.upsert([{"id": "ki", "values": [1.], "metadata": {}}], namespace=ns)
    assert list(index.list(namespace="lagging")) == []
    assert list(index.list(namespace="fresh"))
    assert index.fetch(ids=["ki"], namespace="lagging")["vectors"]
    assert list(index.list(namespace="lagging")) == []
    assert list(index.list(namespace="lagging"))
    assert list(index.list(namespace="absent")) == []


@pytest.mark.parametrize("count", [0, 1])
def test_t4e_old_handles_fail_after_generation_switch(env, count):
    embedding._sync_known_insights(env.index, [{"id": "old", "text": "old"}] * count)
    handle = pinecone_svc.validate_known_baseline("t4")
    embedding._sync_known_insights(env.index, [{"id": "new", "text": "new"}])
    with pytest.raises(ValueError, match="generation changed"):
        pinecone_svc.query_known_similarity([1., 0.], handle)


def test_t4e_equal_count_wrong_ids_fail_validation(env):
    embedding._sync_known_insights(env.index, [{"id": "expected", "text": "expected"}])
    env.index.delete(ids=["expected"], namespace="known_insights_v1")
    env.index.upsert([{"id": "wrong", "values": [1., 0.], "metadata": {}}],
                     namespace="known_insights_v1")
    with pytest.raises(ValueError, match="ID set mismatch"):
        pinecone_svc.validate_known_baseline("t4")


def test_t4e_replacement_queries_only_new_generation_through_delay(env, monkeypatch):
    monkeypatch.setattr(embedding, "get_embeddings", lambda texts:
                        [[1., 0.] if t == "old" else [0., 1.] for t in texts])
    embedding._sync_known_insights(env.index, [{"id": "old", "text": "old"}])
    env.index.delay_visibility("list", "known_insights_v1", calls=3, rows={})
    env.index.delay_visibility("query", "known_insights_v1", calls=3)
    # Cleanup fails: old vectors remain physically present and query-visible.
    original = env.index.delete
    monkeypatch.setattr(env.index, "delete", lambda **kw: (_ for _ in ()).throw(RuntimeError("cleanup")))
    embedding._sync_known_insights(env.index, [{"id": "new", "text": "new"}])
    assert pinecone_svc.max_sim_to_known([1., 0.], "t4") == 0.
    assert pinecone_svc.max_sim_to_known([0., 1.], "t4") == 1.
    for _ in range(3):
        assert list(env.index.list(namespace="known_insights_v1")) == []
    assert list(env.index.list(namespace="known_insights_v1"))
    assert pinecone_svc.max_sim_to_known([0., 1.], "t4") == 1.
    monkeypatch.setattr(env.index, "delete", original)
    embedding._sync_known_insights(env.index, [{"id": "last", "text": "new"}])
    assert not env.index.namespaces["known_insights_v1"]


@pytest.mark.parametrize("method", ["list", "fetch", "query", "describe_index_stats"])
def test_t4e_visibility_model_methods(method):
    index = FakeIndex()
    for ns in ("a", "b"):
        index.upsert([{"id": "old", "values": [1.], "metadata": {}}], namespace=ns)
    index.delay_visibility(method, "a", calls=1)
    index.delete(delete_all=True, namespace="a")
    def read(ns):
        if method == "list":
            return [item.id for page in index.list(namespace=ns) for item in page]
        if method == "fetch":
            return list(index.fetch(ids=["old"], namespace=ns)["vectors"])
        if method == "query":
            return [m.id for m in index.query(vector=[1.], top_k=1, namespace=ns).matches]
        return index.describe_index_stats()["namespaces"][ns]["vector_count"]
    assert read("a") == (1 if method == "describe_index_stats" else ["old"])
    assert read("a") == (0 if method == "describe_index_stats" else [])
    assert read("b") == (1 if method == "describe_index_stats" else ["old"])


@pytest.mark.parametrize("identifier", ["a", "a" * 512, "opaque/id", " padded "])
def test_t4e_normalization_preserves_eligible_ids(identifier):
    from app.routers.sessions import _normalize_known_insights
    result, _ = _normalize_known_insights({"known_insights": [{"id": identifier, "text": "fact"}]})
    assert result["known_insights"][0]["id"] == identifier


def test_t4e_invalid_ids_do_not_reserve_allocated_ids(monkeypatch):
    from app.routers import sessions
    # Invalid client IDs cannot reserve an otherwise eligible generated ID.
    monkeypatch.setattr(sessions.secrets, "token_hex", lambda _: "a" * 16)
    result, _ = sessions._normalize_known_insights({"known_insights": [
        {"id": "ki_" + "a" * 16 + "\x00", "text": "fact"}]})
    assert result["known_insights"][0]["id"] == "ki_" + "a" * 16


def test_t4e_legacy_baseline_requires_reembedding_and_is_cleaned(env):
    env.index.upsert([{"id": "old", "values": [1., 0.], "metadata": {}}],
                     namespace="known_insights")
    env.index.upsert([{"id": "baseline", "values": [1.],
                      "metadata": {"state": "complete", "count": 1}}],
                     namespace=pinecone_svc.KNOWN_STATE_NAMESPACE)
    with pytest.raises(ValueError, match="baseline"):
        pinecone_svc.validate_known_baseline("t4")
    embedding._sync_known_insights(env.index, [{"id": "new", "text": "new"}])
    assert not env.index.namespaces["known_insights"]
    assert pinecone_svc.validate_known_baseline("t4").generation == 1


def test_t4e_handle_survives_failed_build(env, monkeypatch):
    embedding._sync_known_insights(env.index, [{"id": "old", "text": "old"}])
    handle = pinecone_svc.validate_known_baseline("t4")
    monkeypatch.setattr(embedding, "get_embeddings", lambda texts: [[0., 0.]])
    with pytest.raises(ValueError, match="embedding failed"):
        embedding._sync_known_insights(env.index, [{"id": "new", "text": "new"}])
    assert pinecone_svc.query_known_similarity([1., 0.], handle) == 1.


def test_t4e_switch_during_query_rejects_result(env, monkeypatch):
    embedding._sync_known_insights(env.index, [{"id": "old", "text": "old"}])
    handle = pinecone_svc.validate_known_baseline("t4")
    original = env.index.query
    def query(**kwargs):
        result = original(**kwargs)
        embedding._sync_known_insights(env.index, [{"id": "new", "text": "new"}])
        return result
    monkeypatch.setattr(env.index, "query", query)
    with pytest.raises(ValueError, match="generation changed"):
        pinecone_svc.query_known_similarity([1., 0.], handle)


def test_t4e_cleanup_stats_failure_does_not_fail_publication(env, monkeypatch):
    embedding._sync_known_insights(env.index, [{"id": "old", "text": "old"}])
    original = env.index.describe_index_stats
    calls = 0
    def stats():
        nonlocal calls
        calls += 1
        if calls == 2:  # reservation succeeds; post-publication cleanup fails
            raise RuntimeError("stats unavailable")
        return original()
    monkeypatch.setattr(env.index, "describe_index_stats", stats)
    embedding._sync_known_insights(env.index, [{"id": "new", "text": "new"}])
    assert pinecone_svc.validate_known_baseline("t4").generation == 2
    assert pinecone_svc.max_sim_to_known([1., 0.], "t4") == 1.


def test_t4e_active_list_visibility_retry_uses_injected_model(env):
    env.index.delay_visibility("list", "known_insights_v1", calls=2)
    embedding._sync_known_insights(env.index, [{"id": "new", "text": "new"}])
    waits = []
    assert pinecone_svc.validate_known_baseline("t4", sleep=waits.append).count == 1
    assert waits == [.1, .1]


def test_t4e_marker_fetch_errors_propagate_even_for_empty_handle(env, monkeypatch):
    embedding._sync_known_insights(env.index, [])
    handle = pinecone_svc.validate_known_baseline("t4")
    def fail(**kwargs):
        raise RuntimeError("marker unavailable")
    monkeypatch.setattr(env.index, "fetch", fail)
    with pytest.raises(RuntimeError, match="marker unavailable"):
        pinecone_svc.query_known_similarity([1., 0.], handle)


def test_t4e_reservation_never_rewrites_active_pointer(env, monkeypatch):
    embedding._sync_known_insights(env.index, [{"id": "old", "text": "old"}])
    before = deepcopy(env.index.namespaces[pinecone_svc.KNOWN_STATE_NAMESPACE]["baseline"])
    monkeypatch.setattr(embedding, "get_embeddings", lambda texts: [[0., 0.]])
    with pytest.raises(ValueError):
        embedding._sync_known_insights(env.index, [{"id": "new", "text": "new"}])
    state = env.index.namespaces[pinecone_svc.KNOWN_STATE_NAMESPACE]
    assert state["baseline"] == before
    assert state[pinecone_svc.KNOWN_ALLOCATION_ID]["metadata"]["allocated_generation"] == 2
