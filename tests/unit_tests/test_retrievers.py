import asyncio
import json
from typing import Any, Dict, List, Optional, cast

import pytest
from langchain_community.query_constructors.dashvector import DashvectorTranslator
from langchain_community.query_constructors.databricks_vector_search import (
    DatabricksVectorSearchTranslator,
)
from langchain_community.query_constructors.deeplake import DeepLakeTranslator
from langchain_community.query_constructors.hanavector import HanaTranslator
from langchain_community.query_constructors.milvus import MilvusTranslator
from langchain_community.query_constructors.mongodb_atlas import (
    MongoDBAtlasTranslator,
)
from langchain_community.query_constructors.myscale import MyScaleTranslator
from langchain_community.query_constructors.opensearch import OpenSearchTranslator
from langchain_community.query_constructors.pinecone import PineconeTranslator
from langchain_community.query_constructors.redis import RedisTranslator
from langchain_community.query_constructors.supabase import SupabaseVectorTranslator
from langchain_community.query_constructors.tencentvectordb import (
    TencentVectorDBTranslator,
)
from langchain_community.query_constructors.timescalevector import (
    TimescaleVectorTranslator,
)
from langchain_community.query_constructors.vectara import VectaraTranslator
from langchain_community.query_constructors.weaviate import WeaviateTranslator
from langchain_community.vectorstores import (
    Chroma,
    ElasticsearchStore,
    OpenSearchVectorSearch,
)
from langchain_community.vectorstores.redis.schema import RedisModel
from langchain_core.callbacks import BaseCallbackHandler
from langchain_core.documents import Document
from langchain_core.embeddings import DeterministicFakeEmbedding
from langchain_core.exceptions import OutputParserException
from langchain_core.language_models.fake import FakeListLLM
from langchain_core.runnables import RunnableLambda
from langchain_core.structured_query import (
    Comparator,
    Comparison,
    FilterDirective,
    Operator,
    StructuredQuery,
    Visitor,
)
from langchain_core.vectorstores import InMemoryVectorStore, VectorStore
from permit import Permit
from pydantic import ValidationError

from langchain_permit.examples.demo_scripts.in_memory_translator import (
    InMemoryTranslator,
)
from langchain_permit.retrievers import PermitSelfQueryRetriever

RESOURCE_TYPE = "document"
ACTION = "read"
SECRET = "permit-secret-key"


class FakePermit:
    def __init__(self, permitted_ids: List[str]) -> None:
        self.permitted_ids = permitted_ids

    async def get_user_permissions(
        self, user: Dict[str, Any], resource_types: List[str]
    ) -> Dict[str, Any]:
        return {
            f"{RESOURCE_TYPE}:{doc_id}": {"permissions": [f"{RESOURCE_TYPE}:{ACTION}"]}
            for doc_id in self.permitted_ids
        }


class FakePermitResponse:
    def __init__(self, response: Optional[Dict[str, Any]]) -> None:
        self.response = response

    async def get_user_permissions(
        self, user: Dict[str, Any], resource_types: List[str]
    ) -> Optional[Dict[str, Any]]:
        return self.response


class FakePermitHoldingFirstAnswer(FakePermit):
    """Reads the grant when asked, but holds its first answer until released."""

    def __init__(self, permitted_ids: List[str]) -> None:
        super().__init__(permitted_ids)
        self.first_grant_read = asyncio.Event()
        self.release_first_answer = asyncio.Event()

    async def get_user_permissions(
        self, user: Dict[str, Any], resource_types: List[str]
    ) -> Dict[str, Any]:
        permissions = await super().get_user_permissions(user, resource_types)
        if not self.first_grant_read.is_set():
            self.first_grant_read.set()
            await self.release_first_answer.wait()
        return permissions


class PromptRecorder(BaseCallbackHandler):
    def __init__(self) -> None:
        self.prompts: List[str] = []

    def on_llm_start(
        self, serialized: Dict[str, Any], prompts: List[str], **kwargs: Any
    ) -> None:
        self.prompts.extend(prompts)


@pytest.fixture
def searches() -> List[Dict[str, Any]]:
    return []


@pytest.fixture
def results() -> List[Document]:
    return []


