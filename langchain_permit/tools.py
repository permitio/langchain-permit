"""LangchainPermit tools."""

import asyncio
import functools
import inspect
import logging
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Coroutine, Dict, Optional, Type, TypeVar, Union

from langchain_core.callbacks import (
    AsyncCallbackManagerForToolRun,
    CallbackManagerForToolRun,
)
from langchain_core.tools import BaseTool
from permit import Permit
from permit.sync import Permit as BlockingPermit
from pydantic import BaseModel, ConfigDict, Field, SkipValidation

from langchain_permit.validator import JWTValidator

T = TypeVar("T")

logger = logging.getLogger(__name__)


class LangchainJWTValidationToolInput(BaseModel):
    jwt_token: Optional[str] = Field(
        default=None,
        description=(
            "JWT to validate. Omit it to validate the token the tool was created with."
        ),
    )

    model_config = ConfigDict(
        arbitrary_types_allowed=True, from_attributes=True, populate_by_name=True
    )


class LangchainJWTValidationTool(BaseTool):
    """Tool that validates a JWT against a JWKS and returns its claims.

    The async interface runs validation in a worker thread, since fetching the
    JWKS is blocking network I/O.

    Args:
        jwks_url: URL to fetch the JWKS from, over https. Plain http is allowed only
            when the host is ``localhost`` or an IP address in 127.0.0.0/8 or ::1,
            and only without a proxy: if HTTP_PROXY, ALL_PROXY (in either case) or
            the system proxy settings give requests a proxy for the URL, NO_PROXY
            must name the host. The same rules apply to every redirect target,
            which is checked before it is requested.
        jwks_json: The JWKS as a dict with a ``keys`` list.
        token: A token to validate when the tool is called without one, so the
            model never has to handle it.
        audience: When set, the token's ``aud`` claim must contain this value.
        issuer: When set, the token's ``iss`` claim must equal this value.
        **kwargs: Passed to ``BaseTool``.

    Raises:
        ValueError: If neither ``jwks_url`` nor ``jwks_json`` is given, or if
            ``jwks_url`` is neither https nor plain http to a loopback host. The
            proxy rule is checked when the JWKS is fetched.
    """

    name: str = "jwt_validation"
    description: str = (
        "Validate a JWT token using either a JWKs endpoint or direct JWKs"
    )
    # Narrower than BaseTool's Optional[ArgsSchema] on purpose: pydantic then keeps
    # rejecting an args_schema override of None or a JSON-schema dict.
    args_schema: Type[BaseModel] = (  # ty: ignore[incompatible-mutable-override]
        LangchainJWTValidationToolInput
    )
    validator: JWTValidator = Field(exclude=True)

    def __init__(
        self,
        jwks_url: Optional[str] = None,
        jwks_json: Optional[Dict] = None,
        token: Optional[str] = None,
        *,
        audience: Optional[str] = None,
        issuer: Optional[str] = None,
        **kwargs,
    ):
        if not (jwks_url or jwks_json):
            raise ValueError(
                "Either JWKs URL or JSON must be provided for signature validation."
            )
        validator = JWTValidator(
            jwks_url, jwks_json, token, audience=audience, issuer=issuer
        )
        super().__init__(validator=validator, **kwargs)

    def _run(
        self,
        jwt_token: Optional[str] = None,
        *,
        run_manager: Optional[CallbackManagerForToolRun] = None,
    ) -> Dict[str, Any]:
        return self.validator.validate(jwt_token)

    # The name shadows pydantic's deprecated BaseModel.validate classmethod; it is
    # this tool's public API, documented in the README.
    def validate(  # ty: ignore[incompatible-method-override]
        self, token: Optional[str] = None
    ) -> Dict[str, Any]:
        """Verify a token's signature and claims, and return its claims.

        Args:
            token: The token to validate. Defaults to the token given at construction.

        Returns:
            The token's claims.

        Raises:
            ValueError: If the token is missing or invalid, or the JWKS cannot be read.
        """
        return self.validator.validate(token)

    def get_claims(self, token: Optional[str] = None) -> Dict[str, Any]:
        """Decode a token's claims WITHOUT verifying its signature or any claim.

        Never base an access decision on the result; use ``validate`` for that.

        Args:
            token: The token to decode. Defaults to the token given at construction.

        Returns:
            The token's claims, unverified.

        Raises:
            ValueError: If no token is given or it is not a well-formed JWT.
        """
        return self.validator.get_claims(token)


class UserInput(BaseModel):
    """
    Represents a user object for permit.check() validation.
    Maps to IUser interface from Permit.io
    """

    key: str = Field(..., description="Customer-side ID of the user")
    firstName: Optional[str] = Field(None, description="First name of the user")
    lastName: Optional[str] = Field(None, description="Last name of the user")
    email: Optional[str] = Field(None, description="Email address of the user")
    attributes: Optional[Dict[str, Any]] = Field(
        default=None, description="Custom attributes for ABAC"
    )


class ResourceInput(BaseModel):
    """
    Represents a resource object for permit.check() validation.
    Maps to IResource interface from Permit.io
    """

    type: str = Field(..., description="Resource type/namespace")
    key: Optional[str] = Field(None, description="Customer-side ID of the resource")
    tenant: Optional[str] = Field(
        None, description="Tenant under which resource is defined"
    )
    attributes: Optional[Dict[str, Any]] = Field(
        default=None, description="Custom attributes for ABAC"
    )


