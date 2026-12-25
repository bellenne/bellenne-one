import hashlib
import hmac
import json
import sqlite3
from datetime import datetime
from uuid import uuid4
from zoneinfo import ZoneInfo

from fastapi import HTTPException

from .contracts import component
from .db import digest, encode
from .intake import finalize, log, worker_config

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


def month_folder(timestamp):
    local = datetime.fromtimestamp(timestamp, ZoneInfo("Europe/Moscow"))
    return f"{MONTHS[local.month - 1]} {local.year}"


def conflict(message):
    raise HTTPException(409, message)


def job_for(db, job_id, worker):
    job = db.execute("SELECT * FROM designer_jobs WHERE id=? AND worker_id=?", (job_id, worker)).fetchone()
    if job is None:
        raise HTTPException(404, "Job not assigned")
    return job


def token(db, job, generation=None):
    key = db.execute("SELECT lease_key FROM designer_settings").fetchone()[0]
    identity = encode([job["id"], job["worker_id"], generation or job["generation"]])
    return hmac.new(key, identity.encode(), hashlib.sha256).hexdigest()


def verify(db, job, lease, now):
    if (
        job["generation"] != lease.generation
        or not hmac.compare_digest(token(db, job).encode(), lease.lease_token.encode())
        or job["state"] not in ("processing", "publishing")
        or job["expires_at"] is None
        or job["expires_at"] <= now
    ):
        conflict("Lease expired or invalid")


def retry(db, job, now):
    delays = json.loads(job["config"])["retry_seconds"]
    if job["generation"] > len(delays):
        finalize(db, job["id"], "error", json.loads(job["route"]), job["mode"])
        return
    due = now + delays[job["generation"] - 1]
    db.execute(
        "UPDATE designer_jobs SET state='retry_wait',expires_at=NULL,retry_at=? WHERE id=?",
        (due, job["id"]),
    )
    db.execute("DELETE FROM designer_order_locks WHERE job_id=?", (job["id"],))
    log(db, job["id"], "retry_wait", due=due)


def recovery(db, job):
    db.execute("UPDATE designer_jobs SET state='recovery',expires_at=NULL WHERE id=?", (job["id"],))
    db.execute("UPDATE designer_publications SET recovery_approved=0 WHERE job_id=?", (job["id"],))
    log(db, job["id"], "recovery")


def maintain(db, now):
    for row in db.execute(
        """SELECT * FROM designer_jobs WHERE state IN ('processing','publishing') AND expires_at<=?""",
        (now,),
    ).fetchall():
        if row["state"] == "publishing":
            recovery(db, row)
        else:
            retry(db, row, now)
    for row in db.execute(
        "SELECT id FROM designer_jobs WHERE state='retry_wait' AND retry_at<=?", (now,)
    ).fetchall():
        db.execute("UPDATE designer_jobs SET state='queued',retry_at=NULL WHERE id=?", (row[0],))
        log(db, row[0], "queued")


def context(db, job):
    rows = db.execute(
        "SELECT position,layout FROM designer_job_items WHERE job_id=? ORDER BY position", (job["id"],)
    )
    publication = db.execute("SELECT id FROM designer_publications WHERE job_id=?", (job["id"],)).fetchone()
    return {
        "job_id": job["id"],
        "order_number": job["order_number"],
        "mode": job["mode"],
        "state": job["state"],
        "config": worker_config(db, job["worker_id"], json.loads(job["config"])),
        "items": [dict(position=r[0], **json.loads(r[1])) for r in rows],
        "publication_id": publication[0] if publication else None,
        "generation": job["generation"],
        "lease_token": token(db, job),
        "expires_at": job["expires_at"],
    }


