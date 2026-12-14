"""The local token issuer: RS256 key pair, JWKS, discovery document and token minting.

The engine verifies these tokens through its normal OIDC path (issuer, audience, client id, expiry, verified
email); only the key server is different (a busybox container serving ``public/``).
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import time
import uuid
from pathlib import Path
from typing import Final

import jwt
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from graphico_cli import paths

ISSUER_URL: Final = "http://issuer:8080"
JWKS_URL: Final = f"{ISSUER_URL}/jwks.json"
API_AUDIENCE: Final = "graphico-api"
API_CLIENT_ID: Final = "graphico-cli"
MCP_CLIENT_ID: Final = "graphico-mcp"
MCP_URL: Final = "http://localhost:8102/mcp"
API_URL: Final = "http://localhost:8100"
TOKEN_SECONDS: Final = 3600
KEY_BITS: Final = 2048
Audience = str  # "api" | "mcp"


class KeysMissingError(RuntimeError):
    """No private key yet: run ``graphico setup``."""


def audience_for(kind: str) -> tuple[str, str]:
    """(``aud``, client id) of a surface."""

    if kind == "api":
        return API_AUDIENCE, API_CLIENT_ID
    if kind == "mcp":
        return MCP_URL, MCP_CLIENT_ID
    message = f"unknown audience {kind!r}: use api or mcp"
    raise ValueError(message)


def _b64(number: int) -> str:
    raw = number.to_bytes((number.bit_length() + 7) // 8, "big")
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def _load_private(path: Path) -> rsa.RSAPrivateKey:
    key = serialization.load_pem_private_key(path.read_bytes(), password=None)
    if not isinstance(key, rsa.RSAPrivateKey):
        message = "the issuer key is not an RSA key"
        raise TypeError(message)
    return key


def jwk_of(public: rsa.RSAPublicKey) -> dict[str, str]:
    numbers = public.public_numbers()
    core = {"e": _b64(numbers.e), "kty": "RSA", "n": _b64(numbers.n)}
    thumbprint = hashlib.sha256(json.dumps(core, separators=(",", ":"), sort_keys=True).encode()).digest()
    kid = base64.urlsafe_b64encode(thumbprint).rstrip(b"=").decode()
    return {**core, "kid": kid, "use": "sig", "alg": "RS256"}


def _write(path: Path, data: str, mode: int) -> None:
    tmp = path.with_name(path.name + f".tmp.{os.getpid()}")
    tmp.write_text(data, encoding="utf-8")
    tmp.chmod(mode)
    tmp.replace(path)


def ensure_keys() -> bool:
    """Create the key pair, the JWKS and the discovery document when missing; True when a key was created."""

    key_path = paths.private_key_path()
    created = not key_path.is_file()
    key_path.parent.mkdir(parents=True, exist_ok=True)
    key_path.parent.chmod(0o700)
    if created:
        private = rsa.generate_private_key(public_exponent=65537, key_size=KEY_BITS)
        pem = private.private_bytes(
            serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
        )
        _write(key_path, pem.decode(), 0o600)
    write_public()
    return created


def write_public() -> None:
    """(Re)write ``public/jwks.json`` and the static discovery document from the private key."""

    public = paths.public_dir()
    public.mkdir(parents=True, exist_ok=True)
    public.chmod(0o755)
    jwk = jwk_of(_load_private(paths.private_key_path()).public_key())
    _write(public / "jwks.json", json.dumps({"keys": [jwk]}, indent=2) + "\n", 0o644)
    discovery = {
        "issuer": ISSUER_URL,
        "jwks_uri": JWKS_URL,
        "id_token_signing_alg_values_supported": ["RS256"],
        "subject_types_supported": ["public"],
        "response_types_supported": ["token"],
    }
    well_known = public / ".well-known"
    well_known.mkdir(exist_ok=True)
    well_known.chmod(0o755)
    _write(well_known / "openid-configuration", json.dumps(discovery, indent=2) + "\n", 0o644)


def new_user_id() -> str:
    return str(uuid.uuid4())


def mint_token(kind: str, *, user_id: str, email: str, now: float | None = None) -> str:
    """A 1 h RS256 token for the API or MCP surface."""

    key_path = paths.private_key_path()
    if not key_path.is_file():
        message = "no issuer key: run `graphico setup`"
        raise KeysMissingError(message)
    audience, client_id = audience_for(kind)
    issued = int(time.time() if now is None else now)
    claims = {
        "iss": ISSUER_URL,
        "aud": audience,
        "sub": user_id,
        "azp": client_id,
        "email": email,
        "email_verified": True,
        "name": email.split("@", 1)[0],
        "iat": issued,
        "exp": issued + TOKEN_SECONDS,
        "jti": str(uuid.uuid4()),
    }
    kid = jwk_of(_load_private(key_path).public_key())["kid"]
    return jwt.encode(claims, key_path.read_bytes(), algorithm="RS256", headers={"kid": kid})


def key_mode_ok() -> bool | None:
    """None when there is no key; True when only the owner can read it."""

    path = paths.private_key_path()
    if not path.is_file():
        return None
    return (path.stat().st_mode & 0o077) == 0