@pytest.fixture
def chroma(searches: List[Dict[str, Any]], results: List[Document]) -> Chroma:
    # The real Chroma class, so LangChain picks its builtin Chroma translator;
    # skipping __init__ means no chromadb client is needed. It ignores the filter
    # and returns `results`.
    store = object.__new__(Chroma)

    def search(query: str, search_type: str, **kwargs: Any) -> List[Document]:
        searches.append(kwargs)
        return list(results)

    async def asearch(query: str, search_type: str, **kwargs: Any) -> List[Document]:
        return search(query, search_type, **kwargs)

    store.search = search
    store.asearch = asearch
    return store


def doc(doc_id: Any, text: str = "text") -> Document:
    return Document(page_content=text, metadata={"document_id": doc_id})


def query_constructor(
    filter: Optional[FilterDirective] = None, calls: Optional[List[str]] = None
) -> RunnableLambda:
    def construct(inputs: Dict[str, str]) -> StructuredQuery:
        if calls is not None:
            calls.append(inputs["query"])
        return StructuredQuery(query=inputs["query"], filter=filter, limit=None)

    return RunnableLambda(construct)


def make_retriever(
    store: VectorStore,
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
@pytest.mark.parametrize(
    ("llm_filter", "expected"),
    [
        (None, ["d1", "d3"]),
        (Comparison(comparator=Comparator.EQ, attribute="topic", value="cats"), ["d1"]),
        (Comparison(comparator=Comparator.EQ, attribute="document_id", value="d2"), []),
    ],
    ids=["permitted_only", "llm_filter_narrows", "llm_filter_cannot_widen"],
)
async def test_in_memory_store_with_the_demo_translator_searches_permitted_ids(
    llm_filter, expected
):
    # The README's and the demo's setup: a real InMemoryVectorStore, filtered through
    # the demo's InMemoryTranslator.
    store = InMemoryVectorStore(DeterministicFakeEmbedding(size=16))
    await store.aadd_documents(
        [
            Document(
                page_content="cats", metadata={"document_id": "d1", "topic": "cats"}
            ),
            Document(
                page_content="cats", metadata={"document_id": "d2", "topic": "cats"}
            ),
            Document(
                page_content="dogs", metadata={"document_id": "d3", "topic": "dogs"}
            ),
        ]
    )
    retriever = make_retriever(
        store,
        ["d1", "d3"],
        structured_query_translator=InMemoryTranslator(),
        query_constructor=query_constructor(filter=llm_filter),
        search_kwargs={"k": 10},
    )

    found = await retriever.ainvoke("cats")

    assert sorted(d.metadata["document_id"] for d in found) == expected


def test_demo_translator_refuses_what_it_does_not_offer():
    query = StructuredQuery(
        query="cats",
        filter=Comparison(comparator=Comparator.NE, attribute="topic", value="dogs"),
        limit=None,
    )
    with pytest.raises(ValueError, match="disallowed comparator"):
        InMemoryTranslator().visit_structured_query(query)


@pytest.mark.asyncio
async def test_custom_id_field_is_used_in_the_filter(chroma, searches):
    retriever = make_retriever(chroma, ["d1"], id_field="resource_key")

    await retriever.ainvoke("cats")

    assert searches == [{"filter": {"resource_key": {"$eq": "d1"}}}]


@pytest.mark.asyncio
async def test_documents_inside_the_grant_are_returned(chroma, results):
    results.extend([doc("d1"), doc(2)])
    retriever = make_retriever(chroma, ["d1", "2"])

    assert await retriever.ainvoke("cats") == [doc("d1"), doc(2)]


@pytest.mark.asyncio
async def test_store_returning_documents_outside_the_grant_raises(chroma, results):
    results.extend(
        [doc("d1"), doc("d2", "another user's text"), Document(page_content="no id")]
    )
    retriever = make_retriever(chroma, ["d1"])

    with pytest.raises(RuntimeError, match=r"Chroma returned document\(s\)") as error:
        await retriever.ainvoke("cats")
    assert "d2" not in str(error.value)
    assert "another user's text" not in str(error.value)


@pytest.mark.asyncio
async def test_null_id_is_not_permitted_by_a_key_named_none(chroma, results):
    results.append(doc(None))
    retriever = make_retriever(chroma, ["None"])

    with pytest.raises(RuntimeError, match="missing or not permitted"):
        await retriever.ainvoke("cats")


@pytest.mark.asyncio
async def test_error_for_documents_outside_the_grant_is_the_same_for_any_results(
    chroma, results
):
    retriever = make_retriever(chroma, ["d1"])
    messages = []
    for returned in (
        [doc("d2")],
        [doc("d1"), doc("d3"), doc(4), Document(page_content="no id")],
    ):
        results[:] = returned
        with pytest.raises(RuntimeError) as error:
            await retriever.ainvoke("cats")
        messages.append(str(error.value))

    assert messages[0] == messages[1]


class SubclassOfARefusedTranslator(MyScaleTranslator):
    pass


@pytest.mark.parametrize(
    "translator",
    [
        MyScaleTranslator,
        DashvectorTranslator,
        DeepLakeTranslator,
        VectaraTranslator,
        MilvusTranslator,
        TencentVectorDBTranslator,
        SupabaseVectorTranslator,
        pytest.param(lambda: RedisTranslator(RedisModel()), id="RedisTranslator"),
        TimescaleVectorTranslator,
        pytest.param(
            HanaTranslator,
            marks=pytest.mark.filterwarnings("ignore:This class is deprecated"),
        ),
        DatabricksVectorSearchTranslator,
        WeaviateTranslator,
        SubclassOfARefusedTranslator,
    ],
)
def test_translator_that_cannot_keep_the_permission_filter_is_refused(
    chroma, translator
):
    unsafe: Visitor = translator()

    with pytest.raises(ValueError, match=f"cannot use {type(unsafe).__name__} with"):
        make_retriever(chroma, ["d1"], structured_query_translator=unsafe)


@pytest.mark.parametrize(
    ("translator", "key"),
    [(None, "filter"), (MongoDBAtlasTranslator(), "pre_filter")],
    ids=["chroma", "mongodb_atlas"],
)
def test_search_kwargs_key_the_translator_writes_is_refused(chroma, translator, key):
    overrides: Dict[str, Any] = {"search_kwargs": {key: {"status": "published"}}}
    if translator is not None:
        overrides["structured_query_translator"] = translator

    with pytest.raises(ValueError, match=f"search_kwargs sets '{key}'"):
        make_retriever(chroma, ["d1"], **overrides)


@pytest.mark.parametrize(
    ("store_type", "key", "value"),
    [
        (OpenSearchVectorSearch, "boolean_filter", {"term": {"a": "b"}}),
        (OpenSearchVectorSearch, "efficient_filter", {"term": {"a": "b"}}),
        (OpenSearchVectorSearch, "lucene_filter", {"term": {"a": "b"}}),
        (OpenSearchVectorSearch, "subquery_clause", "filter"),
        (ElasticsearchStore, "custom_query", lambda body, query: body),
    ],
)
def test_search_kwargs_key_that_makes_the_store_drop_the_filter_is_refused(
    store_type, key, value
):
    # The real store class, so LangChain picks its builtin translator.
    store = object.__new__(store_type)

    with pytest.raises(ValueError, match=f"search_kwargs sets '{key}', which"):
        make_retriever(store, ["d1"], search_kwargs={key: value})


class SubclassOfOpenSearchTranslator(OpenSearchTranslator):
    pass


def test_search_kwargs_check_covers_subclasses_of_the_translator_on_any_store(
    chroma,
):
    with pytest.raises(ValueError, match="search_kwargs sets 'boolean_filter', which"):
        make_retriever(
            chroma,
            ["d1"],
            structured_query_translator=SubclassOfOpenSearchTranslator(),
            search_kwargs={"boolean_filter": {"term": {"a": "b"}}},
        )


class TranslatorOfYourOwn(PineconeTranslator):
    """Stands in for a structured_query_translator written for the store."""


@pytest.mark.parametrize(
    ("store_type", "key", "value"),
    [
        (OpenSearchVectorSearch, "boolean_filter", {"term": {"a": "b"}}),
        (ElasticsearchStore, "custom_query", lambda body, query: body),
    ],
)
def test_search_kwargs_check_covers_a_translator_of_your_own_on_the_store(
    store_type, key, value
):
    store = object.__new__(store_type)

    with pytest.raises(ValueError, match=f"search_kwargs sets '{key}', which"):
        make_retriever(
            store,
            ["d1"],
            structured_query_translator=TranslatorOfYourOwn(),
            search_kwargs={key: value},
        )


def test_search_kwargs_that_narrow_an_opensearch_search_are_accepted():
    store = object.__new__(OpenSearchVectorSearch)
    search_kwargs = {"k": 3, "score_threshold": 0.5}

    retriever = make_retriever(store, ["d1"], search_kwargs=search_kwargs)

    assert retriever.search_kwargs == search_kwargs


@pytest.mark.asyncio
async def test_other_search_kwargs_reach_the_store(chroma, searches):
    retriever = make_retriever(chroma, ["d1"], search_kwargs={"k": 3})

    await retriever.ainvoke("cats")

    assert searches == [{"filter": {"document_id": {"$eq": "d1"}}, "k": 3}]


@pytest.mark.asyncio
async def test_user_without_permissions_gets_nothing_and_no_search_runs(
    chroma, searches
):
    calls: List[str] = []
    retriever = make_retriever(
        chroma, ["d1"], query_constructor=query_constructor(calls=calls)
    )
    permit = cast(FakePermit, retriever._permit_client)

    await retriever.ainvoke("cats")
    permit.permitted_ids = []
    docs = await retriever.ainvoke("dogs")

    assert docs == []
    assert len(searches) == 1
    assert calls == ["cats"]


@pytest.mark.asyncio
async def test_async_entry_points_apply_the_permission_filter(chroma, searches):
    retriever = make_retriever(chroma, ["d1"])
    chain = RunnableLambda(lambda query: query) | retriever

    await retriever.abatch(["cats", "dogs"])
    [chunk async for chunk in retriever.astream("cats")]
    await chain.ainvoke("cats")

    assert searches == [{"filter": {"document_id": {"$eq": "d1"}}}] * 4


@pytest.mark.parametrize(
    "call",
    [
        lambda retriever: retriever.invoke("cats"),
        lambda retriever: retriever.batch(["cats"]),
        lambda retriever: list(retriever.stream("cats")),
    ],
    ids=["invoke", "batch", "stream"],
)
def test_sync_entry_points_raise_instead_of_searching(chroma, searches, call):
    retriever = make_retriever(chroma, ["d1"])

    with pytest.raises(NotImplementedError, match="ainvoke"):
        call(retriever)
    assert searches == []


READ = {"permissions": [f"{RESOURCE_TYPE}:{ACTION}"]}
D1_IS_READABLE = {f"{RESOURCE_TYPE}:d1": READ}
ONLY_D1 = [{"filter": {"document_id": {"$eq": "d1"}}}]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("response", "expected_searches"),
    [
        ({**D1_IS_READABLE, "__tenant:default": READ}, ONLY_D1),
        ({**D1_IS_READABLE, "folder:f1": READ}, ONLY_D1),
        (
            {**D1_IS_READABLE, "document:d2": {"permissions": ["document:write"]}},
            ONLY_D1,
        ),
        ({**D1_IS_READABLE, "document:a:b": READ}, ONLY_D1),
        ({**D1_IS_READABLE, "document": READ}, ONLY_D1),
        ({**D1_IS_READABLE, "document:": READ}, ONLY_D1),
        ({**D1_IS_READABLE, "document:d4": {"permissions": []}}, ONLY_D1),
        ({**D1_IS_READABLE, "document:d5": {}}, ONLY_D1),
        (None, []),
    ],
    ids=[
        "tenant",
        "other_resource_type",
        "other_action",
        "colon_in_id",
        "no_colon",
        "empty_id",
        "empty_permissions",
        "missing_permissions",
        "null_response",
    ],
)
async def test_only_the_action_on_resources_of_the_type_is_permitted(
    chroma, searches, response, expected_searches
):
    retriever = make_retriever(chroma, None)
    retriever._permit_client = cast(Permit, FakePermitResponse(response))

    await retriever.ainvoke("cats")

    assert searches == expected_searches