def claim(db, worker, now, *, search_only=False):
    maintain(db, now)
    active = db.execute(
        """SELECT * FROM designer_jobs WHERE worker_id=? AND state IN
        ('processing','publishing','recovery')""",
        (worker["id"],),
    ).fetchone()
    if active:
        if bool(json.loads(active["route"]).get("search_only")) != search_only:
            conflict("Another job type is already active")
        if active["state"] == "recovery":
            pub = db.execute(
                "SELECT id FROM designer_publications WHERE job_id=?", (active["id"],)
            ).fetchone()
            return {"state": "recovery", "job_id": active["id"], "publication_id": pub[0]}
        if active["state"] == "processing" and active["expires_at"] is None:
            # The first lease starts only after amoCRM confirms the transition.
            return None
        return context(db, active)
    if (
        db.execute("SELECT 1 FROM designer_pauses WHERE worker_id=?", (worker["id"],)).fetchone()
        or db.execute("SELECT paused FROM designer_settings").fetchone()[0]
    ):
        return None
    job = db.execute(
        """SELECT * FROM designer_jobs j WHERE mode=? AND state='queued'
        AND coalesce(json_extract(route,'$.search_only'),0)=? AND NOT EXISTS
        (SELECT 1 FROM designer_order_locks l WHERE l.mode=j.mode AND l.order_number=j.order_key)
        AND NOT EXISTS (
            SELECT 1 FROM designer_jobs active JOIN designer_order_locks l ON l.job_id=active.id
            WHERE active.account_id=j.account_id AND active.lead_id=j.lead_id AND active.mode=j.mode
        )
        ORDER BY priority DESC,id LIMIT 1""",
        (worker["mode"], search_only),
    ).fetchone()
    if not job:
        return None
    db.execute("INSERT INTO designer_order_locks VALUES(?,?,?)", (job["mode"], job["order_key"], job["id"]))
    route = json.loads(job["route"])
    config = json.loads(job["config"])
    if not job["generation"] and not search_only:
        config["output_month"] = month_folder(now)
    expires = now + config["lease_seconds"]
    if job["mode"] == "production" and route.get("in_progress") and not job["generation"]:
        payload = encode({"status_id": route["in_progress"]})
        db.execute(
            "INSERT INTO designer_outbox(job_id,operation,payload) VALUES(?, 'start_status', ?)",
            (job["id"], payload),
        )
        expires = None
    db.execute(
        """UPDATE designer_jobs SET state='processing',generation=generation+1,seq=-1,stage=NULL,
        worker_id=?, expires_at=?,config=? WHERE id=?""",
        (worker["id"], expires, encode(config), job["id"]),
    )
    if expires is None:
        log(db, job["id"], "starting", worker=worker["id"])
        return None
    log(db, job["id"], "processing", worker=worker["id"], generation=job["generation"] + 1)
    return context(db, job_for(db, job["id"], worker["id"]))


def mutate(db, worker, job_id, name, key, data, now, apply, *, extra=None):
    job = job_for(db, job_id, worker)
    body = data.model_dump(mode="json", exclude={"lease_token"})
    body_hash = digest(encode([body, extra]))
    scope = f"progress:{data.generation}" if name == "progress" else name
    saved = db.execute(
        """SELECT * FROM designer_operations WHERE job_id=? AND operation=? AND key=?""",
        (job_id, scope, key),
    ).fetchone()
    if saved:
        if (
            saved["worker_id"] != worker
            or saved["generation"] != data.generation
            or not hmac.compare_digest(token(db, job, data.generation).encode(), data.lease_token.encode())
            or saved["body_hash"] != body_hash
        ):
            conflict("Idempotency key conflict")
        return json.loads(saved["response"])
    verify(db, job, data, now)
    if json.loads(job["route"]).get("search_only") and name not in ("search-report", "fail", "progress"):
        conflict("Search diagnostics cannot publish files")
    response = apply(db, job, data, now)
    db.execute(
        "INSERT INTO designer_operations VALUES(?,?,?,?,?,?,?)",
        (job_id, scope, key, data.generation, worker, body_hash, encode(response)),
    )
    return response


