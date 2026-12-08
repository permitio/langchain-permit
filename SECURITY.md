# Security policy

## Reporting a vulnerability

Report a vulnerability in `langchain-permit` privately, by email to `security@permit.io`. Do not
open a public issue or pull request that describes it.

Include what you can of:

- the `langchain-permit` version, or the commit;
- the component: `PermitSelfQueryRetriever`, `PermitEnsembleRetriever`, the tools in
  `langchain_permit/tools.py`, or a workflow under `.github/`;
- for a retriever, the vector store and the `langchain` and `langchain-core` versions;
- the steps to reproduce, and what an attacker gains, such as reading documents another user or
  tenant is not permitted to see.

Leave real Permit API keys, tokens and customer data out of the report.

## Scope

In scope: the code in this repository and the `langchain-permit` package built from it. That is
the retrievers and tools under `langchain_permit/`, and the CI workflows under `.github/`.

Out of scope: a vulnerability in a third-party dependency itself, such as LangChain or a vector
store, which goes to its maintainers. How this package uses a dependency in a way that exposes
data it should withhold is in scope.

## Supported versions

Only the latest release on PyPI is supported; fixes land on `master` and ship in the next release.
