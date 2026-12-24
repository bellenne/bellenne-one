"""Numbering, durable NAS staging and recovery. No server credentials on the share."""

import hashlib
import json
import os
import re
import shutil
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from uuid import UUID
from zipfile import ZipFile, ZipInfo
from zoneinfo import ZoneInfo

import pywintypes
import win32con
import win32file

from .index import linked
from .render import named_files

MARKER = ".designer.json"


def parse_revision_name(name):
    """Same positive number and optional space-separated label as ProofWorker."""
    match = re.fullmatch(r"(\d+)(?:\s+.+)?", name.strip())
    if match and int(match[1]) > 0:
        return int(match[1])
    return None


def exists(path):
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    if linked(info):
        raise OSError("Reparse point in output")
    return True


MONTHS = (
    "Январь",
    "Февраль",
    "Март",
    "Апрель",
    "Май",
    "Июнь",
    "Июль",
    "Август",
    "Сентябрь",
    "Октябрь",
    "Ноябрь",
    "Декабрь",
)
MONTH_NAME = re.compile(r"(?:" + "|".join(MONTHS) + r") [0-9]{4}", re.IGNORECASE)


def month_folder(timestamp):
    local = datetime.fromtimestamp(timestamp, ZoneInfo("Europe/Moscow"))
    return f"{MONTHS[local.month - 1]} {local.year}"


def next_numbers(order, history_root=None):
    # Previous months and pre-upgrade orders can also contain manual layouts.
    revision, number = local_numbers(order)
    if history_root is not None:
        previous = [history_root / order.name]
        for folder in history_root.iterdir():
            if (
                folder != order.parent
                and MONTH_NAME.fullmatch(folder.name)
                and exists(folder)
                and folder.is_dir()
            ):
                previous.append(folder / order.name)
        for directory in previous:
            prior_revision, prior_number = local_numbers(directory)
            revision = max(revision, prior_revision)
            number = max(number, prior_number)
    return revision, number


def local_numbers(order):
    revision = number = 0
    if exists(order):
        for folder in order.iterdir():
            value = parse_revision_name(folder.name)
            if not value or not exists(folder) or not folder.is_dir():
                continue
            revision = max(revision, value)
            originals = folder / "Исходник"
            if not exists(originals):
                continue
            for file in originals.iterdir():
                match = re.match(r"^Макет\s+(\d+)(?!\d)", file.stem.strip(), re.IGNORECASE)
                if match and exists(file) and file.is_file():
                    number = max(number, int(match[1]))
    return revision + 1, number + 1


@contextmanager
def order_lock(order):
    order.mkdir(exist_ok=True)
    if not exists(order):
        raise OSError("Missing order directory")
    lock = order / ".designer.lock"
    try:
        handle = win32file.CreateFile(
            str(lock),
            win32con.GENERIC_READ | win32con.GENERIC_WRITE,
            0,
            None,
            win32con.CREATE_NEW,
            win32con.FILE_FLAG_DELETE_ON_CLOSE,
            None,
        )
    except pywintypes.error as exc:
        raise OSError("Order lock unavailable") from exc
    try:
        yield
    finally:
        handle.Close()


