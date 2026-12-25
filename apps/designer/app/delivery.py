"""One remote operation per checkpoint. Never hold a SQLite transaction across HTTP."""

import json
import re
import time

from pydantic import ValidationError

from apps.proof.app.amocrm import custom_field_value
from apps.proof.app.yandex_disk import disk_path

from . import connections, notices
from .contracts import Spec
from .db import encode
from .intake import log, route_lead

NEXT = {
    "upload_zip": "publish_zip",
    "publish_zip": "note_link",
    "note_link": "move_status",
    "note_remaining": "move_status",
    "clear_field": "move_status",
}
REASONS = {
    "source_missing": "исходник не найден",
    "source_ambiguous": "несколько исходников",
    "source_corrupt": "повреждён файл",
    "source_conflict": "артикул и название расходятся",
    "crop": "требуется ручная обрезка",
    "quality": "превышено увеличение",
    "dimensions": "размеры",
    "color_profile": "цветовой профиль",
    "unsupported_file": "формат файла",
}
CROPS = {
    "auto": "авто",
    "center": "по центру",
    "left": "убрать слева",
    "right": "убрать справа",
    "top": "убрать сверху",
    "bottom": "убрать снизу",
}


class DiskUnavailable(Exception):
    pass


class Superseded(Exception):
    pass


def remaining(job, items, folder):
    good = [str(row["result_number"]) for row in items if row["result_number"]]
    header = f"Заказ {job['order_number']} · готово {len(good)}/{len(items)}"
    lines = [header]
    summary = [header]
    if good:
        month = json.loads(job["config"]).get("output_month")
        location = f"Папка {folder}, макеты " + ", ".join(good)
        if month:
            location += f" · {month} / {job['order_number']} / {folder}"
        lines.append(location)
        summary.append(location)
    for row in items:
        if row["result_number"]:
            continue
        item = json.loads(row["layout"])
        reason = REASONS[json.loads(row["result"])["reason"]]
        summary.append(f"Строка {row['position']} · {reason}")
        crop = (
            "вместить с искажением" if item["fit_all"] else "по пропорциям, " + CROPS[item["crop_position"]]
        )
        panels = f"{item['panel_width']:g} см" if item["panel_markup"] else "нет"
        lines.append(
            f"{row['position']}. {item['query']} · {item['width']:g} × {item['height']:g} см · "
            f"{crop} · зеркало {'да' if item['mirror'] else 'нет'} · разметка {panels} · {reason}"
        )
    lines.append("Редакция " + job["request_id"])
    return "\n".join(lines), "\n".join(summary)


def current(lead, job, route, operation, target, attempt, payload):
    if (
        lead.get("id") != job["lead_id"]
        or lead.get("account_id", job["account_id"]) != job["account_id"]
        or lead.get("pipeline_id") != route["pipeline_id"]
    ):
        raise Superseded
    actual = custom_field_value(lead, route["spec_field"])
    raw = actual if isinstance(actual, str) else "" if actual is None else encode(actual)
    cleared = not raw.strip()
    retry_at_target = (
        operation in ("move_status", "start_status") and attempt > 1 and lead["status_id"] == target
    )
    # Older releases cleared the spec in a separate request before moving the lead.
    after_clear = operation == "move_status" and (
        payload.get("cleared")
        or (job["outcome"] in ("success", "partial", "manual") and not payload.get("clear_spec"))
    )
    if retry_at_target and payload.get("clear_spec") and cleared:
        after_clear = True
    if after_clear or (operation == "clear_field" and cleared and attempt > 1):
        if not cleared:
            raise Superseded
    elif raw != job["raw_spec"]:
        if job["request_id"] and isinstance(actual, str):
            try:
                if Spec.model_validate_json(raw) != Spec.model_validate_json(job["raw_spec"]):
                    raise Superseded
            except ValidationError as exc:
                raise Superseded from exc
        else:
            raise Superseded
    if retry_at_target:
        trigger = route.get("trigger_field")
        if (
            operation == "move_status"
            and trigger
            and custom_field_value(lead, trigger) in (True, "1", "true")
        ):
            raise Superseded
        if payload.get("clear_spec") and not cleared:
            raise Superseded
        return True
    expected = route["input_status"]
    if operation != "start_status" and route.get("started"):
        expected = route["in_progress"]
    if lead["status_id"] != expected:
        raise Superseded
    return operation == "clear_field" and cleared


