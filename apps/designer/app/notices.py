import json
import time
from datetime import datetime
from zoneinfo import ZoneInfo

import httpx

from . import connections

DISK_OPERATIONS = ("upload_zip", "publish_zip")

LABELS = {
    "technical_error": "Ошибка ТЗ или обработки",
    "offline": "Воркер вне сети",
    "nas_unavailable": "NAS недоступен",
    "recovery": "Требуется сверка публикации",
    "retry_wait": "Технический повтор обработки",
    "intake": "Ошибка приёма amoCRM",
    "start_status": "Ошибка перевода сделки в работу",
    "check_lead": "Ошибка проверки сделки в amoCRM",
    "upload_zip": "Ошибка загрузки на Диск",
    "publish_zip": "Ошибка публикации на Диске",
    "note_link": "Ошибка записи ссылки",
    "note_remaining": "Ошибка записи ТЗ",
    "note_spec": "Ошибка записи примечания для менеджера",
    "clear_field": "Ошибка очистки ТЗ",
    "move_status": "Ошибка перевода сделки",
    "stalled": "Нет прогресса задания",
    "storage": "Недостаточно места",
    "index": "Ошибка индексации",
}


COMPLETED = {
    "start_status": "Сделка взята в работу",
    "upload_zip": "ZIP загружен на Диск",
    "publish_zip": "Получена публичная ссылка",
    "note_link": "Ссылка добавлена в amoCRM",
    "note_remaining": "Добавлено примечание для дизайнера",
    "note_spec": "Добавлено примечание для менеджера",
    "clear_field": "ТЗ очищено",
    "move_status": "Статус сделки обновлён",
}
PROBLEMS = {
    "invalid_spec": "Не удалось прочитать ТЗ. Откройте виджет и пересохраните макеты.",
    "invalid_route": "Поле или статус удалены. Синхронизируйте воронки и проверьте маршрут.",
    "revision_conflict": "Одинаковый ID редакции использован для разных заданий.",
    "publication_absent": "При восстановлении не найдена папка публикации.",
    "source_changed": "Во время работы изменился каталог исходников.",
    "index_unavailable": "Проверьте доступ к исходникам и индекс.",
    "no_space": "Недостаточно места для файлов.",
    "permission_denied": "Проверьте права воркера на исходники и выходную папку.",
    "upload_limit": "ZIP или диагностика превышают лимит загрузки.",
    "rejected_artifact": "One отклонил результат. Проверьте формат и размер файлов.",
    "memory": "Воркера остановила нехватка памяти.",
    "storage_io": "Ошибка чтения или записи. Проверьте доступность папок и свободное место.",
}


STAGES = {
    "render": "подготовка макетов",
    "publication": "подготовка к сохранению",
    "publishing": "сохранение файлов и отправка превью",
    "complete": "подтверждение результата в One",
    "recovery": "сверка сохранённых файлов",
}


def retry_time(timestamp):
    return datetime.fromtimestamp(timestamp, ZoneInfo("Europe/Moscow")).strftime("%d.%m.%Y %H:%M:%S МСК")