def progress(db, job, data, now):
    if (
        data.position is not None
        and not db.execute(
            "SELECT 1 FROM designer_job_items WHERE job_id=? AND position=?", (job["id"], data.position)
        ).fetchone()
    ):
        raise HTTPException(422, "Unknown position")
    if data.seq > job["seq"]:
        db.execute("UPDATE designer_jobs SET stage=?,seq=? WHERE id=?", (data.stage, data.seq, job["id"]))
        log(
            db,
            job["id"],
            "progress",
            stage=data.stage,
            seq=data.seq,
            position=data.position,
            metrics=data.metrics,
        )
    return {"seq": max(job["seq"], data.seq)}


def plan_items(db, job, items):
    count = db.execute("SELECT count(*) FROM designer_job_items WHERE job_id=?", (job["id"],)).fetchone()[0]
    if sorted(x.position for x in items) != list(range(1, count + 1)):
        raise HTTPException(422, "Expected every position exactly once")
    return [{"position": i.position, "reason": i.reason} for i in sorted(items, key=lambda x: x.position)]


def search_report(db, job, data, now):
    if (
        job["mode"] != "test"
        or not json.loads(job["route"]).get("search_only")
        or job["state"] != "processing"
    ):
        conflict("Expected a test search")
    plan_items(db, job, data.items)
    db.executemany(
        "UPDATE designer_job_items SET result=? WHERE job_id=? AND position=?",
        [(encode(item.model_dump()), job["id"], item.position) for item in data.items],
    )
    db.execute("UPDATE designer_jobs SET stage='search_checked' WHERE id=?", (job["id"],))
    finalize(db, job["id"], None, {}, job["mode"])
    return {"state": "finished", "stage": "search_checked"}


def diagnostics(db, job, data, now):
    plan_items(db, job, data.items)
    if job["state"] != "processing":
        conflict("Expected processing job")
    db.executemany(
        "INSERT OR REPLACE INTO designer_diagnostics VALUES(?,?,?)",
        [(job["id"], item.position, encode(item.model_dump())) for item in data.items],
    )
    return {"received": True}


def publication(db, job, data, now):
    plan = plan_items(db, job, data.items)
    if not any(x["reason"] is None for x in plan):
        raise HTTPException(422, "No prepared layouts")
    previous = db.execute("SELECT id,plan FROM designer_publications WHERE job_id=?", (job["id"],)).fetchone()
    if previous:
        if previous["plan"] != encode(plan):
            conflict("Publication plan already fixed")
        return {"publication_id": previous["id"]}
    if job["state"] != "processing":
        conflict("Job is not processing")
    pub = str(uuid4())
    db.execute(
        "INSERT INTO designer_publications(id,job_id,plan,mode,order_number) VALUES(?,?,?,?,?)",
        (pub, job["id"], encode(plan), job["mode"], job["order_key"]),
    )
    db.execute("UPDATE designer_jobs SET state='publishing' WHERE id=?", (job["id"],))
    log(db, job["id"], "publishing", publication_id=pub)
    return {"publication_id": pub}


def reconcile(db, job, data, now):
    pub = db.execute("SELECT * FROM designer_publications WHERE job_id=?", (job["id"],)).fetchone()
    if pub is None or pub["id"] != str(data.publication_id):
        conflict("Unknown publication")
    if job["state"] in ("finished", "finalizing"):
        return {"decision": "closed", "outcome": job["outcome"]}
    if data.journal_state == "uncertain":
        return {"decision": "hold"}
    if (
        job["state"] == "publishing"
        and job["expires_at"] > now
        and pub["recovered_generation"] == job["generation"]
    ):
        return context(db, job)
    if job["state"] != "recovery" or not pub["recovery_approved"]:
        return {"decision": "hold"}
    if data.journal_state == "verified_absent":
        log(db, job["id"], "publication_absent", publication_id=pub["id"])
        finalize(db, job["id"], "error", json.loads(job["route"]), job["mode"])
        return {"decision": "closed", "outcome": "error"}
    db.execute(
        """UPDATE designer_jobs SET state='publishing',generation=generation+1,expires_at=?,seq=-1
        WHERE id=?""",
        (now + json.loads(job["config"])["lease_seconds"], job["id"]),
    )
    db.execute(
        "UPDATE designer_publications SET recovery_approved=0,recovered_generation=? WHERE id=?",
        (job["generation"] + 1, pub["id"]),
    )
    log(db, job["id"], "reconciled", journal=data.journal_state)
    return context(db, job_for(db, job["id"], job["worker_id"]))


