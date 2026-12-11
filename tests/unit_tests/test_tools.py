"""Behavior tests for the LangChain tools."""

import asyncio
import json
import logging
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Dict
from unittest.mock import MagicMock, create_autospec

import jwt
import pytest
import requests
from cryptography.hazmat.primitives.asymmetric import rsa
from jwt.algorithms import RSAAlgorithm
from permit import Permit
from permit.exceptions import PermitConnectionError
from permit.sync import Permit as BlockingPermit

from langchain_permit.tools import (
    LangchainJWTValidationTool,
    LangchainPermissionsCheckTool,
)

KID = "key-1"
SIGNING_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
JWK = json.loads(RSAAlgorithm.to_jwk(SIGNING_KEY.public_key()))
JWKS = {"keys": [{**JWK, "kid": KID}]}


def _token(**claims: Any) -> str:
    payload: Dict[str, Any] = {"sub": "user-1", "exp": int(time.time()) + 300}
    payload.update(claims)
    return jwt.encode(payload, SIGNING_KEY, algorithm="RS256", headers={"kid": KID})


def _tool_input(**args: Any) -> Dict[str, Any]:
    return args


def _jwks_response(url: str) -> requests.Response:
    response = requests.Response()
    response.status_code = 200
    response.url = url
    response._content = json.dumps(JWKS).encode()
    return response


def test_jwt_tool_refuses_a_plain_http_jwks_url() -> None:
    with pytest.raises(ValueError, match="https"):
        LangchainJWTValidationTool(jwks_url="http://idp.example/.well-known/jwks.json")


def test_jwt_tool_rejects_a_token_from_another_issuer() -> None:
    tool = LangchainJWTValidationTool(jwks_json=JWKS, issuer="https://idp.example/")

    with pytest.raises(ValueError, match="JWT validation failed"):
        tool.invoke(_tool_input(jwt_token=_token(iss="https://other-idp.example/")))


def test_jwt_tool_returns_claims_for_a_token_matching_audience_and_issuer() -> None:
    tool = LangchainJWTValidationTool(
        jwks_json=JWKS, audience="my-api", issuer="https://idp.example/"
    )
    token = _token(aud="my-api", iss="https://idp.example/")

    claims = tool.invoke(_tool_input(jwt_token=token))

    assert claims["sub"] == "user-1"
    assert claims["aud"] == "my-api"


def test_jwt_tool_called_without_a_token_validates_its_own_token() -> None:
    tool = LangchainJWTValidationTool(jwks_json=JWKS, token=_token(sub="session-user"))

    claims = tool.invoke(_tool_input())

    assert claims["sub"] == "session-user"


def test_jwt_tool_called_without_any_token_raises() -> None:
    tool = LangchainJWTValidationTool(jwks_json=JWKS)

    with pytest.raises(ValueError, match="No token"):
        tool.invoke(_tool_input())


@pytest.mark.asyncio
async def test_jwt_tool_ainvoke_fetches_keys_off_the_event_loop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fetch_threads = []

    def fake_get(url: str, **kwargs: Any) -> requests.Response:
        fetch_threads.append(threading.get_ident())
        return _jwks_response(url)

    monkeypatch.setattr("langchain_permit.validator.requests.get", fake_get)
    tool = LangchainJWTValidationTool(jwks_url="https://idp.example/jwks.json")

    claims = await tool.ainvoke(_tool_input(jwt_token=_token()))

    assert claims["sub"] == "user-1"
    assert fetch_threads and threading.get_ident() not in fetch_threads


def test_jwt_tool_repr_does_not_show_its_token() -> None:
    token = _token()
    tool = LangchainJWTValidationTool(jwks_json=JWKS, token=token)

    assert token not in repr(tool)
    assert token.split(".")[2] not in repr(tool)


def _permit_client(allowed: Any = True) -> MagicMock:
    client = create_autospec(Permit, instance=True)
    client.check.return_value = allowed
    return client


def _check_input(**overrides: Any) -> Dict[str, Any]:
    tool_input: Dict[str, Any] = {
        "user": "user-1",
        "action": "read",
        "resource": "document",
    }
    tool_input.update(overrides)
    return tool_input


@pytest.mark.parametrize("allowed", [True, False])
def test_permission_check_invoke_returns_the_pdp_decision(allowed: bool) -> None:
    tool = LangchainPermissionsCheckTool(permit=_permit_client(allowed))

    assert tool.invoke(_check_input()) == {"allowed": allowed}


@pytest.mark.parametrize("allowed", [True, False])
@pytest.mark.asyncio
async def test_permission_check_ainvoke_returns_the_pdp_decision(allowed: bool) -> None:
    tool = LangchainPermissionsCheckTool(permit=_permit_client(allowed))

    assert await tool.ainvoke(_check_input()) == {"allowed": allowed}


@pytest.mark.asyncio
async def test_permission_check_invoke_works_inside_a_running_event_loop() -> None:
    tool = LangchainPermissionsCheckTool(permit=_permit_client(True))

    assert tool.invoke(_check_input()) == {"allowed": True}


@pytest.mark.parametrize("allowed", [True, False])
def test_permission_check_works_with_the_blocking_permit_client(allowed: bool) -> None:
    client = create_autospec(BlockingPermit, instance=True)
    client.check.return_value = allowed
    tool = LangchainPermissionsCheckTool(permit=client)

    assert tool.invoke(_check_input()) == {"allowed": allowed}


