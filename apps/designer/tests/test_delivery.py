import json
import os
import time
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

import httpx
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient
from test_server import ADMIN, DesignerFixture, archive, field, result, sha, spec

from apps.designer.app import connections, delivery, notices
from apps.designer.app.connections import disk_archive, send_message
from apps.designer.app.db import Database
from apps.designer.app.main import create_app


class Delivery(DesignerFixture):
    def setUp(self):
        super().setUp()
        self.enterContext(
            patch.dict(
                os.environ,
                {
                    "DESIGNER_AMO_URL": "https://sample.amocrm.ru",
                    "CREDENTIALS_ENCRYPTION_KEY": Fernet.generate_key().decode(),
                },
            )
        )
        self.amo = self.enterContext(
            patch.object(connections, "amo_client")
        ).return_value.__enter__.return_value
        self.disk = self.enterContext(patch.object(connections, "disk_archive"))
        self.notify = self.enterContext(patch.object(connections, "send_message"))
        self.amo.get_lead.side_effect = lambda lead: self.crm.return_value
        self.amo.find_common_note.side_effect = lambda lead, text: self.notes.get(text)
        self.notes = {}
        self.actions = []
        self.lose = set()

        def apply(operation):
            self.actions.append(operation)
            if operation in self.lose:
                self.lose.remove(operation)
                raise httpx.ReadTimeout("private-error")

        def update(lead, data):
            if "status_id" in data:
                self.crm.return_value.update(data)
                apply("status")
            else:
                self.assertEqual(data, {"custom_fields_values": [{"field_id": 60, "values": None}]})
                self.crm.return_value["custom_fields_values"][0]["values"] = []
                apply("clear")

        def create(lead, text):
            self.notes[text] = {"id": 123}
            apply("note")
            return self.notes[text]

        def disk(db, operation, remote, digest):
            self.actions.append(operation)
            return {"url": "https://disk.invalid/client", "path": remote, "sha256": digest}

        self.amo.update_lead.side_effect = update
        self.amo.create_common_note.side_effect = create
        self.disk.side_effect = disk

    def step(self):
        return delivery.deliver_one(self.db, lambda: self.now)

    def send(self):
        return notices.send_one(self.db, lambda: self.now)

    def drain(self):
        for _ in range(15):
            if not self.step():
                return
        self.fail("Outbox loop")

    def monitor(self):
        with self.db.transaction() as db:
            notices.monitor(db, self.now)

    def prepare(self, kind):
        if kind in ("empty", "error"):
            return self.ingest("" if kind == "empty" else "invalid")
        job = self.ingest(spec(2 if kind == "partial" else 1))
        w = self.worker()
        j = self.claim(w)
        rejected = {"position": 1, "reason": "source_missing"}
        if kind == "manual":
            self.post(w, j, "complete", {"items": [rejected]})
            return job
        rows = [{"position": 1}]
        if kind == "partial":
            rows.append(dict(rejected, position=2))
        pub = self.post(w, j, "publication", {"items": rows})
        rows[0], images = result()
        if kind == "success":
            self.upload(w, j, archive(images))
        self.post(w, j, "complete", pub | {"items": rows, "folder": 3})
        return job

    def test_normal_lifespan_resumes_delivery_and_message(self):
        job = self.prepare("manual")
        with TestClient(create_app(self.temp.name, fetch=self.crm, clock=lambda: self.now)):
            until = time.monotonic() + 8
            while time.monotonic() < until:
                detail = self.detail(job)
                if detail["messages"] and detail["messages"][0]["state"] == "done":
                    break
                time.sleep(0.04)
            self.assertEqual(detail["state"], "finished")
            self.assertEqual(detail["messages"][0]["state"], "done")
        self.assertEqual(self.actions, ["note", "clear", "status"])
        self.notify.assert_called_once()

    def test_proof_mattermost_transport_uses_selected_hook(self):
        url = "https://chat.invalid/hooks/test"
        self.admin("PUT", "/admin/connections", {"technical": url})
        sent = []

        def handle(request):
            sent.append((str(request.url), json.loads(request.read())))
            return httpx.Response(200, text="ok")

        with (
            httpx.Client(transport=httpx.MockTransport(handle)) as client,
            patch("apps.proof.app.services.httpx.Client", return_value=client),
        ):
            send_message(self.db, "technical", "mock")
        self.assertEqual(sent, [(url, {"text": "mock"})])

    def test_success_restart_and_lost_acks(self):
        job = self.prepare("success")
        self.lose = {"note", "clear", "status"}
        for _ in range(4):
            self.drain()
            self.now += 10
            self.db = Database(self.temp.name)
            self.addCleanup(self.db.engine.dispose)
        self.assertEqual(self.actions, ["upload_zip", "publish_zip", "note", "clear", "status"])
        self.assertEqual(list(self.notes), ["https://disk.invalid/client"])
        self.assertEqual(self.disk.call_args.args[2], "disk:/amoCRM/Сделки/Order-A/Order-A_3.zip")
        self.assertEqual(self.crm.return_value["status_id"], 20)
        self.assertEqual(self.detail(job)["state"], "finished")
        self.assertEqual(len(self.detail(job)["delivery"]), 5)
        self.assertFalse(self.send())

    def test_partial_and_mattermost_retry(self):
        job = self.prepare("partial")
        self.drain()
        self.assertEqual(self.crm.return_value["status_id"], 30)
        note = next(iter(self.notes))
        for expected in (
            "2. sample",
            "40 × 60",
            "зеркало нет",
            "разметка нет",
            "Папка 3",
            "11",
            "не найден",
        ):
            self.assertIn(expected, note)
        self.disk.assert_not_called()
        self.notify.side_effect = [RuntimeError("hooks/private"), None]
        self.send()
        self.assertFalse(self.send())
        self.assertEqual(self.detail(job)["state"], "finished")
        self.now += 31
        self.send()
        self.assertEqual(self.notify.call_args.args[1], "work")
        self.assertIn("1/2", self.notify.call_args.args[2])
        self.assertIn("https://sample.amocrm.ru/leads/detail/3", self.notify.call_args.args[2])
        self.assertFalse(self.send())
        self.assertNotIn("hooks/private", str(self.detail(job)))

    def test_manual_unknown_webhook_requires_verification(self):
        job = self.prepare("manual")
        self.drain()
        self.assertEqual(self.actions, ["note", "clear", "status"])
        self.notify.side_effect = httpx.ReadTimeout("lost ack")
        self.send()
        self.now += 5000
        self.assertFalse(self.send())
        message = self.detail(job)["messages"][0]
        self.assertEqual(message["state"], "unknown")
        self.admin("POST", f"/admin/messages/{message['id']}/confirm")
        self.assertFalse(self.send())
        self.notify.assert_called_once()

    def test_empty_manager_and_concurrent_dispatch(self):
        job = self.prepare("empty")
        with ThreadPoolExecutor(4) as pool:
            list(pool.map(lambda _: self.step(), range(5)))
        self.monitor()
        self.assertEqual(self.actions, ["status"])
        self.assertEqual(self.crm.return_value["status_id"], 40)
        self.assertFalse(self.send())
        self.assertEqual(self.detail(job)["state"], "finished")

    def test_invalid_is_technical_only(self):
        job = self.prepare("error")
        self.drain()
        self.monitor()
        self.monitor()
        self.assertEqual(self.crm.return_value["status_id"], 50)
        self.assertEqual(self.actions, ["status"])
        self.assertEqual(self.detail(job)["raw_spec"], "invalid")
        self.send()
        self.assertEqual(self.notify.call_args.args[1], "technical")
        self.assertFalse(self.send())

    def test_no_clear_before_confirmed_note_and_changed_revision(self):
        job = self.prepare("manual")
        self.amo.create_common_note.side_effect = httpx.ConnectError("unavailable")
        self.drain()
        self.assertEqual(self.actions, [])
        self.crm.return_value["custom_fields_values"][0] = field(60, json.dumps(spec()))
        self.admin("POST", f"/admin/jobs/{job}/retry-delivery")
        self.drain()
        self.assertEqual(self.detail(job)["state"], "cancelled")
        self.amo.update_lead.assert_not_called()

    def test_change_between_note_and_clear(self):
        job = self.prepare("manual")
        self.step()
        self.crm.return_value["custom_fields_values"][0] = field(60, json.dumps(spec()))
        self.drain()
        self.assertEqual(self.actions, ["note"])
        self.assertEqual(self.detail(job)["state"], "cancelled")

    def test_status_manually_changed(self):
        job = self.prepare("success")
        self.crm.return_value["status_id"] = 99
        self.drain()
        self.assertEqual(self.actions, [])
        self.assertEqual(self.detail(job)["state"], "cancelled")

    def test_disk_collision_routes_to_technical(self):
        job = self.prepare("success")
        self.disk.side_effect = connections.ArchiveConflict()
        self.drain()
        self.assertEqual(self.detail(job)["outcome"], "error")
        self.assertEqual(self.actions, ["status"])
        self.assertEqual(self.crm.return_value["status_id"], 50)

    def test_crm_rejection_keeps_field_and_sets_error(self):
        job = self.prepare("manual")
        self.amo.create_common_note.side_effect = RuntimeError("amoCRM API returned HTTP 422.")
        self.drain()
        self.assertEqual(self.actions, ["status"])
        self.assertEqual(self.detail(job)["outcome"], "error")
        self.assertEqual(self.crm.return_value["status_id"], 50)
        self.assertFalse(self.detail(job)["messages"])

    def test_outage_before_disk_does_not_consume_disk_retry(self):
        job = self.prepare("success")
        self.amo.get_lead.side_effect = RuntimeError("amoCRM API returned HTTP 503.")
        for _ in range(3):
            self.step()
            self.now += 60
        self.assertEqual(self.detail(job)["outcome"], "success")
        self.disk.assert_not_called()
        self.amo.get_lead.side_effect = lambda lead: self.crm.return_value
        self.drain()
        self.assertEqual(self.detail(job)["state"], "finished")

    def test_delayed_webhook_between_clear_and_status(self):
        job = self.prepare("manual")
        self.step()
        self.step()
        self.assertIsNone(self.ingest(""))
        self.drain()
        self.assertEqual(self.detail(job)["outcome"], "manual")
        self.assertEqual(len(self.admin("GET", "/admin/jobs")), 1)

    def test_test_job_does_not_dispatch(self):
        job = self.admin("POST", "/admin/test-jobs", {"order_number": "test", "spec": spec()})["job_id"]
        w = self.worker("test")
        j = self.claim(w)
        self.post(w, j, "complete", {"items": [{"position": 1, "reason": "source_missing"}]})
        self.monitor()
        self.drain()
        self.assertFalse(self.send())
        self.assertFalse(self.detail(job)["delivery"])
        self.assertFalse(self.amo.mock_calls)
        self.disk.assert_not_called()
        self.notify.assert_not_called()

    def test_offline_dedup_and_recovery(self):
        w = self.worker()
        self.client.post("/api/v1/workers/heartbeat", headers=w, json={"version": "mock"})
        self.now += 301
        self.monitor()
        self.send()
        self.monitor()
        self.assertFalse(self.send())
        self.now += 3601
        self.monitor()
        self.send()
        self.now += 1
        self.client.post("/api/v1/workers/heartbeat", headers=w, json={"version": "mock"})
        self.monitor()
        self.send()
        self.assertEqual(self.notify.call_count, 3)
        self.assertIn("Восстановлено", self.notify.call_args.args[2])

    def test_encrypted_secret_and_scoped_access(self):
        url = "https://chat.invalid/hooks/synthetic"
        response = self.admin("PUT", "/admin/connections", {"technical": url, "disk": "private-disk-token"})
        self.assertTrue(response["connected"]["technical"])
        self.assertNotIn(url, str(response))
        self.assertNotIn(url, str(self.admin("GET", "/admin/settings")))
        self.assertEqual(connections.secret(self.db, "technical"), url)
        with self.db.transaction(write=False) as db:
            self.assertNotIn(
                url.encode(),
                db.execute("SELECT encrypted FROM designer_connections WHERE name='technical'").fetchone()[
                    0
                ],
            )
        self.assertEqual(
            self.client.get("/admin/connections", headers={"X-Bellenne-User-Id": "9"}).status_code, 403
        )
        self.assertEqual(
            self.client.put(
                "/admin/connections", json={"technical": "http://x"}, headers=ADMIN
            ).status_code,
            422,
        )

    def test_proof_disk_transport_reconciles_lost_put_and_publish(self):
        self.admin("PUT", "/admin/connections", {"disk": "mock"})
        content = b"test ZIP"
        checksum = sha(content)
        path = self.db.root / "artifacts"
        path.mkdir(exist_ok=True)
        (path / checksum).write_bytes(content)
        remote = "disk:/folder/order.zip"
        calls = []
        data = {}

        def handle(req):
            calls.append((req.method, req.url.path))
            if req.url.host == "upload.yandex.net":
                self.assertNotIn("authorization", req.headers)
                self.assertEqual(req.read(), content)
                data["sha256"] = checksum
                raise httpx.ReadTimeout("lost")
            if req.url.path.endswith("/upload"):
                self.assertEqual(req.url.params["overwrite"], "false")
                return httpx.Response(200, json={"href": "https://upload.yandex.net/mock"})
            if req.url.path.endswith("/publish"):
                data["public_url"] = "https://disk.invalid/client"
                raise httpx.ReadTimeout("lost")
            if req.method == "PUT":
                return httpx.Response(201)
            return httpx.Response(200 if data else 404, json=data)

        client = httpx.Client
        with patch(
            "apps.proof.app.yandex_disk.httpx.Client",
            side_effect=lambda **kw: client(transport=httpx.MockTransport(handle)),
        ):
            for op in ("upload_zip", "publish_zip"):
                with self.assertRaises(httpx.ReadTimeout):
                    disk_archive(self.db, op, remote, checksum)
                result = disk_archive(self.db, op, remote, checksum)
            self.assertEqual(result["url"], data["public_url"])
            data["sha256"] = "wrong"
            with self.assertRaises(connections.ArchiveConflict):
                disk_archive(self.db, "upload_zip", remote, checksum)
        self.assertEqual(calls.count(("PUT", "/mock")), 1)
        self.assertEqual(calls.count(("PUT", "/v1/disk/resources/publish")), 1)