def validate_files(item, layout, previews):
    if item.reason:
        if item.number or item.files:
            raise HTTPException(422, "Refused layout cannot have files or a number")
        return
    if not item.number:
        raise HTTPException(422, "Missing published number")
    prefix = f"Макет {item.number} "
    sources, names = [], []
    for path, sha in item.files.items():
        parts = path.split("/")
        try:
            if len(parts) != 2:
                raise ValueError()
            root, name = parts
            component(name)
        except ValueError:
            raise HTTPException(422, "Invalid manifest path") from None
        if root == "Исходник" and name.startswith(prefix) and name.lower().endswith(".tiff"):
            sources.append(name[:-5])
        elif root == "Превью" and name.lower().endswith(".jpg") and name not in previews:
            names.append(name)
            previews[name] = sha
        else:
            raise HTTPException(422, "Unexpected manifest entry")
    if len(sources) != 1:
        raise HTTPException(422, "Expected one print TIFF")
    expected = {sources[0] + ".jpg", f"фрагменты макета {item.number}.jpg"}
    if layout["panel_markup"]:
        expected.add(sources[0] + " Разметка.jpg")
    if set(names) != expected:
        raise HTTPException(422, "Missing or unexpected client preview")


def complete(db, job, data, now):
    plan = plan_items(db, job, data.items)
    good = sum(i.reason is None for i in data.items)
    pub = db.execute("SELECT * FROM designer_publications WHERE job_id=?", (job["id"],)).fetchone()
    if good:
        if (
            job["state"] != "publishing"
            or pub is None
            or pub["id"] != str(data.publication_id)
            or pub["plan"] != encode(plan)
            or not data.folder
        ):
            conflict("Publication plan mismatch")
    elif pub or data.publication_id or data.folder:
        conflict("All layouts refused; publication not permitted")
    layouts = dict(db.execute("SELECT position,layout FROM designer_job_items WHERE job_id=?", (job["id"],)))
    numbers, previews = [], {}
    for item in sorted(data.items, key=lambda i: i.position):
        validate_files(item, json.loads(layouts[item.position]), previews)
        if item.number:
            numbers.append(item.number)
    if numbers and numbers != list(range(numbers[0], numbers[0] + len(numbers))):
        raise HTTPException(422, "Nonconsecutive layout numbers")
    outcome = "manual" if not good else "success" if good == len(plan) else "partial"
    if outcome == "success" and job["mode"] == "production":
        archive = db.execute(
            "SELECT entries FROM designer_artifacts WHERE publication_id=? AND role='preview_zip'",
            (pub["id"],),
        ).fetchone()
        if not archive or json.loads(archive[0]) != previews:
            conflict("Verified ZIP must match the manifest")
    if pub:
        try:
            db.execute(
                "UPDATE designer_publications SET folder=?,manifest=? WHERE id=?",
                (data.folder, encode([i.model_dump() for i in data.items]), pub["id"]),
            )
        except sqlite3.IntegrityError:
            conflict("Revision folder already published")
    for item in data.items:
        db.execute(
            "UPDATE designer_job_items SET result=?,result_number=? WHERE job_id=? AND position=?",
            (encode(item.model_dump()), item.number, job["id"], item.position),
        )
    finalize(db, job["id"], outcome, json.loads(job["route"]), job["mode"])
    return {"outcome": outcome}


def fail(db, job, data, now):
    log(db, job["id"], "system_failure", code=data.code, stage=data.stage)
    if job["state"] == "publishing":
        recovery(db, job)
    elif data.retryable:
        retry(db, job, now)
    else:
        finalize(db, job["id"], "error", json.loads(job["route"]), job["mode"])
    return {"state": db.execute("SELECT state FROM designer_jobs WHERE id=?", (job["id"],)).fetchone()[0]}
