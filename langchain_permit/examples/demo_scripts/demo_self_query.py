"""Query an in-memory vector store through PermitSelfQueryRetriever.

Needs Python 3.11 to 3.13 and `lark`, which langchain-permit installs. Install with:

    pip install langchain-permit langchain-openai

Environment variables:
    PERMIT_API_KEY     Permit API key (required)
    PERMIT_PDP_URL     URL of your PDP (default: http://localhost:7766)
    OPENAI_API_KEY     used by the chat model and the embeddings (required)
    OPENAI_CHAT_MODEL  OpenAI chat model that parses the query (default: gpt-6-luna)

The store is LangChain's InMemoryVectorStore. The retriever restricts the search
through the store's self-query translator, and LangChain has none for
InMemoryVectorStore, so the demo passes InMemoryTranslator (in_memory_translator.py).

In Permit, USER needs the ACTION permission on RESOURCE_TYPE instances whose keys are
the `document_id` values below.
"""

# The demo prints its results.
# ruff: noqa: T201

import asyncio
import os

from langchain_core.documents import Document
from langchain_core.vectorstores import InMemoryVectorStore
from langchain_openai import ChatOpenAI, OpenAIEmbeddings

from langchain_permit.examples.demo_scripts.in_memory_translator import (
    InMemoryTranslator,
)
from langchain_permit.retrievers import PermitSelfQueryRetriever

# The user to filter the results for (synced to Permit's PDP).
USER = {"key": "user_123"}
# The resource type and action in the policy configured in Permit.
RESOURCE_TYPE = "my_resource"
ACTION = "view"
# The metadata field that holds each document's resource instance key in Permit.
ID_FIELD = "document_id"


async def main() -> None:
    # 1. Create some sample documents. Each stores its Permit resource key in ID_FIELD.
    texts = [
        ("doc1", "Alpha document about cats"),
        ("doc2", "Beta file with info on dogs"),
        ("doc3", "Gamma text referencing birds and cats"),
    ]
    docs = [
        Document(page_content=text, metadata={ID_FIELD: key}) for key, text in texts
    ]

    # 2. Build a small in-memory vector store.
    embeddings = OpenAIEmbeddings(model="text-embedding-3-small")
    vectorstore = InMemoryVectorStore.from_documents(docs, embeddings)

    # 3. Initialize the PermitSelfQueryRetriever. The chat model turns the question into
    #    a structured filter; the retriever adds the user's permitted IDs to it.
    chat_model = ChatOpenAI(model=os.getenv("OPENAI_CHAT_MODEL", "gpt-6-luna"))
    retriever = PermitSelfQueryRetriever(
        api_key=os.environ["PERMIT_API_KEY"],
        pdp_url=os.getenv("PERMIT_PDP_URL", "http://localhost:7766"),
        user=USER,
        resource_type=RESOURCE_TYPE,
        action=ACTION,
        id_field=ID_FIELD,
        llm=chat_model,
        vectorstore=vectorstore,
        structured_query_translator=InMemoryTranslator(),
    )

    # 4. Make a query.
    query = "Tell me about cats"
    results = await retriever.ainvoke(query)

    # 5. Print out the filtered results.
    print(f"Query: {query}")
    for i, doc in enumerate(results, start=1):
        print(f"Result #{i} (doc id: {doc.metadata[ID_FIELD]}): {doc.page_content}")


if __name__ == "__main__":
    asyncio.run(main())
