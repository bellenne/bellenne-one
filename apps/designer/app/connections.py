import hashlib
import json
import os
import re
import threading
import time
from pathlib import PurePosixPath
from types import SimpleNamespace
from urllib.parse import urlsplit
from uuid import uuid4

import httpx
from cryptography.fernet import Fernet, InvalidToken
from fastapi import HTTPException
from pydantic import Field, SecretStr

from apps.proof.app.amocrm import AmoClient, AmoIntegrationConfiguration
from apps.proof.app.services import post_mattermost_message
from apps.proof.app.yandex_disk import YANDEX_DISK_API_URL, YandexDiskClient, disk_path

from .contracts import Contract
from .db import digest

KEYS = ("amo", "disk", "work", "technical")


class Credentials(Contract):
    account: str = ""
    amo_url: str = ""
    webhook_secret: SecretStr | None = None
    recovery_key: SecretStr | None = None
    amo: SecretStr | None = None
    disk: SecretStr | None = None
    technical: SecretStr | None = None
    work: SecretStr | None = None
    artifact_limit: int | None = Field(None, strict=True, gt=0, lt=128 * 1024**2)
    unpacked_limit: int | None = Field(None, strict=True, gt=0, lt=2**63)


def initialize_key(database):
    # Serialize first start across processes sharing the same volume.
    path = database.root / "credentials.key"
    with database.transaction():
        if not path.exists():
            fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            with os.fdopen(fd, "wb") as stream:
                stream.write(Fernet.generate_key())
                stream.flush()
                os.fsync(stream.fileno())


def _cipher(database):
    return Fernet((database.root / "credentials.key").read_bytes().strip())


def settings(db):
    return db.execute("SELECT * FROM designer_connection_settings WHERE id=1").fetchone()


def _locked(cipher, encrypted):
    try:
        for value in encrypted.values():
            cipher.extract_timestamp(value)
    except InvalidToken:
        return True
    return False


def status(database):
    with database.transaction(write=False) as db:
        row = settings(db)
        encrypted = dict(db.execute("SELECT name,encrypted FROM designer_connections"))
    return {
        "account": row["account"],
        "amo_url": row["amo_url"],
        "webhook": bool(row["webhook_sha256"]),
        "connected": {name: name in encrypted for name in KEYS},
        "artifact_limit": row["artifact_limit"],
        "unpacked_limit": row["unpacked_limit"],
        "needs_key": _locked(_cipher(database), encrypted),
    }


def _validate_account(account, url):
    if not account and not url:
        return ""
    if not re.fullmatch(r"[1-9][0-9]{0,18}", account) or int(account) >= 2**63:
        raise HTTPException(422, "Укажите числовой ID аккаунта amoCRM")
    try:
        url = AmoIntegrationConfiguration(api_base_url=url).api_base_url.lower()
        if not url or urlsplit(url).port not in (443, None) or "\\" in url:
            raise ValueError
    except ValueError:
        raise HTTPException(422, "Укажите HTTPS-адрес аккаунта amoCRM или Kommo без пути") from None
    return url


def _validate_mattermost(raw):
    try:
        url = urlsplit(raw)
        valid = (
            url.scheme == "https"
            and url.hostname
            and not url.username
            and not url.password
            and "/hooks/" in url.path
            and not url.fragment
        )
    except ValueError:
        valid = False
    if not valid:
        raise HTTPException(422, "Укажите HTTPS-адрес входящего вебхука Mattermost")


def _check_switch(db, previous, account, url, encrypted, changes):
    if (previous["account"], previous["amo_url"]) == (account, url):
        return
    # An unconfigured database may contain work from before the UI migration.
    pending = db.execute("""
        SELECT account_id FROM designer_inbox WHERE state IN ('pending','reading')
        UNION SELECT account_id FROM designer_jobs
        WHERE mode='production' AND state NOT IN ('finished','cancelled')
    """)
    if any(bool(previous["account"]) or str(item[0]) != account for item in pending):
        raise HTTPException(409, "Перед сменой аккаунта завершите обработку входящих событий и заказов")
    if previous["account"] and account:
        if "amo" in encrypted and "amo" not in changes:
            raise HTTPException(422, "При смене аккаунта или адреса замените или удалите токен amoCRM")
        if previous["webhook_sha256"] and "webhook_secret" not in changes:
            raise HTTPException(422, "При смене аккаунта или адреса замените или удалите секрет вебхука")


