# LangChain Permit Integration

Combine [LangChain](https://github.com/hwchase17/langchain) and [Permit.io](https://permit.io/) to add robust access control and permission logic to your LLM applications. This package offers:

- **LangChain Tools** for JWT validation and direct permission checks
- **LangChain Retrievers** that automatically filter or retrieve only the documents your user is allowed to see (Self Query + Ensemble)
- Simple examples and demos to showcase usage

With this integration, you can:

- Validate user tokens and ensure only authorized requests get access
- Filter query results and documents by Permit’s policy logic (RBAC, ABAC, ReBAC)
- Seamlessly embed Permit checks in a RAG pipeline or a chain/agent-based workflow

---

## Features

1. **JWT Validation Tool**  
   Validate JSON Web Tokens against a JWKs endpoint or direct JWKs JSON.

2. **Permissions Check Tool**  
   Check user / resource / action with Permit’s PDP at runtime.

3. **PermitSelfQueryRetriever**  
   A self-querying retriever that uses an LLM to parse a user’s natural language query, asks Permit which documents the user may access, and restricts the vector store search to those documents.

4. **PermitEnsembleRetriever**  
   Combines multiple underlying retrievers (like BM25 + vector) and then calls Permit to filter out unauthorized results.

---

## Installation

```bash
pip install langchain-permit
```

Python 3.11 or newer is required. The [Permit SDK](https://docs.permit.io/sdk/python/quickstart-python/) (`permit`), `lark`, `requests` and `pyjwt` are installed with the package.

## Environment Variables

```bash
PERMIT_API_KEY=your_api_key
PERMIT_PDP_URL=http://localhost:7766   # or your real PDP
JWKS_URL=http://localhost:3458/.well-known/jwks.json  # For JWT validation
OPENAI_API_KEY=sk-...                 # If using OpenAI embeddings or chat models
```

The demo scripts in `langchain_permit/examples/demo_scripts/` read these variables; the JWT demo also reads `TEST_JWT_TOKEN`, and the SelfQuery demo reads `OPENAI_CHAT_MODEL` (default `gpt-6-luna`).

For usage, you’ll want to confirm your PDP is running, or you have Permit.io set up to match your policy configuration (resource types, roles, etc.). See [Permit Docs](https://docs.permit.io/concepts/pdp/overview/) for more on setting up the PDP container and writing policy rules.

## Basic Usage Examples

### JWT Validation Tool

The `LangchainJWTValidationTool` allows you to validate JSON Web Tokens (JWTs) using a JSON Web Key Set (JWKS) provided via a URL or direct JSON. It integrates with LangChain as a tool but also provides public methods (`validate` and `get_claims`) for standalone usage.

#### Features

- Validates JWTs with signature verification using a JWKS.
- Extracts JWT claims without signature verification.
- Supports both LangChain tool interface and direct method calls.
- Allows session-based usage with a stored token or dynamic token passing.

### Usage

1. **Initialize the Tool**: Provide a JWKS source (either a URL or JSON). Optionally, provide a token for session-based use.
2. **Validate a Token**: Use the `validate` method to check the token’s validity with signature verification.
3. **Extract Claims**: Use the `get_claims` method to extract claims without verifying the signature.

#### Example 1: Using a JWKS URL with a Stored Token

```python
from langchain_permit.tools import LangchainJWTValidationTool

# Initialize with a JWKS URL and a token
tool = LangchainJWTValidationTool(
    jwks_url="http://localhost:3458/.well-known/jwks.json",
    token="eyJhbGciOiJSUzI1NiIsImtpZCI6InRhb2ZpcS1pZCJ9.eyJzdWIiOiIxMjMifQ.SignatureHere"
)

# Validate the stored token
try:
    validated_claims = tool.validate()
    print("Validated claims:", validated_claims)
except ValueError as e:
    print("Validation error:", e)

# Extract claims from the stored token
try:
    claims = tool.get_claims()
    print("Extracted claims:", claims)
except ValueError as e:
    print("Claims extraction error:", e)
```

#### Example 2: Using a JWKS JSON File with a Dynamic Token

```python
from langchain_permit.tools import LangchainJWTValidationTool
import json

# Load JWKS from a file
with open("jwks.json", "r") as f:
    jwks_data = json.load(f)

# Initialize with JWKS JSON (no stored token)
tool = LangchainJWTValidationTool(jwks_json=jwks_data)

# Validate a token dynamically
try:
    validated_claims = tool.validate("eyJhbGciOiJSUzI1NiIsImtpZCI6InRhb2ZpcS1pZCJ9.eyJzdWIiOiIxMjMifQ.SignatureHere")
    print("Validated claims:", validated_claims)
except ValueError as e:
    print("Validation error:", e)

# Extract claims dynamically
try:
    claims = tool.get_claims("eyJhbGciOiJSUzI1NiIsImtpZCI6InRhb2ZpcS1pZCJ9.eyJzdWIiOiIxMjMifQ.SignatureHere")
    print("Extracted claims:", claims)
except ValueError as e:
    print("Claims extraction error:", e)
```

### Notes

- **JWKS Requirement**: You must provide either a `jwks_url` or `jwks_json` when initializing the tool. The JWKS must contain a key matching the token's `kid` for `validate` to work.
- **JWKS URL**: `jwks_url` must use `https`. Plain `http` is accepted only for `localhost` or a loopback address such as `127.0.0.1`; any other `http` URL raises `ValueError` when the tool is created. The tool fetches the JWKS with a 10-second timeout and caches it for 5 minutes, fetching it again early when a token names a `kid` the cached copy lacks.
- **Checked Claims**: `validate` accepts only RS256-signed tokens that carry an `exp` claim. Pass `audience=` and `issuer=` when creating the tool to also require a matching `aud` and `iss`. A token with an `aud` claim fails validation unless `audience=` is set.
- **Token Flexibility**: The `token` parameter is optional during initialization. If not provided, you must pass a token to `validate` or `get_claims`. When the tool is called through LangChain (`invoke`, `ainvoke` or an agent), `jwt_token` may be omitted to validate the token given at initialization.
- **Validation vs. Claims Extraction**: `validate` verifies the token's signature, while `get_claims` extracts claims without verification (use with trusted tokens only).
- **Error Handling**: Always wrap calls in `try-except` blocks to handle `ValueError` exceptions (e.g., invalid token, unreachable JWKS URL).

### Permission Check Tool

```python
import asyncio

from permit import Permit
from langchain_permit.tools import LangchainPermissionsCheckTool

permit_client = Permit(
    token="permit_api_key_here",
    pdp="http://localhost:7766",  # or your real deployment url
)

permissions_checker = LangchainPermissionsCheckTool(
    name="permission_check",
    permit=permit_client,
)


async def main() -> None:
    result = await permissions_checker.ainvoke(
        {
            "user": {"key": "user123"},
            "action": "read",
            "resource": {"type": "Document", "key": "doc123", "tenant": "default"},
        }
    )
    print("Permission check result:", result)


asyncio.run(main())
```

The tool returns `{"allowed": True}` only when Permit's `check` returns `True`. It returns `{"allowed": False}` when Permit denies the action, and also when the call to Permit fails, for example because the PDP is unreachable; the failure is logged as a warning. A malformed `user` or `resource` raises `ValueError` without calling Permit.

Check out `langchain_permit/examples/demo_scripts/demo_permissions_check.py` for a runnable demonstration.

### PermitSelfQueryRetriever

A custom retriever that limits the vector search to the documents a user may access. For each query it:

1. Asks Permit which `resource_type` instances the user may perform `action` on.
2. Uses a chat model to parse the question into a structured filter (Self Query).
3. Adds the permitted IDs to that filter, so the vector store applies both in the same search.

If the user may not access any instance, it returns no documents and runs no search.

What it needs:

- **A vector store with a LangChain self-query translator**, such as Chroma (`langchain-chroma`). FAISS has none: building the retriever on it fails with `Self query retriever with Vector Store type ... not supported`. The demo uses Chroma.
- **A chat model** for `llm`. The example below uses OpenAI and needs `OPENAI_API_KEY`.
- **The resource key in each document's metadata.** `id_field` (default `document_id`) names the metadata field whose value must equal the document's resource instance key in Permit; store it as a string.
- Python 3.11 or newer, and `lark`, which `langchain-permit` installs.

```bash
pip install langchain-permit langchain-chroma langchain-openai
```

```python
import asyncio
import os

from langchain_chroma import Chroma
from langchain_core.documents import Document
from langchain_openai import ChatOpenAI, OpenAIEmbeddings
from langchain_permit.retrievers import PermitSelfQueryRetriever


async def main() -> None:
    # Each document stores its Permit resource instance key under `document_id`.
    docs = [
        Document(page_content="Alpha document about cats", metadata={"document_id": "doc1"}),
        Document(page_content="Beta file with info on dogs", metadata={"document_id": "doc2"}),
    ]
    vectorstore = Chroma.from_documents(
        docs, OpenAIEmbeddings(model="text-embedding-3-small")
    )
    chat_model = ChatOpenAI(model="gpt-6-luna")  # any LangChain chat model

    retriever = PermitSelfQueryRetriever(
        api_key=os.environ["PERMIT_API_KEY"],
        pdp_url=os.getenv("PERMIT_PDP_URL", "http://localhost:7766"),
        user={"key": "user_123"},
        resource_type="my_resource",
        action="view",
        id_field="document_id",  # the default
        llm=chat_model,
        vectorstore=vectorstore,
    )

    for doc in await retriever.ainvoke("Which docs talk about cats?"):
        print(doc.metadata["document_id"], doc.page_content)


asyncio.run(main())
```

The retriever is async-only. Call `await retriever.ainvoke(query)`, `await retriever.abatch([...])`, or use it in an async chain such as `await (retriever | format_docs).ainvoke(query)`. The synchronous `invoke`, `batch`, `stream` and `get_relevant_documents` raise `NotImplementedError`. Permit is queried on every call, so a change to the user's permissions applies to the next query.

If you already have a `Permit` client, build the retriever with the `from_permit_client` coroutine instead. It always uses the default `id_field`:

```python
import os

from permit import Permit
from langchain_permit.retrievers import PermitSelfQueryRetriever

permit_client = Permit(
    token=os.environ["PERMIT_API_KEY"],
    pdp=os.getenv("PERMIT_PDP_URL", "http://localhost:7766"),
)

# Inside an async function; `chat_model` and `vectorstore` are as above.
retriever = await PermitSelfQueryRetriever.from_permit_client(
    permit_client=permit_client,
    user={"key": "user_123"},
    resource_type="my_resource",
    action="view",
    llm=chat_model,
    vectorstore=vectorstore,
)
```

See a complete script at `langchain_permit/examples/demo_scripts/demo_self_query.py`.

### PermitEnsembleRetriever

This retriever leverages EnsembleRetriever from LangChain, merging multiple child retrievers, and then uses Permit to filter out any unauthorized docs.

The example uses FAISS and OpenAI embeddings: `pip install langchain-permit faiss-cpu langchain-openai`.

```python
import os
import asyncio
from langchain_core.documents import Document
from langchain_community.vectorstores import FAISS
from langchain_openai import OpenAIEmbeddings
from langchain_permit.retrievers import PermitEnsembleRetriever

async def main():
    # Sample documents
    texts = [
        ("doc_a", "Cats are wonderful creatures..."),
        ("doc_b", "Dogs are quite loyal..."),
    ]
    docs = [Document(page_content=txt, metadata={"id": idx}) for (idx, txt) in texts]

    # Vector store
    embeddings = OpenAIEmbeddings()
    vectorstore = FAISS.from_documents(docs, embedding=embeddings)
    vector_retriever = vectorstore.as_retriever(search_kwargs={"k": 2})

    # Ensemble with just one child retriever for simplicity
    ensemble_retriever = PermitEnsembleRetriever(
        api_key=os.getenv("PERMIT_API_KEY", ""),
        pdp_url=os.getenv("PERMIT_PDP_URL"),
        user="user_abc",
        action="view",
        resource_type="my_resource",
        retrievers=[vector_retriever],  # Or pass multiple retrievers
    )

    query = "tell me about cats"
    results = await ensemble_retriever.ainvoke(query)

    for i, doc in enumerate(results, start=1):
        print(f"{i}. {doc.metadata.get('id')}: {doc.page_content}")

if __name__ == "__main__":
    asyncio.run(main())
```

Check out `langchain_permit/examples/demo_scripts/demo_ensemble.py` for a more complete version.

## Requirements

1. Python 3.11+
2. [Permit.io](https://app.permit.io/) Account
3. [LangChain](https://python.langchain.com/docs/introduction/) 0.3 (`langchain` and `langchain-core` 0.3.x are installed with the package)

## Security

To report a vulnerability, see [SECURITY.md](SECURITY.md).

## License

This project is MIT Licensed. See [Permit.io Docs](https://docs.permit.io/) for terms related to the Permit PDP and hosted services.
