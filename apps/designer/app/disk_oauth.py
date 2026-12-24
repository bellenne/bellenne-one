"""Yandex authorization code flow. The browser only receives the consent URL."""

import base64
import hashlib
import json
import secrets
import time
from urllib.parse import urlencode

from cryptography.fernet import InvalidToken
from fastapi import HTTPException
from pydantic import Field, SecretStr

from . import connections
from .contracts import Contract
from .db import digest, encode


class Application(Contract):
    client_id: str = Field(pattern=r"^[a-zA-Z0-9_-]{1,128}$")
    client_secret: SecretStr = Field(min_length=1, max_length=512)


class TokenCheck(Contract):
    token: SecretStr | None = None


def session(request):
    return digest(
        encode([request.headers["X-Bellenne-User-Id"], request.headers.get("X-Bellenne-Csrf-Token", "")])
    )


def start(database, request, application):
    state = secrets.token_urlsafe(32)
    verifier = secrets.token_urlsafe(48)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
    credentials = {
        "client_id": application.client_id,
        "client_secret": application.client_secret.get_secret_value().strip(),
        "verifier": verifier,
    }
    if not credentials["client_secret"]:
        raise HTTPException(422, "Укажите Client Secret")
    now = int(time.time())
    with database.transaction() as db:
        db.execute("DELETE FROM designer_disk_authorizations WHERE expires_at<=?", (now,))
        db.execute(
            "INSERT OR REPLACE INTO designer_disk_authorizations VALUES(?,?,?,?)",
            (
                digest(state),
                session(request),
                connections._cipher(database).encrypt(encode(credentials).encode()),
                now + 600,
            ),
        )
    params = {
        "response_type": "code",
        "client_id": application.client_id,
        "redirect_uri": f"https://{request.url.netloc}/designer/oauth/yandex",
        "state": state,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
        "force_confirm": "yes",
    }
    return {"url": "https://oauth.yandex.ru/authorize?" + urlencode(params)}


def finish(database, request):
    state = request.query_params.get("state", "")
    code = request.query_params.get("code", "")
    with database.transaction() as db:
        entry = db.execute(
            "DELETE FROM designer_disk_authorizations WHERE state_hash=? AND session_hash=? "
            "AND expires_at>? RETURNING credentials",
            (digest(state), session(request), int(time.time())),
        ).fetchone()
        previous = db.execute("SELECT encrypted FROM designer_connections WHERE name='disk'").fetchone()
    if not entry or not code or len(code) > 128:
        return "cancelled"
    try:
        credentials = json.loads(connections._cipher(database).decrypt(entry[0]))
        verifier = credentials.pop("verifier")
        token, bundle = connections.exchange_disk_token(
            credentials, grant_type="authorization_code", code=code, code_verifier=verifier
        )
        connections.check_disk(token)
    except (InvalidToken, connections.DiskAccessError):
        return "failed"
    with database.transaction() as db:
        latest = db.execute("SELECT encrypted FROM designer_connections WHERE name='disk'").fetchone()
        if latest != previous:
            return "changed"
        connections.store_disk(db, database, token, bundle)
        db.execute("DELETE FROM designer_disk_authorizations")
    return "connected"
