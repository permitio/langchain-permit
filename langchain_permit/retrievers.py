import os
from typing import Any, List, Optional, Dict, Callable, Tuple
from pydantic import BaseModel, Field, field_validator, PrivateAttr, ConfigDict
from langchain_core.callbacks import CallbackManagerForRetrieverRun
from langchain_core.documents import Document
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
from langchain.retrievers import SelfQueryRetriever, EnsembleRetriever
from permit import Permit, User, Action, Context
import asyncio
from langchain_core.language_models import BaseLanguageModel
from langchain_core.vectorstores import VectorStore
from langchain.chains.query_constructor.base import (
    StructuredQueryOutputParser,
    get_query_constructor_prompt,
)
from langchain.chains.query_constructor.schema import AttributeInfo


class _PermittedIdsTranslator(Visitor):
    """Restricts every structured query to the resource IDs the user may access.

    Wraps the vector store's own translator and adds the restriction in LangChain's
    filter language, so the store applies it during the search on any supported store.
    """

    def __init__(self, base: Visitor, retriever: "PermitSelfQueryRetriever") -> None:
        self.base = base
        self.retriever = retriever
        self.allowed_comparators = base.allowed_comparators
        self.allowed_operators = base.allowed_operators

    def visit_operation(self, operation: Operation) -> Any:
        return self.base.visit_operation(operation)

    def visit_comparison(self, comparison: Comparison) -> Any:
        return self.base.visit_comparison(comparison)

    def visit_structured_query(
        self, structured_query: StructuredQuery
    ) -> Tuple[str, Dict[str, Any]]:
        permitted = self._permitted_ids_filter()
        if structured_query.filter is None:
            combined = permitted
        else:
            combined = Operation(
                operator=Operator.AND, arguments=[structured_query.filter, permitted]
            )
        return self.base.visit_structured_query(
            StructuredQuery(
                query=structured_query.query,
                filter=combined,
                limit=structured_query.limit,
            )
        )

    def _permitted_ids_filter(self) -> FilterDirective:
        retriever = self.retriever
        if not retriever._allowed_ids_initialized:
            raise RuntimeError(
                "Allowed IDs not initialized. Call initialize_allowed_ids() first."
            )
        if not retriever._allowed_ids:
            raise RuntimeError(
                f"The user has no permitted '{retriever.resource_type}' resources; "
                "refusing to run a vector search without the permission filter."
            )
        ids = retriever._allowed_ids
        comparators = self.base.allowed_comparators
        if comparators is None or Comparator.IN in comparators:
            return Comparison(
                comparator=Comparator.IN, attribute=retriever.id_field, value=ids
            )
        matches: List[FilterDirective] = [
            Comparison(comparator=Comparator.EQ, attribute=retriever.id_field, value=i)
            for i in ids
        ]
        if len(matches) == 1:
            return matches[0]
        return Operation(operator=Operator.OR, arguments=matches)