def save_credentials(database, values):
    data = values.model_dump(exclude_unset=True)
    changes = {}
    for name in (*KEYS, "webhook_secret"):
        if name in data:
            if data[name] is None:
                changes[name] = None
            elif raw := data[name].get_secret_value().strip():
                changes[name] = raw
    with database.transaction() as db:
        current = settings(db)
        account = data.get("account", current["account"]).strip()
        url = _validate_account(account, data.get("amo_url", current["amo_url"]))
        encrypted = dict(db.execute("SELECT name,encrypted FROM designer_connections"))
        _check_switch(db, current, account, url, encrypted, changes)
        if "disk" in changes:
            if changes["disk"]:
                try:
                    validate_disk_token(changes["disk"])
                except DiskAccessError as exc:
                    raise HTTPException(422, str(exc)) from None
            changes["disk_oauth"] = None
            db.execute("DELETE FROM designer_disk_authorizations")
        if not account and current["account"]:
            changes.update(amo=None, webhook_secret=None)
        if not account and (changes.get("amo") or changes.get("webhook_secret")):
            raise HTTPException(422, "Укажите ID и адрес аккаунта amoCRM")

        webhook = current["webhook_sha256"]
        if "webhook_secret" in changes:
            raw = changes.pop("webhook_secret")
            if raw and not re.fullmatch(r"[a-zA-Z0-9_-]{1,160}", raw):
                raise HTTPException(
                    422, "Сгенерируйте секрет вебхука или используйте латиницу, цифры, - и _"
                )
            webhook = digest(raw) if raw else ""

        cipher = _cipher(database)
        retained = {k: v for k, v in encrypted.items() if k not in changes}
        if _locked(cipher, retained) and (values.recovery_key or changes):
            # Validate all retained credentials before committing any replacement.
            if not values.recovery_key:
                raise HTTPException(409, "Для восстановления подключений укажите прежний ключ шифрования")
            try:
                previous = Fernet(values.recovery_key.get_secret_value().strip().encode())
                restored = [(cipher.encrypt(previous.decrypt(v)), k) for k, v in retained.items()]
            except (InvalidToken, ValueError):
                raise HTTPException(422, "Прежний ключ не подходит к сохранённым подключениям") from None
            db.executemany("UPDATE designer_connections SET encrypted=? WHERE name=?", restored)
        for name, raw in changes.items():
            if raw is None:
                db.execute("DELETE FROM designer_connections WHERE name=?", (name,))
                continue
            if name in ("work", "technical"):
                _validate_mattermost(raw)
            db.execute(
                "INSERT OR REPLACE INTO designer_connections VALUES(?,?)",
                (name, cipher.encrypt(raw.encode())),
            )
        db.execute(
            """UPDATE designer_connection_settings SET account=?, amo_url=?, webhook_sha256=?,
               artifact_limit=COALESCE(?,artifact_limit), unpacked_limit=COALESCE(?,unpacked_limit)
               WHERE id=1""",
            (account, url, webhook, values.artifact_limit, values.unpacked_limit),
        )


def _secret(database, db, name):
    row = db.execute("SELECT encrypted FROM designer_connections WHERE name=?", (name,)).fetchone()
    if not row:
        raise ValueError("Missing connection")
    return _cipher(database).decrypt(row[0]).decode()


def secret(database, name):
    with database.transaction(write=False) as db:
        return _secret(database, db, name)


def amo_client(account, database):
    with database.transaction(write=False) as db:
        row = settings(db)
        if str(account) != row["account"]:
            raise ValueError("Unknown integration")
        token = _secret(database, db, "amo")
    return AmoClient(row["amo_url"], token, timeout_seconds=15)


def send_message(database, channel, text):
    post_mattermost_message(
        SimpleNamespace(mattermost_http_timeout_seconds=15), secret(database, channel), "", text
    )


class DiskAccessError(Exception):
    """The message is a controlled, user-facing reason without provider data."""


def validate_disk_token(token):
    if re.fullmatch(r"[a-fA-F0-9]{32}", token):
        raise DiskAccessError("Для Client ID нажмите «Подключить через Яндекс». Здесь нужен OAuth-токен.")
    if not token or not token.isascii() or not token.isprintable() or any(c.isspace() for c in token):
        raise DiskAccessError("Укажите OAuth-токен Яндекс Диска без пробелов.")


def check_disk(token):
    validate_disk_token(token)
    try:
        with YandexDiskClient(token, timeout_seconds=15) as disk:
            # Request metadata and a single-use upload URL. No file is written.
            resources = YANDEX_DISK_API_URL + "/resources"
            disk.client.get(
                resources, headers=disk.headers, params={"path": "disk:/", "fields": "type"}
            ).raise_for_status()
            disk.client.get(
                resources + "/upload",
                headers=disk.headers,
                params={"path": f"disk:/.designer-check-{uuid4().hex}.zip", "overwrite": "false"},
            ).raise_for_status()
    except (RuntimeError, httpx.HTTPError, ValueError) as exc:
        raise DiskAccessError(disk_reason(exc)) from exc


