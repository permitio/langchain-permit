import logging
import os
from typing import Any, Dict, List, Optional, Self, Tuple, Type

from langchain.chains.query_constructor.base import (
    StructuredQueryOutputParser,
    get_query_constructor_prompt,
)
from langchain.chains.query_constructor.schema import AttributeInfo
from langchain.retrievers import EnsembleRetriever, SelfQueryRetriever
from langchain_core.callbacks import (
    AsyncCallbackManagerForRetrieverRun,
    CallbackManagerForRetrieverRun,
)
from langchain_core.documents import Document
from langchain_core.language_models import BaseLanguageModel
from langchain_core.retrievers import BaseRetriever
from langchain_core.structured_query import (
    Comparator,
    Comparison,
    FilterDirective,
    Operation,
    Operator,
    StructuredQuery,
    Visitor,
)
from langchain_core.vectorstores import VectorStore
from permit import Context, Permit
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    PrivateAttr,
    SecretStr,
    field_validator,
    model_validator,
)

logger = logging.getLogger(__name__)


def _build_permit_client(api_key: SecretStr, pdp_url: Optional[str]) -> Permit:
    """Builds a Permit client, using Permit's default PDP when ``pdp_url`` is unset."""
    token = api_key.get_secret_value()
    if pdp_url:
        return Permit(token=token, pdp=pdp_url)
    return Permit(token=token)


def _translators_that_lose_the_permission_filter() -> Dict[Type[Visitor], str]:
    """Maps the builtin translators that cannot keep the permission filter to why.

    The LLM writes the values and field names of its filter, so they must reach the
    store as data. These translators, or the store clients that take their output,
    splice them into a filter string without escaping, or merge conditions by field
    name, so the LLM's filter can step outside the AND with the permission filter.
    """
    from langchain_community.query_constructors.dashvector import (
        DashvectorTranslator,
    )
    from langchain_community.query_constructors.databricks_vector_search import (
        DatabricksVectorSearchTranslator,
    )
    from langchain_community.query_constructors.deeplake import DeepLakeTranslator
    from langchain_community.query_constructors.hanavector import HanaTranslator
    from langchain_community.query_constructors.milvus import MilvusTranslator
    from langchain_community.query_constructors.myscale import MyScaleTranslator
    from langchain_community.query_constructors.redis import RedisTranslator
    from langchain_community.query_constructors.supabase import (
        SupabaseVectorTranslator,
    )
    from langchain_community.query_constructors.tencentvectordb import (
        TencentVectorDBTranslator,
    )
    from langchain_community.query_constructors.timescalevector import (
        TimescaleVectorTranslator,
    )
    from langchain_community.query_constructors.vectara import VectaraTranslator
    from langchain_community.query_constructors.weaviate import WeaviateTranslator

    unescaped = "puts values and field names into a filter string without escaping"
    ungrouped = "joins AND and OR conditions without parentheses and " + unescaped
    return {
        DashvectorTranslator: ungrouped,
        MyScaleTranslator: ungrouped,
        DeepLakeTranslator: unescaped,
        MilvusTranslator: unescaped,
        SupabaseVectorTranslator: unescaped,
        TencentVectorDBTranslator: unescaped,
        VectaraTranslator: unescaped,
        RedisTranslator: "puts text values into a Redis query string without escaping",
        TimescaleVectorTranslator: (
            "lets the timescale_vector client put field names into SQL without escaping"
        ),
        HanaTranslator: "lets HanaDB put field names into SQL without escaping",
        DatabricksVectorSearchTranslator: (
            "merges AND conditions into one dict keyed by field name, so the LLM's "
            "condition on the ID field replaces the permission filter"
        ),
        WeaviateTranslator: (
            "lets weaviate-client v3 put values into a GraphQL string without "
            "escaping backslashes"
        ),
    }


