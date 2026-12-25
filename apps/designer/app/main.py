import asyncio
import hmac
import json
import logging
import re
import secrets
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Annotated, Literal
from urllib.parse import parse_qs, unquote

from fastapi import (
    APIRouter,
    Depends,
    FastAPI,
    File,
    Form,
    Header,
    HTTPException,
    Request,
    Response,
    UploadFile,
)
from fastapi.exception_handlers import request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from pydantic import Field, PositiveInt

from . import artifacts, connections, delivery, disk_oauth, notices, queue
from .contracts import (
    Code,
    Complete,
    Contract,
    Diagnostics,
    Failure,
    Hash,
    Heartbeat,
    Lease,
    Mode,
    Plan,
    Progress,
    Reconcile,
    Route,
    SearchReport,
    Settings,
    TestJob,
)
from .db import Database, digest, encode
from .intake import (
    catalog_matches,
    consume_one,
    create_job,
    end_wait,
    log,
    read_lead,
    receive,
    snapshot,
    worker_config,
)


class WorkerRegistration(Contract):
    id: Code
    mode: Mode


class Priority(Contract):
    priority: int = Field(ge=-1000, le=1000)


class Pause(Contract):
    paused: bool


class Approval(Contract):
    publication_id: str
    previous_writer_stopped: Literal[True]


class Command(Contract):
    command: Literal["index", "check_update"]


Key = Annotated[str, Header(alias="Idempotency-Key", min_length=1, max_length=160)]
ArtifactRole = Literal["preview_zip", "source", "crop", "result", "markup", "fragments"]


def optional_event_id(fields, key):
    if key not in fields:
        return None
    number = int(fields[key][0])
    if not 0 < number < 2**63:
        raise ValueError("Invalid event identifier")
    return number