@pytest.mark.asyncio
async def test_revoked_permission_is_dropped_from_the_next_search(chroma, searches):
    retriever = make_retriever(chroma, ["d1", "d2"])
    permit = cast(FakePermit, retriever._permit_client)

    await retriever.ainvoke("cats")
    permit.permitted_ids = ["d1"]
    await retriever.ainvoke("cats")

    assert searches[1:] == [{"filter": {"document_id": {"$eq": "d1"}}}]


@pytest.mark.asyncio
async def test_initialize_allowed_ids_returns_the_grant_without_pinning_it(
    chroma, searches
):
    retriever = make_retriever(chroma, ["d1", "d2"])
    permit = cast(FakePermit, retriever._permit_client)

    assert await retriever.initialize_allowed_ids() == ["d1", "d2"]
    permit.permitted_ids = ["d1"]
    await retriever.ainvoke("cats")

    assert searches == [{"filter": {"document_id": {"$eq": "d1"}}}]


@pytest.mark.asyncio
async def test_query_after_a_revocation_never_searches_with_an_older_grant(
    chroma, searches
):
    permit = FakePermitHoldingFirstAnswer(["d1", "d2"])
    first_query_has_its_grant = asyncio.Event()

    async def construct(inputs: Dict[str, str]) -> StructuredQuery:
        if inputs["query"] == "first":
            first_query_has_its_grant.set()
        else:
            # Let the first query's older answer arrive before this query searches.
            permit.release_first_answer.set()
            await first_query_has_its_grant.wait()
        return StructuredQuery(query=inputs["query"], filter=None, limit=None)

    retriever = make_retriever(
        chroma, None, query_constructor=RunnableLambda(construct)
    )
    retriever._permit_client = cast(Permit, permit)

    async def first_in_flight_while_d2_is_revoked() -> None:
        first = asyncio.create_task(retriever.ainvoke("first"))
        await permit.first_grant_read.wait()
        permit.permitted_ids = ["d1"]
        await retriever.ainvoke("second")
        await first

    await asyncio.wait_for(first_in_flight_while_d2_is_revoked(), timeout=5)

    only_d1 = {"filter": {"document_id": {"$eq": "d1"}}}
    d1_or_d2 = {
        "filter": {
            "$or": [{"document_id": {"$eq": "d1"}}, {"document_id": {"$eq": "d2"}}]
        }
    }
    assert sorted(searches, key=str) == sorted([only_d1, d1_or_d2], key=str)


