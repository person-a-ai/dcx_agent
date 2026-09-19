"""Behavioral Pinecone double: storage, cosine ranking, filtering and patching."""
from copy import deepcopy
from types import SimpleNamespace

import numpy as np
import pytest
from pinecone.models.vectors.responses import ListItem, ListResponse

from app.jobs.manager import job_manager
from app.services import embedding, pinecone_svc, known_baseline, s3


class FakeIndex:
    """Offline behavioral subset, not a full server emulator.

    Return models (upsert/update/fetch/query/stats) intentionally remain simplified:
    product ignores mutation returns; SDK response access is tested separately.
    No dimension/request/metadata-size limits, ANN approximation, general filters,
    sparse querying, timeout options, or changing-page pagination are simulated.
    """
    def __init__(self):
        self.namespaces = {}

    def upsert(self, vectors, namespace=""):
        from pinecone._internal.vector_factory import VectorFactory, PineconeValueError
        # SDK converts the entire batch before submission. Add server ID length
        # validation, which VectorFactory 10.0.0 does not implement.
        converted = [VectorFactory.build(vector) for vector in vectors]
        for vector in converted:
            if vector.sparse_values is not None:
                raise ValueError("sparse input is unsupported by FakeIndex")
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
                deepcopy({k: v for k, v in set_metadata.items() if v is not None}))

    def describe_index_stats(self):
        return {"namespaces": {key: {"vector_count": len(self.namespaces.get(key, {}))}
                               for key in self.namespaces}}

    def list(self, prefix="", namespace=""):
        from pinecone._internal.validation import require_valid_id_prefix
        require_valid_id_prefix("prefix", prefix)
        ids = sorted(id for id in self.namespaces.get(namespace, {}) if id.startswith(prefix))
        for i in range(0, len(ids), 2):
            yield ListResponse(vectors=[ListItem(id=id) for id in ids[i:i + 2]],
                               namespace=namespace)

    @staticmethod
    def _validate_ids(ids):
        from pinecone._internal.vector_factory import VectorFactory
        if not isinstance(ids, list) or not ids:
            raise ValueError("Nonempty ID list required")
        for identifier in ids:
            VectorFactory.build({"id": identifier, "values": [1.]})
            if not 1 <= len(identifier) <= 512:
                raise ValueError("Vector ID length must be 1–512")

    def fetch(self, ids, namespace=""):
        self._validate_ids(ids)
        rows = self.namespaces.get(namespace, {})
        return {"vectors": {id: deepcopy(rows[id]) for id in ids if id in rows}}

    def delete(self, ids=None, delete_all=False, namespace=""):
        from pinecone._internal.validation import require_delete_selectors
        require_delete_selectors(ids=ids, delete_all=delete_all, filter=None)
        if delete_all:
            self.namespaces.setdefault(namespace, {}).clear()
            return
        self._validate_ids(ids)
        for id in ids:
            self.namespaces.get(namespace, {}).pop(id, None)

    def query(self, vector, top_k, include_metadata=False, namespace="", filter=None):
        from pinecone._internal.validation import QUERY_TOP_K_MAX, require_in_range
        require_in_range("top_k", top_k, 1, QUERY_TOP_K_MAX)
        matches = []
        for row in self.namespaces.get(namespace, {}).values():
            if filter and not all(row["metadata"].get(k) == value["$eq"]
                                  for k, value in filter.items()):
                continue
            a, b = np.asarray(vector), np.asarray(row["values"])
            score = float(np.dot(a, b) / (np.linalg.norm(a) * np.linalg.norm(b)))
            matches.append(SimpleNamespace(id=row["id"], score=score,
                                           metadata=deepcopy(row["metadata"]) if include_metadata else None))
        return SimpleNamespace(matches=sorted(matches, key=lambda m: -m.score)[:top_k])


