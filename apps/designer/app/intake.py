import json
import math
import time
import unicodedata

from fastapi import HTTPException
from pydantic import ValidationError

from apps.proof.app.amocrm import custom_field_value

from . import notices
from .connections import amo_client
from .contracts import Spec, roots_overlap
from .db import digest, encode


def log(db, job, event, **details):
    db.execute(
        "INSERT INTO designer_job_logs(job_id,event,details) VALUES(?,?,?)", (job, event, encode(details))
    )


def snapshot(db, mode):
    row = db.execute("SELECT version,config FROM designer_settings").fetchone()
    config = json.loads(row["config"])
    if mode not in config:
        raise HTTPException(409, "Configure Designer roots first")
    roots = config.pop(mode)
    config.pop("test", None)
    config.pop("production", None)
    config.pop("disk_root", None)
    return dict(config, **roots, mode=mode, version=row["version"])


def worker_config(db, worker_id, config):
    """Adapt only the outgoing copy for workers that still require both keys."""
    capabilities = db.execute(
        "SELECT capabilities FROM designer_workers WHERE id=?", (worker_id,)
    ).fetchone()[0]
    if "height_limit_cm" in json.loads(capabilities or "[]"):
        config.pop("max_height_increase_percent", None)
    else:
        # Even a one-pixel-high source can grow by the full allowance at 72 DPI.
        extra_pixels = math.ceil(config["max_height_increase_cm"] * 72 / 2.54)
        config["max_height_increase_percent"] = 100 * extra_pixels
    return config


def finalize(db, job, outcome, route, mode):
    state = "finished" if mode == "test" else "finalizing"
    db.execute(
        "UPDATE designer_jobs SET state=?,outcome=?,expires_at=NULL WHERE id=?", (state, outcome, job)
    )
    db.execute("DELETE FROM designer_order_locks WHERE job_id=?", (job,))
    if mode == "production":
        destination = {"partial": "designer", "manual": "designer"}.get(outcome, outcome)
        first = {
            "success": "upload_zip",
            "partial": "note_remaining",
            "manual": "note_remaining",
            "error": "move_status",
        }[outcome]
        db.execute(
            "INSERT INTO designer_outbox(job_id,operation,payload) VALUES(?,?,?)",
            (job, first, encode({"status_id": route[destination], "outcome": outcome})),
        )
        if outcome == "error":
            db.execute(
                "INSERT INTO designer_incidents(job_id,code,subject) VALUES(?,?,?)",
                (job, "technical_error", f"job-{job}"),
            )
    log(db, job, state, outcome=outcome)


SPEC_POLL_SECONDS = 60
SPEC_PROBLEMS = {"spec_blank", "spec_absent", "invalid_spec"}


def wait_for_spec(db, job, account, lead, error, now, trigger):
    db.execute("UPDATE designer_jobs SET state='waiting_spec' WHERE id=?", (job,))
    # Reuse the durable inbox reader, with a single timer per waiting job.
    db.execute(
        """INSERT INTO designer_inbox(account_id,lead_id,job_id,state,due)
           VALUES(?,?,?,'waiting_spec',?)""",
        (account, lead, job, now + SPEC_POLL_SECONDS),
    )
    reason = "ТЗ заполнено некорректно." if error == "invalid_spec" else "ТЗ не заполнено."
    keep = "Оставьте сделку на текущем этапе."
    if trigger:
        keep += " Оставьте флажок запуска включённым."
    text = (
        f"Автодизайн · заказ {lead} · задание №{job}\n{reason} "
        "Обновите страницу сделки, откройте виджет, проверьте данные и нажмите «Сохранить ТЗ». "
        f"{keep} Автодизайн проверяет ТЗ раз в минуту и запустит обработку автоматически."
    )
    db.execute(
        "INSERT INTO designer_outbox(job_id,operation,payload) VALUES(?, 'note_spec', ?)",
        (job, encode({"text": text})),
    )
    log(db, job, "waiting_spec", reason=error)