def test_permission_filter_refuses_an_empty_grant(chroma):
    retriever = make_retriever(chroma, [])

    with pytest.raises(RuntimeError, match="no permitted 'document' resources"):
        retriever._with_permitted_ids(
            StructuredQuery(query="cats", filter=None, limit=None), []
        )


@pytest.mark.asyncio
async def test_retriever_without_permit_client_fails_instead_of_searching(
    chroma, searches
):
    retriever = make_retriever(chroma, None)

    with pytest.raises(RuntimeError, match="no Permit client"):
        await retriever.ainvoke("cats")
    assert searches == []


@pytest.mark.parametrize("pdp_url", [None, "http://pdp.internal:7766"])
def test_api_key_builds_a_permit_client(chroma, pdp_url):
    retriever = make_retriever(chroma, None, api_key="permit-key", pdp_url=pdp_url)

    client = retriever._permit_client
    assert client is not None
    assert client.config.token == "permit-key"
    assert client.config.pdp == (pdp_url or Permit(token="permit-key").config.pdp)


def test_api_key_is_masked_in_repr_and_model_dump(chroma):
    retriever = make_retriever(chroma, None, api_key=SECRET)

    assert SECRET not in repr(retriever)
    assert SECRET not in str(retriever.model_dump())


def test_validation_errors_do_not_echo_the_api_key(chroma):
    # Short enough that pydantic's truncation of long inputs would not hide it.
    key = "pk-31337"
    with pytest.raises(ValidationError) as error:
        PermitSelfQueryRetriever(api_key=key, vectorstore=chroma)

    assert key not in str(error.value)


