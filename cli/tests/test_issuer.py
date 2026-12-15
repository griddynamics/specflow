from __future__ import annotations

from pathlib import Path

import jwt
import pytest

from graphico_cli import issuer, paths


def test_keys_have_private_mode_and_public_documents(home: Path) -> None:
    assert issuer.ensure_keys() is True
    assert issuer.ensure_keys() is False  # kept on the second run
    assert paths.private_key_path().stat().st_mode & 0o777 == 0o600
    assert issuer.key_mode_ok() is True
    assert (paths.public_dir() / "jwks.json").is_file()
    discovery = (paths.public_dir() / ".well-known" / "openid-configuration").read_text()
    assert issuer.JWKS_URL in discovery


def test_token_round_trips_against_the_published_jwks(home: Path) -> None:
    issuer.ensure_keys()
    token = issuer.mint_token("mcp", user_id="u-1", email="me@example.com", now=1_000_000)
    jwks = jwt.PyJWKSet.from_json((paths.public_dir() / "jwks.json").read_text())
    header = jwt.get_unverified_header(token)
    key = next(k for k in jwks.keys if k.key_id == header["kid"])
    claims = jwt.decode(token, key, algorithms=["RS256"], audience=issuer.MCP_URL, options={"verify_exp": False})
    assert header["alg"] == "RS256"
    assert claims["iss"] == issuer.ISSUER_URL
    assert claims["sub"] == "u-1"
    assert claims["email"] == "me@example.com"
    assert claims["email_verified"] is True
    assert claims["azp"] == issuer.MCP_CLIENT_ID
    assert claims["exp"] - claims["iat"] == 3600


def test_api_audience_and_client(home: Path) -> None:
    issuer.ensure_keys()
    token = issuer.mint_token("api", user_id="u", email="a@b.co")
    claims = jwt.decode(token, options={"verify_signature": False})
    assert (claims["aud"], claims["azp"]) == (issuer.API_AUDIENCE, issuer.API_CLIENT_ID)


def test_mint_without_key_and_unknown_audience(home: Path) -> None:
    with pytest.raises(issuer.KeysMissingError):
        issuer.mint_token("api", user_id="u", email="a@b.co")
    with pytest.raises(ValueError, match="unknown audience"):
        issuer.audience_for("web")
