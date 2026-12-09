import inspect

import langchain_permit

EXPECTED_ALL = [
    "LangchainJWTValidationTool",
    "LangchainPermissionsCheckTool",
    "PermitSelfQueryRetriever",
    "__version__",
]


def test_all_lists_the_expected_names_and_each_resolves():
    assert sorted(langchain_permit.__all__) == EXPECTED_ALL
    assert [name for name in EXPECTED_ALL if not hasattr(langchain_permit, name)] == []


def test_public_non_module_attributes_match_the_public_names_in_all():
    attributes = {
        name
        for name, value in vars(langchain_permit).items()
        if not name.startswith("_") and not inspect.ismodule(value)
    }
    listed = {name for name in langchain_permit.__all__ if not name.startswith("_")}

    assert attributes == listed