@pytest.fixture
def env(monkeypatch, tmp_path):
    index = FakeIndex()
    indexes = {"t4": index}
    state = SimpleNamespace(index=index, indexes=indexes, data=[], session={}, texts=[])
    monkeypatch.setattr(s3, '_DATA_DIR', tmp_path)
    monkeypatch.setattr(s3, 'save_json', s3._local_save_json)
    monkeypatch.setattr(s3, 'load_json', lambda key: state.session if key.endswith('/session.json')
                        else s3._local_load_json(key))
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
    artifact = s3.load_json('sessions/t4/known_baseline.json')
    assert artifact['insights'] == env.session['known_insights']
    assert set(env.index.namespaces) == {""}
    # Unrelated namespaces must never leak into document retrieval.
    env.index.upsert([{"id": "foreign", "values": [1., 0.], "metadata": {}}], namespace="unrelated")
    assert [m["doc_id"] for m in pinecone_svc.search_similar("t4", "질문")] == ["opaque/id"]
    assert known_baseline.max_sim_to_known([1.0, 0.0], "t4") == 1.0
    env.session = {"known_insights": []}
    run(env)
    assert known_baseline.max_sim_to_known([1.0, 0.0], "t4") == 0.0
    assert len(pinecone_svc.search_similar("t4", "질문")) == 1


def test_qa_edge_002_empty_known_zero_penalty_quality_equals_relevance(env):
    env.session = {"known_insights": []}
    run(env)
    similarity = known_baseline.max_sim_to_known([1., 0.], "t4")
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


def test_patch_omits_none_and_rejects_changed_identity(env):
    env.data = [doc()]
    run(env)
    pinecone_svc.update_doc_metadata("t4", "d_1", {"band": "edge", "persona_id": None})
    assert "persona_id" not in env.index.namespaces[""]["d_1"]["metadata"]
    with pytest.raises(ValueError, match="doc_id"):
        pinecone_svc.update_doc_metadata("t4", "d_1", {"doc_id": "d_2"})


@pytest.mark.parametrize("session", [None, {}])
def test_t4c_unreadable_or_missing_preserves_baseline(env, session):
    env.data = [doc()]
    env.session = {"known_insights": [{"id": "old", "text": "old"}]}
    run(env)
    before = deepcopy(env.index.namespaces)
    artifact_before = s3.load_json('sessions/t4/known_baseline.json')
    env.session = session
    status = run(env)
    assert env.index.namespaces == before
    assert s3.load_json('sessions/t4/known_baseline.json') == artifact_before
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


def test_t4c_missing_patch_collects_all_ids(env):
    env.data = [doc()]
    run(env)
    with pytest.raises(ValueError) as exc:
        pinecone_svc.update_doc_metadata_batch("t4", [
            (id, {"band": "core"}) for id in ["missing1", "d_1", "missing2"]])
    assert "missing1" in str(exc.value) and "missing2" in str(exc.value)
    assert env.index.namespaces[""]["d_1"]["metadata"]["band"] == "core"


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


@pytest.mark.parametrize('top_k', [-1, 0, 10001])
def test_t4g_fake_query_rejects_invalid_top_k(top_k):
    from pinecone.errors.exceptions import PineconeValueError
    with pytest.raises(PineconeValueError, match='top_k'):
        FakeIndex().query(vector=[1.], top_k=top_k)


@pytest.mark.parametrize('top_k', [1, 10000])
def test_t4g_fake_query_accepts_top_k_boundaries(top_k):
    assert FakeIndex().query(vector=[1.], top_k=top_k).matches == []


@pytest.mark.parametrize('prefix', ['한글', 'bad\x00prefix', 'x' * 513])
def test_t4g_fake_list_rejects_invalid_prefix(prefix):
    from pinecone.errors.exceptions import PineconeValueError
    with pytest.raises(PineconeValueError, match='prefix'):
        list(FakeIndex().list(prefix=prefix))


@pytest.mark.parametrize('prefix', ['', 'x' * 512])
def test_t4g_fake_list_accepts_prefix_boundaries(prefix):
    index = FakeIndex()
    identifier = 'x' * 512
    index.upsert([{'id': identifier, 'values': [1.]}])
    assert [v.id for page in index.list(prefix=prefix) for v in page.vectors] == [identifier]


def test_t4g_fake_update_copies_metadata_input():
    index = FakeIndex()
    index.upsert([{'id': 'a', 'values': [1.], 'metadata': {'keep': 'value'}}])
    patch = {'tags': ['original'], 'omitted': None}
    index.update('a', patch)
    patch['tags'].append('mutated')
    assert index.fetch(['a'])['vectors']['a']['metadata'] == {
        'keep': 'value', 'tags': ['original']}
