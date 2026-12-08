"""JWT signature and claim validation against a JSON Web Key Set."""

import json
from typing import Any, Dict, Optional, Sequence

import jwt
import requests
from jwt.algorithms import RSAAlgorithm

DEFAULT_ALGORITHMS = ("RS256",)
RSA_ALGORITHMS = frozenset({"RS256", "RS384", "RS512", "PS256", "PS384", "PS512"})


class JWTValidator:
    """Validates RSA-signed JWTs with the public keys of a JSON Web Key Set (JWKS).

    The signing key is always taken from the configured JWKS; the token's own
    headers (``jku``, ``x5u``, ``jwk``) never supply one. Every validated token must
    carry an ``exp`` claim.

    Args:
        jwks_url: URL to fetch the JWKS from. Takes precedence over ``jwks_json``.
        jwks_json: The JWKS as a dict with a ``keys`` list.
        token: A token to validate when ``validate`` is called without one.
        audience: When set, the token's ``aud`` claim must contain this value.
        issuer: When set, the token's ``iss`` claim must equal this value.
    """

    def __init__(
        self,
        jwks_url: Optional[str] = None,
        jwks_json: Optional[Dict] = None,
        token: Optional[str] = None,
        *,
        audience: Optional[str] = None,
        issuer: Optional[str] = None,
    ):
        self.jwks_url = jwks_url
        self.jwks_json = jwks_json
        self.token = token
        self.audience = audience
        self.issuer = issuer

    def _fetch_jwks(self) -> Dict:
        if self.jwks_url:
            try:
                response = requests.get(self.jwks_url)
                response.raise_for_status()
                return response.json()
            except requests.RequestException as e:
                raise ValueError(f"Failed to fetch JWKs from URL: {e}")

        if self.jwks_json:
            return self.jwks_json

        raise ValueError(
            "No JWKS source provided: both jwks_url and jwks_json are None"
        )

    def _public_key(self, kid: Optional[str]) -> Any:
        for key_dict in self._fetch_jwks().get("keys", []):
            if key_dict.get("kid") == kid:
                return RSAAlgorithm.from_jwk(json.dumps(key_dict))
        raise ValueError(
            "JWT validation failed: no key in the JWKS matches the token's kid"
        )

    def validate(
        self, token: Optional[str] = None, algorithms: Optional[Sequence[str]] = None
    ) -> Dict[str, Any]:
        """Verify a token's signature and claims, and return its claims.

        Args:
            token: The token to validate. Defaults to the token given at construction.
            algorithms: Accepted signature algorithms, from RS256/384/512 and
                PS256/384/512. Defaults to RS256 only.

        Returns:
            The token's claims.

        Raises:
            ValueError: If no token is given, an algorithm is not an RSA one, the
                JWKS cannot be read, or the signature or any claim is invalid.
        """
        token_to_validate = token or self.token
        if not token_to_validate:
            raise ValueError("No token provided for validation")

        allowed = list(DEFAULT_ALGORITHMS if algorithms is None else algorithms)
        unsupported = sorted(set(allowed) - RSA_ALGORITHMS)
        if not allowed or unsupported:
            raise ValueError(
                f"Unsupported JWT algorithms {unsupported}: use one or more of "
                f"{sorted(RSA_ALGORITHMS)}"
            )

        try:
            kid = jwt.get_unverified_header(token_to_validate).get("kid")
            public_key = self._public_key(kid)
            return jwt.decode(
                token_to_validate,
                public_key,
                algorithms=allowed,
                audience=self.audience,
                issuer=self.issuer,
                options={"require": ["exp"]},
            )
        except jwt.PyJWTError as e:
            raise ValueError(f"JWT validation failed: Invalid token - {e}") from e
        except ValueError:
            raise
        except Exception as e:
            raise ValueError(f"JWT validation failed: Unexpected error - {e}") from e

    def get_claims(self, token: Optional[str] = None) -> Dict[str, Any]:
        """Decode a token's claims WITHOUT verifying its signature or any claim.

        Anyone can create a token with any claims, so never base an access decision
        on the result. Use ``validate`` for that.

        Args:
            token: The token to decode. Defaults to the token given at construction.

        Returns:
            The token's claims, unverified.

        Raises:
            ValueError: If no token is given or it is not a well-formed JWT.
        """
        token_to_decode = token or self.token
        if not token_to_decode:
            raise ValueError("No token provided for claims extraction")

        try:
            return jwt.decode(token_to_decode, options={"verify_signature": False})
        except jwt.DecodeError as e:
            raise ValueError(f"Failed to decode token: Invalid token format - {e}")
        except Exception as e:
            raise ValueError(f"Failed to decode token: Unexpected error - {e}")
