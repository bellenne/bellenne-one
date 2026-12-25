import json
import time
from pathlib import PureWindowsPath

from rapidfuzz import fuzz, process

from .composition import Refused, geometry, pixels
from .index import EXTENSIONS, MIN_SOURCE_SIDE, dimensions, linked
from .names import SWAP, keys


def confirm(state, query, relative):
    with state.open(True) as db:
        index = json.loads(db.execute("SELECT value FROM settings WHERE key='index'").fetchone()[0])
        if not db.execute(
            "SELECT 1 FROM files WHERE generation=? AND relative=? AND max(width,height)>=?",
            (index["generation"], relative, MIN_SOURCE_SIDE),
        ).fetchone():
            raise ValueError("Source no longer indexed")
        db.execute(
            "INSERT OR REPLACE INTO aliases VALUES(?,?,?,?)",
            (index["root"], keys(query)[0], relative, int(time.time())),
        )


def fit(w, h, width, height):
    if not w or not h:
        return 0, False, 0
    # Cover keeps this fraction of the source. Stretch incurs the same aspect mismatch.
    sx, sy = max(1, pixels(width)) / w, max(1, pixels(height)) / h
    retained = min(sx, sy) / max(sx, sy)
    return retained, max(sx, sy) <= 1, -max(sx, sy, 1 / sx, 1 / sy)


def suitability(item, config):
    def suitable(w, h):
        try:
            geometry(w, h, item, config)
        except Refused:
            return False
        return True

    return suitable


def ranked(rows, method, width, height, *, reason=None, scores=None, suitable=None):
    def rank(row):
        w, h = row["width"], row["height"]
        score = scores.get(row["relative"], 100) if scores else 100
        return score, suitable(w, h) if suitable else True, fit(w, h, width, height)

    ordered = sorted(rows, key=rank, reverse=True)
    candidates = [
        {"path": r["relative"], "width": r["width"], "height": r["height"], "score": round(rank(r)[0], 2)}
        for r in ordered[:10]
    ]
    if not ordered:
        reason = reason or "source_missing"
    elif not ordered[0]["width"]:
        reason = reason or "source_corrupt"
    elif len(ordered) > 1 and not reason:
        skus = {r["sku"] for r in ordered}
        titles = {r["title"] for r in ordered if r["title"]}
        # An SKU-only filename and a single named design can be variants.
        if len(skus) > 1 or len(titles) > 1 or rank(ordered[0]) == rank(ordered[1]):
            reason = "source_ambiguous"
    return {"method": method, "reason": reason, "candidates": candidates}


def probe_root(root, query, width, height, suitable):
    # Bounded miss check for a newly arrived file. Do not interpret a query as a path.
    name = query.strip()
    if (
        not name
        or len(name) > 240
        or name in (".", "..")
        or PureWindowsPath(name).is_reserved()
        or any(ord(c) < 32 or c in '/\\:*?"<>|' for c in name)
    ):
        return None
    if linked(root.lstat()):
        raise OSError("Unsafe source root")
    rows = []
    for extension in sorted(EXTENSIONS):
        candidate = root / (name + extension)
        try:
            if linked(candidate.lstat()) or not candidate.is_file():
                continue
            w, h = dimensions(candidate)
        except FileNotFoundError:
            continue
        if 0 < max(w, h) < MIN_SOURCE_SIDE:
            continue
        rows.append({"relative": candidate.name, "width": w, "height": h, "sku": "", "title": name})
    root.stat()
    return ranked(rows, "direct", width, height, suitable=suitable) if rows else None


def search(state, query, width=1, height=1, *, verify_root=None, suitable=None):
    result = lookup(state, query, width, height, suitable=suitable)
    if verify_root is not None and (result["reason"] == "source_missing" or result["method"] == "fuzzy"):
        return probe_root(verify_root, query, width, height, suitable) or result
    if verify_root is None or result["reason"]:
        return result
    # Re-check only the selected source. Never walk the full NAS during an order.
    if not available(state, verify_root, result["candidates"][0]):
        return {"method": "none", "reason": "source_missing", "candidates": []}
    return result


