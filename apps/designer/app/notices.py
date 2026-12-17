import json
import time

import httpx

from . import connections

LABELS = {
    "technical_error": "Ошибка ТЗ или обработки",
    "offline": "Воркер вне сети",
    "nas_unavailable": "NAS недоступен",
    "recovery": "Требуется сверка публикации",
    "retry_wait": "Технический повтор обработки",
    "intake": "Ошибка приёма amoCRM",
    "upload_zip": "Ошибка загрузки на Диск",
    "publish_zip": "Ошибка публикации на Диске",
    "note_link": "Ошибка записи ссылки",
    "note_remaining": "Ошибка записи ТЗ",
    "clear_field": "Ошибка очистки ТЗ",
    "move_status": "Ошибка перевода сделки",
    "stalled": "Нет прогресса задания",
    "storage": "Недостаточно места",
    "index": "Ошибка индексации",
}


def enqueue(db, key, channel, body, job_id=None, incident_id=None):
    db.execute(
        """INSERT OR IGNORE INTO designer_messages(event_key,channel,body,job_id,incident_id)
        VALUES(?,?,?,?,?)""",
        (key, channel, body, job_id, incident_id),
    )


def incident(db, subject, code, now, job_id=None):
    db.execute(
        """INSERT OR IGNORE INTO designer_incidents(subject,code,opened_at,job_id)
                  VALUES(?,?,?,?)""",
        (subject, code, now, job_id),
    )


def resolve(db, subject, code, now):
    db.execute(
        """UPDATE designer_incidents SET resolved_at=?
        WHERE subject=? AND code=? AND resolved_at IS NULL""",
        (now, subject, code),
    )


def monitor(db, now):
    config = json.loads(db.execute("SELECT config FROM designer_settings").fetchone()[0])
    active = set()
    for worker in db.execute(
        "SELECT id,last_seen FROM designer_workers WHERE mode='production' AND last_seen IS NOT NULL"
    ):
        if worker["last_seen"] + config.get("offline_seconds", 300) < now:
            active.add(("worker-" + worker["id"], "offline", None))
    for job in db.execute(
        "SELECT id,state FROM designer_jobs WHERE mode='production' AND state IN ('recovery','retry_wait')"
    ):
        active.add((f"job-{job['id']}", job["state"], job["id"]))
    for job in db.execute(
        """SELECT j.id FROM designer_jobs j
        WHERE j.mode='production' AND j.state IN ('processing','publishing')
        AND (SELECT created_at FROM designer_job_logs WHERE job_id=j.id ORDER BY id DESC LIMIT 1)<?""",
        (now - config.get("stall_seconds", 3600),),
    ):
        active.add((f"job-{job['id']}", "stalled", job["id"]))
    if db.execute("SELECT 1 FROM designer_inbox WHERE error IS NOT NULL AND state='pending'").fetchone():
        active.add(("amoCRM", "intake", None))
    for subject, code, job_id in active:
        incident(db, subject, code, now, job_id)
    for row in db.execute("""SELECT * FROM designer_incidents WHERE resolved_at IS NULL
          AND code IN ('offline','recovery','retry_wait','intake','stalled')""").fetchall():
        if (row["subject"], row["code"], row["job_id"]) not in active:
            resolve(db, row["subject"], row["code"], now)
    interval = config.get("reminder_minutes", 60) * 60
    for row in db.execute(
        """SELECT i.* FROM designer_incidents i LEFT JOIN designer_jobs j ON j.id=i.job_id
            WHERE (i.job_id IS NULL OR j.mode='production') AND
            ((resolved_at IS NULL AND (reminded_at IS NULL OR reminded_at<=?))
              OR (resolved_at IS NOT NULL AND reminded_at IS NOT NULL AND reminded_at<resolved_at))""",
        (now - interval,),
    ).fetchall():
        key = f"incident-{row['id']}"
        if row["resolved_at"] is not None:
            prefix = "Восстановлено"
            key += "-resolved"
        elif row["reminded_at"] is not None:
            if (
                row["code"] == "technical_error"
                or db.execute(
                    "SELECT 1 FROM designer_messages WHERE incident_id=? AND state!='done'", (row["id"],)
                ).fetchone()
            ):
                continue
            prefix = "Напоминание"
            key += f"-{now}"
        else:
            prefix = "Автодизайн"
        body = f"{prefix} · {row['subject'] or row['job_id']} · {LABELS.get(row['code'], row['code'])}"
        enqueue(db, key, "technical", body, row["job_id"], row["id"])
        db.execute("UPDATE designer_incidents SET reminded_at=? WHERE id=?", (now, row["id"]))


def send_one(database, clock=time.time):
    now = int(clock())
    with database.transaction() as db:
        # A webhook offers no read-back. Lost acknowledgements require inspection.
        db.execute(
            "UPDATE designer_messages SET state='unknown' WHERE state='running' AND retry_at<=?", (now,)
        )
        row = db.execute(
            """SELECT m.*,j.lead_id,j.account_id FROM designer_messages m LEFT JOIN designer_jobs j ON j.id=m.job_id
            WHERE m.state='pending' AND m.retry_at<=? AND (m.job_id IS NULL OR j.mode='production')
            AND NOT EXISTS (SELECT 1 FROM designer_messages p WHERE p.incident_id=m.incident_id
                AND p.id<m.id AND p.state!='done')
            ORDER BY m.id LIMIT 1""",
            (now,),
        ).fetchone()
        if not row:
            return False
        integration = connections.settings(db)
        db.execute(
            "UPDATE designer_messages SET state='running',attempts=attempts+1,retry_at=? WHERE id=?",
            (now + 120, row["id"]),
        )
    state = "done"
    try:
        body = row["body"]
        if row["lead_id"] and str(row["account_id"]) == integration["account"]:
            body += f"\n{integration['amo_url']}/leads/detail/{row['lead_id']}"
        connections.send_message(database, row["channel"], body)
    except (
        httpx.ReadError,
        httpx.ReadTimeout,
        httpx.WriteError,
        httpx.WriteTimeout,
        httpx.RemoteProtocolError,
    ):
        state = "unknown"
    except Exception:  # noqa: BLE001 -- never persist provider text or the webhook URL
        state = "pending"
    with database.transaction() as db:
        db.execute(
            """UPDATE designer_messages SET state=?,retry_at=?
             WHERE id=? AND attempts=? AND state='running'""",
            (state, now + min(3600, 30 * 2 ** min(7, row["attempts"])), row["id"], row["attempts"] + 1),
        )
    return True
