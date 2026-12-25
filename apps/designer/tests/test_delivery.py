import json
import time
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

import httpx
from fastapi.testclient import TestClient
from test_server import (
    ADMIN,
    API,
    ROUTE,
    DesignerFixture,
    archive,
    field,
    result,
    sha,
    spec,
)

from apps.designer.app import connections, delivery, notices
from apps.designer.app.connections import disk_archive, send_message
from apps.designer.app.db import Database
from apps.designer.app.intake import consume_one
from apps.designer.app.main import create_app


class Delivery(DesignerFixture):
    def setUp(self):
        super().setUp()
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
                current = self.crm.return_value
                current["status_id"] = data["status_id"]
                values = {row["field_id"]: row for row in current["custom_fields_values"]}
                for row in data.get("custom_fields_values", []):
                    values[row["field_id"]] = row
                current["custom_fields_values"] = list(values.values())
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
        self.assertEqual(self.actions, ["note", "status"])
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
        self.crm.return_value["custom_fields_values"].append(field(70, "unrelated"))
        self.lose = {"note", "status"}
        for _ in range(4):
            self.drain()
            self.now += 10
            self.db = Database(self.temp.name)
            self.addCleanup(self.db.engine.dispose)
        self.assertEqual(self.actions, ["upload_zip", "publish_zip", "note", "status"])
        self.assertEqual(list(self.notes), ["https://disk.invalid/client"])
        self.assertEqual(self.disk.call_args.args[2], "disk:/amoCRM/Сделки/3/3 3.zip")
        self.assertEqual(self.crm.return_value["status_id"], 20)
        self.assertEqual(self.detail(job)["state"], "finished")
        self.assertEqual(len(self.detail(job)["delivery"]), 4)
        self.assertIsNone(self.crm.return_value["custom_fields_values"][0]["values"])
        self.assertFalse(self.send())

    def reserve(self):
        self.admin("PUT", "/admin/routes/1/2", dict(ROUTE, enabled=True, in_progress=15))
        job = self.ingest(spec())
        worker = self.worker()
        self.assertFalse(self.actions)
        for _ in range(2):
            self.assertEqual(self.client.post(API + "/jobs/claim", headers=worker).status_code, 204)
        self.assertEqual([o["operation"] for o in self.detail(job)["delivery"]], ["start_status"])
        return job, worker

    def test_start_status_lost_response_and_success(self):
        job, worker = self.reserve()
        self.lose = {"status"}
        self.assertTrue(self.step())
        self.assertEqual(self.crm.return_value["status_id"], 15)
        self.now += 60
        self.assertTrue(self.step())
        j = self.claim(worker)
        self.assertEqual(j["job_id"], job)
        self.assertEqual(self.claim(worker), j)
        self.assertEqual(self.actions, ["status"])
        pub = self.post(worker, j, "publication", {"items": [{"position": 1}]})
        row, previews = result()
        self.upload(worker, j, archive(previews))
        self.post(worker, j, "complete", pub | {"folder": 2, "items": [row]})
        self.drain()
        self.assertEqual(self.actions, ["status", "upload_zip", "publish_zip", "note", "status"])
        self.assertEqual(self.disk.call_args.args[2], "disk:/amoCRM/Сделки/3/3 2.zip")
        self.assertEqual(self.crm.return_value["status_id"], 20)
        artifact = self.detail(job)["artifacts"][0]
        response = self.client.get(f"/admin/artifacts/{artifact['id']}", headers=ADMIN)
        self.assertIn("3%202.zip", response.headers["content-disposition"])

    def test_start_status_respects_manual_transition(self):
        job, worker = self.reserve()
        self.crm.return_value["status_id"] = 88
        self.drain()
        self.assertFalse(self.actions)
        self.assertEqual(self.detail(job)["state"], "cancelled")
        self.assertEqual(self.client.post(API + "/jobs/claim", headers=worker).status_code, 204)
        with self.db.transaction(write=False) as db:
            self.assertFalse(db.execute("SELECT * FROM designer_order_locks").fetchall())

    def test_empty_and_invalid_do_not_start(self):
        self.admin("PUT", "/admin/routes/1/2", dict(ROUTE, enabled=True, in_progress=15, trigger_field=71))
        worker = self.worker()
        for lead, value in ((3, ""), (4, "invalid")):
            with self.subTest(value=value):
                job = self.ingest(value, lead=lead, trigger=True)
                self.drain()
                self.assertEqual(self.client.post(API + "/jobs/claim", headers=worker).status_code, 204)
                detail = self.detail(job)
                self.assertEqual(detail["state"], "waiting_spec")
                self.assertIsNone(detail["outcome"])
                self.assertEqual([d["operation"] for d in detail["delivery"]], ["note_spec"])
                self.assertEqual(self.crm.return_value["status_id"], 10)
                self.assertEqual(
                    self.crm.return_value["custom_fields_values"], [field(60, value), field(71, True)]
                )
        self.amo.update_lead.assert_not_called()
        self.disk.assert_not_called()

    def test_rejected_start_uses_error_route(self):
        job, _ = self.reserve()
        self.amo.update_lead.side_effect = RuntimeError("amoCRM API returned HTTP 422: private")
        self.step()
        self.assertEqual(self.detail(job)["outcome"], "error")
        self.assertNotIn("private", self.detail(job)["report"])
        self.amo.update_lead.side_effect = None
        self.step()
        self.amo.update_lead.assert_called_with("3", {"status_id": 50})

    def test_private_provider_error_becomes_useful_report(self):
        job = self.prepare("success")
        request = httpx.Request("GET", "https://disk.invalid/private-token")
        self.disk.side_effect = httpx.HTTPStatusError(
            "private-token", request=request, response=httpx.Response(401, request=request)
        )
        self.drain()
        self.monitor()
        self.send()
        self.assertEqual(self.notify.call_args.args[1], "work")
        self.assertFalse(self.send())
        report = self.notify.call_args.args[2]
        for part in ("Заказ 3", "1 из 1", "ZIP", "HTTP 401", "Подключите", "попытка 1", "проверка", "МСК"):
            self.assertIn(part, report)
        self.assertNotIn("private-token", report)
        self.assertNotIn("private-token", str(self.detail(job)))
        self.assertIn("HTTP 401", self.detail(job)["report"])
        self.assertIn("HTTP 401", self.admin("GET", "/admin/monitor")["incidents"][0]["report"])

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
        self.assertIn("Заказ 3 · готово 1/2", self.notify.call_args.args[2])
        self.assertIn("Папка 3, макеты 11", self.notify.call_args.args[2])
        self.assertIn("Строка 2 · исходник не найден", self.notify.call_args.args[2])
        self.assertIn("https://sample.amocrm.ru/leads/detail/3", self.notify.call_args.args[2])
        self.assertFalse(self.send())
        self.assertNotIn("hooks/private", str(self.detail(job)))

    def test_manual_unknown_webhook_requires_verification(self):
        job = self.prepare("manual")
        self.drain()
        self.assertEqual(self.actions, ["note", "status"])
        self.notify.side_effect = httpx.ReadTimeout("lost ack")
        self.send()
        self.now += 5000
        self.assertFalse(self.send())
        message = self.detail(job)["messages"][0]
        self.assertEqual(message["state"], "unknown")
        self.admin("POST", f"/admin/messages/{message['id']}/confirm")
        self.assertFalse(self.send())
        self.notify.assert_called_once()

    def test_empty_spec_notifies_once_despite_concurrent_dispatch_and_duplicate_webhook(self):
        job = self.ingest("", event="first")
        with ThreadPoolExecutor(4) as pool:
            list(pool.map(lambda _: self.step(), range(5)))
        self.ingest("", event="duplicate")
        self.drain()
        self.monitor()
        self.assertEqual(self.actions, ["note"])
        self.assertEqual(self.crm.return_value["status_id"], 10)
        self.assertTrue(self.send())
        _, channel, body = self.notify.call_args.args
        self.assertEqual(channel, "technical")
        self.assertIn("https://sample.amocrm.ru/leads/detail/3", body)
        for text in (next(iter(self.notes)), body):
            self.assertRegex(text.lower(), "пуст|заполн|отсутств")
            self.assertIn("обновите страницу", text.lower())
            self.assertIn("Сохранить ТЗ", text)
        self.now += 60
        self.assertTrue(consume_one(self.db, self.crm, lambda: self.now))
        self.drain()
        self.monitor()
        self.assertFalse(self.send())
        self.amo.create_common_note.assert_called_once()
        self.notify.assert_called_once()
        self.assertEqual(len(self.admin("GET", "/admin/jobs")), 1)
        self.assertEqual(self.detail(job)["state"], "waiting_spec")

    def trigger(self):
        self.admin("PUT", "/admin/routes/1/2", dict(ROUTE, enabled=True, trigger_field=71))

    def test_trigger_and_spec_clear_in_one_final_update_after_note(self):
        self.trigger()
        job = self.prepare("partial")
        self.crm.return_value["custom_fields_values"].append(field(71, True))
        self.step()
        self.amo.update_lead.assert_not_called()
        self.lose = {"status"}
        self.step()
        self.amo.update_lead.assert_called_once_with(
            "3",
            {
                "status_id": 30,
                "custom_fields_values": [{"field_id": 60, "values": None}, field(71, False)],
            },
        )
        self.now += 5
        self.drain()
        self.assertEqual(self.actions, ["note", "status"])
        self.assertIn("Флажок запуска снят", self.detail(job)["report"])
        self.assertEqual(self.detail(job)["state"], "finished")

    def test_transient_failure_preserves_both_fields_then_error_clears_only_trigger(self):
        self.trigger()
        job = self.prepare("success")
        self.crm.return_value["custom_fields_values"].append(field(71, True))
        self.disk.side_effect = httpx.ReadTimeout("timeout")
        self.step()
        self.amo.update_lead.assert_not_called()
        self.now += 5
        self.drain()
        self.amo.update_lead.assert_called_once_with(
            "3", {"status_id": 50, "custom_fields_values": [field(71, False)]}
        )
        self.assertEqual(self.detail(job)["outcome"], "error")
        self.assertEqual(
            self.crm.return_value["custom_fields_values"][0], field(60, self.detail(job)["raw_spec"])
        )

    def test_success_clears_trigger_together_with_spec(self):
        self.trigger()
        job = self.prepare("success")
        self.drain()
        self.assertEqual(self.detail(job)["outcome"], "success")
        self.amo.update_lead.assert_called_with(
            "3",
            {
                "status_id": 20,
                "custom_fields_values": [{"field_id": 60, "values": None}, field(71, False)],
            },
        )

    def test_spec_corrected_before_note_queues_same_job_without_warning(self):
        job = self.ingest("")
        self.assertFalse(self.send())
        self.crm.return_value["custom_fields_values"] = [field(60, json.dumps(spec()))]
        self.drain()
        self.assertEqual(self.detail(job)["state"], "queued")
        self.assertEqual(len(self.admin("GET", "/admin/jobs")), 1)
        self.amo.create_common_note.assert_not_called()
        self.amo.update_lead.assert_not_called()
        self.send()
        self.notify.assert_not_called()

    def test_failed_mattermost_send_does_not_repeat_after_correction(self):
        job = self.ingest("invalid")
        self.drain()

        def during_send(*args):
            self.crm.return_value["custom_fields_values"] = [field(60, json.dumps(spec()))]
            self.now += 60
            consume_one(self.db, self.crm, lambda: self.now)
            raise httpx.ConnectError("unavailable")

        self.notify.side_effect = during_send
        self.send()
        self.assertEqual(self.detail(job)["state"], "queued")
        self.now += 60
        self.send()
        self.notify.assert_called_once()
        self.assertEqual(self.admin("GET", "/admin/monitor")["messages"], [])

    def test_change_before_note_cancels_wait_without_warning(self):
        self.trigger()
        for lead, status, checked in ((3, 10, False), (4, 99, True)):
            with self.subTest(status=status, checked=checked):
                job = self.ingest("invalid", lead=lead, trigger=True)
                self.crm.return_value["custom_fields_values"] = [field(60, "invalid"), field(71, checked)]
                self.crm.return_value["status_id"] = status
                self.drain()
                self.assertEqual(self.detail(job)["state"], "cancelled")
                self.send()
        self.assertFalse(self.actions)
        self.notify.assert_not_called()

    def test_correction_without_webhook_suppresses_pending_message_and_starts_on_claim(self):
        self.admin("PUT", "/admin/routes/1/2", dict(ROUTE, enabled=True, in_progress=15, trigger_field=71))
        job = self.ingest("invalid", trigger=True)
        self.drain()
        self.assertEqual(self.actions, ["note"])
        self.assertEqual(self.detail(job)["messages"][0]["state"], "pending")
        self.crm.return_value["custom_fields_values"] = [field(60, json.dumps(spec())), field(71, True)]
        self.now += 60
        self.assertTrue(consume_one(self.db, self.crm, lambda: self.now))
        self.assertEqual(self.detail(job)["state"], "queued")
        self.send()
        self.notify.assert_not_called()
        self.amo.update_lead.assert_not_called()
        worker = self.worker()
        self.assertEqual(self.client.post(API + "/jobs/claim", headers=worker).status_code, 204)
        self.drain()
        self.assertEqual(self.claim(worker)["job_id"], job)
        self.assertEqual(self.actions, ["note", "status"])
        self.assertEqual(self.crm.return_value["status_id"], 15)

    def test_rejected_final_patch_retains_spec_when_error_status_succeeds(self):
        self.trigger()
        job = self.prepare("manual")
        self.step()
        normal = self.amo.update_lead.side_effect
        self.amo.update_lead.side_effect = RuntimeError("amoCRM API returned HTTP 422.")
        self.step()
        self.amo.update_lead.side_effect = normal
        self.drain()
        self.assertEqual(self.detail(job)["outcome"], "error")
        self.amo.update_lead.assert_called_with(
            "3", {"status_id": 50, "custom_fields_values": [field(71, False)]}
        )
        self.assertEqual(
            self.crm.return_value["custom_fields_values"][0], field(60, self.detail(job)["raw_spec"])
        )

    def test_invalid_spec_note_lost_response_reconciles_after_restart(self):
        job = self.ingest("invalid")
        self.lose = {"note"}
        self.assertTrue(self.step())
        self.assertEqual(self.actions, ["note"])
        self.db = Database(self.temp.name)
        self.addCleanup(self.db.engine.dispose)
        self.db.migrate()
        self.now += 10
        self.drain()
        self.monitor()
        self.monitor()
        self.assertEqual(self.crm.return_value["status_id"], 10)
        self.assertEqual(self.actions, ["note"])
        detail = self.detail(job)
        self.assertEqual(detail["state"], "waiting_spec")
        self.assertEqual(detail["raw_spec"], "invalid")
        self.assertEqual(detail["delivery"][0]["state"], "done")
        self.assertTrue(self.send())
        _, channel, body = self.notify.call_args.args
        self.assertEqual(channel, "technical")
        for text in (next(iter(self.notes)), body):
            self.assertRegex(text.lower(), "некоррект|прочитать|ошиб|неверн")
            self.assertIn("обновите страницу", text.lower())
            self.assertIn("Сохранить ТЗ", text)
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

    def test_publish_failure_reminders_and_recovery_go_only_to_designers(self):
        job = self.prepare("success")
        self.step()
        self.disk.side_effect = [httpx.ReadTimeout("private"), {"url": "https://disk.invalid/link"}]
        self.step()
        self.monitor()
        self.monitor()
        self.assertTrue(self.send())
        self.assertFalse(self.send())
        self.now += 3601
        self.monitor()
        self.assertTrue(self.send())
        self.now += 1
        self.drain()
        self.monitor()
        self.assertTrue(self.send())
        self.monitor()
        self.assertFalse(self.send())
        self.assertEqual(self.detail(job)["outcome"], "success")
        self.assertEqual(self.notify.call_count, 3)
        for call, prefix in zip(
            self.notify.call_args_list, ("Автодизайн", "Напоминание", "Восстановлено"), strict=True
        ):
            _, channel, body = call.args
            self.assertEqual(channel, "work")
            self.assertIn(prefix + " · Ошибка публикации на Диске", body)
            self.assertIn("https://sample.amocrm.ru/leads/detail/3", body)

    def test_pending_disk_message_changes_channel_without_requeueing(self):
        job = self.prepare("success")
        self.disk.side_effect = httpx.ReadTimeout("private")
        self.step()
        self.monitor()
        message = self.detail(job)["messages"][0]
        self.assertEqual(message["channel"], "work")
        with self.db.transaction() as db:
            db.execute("UPDATE designer_messages SET channel='technical' WHERE id=?", (message["id"],))
        self.notify.side_effect = [httpx.ReadTimeout("lost reply"), None]
        self.assertTrue(self.send())
        self.assertEqual(self.notify.call_args.args[1], "work")
        self.now += 3601
        self.monitor()
        self.assertFalse(self.send())
        self.notify.assert_called_once()
        saved = self.detail(job)["messages"]
        self.assertEqual(len(saved), 1)
        self.assertEqual(
            (saved[0]["id"], saved[0]["channel"], saved[0]["state"]), (message["id"], "work", "unknown")
        )

    def test_disk_collision_alerts_designers_and_keeps_error_status(self):
        job = self.prepare("success")
        self.disk.side_effect = connections.ArchiveConflict()
        self.drain()
        self.assertEqual(self.detail(job)["outcome"], "error")
        self.assertEqual(self.actions, ["status"])
        self.assertEqual(self.crm.return_value["status_id"], 50)
        self.monitor()
        self.assertTrue(self.send())
        self.assertEqual(self.notify.call_args.args[1], "work")
        self.assertFalse(self.send())

    def test_disk_and_crm_failures_on_same_order_have_separate_messages(self):
        job = self.prepare("success")
        self.disk.side_effect = connections.ArchiveConflict()
        self.amo.update_lead.side_effect = RuntimeError("amoCRM API returned HTTP 503.")
        self.drain()
        self.monitor()
        self.assertTrue(self.send())
        self.assertTrue(self.send())
        self.assertFalse(self.send())
        messages = {call.args[1]: call.args[2] for call in self.notify.call_args_list}
        self.assertIn("контрольная сумма", messages["work"])
        self.assertNotIn("HTTP 503", messages["work"])
        self.assertIn("HTTP 503", messages["technical"])
        self.assertNotIn("контрольная сумма", messages["technical"])
        report = self.detail(job)["report"]
        self.assertIn("HTTP 503", report)
        self.assertIn("контрольная сумма", report)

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
        self.monitor()
        self.assertTrue(self.send())
        self.assertEqual(self.notify.call_args.args[1], "technical")
        self.assertIn("HTTP 503", self.notify.call_args.args[2])
        self.assertNotIn("Ошибка загрузки на Диск", self.notify.call_args.args[2])
        self.now += 1
        self.amo.get_lead.side_effect = lambda lead: self.crm.return_value
        self.drain()
        self.assertEqual(self.detail(job)["state"], "finished")
        self.monitor()
        self.assertTrue(self.send())
        self.assertIn("Восстановлено", self.notify.call_args.args[2])
        self.assertEqual(self.notify.call_args.args[1], "technical")
        self.assertFalse(self.send())

    def test_delayed_webhook_between_clear_and_status(self):
        job = self.prepare("manual")
        self.step()
        # Emulate an operation already queued by the previous release.
        with self.db.transaction() as db:
            db.execute("UPDATE designer_outbox SET operation='clear_field',payload=json_remove(payload,'$.clear_spec') "
                       "WHERE operation='move_status' AND job_id=?", (job,))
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
        other = self.client.get("/admin/connections", headers={"X-Bellenne-User-Id": "9"})
        self.assertEqual(other.json(), response)
        self.assertNotIn("private-disk-token", other.text)
        self.assertEqual(
            self.client.put(
                "/admin/connections", json={"technical": "http://x"}, headers=ADMIN
            ).status_code,
            422,
        )

    def test_upgrade_recovers_an_existing_archive_with_old_name(self):
        job = self.prepare("success")
        self.admin("PUT", "/admin/connections", {"disk": "mock"})
        with self.db.transaction() as db:
            db.execute("DELETE FROM designer_schema_versions WHERE version='008_disk_oauth'")
            db.execute("DROP TABLE designer_disk_authorizations")
            db.execute("UPDATE designer_outbox SET attempts=1,state='unknown',retry_at=0 WHERE job_id=?", (job,))
            checksum = db.execute("SELECT sha256 FROM designer_artifacts WHERE job_id=?", (job,)).fetchone()[0]
        self.db.migrate()
        paths = []

        def handle(req):
            paths.append(req.url.params["path"])
            if paths[-1].endswith("3 3.zip"):
                return httpx.Response(404)
            return httpx.Response(200, json={"sha256": checksum, "public_url": "https://disk.invalid/client"})

        client = httpx.Client
        self.disk.side_effect = disk_archive
        with patch(
            "apps.proof.app.yandex_disk.httpx.Client",
            side_effect=lambda **kw: client(transport=httpx.MockTransport(handle)),
        ):
            self.drain()
        self.assertEqual(self.detail(job)["state"], "finished")
        self.assertEqual([p.split("/")[-1] for p in paths], ["3 3.zip", "3_3.zip", "3_3.zip"])
        self.assertEqual(self.actions, ["note", "status"])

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