def available(state, verify_root, selected):
    target = verify_root / selected["path"]
    if not target.is_relative_to(verify_root) or ".." in target.parts:
        raise OSError("Unsafe source")
    try:
        path = verify_root
        if linked(path.lstat()):
            raise OSError("Reparse point")
        for part in target.relative_to(verify_root).parts:
            path = path / part
            if linked(path.lstat()):
                raise OSError("Reparse point")
        info = target.stat()
    except FileNotFoundError:
        verify_root.stat()
        return False
    with state.open() as db:
        if not db.execute(
            """SELECT 1 FROM files WHERE generation=?
            AND relative=? AND size=? AND mtime=?""",
            (state.get("index")["generation"], selected["path"], info.st_size, info.st_mtime_ns),
        ).fetchone():
            raise OSError("Source changed since indexing")
    return True


def lookup(state, query, width, height, *, suitable=None):
    if not (width > 0 and height > 0):
        raise ValueError("Positive dimensions required")
    with state.open() as db:
        db.execute("BEGIN")
        record = db.execute("SELECT value FROM settings WHERE key='index'").fetchone()
        if not record:
            raise LookupError("Index not ready")
        index = json.loads(record[0])
        generation = index["generation"]

        def find(column, value):
            if not value:
                return []
            # Filter before exact-name precedence. Keep 0 × 0 for corrupt-file diagnostics.
            return db.execute(
                f"""SELECT * FROM files WHERE generation=? AND {column}=?
                AND (max(width,height)>=? OR (width=0 AND height=0)) ORDER BY relative""",
                (generation, value, MIN_SOURCE_SIDE),
            ).fetchall()

        stem, sku, title = keys(query)
        if not stem:
            return ranked([], "none", width, height)
        # A bare filename must not hide other sizes of the same article.
        if sku:
            rows = find("sku", sku)
            # Never repair or fuzzy-match a number, including a prefix of a longer SKU.
            if title:
                matching = [r for r in rows if r["title"] == title]
                if not matching:
                    possible = rows or find("title", title)
                    return ranked(
                        possible,
                        "sku_title",
                        width,
                        height,
                        reason="source_conflict" if possible else "source_missing",
                    )
                rows = matching
            method = "exact" if rows and all(r["stem"] == stem for r in rows) else "sku"
            return ranked(rows, method, width, height, suitable=suitable)
        rows = find("title", title) if title else find("stem", stem)
        if rows:
            method = "exact" if all(r["stem"] == stem for r in rows) else "title"
            return ranked(rows, method, width, height, suitable=suitable)
        swapped = keys(query.casefold().translate(SWAP))
        if swapped[1]:
            rows = [r for r in find("sku", swapped[1]) if not swapped[2] or r["title"] == swapped[2]]
        else:
            rows = find("title", swapped[2]) or find("stem", swapped[0])
        if rows:
            return ranked(rows, "keyboard", width, height, suitable=suitable)
        alias = db.execute(
            "SELECT relative FROM aliases WHERE root=? AND query=?", (index["root"], stem)
        ).fetchone()
        if alias and (rows := find("relative", alias[0])):
            return ranked(rows, "alias", width, height)
        if not title or any(c.isdigit() for c in title):
            return ranked([], "none", width, height)
        choices = {
            row[0]: row[1]
            for row in db.execute(
                "SELECT relative,title FROM files WHERE generation=? AND title<>'' AND max(width,height)>=?",
                (generation, MIN_SOURCE_SIDE),
            )
        }
        # Fuzzy is diagnostic only until calibrated on labelled production examples.
        suggestions = process.extract(title, choices, scorer=fuzz.ratio, limit=10, score_cutoff=65)
        scores = {path: score for _, score, path in suggestions}
        rows = [find("relative", path)[0] for path in scores]
        return ranked(
            rows,
            "fuzzy",
            width,
            height,
            reason="source_ambiguous" if rows else "source_missing",
            scores=scores,
        )