_PERMISSION_CHECK_DESCRIPTION = (
    "Check with Permit.io whether a user may perform an action on a resource. "
    'Returns {"allowed": true} or {"allowed": false}. A result that also has an '
    '"error" field means the check could not be completed: the action is not '
    "allowed, but the user was not denied by policy."
)


class LangchainPermissionsCheckTool(BaseTool):
    """Tool that asks Permit.io whether a user may perform an action on a resource.

    The tool returns ``{"allowed": True}`` only when the Permit client returns
    exactly True, and ``{"allowed": False}`` for any other decision. If the check
    raises (the PDP is unreachable or rejects the request), the tool logs the
    exception at ERROR level and returns ``{"allowed": False, "error": <exception
    class name>}``: still a refusal, but one a caller can tell apart from a policy
    denial. A malformed user or resource raises ValueError without calling Permit.

    The model chooses the user, resource, and context it asks about, so treat the
    result as information for the model, not as an enforcement point.

    Args:
        name: The tool name shown to the model.
        description: The tool description shown to the model.
        permit: The Permit client, async (``permit.Permit``) or blocking
            (``permit.sync.Permit``).
        **kwargs: Passed to ``BaseTool``.

    Raises:
        ValueError: If no Permit client is given.
    """

    # Not validated as a Permit instance, so any object with Permit's check() works.
    permit: SkipValidation[Permit]

    def __init__(
        self,
        name: str = "permission_check",
        description: str = _PERMISSION_CHECK_DESCRIPTION,
        permit: Optional[Permit] = None,
        **kwargs,
    ):
        if permit is None:
            raise ValueError("permit is required: pass a permit.Permit client")
        super().__init__(name=name, description=description, permit=permit, **kwargs)

    def _validate_inputs(
        self, user: Union[str, Dict[str, Any]], resource: Union[str, Dict[str, Any]]
    ) -> tuple[Dict[str, Any], Dict[str, Any]]:
        """
        Validate user and resource inputs before sending to permit.check()

        Args:
            user: User identifier or object
            resource: Resource identifier or object

        Returns:
            Tuple of validated (user_dict, resource_dict)

        Raises:
            ValueError: If validation fails
        """
        if isinstance(user, str):
            validated_user = UserInput(key=user).model_dump(exclude_none=True)
        else:
            try:
                validated_user = UserInput(**user).model_dump(exclude_none=True)
            except Exception as e:
                raise ValueError(f"Invalid user object structure: {str(e)}")

        if isinstance(resource, str):
            validated_resource = ResourceInput(type=resource).model_dump(
                exclude_none=True
            )
        else:
            try:
                validated_resource = ResourceInput(**resource).model_dump(
                    exclude_none=True
                )
            except Exception as e:
                raise ValueError(f"Invalid resource object structure: {str(e)}")

        return validated_user, validated_resource

    def _run(
        self,
        user: Union[str, Dict[str, Any]],
        action: str,
        resource: Union[str, Dict[str, Any]],
        context: Optional[Dict[str, Any]] = None,
        *,
        run_manager: Optional[CallbackManagerForToolRun] = None,
    ) -> Dict[str, Union[bool, str]]:
        """Run the permission check from synchronous code."""
        return _run_coroutine(self._arun(user, action, resource, context))

    async def _arun(
        self,
        user: Union[str, Dict[str, Any]],
        action: str,
        resource: Union[str, Dict[str, Any]],
        context: Optional[Dict[str, Any]] = None,
        *,
        run_manager: Optional[AsyncCallbackManagerForToolRun] = None,
    ) -> Dict[str, Union[bool, str]]:
        """Run the permission check with the async or the blocking Permit client.

        The async ``permit.Permit`` client's check() is awaited on the event loop.
        Any other client's check(), the blocking ``permit.sync.Permit`` one included,
        is called in a worker thread from the loop's default executor, so its PDP
        call never holds up the loop; a coroutine it returns is awaited on the loop.
        """
        validated_user, validated_resource = self._validate_inputs(user, resource)
        try:
            check = functools.partial(
                self.permit.check,
                user=validated_user,
                action=action,
                resource=validated_resource,
                context=context,
            )
            if _is_async_permit_client(self.permit):
                decision = check()
            else:
                decision = await asyncio.to_thread(check)
            if inspect.isawaitable(decision):
                decision = await decision
        except Exception as error:
            logger.exception("Permit check failed; denying the permission")
            return {"allowed": False, "error": type(error).__name__}
        return {"allowed": decision is True}


def _is_async_permit_client(client: object) -> bool:
    """Whether client is the async ``permit.Permit``, whose check() never blocks.

    ``permit.sync.Permit`` subclasses ``permit.Permit``, but its check() blocks. A
    mock made with ``create_autospec`` passes isinstance for the class it copies.
    """
    return isinstance(client, Permit) and not isinstance(client, BlockingPermit)


def _run_coroutine(coroutine: Coroutine[Any, Any, T]) -> T:
    """Run a coroutine to completion from synchronous code.

    asyncio.run() refuses to start in a thread that already runs an event loop, as
    in Jupyter or an async web framework; the coroutine then runs on a loop of its
    own in a worker thread.
    """
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        pass
    else:
        with ThreadPoolExecutor(max_workers=1) as executor:
            return executor.submit(lambda: asyncio.run(coroutine)).result()
    return asyncio.run(coroutine)
