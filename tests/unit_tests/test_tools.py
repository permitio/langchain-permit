"""Behavior tests for the LangChain tools."""

import json
import time
from typing import Any, Dict

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from jwt.algorithms import RSAAlgorithm

from langchain_permit.tools import LangchainJWTValidationTool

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


def test_jwt_tool_refuses_a_plain_http_jwks_url() -> None:
    with pytest.raises(ValueError, match="https"):
        LangchainJWTValidationTool(jwks_url="http://idp.example/.well-known/jwks.json")


def test_jwt_tool_rejects_a_token_for_another_audience() -> None:
    tool = LangchainJWTValidationTool(jwks_json=JWKS, audience="my-api")

    with pytest.raises(ValueError, match="JWT validation failed"):
        tool.invoke(_tool_input(jwt_token=_token(aud="other-api")))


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
