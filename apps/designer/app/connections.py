import hashlib
import os
from pathlib import PurePosixPath
from types import SimpleNamespace
from urllib.parse import urlsplit

from cryptography.fernet import Fernet
from fastapi import HTTPException
from pydantic import SecretStr

from apps.proof.app.amocrm import AmoClient, AmoIntegrationConfiguration
from apps.proof.app.services import post_mattermost_message
from apps.proof.app.yandex_disk import YANDEX_DISK_API_URL, YandexDiskClient, disk_path

from .contracts import Contract

KEYS = {
    "amo": "DESIGNER_AMO_TOKEN_ENCRYPTED",
    "disk": "DESIGNER_DISK_TOKEN_ENCRYPTED",
    "work": "DESIGNER_WORK_WEBHOOK_ENCRYPTED",
    "technical": "DESIGNER_TECH_WEBHOOK_ENCRYPTED",
}


class Credentials(Contract):
    amo: SecretStr | None = None
    disk: SecretStr | None = None
    technical: SecretStr | None = None
    work: SecretStr | None = None


def save_credentials(database, values):
    try:
        cipher = Fernet(os.environ["CREDENTIALS_ENCRYPTION_KEY"])
    except (ValueError, KeyError):
        raise HTTPException(503, "Проверьте ключ шифрования One") from None
    with database.transaction() as db:
        for name, value in values.model_dump(exclude_unset=True).items():
            if value is None:
                db.execute("DELETE FROM designer_connections WHERE name=?", (name,))
                continue
            raw = value.get_secret_value().strip()
            if not raw:
                continue
            if name in ("work", "technical"):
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
            db.execute(
                "INSERT OR REPLACE INTO designer_connections VALUES(?,?)",
                (name, cipher.encrypt(raw.encode())),
            )


def secret(database, name):
    encrypted = os.getenv(KEYS[name], "").encode()
    if database:
        with database.transaction(write=False) as db:
            row = db.execute("SELECT encrypted FROM designer_connections WHERE name=?", (name,)).fetchone()
        if row:
            encrypted = row[0]
    if not encrypted:
        raise ValueError("Missing connection")
    return Fernet(os.environ["CREDENTIALS_ENCRYPTION_KEY"]).decrypt(encrypted).decode()


def amo_base():
    return AmoIntegrationConfiguration(api_base_url=os.environ["DESIGNER_AMO_URL"]).api_base_url.rstrip("/")


def amo_client(account, database=None):
    if str(account) != os.getenv("DESIGNER_AMO_ACCOUNT_ID"):
        raise ValueError("Unknown integration")
    return AmoClient(amo_base(), secret(database, "amo"), timeout_seconds=15)


def send_message(database, channel, text):
    post_mattermost_message(
        SimpleNamespace(mattermost_http_timeout_seconds=15), secret(database, channel), "", text
    )


class ArchiveConflict(Exception):
    pass


def disk_archive(database, operation, remote, sha):
    # Reconcile a lost PUT before repeating it. Proof handles the upload URL
    # validation, parent folders, binary transfer and publication.
    with YandexDiskClient(secret(database, "disk"), timeout_seconds=90) as disk:
        response = disk.client.get(
            YANDEX_DISK_API_URL + "/resources",
            headers=disk.headers,
            params={"path": remote, "fields": "sha256,public_url,type"},
        )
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
