"""JWT signature and claim validation against a JSON Web Key Set."""

import copy
import ipaddress
import math
import threading
from time import monotonic
from typing import Any, Dict, Optional, Self, Sequence, Tuple
from urllib.parse import urljoin, urlsplit

import jwt
import requests
from jwt.algorithms import RSAAlgorithm
from requests.utils import get_environ_proxies, select_proxy

DEFAULT_ALGORITHMS = ("RS256",)
RSA_ALGORITHMS = frozenset({"RS256", "RS384", "RS512", "PS256", "PS384", "PS512"})
JWKS_TIMEOUT_SECONDS = 10
JWKS_CACHE_SECONDS = 300
JWKS_MIN_REFETCH_INTERVAL_SECONDS = 30
JWKS_MAX_REDIRECTS = 5

_INSECURE_JWKS_URL = (
    "jwks_url must be a valid https URL; plain http is allowed only for "
    "localhost and loopback addresses"
)


def _is_secure_url(url: str) -> bool:
    """Whether keys may be fetched from url: https, or plain http to a loopback host.

    A loopback host is ``localhost`` or an IP address in 127.0.0.0/8 or ::1.

    Args:
        url: A URL in the form requests sends it, such as ``response.url``.
            Without a proxy, requests connects to the host that urllib.parse finds
            in that form. _refuse_unsafe_hop also checks for a proxy.
    """
    parts = urlsplit(url)
    if parts.scheme == "https":
        return True
    if parts.scheme != "http" or parts.hostname is None:
        return False
    if parts.hostname == "localhost":
        return True
    try:
        return ipaddress.ip_address(parts.hostname).is_loopback
    except ValueError:
        return False


def _is_secure_jwks_url(url: str) -> bool:
    """Whether url passes _is_secure_url once requests prepares it for sending.

    requests normalizes a URL before it connects, and the host it then connects to
    can differ from the one urllib.parse finds in the URL as written: in
    ``http://attacker.example\\@localhost/``, the backslash ends the host.
    """
    try:
        prepared = requests.Request("GET", url).prepare().url
    except requests.RequestException:
        return False
    return prepared is not None and _is_secure_url(prepared)


def _refuse_unsafe_hop(url: str, *, redirected: bool) -> None:
    """Raises ValueError unless the JWKS may be requested from url.

    That is https, or plain http to a loopback host that requests reaches without a
    proxy. A proxy resolves the host itself, so even ``localhost`` can be any
    machine, and it can read and change the response.

    Args:
        url: The URL as requests will send it.
        redirected: Whether url is a redirect target rather than jwks_url itself.
    """
    if not _is_secure_url(url):
        if redirected:
            raise ValueError(
                "jwks_url redirected to a URL that is neither https nor plain http "
                "to localhost or a loopback address"
            )
        raise ValueError(_INSECURE_JWKS_URL)
    if urlsplit(url).scheme == "http" and select_proxy(url, get_environ_proxies(url)):
        host = urlsplit(url).hostname
        through_a_proxy = (
            "through a proxy from HTTP_PROXY, ALL_PROXY (in either case) or the "
            "system proxy settings, which could replace the keys: "
            f"add {host} to NO_PROXY"
        )
        if redirected:
            raise ValueError(
                f"jwks_url redirected to plain http on {host}, and requests would "
                f"send that request {through_a_proxy}"
            )
        raise ValueError(
            f"jwks_url is plain http, and requests would send it {through_a_proxy}"
        )


