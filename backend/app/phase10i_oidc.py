"""Minimal in-network OIDC provider for the disposable integration stack."""

from __future__ import annotations

import base64
import os
import secrets
import time
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlsplit, urlunsplit

from authlib.jose import JsonWebKey, jwt
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse, RedirectResponse

ISSUER = "http://phase10i-oidc:9000"
CLIENT_ID = "phase10i-private-integration"
CALLBACK = "http://phase10i-api:8000/api/v1/auth/callback"
SUBJECT = "phase10i-test-engineer"
EMAIL = "phase10i-engineer@example.test"
KEY_ID = "phase10i-ephemeral"
_codes: dict[str, dict[str, str]] = {}
_access_tokens: dict[str, bool] = {}
_private_pem = rsa.generate_private_key(
    public_exponent=65537,
    key_size=2048,
).private_bytes(
    serialization.Encoding.PEM,
    serialization.PrivateFormat.PKCS8,
    serialization.NoEncryption(),
)
_signing_key = JsonWebKey.import_key(_private_pem, {"kid": KEY_ID})
app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)


@app.get("/.well-known/openid-configuration")
def discovery() -> dict[str, object]:
    return {
        "issuer": ISSUER,
        "authorization_endpoint": f"{ISSUER}/authorize",
        "token_endpoint": f"{ISSUER}/token",
        "userinfo_endpoint": f"{ISSUER}/userinfo",
        "jwks_uri": f"{ISSUER}/jwks",
        "response_types_supported": ["code"],
        "subject_types_supported": ["public"],
        "id_token_signing_alg_values_supported": ["RS256"],
        "scopes_supported": ["openid", "profile", "email"],
        "token_endpoint_auth_methods_supported": ["client_secret_basic"],
    }


@app.get("/jwks")
def jwks() -> dict[str, list[dict[str, str]]]:
    public_key = _signing_key.as_dict(is_private=False)
    public_key["use"] = "sig"
    public_key["alg"] = "RS256"
    return {"keys": [public_key]}


@app.get("/authorize")
def authorize(request: Request) -> RedirectResponse:
    query = request.query_params
    if (
        query.get("client_id") != CLIENT_ID
        or query.get("redirect_uri") != CALLBACK
        or query.get("response_type") != "code"
        or "openid" not in query.get("scope", "").split()
        or not query.get("state")
        or not query.get("nonce")
    ):
        raise HTTPException(status_code=400, detail="invalid_request")
    code = secrets.token_urlsafe(32)
    _codes[code] = {"nonce": query["nonce"], "redirect_uri": CALLBACK}
    callback = urlsplit(CALLBACK)
    params = {"code": code, "state": query["state"]}
    return RedirectResponse(
        urlunsplit(
            (callback.scheme, callback.netloc, callback.path, urlencode(params), callback.fragment)
        ),
        status_code=302,
    )


@app.post("/token")
async def token(request: Request) -> JSONResponse:
    expected_secret = _read_client_secret()
    authorization = request.headers.get("authorization", "")
    try:
        scheme, encoded = authorization.split(" ", 1)
        client_id, client_secret = base64.b64decode(encoded).decode("ascii").split(":", 1)
    except (ValueError, UnicodeError):
        raise HTTPException(status_code=401, detail="invalid_client") from None
    if (
        scheme.casefold() != "basic"
        or client_id != CLIENT_ID
        or not secrets.compare_digest(client_secret, expected_secret)
    ):
        raise HTTPException(status_code=401, detail="invalid_client")

    fields = parse_qs((await request.body()).decode("ascii"), strict_parsing=True)
    if (
        fields.get("grant_type") != ["authorization_code"]
        or fields.get("redirect_uri") != [CALLBACK]
        or len(fields.get("code", [])) != 1
    ):
        raise HTTPException(status_code=400, detail="invalid_grant")
    code = fields["code"][0]
    bound = _codes.pop(code, None)
    if bound is None or bound.get("redirect_uri") != CALLBACK:
        raise HTTPException(status_code=400, detail="invalid_grant")

    now = int(time.time())
    access_token = secrets.token_urlsafe(32)
    _access_tokens[access_token] = True
    claims = {
        "iss": ISSUER,
        "sub": SUBJECT,
        "aud": CLIENT_ID,
        "iat": now,
        "exp": now + 300,
        "nonce": bound["nonce"],
        "email": EMAIL,
        "email_verified": True,
        "name": "Phase 10I Integration Engineer",
        "roles": ["engineer", "approver", "viewer"],
        "groups": ["phase10i-testers"],
    }
    signed = jwt.encode({"alg": "RS256", "kid": KEY_ID}, claims, _signing_key)
    return JSONResponse(
        {
            "access_token": access_token,
            "token_type": "Bearer",
            "expires_in": 300,
            "id_token": signed.decode("ascii"),
        }
    )


@app.get("/userinfo")
def userinfo(request: Request) -> dict[str, object]:
    scheme, _, access_token = request.headers.get("authorization", "").partition(" ")
    if scheme.casefold() != "bearer" or not _access_tokens.pop(access_token, False):
        raise HTTPException(status_code=401, detail="invalid_token")
    return {
        "sub": SUBJECT,
        "iss": ISSUER,
        "email": EMAIL,
        "email_verified": True,
        "name": "Phase 10I Integration Engineer",
        "roles": ["engineer", "approver", "viewer"],
        "groups": ["phase10i-testers"],
    }


def _read_client_secret() -> str:
    path = os.environ.get("SCHEMAPILOT_PHASE10I_OIDC_SECRET_FILE", "")
    try:
        secret = Path(path).read_text(encoding="ascii")
    except (OSError, UnicodeError):
        raise HTTPException(status_code=503, detail="provider_unavailable") from None
    if not secret or "\n" in secret or "\r" in secret or len(secret) > 1024:
        raise HTTPException(status_code=503, detail="provider_unavailable")
    return secret
