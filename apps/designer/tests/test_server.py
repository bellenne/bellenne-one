import hashlib
import io
import json
import tempfile
import time
import unittest
import zipfile
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC
from pathlib import Path
from unittest.mock import Mock, patch
from uuid import uuid4

from fastapi.testclient import TestClient
from PIL import Image

from apps.designer.app.db import Database
from apps.designer.app.intake import consume_one, read_lead
from apps.designer.app.main import create_app

API = "/api/v1"
ADMIN = {
    "X-Bellenne-User-Id": "41",
    "X-Bellenne-Csrf-Token": "session-csrf",
    "X-CSRF-Token": "session-csrf",
}
ROUTE = {
    "input_status": 10,
    "success": 20,
    "designer": 30,
    "error": 50,
    "spec_field": 60,
}
CONFIG = {
    "production": {"source_root": r"\\sample\source", "output_root": r"\\sample\out"},
    "test": {"source_root": r"\\sandbox\source", "output_root": r"\\sandbox\out"},
    "lease_seconds": 20,
    "heartbeat_seconds": 5,
    "retry_seconds": [2],
}


def spec(n=1):
    return {
        "version": 1,
        "request_id": str(uuid4()),
        "layouts": [{"query": "sample", "width": 40, "height": 60} for _ in range(n)],
    }


def field(key, value):
    return {"field_id": key, "values": [{"value": value}]}


def sha(data):
    return hashlib.sha256(data).hexdigest()


def jpeg():
    buf = io.BytesIO()
    Image.new("RGB", (8, 8)).save(buf, format="JPEG")
    return buf.getvalue()


def result(position=1, number=11):
    base = f"Макет {number} 40 х 60"
    image = jpeg()
    names = [base + ".jpg", f"фрагменты макета {number}.jpg"]
    files = {"Исходник/" + base + ".tiff": sha(b"local-only TIFF")}
    files.update({"Превью/" + name: sha(image) for name in names})
    return {"position": position, "number": number, "files": files}, {name: image for name in names}


def archive(entries):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, data in entries.items():
            archive.writestr(name, data)
    return buf.getvalue()


