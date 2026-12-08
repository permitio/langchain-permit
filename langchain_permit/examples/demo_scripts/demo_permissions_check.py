"""Ask Permit, with LangchainPermissionsCheckTool, whether a user may read a document.

Environment variables:
    PERMIT_API_KEY  Permit API key (required)
    PERMIT_PDP_URL  URL of your PDP (optional; when unset, the Permit SDK's default,
                    http://localhost:7766, is used)

The tool returns {"allowed": False} when Permit denies the action. When the check
fails, for example because the PDP is unreachable, it returns {"allowed": False,
"error": "<exception class name>"} and logs the exception at ERROR level.
"""

# The demo prints its results.
# ruff: noqa: T201

import asyncio
import logging
import os

from permit import Permit

from langchain_permit.tools import LangchainPermissionsCheckTool

PERMIT_API_KEY = os.getenv("PERMIT_API_KEY", "")
PERMIT_PDP_URL = os.getenv("PERMIT_PDP_URL")
DEFAULT_ACTION = "read"
RESOURCE_TYPE = "Document"


def build_permit_client() -> Permit:
    """Builds the Permit client, leaving the PDP URL to the SDK when it is unset."""
    if PERMIT_PDP_URL:
        return Permit(token=PERMIT_API_KEY, pdp=PERMIT_PDP_URL)
    return Permit(token=PERMIT_API_KEY)


async def main():
    # 1. Create a Permit client
    permit_client = build_permit_client()

    # 2. Initialize the permission-check tool
    permissions_checker = LangchainPermissionsCheckTool(
        name="permission_check",
        description="Checks if a user can read a document",
        permit=permit_client,
    )

    # 3. Mock a user object and resource
    user = {
        "key": "user-123",
        "firstName": "Harry",
        "attributes": {"role": "basic_user"},
    }
    resource = {"type": RESOURCE_TYPE, "key": "doc123", "tenant": "techcorp"}

    # 4. Run the check through the tool's public async interface
    result = await permissions_checker.ainvoke(
        {"user": user, "action": DEFAULT_ACTION, "resource": resource}
    )
    target = f"{RESOURCE_TYPE} {resource['key']}"
    if result["allowed"]:
        print(f"✅ Allowed: {user['key']} may {DEFAULT_ACTION} {target}")
    elif "error" in result:
        print(
            f"❌ Not allowed: the check failed ({result['error']}); "
            "see the logged exception."
        )
    else:
        print(f"❌ Denied: Permit does not let {user['key']} {DEFAULT_ACTION} {target}")


if __name__ == "__main__":
    logging.basicConfig(level=logging.WARNING)
    asyncio.run(main())
