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
            "vector": [1.0], "top_k": 10, "include_metadata": True,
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