def sha(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def manifest(work, order, items, results, history_root=None):
    folder, number = next_numbers(order, history_root)
    rows = []
    for item, result in zip(items, results, strict=True):
        pos = item["position"]
        row = {"position": pos, "reason": result["reason"]}
        if not row["reason"]:
            files = named_files(work / str(pos), item, number)
            row.update(
                number=number,
                files={key: sha(path) for key, path in files.items()},
                metrics=result["metrics"],
            )
            number += 1
        rows.append(row)
    return {"folder": folder, "items": rows}


def entries(data):
    for row in data["items"]:
        for name, digest in row.get("files", {}).items():
            yield row["position"], name, digest


def marker(data):
    return json.dumps(data, sort_keys=True, ensure_ascii=False, allow_nan=False).encode()


def inspect_folder(directory, data, *, complete):
    # Only the encrypted local record supplies filenames. Never follow NAS metadata.
    if not exists(directory):
        return False
    for part in ("Исходник", "Превью"):
        if not exists(directory / part):
            return False
    stamp = directory / MARKER
    if not exists(stamp) or stamp.read_bytes() != marker(data):
        return False
    expected = {MARKER, "Исходник", "Превью"}
    for _, name, digest in entries(data):
        file = directory / name
        if not exists(file) or sha(file) != digest:
            return False
        expected.add(name)
    if complete:
        actual = {p.relative_to(directory).as_posix() for p in directory.rglob("*")}
        if actual != expected:
            return False
    return True


def locations(order, data):
    return order / (".designer-" + str(UUID(data["publication_id"]))), order / str(data["folder"])


def evidence(order, data, history_root=None):
    if history_root is not None:
        exists(order.parent)  # Reject a linked month before inspecting recovery files.
    if not exists(order):
        return "verified_absent" if exists(history_root or order.parent) else "uncertain"
    staging, target = locations(order, data)
    if exists(target):
        if not exists(staging) and inspect_folder(target, data, complete=False):
            return "verified_published"
    elif not exists(staging) and next_numbers(order, history_root)[0] == data["folder"]:
        return "verified_absent"
    elif inspect_folder(staging, data, complete=True):
        return "verified_staging"
    return "uncertain"


def durable_copy(source, target, digest):
    if exists(target):
        if sha(target) != digest:
            raise OSError("Staging checksum mismatch")
        return
    part = target.with_suffix(target.suffix + ".part")
    if exists(part):
        # Only the private staging file for this publication may be discarded.
        part.unlink()
    with part.open("xb") as dest:
        if isinstance(source, bytes):
            dest.write(source)
        else:
            with source.open("rb") as stream:
                shutil.copyfileobj(stream, dest, 1024 * 1024)
        dest.flush()
        os.fsync(dest.fileno())
    part.rename(target)


def publish(work, order, data, check_lease, history_root=None):
    staging, target = locations(order, data)
    check_lease()
    if history_root is not None:
        order.parent.mkdir(exist_ok=True)
        if not exists(order.parent):
            raise OSError("Monthly directory unavailable")
    with order_lock(order):
        if exists(target):
            if evidence(order, data, history_root) == "verified_published":
                return target
            raise OSError("Revision already occupied")
        expected = (data["folder"], next(row["number"] for row in data["items"] if "number" in row))
        if next_numbers(order, history_root) != expected:
            raise OSError("Manual numbering changed")
        if not exists(staging):
            staging.mkdir()
        for name in ("Исходник", "Превью"):
            if not exists(staging / name):
                (staging / name).mkdir()
        for position, name, digest in entries(data):
            local = (
                work / str(position) / ("layout.tiff" if name.startswith("Исходник/") else Path(name).name)
            )
            durable_copy(local, staging / name, digest)
        stamp = marker(data)
        durable_copy(stamp, staging / MARKER, hashlib.sha256(stamp).hexdigest())
        if not inspect_folder(staging, data, complete=True):
            raise OSError("Incomplete staging")
        check_lease()
        if next_numbers(order, history_root) != expected:
            raise OSError("Manual numbering changed")
        # On Windows rename fails if the destination appeared in the meantime.
        staging.rename(target)
    return target


def archive(target, data, path):
    if any(row["reason"] for row in data["items"]):
        raise ValueError("Partial publication")
    with ZipFile(path, "w") as archive:
        for _, name, digest in entries(data):
            if name.startswith("Превью/"):
                content = (target / name).read_bytes()
                if hashlib.sha256(content).hexdigest() != digest:
                    raise OSError("Changed preview")
                # Fixed entry timestamp keeps the upload identical across retries.
                archive.writestr(ZipInfo(Path(name).name), content)
