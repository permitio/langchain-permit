"""Behavior tests for JWTValidator: signatures, claims, and JWKS fetching."""

import base64
import copy
import hashlib
import hmac
import json
import pickle
import re
import threading
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Dict, List, Optional, Union

import jwt
import pytest
import requests
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.hazmat.primitives.asymmetric.rsa import RSAPrivateKey
from jwt.algorithms import RSAAlgorithm
from requests.adapters import HTTPAdapter
from requests.utils import select_proxy

from langchain_permit import validator as validator_module
from langchain_permit.validator import JWTValidator

KID = "key-1"
JWKS_URL = "https://idp.example/.well-known/jwks.json"
PROXY = "http://proxy.example:3128"


@pytest.fixture(autouse=True)
def no_proxy_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keeps the developer's proxy settings out of every test.

    Clears the proxy variables, and stops requests from falling back to the
    system proxy settings on macOS and Windows when none is set.
    """
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY"):
        monkeypatch.delenv(name, raising=False)
        monkeypatch.delenv(name.lower(), raising=False)
    monkeypatch.setattr(
        requests.utils, "getproxies", urllib.request.getproxies_environment
    )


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


def _response(
    body: Any, url: str = JWKS_URL, status_code: int = 200
) -> requests.Response:
    response = requests.Response()
    response.status_code = status_code
    response.url = url
    response._content = json.dumps(body).encode()
    return response


class FakeJWKSEndpoint:
    """Stands in for requests.get: serves ``jwks`` and records every call.

    Each call takes ``delay`` seconds, then raises ``error`` if it is set, or
    answers with ``status_code``.
    """

    def __init__(self, jwks: Any = JWKS, final_url: str = JWKS_URL) -> None:
        self.jwks = jwks
        self.final_url = final_url
        self.status_code = 200
        self.delay = 0.0
        self.error: Optional[BaseException] = None
        self.calls: List[Dict[str, Any]] = []

    def __call__(self, url: str, **kwargs: Any) -> requests.Response:
        self.calls.append({"url": url, **kwargs})
        time.sleep(self.delay)
        if self.error is not None:
            raise self.error
        return _response(self.jwks, self.final_url, self.status_code)


@pytest.fixture
def endpoint(monkeypatch: pytest.MonkeyPatch) -> FakeJWKSEndpoint:
    fake = FakeJWKSEndpoint()
    monkeypatch.setattr("langchain_permit.validator.requests.get", fake)
    return fake


def test_jwks_fetch_has_a_timeout(endpoint: FakeJWKSEndpoint) -> None:
    JWTValidator(jwks_url=JWKS_URL).validate(_token())

    timeout = endpoint.calls[0].get("timeout")
    assert isinstance(timeout, (int, float)) and timeout > 0


@pytest.mark.parametrize(
    "url",
    [
        "http://idp.example/.well-known/jwks.json",
        "http://localhost.attacker.example/jwks.json",
        "http://127.0.0.1.attacker.example/jwks.json",
        "http://10.0.0.1/jwks.json",
        "http://attacker.example\\@localhost/jwks.json",
        "http://local\nhost/jwks.json",
        "ftp://idp.example/jwks.json",
        "file:///etc/jwks.json",
    ],
)
def test_jwks_url_without_https_is_refused(url: str) -> None:
    refused = (
        "jwks_url must be a valid https URL; plain http is allowed only for "
        "localhost and loopback addresses"
    )

    with pytest.raises(ValueError, match=refused):
        JWTValidator(jwks_url=url)


@pytest.mark.parametrize(
    "url",
    [
        "http://localhost:3458/.well-known/jwks.json",
        "http://127.0.0.1:3458/.well-known/jwks.json",
        "http://[::1]:3458/.well-known/jwks.json",
    ],
)
def test_plain_http_jwks_url_is_allowed_for_loopback(
    monkeypatch: pytest.MonkeyPatch, url: str
) -> None:
    monkeypatch.setattr(
        "langchain_permit.validator.requests.get", FakeJWKSEndpoint(final_url=url)
    )
    claims = _claims()

    assert JWTValidator(jwks_url=url).validate(_token(claims)) == claims


class FakeNetwork:
    """Stands in for the network under requests.

    Each route maps a URL to the URL it redirects to, or to the JWKS it serves.
    ``requested`` lists every URL sent, and ``proxies`` the proxy each one went
    through, or None.
    """

    def __init__(self, routes: Dict[str, Union[str, Dict[str, Any]]]) -> None:
        self.routes = routes
        self.requested: List[str] = []
        self.proxies: List[Optional[str]] = []

    def send(
        self, request: requests.PreparedRequest, **kwargs: Any
    ) -> requests.Response:
        url = str(request.url)
        self.requested.append(url)
        self.proxies.append(select_proxy(url, kwargs.get("proxies")))
        target = self.routes[url]
        response = requests.Response()
        response.request = request
        response.url = url
        if isinstance(target, str):
            response.status_code = 302
            response.headers["Location"] = target
            response._content = b""
        else:
            response.status_code = 200
            response._content = json.dumps(target).encode()
        response._content_consumed = True
        return response


ATTACKER_JWKS = {"keys": [_jwk(OTHER_KEY)]}


@pytest.mark.parametrize(
    "routes",
    [
        pytest.param(
            {
                JWKS_URL: "http://idp.example/jwks.json",
                "http://idp.example/jwks.json": ATTACKER_JWKS,
            },
            id="last-hop",
        ),
        pytest.param(
            {
                JWKS_URL: "http://cdn.idp.example/jwks.json",
                "http://cdn.idp.example/jwks.json": "https://attacker.example/jwks.json",
                "https://attacker.example/jwks.json": ATTACKER_JWKS,
            },
            id="middle-hop",
        ),
        pytest.param(
            {
                JWKS_URL: "http://attacker.example\\@localhost/jwks.json",
                "http://attacker.example/%5C@localhost/jwks.json": ATTACKER_JWKS,
            },
            id="backslash-before-userinfo",
        ),
    ],
)
def test_jwks_redirect_through_plain_http_is_refused_before_it_is_followed(
    monkeypatch: pytest.MonkeyPatch, routes: Dict[str, Union[str, Dict[str, Any]]]
) -> None:
    network = FakeNetwork(routes)
    monkeypatch.setattr(HTTPAdapter, "send", network.send)
    forged = _token(key=OTHER_KEY)
    refused = (
        "jwks_url redirected to a URL that is neither https nor plain http to "
        "localhost or a loopback address"
    )

    with pytest.raises(ValueError, match=refused):
        JWTValidator(jwks_url=JWKS_URL).validate(forged)
    assert network.requested == [JWKS_URL]


@pytest.mark.enable_socket
@pytest.mark.parametrize("refused_host", ["0.0.0.0", "127.1"])
def test_refused_jwks_redirect_target_receives_no_request(refused_host: str) -> None:
    hits: List[str] = []

    class IdP(BaseHTTPRequestHandler):
        redirect_to = ""

        def do_GET(self) -> None:
            hits.append(self.path)
            body = json.dumps(ATTACKER_JWKS).encode()
            if self.path == "/start":
                body = b""
                self.send_response(302)
                self.send_header("Location", self.redirect_to)
            else:
                self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: Any) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), IdP)
    IdP.redirect_to = f"http://{refused_host}:{server.server_port}/jwks.json"
    threading.Thread(target=server.serve_forever, daemon=True).start()
    start = f"http://127.0.0.1:{server.server_port}/start"

    try:
        with pytest.raises(ValueError, match="jwks_url redirected to a URL that is"):
            JWTValidator(jwks_url=start).validate(_token(key=OTHER_KEY))
    finally:
        server.shutdown()
        server.server_close()
    assert hits == ["/start"]


def test_jwks_url_changed_after_construction_is_checked_before_the_fetch(
    endpoint: FakeJWKSEndpoint,
) -> None:
    validator = JWTValidator(jwks_url=JWKS_URL)
    validator.jwks_url = "http://idp.example/jwks.json"

    with pytest.raises(ValueError, match="jwks_url must be a valid https URL"):
        validator.validate(_token())
    assert endpoint.calls == []


def test_relative_jwks_redirect_is_resolved_against_the_current_url(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    moved = "https://idp.example/keys/v2/jwks.json"
    network = FakeNetwork({JWKS_URL: "/keys/v2/jwks.json", moved: JWKS})
    monkeypatch.setattr(HTTPAdapter, "send", network.send)
    claims = _claims()

    assert JWTValidator(jwks_url=JWKS_URL).validate(_token(claims)) == claims
    assert network.requested == [JWKS_URL, moved]


def _redirect_chain(redirects: int) -> Dict[str, Union[str, Dict[str, Any]]]:
    urls = [JWKS_URL] + [f"https://idp.example/hop/{n}" for n in range(redirects)]
    routes: Dict[str, Union[str, Dict[str, Any]]] = dict(zip(urls, urls[1:]))
    routes[urls[-1]] = JWKS
    return routes


def test_jwks_url_may_redirect_up_to_the_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    network = FakeNetwork(_redirect_chain(validator_module.JWKS_MAX_REDIRECTS))
    monkeypatch.setattr(HTTPAdapter, "send", network.send)
    claims = _claims()

    assert JWTValidator(jwks_url=JWKS_URL).validate(_token(claims)) == claims
    assert len(network.requested) == validator_module.JWKS_MAX_REDIRECTS + 1


def test_jwks_url_redirecting_past_the_limit_is_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    network = FakeNetwork(_redirect_chain(validator_module.JWKS_MAX_REDIRECTS + 1))
    monkeypatch.setattr(HTTPAdapter, "send", network.send)

    with pytest.raises(ValueError, match="jwks_url redirected more than 5 times"):
        JWTValidator(jwks_url=JWKS_URL).validate(_token())
    assert len(network.requested) == validator_module.JWKS_MAX_REDIRECTS + 1


def test_jwks_redirect_between_https_urls_is_followed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    mirror = "https://cdn.idp.example/jwks.json"
    network = FakeNetwork({JWKS_URL: mirror, mirror: JWKS})
    monkeypatch.setattr(HTTPAdapter, "send", network.send)
    claims = _claims()

    assert JWTValidator(jwks_url=JWKS_URL).validate(_token(claims)) == claims
    assert network.requested == [JWKS_URL, mirror]


LOOPBACK_JWKS_URLS = [
    ("localhost", "http://localhost:3458/.well-known/jwks.json"),
    ("127.0.0.1", "http://127.0.0.1:3458/.well-known/jwks.json"),
    ("::1", "http://[::1]:3458/.well-known/jwks.json"),
]


def _proxied_jwks_url_refused(host: str) -> str:
    return (
        "jwks_url is plain http, and requests would send it through a proxy from "
        "HTTP_PROXY, ALL_PROXY (in either case) or the system proxy settings, which "
        f"could replace the keys: add {host} to NO_PROXY"
    )


@pytest.mark.parametrize(
    "variable", ["HTTP_PROXY", "ALL_PROXY", "http_proxy", "all_proxy"]
)
@pytest.mark.parametrize(("host", "url"), LOOPBACK_JWKS_URLS)
def test_plain_http_jwks_url_that_would_go_through_a_proxy_is_not_fetched(
    monkeypatch: pytest.MonkeyPatch, variable: str, host: str, url: str
) -> None:
    endpoint = FakeJWKSEndpoint(final_url=url)
    monkeypatch.setattr("langchain_permit.validator.requests.get", endpoint)
    monkeypatch.setenv(variable, PROXY)

    with pytest.raises(ValueError, match=re.escape(_proxied_jwks_url_refused(host))):
        JWTValidator(jwks_url=url).validate(_token())
    assert endpoint.calls == []


@pytest.fixture
def system_proxy(monkeypatch: pytest.MonkeyPatch) -> None:
    """Makes requests find PROXY in the system proxy settings, with no exceptions."""
    monkeypatch.setattr(
        requests.utils, "getproxies", lambda: {"http": PROXY, "https": PROXY}
    )
    monkeypatch.setattr(requests.utils, "proxy_bypass", lambda host: False)


@pytest.mark.usefixtures("system_proxy")
@pytest.mark.parametrize(("host", "url"), LOOPBACK_JWKS_URLS)
def test_plain_http_jwks_url_behind_a_system_proxy_goes_direct_only_with_no_proxy(
    monkeypatch: pytest.MonkeyPatch, host: str, url: str
) -> None:
    network = FakeNetwork({url: JWKS})
    monkeypatch.setattr(HTTPAdapter, "send", network.send)

    with pytest.raises(ValueError, match=re.escape(_proxied_jwks_url_refused(host))):
        JWTValidator(jwks_url=url).validate(_token())
    assert network.requested == []

    monkeypatch.setenv("NO_PROXY", host)
    claims = _claims()
    assert JWTValidator(jwks_url=url).validate(_token(claims)) == claims
    assert network.requested == [url]
    assert network.proxies == [None]


@pytest.mark.parametrize(("host", "url"), LOOPBACK_JWKS_URLS)
def test_plain_http_jwks_url_is_fetched_when_no_proxy_names_its_host(
    monkeypatch: pytest.MonkeyPatch, host: str, url: str
) -> None:
    monkeypatch.setattr(
        "langchain_permit.validator.requests.get", FakeJWKSEndpoint(final_url=url)
    )
    monkeypatch.setenv("HTTP_PROXY", PROXY)
    monkeypatch.setenv("NO_PROXY", host)
    claims = _claims()

    assert JWTValidator(jwks_url=url).validate(_token(claims)) == claims


def test_jwks_redirect_to_plain_http_through_a_proxy_is_refused_unsent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    start = "http://localhost:3458/start"
    network = FakeNetwork(
        {
            start: "http://127.0.0.1:3458/jwks.json",
            "http://127.0.0.1:3458/jwks.json": ATTACKER_JWKS,
        }
    )
    monkeypatch.setattr(HTTPAdapter, "send", network.send)
    monkeypatch.setenv("HTTP_PROXY", PROXY)
    monkeypatch.setenv("NO_PROXY", "localhost")
    refused = (
        "jwks_url redirected to plain http on 127.0.0.1, and requests would send "
        "that request through a proxy from HTTP_PROXY, ALL_PROXY (in either case) "
        "or the system proxy settings, which could replace the keys: add 127.0.0.1 "
        "to NO_PROXY"
    )

    with pytest.raises(ValueError, match=re.escape(refused)):
        JWTValidator(jwks_url=start).validate(_token(key=OTHER_KEY))
    assert network.requested == [start]


def test_plain_http_redirect_hop_that_no_proxy_names_goes_direct(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    local = "http://localhost:3458/jwks.json"
    network = FakeNetwork({JWKS_URL: local, local: JWKS})
    monkeypatch.setattr(HTTPAdapter, "send", network.send)
    monkeypatch.setenv("HTTP_PROXY", PROXY)
    monkeypatch.setenv("HTTPS_PROXY", PROXY)
    monkeypatch.setenv("NO_PROXY", "localhost")
    claims = _claims()

    assert JWTValidator(jwks_url=JWKS_URL).validate(_token(claims)) == claims
    assert network.requested == [JWKS_URL, local]
    assert network.proxies == [PROXY, None]


@pytest.mark.parametrize("variable", ["HTTPS_PROXY", "HTTP_PROXY", "ALL_PROXY"])
def test_https_jwks_url_is_fetched_through_a_proxy(
    monkeypatch: pytest.MonkeyPatch, variable: str
) -> None:
    mirror = "https://cdn.idp.example/jwks.json"
    network = FakeNetwork({JWKS_URL: mirror, mirror: JWKS})
    monkeypatch.setattr(HTTPAdapter, "send", network.send)
    monkeypatch.setenv(variable, PROXY)
    claims = _claims()

    assert JWTValidator(jwks_url=JWKS_URL).validate(_token(claims)) == claims
    assert network.requested == [JWKS_URL, mirror]


def test_jwks_is_fetched_once_for_repeated_validations(
    endpoint: FakeJWKSEndpoint,
) -> None:
    validator = JWTValidator(jwks_url=JWKS_URL)

    validator.validate(_token())
    validator.validate(_token())

    assert len(endpoint.calls) == 1


class FakeClock:
    """Stands in for the validator's monotonic clock; moves only when told to.

    Each reading sleeps ``pause`` seconds, which lets other threads run in between.
    """

    def __init__(self) -> None:
        self.now = 1000.0
        self.pause = 0.0

    def __call__(self) -> float:
        time.sleep(self.pause)
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> FakeClock:
    fake = FakeClock()
    monkeypatch.setattr("langchain_permit.validator.monotonic", fake)
    return fake


def test_jwks_is_fetched_again_once_the_cache_expires(
    endpoint: FakeJWKSEndpoint, clock: FakeClock
) -> None:
    validator = JWTValidator(jwks_url=JWKS_URL)

    validator.validate(_token())
    clock.advance(validator_module.JWKS_CACHE_SECONDS - 1)
    validator.validate(_token())
    assert len(endpoint.calls) == 1

    clock.advance(2)
    validator.validate(_token())
    assert len(endpoint.calls) == 2


def test_token_with_a_new_kid_fetches_the_rotated_jwks(
    endpoint: FakeJWKSEndpoint, clock: FakeClock
) -> None:
    validator = JWTValidator(jwks_url=JWKS_URL)
    validator.validate(_token())
    endpoint.jwks = {"keys": [_jwk(SIGNING_KEY), _jwk(OTHER_KEY, kid="key-2")]}
    claims = _claims()
    clock.advance(validator_module.JWKS_MIN_REFETCH_INTERVAL_SECONDS)

    rotated = _token(claims, key=OTHER_KEY, headers={"kid": "key-2"})

    assert validator.validate(rotated) == claims
    assert len(endpoint.calls) == 2


def test_unknown_kid_does_not_fetch_again_within_the_refetch_interval(
    endpoint: FakeJWKSEndpoint, clock: FakeClock
) -> None:
    validator = JWTValidator(jwks_url=JWKS_URL)
    validator.validate(_token())
    clock.advance(validator_module.JWKS_MIN_REFETCH_INTERVAL_SECONDS - 1)

    with pytest.raises(ValueError, match="no key in the JWKS matches"):
        validator.validate(_token(headers={"kid": "random-kid"}))
    assert len(endpoint.calls) == 1


ROTATED_JWKS = {"keys": [_jwk(SIGNING_KEY), _jwk(OTHER_KEY, kid="key-2")]}


def _rotated_token(claims: Optional[Dict[str, Any]] = None) -> str:
    return _token(claims, key=OTHER_KEY, headers={"kid": "key-2"})


def _validate_at_once(validator: JWTValidator, tokens: List[str]) -> List[str]:
    """Validates every token in its own thread, all starting together.

    Returns:
        For each token, "ok" or the ValueError message.
    """
    start = threading.Barrier(len(tokens))

    def attempt(token: str) -> str:
        start.wait()
        try:
            validator.validate(token)
        except ValueError as error:
            return str(error)
        return "ok"

    with ThreadPoolExecutor(max_workers=len(tokens)) as pool:
        return list(pool.map(attempt, tokens))


def test_concurrent_unknown_kid_validations_fetch_the_jwks_once(
    endpoint: FakeJWKSEndpoint, clock: FakeClock
) -> None:
    validator = JWTValidator(jwks_url=JWKS_URL)
    validator.validate(_token())
    clock.advance(validator_module.JWKS_MIN_REFETCH_INTERVAL_SECONDS + 1)
    endpoint.delay = 0.3
    clock.pause = 0.001

    tokens = [_token(headers={"kid": f"random-{n}"}) for n in range(20)]
    results = _validate_at_once(validator, tokens)

    assert len(endpoint.calls) == 2
    assert all("no key in the JWKS matches" in result for result in results)


def test_concurrent_validations_of_a_new_key_share_one_fetch(
    endpoint: FakeJWKSEndpoint, clock: FakeClock
) -> None:
    validator = JWTValidator(jwks_url=JWKS_URL)
    validator.validate(_token())
    clock.advance(validator_module.JWKS_MIN_REFETCH_INTERVAL_SECONDS + 1)
    endpoint.jwks = ROTATED_JWKS
    endpoint.delay = 0.3
    clock.pause = 0.001

    results = _validate_at_once(validator, [_rotated_token() for _ in range(20)])

    assert results == ["ok"] * 20
    assert len(endpoint.calls) == 2


def test_concurrent_validations_during_a_failed_fetch_fetch_once(
    endpoint: FakeJWKSEndpoint, clock: FakeClock
) -> None:
    endpoint.error = requests.ConnectTimeout("IdP down")
    endpoint.delay = 0.3
    clock.pause = 0.001

    results = _validate_at_once(JWTValidator(jwks_url=JWKS_URL), [_token()] * 10)

    assert len(endpoint.calls) == 1
    assert results.count("Failed to fetch the JWKS: ConnectTimeout") == 1
    failed_fast = [r for r in results if r.startswith("JWKS fetch failed 0 s ago")]
    assert len(failed_fast) == 9


def test_unknown_kid_after_a_failed_refetch_fails_without_fetching_again(
    endpoint: FakeJWKSEndpoint, clock: FakeClock
) -> None:
    validator = JWTValidator(jwks_url=JWKS_URL)
    validator.validate(_token())
    clock.advance(validator_module.JWKS_MIN_REFETCH_INTERVAL_SECONDS)
    endpoint.error = requests.ConnectTimeout("IdP down")
    with pytest.raises(ValueError, match="Failed to fetch the JWKS: ConnectTimeout"):
        validator.validate(_rotated_token())

    clock.advance(10)
    retry_refused = (
        "JWKS fetch failed 10 s ago (Failed to fetch the JWKS: ConnectTimeout); "
        "next attempt allowed in 20 s"
    )
    with pytest.raises(ValueError, match=re.escape(retry_refused)):
        validator.validate(_rotated_token())
    assert len(endpoint.calls) == 2

    claims = _claims()
    assert validator.validate(_token(claims)) == claims
    assert len(endpoint.calls) == 2


def test_jwks_is_fetched_again_once_the_interval_after_a_failed_fetch_ends(
    endpoint: FakeJWKSEndpoint, clock: FakeClock
) -> None:
    validator = JWTValidator(jwks_url=JWKS_URL)
    validator.validate(_token())
    clock.advance(validator_module.JWKS_MIN_REFETCH_INTERVAL_SECONDS)
    endpoint.error = requests.ConnectTimeout("IdP down")
    with pytest.raises(ValueError, match="Failed to fetch the JWKS"):
        validator.validate(_rotated_token())
    endpoint.error = None
    endpoint.jwks = ROTATED_JWKS
    claims = _claims()

    clock.advance(validator_module.JWKS_MIN_REFETCH_INTERVAL_SECONDS)

    assert validator.validate(_rotated_token(claims)) == claims
    assert len(endpoint.calls) == 3
    with pytest.raises(ValueError, match="no key in the JWKS matches"):
        validator.validate(_token(headers={"kid": "random-kid"}))


def test_failed_first_fetch_is_retried_only_after_the_refetch_interval(
    endpoint: FakeJWKSEndpoint, clock: FakeClock
) -> None:
    validator = JWTValidator(jwks_url=JWKS_URL)
    endpoint.error = requests.ConnectTimeout("IdP down")
    with pytest.raises(ValueError, match="Failed to fetch the JWKS"):
        validator.validate(_token())
    endpoint.error = None

    clock.advance(validator_module.JWKS_MIN_REFETCH_INTERVAL_SECONDS - 0.5)
    with pytest.raises(ValueError, match="next attempt allowed in 1 s"):
        validator.validate(_token())
    assert len(endpoint.calls) == 1

    clock.advance(0.5)
    claims = _claims()
    assert validator.validate(_token(claims)) == claims
    assert len(endpoint.calls) == 2


def test_interrupted_fetch_counts_as_a_failed_fetch(
    endpoint: FakeJWKSEndpoint, clock: FakeClock
) -> None:
    validator = JWTValidator(jwks_url=JWKS_URL)
    endpoint.error = KeyboardInterrupt()
    with pytest.raises(KeyboardInterrupt):
        validator.validate(_token())
    endpoint.error = None

    retry_refused = (
        "JWKS fetch failed 0 s ago (KeyboardInterrupt); next attempt allowed in 30 s"
    )
    with pytest.raises(ValueError, match=re.escape(retry_refused)):
        validator.validate(_token())
    assert len(endpoint.calls) == 1

    clock.advance(validator_module.JWKS_MIN_REFETCH_INTERVAL_SECONDS)
    claims = _claims()
    assert validator.validate(_token(claims)) == claims
    assert len(endpoint.calls) == 2


def test_expired_jwks_is_not_fetched_again_within_the_interval_after_a_failure(
    endpoint: FakeJWKSEndpoint, clock: FakeClock
) -> None:
    validator = JWTValidator(jwks_url=JWKS_URL)
    validator.validate(_token())
    clock.advance(validator_module.JWKS_CACHE_SECONDS)
    endpoint.error = requests.ConnectTimeout("IdP down")
    with pytest.raises(ValueError, match="Failed to fetch the JWKS"):
        validator.validate(_token())

    with pytest.raises(ValueError, match="JWKS fetch failed 0 s ago"):
        validator.validate(_token())
    assert len(endpoint.calls) == 2


def test_cached_key_validates_while_a_fetch_is_in_progress(
    monkeypatch: pytest.MonkeyPatch, clock: FakeClock
) -> None:
    fetch_started = threading.Event()
    release_fetch = threading.Event()
    jwks_served = [JWKS, ROTATED_JWKS]

    def slow_second_fetch(url: str, **kwargs: Any) -> requests.Response:
        if len(jwks_served) == 1:
            fetch_started.set()
            release_fetch.wait(timeout=5)
        return _response(jwks_served.pop(0))

    monkeypatch.setattr("langchain_permit.validator.requests.get", slow_second_fetch)
    validator = JWTValidator(jwks_url=JWKS_URL)
    validator.validate(_token())
    clock.advance(validator_module.JWKS_MIN_REFETCH_INTERVAL_SECONDS)
    known_key_validated = threading.Event()

    def validate_known_key() -> None:
        validator.validate(_token())
        known_key_validated.set()

    refetch = threading.Thread(target=validator.validate, args=(_rotated_token(),))
    known_key = threading.Thread(target=validate_known_key)

    refetch.start()
    try:
        assert fetch_started.wait(timeout=5)
        known_key.start()
        assert known_key_validated.wait(timeout=2)
    finally:
        release_fetch.set()
        refetch.join()
        known_key.join()


def _validator_with_a_cached_jwks_and_a_failed_fetch(
    endpoint: FakeJWKSEndpoint, clock: FakeClock
) -> JWTValidator:
    """Returns a validator that cached the JWKS, then failed to fetch it 0 s ago."""
    validator = JWTValidator(
        jwks_url=JWKS_URL, token=_token(_claims(aud="my-api")), audience="my-api"
    )
    validator.validate(_token(_claims(aud="my-api")))
    clock.advance(validator_module.JWKS_MIN_REFETCH_INTERVAL_SECONDS)
    endpoint.error = requests.ConnectTimeout("IdP down")
    with pytest.raises(ValueError, match="Failed to fetch the JWKS: ConnectTimeout"):
        validator.validate(_rotated_token())
    endpoint.error = None
    endpoint.jwks = ROTATED_JWKS
    return validator


@pytest.mark.parametrize("duplicate", [copy.copy, copy.deepcopy])
def test_copy_keeps_the_cached_jwks_and_the_fetch_state(
    endpoint: FakeJWKSEndpoint, clock: FakeClock, duplicate: Any
) -> None:
    validator = _validator_with_a_cached_jwks_and_a_failed_fetch(endpoint, clock)
    twin = duplicate(validator)
    claims = _claims(aud="my-api")

    assert twin.validate(_token(claims)) == claims
    with pytest.raises(ValueError, match="JWKS fetch failed 0 s ago"):
        twin.validate(_rotated_token())
    assert len(endpoint.calls) == 2

    clock.advance(validator_module.JWKS_MIN_REFETCH_INTERVAL_SECONDS)
    assert twin.validate(_rotated_token(claims)) == claims
    assert len(endpoint.calls) == 3
    assert validator.validate(_rotated_token(claims)) == claims
    assert len(endpoint.calls) == 4


def test_unpickled_validator_keeps_its_settings_but_starts_like_a_new_one(
    endpoint: FakeJWKSEndpoint, clock: FakeClock
) -> None:
    """Unpickles where the monotonic clock is behind, as in another process."""
    validator = _validator_with_a_cached_jwks_and_a_failed_fetch(endpoint, clock)
    pickled = pickle.dumps(validator)
    clock.now = 0.0

    twin = pickle.loads(pickled)

    settings = ("jwks_url", "jwks_json", "token", "audience", "issuer")
    assert [getattr(twin, name) for name in settings] == [
        getattr(validator, name) for name in settings
    ]
    claims = _claims(aud="my-api")
    assert twin.validate() == validator.get_claims()
    assert len(endpoint.calls) == 3
    assert twin.validate(_rotated_token(claims)) == claims
    assert len(endpoint.calls) == 3


def test_token_headers_never_choose_where_keys_are_fetched_from(
    endpoint: FakeJWKSEndpoint,
) -> None:
    headers = {
        "kid": KID,
        "jku": "https://attacker.example/jwks.json",
        "x5u": "https://attacker.example/cert.pem",
    }

    JWTValidator(jwks_url=JWKS_URL).validate(_token(headers=headers))

    assert [call["url"] for call in endpoint.calls] == [JWKS_URL]


def test_jwks_fetch_error_does_not_reveal_the_url(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    url = "https://idp.example/jwks.json?client_secret=s3cr3t"

    def unreachable(requested: str, **kwargs: Any) -> requests.Response:
        raise requests.ConnectionError(f"Max retries exceeded with url: {requested}")

    monkeypatch.setattr("langchain_permit.validator.requests.get", unreachable)

    with pytest.raises(ValueError, match="JWKS") as error:
        JWTValidator(jwks_url=url).validate(_token())
    assert "s3cr3t" not in str(error.value)


@pytest.mark.parametrize(
    "status_code",
    [
        101,
        300,
        pytest.param(302, id="302-without-location"),
        304,
        305,
        404,
        503,
    ],
)
def test_jwks_response_outside_2xx_is_refused_even_with_a_jwks_body(
    endpoint: FakeJWKSEndpoint, status_code: int
) -> None:
    endpoint.status_code = status_code
    refused = f"Failed to fetch the JWKS: HTTP status {status_code}, expected 2xx"

    with pytest.raises(ValueError, match=re.escape(refused)):
        JWTValidator(jwks_url=JWKS_URL).validate(_token())


@pytest.mark.parametrize("body", [["not", "a", "jwks"], {"keys": "not-a-list"}])
def test_jwks_without_a_keys_list_is_rejected(
    monkeypatch: pytest.MonkeyPatch, body: Any
) -> None:
    monkeypatch.setattr(
        "langchain_permit.validator.requests.get", FakeJWKSEndpoint(jwks=body)
    )

    with pytest.raises(ValueError, match="keys"):
        JWTValidator(jwks_url=JWKS_URL).validate(_token())
