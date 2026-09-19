"""Behavioral Pinecone double: storage, cosine ranking, filtering and patching."""
from copy import deepcopy
from types import SimpleNamespace

import numpy as np
import pytest

from app.jobs.manager import job_manager
from app.services import embedding, pinecone_svc


class FakeIndex:
    def __init__(self):
        self.namespaces = {}

    def upsert(self, vectors, namespace=""):
        rows = self.namespaces.setdefault(namespace, {})
        for vector in vectors:
            assert all(value is not None for value in vector["metadata"].values())
            rows[vector["id"]] = deepcopy(vector)

    def update(self, id, set_metadata, namespace=""):
        assert all(value is not None for value in set_metadata.values())
        self.namespaces[namespace][id]["metadata"].update(set_metadata)

    def describe_index_stats(self):
        return {"namespaces": {key: {"vector_count": len(rows)}
                               for key, rows in self.namespaces.items() if rows}}

    def delete(self, delete_all=False, namespace=""):
        assert delete_all
        self.namespaces.pop(namespace, None)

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
    result = pinecone_svc.max_sim_to_known(vector, "t4")
    assert 0.0 <= result <= 1.0
    assert result == pytest.approx(expected)


def test_qa_edge_002_empty_known_zero_penalty_quality_equals_relevance(env):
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
    assert env.index.namespaces == before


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
    assert pinecone_svc.max_sim_to_known([1., 0.], "t4") == pytest.approx(.6)
    monkeypatch.setattr(pinecone_svc, "get_index", lambda sid: None)
    with pytest.raises(ValueError, match="index not found"):
        pinecone_svc.max_sim_to_known([1., 0.], "t4")