def disk_reason(exc):
    if isinstance(exc, DiskAccessError):
        return str(exc)
    if isinstance(exc, httpx.HTTPStatusError):
        status = exc.response.status_code
    elif isinstance(exc, httpx.TimeoutException):
        return "Яндекс Диск не ответил вовремя. Проверьте соединение."
    else:
        match = re.match(r"Яндекс.Диск: [^:]+? HTTP ([0-9]{3})", str(exc))
        status = int(match[1]) if match else None
    reasons = {
        401: "Яндекс Диск отклонил токен (HTTP 401). Подключите аккаунт заново.",
        403: "Яндекс Диск запретил операцию (HTTP 403). Проверьте права на чтение и запись.",
        409: "Конфликт пути на Яндекс Диске (HTTP 409). Проверьте папку заказа.",
        429: "Яндекс Диск ограничил частоту запросов (HTTP 429).",
        507: "На Яндекс Диске закончилось место (HTTP 507).",
    }
    if status:
        return reasons.get(status, f"Яндекс Диск вернул HTTP {status}.")
    return "Проверьте доступ сервера к Яндекс Диску и настройки подключения."


def exchange_disk_token(credentials, **params):
    try:
        response = httpx.post(
            "https://oauth.yandex.ru/token",
            data={
                "client_id": credentials["client_id"],
                "client_secret": credentials["client_secret"],
                **params,
            },
            timeout=15,
            follow_redirects=False,
        )
        response.raise_for_status()
        body = response.json()
        token = body["access_token"]
        if not isinstance(token, str) or not token:
            raise ValueError
        validate_disk_token(token)
        expires = int(body.get("expires_in", 0))
        bundle = dict(credentials, expires_at=int(time.time()) + expires if expires else 0)
        if body.get("refresh_token"):
            bundle["refresh_token"] = body["refresh_token"]
        return token, bundle
    except (httpx.HTTPError, KeyError, TypeError, ValueError) as exc:
        raise DiskAccessError(
            "Яндекс не выдал токен. Проверьте Client ID и Client Secret и повторите вход."
        ) from exc


def store_disk(db, database, token, bundle):
    cipher = _cipher(database)
    for name, value in (("disk", token), ("disk_oauth", json.dumps(bundle))):
        db.execute(
            "INSERT OR REPLACE INTO designer_connections VALUES(?,?)",
            (name, cipher.encrypt(value.encode())),
        )


_disk_lock = threading.Lock()


def disk_token(database):
    # The delivery loop and UI check may need a refresh at the same time.
    with _disk_lock:
        with database.transaction(write=False) as db:
            row = db.execute("SELECT encrypted FROM designer_connections WHERE name='disk_oauth'").fetchone()
            try:
                current = _secret(database, db, "disk")
                bundle = json.loads(_cipher(database).decrypt(row[0])) if row else {}
            except (InvalidToken, ValueError) as exc:
                raise DiskAccessError("Подключите Яндекс Диск в настройках Автодизайна.") from exc
        expires = bundle.get("expires_at")
        if not expires or expires > time.time() + 300 or not bundle.get("refresh_token"):
            return current
        token, updated = exchange_disk_token(
            bundle, grant_type="refresh_token", refresh_token=bundle["refresh_token"]
        )
        with database.transaction() as db:
            latest = db.execute(
                "SELECT encrypted FROM designer_connections WHERE name='disk_oauth'"
            ).fetchone()
            if not latest or latest[0] != row[0]:
                raise DiskAccessError("Подключение Яндекс Диска изменилось. Повторите операцию.")
            store_disk(db, database, token, updated)
        return token


class ArchiveConflict(Exception):
    pass


def disk_archive(database, operation, remote, sha, *, legacy=None):
    # Reconcile a lost PUT before repeating it. Proof handles the upload URL
    # validation, parent folders, binary transfer and publication.
    with YandexDiskClient(disk_token(database), timeout_seconds=90) as disk:

        def metadata(path):
            return disk.client.get(
                YANDEX_DISK_API_URL + "/resources",
                headers=disk.headers,
                params={"path": path, "fields": "sha256,public_url,type"},
            )

        response = metadata(remote)
        if legacy and response.status_code == 404:
            response = metadata(legacy)
            if response.status_code != 404:
                remote = legacy
        if response.status_code == 404:
            if operation != "upload_zip":
                raise RuntimeError("Archive not visible")
            path = database.root / "artifacts" / sha
            with path.open("rb") as stream:
                if hashlib.file_digest(stream, "sha256").hexdigest() != sha:
                    raise ArchiveConflict
                stream.seek(0)
                parent = PurePosixPath(remote.removeprefix("disk:/")).parent
                disk.ensure_folder(disk_path(str(parent)))
                disk.upload(remote, stream, overwrite=False)
            return {"path": remote, "sha256": sha}
        response.raise_for_status()
        meta = response.json()
        if not meta.get("sha256"):
            raise RuntimeError("Missing remote checksum")
        if meta["sha256"].lower() != sha:
            raise ArchiveConflict
        if operation == "upload_zip":
            return {"path": remote, "sha256": sha}
        url = meta.get("public_url") or disk.publish(remote)
        if not isinstance(url, str) or not url.startswith("https://") or any(c.isspace() for c in url):
            raise RuntimeError("Invalid public URL")
        return {"path": remote, "url": url}