def end_wait(db, job, now, *, cancel_reason=None):
    db.execute(
        """UPDATE designer_inbox SET state=?,error=NULL WHERE job_id=?
           AND state IN ('waiting_spec','reading','pending')""",
        ("ignored" if cancel_reason else "routed", job),
    )
    db.execute(
        """UPDATE designer_outbox SET state='cancelled',retry_at=NULL
           WHERE job_id=? AND operation='note_spec' AND state!='done'""",
        (job,),
    )
    db.execute(
        "UPDATE designer_messages SET state='cancelled' WHERE event_key=? AND state='pending'",
        (f"wait-spec-{job}",),
    )
    notices.resolve(db, f"job-{job}", "note_spec", now)
    if cancel_reason:
        db.execute("UPDATE designer_jobs SET state='cancelled' WHERE id=? AND state='waiting_spec'", (job,))
        log(db, job, "cancelled", reason=cancel_reason)


def create_job(
    db, mode, order, spec, raw, route, account=None, lead=None, outcome=None, error=None,
    *, waiting_id=None, now=None,
):
    request_id = str(spec.request_id) if spec else None
    content_hash = digest(encode(spec.model_dump(mode="json")) if spec else raw)
    if request_id and mode == "production":
        previous = db.execute(
            "SELECT * FROM designer_jobs WHERE account_id=? AND request_id=? AND mode='production'",
            (account, request_id),
        ).fetchone()
        if previous:
            if previous["spec_hash"] == content_hash and previous["lead_id"] == lead:
                if waiting_id:
                    end_wait(db, waiting_id, now, cancel_reason="duplicate_revision")
                return previous["id"]
            error, outcome, request_id = "revision_conflict", "error", None
    if mode == "production" and request_id is None and outcome and not waiting_id:
        pending = db.execute(
            """SELECT id FROM designer_jobs WHERE account_id=? AND lead_id=? AND
            request_id IS NULL AND spec_hash=? AND outcome=? AND state='finalizing'""",
            (account, lead, content_hash, outcome),
        ).fetchone()
        if pending:
            return pending["id"]
    config = snapshot(db, mode)
    settings = json.loads(db.execute("SELECT config FROM designer_settings").fetchone()[0])
    if mode == "production":
        route = dict(route, disk_root=settings.get("disk_root", "amoCRM/Сделки"))
    elif order.isdecimal() and not route.get("search_only"):
        # Production folders use decimal amoCRM lead IDs. Keep test revisions separate.
        production_root = settings.get("production", {}).get("output_root")
        if production_root and roots_overlap(config["output_root"], production_root):
            order = f"TEST-{order}"
    order_key = unicodedata.normalize("NFC", order).casefold()
    data = (request_id, content_hash, raw, encode(config), encode(route))
    if waiting_id:
        job = waiting_id
        end_wait(db, job, now)
        db.execute(
            """UPDATE designer_jobs SET request_id=?,spec_hash=?,raw_spec=?,config=?,route=?,state='queued'
               WHERE id=? AND state='waiting_spec'""",
            (*data, job),
        )
        log(db, job, "spec_received" if spec else "wait_ended")
    else:
        job = db.execute(
            """INSERT INTO designer_jobs(account_id,lead_id,order_number,order_key,mode,request_id,spec_hash,
            raw_spec,config,route,state) VALUES(?,?,?,?,?,?,?,?,?,?,'queued')""",
            (account, lead, order, order_key, mode, *data),
        ).lastrowid
        log(db, job, "received", mode=mode)
    if spec:
        db.executemany(
            "INSERT INTO designer_job_items(job_id,position,layout) VALUES(?,?,?)",
            [(job, i, encode(item.model_dump())) for i, item in enumerate(spec.layouts, 1)],
        )
    if error:
        log(db, job, error)
    if error in SPEC_PROBLEMS:
        wait_for_spec(db, job, account, lead, error, now, route.get("trigger_field"))
    elif outcome:
        finalize(db, job, outcome, route, mode)
    else:
        log(db, job, "queued")
    return job