@pytest.mark.asyncio
async def test_from_permit_client_restricts_search_to_permitted_ids(chroma, searches):
    retriever = await PermitSelfQueryRetriever.from_permit_client(
        cast(Permit, FakePermit(["d1"])),
        user={"key": "user-1"},
        resource_type=RESOURCE_TYPE,
        action=ACTION,
        llm=FakeListLLM(responses=["unused"]),
        vectorstore=chroma,
    )
    retriever.query_constructor = query_constructor()

    await retriever.ainvoke("cats")

    assert searches == [{"filter": {"document_id": {"$eq": "d1"}}}]


@pytest.mark.asyncio
async def test_from_permit_client_takes_only_the_client_positionally(chroma):
    from_permit_client: Any = PermitSelfQueryRetriever.from_permit_client

    with pytest.raises(TypeError, match="positional argument"):
        await from_permit_client(
            cast(Permit, FakePermit(["d1"])),
            {"key": "user-1"},
            RESOURCE_TYPE,
            ACTION,
            FakeListLLM(responses=["unused"]),
            chroma,
        )


NO_FILTER_ANSWER = '```json\n{"query": "cats", "filter": "NO_FILTER"}\n```'


@pytest.mark.asyncio
@pytest.mark.parametrize("enable_limit", [False, True])
async def test_enable_limit_decides_whether_the_llm_is_offered_a_limit(
    chroma, searches, enable_limit
):
    recorder = PromptRecorder()
    retriever = await PermitSelfQueryRetriever.from_permit_client(
        permit_client=cast(Permit, FakePermit(["d1"])),
        user={"key": "user-1"},
        resource_type=RESOURCE_TYPE,
        action=ACTION,
        llm=FakeListLLM(responses=[NO_FILTER_ANSWER]),
        vectorstore=chroma,
        enable_limit=enable_limit,
    )

    await retriever.ainvoke("cats", config={"callbacks": [recorder]})

    assert ('"limit"' in recorder.prompts[0]) is enable_limit
    assert searches == ONLY_D1


