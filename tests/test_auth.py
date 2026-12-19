"""Token verification, prod safety rails and the JWKS (RS256) path."""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from jwt.algorithms import RSAAlgorithm
from pydantic import ValidationError

from app.config import DEV_HS256_SECRET, Settings
from app.security.auth import JwtTokenVerifier, mint_dev_token, principal_from_access_token

from .conftest import make_settings


@pytest.fixture
def hs_settings(tmp_path: Path) -> Settings:
    return make_settings(tmp_path, auth_mode="hs256")


def _token(settings: Settings, key: str | None = None, alg: str = "HS256", **claims: Any) -> str:
    now = int(time.time())
    body: dict[str, Any] = {
        "iss": settings.jwt_issuer,
        "aud": settings.audience,
        "sub": "u1",
        "client_id": "c1",
        "tenant": "acme",
        "scope": "kb:read sql:read",
        "iat": now,
        "exp": now + 300,
    }
    body.update(claims)
    body = {k: v for k, v in body.items() if v is not None}
    return jwt.encode(body, key or settings.dev_hs256_secret.get_secret_value(), algorithm=alg)


async def test_valid_token_maps_to_principal(hs_settings: Settings) -> None:
    access = await JwtTokenVerifier(hs_settings).verify_token(_token(hs_settings))
    assert access is not None
    principal = principal_from_access_token(access)
    assert principal is not None
    assert principal.tenant == "acme" and principal.client_id == "c1"
    assert principal.scopes == frozenset({"kb:read", "sql:read"})
    assert access.resource == hs_settings.audience


@pytest.mark.parametrize(
    "claims",
    [
        {"exp": int(time.time()) - 3600},  # expired (beyond leeway)
        {"aud": "https://some-other-service.example/mcp"},  # token for another resource
        {"iss": "https://evil-issuer.example"},
        {"tenant": None},  # no tenant claim
        {"tenant": "initech"},  # tenant this deployment does not serve
        {"tenant": "../acme"},
        {"sub": None},  # required claim missing
    ],
)
async def test_rejects_bad_claims(hs_settings: Settings, claims: dict[str, Any]) -> None:
    assert await JwtTokenVerifier(hs_settings).verify_token(_token(hs_settings, **claims)) is None


async def test_rejects_wrong_signature(hs_settings: Settings) -> None:
    forged = _token(hs_settings, key="attacker-controlled-secret-attacker-controlled")
    assert await JwtTokenVerifier(hs_settings).verify_token(forged) is None


async def test_rejects_alg_none(hs_settings: Settings) -> None:
    now = int(time.time())
    unsigned = jwt.encode(
        {
            "iss": hs_settings.jwt_issuer,
            "aud": hs_settings.audience,
            "sub": "u",
            "tenant": "acme",
            "iat": now,
            "exp": now + 60,
        },
        key="",
        algorithm="none",
    )
    assert await JwtTokenVerifier(hs_settings).verify_token(unsigned) is None


async def test_rejects_garbage(hs_settings: Settings) -> None:
    assert await JwtTokenVerifier(hs_settings).verify_token("not-a-jwt") is None


async def test_scp_array_claim_is_supported(hs_settings: Settings) -> None:
    access = await JwtTokenVerifier(hs_settings).verify_token(
        _token(hs_settings, scope=None, scp=["kb:read"])
    )
    assert access is not None and access.scopes == ["kb:read"]


async def test_jwks_rs256_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    settings = make_settings(tmp_path, auth_mode="jwks", jwks_url="https://idp.example/.well-known/jwks.json")
    private = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    jwk = json.loads(RSAAlgorithm.to_jwk(private.public_key()))
    jwk.update({"kid": "k1", "use": "sig", "alg": "RS256"})
    monkeypatch.setattr(jwt.PyJWKClient, "fetch_data", lambda self: {"keys": [jwk]})

    now = int(time.time())
    claims = {
        "iss": settings.jwt_issuer,
        "aud": settings.audience,
        "sub": "u1",
        "azp": "claude-desktop",
        "tenant": "globex",
        "scope": "kb:read",
        "iat": now,
        "exp": now + 60,
    }
    token = jwt.encode(claims, private, algorithm="RS256", headers={"kid": "k1"})
    access = await JwtTokenVerifier(settings).verify_token(token)
    assert access is not None and access.client_id == "claude-desktop"

    # An HS256 token signed with the public key must not be accepted (algorithm confusion).
    hs = jwt.encode(claims, "x" * 64, algorithm="HS256", headers={"kid": "k1"})
    assert await JwtTokenVerifier(settings).verify_token(hs) is None


def test_prod_refuses_insecure_auth_modes(tmp_path: Path) -> None:
    with pytest.raises(ValidationError, match="not allowed"):
        make_settings(tmp_path, env="prod", auth_mode="none")
    with pytest.raises(ValidationError, match="development verifier"):
        make_settings(tmp_path, env="prod", auth_mode="hs256")
    with pytest.raises(ValidationError, match="JWKS_URL"):
        make_settings(tmp_path, env="prod", auth_mode="jwks")
    ok = make_settings(tmp_path, env="prod", auth_mode="jwks", jwks_url="https://idp.example/jwks")
    assert ok.dev_hs256_secret.get_secret_value() == DEV_HS256_SECRET  # present but never used


def test_dev_tokens_cannot_be_minted_in_jwks_mode(tmp_path: Path) -> None:
    settings = make_settings(tmp_path, auth_mode="jwks", jwks_url="https://idp.example/jwks")
    with pytest.raises(RuntimeError):
        mint_dev_token(settings, tenant="acme")


async def test_minted_dev_token_round_trips(hs_settings: Settings) -> None:
    token = mint_dev_token(hs_settings, tenant="globex", scopes="kb:read")
    access = await JwtTokenVerifier(hs_settings).verify_token(token)
    assert access is not None and (access.claims or {})["tenant"] == "globex"