def catalog_matches(db, account, pipeline, route):
    row = db.execute("SELECT catalog FROM designer_catalogs WHERE account_id=?", (account,)).fetchone()
    if not row:
        return True
    catalog = json.loads(row[0])
    fields = {field["id"]: field.get("type") for field in catalog["fields"]}
    if route.get("trigger_field") and fields.get(route["trigger_field"]) != "checkbox":
        return False
    statuses = {s["id"] for s in catalog["statuses"] if s["pipeline_id"] == pipeline}
    required = {route[key] for key in ("input_status", "success", "designer", "error")}
    if route.get("in_progress"):
        required.add(route["in_progress"])
    return route["spec_field"] in fields and fields[route["spec_field"]] != "checkbox" and required <= statuses


EMPTY_DELAYS = (3, 7)


class RecheckEmpty(Exception):
    """Allow time for a recent save to appear in amoCRM."""


def route_lead(db, account, lead_id, lead, *, recheck_empty=False, waiting_id=None, now=None):
    now = int(time.time()) if now is None else now
    waiting = db.execute(
        """SELECT id,route,raw_spec FROM designer_jobs
           WHERE mode='production' AND account_id=? AND lead_id=? AND state='waiting_spec'""",
        (account, lead_id),
    ).fetchone()
    if waiting_id and (not waiting or waiting["id"] != waiting_id):
        return None  # Another reader already handled this wait.
    previous = json.loads(waiting["route"]) if waiting else None
    record = db.execute(
        """SELECT route FROM designer_pipeline_routes WHERE account_id=?
                        AND pipeline_id=? AND enabled=1""",
        (account, lead["pipeline_id"]),
    ).fetchone()
    route = dict(json.loads(record[0]), pipeline_id=lead["pipeline_id"]) if record else None
    if waiting and (
        not route
        or previous["input_status"] != lead["status_id"]
        or any(previous.get(k) != route.get(k) for k in ("pipeline_id", "input_status", "spec_field", "trigger_field"))
    ):
        end_wait(db, waiting["id"], now, cancel_reason="lead_or_route_changed")
        if waiting_id:
            return None
        waiting = None
    if not route or route["input_status"] != lead["status_id"]:
        return None
    trigger = route.get("trigger_field")
    unchecked = trigger and custom_field_value(lead, trigger) not in (True, "1", "true")
    if waiting and unchecked:
        end_wait(db, waiting["id"], now, cancel_reason="trigger_removed")
        return None
    field = custom_field_value(lead, route["spec_field"])
    raw = field if isinstance(field, str) else "" if field is None else encode(field)
    # A delayed webhook can observe our own cleanup before the status change.
    if not raw.strip() and db.execute(
        """SELECT 1 FROM designer_jobs WHERE account_id=? AND lead_id=?
           AND mode='production' AND state='finalizing' AND outcome IN ('success','partial','manual')""",
        (account, lead_id),
    ).fetchone():
        return None
    spec, outcome, error = None, None, None
    if not catalog_matches(db, account, lead["pipeline_id"], route):
        outcome, error = "error", "invalid_route"
        # A deleted or retyped checkbox must not block the error status or overwrite another field.
        if route.get("trigger_field"):
            row = db.execute("SELECT catalog FROM designer_catalogs WHERE account_id=?", (account,)).fetchone()
            if not any(
                f["id"] == route["trigger_field"] and f.get("type") == "checkbox"
                for f in json.loads(row[0])["fields"]
            ):
                route.pop("trigger_field")
    elif field is not None and not isinstance(field, str):
        error = "invalid_spec"
    elif not raw.strip():
        if recheck_empty and not waiting:
            raise RecheckEmpty
        error = "spec_absent" if field is None else "spec_blank"
    else:
        try:
            spec = Spec.model_validate_json(raw)
        except ValidationError:
            error = "invalid_spec"
    if error in SPEC_PROBLEMS:
        if unchecked:
            return None
        if waiting:
            if waiting["raw_spec"] != raw:
                db.execute(
                    "UPDATE designer_jobs SET raw_spec=?,spec_hash=? WHERE id=?",
                    (raw, digest(encode(raw)), waiting["id"]),
                )
                log(db, waiting["id"], error)
            return waiting["id"]
    return create_job(
        db, "production", str(lead_id), spec, raw, route, account, lead_id, outcome, error,
        waiting_id=waiting["id"] if waiting else None, now=now,
    )