def claim(database, now):
    with database.transaction() as db:
        row = db.execute(
            """SELECT o.* FROM designer_outbox o JOIN designer_jobs j ON j.id=o.job_id
            WHERE j.mode='production' AND (
                (o.operation='start_status' AND j.state='processing' AND j.expires_at IS NULL)
                OR (o.operation='note_spec' AND j.state='waiting_spec')
                OR (o.operation NOT IN ('start_status','note_spec') AND j.state='finalizing')
            )
            AND (o.state='pending' OR (o.state IN ('running','unknown','retry_wait') AND o.retry_at<=?))
            ORDER BY o.id LIMIT 1""",
            (now,),
        ).fetchone()
        if not row:
            return None
        job = db.execute("SELECT * FROM designer_jobs WHERE id=?", (row["job_id"],)).fetchone()
        db.execute(
            "UPDATE designer_outbox SET state='running',attempts=attempts+1,retry_at=? WHERE id=?",
            (now + 900, row["id"]),
        )
        return dict(row, attempts=row["attempts"] + 1), dict(job)


def note_spec(database, crm, row, job, text):
    lead_id = str(job["lead_id"])
    # A previous POST may have succeeded even if its acknowledgement was lost.
    note = crm.find_common_note(lead_id, text) if row["attempts"] > 1 else None
    lead = crm.get_lead(lead_id)
    if lead.get("id") != job["lead_id"] or lead.get("account_id", job["account_id"]) != job["account_id"]:
        raise ValueError("Integration lead mismatch")
    with database.transaction() as db:
        route_lead(db, job["account_id"], job["lead_id"], lead, waiting_id=job["id"])
        # A correction or cancellation retires the note in the same transaction.
        if not db.execute(
            "SELECT 1 FROM designer_outbox WHERE id=? AND attempts=? AND state='running'",
            (row["id"], row["attempts"]),
        ).fetchone():
            return None
        # The independent Mattermost sender may run before this CRM operation.
        # Release its notification only after confirming the lead still needs attention.
        notices.enqueue(db, f"wait-spec-{job['id']}", "technical", text, job["id"])
    if not note:
        note = crm.create_common_note(lead_id, text)
    if not note.get("id"):
        raise RuntimeError("Missing note confirmation")
    return {"note_id": note["id"]}