def _search_kwargs_that_drop_the_filter() -> List[
    Tuple[Type[VectorStore], Type[Visitor], Dict[str, str]]
]:
    """Lists the stores whose ``search_kwargs`` keys can drop the permission filter.

    Each entry is a store, the builtin translator LangChain pairs with it, and the
    keys with which the store ignores or replaces the search argument that holds
    the permission filter, so the search may run without it. Keys that only narrow
    the search or tune its ranking are not listed.
    """
    from langchain_community.query_constructors.elasticsearch import (
        ElasticsearchTranslator,
    )
    from langchain_community.query_constructors.opensearch import (
        OpenSearchTranslator,
    )
    from langchain_community.vectorstores import (
        ElasticsearchStore,
        OpenSearchVectorSearch,
    )

    ignores_filter = (
        "makes OpenSearchVectorSearch ignore the 'filter' argument that holds the "
        "permission filter"
    )
    opensearch_keys = {
        "boolean_filter": ignores_filter,
        "efficient_filter": ignores_filter,
        "lucene_filter": ignores_filter,
        "subquery_clause": (
            "with the value 'filter' makes OpenSearchVectorSearch replace the "
            "permission filter with the k-NN query"
        ),
    }
    elasticsearch_keys = {
        "custom_query": (
            "lets a function replace the Elasticsearch query body that holds "
            "the permission filter"
        ),
    }
    return [
        (OpenSearchVectorSearch, OpenSearchTranslator, opensearch_keys),
        (ElasticsearchStore, ElasticsearchTranslator, elasticsearch_keys),
    ]