@pytest.mark.asyncio
async def test_permission_check_ainvoke_awaits_an_async_client_on_the_loop() -> None:
    loop = asyncio.get_running_loop()
    executor = ThreadPoolExecutor(max_workers=1)
    loop.set_default_executor(executor)
    release_worker = threading.Event()
    busy_worker = loop.run_in_executor(None, release_worker.wait)
    tool = LangchainPermissionsCheckTool(permit=_permit_client(True))

    try:
        result = await asyncio.wait_for(tool.ainvoke(_check_input()), timeout=2)
    finally:
        release_worker.set()
        await busy_worker
        executor.shutdown()

    assert result == {"allowed": True}


@pytest.mark.parametrize(
    "client",
    [create_autospec(BlockingPermit, instance=True), MagicMock()],
    ids=["permit.sync.Permit", "duck-typed"],
)
@pytest.mark.asyncio
async def test_permission_check_ainvoke_runs_a_blocking_client_off_the_loop(
    client: MagicMock,
) -> None:
    check_started = threading.Event()
    loop_ran_during_check = threading.Event()

    def blocking_check(**query: Any) -> bool:
        check_started.set()
        return loop_ran_during_check.wait(timeout=2)

    async def run_while_the_check_blocks() -> None:
        while not check_started.is_set():
            await asyncio.sleep(0.001)
        loop_ran_during_check.set()

    client.check.side_effect = blocking_check
    tool = LangchainPermissionsCheckTool(permit=client)

    other_task = asyncio.create_task(run_while_the_check_blocks())
    result = await tool.ainvoke(_check_input())
    await other_task

    assert result == {"allowed": True}


def test_permission_check_sends_the_validated_query_to_permit() -> None:
    client = _permit_client(True)
    tool = LangchainPermissionsCheckTool(permit=client)

    tool.invoke(
        _check_input(
            user={
                "key": "user-1",
                "firstName": "Ann",
                "email": "ann@example.com",
                "attributes": {"department": "finance"},
            },
            resource={"type": "document", "key": "doc-1", "tenant": "acme"},
            context={"ip": "10.0.0.1"},
        )
    )

    client.check.assert_called_once_with(
        user={
            "key": "user-1",
            "firstName": "Ann",
            "email": "ann@example.com",
            "attributes": {"department": "finance"},
        },
        action="read",
        resource={"type": "document", "key": "doc-1", "tenant": "acme"},
        context={"ip": "10.0.0.1"},
    )


def test_permission_check_drops_user_and_resource_fields_it_does_not_define() -> None:
    client = _permit_client(True)
    tool = LangchainPermissionsCheckTool(permit=client)

    tool.invoke(
        _check_input(
            user={"key": "user-1", "roles": [{"role": "admin", "tenant": "acme"}]},
            resource={"type": "document", "id": "doc-1", "context": {"x": 1}},
        )
    )

    sent = client.check.call_args.kwargs
    assert sent["user"] == {"key": "user-1"}
    assert sent["resource"] == {"type": "document"}


@pytest.mark.parametrize(
    "overrides",
    [
        {"user": {"firstName": "no key"}},
        {"user": {"key": 123}},
        {"resource": {"key": "no type"}},
    ],
)
def test_permission_check_rejects_a_malformed_user_or_resource(
    overrides: Dict[str, Any],
) -> None:
    client = _permit_client(True)
    tool = LangchainPermissionsCheckTool(permit=client)

    with pytest.raises(ValueError, match="Invalid"):
        tool.invoke(_check_input(**overrides))
    client.check.assert_not_called()


@pytest.mark.asyncio
async def test_permission_check_ainvoke_denies_and_names_the_error_when_the_check_fails(
    caplog: pytest.LogCaptureFixture,
) -> None:
    client = _permit_client()
    client.check.side_effect = PermitConnectionError(
        "got unexpected status code: 401 from the PDP"
    )
    tool = LangchainPermissionsCheckTool(permit=client)

    with caplog.at_level(logging.WARNING, logger="langchain_permit.tools"):
        result = await tool.ainvoke(_check_input())

    assert result == {"allowed": False, "error": "PermitConnectionError"}
    assert any(
        record.levelno == logging.ERROR and record.exc_info for record in caplog.records
    )


@pytest.mark.parametrize(
    "decision", [1, {"allow": True}], ids=["truthy-int", "raw-pdp-response"]
)
def test_permission_check_denies_a_decision_that_is_not_true(decision: Any) -> None:
    tool = LangchainPermissionsCheckTool(permit=_permit_client(decision))

    assert tool.invoke(_check_input()) == {"allowed": False}


def test_permission_check_tool_requires_a_permit_client() -> None:
    with pytest.raises(ValueError, match="permit"):
        LangchainPermissionsCheckTool()


def test_permission_check_tool_repr_does_not_show_the_api_key() -> None:
    api_key = "permit_key_0123456789abcdef"
    client = Permit(token=api_key, pdp="http://localhost:7766")

    tool = LangchainPermissionsCheckTool(permit=client)

    assert api_key not in repr(tool)


def test_permission_check_failure_log_has_no_unrelated_cause(
    caplog: pytest.LogCaptureFixture,
) -> None:
    client = _permit_client()
    client.check.side_effect = RuntimeError("PDP failure")
    tool = LangchainPermissionsCheckTool(permit=client)

    with caplog.at_level(logging.WARNING, logger="langchain_permit.tools"):
        result = tool.invoke(_check_input())

    assert result == {"allowed": False, "error": "RuntimeError"}
    logged = [record.exc_info[1] for record in caplog.records if record.exc_info]
    assert [str(error) for error in logged] == ["PDP failure"]
    assert all(error is not None and error.__context__ is None for error in logged)