class JWTValidator:
    """Validates RSA-signed JWTs with the public keys of a JSON Web Key Set (JWKS).

    The signing key is always taken from the configured JWKS; the token's own
    headers (``jku``, ``x5u``, ``jwk``) never supply one. Every validated token must
    carry an ``exp`` claim. A fetched JWKS is cached for ``JWKS_CACHE_SECONDS``, and
    a token naming a key ID the cached copy lacks makes it fetch again early.

    Each fetch attempt, successful or not, starts an interval of
    ``JWKS_MIN_REFETCH_INTERVAL_SECONDS`` in which no other fetch starts. In it, a
    token with an unknown key ID is rejected without a fetch, and after a failed
    fetch, the first one included, any validation that needs the JWKS raises
    ValueError at once. Tokens signed with a cached key keep validating. Concurrent
    validations wait for a fetch in progress and use its result.

    A copy made with ``copy.copy`` or ``copy.deepcopy`` starts with the cached JWKS
    and fetch state of the original, then caches and fetches on its own. Pickling
    keeps only the arguments below: the cache and fetch state hold readings of
    ``time.monotonic()``, which mean nothing in another process, so an unpickled
    validator starts like a new one.

    Args:
        jwks_url: URL to fetch the JWKS from, over https. Plain http is allowed only
            when the host is ``localhost`` or an IP address in 127.0.0.0/8 or ::1,
            and only without a proxy: if HTTP_PROXY, ALL_PROXY (in either case) or
            the system proxy settings give requests a proxy for the URL, NO_PROXY
            must name the host. The same rules apply to every redirect target,
            which is checked before it is requested, and at most
            ``JWKS_MAX_REDIRECTS`` redirects are followed. Takes precedence over
            ``jwks_json``.
        jwks_json: The JWKS as a dict with a ``keys`` list.
        token: A token to validate when ``validate`` is called without one.
        audience: When set, the token's ``aud`` claim must contain this value.
        issuer: When set, the token's ``iss`` claim must equal this value.

    Raises:
        ValueError: If ``jwks_url``, as requests reads it, is not a valid URL or is
            neither https nor plain http to ``localhost``, 127.0.0.0/8 or ::1.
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
        if jwks_url and not _is_secure_jwks_url(jwks_url):
            raise ValueError(_INSECURE_JWKS_URL)
        self.jwks_url = jwks_url
        self.jwks_json = jwks_json
        self.token = token
        self.audience = audience
        self.issuer = issuer
        self._cached_jwks: Optional[Tuple[float, Dict[str, Any]]] = None
        self._fetch_lock = threading.Lock()
        self._last_fetch_attempt: Optional[float] = None
        self._last_fetch_error: Optional[str] = None

    def __getstate__(self) -> Dict[str, Any]:
        """Pickles the settings only, without the cached JWKS and the fetch state.

        Both hold time.monotonic() readings, which mean nothing in another process.
        """
        state = self.__dict__.copy()
        del state["_fetch_lock"]
        state["_cached_jwks"] = None
        state["_last_fetch_attempt"] = None
        state["_last_fetch_error"] = None
        return state

    def __setstate__(self, state: Dict[str, Any]) -> None:
        """Restores an unpickled validator with a fetch lock of its own."""
        self.__dict__.update(state)
        self._fetch_lock = threading.Lock()

    def __copy__(self) -> Self:
        """Copies the validator with its cached JWKS and fetch state."""
        twin = object.__new__(type(self))
        twin.__dict__.update(self.__dict__)
        twin._fetch_lock = threading.Lock()
        return twin

    def __deepcopy__(self, memo: Dict[int, Any]) -> Self:
        """Deep-copies the validator with its cached JWKS and fetch state."""
        twin = object.__new__(type(self))
        memo[id(self)] = twin
        state = {k: v for k, v in self.__dict__.items() if k != "_fetch_lock"}
        twin.__dict__.update(copy.deepcopy(state, memo))
        twin._fetch_lock = threading.Lock()
        return twin

    def _download_jwks(self, url: str) -> Any:
        """GETs the JWKS from url, following up to JWKS_MAX_REDIRECTS redirects.

        Redirects are followed here rather than by requests, which would send each
        request before its URL could be checked: every URL is checked first, so
        nothing is sent to a URL that is refused.
        """
        try:
            for redirects in range(JWKS_MAX_REDIRECTS + 1):
                sent_url = str(requests.Request("GET", url).prepare().url)
                _refuse_unsafe_hop(sent_url, redirected=redirects > 0)
                response = requests.get(
                    url, timeout=JWKS_TIMEOUT_SECONDS, allow_redirects=False
                )
                if not response.is_redirect:
                    if not 200 <= response.status_code < 300:
                        raise ValueError(
                            "Failed to fetch the JWKS: HTTP status "
                            f"{response.status_code}, expected 2xx"
                        )
                    return response.json()
                url = urljoin(sent_url, response.headers["Location"])
            raise ValueError(
                f"jwks_url redirected more than {JWKS_MAX_REDIRECTS} times"
            )
        except requests.RequestException as e:
            raise ValueError(f"Failed to fetch the JWKS: {type(e).__name__}") from e

    def _fetch_jwks(self) -> Dict[str, Any]:
        if self.jwks_url:
            jwks = self._download_jwks(self.jwks_url)
        elif self.jwks_json:
            jwks = self.jwks_json
        else:
            raise ValueError(
                "No JWKS source provided: both jwks_url and jwks_json are None"
            )
        if not isinstance(jwks, dict) or not isinstance(jwks.get("keys"), list):
            raise ValueError("The JWKS must be a JSON object with a 'keys' list")
        return jwks

    def _cached_jwk(self, kid: Optional[str]) -> Optional[Dict[str, Any]]:
        cached = self._cached_jwks
        if cached is None:
            return None
        fetched_at, jwks = cached
        if monotonic() - fetched_at >= JWKS_CACHE_SECONDS:
            return None
        return _find_jwk(jwks, kid)

    def _signing_jwk(self, kid: Optional[str]) -> Optional[Dict[str, Any]]:
        jwk = self._cached_jwk(kid)
        if jwk is not None:
            return jwk
        with self._fetch_lock:
            jwk = self._cached_jwk(kid)
            if jwk is not None:
                return jwk
            now = monotonic()
            last_attempt = self._last_fetch_attempt
            if last_attempt is not None:
                elapsed = now - last_attempt
                if elapsed < JWKS_MIN_REFETCH_INTERVAL_SECONDS:
                    if self._last_fetch_error is None:
                        return None
                    remaining = JWKS_MIN_REFETCH_INTERVAL_SECONDS - elapsed
                    raise ValueError(
                        f"JWKS fetch failed {int(elapsed)} s ago "
                        f"({self._last_fetch_error}); next attempt allowed in "
                        f"{math.ceil(remaining)} s"
                    )
            self._last_fetch_attempt = now
            try:
                jwks = self._fetch_jwks()
            except BaseException as error:
                self._last_fetch_error = str(error) or type(error).__name__
                raise
            self._last_fetch_error = None
            self._cached_jwks = (monotonic(), jwks)
            return _find_jwk(jwks, kid)

    def _public_key(self, kid: Optional[str]) -> Any:
        jwk = self._signing_jwk(kid)
        if jwk is None:
            raise ValueError(
                "JWT validation failed: no key in the JWKS matches the token's kid"
            )
        return RSAAlgorithm.from_jwk(jwk)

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


def _find_jwk(jwks: Dict[str, Any], kid: Optional[str]) -> Optional[Dict[str, Any]]:
    for jwk in jwks["keys"]:
        if isinstance(jwk, dict) and jwk.get("kid") == kid:
            return jwk
    return None