class PermitSelfQueryRetriever(SelfQueryRetriever, BaseModel):
    """Self-query retriever that only searches the documents the user may access.

    On every query it fetches from Permit the IDs of the ``resource_type`` resources
    the user may perform ``action`` on, and ANDs a filter matching those IDs on
    ``id_field`` into the structured query the LLM builds. The store's
    ``structured_query_translator`` turns that filter into the search's filter.
    After the search, every returned document's ``id_field`` metadata is checked
    against the permitted IDs; if any document is not permitted, the query raises
    ``RuntimeError`` and returns nothing. A user with no permitted resources gets no
    documents, and neither the LLM nor the vector store is called.

    The filter and the check compare only ``id_field``, never a document's resource
    type, so every ``id_field`` value in the collection must be an instance key of
    ``resource_type``. A collection that mixes resource types whose keys can overlap
    must be split, or must use keys that are unique across those types.

    Construction raises ``ValueError`` for the builtin translators whose filter
    reaches the store as an unescaped or ungrouped string, or that merge conditions
    by field name: those of MyScale, DashVector, DeepLake, Vectara, Milvus, Tencent
    VectorDB, Supabase, Redis, Timescale Vector, SAP HANA, Databricks Vector Search
    and Weaviate. Pass a ``structured_query_translator`` of your own for those
    stores. It also raises ``ValueError`` if ``search_kwargs`` sets a key the
    translator writes on every query, such as ``filter``, because the permission
    filter would replace it, or a key that makes the store ignore or replace the
    permission filter: ``boolean_filter``, ``efficient_filter``, ``lucene_filter``
    or ``subquery_clause`` with OpenSearch, and ``custom_query`` with Elasticsearch.
    Those keys are checked for LangChain's ``OpenSearchVectorSearch`` and
    ``ElasticsearchStore`` whatever the translator, and for LangChain's OpenSearch
    and Elasticsearch translators and their subclasses on any store.

    The default query constructor offers the LLM the ``id_field`` and
    ``resource_type`` attributes and the comparators and operators the translator
    supports. A filter that uses anything else raises ``OutputParserException``
    without searching. A filter on ``resource_type`` can only narrow the search;
    the retriever itself never filters on it.

    Only the async API is supported: ``ainvoke``, ``abatch``, ``astream`` and async
    chains. Sync calls such as ``invoke``, ``batch`` and ``stream`` raise
    ``NotImplementedError`` without searching.
    """

    api_key: Optional[SecretStr] = Field(default=None, description="Permit.io API key")
    pdp_url: Optional[str] = Field(default=None, description="Optional PDP URL")
    id_field: str = Field(
        default="document_id",
        description=(
            "Field name for the document identifier in vector store matching the "
            "resource ID in Permit"
        ),
    )
    user: Dict[str, Any] = Field(..., description="User to check permissions for")
    resource_type: str = Field(..., description="Type of resource to query")
    action: str = Field(..., description="Action being performed")
    llm: BaseLanguageModel = Field(
        ..., description="Language model for query construction"
    )
    vectorstore: VectorStore = Field(
        ..., description="Vector store for document retrieval"
    )
    enable_limit: bool = Field(
        default=False,
        description=(
            "Whether the default query constructor's prompt offers the LLM a limit "
            "on the number of documents to retrieve"
        ),
    )

    # Any rather than the base class's Runnable: it stays None until __init__
    # builds the default query constructor.
    query_constructor: Any = Field(default=None, alias="llm_chain")
    search_type: str = "similarity"
    search_kwargs: dict = Field(default_factory=dict)
    verbose: bool = False
    use_original_query: bool = False

    _permit_client: Optional[Permit] = PrivateAttr(default=None)

    model_config = ConfigDict(
        arbitrary_types_allowed=True,
        hide_input_in_errors=True,
    )

    @model_validator(mode="after")
    def _refuse_translators_that_lose_the_permission_filter(self) -> Self:
        translator = self.structured_query_translator
        for unsafe, reason in _translators_that_lose_the_permission_filter().items():
            if isinstance(translator, unsafe):
                raise ValueError(
                    f"PermitSelfQueryRetriever cannot use {type(translator).__name__} "
                    f"with {type(self.vectorstore).__name__}: it {reason}, so it "
                    "cannot keep the LLM's filter inside the filter on the user's "
                    "permitted IDs. Pass a structured_query_translator that builds "
                    "the filter as nested dicts or objects."
                )
        return self

    @model_validator(mode="after")
    def _refuse_search_kwargs_the_translator_replaces(self) -> Self:
        sample = self._with_permitted_ids(
            StructuredQuery(query="", filter=None, limit=None), ["permitted-id"]
        )
        _, written = self.structured_query_translator.visit_structured_query(sample)
        replaced = sorted(set(written) & set(self.search_kwargs))
        if replaced:
            keys = ", ".join(repr(key) for key in replaced)
            raise ValueError(
                f"search_kwargs sets {keys}, which "
                f"{type(self.structured_query_translator).__name__} writes on every "
                "query to restrict the search to the user's permitted documents, so "
                "the value in search_kwargs would be replaced. Express that "
                "restriction through the structured filter instead (a custom "
                "query_constructor), or through an option of the vector store."
            )
        return self

    @model_validator(mode="after")
    def _refuse_search_kwargs_that_drop_the_permission_filter(self) -> Self:
        translator = self.structured_query_translator
        refused = _search_kwargs_that_drop_the_filter()
        for store_type, translator_type, reasons in refused:
            if not (
                isinstance(self.vectorstore, store_type)
                or isinstance(translator, translator_type)
            ):
                continue
            dropping = sorted(set(reasons) & set(self.search_kwargs))
            if dropping:
                key = dropping[0]
                raise ValueError(
                    f"search_kwargs sets {key!r}, which {reasons[key]}, so the "
                    "search may run without the filter on the user's permitted IDs. "
                    "Remove it from search_kwargs; to narrow the search further, add "
                    "the condition to the structured filter (a custom "
                    "query_constructor)."
                )
        return self

    def __init__(self, **data: Any) -> None:
        super().__init__(**data)

        if self._permit_client is None and self.api_key:
            self._permit_client = _build_permit_client(self.api_key, self.pdp_url)

        metadata_field_info = [
            AttributeInfo(
                name=self.id_field,
                description="The document identifier that must be in the allowed list",
                type="string",
            ),
            AttributeInfo(
                name="resource_type", description="The type of resource", type="string"
            ),
        ]

        if not self.query_constructor:
            comparators = self.structured_query_translator.allowed_comparators
            if comparators is None:
                comparators = tuple(Comparator)
            operators = self.structured_query_translator.allowed_operators
            if operators is None:
                operators = tuple(Operator)
            prompt = get_query_constructor_prompt(
                document_contents=f"Document of type {self.resource_type}",
                attribute_info=metadata_field_info,
                allowed_comparators=comparators,
                allowed_operators=operators,
                enable_limit=self.enable_limit,
            )
            output_parser = StructuredQueryOutputParser.from_components(
                allowed_comparators=comparators,
                allowed_operators=operators,
                allowed_attributes=[info.name for info in metadata_field_info],
            )
            self.query_constructor = prompt | self.llm | output_parser

    @classmethod
    async def from_permit_client(
        cls,
        permit_client: Permit,
        *,
        user: Dict[str, Any],
        resource_type: str,
        action: str,
        llm: BaseLanguageModel,
        vectorstore: VectorStore,
        enable_limit: bool = False,
    ) -> "PermitSelfQueryRetriever":
        """Creates a retriever that fetches permissions with an existing Permit client.

        Only ``permit_client`` may be passed positionally; pass the other arguments
        by keyword.

        Args:
            permit_client: The Permit client to fetch the user's permissions with.
            user: The Permit user to fetch permissions for, e.g. ``{"key": "user-1"}``.
            resource_type: The Permit resource type of the documents.
            action: The action the user must be permitted to perform on a document.
            llm: The language model that builds the structured query.
            vectorstore: The vector store to search.
            enable_limit: Value for the retriever's ``enable_limit`` field.

        Returns:
            A retriever that uses ``permit_client`` and the default ``id_field``.
        """
        instance = cls(
            user=user,
            resource_type=resource_type,
            action=action,
            llm=llm,
            vectorstore=vectorstore,
            enable_limit=enable_limit,
        )
        instance._permit_client = permit_client
        return instance

    async def _get_permitted_ids(self) -> List[str]:
        if not self._permit_client:
            raise RuntimeError(
                "PermitSelfQueryRetriever has no Permit client: pass api_key, "
                "or create it with PermitSelfQueryRetriever.from_permit_client()."
            )

        permissions = await self._permit_client.get_user_permissions(
            user=self.user, resource_types=[self.resource_type]
        )
        if permissions is None:
            return []

        required = f"{self.resource_type}:{self.action}"
        allowed_ids = []
        # Keys are "<resource type>:<instance key>". Permit instance keys never
        # contain ":", so a key with an empty or ":"-containing instance part is
        # not a resource instance of this type.
        for resource_key, entry in permissions.items():
            resource_type, _, resource_id = resource_key.partition(":")
            if (
                resource_type == self.resource_type
                and resource_id
                and ":" not in resource_id
                and required in entry.get("permissions", [])
            ):
                allowed_ids.append(resource_id)
        return allowed_ids

    async def initialize_allowed_ids(self) -> List[str]:
        """Fetches the IDs of the resources the user may access right now.

        Retrieval fetches these IDs from Permit itself on every query, so calling this
        first is not required. The result is not cached or reused by later queries.

        Returns:
            The IDs of the ``resource_type`` resources the user may perform ``action``
            on.

        Raises:
            RuntimeError: If the retriever has no Permit client.
        """
        return await self._get_permitted_ids()

    def _with_permitted_ids(
        self, structured_query: StructuredQuery, permitted_ids: List[str]
    ) -> StructuredQuery:
        """Returns the query restricted to documents whose ``id_field`` is permitted.

        The restriction is written in LangChain's filter language, and the
        ``structured_query_translator`` turns it into the store's filter. A
        translator that cannot express it raises instead of searching. The documents
        the search returns are still checked against ``permitted_ids`` afterwards.
        """
        if not permitted_ids:
            raise RuntimeError(
                f"The user has no permitted '{self.resource_type}' resources; "
                "refusing to run a vector search without the permission filter."
            )
        permitted = self._permitted_ids_filter(permitted_ids)
        if structured_query.filter is None:
            restricted = permitted
        else:
            restricted = Operation(
                operator=Operator.AND, arguments=[structured_query.filter, permitted]
            )
        return StructuredQuery(
            query=structured_query.query,
            filter=restricted,
            limit=structured_query.limit,
        )

    def _permitted_ids_filter(self, permitted_ids: List[str]) -> FilterDirective:
        comparators = self.structured_query_translator.allowed_comparators
        if comparators is None or Comparator.IN in comparators:
            return Comparison(
                comparator=Comparator.IN, attribute=self.id_field, value=permitted_ids
            )
        matches: List[FilterDirective] = [
            Comparison(comparator=Comparator.EQ, attribute=self.id_field, value=i)
            for i in permitted_ids
        ]
        if len(matches) == 1:
            return matches[0]
        return Operation(operator=Operator.OR, arguments=matches)

    async def _aget_relevant_documents(
        self, query: str, *, run_manager: AsyncCallbackManagerForRetrieverRun
    ) -> List[Document]:
        # Kept local to this call, never on self: concurrent queries on one
        # retriever must each search with the grant they fetched.
        permitted_ids = await self._get_permitted_ids()
        if not permitted_ids:
            return []

        assert self.query_constructor is not None, "set in __init__"
        structured_query = await self.query_constructor.ainvoke(
            {"query": query}, config={"callbacks": run_manager.get_child()}
        )
        if self.verbose:
            logger.info("Generated Query: %s", structured_query)
        new_query, search_kwargs = self._prepare_query(
            query, self._with_permitted_ids(structured_query, permitted_ids)
        )
        docs = await self._aget_docs_with_query(new_query, search_kwargs)
        self._raise_if_not_permitted(docs, permitted_ids)
        return docs

    def _raise_if_not_permitted(
        self, docs: List[Document], permitted_ids: List[str]
    ) -> None:
        """Raises if any document's ``id_field`` is missing or not in ``permitted_ids``.

        The message is the same whatever the store returned: it names only the store
        type and ``id_field``, never a count, document contents or IDs, because those
        documents belong to resources the user may not access.
        """
        permitted = set(permitted_ids)
        # Compared as text: stores such as PGVector match a numeric metadata ID
        # against the string ID from Permit.
        if any(
            doc.metadata.get(self.id_field) is None
            or str(doc.metadata[self.id_field]) not in permitted
            for doc in docs
        ):
            raise RuntimeError(
                f"{type(self.vectorstore).__name__} returned document(s) whose "
                f"'{self.id_field}' metadata is missing or not permitted for this "
                "user, so the permission filter did not reach the search. No "
                "documents were returned. Check that the structured_query_translator "
                "builds a structured filter and that search_kwargs does not make the "
                "store ignore it."
            )

    def _get_relevant_documents(
        self, query: str, *, run_manager: CallbackManagerForRetrieverRun
    ) -> List[Document]:
        raise NotImplementedError(
            "PermitSelfQueryRetriever is async-only: it fetches the user's "
            "permissions from Permit before every search. Use "
            "`await retriever.ainvoke(query)`, `abatch`, `astream`, or an async "
            "chain instead."
        )


