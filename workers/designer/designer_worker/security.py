import os
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import urlsplit


def directory():
    return Path(os.environ["ProgramData"]) / "Bellenne" / "DesignerWorker"


def protect(data):
    import win32crypt

    # Machine scope allows setup by an administrator and use by a different service account.
    # The containing directory must have a restricted Windows ACL.
    return win32crypt.CryptProtectData(data, "BellenneDesigner", None, None, None, 5)


def unprotect(data):
    import win32crypt

    return win32crypt.CryptUnprotectData(data, None, None, None, 1)[1]


def api_url(url):
    parsed = urlsplit(url)
    if (
        parsed.scheme != "https"
        or not parsed.hostname
        or parsed.username
        or parsed.password
        or parsed.query
        or parsed.fragment
        or parsed.path.rstrip("/") not in ("", "/designer", "/designer/api/v1")
    ):
        raise ValueError("Укажите HTTPS-адрес BellenneOne без параметров")
    return "https://" + parsed.netloc + "/designer/api/v1/"


@contextmanager
def exclusive(directory):
    import msvcrt

    with (directory / "worker.lock").open("a+b") as lock:
        lock.seek(0)
        try:
            msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError as exc:
            raise RuntimeError("Служба уже запущена") from exc
        try:
            yield
        finally:
            lock.seek(0)
            msvcrt.locking(lock.fileno(), msvcrt.LK_UNLCK, 1)