class PermitSelfQueryRetriever(SelfQueryRetriever, BaseModel):
    api_key: Optional[str] = Field(default=None, description="Permit.io API key")
    pdp_url: Optional[str] = Field(default=None, description="Optional PDP URL")
    id_field: str = Field(
        default="document_id",
        description="Field name for the document identifier in vector store matching the resource ID in Permit",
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
        default=False, description="Whether to enable limit in queries"
    )

    query_constructor: Optional[Any] = Field(default=None, alias="llm_chain")
    search_type: str = "similarity"
    search_kwargs: dict = Field(default_factory=dict)
    verbose: bool = False
    use_original_query: bool = False

    _permit_client: Optional[Permit] = PrivateAttr(default=None)
    _allowed_ids: List[str] = PrivateAttr(default=None)
    _allowed_ids_initialized: bool = PrivateAttr(default=False)

    model_config = ConfigDict(
        arbitrary_types_allowed=True,
    )

    def __init__(self, **data):
        super().__init__(**data)

        if self._permit_client is None and self.api_key:
            self._permit_client = Permit(token=self.api_key, pdp=self.pdp_url)

        self._allowed_ids = None
        self._allowed_ids_initialized = False

        metadata_field_info = [
            AttributeInfo(
                name=self.id_field,
                description="The document identifier that must be in the allowed list",
                type="string",
                enum=self._allowed_ids,
            ),
            AttributeInfo(
                name="resource_type", description="The type of resource", type="string"
            ),
        ]

        if not self.query_constructor:
            prompt = get_query_constructor_prompt(
                document_contents=f"Document of type {self.resource_type}",
                attribute_info=metadata_field_info,
            )
            output_parser = StructuredQueryOutputParser.from_components()
            self.query_constructor = prompt | self.llm | output_parser

        self.structured_query_translator = _PermittedIdsTranslator(
            base=self.structured_query_translator, retriever=self
        )

    @classmethod
    async def from_permit_client(
        cls,
        permit_client: Permit,
        user: Dict[str, Any],
        resource_type: str,
        action: str,
        llm: BaseLanguageModel,
        vectorstore: VectorStore,
        enable_limit: bool = False,
    ) -> "PermitSelfQueryRetriever":

        incoming_payload = {
            "permit_client": permit_client,
            "user": user,
            "resource_type": resource_type,
            "action": action,
            "llm": llm,
            "vectorstore": vectorstore,
            "enable_limit": enable_limit,
        }

        instance = cls(
            user=user,
            resource_type=resource_type,
            action=action,
            llm=llm,
            vectorstore=vectorstore,
            enable_limit=enable_limit,
        )
        instance._permit_client = permit_client
        instance._allowed_ids = await instance._get_permitted_ids()
        instance._allowed_ids_initialized = True

        metadata_field_info = [
            AttributeInfo(
                name=instance.id_field,
                description="The document identifier that must be in the allowed list",
                type="string",
                enum=instance._allowed_ids,
            ),
            AttributeInfo(
                name="resource_type", description="The type of resource", type="string"
            ),
        ]

        prompt = get_query_constructor_prompt(
            document_contents=f"Document of type {instance.resource_type}",
            attribute_info=metadata_field_info,
        )
        output_parser = StructuredQueryOutputParser.from_components()
        instance.query_constructor = prompt | instance.llm | output_parser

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

        allowed_ids = []
        # Loop through each permission key in the format "resource_type:resource_id"
        for resource_key in permissions.keys():
            if ":" in resource_key:
                resource_type, resource_id = resource_key.split(":", 1)
                if resource_type == self.resource_type:
                    # Check if read permission exists
                    if f"{self.resource_type}:{self.action}" in permissions[
                        resource_key
                    ].get("permissions", []):
                        allowed_ids.append(resource_id)

        return allowed_ids

    async def initialize_allowed_ids(self):
        """Initialize allowed_ids asynchronously if not already done."""
        if not self._allowed_ids_initialized:
            self._allowed_ids = await self._get_permitted_ids()
            self._allowed_ids_initialized = True

    async def _aget_relevant_documents(
        self, query: str, *, run_manager: CallbackManagerForRetrieverRun, **kwargs: Any
    ) -> List[Document]:

        await self.initialize_allowed_ids()
        if not self._allowed_ids:
            return []

        try:
            docs = await super()._aget_relevant_documents(
                query, run_manager=run_manager, **kwargs
            )

            run_manager.on_retriever_end(docs)
            return docs

        except Exception as e:
            run_manager.on_retriever_error(f"{e.__class__.__name__}: {str(e)}")
            raise

    async def invoke(self, query: str, **kwargs: Any) -> List[Document]:
        return await self._aget_relevant_documents(
            query,
            run_manager=CallbackManagerForRetrieverRun.get_noop_manager(),
            **kwargs,
        )

    def get_relevant_documents(
        self,
        query: str,
        *,
        run_manager: Optional[CallbackManagerForRetrieverRun] = None,
        **kwargs: Any,
    ) -> List[Document]:
        raise RuntimeError(
            "get_relevant_documents should not be called directly in an async context. "
            "Use await retriever.invoke() instead."
        )


class PermitEnsembleRetriever(EnsembleRetriever, BaseModel):
    """
    Data protection retriever that uses the ensemble capabilities to process permissions filtering after receiving results. Use Permit's `filter_objects` to filter the RAG resources with fine-grained authorization.
    """

    # Instance configuration
    api_key: str = Field(
        default_factory=lambda: os.getenv("PERMIT_API_KEY", ""),
        description="Permit.io API key",
    )
    pdp_url: Optional[str] = Field(
        default_factory=lambda: os.getenv("PERMIT_PDP_URL"),
        description="Optional PDP URL",
    )
    user: str = Field(..., description="User to check permissions for")
    action: str = Field(..., description="Action being performed")
    resource_type: str = Field(..., description="Type of resource being accessed")
    retrievers: List[BaseRetriever] = Field(
        ..., description="List of retrievers to ensemble"
    )
    weights: Optional[List[float]] = Field(
        default=None, description="Optional weights for retrievers"
    )

    class Config:
        arbitrary_types_allowed = True

    @field_validator("api_key")
    def validate_api_key(cls, v):
        if not v:
            raise ValueError(
                "PERMIT_API_KEY must be provided either through environment variable or directly"
            )
        return v

    def __init__(self, **data):
        # Initialize base EnsembleRetriever first
        EnsembleRetriever.__init__(
            self, retrievers=data.get("retrievers", []), weights=data.get("weights")
        )
        # Initialize Pydantic BaseModel
        BaseModel.__init__(self, **data)

        # Create the Permit client
        self._permit_client = Permit(token=self.api_key, pdp=self.pdp_url)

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

    async def _aget_relevant_documents(
        self, query: str, *, run_manager: CallbackManagerForRetrieverRun, **kwargs: Any
    ) -> List[Document]:
        """Get relevant documents from ensemble and filter by permissions."""
        # Start retrieval process
        run_manager.on_retriever_start(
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
                query, run_manager=run_manager, **kwargs
            )

            run_manager.on_event(
                "ensemble_retrieval_complete", {"retrieved_count": len(docs)}
            )

            # Apply permission filtering
            filtered_docs = await self._filter_by_permissions(docs)

            run_manager.on_retriever_end(
                filtered_docs,
                {
                    "initial_count": len(docs),
                    "permitted_count": len(filtered_docs),
                    "filtered_out": len(docs) - len(filtered_docs),
                },
            )

            return filtered_docs

        except Exception as e:
            run_manager.on_retriever_error(f"{e.__class__.__name__}: {str(e)}")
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
