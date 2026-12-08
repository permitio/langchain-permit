from typing import Any, Dict, List, Optional, cast

import pytest
from langchain_community.query_constructors.pinecone import PineconeTranslator
from langchain_community.vectorstores import Chroma
from langchain_core.documents import Document
from langchain_core.language_models.fake import FakeListLLM
from langchain_core.runnables import RunnableLambda
from langchain_core.structured_query import (
    Comparator,
    Comparison,
    FilterDirective,
    StructuredQuery,
)
from permit import Permit

from langchain_permit.retrievers import PermitSelfQueryRetriever

RESOURCE_TYPE = "document"
ACTION = "read"


class FakePermit:
    def __init__(self, permitted_ids: List[str]) -> None:
        self.permissions = {
            f"{RESOURCE_TYPE}:{doc_id}": {"permissions": [f"{RESOURCE_TYPE}:{ACTION}"]}
            for doc_id in permitted_ids
        }

    async def get_user_permissions(
        self, user: Dict[str, Any], resource_types: List[str]
    ) -> Dict[str, Any]:
        return self.permissions


@pytest.fixture
def searches() -> List[Dict[str, Any]]:
    return []


@pytest.fixture
def chroma(searches: List[Dict[str, Any]]) -> Chroma:
    # The real Chroma class, so LangChain picks its builtin Chroma translator;
    # skipping __init__ means no chromadb client is needed.
    store = object.__new__(Chroma)

    def search(query: str, search_type: str, **kwargs: Any) -> List[Document]:
        searches.append(kwargs)
        return [Document(page_content="hit")]

    async def asearch(query: str, search_type: str, **kwargs: Any) -> List[Document]:
        return search(query, search_type, **kwargs)

    store.search = search
    store.asearch = asearch
    return store


def query_constructor(
    filter: Optional[FilterDirective] = None, calls: Optional[List[str]] = None
) -> RunnableLambda:
    def construct(inputs: Dict[str, str]) -> StructuredQuery:
        if calls is not None:
            calls.append(inputs["query"])
        return StructuredQuery(query=inputs["query"], filter=filter, limit=None)

    return RunnableLambda(construct)


def make_retriever(
    store: Chroma,
    permitted_ids: Optional[List[str]],
    **overrides: Any,
) -> PermitSelfQueryRetriever:
    params: Dict[str, Any] = {
        "user": {"key": "user-1"},
        "resource_type": RESOURCE_TYPE,
        "action": ACTION,
        "llm": FakeListLLM(responses=["unused"]),
        "vectorstore": store,
        "query_constructor": query_constructor(),
        **overrides,
    }
    retriever = PermitSelfQueryRetriever(**params)
    if permitted_ids is not None:
        retriever._permit_client = cast(Permit, FakePermit(permitted_ids))
    return retriever


@pytest.mark.asyncio
async def test_search_is_restricted_to_the_permitted_id(chroma, searches):
    retriever = make_retriever(chroma, ["d1"])

    await retriever.ainvoke("cats")

    assert searches == [{"filter": {"document_id": {"$eq": "d1"}}}]


@pytest.mark.asyncio
async def test_search_is_restricted_to_all_permitted_ids(chroma, searches):
    retriever = make_retriever(chroma, ["d1", "d2"])

    await retriever.ainvoke("cats")

    assert searches == [
        {
            "filter": {
                "$or": [
                    {"document_id": {"$eq": "d1"}},
                    {"document_id": {"$eq": "d2"}},
                ]
            }
        }
    ]


@pytest.mark.asyncio
async def test_llm_filter_is_combined_with_the_permitted_ids(chroma, searches):
    topic = Comparison(comparator=Comparator.EQ, attribute="topic", value="cats")
    retriever = make_retriever(
        chroma, ["d1"], query_constructor=query_constructor(filter=topic)
    )

    await retriever.ainvoke("cats")

    assert searches == [
        {
            "filter": {
                "$and": [
                    {"topic": {"$eq": "cats"}},
                    {"document_id": {"$eq": "d1"}},
                ]
            }
        }
    ]


@pytest.mark.asyncio
async def test_in_filter_is_used_when_the_store_supports_it(chroma, searches):
    retriever = make_retriever(
        chroma, ["d1", "d2"], structured_query_translator=PineconeTranslator()
    )

    await retriever.ainvoke("cats")

    assert searches == [{"filter": {"document_id": {"$in": ["d1", "d2"]}}}]


@pytest.mark.asyncio
async def test_custom_id_field_is_used_in_the_filter(chroma, searches):
    retriever = make_retriever(chroma, ["d1"], id_field="resource_key")

    await retriever.ainvoke("cats")

    assert searches == [{"filter": {"resource_key": {"$eq": "d1"}}}]


@pytest.mark.asyncio
async def test_user_without_permissions_gets_nothing_and_no_search_runs(
    chroma, searches
):
    calls: List[str] = []
    retriever = make_retriever(
        chroma, [], query_constructor=query_constructor(calls=calls)
    )

    docs = await retriever.ainvoke("cats")

    assert docs == []
    assert searches == []
    assert calls == []


@pytest.mark.asyncio
async def test_translator_refuses_a_query_without_permitted_ids(chroma):
    retriever = make_retriever(chroma, [])
    await retriever.initialize_allowed_ids()

    with pytest.raises(RuntimeError, match="no permitted 'document' resources"):
        retriever.structured_query_translator.visit_structured_query(
            StructuredQuery(query="cats", filter=None, limit=None)
        )


def test_translator_refuses_a_query_before_ids_are_loaded(chroma):
    retriever = make_retriever(chroma, ["d1"])

    with pytest.raises(RuntimeError, match="Allowed IDs not initialized"):
        retriever.structured_query_translator.visit_structured_query(
            StructuredQuery(query="cats", filter=None, limit=None)
        )


@pytest.mark.asyncio
async def test_retriever_without_permit_client_fails_instead_of_searching(
    chroma, searches
):
    retriever = make_retriever(chroma, None)

    with pytest.raises(RuntimeError, match="no Permit client"):
        await retriever.ainvoke("cats")
    assert searches == []


@pytest.mark.asyncio
async def test_from_permit_client_restricts_search_to_permitted_ids(chroma, searches):
    pytest.importorskip("lark")
    retriever = await PermitSelfQueryRetriever.from_permit_client(
        permit_client=cast(Permit, FakePermit(["d1"])),
        user={"key": "user-1"},
        resource_type=RESOURCE_TYPE,
        action=ACTION,
        llm=FakeListLLM(responses=["unused"]),
        vectorstore=chroma,
    )
    retriever.query_constructor = query_constructor()

    await retriever.ainvoke("cats")

    assert searches == [{"filter": {"document_id": {"$eq": "d1"}}}]
