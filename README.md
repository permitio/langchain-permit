# LangChain Permit Integration

> [!IMPORTANT]
> **This repository has moved to [permitio/integrations](https://github.com/permitio/integrations/tree/main/langchain-permit).** It is archived and gets no
> more updates. The package is still called `langchain-permit`, and new versions are released from the
> `langchain-permit` folder there. Open issues and pull requests in
> [permitio/integrations](https://github.com/permitio/integrations).

Combine [LangChain](https://github.com/hwchase17/langchain) and [Permit.io](https://permit.io/) to add access control and permission checks to your LLM applications. This package offers:

- **LangChain Tools** for JWT validation and direct permission checks
- **A LangChain retriever**, `PermitSelfQueryRetriever`, that searches only the documents your user is allowed to see
- Demo scripts in this repository, which are not included in the installed package

With this integration, you can:

- Validate user tokens and ensure only authorized requests get access
- Check whether a user may perform an action on a resource, using Permit’s policy logic (RBAC, ABAC, ReBAC)
- Restrict retrieval to the documents that the user’s roles on resource instances allow
- Embed Permit checks in a RAG pipeline or a chain/agent-based workflow

---

## Features

1. **JWT Validation Tool**  
   Validate JSON Web Tokens against a JWKs endpoint or direct JWKs JSON.

2. **Permissions Check Tool**  
   Check user / resource / action with Permit’s PDP at runtime.

3. **PermitSelfQueryRetriever**  
   A self-querying retriever that uses an LLM to parse a user’s natural language query, asks Permit which documents the user may access, and restricts the vector store search to those documents.

---

## Installation

```bash
pip install langchain-permit
```

Python 3.11 to 3.13 is supported; CI tests 3.11 and 3.13. The package runs on LangChain 1.x: `langchain-core` 1.x, `langchain-classic` (where LangChain 1.0 moved `SelfQueryRetriever`) and `langchain-community` 0.4.1 are installed with it. The [Permit SDK](https://docs.permit.io/sdk/python/quickstart-python/) (`permit`), `lark`, `requests` and `pyjwt` are installed with the package.

## Upgrading from 0.2.x

0.3.0 moves to LangChain 1.x. The API of the tools and the retriever is unchanged.

- **LangChain 1.x is required**: `langchain-core>=1.2.22,<2`, `langchain-classic>=1.0.7,<2`, `langchain-community` 0.4.1 and `langchain-text-splitters>=1.1.2,<2`. 0.2.x required the 0.3 lines, whose advisories are fixed only in 1.x. Migration: move your app to LangChain 1.x, and your integration packages to their 1.x lines (for example `langchain-openai>=1.1.14`).
- **`langchain` is no longer a dependency.** LangChain 1.0 moved `SelfQueryRetriever` and the query constructor to `langchain-classic`, which the package now uses. Migration: none, unless your app imported `langchain` through this package; then add it to your own dependencies.
- **`langchain-community` is held at 0.4.1.** 0.4.2 removed `DatabricksVectorSearch`, which `langchain-classic`'s self-query translator lookup still imports, so with 0.4.2 every vector store fails to build a retriever unless you pass a `structured_query_translator`. Migration: none; a resolver picks 0.4.1. `langchain-community` also warns on import that it is being sunset.
- **`get_relevant_documents` is gone**, from every LangChain retriever: `langchain-core` 1.x removed it. Migration: use `await retriever.ainvoke(query)`.

## Upgrading from 0.1.x

0.2.0 changes how several entry points behave. Each item gives the change, then what to do.

- **Python 3.11 to 3.13 is required.** 0.1.x allowed Python 3.9. Migration: run on Python 3.11, 3.12 or 3.13.
- **The Permit SDK 3.x is required** (`permit>=3.0.1,<4`); 0.1.x used 2.x. Migration: upgrade `permit` to 3.0.1 or newer.
- **Fewer packages are installed.** `langchain-openai`, `langchain-chroma`, `chromadb`, `openai`, `tiktoken`, `unstructured`, `libmagic`, `python-dotenv`, `jwcrypto` and `langchain-tests` are no longer dependencies. Migration: install the ones your app imports, for example `pip install langchain-openai langchain-chroma`.
- **`PermitSelfQueryRetriever.invoke` is no longer a coroutine.** In 0.1.x, `await retriever.invoke(query)` ran the query. `invoke` is now LangChain's synchronous method and, like `batch` and `stream`, raises `NotImplementedError` without searching. Migration: use `await retriever.ainvoke(query)`, `abatch`, `astream` or an async chain.
- **A `structured_query_translator` you pass must subclass `langchain_core.structured_query.Visitor`.** Any other object raises `ValueError` at construction. Migration: subclass `Visitor`, or use one of LangChain's translators, such as `ChromaTranslator`.
- **The translators of 12 stores are refused.** Construction raises `ValueError` for MyScale, DashVector, DeepLake, Vectara, Milvus, Tencent VectorDB, Supabase, Redis, Timescale Vector, SAP HANA, Databricks Vector Search and Weaviate. Migration: pass a `structured_query_translator` of your own that builds the filter as nested dicts or objects; see "Construction errors" under PermitSelfQueryRetriever.
- **`search_kwargs` may not set a key the translator writes**, such as `filter` with Chroma, or a key that makes the store ignore or replace the permission filter, such as `boolean_filter` with OpenSearch; construction raises `ValueError`. Migration: express that restriction in a custom `query_constructor` or through an option of the vector store; see "Construction errors" under PermitSelfQueryRetriever.
- **Every returned document must carry a permitted `id_field` value.** Otherwise the query raises `RuntimeError` and returns no documents. Migration: store each document's Permit resource instance key, as a string, under `id_field` (default `document_id`).
- **`from_permit_client` takes only `permit_client` positionally, and does not call Permit.** The retriever fetches the user's permitted IDs at the start of each query, so a Permit error comes from the query. Migration: pass the other arguments by keyword, handle Permit errors around `ainvoke`, and drop any `initialize_allowed_ids()` call made before querying.
- **A `PermitSelfQueryRetriever` built without `api_key` and without `from_permit_client` raises `RuntimeError` on every query.** Migration: pass `api_key`, or build the retriever with `from_permit_client`.
- **`enable_limit=True` takes effect**: the default query constructor's prompt now offers the chat model a limit on the number of documents. Migration: none needed; with `False`, the prompt offers no limit.
- **`PermitSelfQueryRetriever.api_key` is a pydantic `SecretStr`.** The constructor still accepts a string. Migration: read the key with `retriever.api_key.get_secret_value()`.
- **`PermitEnsembleRetriever` is removed.** It could not be constructed in 0.1.x: its constructor raised `ValidationError`. Migration: use `PermitSelfQueryRetriever`.
- **JWT validation requires an `exp` claim.** Migration: issue tokens with an `exp` claim.
- **`jwks_url` must use https**, or plain http to `localhost` or a loopback address. The rule is checked on the URL as `requests` sends it and on every redirect target before it is requested, and any other URL raises `ValueError`. At most 5 redirects are followed. Plain http must also bypass any proxy: when `HTTP_PROXY` or `ALL_PROXY` (in either case) or the system proxy settings give `requests` a proxy for the URL, the fetch raises `ValueError` unless `NO_PROXY` names the host. Migration: serve the JWKS over https, or pass the key set as `jwks_json`; for a plain-http URL behind a proxy, add its host to `NO_PROXY`.
- **Each tool caches the JWKS for 5 minutes and starts at most one fetch every 30 seconds**, failed fetches included. A token with an unknown `kid` makes it fetch the JWKS again once 30 seconds have passed since the last fetch, and for 30 seconds after a failed fetch, the first one included, a validation that needs the JWKS fails without fetching. Migration: publish a new signing key in the JWKS at least 30 seconds before issuing tokens signed with it, and create a new tool to stop accepting a removed key before the cached copy expires.
- **`LangchainPermissionsCheckTool` requires a Permit client** and raises `ValueError` without one. Migration: pass `permit=Permit(...)`.
- **A failed permission check returns a result instead of raising**: `{"allowed": False, "error": "<exception class name>"}`, with the exception logged at `ERROR` on the `langchain_permit.tools` logger. A denial is exactly `{"allowed": False}`, and `allowed` is `True` only when `check` returns exactly `True`. Migration: check the result for an `error` key instead of catching exceptions from the tool.

## Environment Variables

```bash
PERMIT_API_KEY=your_api_key
PERMIT_PDP_URL=http://localhost:7766   # or your real PDP
JWKS_URL=http://localhost:3458/.well-known/jwks.json  # For JWT validation
OPENAI_API_KEY=sk-...                 # If using OpenAI embeddings or chat models
```

The demo scripts in this repository's `langchain_permit/examples/demo_scripts/` folder read these variables; the JWT demo also reads `TEST_JWT_TOKEN`, and the SelfQuery demo reads `OPENAI_CHAT_MODEL` (default `gpt-6-luna`).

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
    token="eyJhbGciOiJSUzI1NiIsImtpZCI6InRhb2ZpcS1pZCJ9.eyJzdWIiOiIxMjMifQ.SignatureHere",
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
    validated_claims = tool.validate(
        "eyJhbGciOiJSUzI1NiIsImtpZCI6InRhb2ZpcS1pZCJ9.eyJzdWIiOiIxMjMifQ.SignatureHere"
    )
    print("Validated claims:", validated_claims)
except ValueError as e:
    print("Validation error:", e)

# Extract claims dynamically
try:
    claims = tool.get_claims(
        "eyJhbGciOiJSUzI1NiIsImtpZCI6InRhb2ZpcS1pZCJ9.eyJzdWIiOiIxMjMifQ.SignatureHere"
    )
    print("Extracted claims:", claims)
except ValueError as e:
    print("Claims extraction error:", e)
```

### Notes

- **JWKS Requirement**: You must provide either a `jwks_url` or `jwks_json` when initializing the tool. The JWKS must contain a key matching the token's `kid` for `validate` to work.
- **JWKS URL**: `jwks_url` must use `https`. Plain `http` is accepted only for `localhost` or a loopback address (`127.0.0.0/8` or `::1`). The rule is checked on the URL as `requests` will send it. Any other URL raises `ValueError` when the tool is created, with the message `jwks_url must be a valid https URL; plain http is allowed only for localhost and loopback addresses`. The same rule applies to every redirect target, which the tool checks before requesting it: a redirect to any other URL fails with `ValueError: jwks_url redirected to a URL that is neither https nor plain http to localhost or a loopback address`, and nothing is sent to that URL. The tool follows at most 5 redirects; one more fails with `ValueError: jwks_url redirected more than 5 times`. A plain-http request must not go through a proxy either. When `HTTP_PROXY` or `ALL_PROXY` (in either case) or the system proxy settings give `requests` a proxy for a plain-http `jwks_url`, and `NO_PROXY` does not name its host, the tool fetches nothing and fails with `ValueError: jwks_url is plain http, and requests would send it through a proxy from HTTP_PROXY, ALL_PROXY (in either case) or the system proxy settings, which could replace the keys: add <host> to NO_PROXY`. A plain-http redirect target that `requests` would send through a proxy is not requested, and the fetch fails with `ValueError: jwks_url redirected to plain http on <host>, and requests would send that request through a proxy from HTTP_PROXY, ALL_PROXY (in either case) or the system proxy settings, which could replace the keys: add <host> to NO_PROXY`.
- **JWKS Cache**: The tool fetches the JWKS with a 10-second timeout and caches it for 5 minutes. It starts at most one fetch every 30 seconds, whether the fetch succeeds or fails, and concurrent validations wait for a fetch in progress instead of starting another. A token whose `kid` is not in the cached copy makes the tool fetch the JWKS again once 30 seconds have passed since the last fetch; until then, such a token fails validation without a fetch. For 30 seconds after a failed fetch, the first one included, a validation that needs the JWKS fails with `ValueError: JWKS fetch failed <N> s ago (<reason>); next attempt allowed in <M> s`, while tokens signed with a cached key keep validating. A key removed from the JWKS keeps validating tokens until the cached copy expires. Create a new tool to drop the cached copy at once.
- **Checked Claims**: `validate` accepts only RS256-signed tokens that carry an `exp` claim. Pass `audience=` and `issuer=` when creating the tool to also require a matching `aud` and `iss`. A token with an `aud` claim fails validation unless `audience=` is set.
- **Token Flexibility**: The `token` parameter is optional during initialization. If not provided, you must pass a token to `validate` or `get_claims`. When the tool is called through LangChain (`invoke`, `ainvoke` or an agent), `jwt_token` may be omitted, `null` or empty to validate the token given at initialization. A non-empty `jwt_token` is validated instead of that token, so in an agent the model chooses which token the tool checks. The signature is still verified, so the model can present another token that passes validation but cannot forge one.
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

When a model calls the tool, the model picks the user and its attributes, the action, the resource and the context. Treat the result as advice to the model, and enforce permissions in the code that performs the action.

The tool returns `{"allowed": True}` only when Permit's `check` returns `True`, and exactly `{"allowed": False}` when Permit denies the action. When the call to Permit fails, for example because the PDP is unreachable, it returns `{"allowed": False, "error": "<exception class name>"}`, such as `{"allowed": False, "error": "PermitConnectionError"}`, and logs the exception with its traceback at `ERROR` level on the `langchain_permit.tools` logger. Check for the `error` key to tell a failed check from a denial. A malformed `user` or `resource` raises `ValueError` without calling Permit.

The tool accepts the async `permit.Permit` client and the blocking `permit.sync.Permit` client. It awaits the async client's `check` on the event loop, and calls any other client's `check` in a worker thread from the loop's default executor, so a blocking client does not hold up the event loop. Each check with the blocking client holds its worker thread until the PDP answers, and with `pdp_timeout` unset, a PDP that does not answer holds it for up to aiohttp's default of 5 minutes. Set `pdp_timeout`, in whole seconds, when creating the client, for example `permit.sync.Permit(token=..., pdp=..., pdp_timeout=5)`; a check that times out returns `{"allowed": False, "error": "TimeoutError"}`.

Check out `langchain_permit/examples/demo_scripts/demo_permissions_check.py` for a runnable demonstration.

### PermitSelfQueryRetriever

A custom retriever that limits the vector search to the documents a user may access. For each query it:

1. Asks Permit which `resource_type` instances the user may perform `action` on.
2. Uses a chat model to parse the question into a structured filter (Self Query).
3. Adds the permitted IDs to that filter, so the vector store applies both in the same search.
4. Checks that every document the search returns carries a permitted `id_field` value. If one does not, the query raises `RuntimeError` instead of returning documents.

If the user may not access any instance, it returns no documents and runs no search.

What it needs:

- **A vector store with a self-query translator.** LangChain ships translators for stores such as Chroma, PGVector and Pinecone. It has none for `InMemoryVectorStore` or FAISS: building the retriever on them fails with `Self query retriever with Vector Store type ... not supported` unless you pass a `structured_query_translator`. The example below and the demo use `InMemoryVectorStore` with a small translator of their own (`InMemoryTranslator`, in `langchain_permit/examples/demo_scripts/in_memory_translator.py`). The retriever also refuses some stores' translators; see "Construction errors" below. With `langchain_postgres`'s `PGVector`, create the store in async mode; see "Query errors" below.
- **A chat model** for `llm`. The example below uses OpenAI and needs `OPENAI_API_KEY`.
- **The resource key in each document's metadata.** `id_field` (default `document_id`) names the metadata field whose value must equal the document's resource instance key in Permit; store it as a string. Every document needs it: a returned document without it makes the query raise `RuntimeError`.
- **Permissions granted on resource instances.** See "Which permissions count" below.
- Python 3.11 to 3.13, and `lark`, which `langchain-permit` installs.

```bash
pip install langchain-permit langchain-openai
```

```python
import asyncio
import os

from langchain_core.documents import Document
from langchain_core.structured_query import Comparator, Operator, Visitor
from langchain_core.vectorstores import InMemoryVectorStore
from langchain_openai import ChatOpenAI, OpenAIEmbeddings
from langchain_permit.retrievers import PermitSelfQueryRetriever


class InMemoryTranslator(Visitor):
    """Turns the structured filter into the function InMemoryVectorStore filters with."""

    allowed_comparators = (Comparator.EQ, Comparator.IN)
    allowed_operators = (Operator.AND, Operator.OR)

    def visit_comparison(self, comparison):
        self._validate_func(comparison.comparator)
        field, value = comparison.attribute, comparison.value
        if comparison.comparator == Comparator.IN:
            return lambda doc: doc.metadata.get(field) in value
        return lambda doc: doc.metadata.get(field) == value

    def visit_operation(self, operation):
        self._validate_func(operation.operator)
        parts = [argument.accept(self) for argument in operation.arguments]
        combine = all if operation.operator == Operator.AND else any
        return lambda doc: combine(part(doc) for part in parts)

    def visit_structured_query(self, structured_query):
        if structured_query.filter is None:
            return structured_query.query, {}
        return structured_query.query, {"filter": structured_query.filter.accept(self)}


async def main() -> None:
    # Each document stores its Permit resource instance key under `document_id`.
    docs = [
        Document(
            page_content="Alpha document about cats", metadata={"document_id": "doc1"}
        ),
        Document(
            page_content="Beta file with info on dogs", metadata={"document_id": "doc2"}
        ),
    ]
    vectorstore = InMemoryVectorStore.from_documents(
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
        structured_query_translator=InMemoryTranslator(),
    )

    for doc in await retriever.ainvoke("Which docs talk about cats?"):
        print(doc.metadata["document_id"], doc.page_content)


asyncio.run(main())
```

The retriever is async-only. Call `await retriever.ainvoke(query)`, `await retriever.abatch([...])`, or use it in an async chain such as `await (retriever | format_docs).ainvoke(query)`. The synchronous `invoke`, `batch` and `stream` raise `NotImplementedError`. Permit is queried on every call, so a change to the user's permissions applies to the next query.

`enable_limit` decides whether the default query constructor's prompt offers the chat model a limit on the number of documents. It is `False` by default. A limit the model writes becomes the search's `k`, whatever the setting.

If you already have a `Permit` client, build the retriever with the `from_permit_client` coroutine instead. Only `permit_client` may be passed positionally; pass the other arguments by keyword. It does not call Permit itself, and it always uses the default `id_field`:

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

#### Which permissions count

For each query, the retriever calls Permit's `get_user_permissions` for `user` and `resource_type`. It keeps an instance when the response has an entry `<resource_type>:<instance key>` whose `permissions` include `<resource_type>:<action>`. So:

- The action must be granted on resource instances. A role granted only at the tenant level appears as a tenant entry, such as `__tenant:default`, and gives no documents.
- Only roles on resource instances count. Permissions that come from ABAC rules are not included, so a document that only an ABAC rule permits is not returned.
- An empty response means no access. A `null` response, which a Permit PDP does not send, never leads to a search: depending on its form and the `permit` version, the query returns no documents or raises an error.
- An entry whose instance key is empty or contains `:` grants nothing.

The permission filter and the check after the search compare only `id_field`, never a document's resource type. Every `id_field` value in the collection must therefore be an instance key of `resource_type`. If the user may `view` `my_resource:q3` and the collection also holds a document of another resource type whose `id_field` is `q3`, that document is returned too. Split a collection that mixes resource types whose keys can overlap, or use keys that are unique across those types.

The default query constructor offers the chat model a `resource_type` attribute. A filter on it can only narrow the search, and matches nothing if your documents have no `resource_type` metadata. The retriever itself does not filter on `resource_type`.

#### Construction errors

Building the retriever raises `ValueError` (a pydantic `ValidationError`) in these cases.

The store's self-query translator is one the retriever refuses. The chat model writes the values and field names of its filter, so the translator must pass them to the store as data, inside the filter on the permitted IDs. The retriever refuses LangChain's translators for these stores, whether the translator is picked from the vector store or passed as `structured_query_translator`:

| Store | Why the translator is refused |
| --- | --- |
| MyScale, DashVector | It joins AND and OR conditions without parentheses and puts values and field names into a filter string without escaping. |
| DeepLake, Milvus, Supabase, Tencent VectorDB, Vectara | It puts values and field names into a filter string without escaping. |
| Redis | It puts text values into a Redis query string without escaping. |
| Timescale Vector | It lets the `timescale_vector` client put field names into SQL without escaping. |
| SAP HANA | It lets HanaDB put field names into SQL without escaping. |
| Databricks Vector Search | It merges AND conditions into one dict keyed by field name, so the chat model's condition on the ID field replaces the permission filter. |
| Weaviate | It lets `weaviate-client` v3 put values into a GraphQL string without escaping backslashes. |

For these stores, pass a `structured_query_translator` of your own that builds the filter as nested dicts or objects. A subclass of a refused translator is refused too.

`search_kwargs` sets a key that the translator writes on every query to restrict the search to the permitted documents, such as `filter` with Chroma. The permission filter would replace that value, so express the restriction in a custom `query_constructor` or through an option of the vector store instead.

`search_kwargs` sets a key that makes the store ignore or replace the permission filter. The retriever checks these keys when the vector store is LangChain's `OpenSearchVectorSearch` or `ElasticsearchStore` from `langchain_community`, whatever the translator, or when the translator is LangChain's OpenSearch or Elasticsearch translator, or a subclass of either:

| Store | Keys | Why the key is refused |
| --- | --- | --- |
| OpenSearch | `boolean_filter`, `efficient_filter`, `lucene_filter` | With one of these set, `OpenSearchVectorSearch` ignores its `filter` argument, which holds the permission filter. |
| OpenSearch | `subquery_clause` | With the value `filter`, `OpenSearchVectorSearch` replaces the permission filter with the k-NN query. |
| Elasticsearch | `custom_query` | The function replaces the query body that holds the permission filter. |

Keys that only narrow the search or tune its ranking, such as `k`, `fetch_k`, `lambda_mult`, `score_threshold` or Pinecone's `namespace`, are accepted. To narrow the search with a condition of your own, add it to the structured filter with a custom `query_constructor`.

#### Query errors

- If the store returns a document whose `id_field` metadata is missing or is not one of the user's permitted keys, the query raises `RuntimeError` and returns no documents. The message names only the store type and `id_field`, and is the same whatever the store returned.
- With the default query constructor, if the chat model's filter uses an attribute other than `id_field` and `resource_type`, or a comparator or operator that the store's translator does not support, the query raises LangChain's `OutputParserException` and runs no search.
- If the retriever has no Permit client (no `api_key`, and not built with `from_permit_client`), the query raises `RuntimeError`.
- An error from Permit's `get_user_permissions` is raised by the query.
- With `langchain_community`'s `Neo4jVector`, a query raises a Neo4j error for a missing parameter when the chat model writes a filter and either the user has 10 or more permitted IDs or the filter joins 10 or more conditions with one `and` or `or`. The store renames the query's parameters incorrectly when it combines that many conditions.
- With `langchain_community`'s `PGVector`, LangChain's translator writes operators without the `$` prefix the store expects. A query where the chat model writes a filter matches no documents (with psycopg 3 and `use_jsonb=True` it raises `ProgrammingError` instead), and with `use_jsonb=True` a query without a filter raises `ValueError` (`Invalid operator: in`). Use `langchain_postgres`'s `PGVector`, whose translator writes `$` operators. Create it in async mode, because this retriever searches only through the store's async methods: pass an `AsyncEngine` as `connection` (made with `create_async_engine("postgresql+psycopg://...")`), or pass `async_mode=True` with a `postgresql+psycopg://` connection string. An `asyncpg` URL (`postgresql+asyncpg://`) fails on first use with the default `create_extension=True`; it works with `create_extension=False` once the `vector` extension exists. With a sync engine, the default, every search fails with `AssertionError`.

## Requirements

1. Python 3.11 to 3.13
2. [Permit.io](https://app.permit.io/) Account
3. [LangChain](https://python.langchain.com/docs/introduction/) 1.x (`langchain-core`, `langchain-classic` and `langchain-community` are installed with the package)

## Security

To report a vulnerability, see [SECURITY.md](SECURITY.md).

## License

This project is MIT Licensed. See [Permit.io Docs](https://docs.permit.io/) for terms related to the Permit PDP and hosted services.