def create_app(root=None, *, fetch=None, clock=time.time, poll=True):
    database = Database(root or "/data")
    reader = fetch or (lambda account, lead: read_lead(account, lead, database))

    def tick():
        with database.transaction() as db:
            queue.maintain(db, int(clock()))
            notices.monitor(db, int(clock()))
        return consume_one(database, reader, clock)

    async def consumer(stop, action):
        while not stop.is_set():
            try:
                busy = await asyncio.to_thread(action)
            except Exception:  # noqa: BLE001 -- retry the durable queue after a storage failure
                logging.getLogger(__name__).error("Designer queue maintenance failed")
                busy = False
            if not busy:
                try:
                    await asyncio.wait_for(stop.wait(), timeout=2)
                except TimeoutError:
                    pass

    @asynccontextmanager
    async def lifespan(_):
        database.migrate()
        connections.initialize_key(database)
        stop = asyncio.Event()
        actions = (
            tick,
            lambda: delivery.deliver_one(database, clock),
            lambda: notices.send_one(database, clock),
        )
        tasks = [asyncio.create_task(consumer(stop, action)) for action in actions] if poll else []
        try:
            yield
        finally:
            stop.set()
            await asyncio.gather(*tasks)
            database.engine.dispose()

    app = FastAPI(
        title="BellenneDesigner", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None
    )
    app.state.database = database

    @app.exception_handler(RequestValidationError)
    async def validation_error(request: Request, exc: RequestValidationError):
        if request.url.path == "/admin/connections" or request.url.path.startswith("/admin/disk/"):
            # FastAPI normally echoes the rejected input, including credentials.
            detail = "Проверьте значения полей подключения"
            for error in exc.errors():
                if error["loc"][-1:] == ("artifact_limit",):
                    detail = "Лимит загрузки должен быть целым числом байт больше нуля и меньше 128 МиБ"
                elif error["loc"][-1:] == ("unpacked_limit",):
                    detail = "Укажите допустимое положительное число байт для распаковки"
            return JSONResponse(status_code=422, content={"detail": detail})
        return await request_validation_exception_handler(request, exc)

    def platform_user(request: Request):
        user = request.headers.get("X-Bellenne-User-Id", "").strip()
        if not user:
            raise HTTPException(401, "Platform login required")
        if request.method not in {"GET", "HEAD"}:
            expected = unquote(request.headers.get("X-Bellenne-Csrf-Token", ""))
            supplied = request.headers.get("X-CSRF-Token", "")
            if not expected or not secrets.compare_digest(expected.encode(), supplied.encode()):
                raise HTTPException(403, "Invalid CSRF token")
        return user

    def worker(request: Request):
        scheme, _, token = request.headers.get("Authorization", "").partition(" ")
        if scheme.lower() == "bearer" and token:
            with database.transaction(write=False) as db:
                row = db.execute(
                    "SELECT id,mode FROM designer_workers WHERE token_hash=?", (digest(token),)
                ).fetchone()
                if row:
                    return dict(row)
        raise HTTPException(401, "Worker token required")

    admin_identity = Depends(platform_user)
    admin = APIRouter(dependencies=[admin_identity])
    worker_identity = Depends(worker)
    machine = APIRouter(prefix="/api/v1")
    apps_dir = Path(__file__).resolve().parents[2]
    templates = Jinja2Templates(
        directory=[
            Path(__file__).with_name("templates"),
            apps_dir / "shell/app/templates",
            apps_dir / "pulse/app/templates",
        ]
    )

    @app.get("/healthz")
    def health():
        return {"status": "ok"}

    @admin.get("/")
    def overview(request: Request):
        return templates.TemplateResponse(
            request=request,
            name="overview.html",
            context={
                "title": "Автодизайн",
                "active": "designer",
                "username": unquote(request.headers.get("X-Bellenne-Username", "")),
                "platform_csrf_token": unquote(request.headers.get("X-Bellenne-Csrf-Token", "")),
            },
        )

    @admin.get("/admin/jobs")
    def jobs(before: int | None = None, state: str = "", mode: str = "", q: str = ""):
        with database.transaction(write=False) as db:
            return [
                dict(r)
                for r in db.execute(
                    """SELECT id,order_number,mode,state,outcome,priority,stage,created_at
                FROM designer_jobs WHERE (? IS NULL OR id<?) AND (?='' OR state=?)
                AND (?='' OR mode=?) AND (instr(lower(order_number),lower(?))>0 OR cast(id as text)=?)
                ORDER BY id DESC LIMIT 100""",
                    (before, before, state, state, mode, mode, q, q),
                )
            ]

    @admin.get("/admin/jobs/{job_id}")
    def history(job_id: int):
        with database.transaction(write=False) as db:
            job = db.execute(
                """SELECT id,order_number,mode,state,outcome,lead_id,route,raw_spec,stage,worker_id,generation,
                config,priority FROM designer_jobs WHERE id=?""",
                (job_id,),
            ).fetchone()
            if not job:
                raise HTTPException(404)
            tables = {
                "items": "designer_job_items",
                "events": "designer_job_logs",
                "artifacts": "designer_artifacts",
                "delivery": "designer_outbox",
                "incidents": "designer_incidents",
                "publication": "designer_publications",
                "diagnostics": "designer_diagnostics",
                "messages": "designer_messages",
            }
            return dict(job, report=notices.report(db, job_id)) | {
                key: [
                    dict(r)
                    for r in db.execute(f"SELECT * FROM {table} WHERE job_id=? ORDER BY rowid", (job_id,))
                ]
                for key, table in tables.items()
            }

    @admin.get("/admin/artifacts/{artifact_id}")
    def download(artifact_id: int):
        with database.transaction(write=False) as db:
            row = db.execute(
                """SELECT a.sha256,a.role,j.order_number,p.folder FROM designer_artifacts a
                JOIN designer_jobs j ON j.id=a.job_id
                LEFT JOIN designer_publications p ON p.id=a.publication_id WHERE a.id=?""",
                (artifact_id,),
            ).fetchone()
            if not row:
                raise HTTPException(404)
        path = database.root / "artifacts" / row[0]
        if row["role"] == "preview_zip":
            filename = f"{row['order_number']} {row['folder']}.zip" if row["folder"] else "preview.zip"
            return FileResponse(path, media_type="application/zip", filename=filename)
        with path.open("rb") as stream:
            media = "image/png" if stream.read(8) == b"\x89PNG\r\n\x1a\n" else "image/jpeg"
        return FileResponse(
            path,
            media_type=media,
            headers={"X-Content-Type-Options": "nosniff", "Cache-Control": "no-store"},
        )

    @admin.get("/ui/{name}")
    def ui(name: Literal["designer.css", "designer.js"]):
        return FileResponse(Path(__file__).with_name("templates") / name)

    @admin.get("/admin/connections")
    def integration_status():
        return connections.status(database)

    @admin.put("/admin/connections")
    def configure_integration(data: connections.Credentials):
        connections.save_credentials(database, data)
        return integration_status()

    @admin.post("/admin/disk/authorize")
    def authorize_disk(request: Request, data: disk_oauth.Application):
        return disk_oauth.start(database, request, data)

    @admin.get("/oauth/yandex")
    def authorized_disk(request: Request):
        outcome = disk_oauth.finish(database, request)
        return RedirectResponse(
            f"/designer/?disk={outcome}#settings",
            status_code=303,
            headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"},
        )

    @admin.post("/admin/disk/check")
    def check_disk(data: disk_oauth.TokenCheck):
        try:
            token = data.token.get_secret_value().strip() if data.token else connections.disk_token(database)
            connections.check_disk(token)
        except connections.DiskAccessError as exc:
            raise HTTPException(422, str(exc)) from None
        return {"ok": True}

    @admin.get("/admin/monitor")
    def monitor():
        with database.transaction(write=False) as db:
            return {
                "counts": dict(db.execute("SELECT state,count(*) FROM designer_jobs GROUP BY state")),
                "messages": [
                    dict(r)
                    for r in db.execute(
                        "SELECT * FROM designer_messages WHERE state NOT IN ('done','cancelled') ORDER BY id DESC LIMIT 100"
                    )
                ],
                "incidents": [
                    dict(
                        r,
                        title=notices.LABELS.get(r["code"], r["code"]),
                        report=notices.report(db, r["job_id"]) if r["job_id"] else "",
                    )
                    for r in db.execute(
                        "SELECT * FROM designer_incidents WHERE resolved_at IS NULL ORDER BY id DESC LIMIT 100"
                    )
                ],
            }

    @admin.post("/admin/messages/{message_id}/{decision}")
    def decide(message_id: int, decision: Literal["retry", "confirm"]):
        with database.transaction() as db:
            if not db.execute(
                """UPDATE designer_messages SET state=?,retry_at=0 WHERE id=?
                 AND (state='unknown' OR (state='pending' AND ?='retry'))""",
                ("done" if decision == "confirm" else "pending", message_id, decision),
            ).rowcount:
                queue.conflict("Check message state")
        return {"saved": True}

    @admin.post("/admin/jobs/{job_id}/retry-delivery")
    def retry_delivery(job_id: int):
        with database.transaction() as db:
            if not db.execute(
                """UPDATE designer_outbox SET retry_at=0 WHERE job_id=? AND state='unknown'
                AND EXISTS(SELECT 1 FROM designer_jobs WHERE id=? AND
                    (state IN ('finalizing','waiting_spec') OR (state='processing' AND expires_at IS NULL)))""",
                (job_id, job_id),
            ).rowcount:
                queue.conflict("No failed delivery")
            log(db, job_id, "retry_delivery")
        return {"saved": True}

    @admin.get("/admin/settings")
    def settings():
        with database.transaction(write=False) as db:
            row = db.execute("SELECT paused,version,config FROM designer_settings").fetchone()
            return {
                "version": row["version"],
                "paused": bool(row["paused"]),
                "config": json.loads(row["config"]),
            }

    @admin.put("/admin/settings")
    def set_settings(data: Settings):
        with database.transaction() as db:
            # A mode's old storage may still be in use by an assigned worker.
            current = json.loads(db.execute("SELECT config FROM designer_settings").fetchone()[0])
            config = data.model_dump()
            if (
                any(current.get(m) != config[m] for m in ("production", "test"))
                and db.execute(
                    "SELECT 1 FROM designer_jobs WHERE state IN ('queued','processing','publishing','retry_wait','recovery')"
                ).fetchone()
            ):
                queue.conflict("Drain active jobs before changing roots")
            db.execute("UPDATE designer_settings SET config=?,version=version+1", (encode(config),))
        return {"saved": True}

    @admin.put("/admin/pause")
    def pause(data: Pause):
        with database.transaction() as db:
            db.execute("UPDATE designer_settings SET paused=?", (data.paused,))
        return data

    @admin.post("/admin/catalog/{account}/sync")
    def sync_catalog(account: PositiveInt):
        try:
            with connections.amo_client(account, database) as client:
                fields, statuses = client.load_catalog(presentation=True)
        except Exception as exc:
            raise HTTPException(502, "Cannot load amoCRM catalog") from exc
        catalog = {"fields": fields, "statuses": statuses}
        with database.transaction() as db:
            db.execute(
                """INSERT INTO designer_catalogs(account_id,catalog) VALUES(?,?)
                ON CONFLICT(account_id) DO UPDATE SET catalog=excluded.catalog,synced_at=unixepoch()""",
                (account, encode(catalog)),
            )
        return catalog

    @admin.get("/admin/catalog/{account}")
    def catalog(account: PositiveInt):
        with database.transaction(write=False) as db:
            row = db.execute(
                "SELECT catalog,synced_at FROM designer_catalogs WHERE account_id=?", (account,)
            ).fetchone()
            if not row:
                raise HTTPException(404, "Catalog not synchronized")
            return {**json.loads(row[0]), "synced_at": row[1]}

    @admin.get("/admin/routes")
    def routes():
        with database.transaction(write=False) as db:
            return [
                dict(account_id=r[0], pipeline_id=r[1], **json.loads(r[2]))
                for r in db.execute(
                    "SELECT account_id,pipeline_id,route FROM designer_pipeline_routes ORDER BY 1,2"
                )
            ]

    @admin.put("/admin/routes/{account}/{pipeline}")
    def set_route(account: PositiveInt, pipeline: PositiveInt, data: Route):
        with database.transaction() as db:
            if data.enabled:
                snapshot(db, "production")
                if not catalog_matches(db, account, pipeline, data.model_dump()):
                    raise HTTPException(422, "Unknown amoCRM field, pipeline or status")
            db.execute(
                """INSERT INTO designer_pipeline_routes VALUES(?,?,?,?) ON CONFLICT(account_id,pipeline_id)
                DO UPDATE SET enabled=excluded.enabled,route=excluded.route""",
                (account, pipeline, data.enabled, encode(data.model_dump())),
            )
        return data

    @admin.post("/admin/test-jobs", status_code=201)
    def test_job(data: TestJob):
        with database.transaction() as db:
            return {
                "job_id": create_job(
                    db,
                    "test",
                    data.order_number,
                    data.spec,
                    data.spec.model_dump_json(),
                    {"search_only": True} if data.search_only else {},
                )
            }

    @admin.post("/admin/jobs/{job_id}/priority")
    def priority(job_id: int, data: Priority):
        with database.transaction() as db:
            if not db.execute(
                "UPDATE designer_jobs SET priority=? WHERE id=? AND state='queued'", (data.priority, job_id)
            ).rowcount:
                queue.conflict("Expected queued job")
            log(db, job_id, "priority", priority=data.priority)
        return data

    @admin.post("/admin/jobs/{job_id}/cancel")
    def cancel(job_id: int):
        with database.transaction() as db:
            if db.execute(
                "SELECT 1 FROM designer_jobs WHERE id=? AND state='waiting_spec'", (job_id,)
            ).fetchone():
                end_wait(db, job_id, int(clock()), cancel_reason="admin")
                return {"state": "cancelled"}
            if not db.execute(
                "UPDATE designer_jobs SET state='cancelled' WHERE id=? AND state='queued'", (job_id,)
            ).rowcount:
                queue.conflict("Expected queued job")
            log(db, job_id, "cancelled")
        return {"state": "cancelled"}

    @admin.post("/admin/jobs/{job_id}/retry")
    def retry(job_id: int):
        with database.transaction() as db:
            if not db.execute(
                """UPDATE designer_jobs SET state='queued',retry_at=NULL
                    WHERE id=? AND state='retry_wait'""",
                (job_id,),
            ).rowcount:
                queue.conflict("Expected job waiting for technical retry")
            log(db, job_id, "queued", reason="admin_retry")
        return {"state": "queued"}

    @admin.post("/admin/jobs/{job_id}/approve-recovery")
    def approve(job_id: int, data: Approval):
        with database.transaction() as db:
            if not db.execute(
                """UPDATE designer_publications SET recovery_approved=1 WHERE id=? AND job_id=?
                AND EXISTS(SELECT 1 FROM designer_jobs WHERE id=? AND state='recovery')""",
                (data.publication_id, job_id, job_id),
            ).rowcount:
                queue.conflict("Expected held publication")
            log(db, job_id, "previous_writer_stopped")
        return {"approved": True}

    @admin.get("/admin/workers")
    def workers():
        with database.transaction(write=False) as db:
            return [
                dict(r)
                for r in db.execute(
                    "SELECT id,mode,version,last_seen,p.worker_id IS NOT NULL AS paused FROM designer_workers w LEFT JOIN designer_pauses p ON p.worker_id=w.id ORDER BY id"
                )
            ]

    @admin.put("/admin/workers/{worker_id}/pause")
    def worker_pause(worker_id: str, data: Pause):
        with database.transaction() as db:
            if not db.execute("SELECT 1 FROM designer_workers WHERE id=?", (worker_id,)).fetchone():
                raise HTTPException(404)
            if data.paused:
                db.execute("INSERT OR IGNORE INTO designer_pauses VALUES(?)", (worker_id,))
            else:
                db.execute("DELETE FROM designer_pauses WHERE worker_id=?", (worker_id,))
        return data

    @admin.post("/admin/jobs/{job_id}/alias/{position}/{candidate}")
    def confirm_alias(job_id: int, position: PositiveInt, candidate: int, user=admin_identity):
        with database.transaction() as db:
            row = db.execute(
                """SELECT j.worker_id,j.config,i.layout,i.result FROM designer_jobs j
                JOIN designer_job_items i ON i.job_id=j.id WHERE j.id=? AND i.position=?
                AND j.mode='test' AND j.stage='search_checked' AND j.state='finished'""",
                (job_id, position),
            ).fetchone()
            if not row:
                raise HTTPException(404)
            report = json.loads(row["result"])
            if report["method"] != "fuzzy" or not 0 <= candidate < len(report["candidates"]):
                raise HTTPException(422, "Expected fuzzy candidate")
            command_id = db.execute(
                "INSERT INTO designer_worker_commands(worker_id,command) VALUES(?,'alias')",
                (row["worker_id"],),
            ).lastrowid
            db.execute(
                "INSERT INTO designer_alias_commands VALUES(?,?,?,?,?)",
                (
                    command_id,
                    json.loads(row["config"])["source_root"],
                    json.loads(row["layout"])["query"],
                    report["candidates"][candidate]["path"],
                    user,
                ),
            )
            log(db, job_id, "alias_confirmed", position=position, candidate=candidate)
        return {"id": command_id}

    @admin.post("/admin/workers", status_code=201)
    def register(data: WorkerRegistration):
        clear = secrets.token_urlsafe(32)
        with database.transaction() as db:
            if not db.execute(
                "INSERT OR IGNORE INTO designer_workers(id,token_hash,mode) VALUES(?,?,?)",
                (data.id, digest(clear), data.mode),
            ).rowcount:
                queue.conflict("Worker already registered")
        return {"id": data.id, "token": clear}

    @admin.post("/admin/workers/{worker_id}/commands")
    def command(worker_id: str, data: Command):
        with database.transaction() as db:
            if not db.execute("SELECT id FROM designer_workers WHERE id=?", (worker_id,)).fetchone():
                raise HTTPException(404)
            return {
                "id": db.execute(
                    "INSERT INTO designer_worker_commands(worker_id,command) VALUES(?,?)",
                    (worker_id, data.command),
                ).lastrowid
            }

    @admin.get("/admin/inbox")
    def inbox():
        with database.transaction(write=False) as db:
            return [dict(r) for r in db.execute("SELECT * FROM designer_inbox ORDER BY id DESC LIMIT 100")]

    def webhook_account(db, secret_hash):
        row = connections.settings(db)
        if not row["account"] or not hmac.compare_digest(secret_hash, row["webhook_sha256"]):
            raise HTTPException(404)
        return row["account"]

    @app.post("/webhooks/amocrm/{secret}", status_code=202)
    async def webhook(secret: str, request: Request):
        secret_hash = digest(secret)

        def verify():
            with database.transaction(write=False) as db:
                return webhook_account(db, secret_hash)

        account = await asyncio.to_thread(verify)
        body = bytearray()
        async for block in request.stream():
            if len(body) + len(block) > 262144:
                raise HTTPException(413)
            body.extend(block)
        try:
            fields = parse_qs(body.decode(), max_num_fields=4096)
            if fields.get("account[id]", [account]) != [account]:
                raise ValueError()
            events = []
            for name, ids in fields.items():
                match = re.fullmatch(r"(leads\[status\]\[\d+\])\[id\]", name)
                if not match:
                    continue
                lead = int(ids[0])
                if lead <= 0 or lead > 2**63 - 1:
                    raise ValueError()
                prefix = match[1]
                # Distinguish deliveries when amo supplies an event identity.
                event = fields.get(prefix + "[event_id]", [None])[0]
                if not event and fields.get(prefix + "[last_modified]"):
                    event = digest(
                        encode(
                            {k[len(prefix) :]: v for k, v in fields.items() if k.startswith(prefix + "[")}
                        )
                    )

                events.append(
                    (
                        lead,
                        event,
                        optional_event_id(fields, prefix + "[pipeline_id]"),
                        optional_event_id(fields, prefix + "[status_id]"),
                    )
                )
        except (UnicodeError, ValueError, IndexError):
            raise HTTPException(422, "Invalid amoCRM event") from None

        def persist_events():
            with database.transaction() as db:
                if webhook_account(db, secret_hash) != account:
                    raise HTTPException(404)
                for item in events:
                    receive(db, int(account), *item)

        await asyncio.to_thread(persist_events)
        return {"accepted": len(events)}

    @machine.get("/config")
    def config(w=worker_identity):
        with database.transaction(write=False) as db:
            return worker_config(db, w["id"], snapshot(db, w["mode"]))

    @machine.post("/workers/heartbeat")
    def heartbeat(data: Heartbeat, w=worker_identity):
        now = int(clock())
        with database.transaction() as db:
            expires = None
            if data.lease:
                job = queue.job_for(db, data.job_id, w["id"])
                queue.verify(db, job, data.lease, now)
                expires = now + json.loads(job["config"])["lease_seconds"]
                db.execute("UPDATE designer_jobs SET expires_at=? WHERE id=?", (expires, job["id"]))
            db.execute(
                "UPDATE designer_workers SET last_seen=?,version=?,capabilities=? WHERE id=?",
                (now, data.version, encode(data.capabilities), w["id"]),
            )
            if w["mode"] == "production":
                subject = "worker-" + w["id"]
                for code in ("nas_unavailable", "storage", "index"):
                    if code == data.fault:
                        notices.incident(db, subject, code, now)
                    else:
                        notices.resolve(db, subject, code, now)
            db.executemany(
                "UPDATE designer_worker_commands SET acknowledged=1 WHERE worker_id=? AND id=?",
                [(w["id"], i) for i in data.acknowledged],
            )
            commands = [
                dict(r)
                for r in db.execute(
                    """SELECT id,command,root,query,target FROM designer_worker_commands LEFT JOIN designer_alias_commands ON command_id=id
                WHERE worker_id=? AND acknowledged=0 ORDER BY id""",
                    (w["id"],),
                )
            ]
            version = db.execute("SELECT version FROM designer_settings").fetchone()[0]
            return {
                "server_time": now,
                "expires_at": expires,
                "config_version": version,
                "commands": commands,
            }

    @machine.post("/jobs/claim")
    def claim(w=worker_identity):
        with database.transaction() as db:
            result = queue.claim(db, w, int(clock()))
            return result or Response(status_code=204)

    @machine.post("/jobs/claim-search")
    def claim_search(w=worker_identity):
        if w["mode"] != "test":
            raise HTTPException(403, "Search diagnostics require a test worker")
        with database.transaction() as db:
            return queue.claim(db, w, int(clock()), search_only=True) or Response(status_code=204)

    def mutation(w, job_id, name, key, data, handler):
        with database.transaction() as db:
            return queue.mutate(db, w["id"], job_id, name, key, data, int(clock()), handler)

    @machine.post("/jobs/{job_id}/progress")
    def progress(job_id: int, data: Progress, key: Key, w=worker_identity):
        return mutation(w, job_id, "progress", key, data, queue.progress)

    @machine.post("/jobs/{job_id}/search-report")
    def search_report(job_id: int, data: SearchReport, key: Key, w=worker_identity):
        return mutation(w, job_id, "search-report", key, data, queue.search_report)

    @machine.post("/jobs/{job_id}/diagnostics")
    def diagnostics(job_id: int, data: Diagnostics, key: Key, w=worker_identity):
        return mutation(w, job_id, "diagnostics", key, data, queue.diagnostics)

    @machine.post("/jobs/{job_id}/publication")
    def publication(job_id: int, data: Plan, key: Key, w=worker_identity):
        return mutation(w, job_id, "publication", key, data, queue.publication)

    @machine.post("/jobs/{job_id}/complete")
    def complete(job_id: int, data: Complete, key: Key, w=worker_identity):
        return mutation(w, job_id, "complete", key, data, queue.complete)

    @machine.post("/jobs/{job_id}/fail")
    def fail(job_id: int, data: Failure, key: Key, w=worker_identity):
        return mutation(w, job_id, "fail", key, data, queue.fail)

    @machine.post("/jobs/{job_id}/reconcile")
    def reconcile(job_id: int, data: Reconcile, w=worker_identity):
        with database.transaction() as db:
            queue.maintain(db, int(clock()))
            return queue.reconcile(db, queue.job_for(db, job_id, w["id"]), data, int(clock()))

    @machine.post("/jobs/{job_id}/artifacts")
    def upload(
        job_id: int,
        key: Key,
        role: Annotated[ArtifactRole, Form()],
        size: Annotated[PositiveInt, Form()],
        sha256: Annotated[Hash, Form()],
        generation: Annotated[PositiveInt, Form()],
        lease_token: Annotated[str, Form(max_length=128)],
        file: Annotated[UploadFile, File()],
        position: Annotated[PositiveInt | None, Form()] = None,
        w=worker_identity,
    ):
        lease = Lease(generation=generation, lease_token=lease_token)
        meta = [role, size, sha256, position]
        with database.transaction(write=False) as db:
            job = queue.job_for(db, job_id, w["id"])
            saved = db.execute(
                """SELECT 1 FROM designer_operations WHERE job_id=? AND operation='artifacts'
                AND key=?""",
                (job_id, key),
            ).fetchone()
            if not saved:
                queue.verify(db, job, lease, int(clock()))
            _, count = artifacts.authorize(db, job, role, position)
            limits = connections.settings(db)
        with artifacts.stage(database.root, file.file, size, sha256, limits["artifact_limit"]) as path:
            entries = None
            if role == "preview_zip":
                entries = artifacts.archive_entries(path, limits["unpacked_limit"], count)
            else:
                artifacts.image_type(path, {"JPEG", "PNG"}, 4_000_000)

            def save(db, job, _, now):
                return artifacts.accept(db, job, role, position, sha256, size, path, entries)

            with database.transaction() as db:
                return queue.mutate(
                    db, w["id"], job_id, "artifacts", key, lease, int(clock()), save, extra=meta
                )

    app.include_router(admin)
    app.include_router(machine)
    return app


app = create_app()