class TranslatorWithoutLimits(PineconeTranslator):
    allowed_comparators = None
    allowed_operators = None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("translator", "comparators", "operators"),
    [
        (None, "eq | ne | gt | gte | lt | lte", "and | or"),
        (TranslatorWithoutLimits(), " | ".join(Comparator), " | ".join(Operator)),
    ],
    ids=["chroma", "custom_without_limits"],
)
async def test_default_prompt_offers_only_what_the_translator_accepts(
    chroma, translator, comparators, operators
):
    overrides: Dict[str, Any] = {
        "query_constructor": None,
        "llm": FakeListLLM(responses=[NO_FILTER_ANSWER]),
    }
    if translator is not None:
        overrides["structured_query_translator"] = translator
    recorder = PromptRecorder()
    retriever = make_retriever(chroma, ["d1"], **overrides)

    await retriever.ainvoke("cats", config={"callbacks": [recorder]})

    assert f"`comp` ({comparators})" in recorder.prompts[0]
    assert f"`op` ({operators})" in recorder.prompts[0]


def llm_answer(llm_filter: str) -> str:
    return "```json\n" + json.dumps({"query": "cats", "filter": llm_filter}) + "\n```"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "llm_filter",
    [
        'eq("topic", "cats")',
        'in("document_id", ["d1"])',
        'not(eq("document_id", "d2"))',
    ],
    ids=["attribute", "comparator", "operator"],
)
async def test_default_query_constructor_refuses_what_the_prompt_did_not_offer(
    chroma, searches, llm_filter
):
    retriever = make_retriever(
        chroma,
        ["d1"],
        query_constructor=None,
        llm=FakeListLLM(responses=[llm_answer(llm_filter)]),
    )

    with pytest.raises(OutputParserException):
        await retriever.ainvoke("cats")
    assert searches == []


@pytest.mark.asyncio
async def test_default_query_constructor_accepts_the_offered_attributes(
    chroma, searches
):
    llm_filter = 'and(eq("resource_type", "document"), eq("document_id", "d1"))'
    retriever = make_retriever(
        chroma,
        ["d1"],
        query_constructor=None,
        llm=FakeListLLM(responses=[llm_answer(llm_filter)]),
    )

    await retriever.ainvoke("cats")

    assert searches == [
        {
            "filter": {
                "$and": [
                    {
                        "$and": [
                            {"resource_type": {"$eq": "document"}},
                            {"document_id": {"$eq": "d1"}},
                        ]
                    },
                    {"document_id": {"$eq": "d1"}},
                ]
            }
        }
    ]