class DesignerFixture(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.now = 1000
        self.crm = Mock(name="read_amo_lead")
        # In-process ASGI requests only. Unexpected vendor HTTP calls fail the test.
        self.http = patch("httpx.HTTPTransport.handle_request", side_effect=AssertionError("External HTTP"))
        self.transport = self.http.start()
        self.addCleanup(self.http.stop)
        self.addCleanup(self.transport.assert_not_called)
        self.app = create_app(self.temp.name, fetch=self.crm, clock=lambda: self.now, poll=False)
        self.client = self.enterContext(TestClient(self.app))
        self.db = self.app.state.database
        self.admin(
            "PUT", "/admin/connections",
            {"account": "1", "amo_url": "https://sample.amocrm.ru", "webhook_secret": "synthetic"},
        )
        self.admin("PUT", "/admin/settings", CONFIG)
        self.admin("PUT", "/admin/routes/1/2", dict(ROUTE, enabled=True))

    def admin(self, method, path, data=None):
        r = self.client.request(method, path, json=data, headers=ADMIN)
        self.assertLess(r.status_code, 300, r.text)
        return r.json()

    def worker(self, mode="production", name="worker"):
        token = self.admin("POST", "/admin/workers", {"id": name, "mode": mode})["token"]
        return {"Authorization": "Bearer " + token}

    def ingest(self, raw, lead=3, status=10, pipeline=2, event=None, *, settle=True, trigger=None):
        if isinstance(raw, dict):
            raw = json.dumps(raw)
        self.crm.return_value = {
            "id": lead,
            "pipeline_id": pipeline,
            "status_id": status,
            "custom_fields_values": [field(60, raw)],
        }
        if trigger is not None:
            self.crm.return_value["custom_fields_values"].append(field(71, trigger))
        data = {"account[id]": "1", "leads[status][0][id]": str(lead)}
        if event:
            data["leads[status][0][event_id]"] = event
        r = self.client.post("/webhooks/amocrm/synthetic", data=data)
        self.assertEqual(r.status_code, 202, r.text)
        consume_one(self.db, self.crm, lambda: self.now)
        if settle and isinstance(raw, str) and not raw.strip():
            for delay in (3, 7):
                if self.admin("GET", "/admin/inbox")[0]["state"] != "pending":
                    break
                self.now += delay
                consume_one(self.db, self.crm, lambda: self.now)
        return self.admin("GET", "/admin/inbox")[0]["job_id"]

    def claim(self, w):
        r = self.client.post(API + "/jobs/claim", headers=w)
        self.assertEqual(r.status_code, 200, r.text)
        return r.json()

    def post(self, w, j, action, extra, key="key", expected=200):
        body = {k: j[k] for k in ("generation", "lease_token")}
        r = self.client.post(
            f"{API}/jobs/{j['job_id']}/{action}", headers=w | {"Idempotency-Key": key}, json=body | extra
        )
        self.assertEqual(r.status_code, expected, r.text)
        return r.json()

    def upload(self, w, j, data, key="upload", expected=200, role="preview_zip", position=None):
        form = {k: j[k] for k in ("generation", "lease_token")}
        form.update(role=role, size=len(data), sha256=sha(data))
        if position:
            form["position"] = position
        r = self.client.post(
            f"{API}/jobs/{j['job_id']}/artifacts",
            headers=w | {"Idempotency-Key": key},
            data=form,
            files={"file": ("upload", data)},
        )
        self.assertEqual(r.status_code, expected, r.text)
        return r.json()

    def detail(self, job):
        return self.admin("GET", f"/admin/jobs/{job}")


class Designer(DesignerFixture):
    def test_migration_upgrade_repeat_and_checksum(self):
        # Upgrade an actual v2 snapshot containing an in-flight job.
        self.ingest(spec())
        j = self.claim(self.worker())
        backup = Path(self.temp.name) / "backup"
        backup.mkdir()
        import sqlite3

        dst = sqlite3.connect(backup / "designer.sqlite")
        with self.db.transaction(write=False) as db:
            db.driver_connection.backup(dst)
        dst.close()
        restored = Database(backup)
        with restored.transaction() as db:
            for table in (
                "designer_disk_authorizations",
                "designer_connection_settings",
                "designer_connections",
                "designer_pauses",
                "designer_alias_commands",
                "designer_messages",
                "designer_diagnostics",
                "designer_artifacts",
                "designer_publications",
                "designer_outbox",
                "designer_incidents",
            ):
                db.execute("DROP TABLE " + table)
            db.execute("ALTER TABLE designer_inbox DROP COLUMN empty_checks")
            db.execute("DELETE FROM designer_schema_versions WHERE version>='003'")
        restored.migrate()
        restored.migrate()
        with restored.transaction() as db:
            self.assertEqual(
                db.execute("SELECT state FROM designer_jobs WHERE id=?", (j["job_id"],)).fetchone()[0],
                "processing",
            )
            self.assertEqual(db.execute("SELECT count(*) FROM designer_schema_versions").fetchone()[0], 11)
            db.execute("UPDATE designer_schema_versions SET checksum='broken' WHERE version LIKE '002%'")
        with self.assertRaisesRegex(RuntimeError, "checksum"):
            restored.migrate()

    def test_height_limit_upgrade_and_legacy_worker(self):
        job_id = self.ingest(spec())
        previous = self.admin("GET", "/admin/settings")
        with self.db.transaction() as db:
            db.execute("DELETE FROM designer_schema_versions WHERE version='010_height_limit_cm'")
            for table in ("designer_settings", "designer_jobs"):
                db.execute(
                    f"""UPDATE {table} SET config=json_set(config,
                    '$.max_height_increase_cm',110,'$.max_height_increase_percent',30)"""
                )
        self.db.migrate()
        self.db.migrate()
        settings = self.admin("GET", "/admin/settings")
        self.assertEqual(settings["version"], previous["version"] + 1)
        self.assertEqual(settings["config"], previous["config"])
        self.assertEqual(settings["config"]["max_height_increase_cm"], 150)
        self.assertNotIn("max_height_increase_percent", settings["config"])

        worker = self.worker()
        config = self.client.get(API + "/config", headers=worker).json()
        claimed = self.claim(worker)
        self.assertEqual(claimed["job_id"], job_id)
        for limits in (config, claimed["config"]):
            self.assertEqual(limits["max_height_increase_cm"], 150)
            self.assertGreaterEqual(limits["max_height_increase_percent"] / 100, 150 * 72 / 2.54)
        with self.db.transaction(write=False) as db:
            stored = json.loads(db.execute("SELECT config FROM designer_jobs WHERE id=?", (job_id,)).fetchone()[0])
            self.assertEqual(stored["max_height_increase_cm"], 150)
            self.assertNotIn("max_height_increase_percent", stored)

    def test_height_limit_legacy_form_and_explicit_limit(self):
        for sent, expected in (
            ({"max_height_increase_cm": 110, "max_height_increase_percent": 30}, 150),
            ({"max_height_increase_cm": 120, "max_height_increase_percent": 20}, 120),
            ({"max_height_increase_cm": 110}, 110),
        ):
            self.admin("PUT", "/admin/settings", CONFIG | sent)
            config = self.admin("GET", "/admin/settings")["config"]
            self.assertEqual(config["max_height_increase_cm"], expected)
            self.assertNotIn("max_height_increase_percent", config)

    def test_platform_session_and_csrf(self):
        other_user = ADMIN | {"X-Bellenne-User-Id": "99"}
        for path in ("/", "/ui/designer.js", "/admin/jobs", "/admin/settings", "/admin/connections"):
            self.assertEqual(self.client.get(path).status_code, 401)
            self.assertEqual(self.client.get(path, headers=other_user).status_code, 200)
        self.assertEqual(self.client.get("/admin/artifacts/1").status_code, 401)
        self.assertEqual(self.client.get("/admin/artifacts/1", headers=other_user).status_code, 404)
        pause = {"paused": True}
        self.assertEqual(self.client.put("/admin/pause", json=pause).status_code, 401)
        for headers in ({"X-Bellenne-User-Id": "99"}, other_user | {"X-CSRF-Token": "invalid"}):
            self.assertEqual(self.client.put("/admin/pause", headers=headers, json=pause).status_code, 403)
        self.assertEqual(self.client.put("/admin/pause", headers=other_user, json=pause).status_code, 200)
        self.assertIn("Автодизайн", self.client.get("/", headers=ADMIN).text)

    def test_worker_and_webhook_provisioning(self):
        self.assertEqual(self.client.get(API + "/config", headers=ADMIN).status_code, 401)
        self.assertEqual(self.client.post("/webhooks/amocrm/wrong").status_code, 404)
        self.assertEqual(
            self.client.post("/webhooks/amocrm/synthetic", data={"account[id]": "9"}).status_code, 422
        )
        w = self.worker()
        self.assertNotIn("token", str(self.admin("GET", "/admin/workers")))
        self.assertNotIn("test", self.client.get(API + "/config", headers=w).json())

    def test_routing_empty_invalid_conflict_and_dedupe(self):
        self.assertIsNone(self.ingest(spec(), status=20))
        self.admin("PUT", "/admin/routes/1/5", ROUTE)
        self.assertIsNone(self.ingest(spec(), pipeline=5))
        other = dict(ROUTE, enabled=True, manager=44)
        self.assertNotIn("manager", self.admin("PUT", "/admin/routes/1/5", other))
        j = self.detail(self.ingest("", pipeline=5))
        self.assertEqual((j["state"], j["outcome"]), ("waiting_spec", None))
        self.assertEqual(j["order_number"], "3")
        self.assertEqual(j["delivery"][0]["operation"], "note_spec")
        for bad in ("broken", dict(spec(), layouts=[]), dict(spec(), version=999)):
            same = self.detail(self.ingest(bad, pipeline=5))
            self.assertEqual(same["id"], j["id"])
            self.assertEqual(len(same["delivery"]), 1)
            self.assertEqual(same["messages"], [])
        revision = spec()
        first = self.ingest(revision, pipeline=5, event="same")
        self.assertEqual(first, j["id"])
        self.assertEqual(first, self.ingest(revision, event="same"))
        self.assertEqual(first, self.ingest(revision))
        revision["layouts"][0]["width"] = 120
        j = self.detail(self.ingest(revision))
        self.assertEqual(j["outcome"], "error")
        self.assertEqual(self.detail(first)["state"], "queued")

    def test_empty_webhook_short_delay_avoids_premature_alert(self):
        self.assertIsNone(self.ingest("", settle=False))
        self.assertFalse(self.admin("GET", "/admin/jobs"))
        self.now += 3
        self.assertTrue(consume_one(self.db, self.crm, lambda: self.now))
        self.assertFalse(self.admin("GET", "/admin/jobs"))
        self.crm.return_value["custom_fields_values"] = [field(60, json.dumps(spec()))]
        self.now += 7
        self.assertTrue(consume_one(self.db, self.crm, lambda: self.now))
        job = self.detail(self.admin("GET", "/admin/inbox")[0]["job_id"])
        self.assertEqual(job["state"], "queued")
        self.assertEqual(job["delivery"] + job["messages"], [])

    def test_empty_checks_survive_restart_and_transport_failure(self):
        self.assertIsNone(self.ingest(None, settle=False))
        self.now += 3
        self.crm.side_effect = TimeoutError()
        consume_one(self.db, self.crm, lambda: self.now)
        self.crm.side_effect = None
        self.now += 20
        db = Database(self.temp.name)
        self.addCleanup(db.engine.dispose)
        db.migrate()
        consume_one(db, self.crm, lambda: self.now)
        self.assertFalse(self.admin("GET", "/admin/jobs"))
        self.now += 7
        consume_one(db, self.crm, lambda: self.now)
        job = self.detail(self.admin("GET", "/admin/inbox")[0]["job_id"])
        self.assertEqual(job["state"], "waiting_spec")
        self.assertIn("Пустое ТЗ", job["report"])
        self.assertIn("spec_absent", [event["event"] for event in job["events"]])

    def test_wait_persists_across_restart_and_only_checks_waiting_leads(self):
        job = self.ingest("invalid", lead=5)
        self.ingest(spec(), lead=7)
        db = Database(self.temp.name)
        self.addCleanup(db.engine.dispose)
        db.migrate()
        self.crm.reset_mock()
        self.now += 59
        self.assertFalse(consume_one(db, self.crm, lambda: self.now))
        self.now += 1
        self.crm.side_effect = TimeoutError()
        self.assertTrue(consume_one(db, self.crm, lambda: self.now))
        self.assertEqual(self.detail(job)["state"], "waiting_spec")
        self.crm.side_effect = None
        self.crm.return_value["id"] = 5
        revision = spec(2)
        self.crm.return_value["custom_fields_values"] = [field(60, json.dumps(revision))]
        self.now += 60
        self.assertTrue(consume_one(db, self.crm, lambda: self.now))
        self.assertEqual([call.args for call in self.crm.call_args_list], [(1, 5), (1, 5)])
        corrected = self.detail(job)
        self.assertEqual(corrected["state"], "queued")
        self.assertEqual(json.loads(corrected["raw_spec"]), revision)
        self.assertEqual(len(corrected["items"]), 2)
        self.now += 600
        self.assertFalse(consume_one(db, self.crm, lambda: self.now))
        self.assertEqual(self.ingest(revision, lead=5), job)
        self.assertEqual(len(self.admin("GET", "/admin/jobs")), 2)

    def test_wait_cancelled_even_if_a_valid_spec_arrives_with_the_change(self):
        url = "/admin/routes/1/2"
        self.admin("PUT", url, dict(ROUTE, enabled=True, trigger_field=71))
        for lead, pipeline, status, checked in ((3, 2, 20, True), (4, 3, 10, True), (5, 2, 10, False)):
            with self.subTest(lead=lead):
                job = self.ingest("bad", lead=lead, trigger=True)
                self.crm.return_value.update(
                    pipeline_id=pipeline, status_id=status,
                    custom_fields_values=[field(60, json.dumps(spec())), field(71, checked)],
                )
                self.now += 60
                self.assertTrue(consume_one(self.db, self.crm, lambda: self.now))
                self.assertEqual(self.detail(job)["state"], "cancelled")
                self.assertEqual(self.admin("GET", "/admin/monitor")["messages"], [])
                self.now += 60
                self.assertFalse(consume_one(self.db, self.crm, lambda: self.now))
        self.assertFalse(self.admin("GET", "/admin/jobs?state=queued"))

    def test_poll_cannot_restart_a_wait_cancelled_while_loading_amo(self):
        job = self.ingest("bad")
        self.now += 60

        def load(account, lead):
            self.admin("POST", f"/admin/jobs/{job}/cancel")
            return dict(self.crm.return_value, custom_fields_values=[field(60, json.dumps(spec()))])

        self.assertTrue(consume_one(self.db, load, lambda: self.now))
        self.assertEqual(self.detail(job)["state"], "cancelled")
        self.assertEqual(len(self.admin("GET", "/admin/jobs")), 1)
        self.now += 300
        self.assertFalse(consume_one(self.db, self.crm, lambda: self.now))

    def test_old_pending_return_is_rechecked_after_upgrade(self):
        job = self.ingest(spec())
        with self.db.transaction() as db:
            db.execute("DELETE FROM designer_schema_versions WHERE version='011_waiting_spec'")
            db.execute("UPDATE designer_pipeline_routes SET route=json_set(route,'$.manager',40)")
            db.execute("DELETE FROM designer_job_items WHERE job_id=?", (job,))
            db.execute(
                """UPDATE designer_jobs SET state='finalizing',outcome='empty',request_id=NULL,
                   raw_spec='',route=json_set(route,'$.manager',40) WHERE id=?""", (job,)
            )
            db.execute(
                """INSERT INTO designer_outbox(job_id,operation,payload)
                   VALUES(?,'move_status','{"outcome":"empty","status_id":40}')""", (job,)
            )
        self.db.migrate()
        self.db.migrate()
        self.assertEqual(self.detail(job)["state"], "cancelled")
        self.assertEqual(self.detail(job)["delivery"][0]["state"], "cancelled")
        self.assertNotIn("manager", self.admin("GET", "/admin/routes")[0])
        self.assertTrue(consume_one(self.db, self.crm, lambda: self.now))
        self.assertEqual(len(self.admin("GET", "/admin/jobs?state=queued")), 1)
        with self.db.transaction(write=False) as db:
            self.assertEqual(db.execute("PRAGMA foreign_keys").fetchone()[0], 1)
            self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(), [])

    def test_trigger_is_a_separate_checkbox_and_optional_for_intake(self):
        catalog = (
            [{"id": 60, "type": "textarea"}, {"id": 71, "type": "checkbox"}, {"id": 72, "type": "text"}],
            [{"pipeline_id": 2, "id": v} for v in (10, 20, 30, 40, 50)],
        )
        with patch("apps.designer.app.connections.amo_client") as factory:
            factory.return_value.__enter__.return_value.load_catalog.return_value = catalog
            self.admin("POST", "/admin/catalog/1/sync")
        for bad in (60, 72, 999):
            result = self.client.put(
                "/admin/routes/1/2", json=dict(ROUTE, enabled=True, trigger_field=bad), headers=ADMIN
            )
            self.assertEqual(result.status_code, 422)
        self.admin("PUT", "/admin/routes/1/2", dict(ROUTE, enabled=True, trigger_field=71))
        job = self.detail(self.ingest(spec()))
        self.assertEqual(job["state"], "queued")
        self.assertEqual(json.loads(job["route"])["trigger_field"], 71)

    def test_lead_id_is_order_without_custom_order_field(self):
        route = self.admin("PUT", "/admin/routes/1/2", dict(ROUTE, enabled=True, order_field=70))
        self.assertNotIn("order_field", route)
        catalog = ([{"id": 60}], [{"pipeline_id": 2, "id": v} for v in (10, 20, 30, 40, 50)])
        with patch("apps.designer.app.connections.amo_client") as factory:
            factory.return_value.__enter__.return_value.load_catalog.return_value = catalog
            self.admin("POST", "/admin/catalog/1/sync")
        self.admin("PUT", "/admin/routes/1/2", dict(ROUTE, enabled=True))
        first = self.ingest(spec(), lead=12345678)
        second = self.ingest(spec(), lead=87654321)
        for job, number in ((first, "12345678"), (second, "87654321")):
            detail = self.detail(job)
            self.assertEqual(detail["order_number"], number)
            self.assertEqual(detail["lead_id"], int(number))
            self.assertNotIn("order_field", json.loads(detail["route"]))
            claimed = self.claim(self.worker(name=f"worker-{number}"))
            self.assertEqual((claimed["job_id"], claimed["order_number"]), (job, number))

    def test_upgrade_preserves_started_order_and_blocks_parallel_revision(self):
        started = self.ingest(spec())
        queued = self.ingest(spec())
        worker = self.worker()
        self.assertEqual(self.claim(worker)["job_id"], started)
        with self.db.transaction() as db:
            db.execute("DELETE FROM designer_schema_versions WHERE version='007_lead_order'")
            db.execute("UPDATE designer_pipeline_routes SET route=json_set(route,'$.order_field',70)")
            db.execute("""UPDATE designer_jobs SET order_number='Legacy',order_key='legacy',
                          route=json_set(route,'$.order_field',70)""")
            db.execute("UPDATE designer_order_locks SET order_number='legacy'")
        self.db.migrate()
        self.db.migrate()
        self.assertNotIn("order_field", self.admin("GET", "/admin/routes")[0])
        self.assertEqual(self.claim(worker)["order_number"], "Legacy")
        self.assertEqual(self.detail(queued)["order_number"], "3")
        other = self.worker(name="second")
        self.assertEqual(self.client.post(API + "/jobs/claim", headers=other).status_code, 204)

    def test_claim_concurrency_order_and_priority(self):
        first = self.ingest(spec())
        self.ingest(spec())
        self.admin("POST", f"/admin/jobs/{first}/priority", {"priority": 2})
        workers = [self.worker(name=f"w{i}") for i in range(2)]

        def call(w):
            return self.client.post(API + "/jobs/claim", headers=w)

        with ThreadPoolExecutor(max_workers=2) as pool:
            responses = list(pool.map(call, workers))
        self.assertEqual(sorted(r.status_code for r in responses), [200, 204])
        winner = next(i for i, r in enumerate(responses) if r.status_code == 200)
        j = responses[winner].json()
        self.assertEqual(j["job_id"], first)
        self.assertEqual(self.claim(workers[winner]), j)
        self.post(workers[1 - winner], j, "progress", {"stage": "scan", "seq": 1}, expected=404)
        self.post(workers[winner], j, "progress", {"stage": "scan", "seq": 2})
        self.post(workers[winner], j, "progress", {"stage": "old", "seq": 1}, key="late")
        self.post(workers[winner], j, "progress", {"stage": "late", "seq": 2}, expected=409)
        self.assertEqual(self.detail(first)["stage"], "scan")

    def test_heartbeat_commands_expired_lease_and_retry(self):
        job = self.ingest(spec())
        w = self.worker()
        j = self.claim(w)
        cmd = self.admin("POST", "/admin/workers/worker/commands", {"command": "index"})
        self.now += 10
        data = {"version": "1", "job_id": job, "lease": {k: j[k] for k in ("generation", "lease_token")}}

        def beat():
            return self.client.post(API + "/workers/heartbeat", headers=w, json=data)

        self.assertEqual(beat().json()["expires_at"], self.now + 20)
        self.assertEqual(beat().json()["commands"][0]["id"], cmd["id"])
        data["acknowledged"] = [cmd["id"]]
        self.assertEqual(beat().json()["commands"], [])
        self.now += 21
        self.assertEqual(beat().status_code, 409)
        self.assertEqual(self.client.post(API + "/jobs/claim", headers=w).status_code, 204)
        self.now += 2
        later = self.claim(w)
        self.assertGreater(later["generation"], j["generation"])
        self.post(w, j, "fail", {"code": "nas", "stage": "read"}, expected=409)
        self.post(w, later, "fail", {"code": "nas", "stage": "read"})
        self.assertEqual(self.detail(job)["outcome"], "error")

    def test_publication_recovery_holds_order(self):
        self.ingest(spec())
        self.ingest(spec())
        w = self.worker()
        j = self.claim(w)
        plan = self.post(w, j, "publication", {"items": [{"position": 1}]})
        self.now += 21
        held = self.claim(w)
        self.assertEqual(held["state"], "recovery")
        self.assertNotIn("lease_token", held)
        self.assertEqual(
            self.client.post(API + "/jobs/claim", headers=self.worker(name="other")).status_code, 204
        )
        self.post(w, j, "progress", {"seq": 1, "stage": "write"}, expected=409)
        path = f"{API}/jobs/{j['job_id']}/reconcile"
        body = plan | {"journal_state": "verified_staging"}
        self.assertEqual(self.client.post(path, headers=w, json=body).json(), {"decision": "hold"})
        self.admin(
            "POST", f"/admin/jobs/{j['job_id']}/approve-recovery", plan | {"previous_writer_stopped": True}
        )
        recovered = self.client.post(path, headers=w, json=body).json()
        self.assertEqual(recovered["publication_id"], plan["publication_id"])
        self.assertGreater(recovered["generation"], j["generation"])
        self.post(w, j, "progress", {"seq": 2, "stage": "write"}, expected=409)

    def test_success_zip_manifest_and_lost_responses(self):
        job = self.ingest(spec())
        w = self.worker()
        j = self.claim(w)
        pub = self.post(w, j, "publication", {"items": [{"position": 1}]})
        self.assertEqual(self.post(w, j, "publication", {"items": [{"position": 1}]}), pub)
        r, entries = result()
        body = pub | {"folder": 1, "items": [r]}
        self.post(w, j, "complete", body, expected=409)
        self.upload(w, j, b"not a zip", expected=422)
        for bad in (
            {"../unsafe.jpg": jpeg(), "safe.jpg": jpeg()},
            {"one.tiff": b"TIFF", "safe.jpg": jpeg()},
        ):
            self.upload(w, j, archive(bad), expected=422)
        self.upload(w, j, b"II*" + bytes(128), role="crop", position=1, expected=422)
        payload = archive(entries)
        accepted = self.upload(w, j, payload)
        invalid = json.loads(json.dumps(body))
        invalid["items"][0]["files"]["Превью/" + next(iter(entries))] = sha(b"other")
        self.post(w, j, "complete", invalid, expected=409)
        self.assertEqual(self.post(w, j, "complete", body), {"outcome": "success"})
        self.now += 100
        self.assertEqual(self.upload(w, j, payload), accepted)
        self.assertEqual(self.post(w, j, "complete", body), {"outcome": "success"})
        self.post(w, j, "complete", body | {"folder": 2}, expected=409)
        details = self.detail(job)
        self.assertEqual(len(details["delivery"]), 1)
        self.assertEqual(details["delivery"][0]["operation"], "upload_zip")
        self.assertEqual(len(details["artifacts"]), 1)
        self.assertEqual(
            self.client.get("/admin/artifacts/" + str(accepted["artifact_id"]), headers=ADMIN).content,
            payload,
        )

    def test_partial_and_manual(self):
        for n in (5, 1):
            job = self.ingest(spec(n))
            w = self.worker(name=f"w{n}")
            j = self.claim(w)
            good = [1, 3, 5] if n == 5 else []
            plan = [
                {"position": i} if i in good else {"position": i, "reason": "dimensions"}
                for i in range(1, n + 1)
            ]
            publication = self.post(w, j, "publication", {"items": plan}) if good else {}
            self.upload(w, j, b"some bytes", expected=409)
            results = [
                result(i, 11 + good.index(i))[0] if i in good else plan[i - 1] for i in range(1, n + 1)
            ]
            data = publication | {"items": results, "folder": 1 if good else None}
            if good:
                results[-1]["number"] += 1
                self.post(w, j, "complete", data, expected=422)
                results[-1]["number"] -= 1
            self.post(w, j, "complete", data)
            details = self.detail(job)
            self.assertEqual(details["outcome"], "partial" if good else "manual")
            self.assertEqual(
                [r["result_number"] for r in details["items"] if r["result_number"]],
                [11, 12, 13] if good else [],
            )
            self.assertEqual(json.loads(details["delivery"][0]["payload"])["status_id"], 30)

    def test_test_mode_isolation_pause_cancel(self):
        w = self.worker("test")
        prod = self.worker(name="live")
        job = self.admin("POST", "/admin/test-jobs", {"order_number": "Order-A", "spec": spec()})["job_id"]
        self.admin("PUT", "/admin/pause", {"paused": True})
        self.assertEqual(self.client.post(API + "/jobs/claim", headers=w).status_code, 204)
        self.admin("PUT", "/admin/pause", {"paused": False})
        self.assertEqual(self.client.post(API + "/jobs/claim", headers=prod).status_code, 204)
        j = self.claim(w)
        self.assertEqual(j["order_number"], "Order-A")
        self.assertEqual(j["config"]["output_root"], CONFIG["test"]["output_root"])
        self.assertNotIn(CONFIG["production"]["output_root"], str(j))
        pub = self.post(w, j, "publication", {"items": [{"position": 1}]})
        self.upload(w, j, b"anything", expected=409)
        self.post(w, j, "complete", pub | {"folder": 1, "items": [result()[0]]})
        d = self.detail(job)
        self.assertEqual((d["state"], d["outcome"], d["delivery"]), ("finished", "success", []))
        second = self.admin("POST", "/admin/test-jobs", {"order_number": "Order-A", "spec": spec()})[
            "job_id"
        ]
        self.admin("POST", f"/admin/jobs/{second}/cancel")
        self.assertEqual(self.detail(second)["state"], "cancelled")
        self.crm.assert_not_called()

    def test_intake_survives_failure_and_restart(self):
        self.crm.side_effect = RuntimeError("sensitive upstream details")
        self.assertIsNone(self.ingest(spec()))
        event = self.admin("GET", "/admin/inbox")[0]
        self.assertEqual(event["error"], "intake_failed")
        self.assertNotIn("sensitive", str(event))
        self.crm.side_effect = None
        self.now += 11
        db = Database(self.temp.name)
        db.migrate()
        self.assertTrue(consume_one(db, self.crm, lambda: self.now))
        self.assertEqual(len(self.admin("GET", "/admin/jobs")), 1)

    def test_in_progress_status_is_optional_distinct_and_in_catalog(self):
        url = "/admin/routes/1/2"
        for duplicate in (10, 20, 30, 50):
            response = self.client.put(url, headers=ADMIN, json=dict(ROUTE, enabled=True, in_progress=duplicate))
            self.assertEqual(response.status_code, 422)
        catalog = ([{"id": 60}], [{"pipeline_id": 2, "id": v} for v in (10, 20, 30, 40, 50)])
        with patch("apps.designer.app.connections.amo_client") as factory:
            factory.return_value.__enter__.return_value.load_catalog.return_value = catalog
            self.admin("POST", "/admin/catalog/1/sync")
        response = self.client.put(url, headers=ADMIN, json=dict(ROUTE, enabled=True, in_progress=15))
        self.assertEqual(response.status_code, 422)
        self.admin("PUT", url, dict(ROUTE, enabled=True))

    def test_month_fixed_on_first_claim_even_after_expiry(self):
        from datetime import datetime

        self.now = int(datetime(2026, 12, 31, 20, 59, 59, tzinfo=UTC).timestamp())
        self.ingest(spec())
        worker = self.worker()
        self.assertEqual(self.claim(worker)["config"]["output_month"], "Декабрь 2026")
        self.now += 30
        self.assertEqual(self.client.post(API + "/jobs/claim", headers=worker).status_code, 204)
        self.now += 3
        self.assertEqual(self.claim(worker)["config"]["output_month"], "Декабрь 2026")
        self.ingest(spec(), lead=7)
        self.assertEqual(self.claim(self.worker(name="second"))["config"]["output_month"], "Январь 2027")

    def test_shared_and_nested_roots_reach_both_workers(self):
        roots = {"source_root": r"\\nas\Исходники\Фотообои", "output_root": r"\\nas\Дизайн\Макеты (опт)"}
        child = {key: value + r"\1" for key, value in roots.items()}
        workers = {mode: self.worker(mode, mode) for mode in ("test", "production")}
        for test, production in ((roots, roots), (roots, child), (child, roots)):
            self.admin("PUT", "/admin/settings", dict(CONFIG, test=test, production=production))
            for mode, expected in (("test", test), ("production", production)):
                config = self.client.get(API + "/config", headers=workers[mode]).json()
                self.assertEqual(config["mode"], mode)
                self.assertEqual({key: config[key] for key in expected}, expected)

    def test_shared_output_separates_test_from_real_order(self):
        shared = {key: value.upper() + "\\" for key, value in CONFIG["production"].items()}
        self.admin("PUT", "/admin/settings", dict(CONFIG, test=shared))
        live = self.ingest(spec(), lead=123)
        trial = self.admin("POST", "/admin/test-jobs", {"order_number": "123", "spec": spec()})["job_id"]
        self.assertEqual(self.detail(trial)["order_number"], "TEST-123")
        self.assertEqual(self.detail(live)["order_number"], "123")
        self.assertEqual(self.claim(self.worker("test", "trial"))["order_number"], "TEST-123")
        self.assertEqual(self.claim(self.worker("production", "live"))["order_number"], "123")

    def test_separate_test_output_keeps_numeric_order(self):
        trial = self.admin("POST", "/admin/test-jobs", {"order_number": "123", "spec": spec()})["job_id"]
        self.assertEqual(self.detail(trial)["order_number"], "123")

    def test_settings_reject_writes_inside_sources_and_invalid_paths(self):
        for output in (
            CONFIG["test"]["source_root"],
            CONFIG["production"]["source_root"] + r"\child",
            r"\\sandbox\out\..\source",
            r"C:\output",
        ):
            invalid = dict(CONFIG, test=dict(CONFIG["test"], output_root=output))
            response = self.client.put("/admin/settings", headers=ADMIN, json=invalid)
            self.assertEqual(response.status_code, 422, output)

    def test_real_proof_reader_uses_only_mock_transport(self):
        import httpx

        self.admin("PUT", "/admin/connections", {"amo": "test-access-token"})

        def handler(request):
            self.assertEqual(request.url.path, "/api/v4/leads/3")
            self.assertEqual(request.headers["Authorization"], "Bearer test-access-token")
            self.assertEqual(request.method, "GET")
            return httpx.Response(200, json={"id": 3})

        with (
            httpx.Client(transport=httpx.MockTransport(handler)) as client,
            patch("apps.proof.app.amocrm.httpx.Client", return_value=client),
        ):
            self.assertEqual(read_lead(1, 3, self.db), {"id": 3})

    def test_designer_catalog_keeps_presentation_without_changing_proof(self):
        import httpx

        from apps.proof.app.amocrm import AmoClient

        status = {"id": 10, "name": "New", "sort": 1, "color": "#06B6D4"}
        pipeline = {"id": 2, "name": "Orders", "sort": 3, "_embedded": {"statuses": [status]}}

        field = {"id": 60, "name": "ТЗ", "type": "textarea"}
        storage = field | {"code": "BELLENNE_DESIGNER_DATA"}

        def handler(request):
            resources = {"custom_fields": [storage], "pipelines": [pipeline]}
            key = request.url.path.rsplit("/", 1)[-1]
            return httpx.Response(200, json={"_embedded": {key: resources[key]}})

        with httpx.Client(transport=httpx.MockTransport(handler)) as client:
            amo = AmoClient("https://sample.amocrm.ru", "test", timeout_seconds=1, client=client)
            basic = {"id": 10, "name": "New", "pipeline_id": 2, "pipeline_name": "Orders"}
            self.assertEqual(amo.load_catalog(), ([field], [basic]))
            with patch("apps.designer.app.connections.amo_client", return_value=amo):
                result = self.admin("POST", "/admin/catalog/1/sync")
            self.assertEqual(result["fields"], [storage])
            self.assertEqual(result["statuses"], [basic | status | {"pipeline_sort": 3}])

    def test_simultaneous_intake_and_snapshot(self):
        revision = spec()
        self.crm.return_value = {
            "id": 3,
            "pipeline_id": 2,
            "status_id": 10,
            "custom_fields_values": [field(60, json.dumps(revision)), field(70, "Заказ")],
        }

        def deliver(i):
            response = self.client.post(
                "/webhooks/amocrm/synthetic",
                data={"leads[status][0][id]": "3", "leads[status][0][event_id]": str(i)},
            )
            self.assertEqual(response.status_code, 202)
            consume_one(self.db, self.crm, lambda: self.now)

        with ThreadPoolExecutor(max_workers=4) as pool:
            list(pool.map(deliver, range(8)))
        while consume_one(self.db, self.crm, lambda: self.now):
            pass
        jobs = self.admin("GET", "/admin/jobs")
        self.assertEqual(len(jobs), 1)
        self.admin("PUT", "/admin/routes/1/2", dict(ROUTE, enabled=True, designer=99))
        w = self.worker()
        j = self.claim(w)
        self.post(w, j, "complete", {"items": [{"position": 1, "reason": "quality"}]})
        op = self.detail(j["job_id"])["delivery"][0]
        self.assertEqual(json.loads(op["payload"])["status_id"], 30)

    def test_old_event_does_not_launch_current_revision(self):
        self.crm.return_value = {"id": 3, "pipeline_id": 2, "status_id": 10, "custom_fields_values": []}
        self.client.post(
            "/webhooks/amocrm/synthetic",
            data={"leads[status][0][id]": "3", "leads[status][0][status_id]": "12"},
        )
        consume_one(self.db, self.crm, lambda: self.now)
        self.assertEqual(self.admin("GET", "/admin/jobs"), [])
        self.assertEqual(self.admin("GET", "/admin/inbox")[0]["state"], "ignored")

    def test_verified_absent_after_publication_failure(self):
        job = self.ingest(spec())
        w = self.worker()
        j = self.claim(w)
        pub = self.post(w, j, "publication", {"items": [{"position": 1}]})
        self.post(w, j, "fail", {"code": "nas", "stage": "rename", "write_state": "unknown"})
        self.assertEqual(self.detail(job)["state"], "recovery")
        self.admin("POST", f"/admin/jobs/{job}/approve-recovery", pub | {"previous_writer_stopped": True})
        data = pub | {"journal_state": "verified_absent"}
        self.assertEqual(
            self.client.post(f"{API}/jobs/{job}/reconcile", headers=w, json=data).json()["outcome"], "error"
        )
        detail = self.detail(job)
        self.assertEqual(json.loads(detail["delivery"][0]["payload"])["status_id"], 50)
        self.assertIsNone(detail["items"][0]["result_number"])

    def test_deleted_status_routes_to_configuration_error(self):
        catalog = ([{"id": 60}, {"id": 70}], [{"pipeline_id": 2, "id": v} for v in (10, 20, 40, 50)])
        with patch("apps.designer.app.connections.amo_client") as factory:
            factory.return_value.__enter__.return_value.load_catalog.return_value = catalog
            self.admin("POST", "/admin/catalog/1/sync")
        self.assertEqual(self.admin("GET", "/admin/catalog/1")["statuses"], catalog[1])
        response = self.client.put("/admin/routes/1/2", json=dict(ROUTE, enabled=True), headers=ADMIN)
        self.assertEqual(response.status_code, 422)
        job = self.detail(self.ingest(spec()))
        self.assertEqual(job["outcome"], "error")
        self.assertEqual(json.loads(job["delivery"][0]["payload"])["status_id"], 50)
        self.assertIn("invalid_route", [row["event"] for row in job["events"]])

    def test_startup_dispatches_persisted_receipt(self):
        self.crm.return_value = {
            "id": 3,
            "pipeline_id": 2,
            "status_id": 10,
            "custom_fields_values": [field(60, json.dumps(spec())), field(70, "A")],
        }
        response = self.client.post("/webhooks/amocrm/synthetic", data={"leads[status][0][id]": "3"})
        self.assertEqual(response.status_code, 202)
        self.crm.assert_not_called()
        # Start the normal application lifespan against the same durable volume.
        with TestClient(create_app(self.temp.name, fetch=self.crm)) as running:
            deadline = time.monotonic() + 8
            while time.monotonic() < deadline:
                rows = running.get("/admin/jobs", headers=ADMIN).json()
                if rows:
                    break
                time.sleep(0.05)
            self.assertEqual([r["state"] for r in rows], ["queued"])
        self.crm.assert_called_once_with(1, 3)
