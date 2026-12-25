"""Checks OAuth access tokens. Breakwater is the resource server; Keycloak or another server issues them."""

import asyncio
import logging
import time
from dataclasses import dataclass
from typing import Any

import aiohttp
import jwt

log = logging.getLogger("breakwater.oauth")

# Asymmetric only. Accepting HS256 would let anyone sign tokens with the public key.
ALGORITHMS = ["RS256", "PS256", "ES256", "EdDSA"]
REFRESH_SECONDS = 600
MIN_REFRESH_SECONDS = 10  # tokens with made-up key ids must not make us hammer the issuer
LEEWAY_SECONDS = 10


class InvalidToken(Exception):
    pass


class KeysUnavailable(Exception):
    """The issuer's keys were never fetched. Not the caller's fault."""


@dataclass(frozen=True)
class Caller:
    tenant: str
    subject: str
    scopes: frozenset[str]


class TokenVerifier:
    def __init__(self, issuer: str, audience: str, jwks_url: str, tenant_claim: str) -> None:
        self._issuer, self._audience, self._jwks_url = issuer, audience, jwks_url
        self._tenant_claim = tenant_claim
        self._keys: dict[str, jwt.PyJWK] = {}
        self._fetched = self._tried = float("-inf")
        self._lock = asyncio.Lock()

    async def verify(self, token: str) -> Caller:
        try:
            kid = jwt.get_unverified_header(token).get("kid")
        except jwt.PyJWTError as e:
            raise InvalidToken("not a JWT") from e
        if not isinstance(kid, str):
            raise InvalidToken("the token names no key")
        key = await self._key(kid)
        try:
            claims: dict[str, Any] = jwt.decode(
                token, key, algorithms=ALGORITHMS, audience=self._audience, issuer=self._issuer,
                leeway=LEEWAY_SECONDS, options={"require": ["exp", "iss", "aud", "sub"]},
            )  # fmt: skip
        except jwt.PyJWTError as e:
            raise InvalidToken(str(e)) from e
        tenant, scope = claims.get(self._tenant_claim), claims.get("scope", "")
        if not isinstance(tenant, str) or not tenant:
            raise InvalidToken(f"the token has no {self._tenant_claim} claim")
        return Caller(tenant, claims["sub"], frozenset(scope.split() if isinstance(scope, str) else ()))

    async def _key(self, kid: str) -> jwt.PyJWK:
        now = time.monotonic()
        if kid not in self._keys or now - self._fetched > REFRESH_SECONDS:
            async with self._lock:
                if time.monotonic() - self._tried > MIN_REFRESH_SECONDS:
                    await self._refresh()
        if not self._keys:
            raise KeysUnavailable
        if kid not in self._keys:
            raise InvalidToken("signed with an unknown key")
        return self._keys[kid]

    async def _refresh(self) -> None:
        self._tried = time.monotonic()
        try:
            async with (
                aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=5)) as http,
                http.get(self._jwks_url, raise_for_status=True) as r,
            ):
                body = await r.json(content_type=None)
            keys = {}
            for k in body["keys"]:
                if k.get("use", "sig") == "sig" and k.get("kty") in ("RSA", "EC", "OKP") and "kid" in k:
                    keys[k["kid"]] = jwt.PyJWK(k)
            self._keys, self._fetched = keys, self._tried
        except (aiohttp.ClientError, TimeoutError, ValueError, KeyError, jwt.PyJWTError) as e:
            log.warning("cannot fetch the issuer's keys, keeping the old ones: %r", e)