class PermitEnsembleRetriever(EnsembleRetriever, BaseModel):
    """Not usable in this release; it is being reworked.

    Use PermitSelfQueryRetriever.
    """

    # The ty: ignore comments in this class leave its type errors as they are:
    # the class is being reworked and is not usable in this release.

    # Instance configuration
    api_key: SecretStr = Field(
        default_factory=lambda: SecretStr(os.getenv("PERMIT_API_KEY", "")),
        description="Permit.io API key",
    )
    pdp_url: Optional[str] = Field(
        default_factory=lambda: os.getenv("PERMIT_PDP_URL"),
        description="Optional PDP URL",
    )
    user: str = Field(..., description="User to check permissions for")
    action: str = Field(..., description="Action being performed")
    resource_type: str = Field(..., description="Type of resource being accessed")
    retrievers: List[BaseRetriever] = Field(  # ty: ignore[incompatible-attribute-override]
        ..., description="List of retrievers to ensemble"
    )
    weights: Optional[List[float]] = Field(  # ty: ignore[incompatible-attribute-override]
        default=None, description="Optional weights for retrievers"
    )

    model_config = ConfigDict(
        arbitrary_types_allowed=True,
        hide_input_in_errors=True,
    )

    @field_validator("api_key")
    def validate_api_key(cls, v):
        if not v:
            raise ValueError(
                "PERMIT_API_KEY must be provided either through environment variable "
                "or directly"
            )
        return v

    def __init__(self, **data):
        # Initialize base EnsembleRetriever first
        EnsembleRetriever.__init__(
            self,
            retrievers=data.get("retrievers", []),
            weights=data.get("weights"),  # ty: ignore[invalid-argument-type]
        )
        # Initialize Pydantic BaseModel
        BaseModel.__init__(self, **data)

        # Create the Permit client
        self._permit_client = _build_permit_client(self.api_key, self.pdp_url)

    async def _filter_by_permissions(self, documents: List[Document]) -> List[Document]:
        """Filter documents by permissions."""
        # Extract document IDs
        doc_ids = [doc.metadata.get("id") for doc in documents if "id" in doc.metadata]

        if not doc_ids:
            return []

        try:
            # Prepare resources for permission check
            resources = [
                {"id": doc_id, "type": self.resource_type} for doc_id in doc_ids
            ]

            # Check permissions through Permit.io
            filtered_resources = await self._permit_client.filter_objects(
                user=self.user,
                action=self.action,
                context=Context(),
                resources=resources,
            )

            # Get allowed IDs
            allowed_ids = {r["id"] for r in filtered_resources}

            # Filter documents
            return [doc for doc in documents if doc.metadata.get("id") in allowed_ids]

        except Exception as e:
            raise RuntimeError(f"Permission filtering failed: {str(e)}")

    async def _aget_relevant_documents(  # ty: ignore[incompatible-method-override]
        self, query: str, *, run_manager: CallbackManagerForRetrieverRun, **kwargs: Any
    ) -> List[Document]:
        """Get relevant documents from ensemble and filter by permissions."""
        # Start retrieval process
        run_manager.on_retriever_start(  # ty: ignore[missing-attribute]
            query,
            {
                "retriever_type": self.__class__.__name__,
                "num_retrievers": len(self.retrievers),
                "resource_type": self.resource_type,
                "action": self.action,
            },
        )

        try:
            # Get documents from ensemble retrievers
            docs = await super()._aget_relevant_documents(
                query,
                run_manager=run_manager,  # ty: ignore[invalid-argument-type]
                **kwargs,
            )

            run_manager.on_event(  # ty: ignore[missing-attribute]
                "ensemble_retrieval_complete", {"retrieved_count": len(docs)}
            )

            # Apply permission filtering
            filtered_docs = await self._filter_by_permissions(docs)

            run_manager.on_retriever_end(
                filtered_docs,
                {  # ty: ignore[too-many-positional-arguments]
                    "initial_count": len(docs),
                    "permitted_count": len(filtered_docs),
                    "filtered_out": len(docs) - len(filtered_docs),
                },
            )

            return filtered_docs

        except Exception as e:
            run_manager.on_retriever_error(
                f"{e.__class__.__name__}: {str(e)}"  # ty: ignore[invalid-argument-type]
            )
            raise

    def get_relevant_documents(
        self,
        query: str,
        *,
        run_manager: Optional[CallbackManagerForRetrieverRun] = None,
        **kwargs: Any,
    ) -> List[Document]:
        """Synchronous entry point that wraps the async retrieval."""
        import asyncio

        try:
            # Attempt to use asyncio.run() if no event loop is running.
            return asyncio.run(self._aget_relevant_documents(query, **kwargs))
        except RuntimeError:
            # If there's an active event loop, fall back to get_event_loop().
            loop = asyncio.get_event_loop()
            return loop.run_until_complete(
                self._aget_relevant_documents(query, **kwargs)
            )
