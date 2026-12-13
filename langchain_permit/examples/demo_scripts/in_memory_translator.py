"""A self-query translator for LangChain's InMemoryVectorStore.

PermitSelfQueryRetriever restricts each search through the store's structured query
translator, and LangChain ships none for InMemoryVectorStore. This one turns the filter
into the function InMemoryVectorStore.similarity_search takes as `filter`. It offers the
chat model, and accepts, only EQ and IN comparisons joined with AND and OR, which covers
the retriever's own filter on the permitted IDs.
"""

from typing import Any, Callable, Dict, Tuple

from langchain_core.documents import Document
from langchain_core.structured_query import (
    Comparator,
    Comparison,
    Operation,
    Operator,
    StructuredQuery,
    Visitor,
)

DocumentFilter = Callable[[Document], bool]


class InMemoryTranslator(Visitor):
    """Translates a structured query filter into an InMemoryVectorStore filter."""

    allowed_comparators = (Comparator.EQ, Comparator.IN)
    allowed_operators = (Operator.AND, Operator.OR)

    def visit_comparison(self, comparison: Comparison) -> DocumentFilter:
        self._validate_func(comparison.comparator)
        field, value = comparison.attribute, comparison.value
        if comparison.comparator == Comparator.IN:
            return lambda doc: doc.metadata.get(field) in value
        return lambda doc: doc.metadata.get(field) == value

    def visit_operation(self, operation: Operation) -> DocumentFilter:
        self._validate_func(operation.operator)
        parts = [argument.accept(self) for argument in operation.arguments]
        combine = all if operation.operator == Operator.AND else any
        return lambda doc: combine(part(doc) for part in parts)

    def visit_structured_query(
        self, structured_query: StructuredQuery
    ) -> Tuple[str, Dict[str, Any]]:
        if structured_query.filter is None:
            return structured_query.query, {}
        return structured_query.query, {"filter": structured_query.filter.accept(self)}
