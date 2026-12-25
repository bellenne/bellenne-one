import json
import tempfile
import threading
import time
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4
from zoneinfo import ZoneInfo

import httpx
from designer_worker.engine import Worker
from designer_worker.index import Interrupted, refresh, unc, window
from designer_worker.search import confirm, search
from designer_worker.security import api_url, exclusive
from designer_worker.service import configure
from designer_worker.state import State
from fastapi.testclient import TestClient
from PIL import Image

from apps.designer.app.main import create_app

ADMIN = {"X-Bellenne-User-Id": "10", "X-Bellenne-Csrf-Token": "demo", "X-CSRF-Token": "demo"}
CONFIG = {
    "test": {"source_root": r"\\sandbox\input", "output_root": r"\\sandbox\output"},
    "production": {"source_root": r"\\factory\input", "output_root": r"\\factory\output"},
    "lease_seconds": 8,
    "heartbeat_seconds": 1,
    "polling_seconds": 1,
    "retry_seconds": [1],
}
ZONE = ZoneInfo("Europe/Moscow")


def date(day, hour=3):
    return datetime(2026, 12, day, hour, tzinfo=ZONE).timestamp()


def picture(root, name, size=(2000, 300)):
    file = root / name
    file.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", size, "blue").save(file)
    return file


class Base(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.folder = Path(temp.name)
        self.root = self.folder / "input"
        self.root.mkdir()
        self.state = State(self.folder / "worker.sqlite3")
        self.stop = threading.Event()


class IndexTests(Base):
    def test_exact_mixed_sku_layout_and_conflict(self):
        picture(self.root, "a/BR-PR-04_Золотой лес_300x270.jpg")
        picture(self.root, "b/BR-PR-041_Луна.png")
        picture(self.root, "c/Сосны.tiff")
        refresh(self.state, self.root, self.stop)
        for text in (
            "ВR-РR-04",
            "BRPR04",
            "BR PR 04",
            "Золотой лес BR-PR-04",
            "BR-PR-04 Золотой лес",
            "Золотой лес",
        ):
            with self.subTest(query=text):
                result = search(self.state, text)
                self.assertIsNone(result["reason"])
                self.assertEqual(len(result["candidates"]), 1)
                self.assertTrue(result["candidates"][0]["path"].startswith("a/"))
        self.assertEqual(search(self.state, "BR-PR-0")["reason"], "source_missing")
        self.assertEqual(search(self.state, "BR-PR-04 Луна")["reason"], "source_conflict")
        self.assertEqual(search(self.state, "cjcys")["method"], "keyboard")

    def test_exact_name_does_not_hide_sizes_of_same_design(self):
        from designer_worker.composition import pixels
        from designer_worker.search import suitability

        for name in ("AB-10.jpg", "AB-10 Лес_200х250.jpg", "AB-10 Лес_240x300.jpg", "AB-100.jpg"):
            picture(self.root, name)
        refresh(self.state, self.root, self.stop)
        sizes = [(615, 226), (200, 250), (240, 300), (200, 250)]
        with self.state.open(True) as db:
            for name, (width, height) in zip(
                ("AB-10.jpg", "AB-10 Лес_200х250.jpg", "AB-10 Лес_240x300.jpg", "AB-100.jpg"),
                sizes,
                strict=True,
            ):
                db.execute(
                    "UPDATE files SET width=?,height=? WHERE relative=?",
                    (pixels(width), pixels(height), name),
                )
        limits = {"max_height_increase_cm": 150}
        for width, height, expected in [(200, 250, "AB-10 Лес_200х250.jpg"), (615, 226, "AB-10.jpg")]:
            item = {"width": width, "height": height}
            result = search(self.state, "AB-10", width, height, suitable=suitability(item, limits))
            self.assertIsNone(result["reason"])
            self.assertEqual(result["candidates"][0]["path"], expected)
            self.assertEqual(len(result["candidates"]), 3)
        self.assertEqual(
            search(self.state, "AB-10 Лес", 200, 250)["candidates"][0]["path"], "AB-10 Лес_200х250.jpg"
        )

    def test_named_variants_and_distinct_designs(self):
        picture(self.root, "Лес.jpg", (4000, 1500))
        picture(self.root, "Лес_200x250.png", (2000, 2500))
        picture(self.root, "AB-11 Горы.jpg")
        picture(self.root, "AB-11 Берег.jpg")
        refresh(self.state, self.root, self.stop)
        result = search(self.state, "Лес", 200, 250)
        self.assertEqual(result["candidates"][0]["path"], "Лес_200x250.png")
        self.assertEqual(search(self.state, "AB-11", 200, 250)["reason"], "source_ambiguous")

    def test_ratio_tie_unreadable_and_alias(self):
        picture(self.root, "one/AB-10_Акварель.png", (1000, 2000))
        picture(self.root, "two/AB-10_Акварель.jpg", (2000, 1000))
        (self.root / "Брак.psd").write_bytes(b"broken")
        refresh(self.state, self.root, self.stop)
        self.assertEqual(search(self.state, "AB-10", 100, 200)["candidates"][0]["width"], 1000)
        self.assertEqual(search(self.state, "AB-10", 200, 100)["candidates"][0]["width"], 2000)
        self.assertEqual(search(self.state, "AB-10", 50, 50)["reason"], "source_ambiguous")
        self.assertEqual(search(self.state, "Брак")["reason"], "source_corrupt")
        typo = search(self.state, "Акварел")
        self.assertEqual((typo["method"], typo["reason"]), ("fuzzy", "source_ambiguous"))
        confirm(self.state, "Акварел", typo["candidates"][0]["path"])
        self.assertEqual(search(self.state, "Акварел")["method"], "alias")

    def test_preview_in_existing_index_does_not_shadow_the_original(self):
        preview = picture(self.root, "AB-10.jpg", (1999, 1999))
        picture(self.root, "prints/AB-10 Лес.png", (700, 2000))
        picture(self.root, "small/Закат.png", (1000, 600))
        index = refresh(self.state, self.root, self.stop)
        with self.state.open(True) as db:
            db.execute("INSERT INTO aliases VALUES(?,?,?,?)", (str(self.root), "zzz", preview.name, 1))
        state = State(self.state.path)
        with patch("designer_worker.index.walk", side_effect=AssertionError("Unexpected scan")):
            result = search(state, "AB-10", verify_root=self.root)
            self.assertEqual((result["method"], result["reason"]), ("sku", None))
            self.assertEqual([r["path"] for r in result["candidates"]], ["prints/AB-10 Лес.png"])
            for query in ("Закат", "Зака", "zzz"):
                self.assertEqual(search(state, query)["candidates"], [])
            with self.assertRaises(ValueError):
                confirm(state, "zzz", preview.name)
        self.assertEqual(state.get("index"), index)

    def test_direct_match_filters_long_edge_without_scan(self):
        refresh(self.state, self.root, self.stop)
        picture(self.root, "AB-10.jpg", (1999, 600))
        self.assertEqual(search(self.state, "AB-10", verify_root=self.root)["reason"], "source_missing")
        picture(self.root, "AB-10.png", (2000, 600))
        result = search(self.state, "AB-10", verify_root=self.root)
        self.assertEqual([r["path"] for r in result["candidates"]], ["AB-10.png"])

    def test_read_only_and_incremental(self):
        img = picture(self.root, "nested/Лес.jpeg")
        (self.root / "notes.txt").write_text("skip")
        before = (img.stat().st_mtime_ns, img.read_bytes())
        self.assertEqual(refresh(self.state, self.root, self.stop)["count"], 1)
        with patch(
            "designer_worker.index.dimensions", side_effect=AssertionError("unchanged source reread")
        ):
            self.assertEqual(refresh(self.state, self.root, self.stop)["changed"], 0)
        self.assertEqual((img.stat().st_mtime_ns, img.read_bytes()), before)
        self.assertEqual(sorted(p.name for p in self.root.rglob("*")), ["nested", "notes.txt", "Лес.jpeg"])
        picture(self.root, "replacement.png")
        img.unlink()
        refresh(self.state, self.root, self.stop)
        self.assertEqual(search(self.state, "Лес")["reason"], "source_missing")

    def test_disconnected_and_interrupted_scan_preserve_generation(self):
        picture(self.root, "Солнце.jpg")
        old = refresh(self.state, self.root, self.stop)
        with self.assertRaises(OSError):
            refresh(self.state, self.folder / "missing", self.stop)
        self.stop.set()
        with self.assertRaises(Interrupted):
            refresh(self.state, self.root, self.stop)
        self.stop.clear()

        def partial(root, stop):
            for i in range(501):
                yield root / f"{i}.jpg", (self.root / "Солнце.jpg").stat()
            raise PermissionError()

        with (
            patch("designer_worker.index.walk", partial),
            patch("designer_worker.index.dimensions", return_value=(10, 20)),
            self.assertRaises(PermissionError),
        ):
            refresh(self.state, self.root, self.stop)
        self.assertEqual(self.state.get("index"), old)
        self.assertIsNone(search(self.state, "Солнце")["reason"])
        self.assertEqual(search(self.state, "31")["reason"], "source_missing")
        self.assertEqual(refresh(self.state, self.root, self.stop)["count"], 1)

    def test_schedule_moscow_and_no_daytime_catchup(self):
        config = {"timezone": "Europe/Moscow", "index_weekday": 6, "index_hour": 3}
        for day, hour in [(5, 3), (6, 2), (6, 5), (7, 12), (12, 4)]:
            self.assertIsNone(window(config, date(day, hour)))
        self.assertEqual(window(config, date(6, 4)), "2026-12-06")
        self.assertEqual(window(config, date(13, 3)), "2026-12-13")
        with self.assertRaises(ValueError):
            window(config | {"index_hour": 12}, date(6, 12))

    def test_profile_encryption_single_instance_and_strict_paths(self):
        profile = self.folder / "profile"
        configure(profile, "https://one.invalid", "test", None, "unique-private-token")
        self.assertNotIn("unique-private-token", (profile / "profile.json").read_text())
        with exclusive(profile), self.assertRaises(RuntimeError), exclusive(profile):
            pass
        for path in (r"C:\local", r"\\host\share\..\dir", r"\\?\UNC\host\share", "relative"):
            with self.assertRaises(ValueError):
                unc(path)
        for url in ("http://one.invalid", "https://user:pass@one.invalid", "https://one.invalid/?token=t"):
            with self.assertRaises(ValueError):
                api_url(url)

    def test_service_registration_arguments_and_host(self):
        import sys

        from designer_worker import service

        with (
            patch.object(sys, "argv", ["designer-worker", "--startup", "auto", "install"]),
            patch.object(service.win32serviceutil, "InstallService") as install,
        ):
            service.main()
            self.assertEqual(install.call_args.kwargs["exeName"], sys.executable)
            self.assertEqual(install.call_args.kwargs["exeArgs"], "-I -m designer_worker.service host")
        with (
            patch.object(sys, "argv", ["designer-worker", "host"]),
            patch.object(service, "servicemanager") as manager,
        ):
            service.main()
            manager.PrepareToHostSingle.assert_called_once_with(service.DesignerService)
            manager.StartServiceCtrlDispatcher.assert_called_once()

    def test_stale_hit_is_rechecked_without_full_traversal(self):
        path = picture(self.root, "test/BR-PR-04_День.jpg")
        refresh(self.state, self.root, self.stop)
        path.unlink()
        with patch("designer_worker.index.walk", side_effect=AssertionError("Daytime crawl")):
            result = search(self.state, "BR-PR-04", verify_root=self.root)
        self.assertEqual(result["reason"], "source_missing")
        picture(self.root, "test/BR-PR-04_День.jpg", (901, 750))
        with self.assertRaises(OSError):
            search(self.state, "BR-PR-04", verify_root=self.root)

    def test_bounded_probe_and_path_input(self):
        refresh(self.state, self.root, self.stop)
        picture(self.root, "Новинка.jpg")
        picture(self.folder, "Скрыто.png")
        with patch("os.scandir", side_effect=AssertionError("Unexpected recursive scan")):
            self.assertEqual(search(self.state, "Новинка", verify_root=self.root)["method"], "direct")
            self.assertFalse(search(self.state, "../Скрыто", verify_root=self.root)["candidates"])


class LocalOne:
    """In-process transport with an optional lost response, never a TCP listener."""

    def __init__(self, client, token):
        self.client = client
        self.headers = {"Authorization": "Bearer " + token}
        self.calls = []
        self.lose = None

    def request(self, method, path, **kwargs):
        self.calls.append((path, kwargs))
        headers = self.headers | kwargs.pop("headers", {})
        response = self.client.request(method, "/api/v1/" + path, headers=headers, **kwargs)
        if self.lose and path.endswith(self.lose):
            self.lose = None
            raise httpx.ReadTimeout("Lost response")
        return response


class OneFixture(Base):
    def setUp(self):
        super().setUp()
        self.now = date(5, 15)
        self.app = create_app(self.folder / "one", clock=lambda: self.now, poll=False)
        self.one = self.enterContext(TestClient(self.app))
        self.admin("PUT", "/admin/settings", CONFIG)
        self.http = LocalOne(self.one, self.register("test"))
        self.worker = self.restart()
        picture(self.root, "Каталог/BR-PR-04 Рассвет.jpg")

    def restart(self):
        def resolve(value):
            if value not in CONFIG["test"].values():
                raise AssertionError("Unexpected production access")
            return self.root if value == CONFIG["test"]["source_root"] else self.folder / "never_written"

        return Worker(State(self.state.path), self.http, "test", resolve=resolve, clock=lambda: self.now)

    def register(self, mode):
        return self.admin("POST", "/admin/workers", {"id": mode, "mode": mode})["token"]

    def admin(self, method, path, body=None):
        response = self.one.request(method, path, headers=ADMIN, json=body)
        self.assertLess(response.status_code, 300, response.text)
        return response.json()

    def create(self, only=True):
        layouts = [{"query": query, "width": 200, "height": 120} for query in ("BR-PR-04", "BR-PR-041")]
        return self.admin(
            "POST",
            "/admin/test-jobs",
            {
                "order_number": "test",
                "search_only": only,
                "spec": {"version": 1, "request_id": str(uuid4()), "layouts": layouts},
            },
        )["job_id"]

    def detail(self, job):
        return self.admin("GET", f"/admin/jobs/{job}")


class Integration(OneFixture):
    def test_worker_requests_only_centimetres_after_heartbeat(self):
        self.worker.configure()
        self.worker.heartbeat()
        self.worker.configure()
        self.assertEqual(self.worker.config["max_height_increase_cm"], 150)
        self.assertNotIn("max_height_increase_percent", self.worker.config)
        self.create()
        job = self.worker.request("POST", "jobs/claim-search")
        self.assertEqual(job["config"]["max_height_increase_cm"], 150)
        self.assertNotIn("max_height_increase_percent", job["config"])

    def test_end_to_end_and_queue_isolation(self):
        regular = self.create(False)
        diagnostic = self.create()
        self.worker.tick()
        self.assertEqual(self.detail(regular)["state"], "queued")
        job = self.detail(diagnostic)
        self.assertEqual((job["state"], job["stage"], job["outcome"]), ("finished", "search_checked", None))
        self.assertEqual(
            [json.loads(r["result"])["reason"] for r in job["items"]], [None, "source_missing"]
        )
        self.assertEqual(job["delivery"] + job["publication"] + job["artifacts"], [])
        self.assertFalse((self.folder / "never_written").exists())
        self.assertFalse(self.state.pending())
        self.assertEqual(
            self.one.post(
                "/api/v1/jobs/claim-search",
                headers={"Authorization": "Bearer " + self.register("production")},
            ).status_code,
            403,
        )

    def test_claim_and_report_retry_after_restarts(self):
        job = self.create()
        self.http.lose = "claim-search"
        with self.assertRaises(httpx.ReadTimeout):
            self.worker.tick()
        self.assertEqual(self.state.pending()["stage"], "claiming")
        self.http.lose = "search-report"
        with self.assertRaises(httpx.ReadTimeout):
            self.restart().tick()
        pending = self.state.pending()
        self.assertEqual(pending["stage"], "report")
        self.assertNotIn(pending["job"]["lease_token"].encode(), self.state.path.read_bytes())
        self.now += 120
        self.restart().tick()
        self.assertIsNone(self.state.pending())
        detail = self.detail(job)
        self.assertEqual(detail["generation"], 1)
        self.assertEqual([e["event"] for e in detail["events"]].count("finished"), 1)

    def test_interrupted_search_resumes_without_reindex_and_loses_expired_lease(self):
        job = self.create()
        self.http.lose = "progress"
        with self.assertRaises(httpx.ReadTimeout):
            self.worker.tick()
        self.state.request_index()
        self.state.put(paused=True)
        self.restart().tick()
        self.assertEqual(self.detail(job)["state"], "finished")
        self.assertEqual(self.state.get("index")["generation"], 1)
        self.restart().tick()
        self.assertEqual(self.state.get("index")["generation"], 2)
        self.state.put(paused=False)
        second = self.create()
        self.http.lose = "progress"
        with self.assertRaises(httpx.ReadTimeout):
            self.restart().tick()
        self.now += 10
        self.restart().tick()
        self.assertEqual(self.state.get("stage"), "lease_lost")
        self.restart().tick()
        self.now += 2
        self.restart().tick()
        self.assertEqual(self.detail(second)["generation"], 2)
        self.assertEqual(self.detail(second)["state"], "finished")

    def test_index_command_acknowledgement_and_weekly_dedup(self):
        self.worker.tick()
        self.now = date(6)
        self.worker.tick()
        self.restart().tick()
        self.assertEqual(self.state.get("index")["generation"], 2)
        self.now = date(13, 10)
        self.worker.tick()
        self.assertEqual(self.state.get("index")["generation"], 2)
        self.now = date(20)
        self.worker.tick()
        self.assertEqual(self.state.get("index")["generation"], 3)
        self.admin("POST", "/admin/workers/test/commands", {"command": "index"})
        self.worker.heartbeat()
        self.worker.tick()
        self.http.lose = "heartbeat"
        with self.assertRaises(httpx.ReadTimeout):
            self.worker.heartbeat()
        restarted = self.restart()
        restarted.tick()
        restarted.heartbeat()
        self.assertEqual(self.state.get("index")["generation"], 4)
        self.assertEqual(self.state.commands("done"), [])

    def test_slow_search_keeps_independent_heartbeat(self):
        job = self.create()
        started = threading.Event()
        release = threading.Event()

        def slow(*args, **kwargs):
            started.set()
            release.wait(8)
            return search(*args, **kwargs)

        with patch("designer_worker.engine.search", side_effect=slow):
            thread = threading.Thread(target=self.worker.run)
            thread.start()
            try:
                self.assertTrue(started.wait(5))
                self.now += 6
                self.worker.heartbeat_wake.set()
                until = time.monotonic() + 4
                while self.state.get("expires") != self.now + 8 and time.monotonic() < until:
                    time.sleep(0.04)
                self.assertEqual(self.state.get("expires"), self.now + 8)
                self.now += 4
                release.set()
                until = time.monotonic() + 4
                while self.detail(job)["state"] != "finished" and time.monotonic() < until:
                    time.sleep(0.04)
                self.assertEqual(self.detail(job)["state"], "finished")
            finally:
                release.set()
                self.worker.shutdown()
                thread.join(6)
            self.assertFalse(thread.is_alive())

    def test_production_only_polls_normal_queue(self):
        http = LocalOne(self.one, self.register("production"))
        worker = Worker(
            self.state, http, "production", resolve=lambda value: self.root, clock=lambda: self.now
        )
        worker.tick()
        worker.heartbeat()
        self.assertEqual([path for path, _ in http.calls], ["config", "jobs/claim", "workers/heartbeat"])
        with self.assertRaises(ValueError):
            Worker(self.state, http, "test").configure()

    def test_ordinary_render_cannot_be_completed_with_search_report(self):
        job = self.create(False)
        claim = self.http.request("POST", "jobs/claim").json()
        response = self.http.request(
            "POST",
            f"jobs/{job}/search-report",
            headers={"Idempotency-Key": "x"},
            json=self.worker.lease(claim)
            | {
                "items": [
                    {"position": i, "reason": "source_missing", "method": "none", "candidates": []}
                    for i in [1, 2]
                ]
            },
        )
        self.assertEqual(response.status_code, 409)
        self.assertEqual(self.detail(job)["state"], "processing")

    def test_gui_local_ipc(self):
        from designer_worker.gui import Monitor, QApplication

        app = QApplication.instance() or QApplication([])
        self.worker.tick()
        monitor = Monitor(State(self.state.path))
        monitor.query.setText("Рассвет")
        monitor.find()
        until = time.monotonic() + 3
        while monitor.future and time.monotonic() < until:
            app.processEvents()
            time.sleep(0.01)
        self.assertEqual(monitor.hits.rowCount(), 1)
        monitor.pause.click()
        monitor.reindex.click()
        self.assertTrue(self.state.get("paused"))
        self.assertEqual(self.state.commands("pending"), ["local"])
        monitor.tray.hide()
        monitor.close()
        self.worker.tick()
        self.assertEqual(self.state.get("stage"), "paused")
