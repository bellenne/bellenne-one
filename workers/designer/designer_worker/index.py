import os
import stat
import struct
import time
from datetime import datetime
from pathlib import Path, PureWindowsPath
from zoneinfo import ZoneInfo

from PIL import Image, UnidentifiedImageError

from .names import keys
from .state import dump

MIN_SOURCE_SIDE = 2000
EXTENSIONS = {".jpg", ".jpeg", ".png", ".tif", ".tiff", ".psd"}


class Interrupted(Exception):
    """Stop requested; preserve the active snapshot."""


def unc(value):
    path = PureWindowsPath(value)
    if (
        not path.drive.startswith("\\\\")
        or path.drive.startswith(("\\\\?", "\\\\."))
        or ".." in path.parts
        or any(":" in p for p in path.parts)
    ):
        raise ValueError("Invalid UNC path")
    return Path(value)


def window(config, now):
    local = datetime.fromtimestamp(now, ZoneInfo(config["timezone"]))
    weekday = config["index_weekday"]
    hour = config["index_hour"]
    if weekday not in (5, 6) or hour not in (0, 1, 2, 3, 4, 5, 22, 23):
        raise ValueError("Expected a weekend night")
    end = min(hour + 2, 6 if hour < 6 else 24)
    if local.weekday() == weekday and hour <= local.hour < end:
        return local.date().isoformat()
    return None


def linked(info):
    return stat.S_ISLNK(info.st_mode) or bool(
        getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    )


def walk(root, stop):
    if linked(root.lstat()) or not root.is_dir():
        raise OSError("Unavailable source root")
    pending = [root]
    while pending:
        with os.scandir(pending.pop()) as directory:
            for entry in directory:
                if stop.is_set():
                    raise Interrupted()
                info = entry.stat(follow_symlinks=False)
                if linked(info):
                    continue
                path = Path(entry.path)
                if stat.S_ISDIR(info.st_mode):
                    pending.append(path)
                elif stat.S_ISREG(info.st_mode) and path.suffix.casefold() in EXTENSIONS:
                    yield path, info


def dimensions(path):
    # Header inspection only. A decoder error is local to the file, an I/O failure aborts the scan.
    with path.open("rb") as stream:
        try:
            with Image.open(stream, formats=("JPEG", "PNG", "TIFF", "PSD")) as image:
                if image.format in ("JPEG", "TIFF") and image.getexif().get(274) in (5, 6, 7, 8):
                    return image.size[::-1]
                return image.size
        except Image.DecompressionBombError:
            import pyvips

            try:
                header = pyvips.Image.new_from_file(str(path)).autorot()
                return header.width, header.height
            except pyvips.Error:
                return 0, 0
        except (UnidentifiedImageError, ValueError, SyntaxError, KeyError, IndexError, struct.error):
            return 0, 0
        except OSError as exc:
            if exc.errno is not None or getattr(exc, "winerror", None) is not None:
                raise
            return 0, 0


def refresh(state, root, stop, *, slot=None, commands=(), now=time.time):
    active = state.get("index", {})
    previous = active.get("generation", 0)
    generation = previous + 1
    same_source = active.get("root") == str(root)
    with state.open(True) as db:
        db.execute("DELETE FROM files WHERE generation<>?", (previous,))
    count = bad = changed = 0
    batch = []

    def flush():
        with state.open(True) as db:
            db.executemany("INSERT INTO files VALUES(?,?,?,?,?,?,?,?,?)", batch)
        batch.clear()
        state.put(scanned=count)

    with state.open() as db:
        for path, info in walk(root, stop):
            relative = path.relative_to(root).as_posix()
            cached = None
            if same_source:
                cached = db.execute(
                    """SELECT width,height,stem,sku,title FROM files
                    WHERE generation=? AND relative=? AND size=? AND mtime=?""",
                    (previous, relative, info.st_size, info.st_mtime_ns),
                ).fetchone()
            if cached:
                metadata = tuple(cached)
            else:
                metadata = (*dimensions(path), *keys(path.stem))
                changed += 1
            count += 1
            bad += int(not metadata[0])
            batch.append((generation, relative, info.st_size, info.st_mtime_ns, *metadata))
            if len(batch) >= 500:
                flush()
    flush()
    if stop.is_set():
        raise Interrupted()
    # A disconnected share can appear as an empty directory on SMB.
    if same_source and active["count"] and not count:
        raise OSError("Unexpected empty share")
    root.stat()
    index = {
        "root": str(root),
        "generation": generation,
        "count": count,
        "bad": bad,
        "changed": changed,
        "updated": int(now()),
        "slot": slot or (active.get("slot") if same_source else None),
    }
    with state.open(True) as db:
        db.execute("INSERT OR REPLACE INTO settings VALUES('index',?)", (dump(index),))
        db.executemany("UPDATE commands SET status='done' WHERE id=?", [(c,) for c in commands])
        db.execute("DELETE FROM commands WHERE id='local' AND status='done'")
        db.execute("DELETE FROM files WHERE generation<>?", (generation,))
    state.event("index_ready", str(count))
    return index
