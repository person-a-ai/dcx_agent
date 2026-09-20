"""Offline SDK contract checks; deliberately fail if the real SDK is missing.

These inspect the installed SDK, without replacing it with a fake client or
creating a connection. Signature binding checks call syntax, not server-side
validation (in particular, acceptance of the serverless spec dictionary).
"""

import inspect
from typing import get_type_hints

import pytest


def test_pinecone_import():
    from pinecone import Pinecone

    assert callable(Pinecone)


def test_list_response_iterates_items_with_ids():
    from pinecone.models.vectors.responses import ListItem, ListResponse

    page = ListResponse(vectors=[ListItem(id="known-1"), ListItem(id="known-2")],
                        namespace="known_insights")
    assert list(page) == page.vectors
    assert all(not isinstance(item, str) for item in page)
    assert [item.id for item in page] == ["known-1", "known-2"]


@pytest.mark.parametrize(
    "owner, method, args, kwargs",
    [
        ("Pinecone", None, (), {"api_key": "offline-test-key"}),
        ("Pinecone", "list_indexes", (), {}),
        ("Pinecone", "create_index", (), {
            "name": "cx-test", "dimension": 1024, "metric": "cosine",
            "spec": {"serverless": {"cloud": "aws", "region": "us-east-1"}},
        }),
        ("Pinecone", "Index", ("cx-test",), {}),
        ("Index", "upsert", (), {
            "vectors": [{"id": "doc-1", "values": [1.0]}], "namespace": "",
        }),
        ("Index", "update", (), {
            "id": "doc-1", "set_metadata": {"cluster_id": "c1"}, "namespace": "",
        }),
        ("Index", "describe_index_stats", (), {}),
        ("Index", "query", (), {
            "vector": [1.0], "top_k": 10, "include_metadata": True, "include_values": True,
            "namespace": "", "filter": {"cluster_id": {"$eq": "c1"}},
        }),
        ("Index", "delete", (), {"ids": ["old"], "namespace": "known_insights"}),
        ("Index", "list", (), {"prefix": "doc_", "namespace": ""}),
        ("Index", "fetch", (), {"ids": ["doc-1"], "namespace": ""}),
    ],
)
def test_sdk_call_signatures(owner, method, args, kwargs):
    import pinecone

    sdk_class = getattr(pinecone, owner)
    target = getattr(sdk_class, method) if method else sdk_class
    assert callable(target)
    # Bind an unbound method's self without constructing a network client.
    positional = (object(), *args) if method else args
    inspect.signature(target).bind(*positional, **kwargs)


def test_stats_return_type_supports_namespace_subscription():
    from pinecone import Index

    # Follow the actual method's annotation instead of importing a model from
    # a guessed, version-specific internal SDK path.
    response_type = get_type_hints(Index.describe_index_stats)["return"]
    response = response_type(namespaces={})
    assert response["namespaces"] == {}


@pytest.mark.parametrize("identifier", ["고객통찰", "café", "😀"])
def test_real_sdk_rejects_non_ascii_vector_ids(identifier):
    from pinecone._internal.vector_factory import VectorFactory
    from pinecone._internal.vector_factory import PineconeValueError
    with pytest.raises(PineconeValueError, match="ASCII"):
        VectorFactory.build({"id": identifier, "values": [1.0, 0.0]})
    assert VectorFactory.build({"id": "opaque/id", "values": [1.0]}).id == "opaque/id"


@pytest.mark.parametrize("identifier", ["ki\x00bad", "한글"])
def test_sdk_and_fake_reject_same_invalid_ids(identifier):
    from pinecone._internal.vector_factory import VectorFactory, PineconeValueError
    from tests.test_embedding_meta import FakeIndex

    vector = {"id": identifier, "values": [1.]}
    for build in (VectorFactory.build, lambda v: FakeIndex().upsert([v])):
        with pytest.raises(PineconeValueError):
            build(vector)


@pytest.mark.parametrize("metadata", [None, {"nullable": None}, {"tags": ["a", "b"]}])
def test_sdk_and_fake_accept_metadata(metadata):
    from pinecone._internal.vector_factory import VectorFactory
    from tests.test_embedding_meta import FakeIndex

    vector = {"id": "ki", "values": [1.], "metadata": metadata}
    VectorFactory.build(vector)
    FakeIndex().upsert([vector])


@pytest.mark.parametrize("vector", [
    {"id": "ki", "values": []},
    {"id": "ki", "values": [1.], "metadata": {"nested": {"bad": True}}},
    {"id": "ki", "values": [1.], "metadata": {"numbers": [1, 2]}},
])
def test_sdk_and_fake_reject_malformed_vectors(vector):
    from pinecone._internal.vector_factory import VectorFactory
    from tests.test_embedding_meta import FakeIndex

    with pytest.raises((ValueError, TypeError)) as sdk:
        VectorFactory.build(vector)
    with pytest.raises(type(sdk.value)):
        FakeIndex().upsert([vector])


@pytest.mark.parametrize("kwargs", [{}, {"ids": ["ki"], "delete_all": True}])
def test_sdk_and_fake_delete_selector_validation(kwargs):
    from pinecone._internal.validation import require_delete_selectors
    from tests.test_embedding_meta import FakeIndex

    with pytest.raises(ValueError) as sdk:
        require_delete_selectors(ids=kwargs.get("ids"), delete_all=kwargs.get("delete_all", False), filter=None)
    with pytest.raises(type(sdk.value)):
        FakeIndex().delete(**kwargs)


def test_sdk_id_length_requires_additional_server_contract_check():
    from pinecone._internal.vector_factory import VectorFactory
    from tests.test_embedding_meta import FakeIndex

    # SDK 10.0.0 omits server length checks; do not claim SDK rejects these.
    for identifier in ("", "a" * 513):
        vector = {"id": identifier, "values": [1.]}
        assert VectorFactory.build(vector).id == identifier
        with pytest.raises(ValueError, match="1–512"):
            FakeIndex().upsert([vector])


@pytest.mark.parametrize('method', ['fetch', 'delete'])
@pytest.mark.parametrize('ids', [[], [''], ['한글'], ['bad\x00id'], ['a' * 513], [None]])
def test_fake_rejects_invalid_fetch_delete_ids(method, ids):
    from tests.test_embedding_meta import FakeIndex
    with pytest.raises((ValueError, TypeError)):
        getattr(FakeIndex(), method)(ids=ids)


def test_fake_explicitly_rejects_sparse_input():
    from tests.test_embedding_meta import FakeIndex
    index = FakeIndex()
    with pytest.raises(ValueError, match='sparse'):
        index.upsert([{'id': 'a', 'values': [1.],
                       'sparse_values': {'indices': [0], 'values': [1.]}}])
    assert index.namespaces == {}
