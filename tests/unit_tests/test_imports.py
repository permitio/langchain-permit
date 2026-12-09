import langchain_permit

EXPECTED_ALL = [
    "LangchainJWTValidationTool",
    "LangchainPermissionsCheckTool",
    "PermitSelfQueryRetriever",
    "__version__",
]


def test_all_lists_exactly_the_public_names():
    assert sorted(langchain_permit.__all__) == EXPECTED_ALL
    assert all(hasattr(langchain_permit, name) for name in EXPECTED_ALL)
