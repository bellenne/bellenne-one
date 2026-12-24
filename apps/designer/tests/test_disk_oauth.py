import base64
import hashlib
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

import httpx
from test_server import ADMIN, DesignerFixture

from apps.designer.app import connections


class DiskAuthorization(DesignerFixture):
    def begin(self):
        data = {"client_id": "sample-client", "client_secret": "app-private"}
        result = self.admin("POST", "/admin/disk/authorize", data)
        url = urlsplit(result["url"])
        self.assertEqual((url.scheme, url.netloc, url.path), ("https", "oauth.yandex.ru", "/authorize"))
        self.assertNotIn("app-private", url.query)
        args = parse_qs(url.query)
        self.assertEqual(args["redirect_uri"], ["https://testserver/designer/oauth/yandex"])
        self.assertEqual(args["code_challenge_method"], ["S256"])
        self.challenge = args["code_challenge"][0]
        self.callback = "/oauth/yandex?code=1234567&state=" + args["state"][0]

    def finish(self, expected, headers=ADMIN):
        response = self.client.get(self.callback, headers=headers, follow_redirects=False)
        self.assertEqual(response.status_code, 303)
        self.assertEqual(response.headers["location"], "/designer/?disk=" + expected + "#settings")

    def test_consent_pkce_one_use_refresh_and_manual_replacement(self):
        self.begin()
        self.finish("cancelled", ADMIN | {"X-Bellenne-User-Id": "19"})
        with (
            patch.object(connections.httpx, "post") as post,
            patch.object(connections, "YandexDiskClient") as disk,
        ):
            post.return_value = httpx.Response(
                200,
                request=httpx.Request("POST", "https://oauth.yandex.ru/token"),
                json={"access_token": "disk-private", "refresh_token": "refresh-private", "expires_in": 120},
            )
            self.finish("connected")
            args = post.call_args.kwargs["data"]
            self.assertEqual(args["grant_type"], "authorization_code")
            self.assertEqual(args["code"], "1234567")
            self.assertEqual(args["client_secret"], "app-private")
            challenge = hashlib.sha256(args["code_verifier"].encode()).digest()
            self.assertEqual(base64.urlsafe_b64encode(challenge).decode().rstrip("="), self.challenge)
            self.finish("cancelled")
            self.assertEqual(post.call_count, 1)
            client = disk.return_value.__enter__.return_value.client
            self.assertEqual(
                [call.args[0] for call in client.get.call_args_list],
                [
                    "https://cloud-api.yandex.net/v1/disk/resources",
                    "https://cloud-api.yandex.net/v1/disk/resources/upload",
                ],
            )
            client.put.assert_not_called()
            self.assertEqual(connections.secret(self.db, "disk"), "disk-private")
            post.return_value = httpx.Response(
                200,
                request=httpx.Request("POST", "https://oauth.yandex.ru/token"),
                json={"access_token": "updated", "refresh_token": "next-private", "expires_in": 86400},
            )
            self.admin("POST", "/admin/disk/check", {})
            self.assertEqual(post.call_args.kwargs["data"]["grant_type"], "refresh_token")
            self.assertEqual(post.call_args.kwargs["data"]["refresh_token"], "refresh-private")
            self.assertEqual(connections.disk_token(self.db), "updated")
            self.assertEqual(post.call_count, 2)
        status = self.admin("GET", "/admin/connections")
        self.assertTrue(status["connected"]["disk"])
        self.assertNotIn("private", str(status))
        with self.db.transaction(write=False) as db:
            for row in db.execute("SELECT encrypted FROM designer_connections"):
                self.assertNotIn(b"private", row[0])
        self.admin("PUT", "/admin/connections", {"disk": "manual"})
        self.assertEqual(connections.disk_token(self.db), "manual")
        with self.assertRaises(ValueError):
            connections.secret(self.db, "disk_oauth")

    def test_invalid_disk_preserves_previous_token(self):
        self.admin("PUT", "/admin/connections", {"disk": "manual"})
        self.begin()
        with (
            patch.object(connections, "exchange_disk_token", return_value=("invalid", {})),
            patch.object(connections, "YandexDiskClient") as disk,
        ):
            disk.return_value.__enter__.return_value.client.get.side_effect = RuntimeError(
                "Яндекс.Диск: проверка подключения вернул HTTP 401: private"
            )
            self.finish("failed")
            response = self.client.post("/admin/disk/check", headers=ADMIN, json={"token": "bad-private"})
            self.assertEqual(response.status_code, 422)
            self.assertIn("HTTP 401", response.text)
            self.assertNotIn("private", response.text)
        self.assertEqual(connections.disk_token(self.db), "manual")

    def test_expired_state_csrf_and_client_id_in_token_field(self):
        self.begin()
        with self.db.transaction() as db:
            db.execute("UPDATE designer_disk_authorizations SET expires_at=0")
        self.finish("cancelled")
        response = self.client.post("/admin/disk/authorize", headers={"X-Bellenne-User-Id": "41"}, json={})
        self.assertEqual(response.status_code, 403)
        response = self.client.put("/admin/connections", headers=ADMIN, json={"disk": "a" * 32})
        self.assertEqual(response.status_code, 422)
        self.assertNotIn("a" * 32, response.text)