def execute(database, row, job):
    operation = row["operation"]
    route = json.loads(job["route"])
    payload = json.loads(row["payload"])
    lead_id = str(job["lead_id"])
    with connections.amo_client(job["account_id"], database) as crm:
        if operation == "note_spec":
            return note_spec(database, crm, row, job, payload["text"])
        target = payload["status_id"]

        def reconciled():
            return current(
                crm.get_lead(lead_id),
                job,
                route,
                operation,
                target,
                row["attempts"],
                payload,
            )

        verified = reconciled()
        if operation in ("start_status", "move_status"):
            update = {"status_id": target}
            checkpoint = {"status_id": target}
            fields = []
            if operation == "move_status":
                if payload.get("clear_spec"):
                    fields.append({"field_id": route["spec_field"], "values": None})
                    checkpoint["cleared"] = True
                if route.get("trigger_field"):
                    fields.append({"field_id": route["trigger_field"], "values": [{"value": False}]})
                    checkpoint["trigger_reset"] = True
            if fields:
                update["custom_fields_values"] = fields
            if verified:
                checkpoint["verified"] = True
            else:
                crm.update_lead(lead_id, update)
            return checkpoint
        if verified:
            return {"verified": True}
        if operation == "clear_field":
            crm.update_lead(
                lead_id, {"custom_fields_values": [{"field_id": route["spec_field"], "values": None}]}
            )
            return {"cleared": True}
        with database.transaction(write=False) as db:
            if operation in notices.DISK_OPERATIONS:
                archive = db.execute(
                    """SELECT a.sha256,p.folder FROM designer_artifacts a
                    JOIN designer_publications p ON a.publication_id=p.id
                    WHERE a.job_id=? AND a.role='preview_zip'""",
                    (job["id"],),
                ).fetchone()
                if not archive or job["outcome"] != "success":
                    raise connections.ArchiveConflict
                order = job["order_number"]
                root = route.get("disk_root", "amoCRM/Сделки")
                remote = disk_path(root, order, f"{order} {archive['folder']}.zip")
                legacy = disk_path(root, order, f"{order}_{archive['folder']}.zip")
                if operation == "publish_zip":
                    uploaded = db.execute(
                        "SELECT checkpoint FROM designer_outbox WHERE job_id=? AND operation='upload_zip' AND state='done'",
                        (job["id"],),
                    ).fetchone()
                    if uploaded and json.loads(uploaded[0]).get("path") == legacy:
                        remote = legacy
            elif operation == "note_link":
                published = db.execute(
                    """SELECT checkpoint FROM designer_outbox
                    WHERE job_id=? AND operation='publish_zip' AND state='done'""",
                    (job["id"],),
                ).fetchone()
                text = json.loads(published[0])["url"]
            elif operation == "note_remaining":
                text, _ = manual_summary(db, job)
            else:
                raise ValueError("Unknown operation")
        if operation in notices.DISK_OPERATIONS:
            try:
                if operation == "upload_zip" and payload.get("legacy_zip"):
                    return connections.disk_archive(
                        database, operation, remote, archive["sha256"], legacy=legacy
                    )
                return connections.disk_archive(database, operation, remote, archive["sha256"])
            except connections.ArchiveConflict:
                raise
            except Exception as exc:
                raise DiskUnavailable from exc
        note = crm.find_common_note(lead_id, text)
        if not note:
            reconciled()
            note = crm.create_common_note(lead_id, text)
        if not note.get("id"):
            raise RuntimeError("Missing note confirmation")
        return {"note_id": note["id"]}


def manual_summary(db, job):
    items = db.execute(
        "SELECT * FROM designer_job_items WHERE job_id=? ORDER BY position", (job["id"],)
    ).fetchall()
    pub = db.execute("SELECT folder FROM designer_publications WHERE job_id=?", (job["id"],)).fetchone()
    return remaining(job, items, pub[0] if pub else None)


def advance(db, row, job, checkpoint, now):
    op = row["operation"]
    db.execute(
        "UPDATE designer_outbox SET state='done',checkpoint=?,retry_at=NULL WHERE id=?",
        (encode(checkpoint), row["id"]),
    )
    log(db, job["id"], "delivered", operation=op)
    notices.resolve(db, f"job-{job['id']}", op, now)
    if op == "note_spec":
        return
    if op == "start_status":
        config = json.loads(job["config"])
        expires = now + config["lease_seconds"] + config.get("polling_seconds", 5)
        db.execute(
            "UPDATE designer_jobs SET route=?,expires_at=? WHERE id=?",
            (encode(dict(json.loads(job["route"]), started=True)), expires, job["id"]),
        )
        log(db, job["id"], "processing", worker=job["worker_id"])
        return
    if op in NEXT:
        payload = json.loads(row["payload"])
        if op in ("note_link", "note_remaining"):
            payload["clear_spec"] = True
        db.execute(
            "INSERT INTO designer_outbox(job_id,operation,payload) VALUES(?,?,?)",
            (job["id"], NEXT[op], encode(payload)),
        )
        return
    db.execute("UPDATE designer_jobs SET state='finished' WHERE id=?", (job["id"],))
    log(db, job["id"], "finished", outcome=job["outcome"])
    if job["outcome"] in ("partial", "manual"):
        _, summary = manual_summary(db, job)
        notices.enqueue(db, f"handoff-{job['id']}", "work", summary, job["id"])


