import tempfile

from cryptography.fernet import Fernet
from fastapi.testclient import TestClient
from test_server import ADMIN, API, DesignerFixture, archive, result, spec

from apps.designer.app import connections
from apps.designer.app.db import digest
from apps.designer.app.main import create_app


class Connections(DesignerFixture):
    def save(self, **data):
        return self.admin("PUT", "/admin/connections", data)

    def test_empty_volume_and_restart_without_external_configuration(self):
        with (
            tempfile.TemporaryDirectory() as root,
            TestClient(create_app(root, poll=False)) as client,
        ):
            status = client.get("/admin/connections", headers=ADMIN).json()
            self.assertEqual(status["account"], "")
            self.assertFalse(status["webhook"] or status["needs_key"])
            self.assertFalse(any(status["connected"].values()))
            self.assertEqual(client.post("/webhooks/amocrm/synthetic").status_code, 404)
            self.assertEqual(status["artifact_limit"], 125829120)
            self.assertEqual(status["unpacked_limit"], 268435456)

        saved = self.save(amo="private-token", disk="disk-token", artifact_limit=65536)
        self.assertTrue(saved["connected"]["amo"])
        self.assertEqual(self.save(amo="", disk=" "), saved)
        with TestClient(create_app(self.temp.name, poll=False)) as client:
            self.assertEqual(client.get("/admin/connections", headers=ADMIN).json(), saved)
            self.assertEqual(connections.secret(client.app.state.database, "amo"), "private-token")
        self.assertFalse(self.save(amo=None)["connected"]["amo"])
        with self.assertRaises(ValueError):
            connections.secret(self.db, "amo")
        self.assertEqual(connections.secret(self.db, "disk"), "disk-token")
        config = self.client.get(API + "/config", headers=self.worker()).text
        for value in ("private-token", "disk-token", "webhook", "amo_url", "sample.amocrm.ru"):
            self.assertNotIn(value, config)

    def test_recover_previous_ciphertext_without_persisting_the_previous_key(self):
        key = Fernet.generate_key()
        old = Fernet(key).encrypt(b"old-token")
        with self.db.transaction() as db:
            db.execute("INSERT INTO designer_connections VALUES('amo',?)", (old,))
        self.assertTrue(self.admin("GET", "/admin/connections")["needs_key"])
        failed = self.client.put(
            "/admin/connections", headers=ADMIN, json={"recovery_key": Fernet.generate_key().decode()}
        )
        self.assertEqual(failed.status_code, 422)
        with self.db.transaction(write=False) as db:
            self.assertEqual(db.execute("SELECT encrypted FROM designer_connections").fetchone()[0], old)
        saved = self.save(recovery_key=key.decode())
        self.assertFalse(saved["needs_key"])
        self.assertNotIn(key.decode(), str(saved))
        self.assertNotEqual((self.db.root / "credentials.key").read_bytes(), key)
        self.assertEqual(connections.secret(self.db, "amo"), "old-token")
        with self.db.transaction(write=False) as db:
            self.assertNotEqual(db.execute("SELECT encrypted FROM designer_connections").fetchone()[0], old)

    def test_webhook_rotation_and_disconnection(self):
        self.save(amo="test-token")
        rotated = self.save(webhook_secret="second-key")
        self.assertTrue(rotated["webhook"])
        self.assertNotIn("second-key", str(rotated))
        with self.db.transaction(write=False) as db:
            self.assertEqual(connections.settings(db)["webhook_sha256"], digest("second-key"))
        self.assertEqual(self.client.post("/webhooks/amocrm/synthetic").status_code, 404)
        self.assertEqual(self.client.post("/webhooks/amocrm/second-key").status_code, 202)
        self.assertFalse(self.save(webhook_secret=None)["webhook"])
        self.assertEqual(self.client.post("/webhooks/amocrm/second-key").status_code, 404)
        self.save(webhook_secret="third-key")
        status = self.save(account="", amo_url="")
        self.assertFalse(status["connected"]["amo"] or status["webhook"])

    def test_explicit_replacement_if_old_key_is_lost(self):
        previous = Fernet(Fernet.generate_key())
        with self.db.transaction() as db:
            db.executemany(
                "INSERT INTO designer_connections VALUES(?, ?)",
                [(k, previous.encrypt(b"old")) for k in ("amo", "disk")],
            )
        response = self.client.put("/admin/connections", headers=ADMIN, json={"disk": None})
        self.assertEqual(response.status_code, 409)
        self.assertFalse(self.save(amo="replacement", disk=None)["needs_key"])
        self.assertEqual(connections.secret(self.db, "amo"), "replacement")

    def test_invalid_changes_are_atomic_and_do_not_echo_secrets(self):
        before = self.save(amo="original")
        for payload in (
            {"account": "0"},
            {"account": "invalid"},
            {"amo_url": "https://sample.invalid"},
            {"amo_url": "https://other.amocrm.ru", "webhook_secret": "fresh"},
            {"amo_url": "https://other.amocrm.ru", "amo": "private-token"},
            {"amo": {"invalid": "private-token"}},
            {"unexpected": "private-token"},
            {"recovery_key": ["private-token"]},
            {"webhook_secret": "private-token/"},
            {"technical": "http://chat.invalid/hooks/private-token", "amo": "changed"},
            {"artifact_limit": 128 * 1024**2},
            {"unpacked_limit": 0},
        ):
            with self.subTest(payload.keys()):
                response = self.client.put("/admin/connections", headers=ADMIN, json=payload)
                self.assertEqual(response.status_code, 422)
                self.assertNotIn("private-token", response.text)
        self.assertEqual(before, self.admin("GET", "/admin/connections"))
        self.assertEqual(connections.secret(self.db, "amo"), "original")

    def test_account_switch_does_not_redirect_pending_work(self):
        self.save(amo="old-token")
        self.ingest(spec())
        response = self.client.put(
            "/admin/connections",
            headers=ADMIN,
            json={
                "account": "2",
                "amo_url": "https://new.amocrm.ru",
                "amo": "new",
                "webhook_secret": "new",
            },
        )
        self.assertEqual(response.status_code, 409)
        self.assertEqual(connections.secret(self.db, "amo"), "old-token")
        self.assertEqual(self.admin("GET", "/admin/connections")["account"], "1")

    def test_limits_apply_to_next_upload_without_restart(self):
        self.ingest(spec())
        worker = self.worker()
        job = self.claim(worker)
        self.post(worker, job, "publication", {"items": [{"position": 1}]})
        _, entries = result()
        payload = archive(entries)
        self.save(artifact_limit=len(payload) - 1)
        self.upload(worker, job, payload, expected=413)
        self.save(artifact_limit=len(payload), unpacked_limit=1)
        self.upload(worker, job, payload, expected=422)
        self.save(unpacked_limit=sum(map(len, entries.values())))
        self.upload(worker, job, payload)