def read_lead(account, lead, database):
    with amo_client(account, database) as client:
        return client.get_lead(str(lead))


def receive(db, account, lead, event_key=None, pipeline=None, status=None):
    db.execute(
        """INSERT INTO designer_inbox(account_id,lead_id,event_key,event_pipeline,event_status) VALUES(?,?,?,?,?)
        ON CONFLICT(account_id,lead_id,event_key) DO NOTHING""",
        (account, lead, event_key, pipeline, status),
    )


def consume_one(database, fetch, clock=time.time):
    now = int(clock())
    with database.transaction() as db:
        row = db.execute(
            """SELECT * FROM designer_inbox WHERE state IN ('pending','reading','waiting_spec') AND due<=?
            ORDER BY due,id LIMIT 1""",
            (now,),
        ).fetchone()
        if row is None:
            return False
        attempt = row["attempts"] + 1
        db.execute(
            "UPDATE designer_inbox SET state='reading',due=?,attempts=? WHERE id=?",
            (now + 120, attempt, row["id"]),
        )
    try:
        lead = fetch(row["account_id"], row["lead_id"])
        if (
            lead.get("id") != row["lead_id"]
            or lead.get("account_id", row["account_id"]) != row["account_id"]
        ):
            raise ValueError("Integration lead mismatch")
        with database.transaction() as db:
            current = db.execute(
                "SELECT 1 FROM designer_inbox WHERE id=? AND state='reading' AND attempts=? AND due=?",
                (row["id"], attempt, now + 120),
            ).fetchone()
            if not current:
                return True
            current_event = row["event_pipeline"] in (None, lead["pipeline_id"]) and row[
                "event_status"
            ] in (None, lead["status_id"])
            job = None
            if current_event:
                try:
                    job = route_lead(
                        db,
                        row["account_id"],
                        row["lead_id"],
                        lead,
                        recheck_empty=row["empty_checks"] < len(EMPTY_DELAYS),
                        waiting_id=row["job_id"], now=int(clock()),
                    )
                except RecheckEmpty:
                    delay = EMPTY_DELAYS[row["empty_checks"]]
                    db.execute(
                        """UPDATE designer_inbox SET state='pending',due=?,error=NULL,
                        empty_checks=empty_checks+1 WHERE id=?""",
                        (int(clock()) + delay, row["id"]),
                    )
                    return True
            if row["job_id"]:
                # end_wait retires the timer atomically with queuing or cancellation.
                db.execute(
                    """UPDATE designer_inbox SET state='waiting_spec',due=?,error=NULL,attempts=0
                       WHERE id=? AND state='reading'""",
                    (int(clock()) + SPEC_POLL_SECONDS, row["id"]),
                )
                return True
            db.execute(
                "UPDATE designer_inbox SET state=?,job_id=?,error=NULL WHERE id=?",
                ("routed" if job else "ignored", job, row["id"]),
            )
    except Exception:  # noqa: BLE001 -- isolate provider failures and preserve the durable receipt
        # External error messages may contain private deal data or credentials.
        with database.transaction() as db:
            db.execute(
                """UPDATE designer_inbox SET state='pending',error='intake_failed',due=?
                WHERE id=? AND state='reading' AND attempts=? AND due=?""",
                (now + min(1800, 5 * 2 ** min(attempt, 9)), row["id"], attempt, now + 120),
            )
    return True