def failed(db, row, job, now, permanent, disk_failure, reason):
    op = row["operation"]
    delays = json.loads(job["config"])["retry_seconds"]
    attempt = row["attempts"]
    # Both Disk steps first read the lead. A failure there belongs to the CRM channel.
    code = "check_lead" if op in notices.DISK_OPERATIONS and not disk_failure else op
    db.execute(
        "UPDATE designer_outbox SET checkpoint=? WHERE id=?",
        (encode({"reason": reason, "incident_code": code}), row["id"]),
    )
    if op != "note_spec" and job["outcome"] != "error" and (permanent or (disk_failure and attempt > len(delays))):
        db.execute("UPDATE designer_outbox SET state='failed',retry_at=NULL WHERE id=?", (row["id"],))
        db.execute("UPDATE designer_jobs SET outcome='error',state='finalizing' WHERE id=?", (job["id"],))
        if op == "start_status":
            db.execute("DELETE FROM designer_order_locks WHERE job_id=?", (job["id"],))
        error = {"outcome": "error", "status_id": json.loads(job["route"])["error"]}
        if op == "move_status":
            error["cleared"] = job["outcome"] in ("success", "partial", "manual") and not json.loads(
                row["payload"]
            ).get("clear_spec")
            db.execute(
                "UPDATE designer_outbox SET state='pending',attempts=0,payload=? WHERE id=?",
                (encode(error), row["id"]),
            )
        else:
            db.execute(
                "INSERT INTO designer_outbox(job_id,operation,payload) VALUES(?,?,?)",
                (job["id"], "move_status", encode(error)),
            )
    else:
        delay = delays[min(attempt, len(delays)) - 1] if delays else 60
        db.execute(
            "UPDATE designer_outbox SET state='unknown',retry_at=? WHERE id=?", (now + delay, row["id"])
        )
    notices.incident(db, f"job-{job['id']}", code, now, job["id"])
    log(db, job["id"], "delivery_failed", operation=op, attempt=attempt, reason=reason)


def deliver_one(database, clock=time.time):
    assignment = claim(database, int(clock()))
    if not assignment:
        return False
    row, job = assignment
    result = None
    cancelled = permanent = disk_failure = False
    reason = "Проверьте доступ к amoCRM и подключение в настройках."
    try:
        result = execute(database, row, job)
    except Superseded:
        cancelled = True
    except connections.ArchiveConflict:
        disk_failure = True
        permanent = True
        reason = "Архив отсутствует или контрольная сумма отличается. Проверьте файлы заказа."
    except DiskUnavailable as exc:
        disk_failure = True
        reason = connections.disk_reason(exc.__cause__)
    except RuntimeError as exc:
        # Proof's API error includes the status before any private response detail.
        match = re.match(r"amoCRM API returned HTTP ([0-9]{3})\b", str(exc))
        if match:
            permanent = match[1] in ("400", "422")
            reason = f"amoCRM вернула HTTP {match[1]}. Проверьте подключение, права и маршрут."
    except Exception:  # noqa: BLE001 -- persist the operation code only
        result = None
    with database.transaction() as db:
        if not db.execute(
            "SELECT 1 FROM designer_outbox WHERE id=? AND attempts=? AND state='running'",
            (row["id"], row["attempts"]),
        ).fetchone():
            return True
        now = int(clock())
        if row["operation"] in notices.DISK_OPERATIONS and (cancelled or result is not None or disk_failure):
            notices.resolve(db, f"job-{job['id']}", "check_lead", now)
        if cancelled:
            db.execute("DELETE FROM designer_order_locks WHERE job_id=?", (job["id"],))
            db.execute("UPDATE designer_jobs SET state='cancelled' WHERE id=?", (job["id"],))
            db.execute(
                "UPDATE designer_outbox SET state='cancelled',retry_at=NULL WHERE id=?", (row["id"],)
            )
            notices.resolve(db, f"job-{job['id']}", row["operation"], now)
            log(db, job["id"], "cancelled", reason="lead_changed")
        elif result is not None:
            advance(db, row, job, result, now)
        else:
            failed(db, row, job, now, permanent, disk_failure, reason)
    return True
