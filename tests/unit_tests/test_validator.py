"""Behavior tests for JWTValidator signature and claim checks."""

import base64
import hashlib
import hmac
import json
import time
from typing import Any, Dict, Optional

import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.hazmat.primitives.asymmetric.rsa import RSAPrivateKey
from jwt.algorithms import RSAAlgorithm

from langchain_permit.validator import JWTValidator

KID = "key-1"


def _new_key() -> RSAPrivateKey:
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


SIGNING_KEY = _new_key()
OTHER_KEY = _new_key()


def _jwk(key: RSAPrivateKey, kid: Optional[str] = KID) -> Dict[str, Any]:
    jwk = json.loads(RSAAlgorithm.to_jwk(key.public_key()))
    if kid is not None:
        jwk["kid"] = kid
    return jwk


JWKS = {"keys": [_jwk(SIGNING_KEY)]}


def _claims(**overrides: Any) -> Dict[str, Any]:
    claims: Dict[str, Any] = {"sub": "user-1", "exp": int(time.time()) + 300}
    claims.update(overrides)
    return {name: value for name, value in claims.items() if value is not None}


def _token(
    claims: Optional[Dict[str, Any]] = None,
    key: RSAPrivateKey = SIGNING_KEY,
    algorithm: str = "RS256",
    headers: Optional[Dict[str, Any]] = None,
) -> str:
    return jwt.encode(
        _claims() if claims is None else claims,
        key,
        algorithm=algorithm,
        headers={"kid": KID} if headers is None else headers,
    )


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def _unsigned_token(header: Dict[str, Any], signature: bytes = b"") -> str:
    encoded_header = _b64(json.dumps(header).encode())
    encoded_claims = _b64(json.dumps(_claims()).encode())
    return f"{encoded_header}.{encoded_claims}.{_b64(signature)}"


def test_valid_rs256_token_returns_its_claims() -> None:
    claims = _claims(sub="alice")

    assert JWTValidator(jwks_json=JWKS).validate(_token(claims)) == claims


def test_ps256_token_is_accepted_when_requested() -> None:
    claims = _claims()
    token = _token(claims, algorithm="PS256")

    assert JWTValidator(jwks_json=JWKS).validate(token, algorithms=["PS256"]) == claims


def test_expired_token_is_rejected() -> None:
    token = _token(_claims(exp=int(time.time()) - 60))

    with pytest.raises(ValueError, match="expired"):
        JWTValidator(jwks_json=JWKS).validate(token)


def test_token_without_exp_is_rejected() -> None:
    token = _token({"sub": "user-1"})

    with pytest.raises(ValueError, match='"exp"'):
        JWTValidator(jwks_json=JWKS).validate(token)


def test_token_not_yet_valid_is_rejected() -> None:
    token = _token(_claims(nbf=int(time.time()) + 300))

    with pytest.raises(ValueError, match="JWT validation failed"):
        JWTValidator(jwks_json=JWKS).validate(token)


def test_token_signed_by_another_key_with_the_same_kid_is_rejected() -> None:
    token = _token(key=OTHER_KEY)

    with pytest.raises(ValueError, match="JWT validation failed"):
        JWTValidator(jwks_json=JWKS).validate(token)


def test_hs256_token_signed_with_the_public_key_is_rejected() -> None:
    public_pem = SIGNING_KEY.public_key().public_bytes(
        serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
    )
    header = {"alg": "HS256", "typ": "JWT", "kid": KID}
    unsigned = _unsigned_token(header).rsplit(".", 1)[0]
    signature = hmac.new(public_pem, unsigned.encode(), hashlib.sha256).digest()
    token = f"{unsigned}.{_b64(signature)}"

    with pytest.raises(ValueError, match="JWT validation failed"):
        JWTValidator(jwks_json=JWKS).validate(token)


def test_alg_none_token_is_rejected() -> None:
    token = _unsigned_token({"alg": "none", "typ": "JWT", "kid": KID})

    with pytest.raises(ValueError, match="JWT validation failed"):
        JWTValidator(jwks_json=JWKS).validate(token)


@pytest.mark.parametrize("algorithm", ["HS256", "none", "ES256"])
def test_non_rsa_algorithm_is_refused_before_any_key_is_fetched(
    monkeypatch: pytest.MonkeyPatch, algorithm: str
) -> None:
    fetched = []
    monkeypatch.setattr(
        "langchain_permit.validator.requests.get",
        lambda url, **kwargs: fetched.append(url),
    )
    validator = JWTValidator(jwks_url="https://idp.example/jwks.json")

    with pytest.raises(ValueError, match=algorithm):
        validator.validate(_token(), algorithms=["RS256", algorithm])
    assert fetched == []


def test_token_whose_kid_is_not_in_the_jwks_is_rejected() -> None:
    token = _token(headers={"kid": "unknown"})

    with pytest.raises(ValueError, match="kid"):
        JWTValidator(jwks_json=JWKS).validate(token)


def test_token_without_kid_uses_a_jwks_key_without_kid() -> None:
    claims = _claims()
    token = _token(claims, headers={})
    jwks = {"keys": [_jwk(SIGNING_KEY, kid=None)]}

    assert JWTValidator(jwks_json=jwks).validate(token) == claims


def test_key_embedded_in_the_token_header_is_ignored() -> None:
    header = {"kid": KID, "jwk": _jwk(OTHER_KEY)}
    token = _token(key=OTHER_KEY, headers=header)

    with pytest.raises(ValueError, match="JWT validation failed"):
        JWTValidator(jwks_json=JWKS).validate(token)


def test_matching_audience_is_accepted() -> None:
    claims = _claims(aud="my-api")
    validator = JWTValidator(jwks_json=JWKS, audience="my-api")

    assert validator.validate(_token(claims)) == claims


@pytest.mark.parametrize("aud", ["other-api", None])
def test_wrong_or_missing_audience_is_rejected(aud: Optional[str]) -> None:
    validator = JWTValidator(jwks_json=JWKS, audience="my-api")

    with pytest.raises(ValueError, match="JWT validation failed"):
        validator.validate(_token(_claims(aud=aud)))


def test_matching_issuer_is_accepted() -> None:
    claims = _claims(iss="https://idp.example/")
    validator = JWTValidator(jwks_json=JWKS, issuer="https://idp.example/")

    assert validator.validate(_token(claims)) == claims


@pytest.mark.parametrize("iss", ["https://other-idp.example/", None])
def test_wrong_or_missing_issuer_is_rejected(iss: Optional[str]) -> None:
    validator = JWTValidator(jwks_json=JWKS, issuer="https://idp.example/")

    with pytest.raises(ValueError, match="JWT validation failed"):
        validator.validate(_token(_claims(iss=iss)))
