import hashlib
import json
import os
import stat
import tempfile
import zlib
from contextlib import contextmanager
from pathlib import Path
from zipfile import BadZipFile, ZipFile

from fastapi import HTTPException
from PIL import Image, UnidentifiedImageError

from .contracts import component
from .db import encode
from .queue import conflict


def image_type(stream, allowed, pixel_limit):
    try:
        with Image.open(stream) as img:
            if img.format not in allowed or img.width * img.height > pixel_limit:
                raise ValueError()
            img.load()
    except (OSError, ValueError, SyntaxError, Image.DecompressionBombError, UnidentifiedImageError):
        raise HTTPException(422, "Invalid image") from None


def archive_entries(path, limit, expected_count):
    result = {}
    try:
        with ZipFile(path) as archive:
            files = archive.infolist()
            if len(files) != expected_count or sum(f.file_size for f in files) > limit:
                raise ValueError()
            seen = set()
            for entry in files:
                name = component(entry.filename)
                if (
                    entry.orig_filename != name
                    or not name.lower().endswith(".jpg")
                    or name.casefold() in seen
                    or stat.S_ISLNK(entry.external_attr >> 16)
                    or entry.flag_bits & 1
                ):
                    raise ValueError()
                seen.add(name.casefold())
                with archive.open(entry) as stream:
                    image_type(stream, {"JPEG"}, 40_000_000)
                with archive.open(entry) as stream:
                    result[name] = hashlib.file_digest(stream, "sha256").hexdigest()
    except (ValueError, BadZipFile, OSError, RuntimeError, EOFError, NotImplementedError, zlib.error):
        raise HTTPException(422, "Invalid client archive") from None
    return result


@contextmanager
def stage(root, stream, size, sha, limit):
    if size > limit:
        raise HTTPException(413, "Artifact too large")
    folder = root / "artifacts"
    folder.mkdir(exist_ok=True)
    path = None
    try:
        count, checksum = 0, hashlib.sha256()
        with tempfile.NamedTemporaryFile(dir=folder, delete=False) as temp:
            path = Path(temp.name)
            while block := stream.read(256 * 1024):
                count += len(block)
                if count > limit:
                    raise HTTPException(413, "Artifact too large")
                temp.write(block)
                checksum.update(block)
        if count != size or checksum.hexdigest() != sha:
            raise HTTPException(422, "Artifact length or hash mismatch")
        yield path
    finally:
        if path is not None:
            path.unlink(missing_ok=True)


def authorize(db, job, role, position):
    if role == "preview_zip":
        pub = db.execute("SELECT * FROM designer_publications WHERE job_id=?", (job["id"],)).fetchone()
        if (
            job["mode"] != "production"
            or not pub
            or position is not None
            or any(i["reason"] for i in json.loads(pub["plan"]))
        ):
            conflict("ZIP requires a complete production publication")
        layouts = db.execute("SELECT layout FROM designer_job_items WHERE job_id=?", (job["id"],))
        return pub["id"], sum(2 + int(json.loads(i[0])["panel_markup"]) for i in layouts)
    if not db.execute(
        "SELECT 1 FROM designer_job_items WHERE job_id=? AND position=?", (job["id"], position)
    ).fetchone():
        raise HTTPException(422, "Diagnostic requires a valid position")
    return None, 0


def accept(db, job, role, position, sha, size, path, entries):
    pub, _ = authorize(db, job, role, position)
    if pub:
        previous = db.execute(
            "SELECT id,sha256 FROM designer_artifacts WHERE publication_id=? AND role='preview_zip'", (pub,)
        ).fetchone()
        if previous:
            # A recovered writer can have a new generation after a lost upload acknowledgement.
            if previous["sha256"] != sha:
                conflict("Archive already accepted")
            return {"artifact_id": previous["id"], "sha256": sha}
    target = path.parent / sha
    if not target.exists():
        os.replace(path, target)
    artifact = db.execute(
        """INSERT INTO designer_artifacts(job_id,publication_id,position,role,sha256,size,entries)
        VALUES(?,?,?,?,?,?,?)""",
        (job["id"], pub, position, role, sha, size, encode(entries)),
    ).lastrowid
    return {"artifact_id": artifact, "sha256": sha}