def report(db, job_id, *, channel=None):
    job = db.execute("SELECT * FROM designer_jobs WHERE id=?", (job_id,)).fetchone()
    lines = [f"Заказ {job['order_number']} · задание №{job_id}"]
    if job["state"] == "waiting_spec":
        lines.append("Ожидает заполнения ТЗ. Автоматическая проверка раз в минуту.")
        if job["raw_spec"].strip():
            lines.append("Некорректное ТЗ. Проверьте и сохраните его в виджете.")
        else:
            lines.append(f"Пустое ТЗ. Поле сделки {json.loads(job['route'])['spec_field']}.")
    if job["outcome"] == "empty":
        route = json.loads(job["route"])
        lines.append(f"Пустое ТЗ в amoCRM · поле {route['spec_field']} · воронка {route['pipeline_id']}.")
        check = db.execute(
            "SELECT event FROM designer_job_logs WHERE job_id=? AND event IN ('spec_absent','spec_blank')",
            (job_id,),
        ).fetchone()
        if check:
            lines.append(
                "При повторном чтении amoCRM не вернула значение поля."
                if check[0] == "spec_absent" else "При повторном чтении в поле осталась пустая строка."
            )
        if job["state"] == "finished":
            lines.append(
                "Сделка возвращена менеджеру. Проверьте поле в настройках воронки, сохраните ТЗ и повторите запуск."
            )
    if job["worker_id"]:
        lines.append(f"Воркер {job['worker_id']} · запуск {job['generation']}")
    total, ready = db.execute(
        "SELECT count(*),count(result_number) FROM designer_job_items WHERE job_id=?", (job_id,)
    ).fetchone()
    if total and not json.loads(job["route"]).get("search_only"):
        lines.append(f"Подтверждено сохранение {ready} из {total} макетов.")
    if job["state"] in ("processing", "recovery", "publishing", "retry_wait") or job["outcome"] == "error":
        progress = db.execute(
            "SELECT details FROM designer_job_logs WHERE job_id=? AND event='progress' ORDER BY id DESC LIMIT 1",
            (job_id,),
        ).fetchone()
        position = json.loads(progress[0]).get("position") if progress else None
        if position:
            lines.append(f"Последняя строка ТЗ в работе · {position}.")
    pub = db.execute("SELECT folder FROM designer_publications WHERE job_id=?", (job_id,)).fetchone()
    if pub and pub[0]:
        month = json.loads(job["config"]).get("output_month")
        parts = [month, job["order_number"], str(pub[0])]
        lines.append("Папка " + " / ".join(part for part in parts if part))
    if db.execute(
        "SELECT 1 FROM designer_artifacts WHERE job_id=? AND role='preview_zip'", (job_id,)
    ).fetchone():
        lines.append("One получил ZIP с превью.")
    reasons = []
    for row in db.execute("SELECT * FROM designer_outbox WHERE job_id=? ORDER BY id", (job_id,)):
        op = row["operation"]
        if row["state"] == "done":
            lines.append(COMPLETED.get(op, op) + ".")
            if op == "move_status":
                checkpoint = json.loads(row["checkpoint"] or "{}")
                if checkpoint.get("cleared"):
                    lines.append("ТЗ очищено.")
                if checkpoint.get("trigger_reset"):
                    lines.append("Флажок запуска снят.")
        elif row["state"] in ("failed", "unknown"):
            checkpoint = json.loads(row["checkpoint"] or "{}")
            code = checkpoint.get("incident_code", op)
            if channel and incident_channel(code) != channel:
                continue
            reason = checkpoint.get("reason", "")
            reasons.append(f"{LABELS.get(code, code)} · попытка {row['attempts']}. {reason}".strip())
            if row["state"] == "unknown":
                when = " в " + retry_time(row["retry_at"]) if row["retry_at"] else " при следующем опросе"
                reasons.append("Повторная проверка" + when + ".")
    if not reasons:
        error = db.execute(
            """SELECT event, details FROM designer_job_logs WHERE job_id=? AND event IN
               ('invalid_spec','invalid_route','revision_conflict','publication_absent','system_failure')
               ORDER BY id DESC LIMIT 1""",
            (job_id,),
        ).fetchone()
        if error and (job["outcome"] == "error" or job["state"] in ("retry_wait", "recovery")):
            details = json.loads(error["details"])
            code = details.get("code", error["event"])
            if details.get("stage"):
                reasons.append("Этап · " + STAGES.get(details["stage"], "обработка задания") + ".")
            reasons.append(PROBLEMS.get(code, "Ошибка обработки на воркере. Проверьте его журнал."))
        elif job["state"] == "retry_wait":
            reasons.append("Истёк срок аренды задания. Проверьте связь с воркером.")
    if job["state"] == "recovery":
        reasons.append("Проверьте сохранённые файлы и остановку предыдущего воркера.")
    if job["state"] == "retry_wait" and job["retry_at"]:
        reasons.append("Повтор обработки · " + retry_time(job["retry_at"]) + ".")
    if job["mode"] == "production" and job["outcome"] == "error" and job["state"] == "finished":
        reasons.append("Сделка переведена в статус ошибки.")
    return "\n".join(lines + reasons)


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


def incident_channel(code):
    return "work" if code in DISK_OPERATIONS else "technical"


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
        channel = incident_channel(row["code"])
        if row["job_id"]:
            summary = report(db, row["job_id"], channel=channel)
            body = f"{prefix} · {LABELS.get(row['code'], row['code'])}\n{summary}"
        enqueue(db, key, channel, body, row["job_id"], row["id"])
        db.execute("UPDATE designer_incidents SET reminded_at=? WHERE id=?", (now, row["id"]))


def send_one(database, clock=time.time):
    now = int(clock())
    with database.transaction() as db:
        # A webhook offers no read-back. Lost acknowledgements require inspection.
        db.execute(
            "UPDATE designer_messages SET state='unknown' WHERE state='running' AND retry_at<=?", (now,)
        )
        row = db.execute(
            """SELECT m.*,j.lead_id,j.account_id,j.state AS job_state,i.code AS incident_code FROM designer_messages m
            LEFT JOIN designer_jobs j ON j.id=m.job_id
            LEFT JOIN designer_incidents i ON i.id=m.incident_id
            WHERE m.state='pending' AND m.retry_at<=? AND (m.job_id IS NULL OR j.mode='production')
            AND NOT EXISTS (SELECT 1 FROM designer_messages p WHERE p.incident_id=m.incident_id
                AND p.id<m.id AND p.state!='done')
            ORDER BY m.id LIMIT 1""",
            (now,),
        ).fetchone()
        if not row:
            return False
        # A concurrent correction can finish while a previous send is in flight.
        if row["event_key"] == f"wait-spec-{row['job_id']}" and row["job_state"] != "waiting_spec":
            db.execute("UPDATE designer_messages SET state='cancelled' WHERE id=?", (row["id"],))
            return True
        integration = connections.settings(db)
        # Re-evaluate the route for messages queued before an upgrade, only when claimed.
        channel = incident_channel(row["incident_code"]) if row["incident_code"] else row["channel"]
        db.execute(
            "UPDATE designer_messages SET state='running',channel=?,attempts=attempts+1,retry_at=? WHERE id=?",
            (channel, now + 120, row["id"]),
        )
    state = "done"
    try:
        body = row["body"]
        if row["lead_id"] and str(row["account_id"]) == integration["account"]:
            body += f"\n{integration['amo_url']}/leads/detail/{row['lead_id']}"
        connections.send_message(database, channel, body)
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
