import io
import json
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4
from zipfile import ZipFile

import httpx
from designer_worker import publication
from designer_worker.engine import Worker
from test_worker import CONFIG, LocalOne, OneFixture, picture

from apps.designer.app.contracts import Spec
from apps.designer.app.intake import create_job
from apps.designer.app.queue import maintain

GOOD = {"query": "AB-10", "width": 10, "height": 10}
BAD = GOOD | {"query": "AB-11"}


class PowerLoss(BaseException):
    pass


class Orders(OneFixture):
    def setUp(self):
        super().setUp()
        self.output = self.folder / "never_written"
        self.output.mkdir()
        self.order = self.output / "Декабрь 2026" / "Test-1"
        self.source = picture(self.root, "test/AB-10 Лес.png", (3150, 2100))
        self.enterContext(
            patch("httpx.HTTPTransport.handle_request", side_effect=AssertionError("External HTTP"))
        )

    def enqueue(self, *rows, mode="test"):
        spec = Spec(version=1, request_id=uuid4(), layouts=list(rows))
        with self.app.state.database.transaction() as db:
            return create_job(
                db,
                mode,
                "Test-1",
                spec,
                spec.model_dump_json(),
                {"success": 20, "designer": 30, "error": 50},
            )

    def production(self):
        if not hasattr(self, "prod_http"):
            self.prod_http = LocalOne(self.one, self.register("production"))

        def resolve(value):
            if value not in CONFIG["production"].values():
                raise AssertionError("Unexpected root")
            return self.root if value == CONFIG["production"]["source_root"] else self.output

        return Worker(self.state, self.prod_http, "production", resolve=resolve, clock=lambda: self.now)

    def test_diagnostics_thumbnails_and_dedup(self):
        self.admin("PUT", "/admin/settings", CONFIG | {"diagnostics": True})
        job = self.enqueue(GOOD | {"panel_markup": True})
        self.http.lose = "artifacts"
        with self.assertRaises(httpx.ReadTimeout):
            self.worker.tick()
        self.restart().tick()
        detail = self.detail(job)
        self.assertEqual(detail["outcome"], "success")
        self.assertEqual(len(detail["diagnostics"]), 1)
        self.assertEqual(
            sorted(r["role"] for r in detail["artifacts"]),
            ["crop", "fragments", "markup", "result", "source"],
        )
        self.assertFalse(detail["delivery"] or detail["messages"])
        self.assertTrue(json.loads(detail["diagnostics"][0]["report"])["candidates"])

    def test_search_alias_from_admin_and_safe_pause(self):
        job = self.admin(
            "POST",
            "/admin/test-jobs",
            {
                "order_number": "test",
                "search_only": True,
                "spec": {"version": 1, "request_id": str(uuid4()), "layouts": [GOOD | {"query": "Рассве"}]},
            },
        )["job_id"]
        self.admin("PUT", "/admin/workers/test/pause", {"paused": True})
        self.worker.tick()
        self.assertEqual(self.detail(job)["state"], "queued")
        self.admin("PUT", "/admin/workers/test/pause", {"paused": False})
        self.worker.tick()
        self.admin("POST", f"/admin/jobs/{job}/alias/1/0")
        self.worker.heartbeat()
        self.worker.heartbeat()
        from designer_worker.search import search

        self.assertEqual(search(self.state, "Рассве")["method"], "alias")
        self.assertEqual(self.state.commands("done"), [])

    def test_restart_uses_existing_source_dimensions_without_scanning(self):
        picture(self.root, "AB-10.jpg", (1000, 1000))
        self.worker.tick()
        index = self.state.get("index")
        self.assertEqual(index["count"], 3)
        job = self.enqueue(GOOD)
        with patch("designer_worker.engine.refresh", side_effect=AssertionError("Unexpected reindex")):
            self.restart().tick()
        self.assertEqual(self.detail(job)["outcome"], "success")
        self.assertEqual(self.state.get("index"), index)
        candidates = self.state.get("results")[0]["candidates"]
        self.assertEqual([row["path"] for row in candidates], ["test/AB-10 Лес.png"])

    def test_render_uses_portrait_variant_instead_of_exact_landscape_name(self):
        picture(self.root, "AB-25.jpg", (6150, 2260))
        picture(self.root, "AB-25_200х250.png", (2000, 2500))
        job = self.enqueue({"query": "AB-25", "width": 20, "height": 25})
        self.worker.tick()
        self.assertEqual(self.detail(job)["outcome"], "success")
        result = self.state.get("results")[0]
        self.assertEqual(result["candidates"][0]["path"], "AB-25_200х250.png")
        self.assertEqual(result["metrics"]["source_width"], 2000)
        self.assertEqual(result["metrics"]["source_height"], 2500)

    def test_prefer_suitable_variant_and_test_isolation(self):
        picture(self.root, "other/AB-10 Лес.png", (2000, 2000))
        job = self.enqueue(GOOD | {"width": 95, "height": 95, "panel_markup": True, "panel_width": 40})
        self.worker.tick()
        result = self.detail(job)
        self.assertEqual((result["state"], result["outcome"]), ("finished", "success"))
        self.assertEqual(result["delivery"] + result["artifacts"], [])
        # 70.56 -> 95 cm exceeds the old 30% limit. The square now fits without cropping.
        chosen = self.state.get("results")[0]["metrics"]
        self.assertEqual((chosen["source_width"], chosen["source_height"]), (2000, 2000))
        self.assertEqual(len(list((self.order / "1/Превью").glob("*.jpg"))), 3)
        self.assertTrue((self.order / "1/Исходник/Макет 1 95 х 95.tiff").is_file())
        self.assertFalse(any(self.folder.rglob("*.zip")))
        self.assertIsNone(self.state.pending())

    def test_search_rejects_better_ratio_when_height_increase_exceeds_150_cm(self):
        from designer_worker.search import search, suitability

        picture(self.root, "other/AB-10 Лес.png", (2000, 2000))
        self.worker.tick()
        item = {"width": 221, "height": 221}
        result = search(self.state, "AB-10", 221, 221, suitable=suitability(item, self.worker.config))
        # The square would grow by 150.44 cm, the landscape by 146.92 cm.
        self.assertEqual(result["candidates"][0]["width"], 3150)

    def test_bad_pixels_fallback_to_same_design_and_default_panel(self):
        broken = picture(self.root, "second/AB-10 Лес.jpg", (2000, 2000))
        broken.write_bytes(broken.read_bytes()[:1200])
        job = self.enqueue(GOOD | {"panel_markup": True})
        self.worker.tick()
        detail = self.detail(job)
        self.assertEqual(detail["outcome"], "success")
        self.assertEqual(json.loads(detail["items"][0]["layout"])["panel_width"], 100)
        self.assertEqual(self.state.get("results")[0]["candidates"][0]["width"], 3150)

    def test_exclusive_windows_order_lock(self):
        self.order.parent.mkdir()
        with (
            publication.order_lock(self.order),
            self.assertRaises(OSError),
            publication.order_lock(self.order),
        ):
            self.fail("Concurrent writer")
        with publication.order_lock(self.order):
            self.assertEqual(publication.next_numbers(self.order), (1, 1))

    def test_permit_expires_before_any_write(self):
        job = self.enqueue(GOOD)
        self.http.lose = "publication"
        with self.assertRaises(httpx.ReadTimeout):
            self.worker.tick()
        self.expire()
        self.restart().tick()
        self.assertEqual(self.state.pending()["stage"], "recovery")
        self.approve(job)
        self.restart().tick()
        self.assertIsNone(self.state.pending())
        self.assertEqual(self.detail(job)["outcome"], "error")
        self.assertFalse(self.order.exists())

    def test_partial_with_historical_manual_numbers_and_next_attempt(self):
        for file in (
            "1/Исходник/Макет 10 Лес.psd",
            "3 согласовано/Исходник/Макет 7 старый.tif",
            "3 согласовано/Превью/Макет 80.jpg",
            "1/Исходник/ЦП Макет 50.tiff",
        ):
            path = self.order / file
            path.parent.mkdir(parents=True, exist_ok=True)
            path.touch()
        job = self.enqueue(GOOD, BAD, GOOD, BAD, GOOD, mode="production")
        with patch.object(publication, "archive", side_effect=AssertionError("Partial ZIP")):
            self.production().tick()
        result = self.detail(job)
        self.assertEqual(result["outcome"], "partial")
        self.assertEqual([r["result_number"] for r in result["items"]], [11, None, 12, None, 13])
        self.assertEqual(result["artifacts"], [])
        self.assertEqual(len(list((self.order / "4/Исходник").iterdir())), 3)
        self.assertEqual(publication.next_numbers(self.order), (5, 14))
        self.enqueue(GOOD, mode="production")
        self.production().tick()
        self.assertTrue((self.order / "5/Исходник/Макет 14 10 х 10.tiff").exists())

    def test_month_rollover_includes_manual_and_legacy_numbers(self):
        legacy = self.output / "Test-1/4/Исходник/Макет 10 Лес.psd"
        legacy.parent.mkdir(parents=True)
        legacy.touch()
        self.enqueue(GOOD)
        self.worker.tick()
        self.assertTrue((self.order / "5/Исходник/Макет 11 10 х 10.tiff").exists())
        self.now += 31 * 86400
        self.enqueue(GOOD)
        self.worker.tick()
        january = self.output / "Январь 2027/Test-1"
        self.assertTrue((january / "6/Исходник/Макет 12 10 х 10.tiff").exists())

    def test_no_success_no_folder_or_publication(self):
        (self.root / "Брак.jpg").write_bytes(b"bad")
        job = self.enqueue(
            BAD, GOOD | {"query": "Брак"}, GOOD | {"width": 400}, GOOD | {"crop_position": "top"}
        )
        self.worker.tick()
        detail = self.detail(job)
        self.assertEqual(detail["outcome"], "manual")
        self.assertEqual(
            [json.loads(r["result"])["reason"] for r in detail["items"]],
            ["source_missing", "source_corrupt", "quality", "crop"],
        )
        self.assertEqual(detail["artifacts"] + detail["publication"], [])
        self.assertFalse(self.order.exists())

    def test_production_exact_archive_lost_ack_and_expired_generation(self):
        job = self.enqueue(GOOD, GOOD | {"panel_markup": True, "panel_width": 5}, mode="production")
        worker = self.production()
        self.prod_http.lose = "artifacts"
        with self.assertRaises(httpx.ReadTimeout):
            worker.tick()
        self.assertEqual(len(self.detail(job)["artifacts"]), 1)
        self.expire()
        self.production().tick()
        self.assertEqual(self.state.pending()["stage"], "recovery")
        self.production().tick()
        self.assertEqual(self.detail(job)["state"], "recovery")
        self.approve(job)
        self.production().tick()
        self.production().tick()
        detail = self.detail(job)
        self.assertEqual(detail["outcome"], "success")
        self.assertEqual(detail["generation"], 2)
        self.assertEqual(len(detail["publication"]), 1)
        self.assertEqual(len(detail["artifacts"]), 1)
        self.assertEqual(len(detail["delivery"]), 1)
        self.assertFalse((self.order / "2").exists())
        from test_worker import ADMIN

        payload = self.one.get(
            "/admin/artifacts/" + str(detail["artifacts"][0]["id"]), headers=ADMIN
        ).content
        with ZipFile(io.BytesIO(payload)) as archive:
            files = list((self.order / "1/Превью").glob("*.jpg"))
            self.assertEqual(len(files), 5)
            self.assertEqual(set(archive.namelist()), {p.name for p in files})
            for file in files:
                self.assertEqual(archive.read(file.name), file.read_bytes())

    def expire(self):
        self.now += 120
        with self.app.state.database.transaction() as db:
            maintain(db, self.now)

    def approve(self, job):
        pub = self.detail(job)["publication"][0]["id"]
        self.admin(
            "POST",
            f"/admin/jobs/{job}/approve-recovery",
            {"publication_id": pub, "previous_writer_stopped": True},
        )

    def test_crash_between_files_resumes_private_staging(self):
        job = self.enqueue(GOOD)
        original = publication.durable_copy

        def interrupted(source, target, digest):
            if target.suffix == ".jpg":
                raise PowerLoss()
            original(source, target, digest)

        with patch.object(publication, "durable_copy", interrupted), self.assertRaises(PowerLoss):
            self.worker.tick()
        self.assertFalse((self.order / "1").exists())
        self.assertEqual(len(list(self.order.rglob("*.tiff"))), 1)
        self.restart().tick()
        self.assertEqual(self.detail(job)["outcome"], "success")
        self.assertEqual([path.name for path in self.order.iterdir()], ["1"])

    def test_crash_before_rename_requires_approval_and_integrity(self):
        job = self.enqueue(GOOD)
        original = Path.rename

        def interrupted(path, target):
            if path.name.startswith(".designer-"):
                raise PowerLoss()
            return original(path, target)

        with patch.object(Path, "rename", interrupted), self.assertRaises(PowerLoss):
            self.worker.tick()
        self.expire()
        self.restart().tick()
        self.approve(job)
        file = next(self.order.rglob("*.tiff"))
        saved = file.read_bytes()
        file.write_bytes(b"tamper")
        self.restart().tick()
        self.assertEqual(self.detail(job)["state"], "recovery")
        self.assertFalse((self.order / "1").exists())
        file.write_bytes(saved)
        self.restart().tick()
        self.restart().tick()
        self.assertEqual(self.detail(job)["outcome"], "success")
        self.assertEqual([path.name for path in self.order.iterdir()], ["1"])

    def test_crash_immediately_after_rename_and_lost_final_ack(self):
        job = self.enqueue(GOOD)
        original = Path.rename

        def interrupted(path, target):
            result = original(path, target)
            if path.name.startswith(".designer-"):
                raise PowerLoss()
            return result

        with patch.object(Path, "rename", interrupted), self.assertRaises(PowerLoss):
            self.worker.tick()
        marker = self.order / "1" / publication.MARKER
        self.assertTrue(marker.exists())
        self.assertNotIn(self.state.pending()["job"]["lease_token"], marker.read_text("utf8"))
        self.http.lose = "complete"
        with self.assertRaises(httpx.ReadTimeout):
            self.restart().tick()
        self.now += 60
        self.restart().tick()
        self.assertIsNone(self.state.pending())
        self.assertEqual(self.detail(job)["outcome"], "success")
        self.assertEqual([path.name for path in self.order.iterdir()], ["1"])

    def test_lost_permit_and_competing_manual_folder(self):
        job = self.enqueue(GOOD)
        self.http.lose = "publication"
        with self.assertRaises(httpx.ReadTimeout):
            self.worker.tick()
        self.assertFalse(self.order.exists())
        manual = self.order / "1/Исходник/Макет 1 ручной.psd"
        manual.parent.mkdir(parents=True)
        manual.write_bytes(b"manual")
        self.restart().tick()
        self.assertEqual(self.detail(job)["state"], "recovery")
        self.assertEqual(manual.read_bytes(), b"manual")
        self.assertFalse((self.order / "2").exists())

    def test_io_failure_before_permit_is_technical(self):
        job = self.enqueue(GOOD)
        with patch("designer_worker.render.shutil.copyfile", side_effect=PermissionError()):
            self.worker.tick()
        self.assertEqual(self.detail(job)["state"], "retry_wait")
        self.assertFalse(self.order.exists())
        self.assertIsNone(self.state.pending())
        self.now += 2
        self.restart().tick()
        self.assertEqual(self.detail(job)["outcome"], "success")

    def test_gui_trial_uses_test_profile_only(self):
        from designer_worker.gui import Monitor, QApplication

        application = QApplication.instance() or QApplication([])
        self.worker.tick()
        monitor = Monitor(self.state)
        self.addCleanup(monitor.close)
        self.addCleanup(monitor.tray.hide)
        monitor.query.setText("AB-10")
        for size in monitor.sizes:
            size.setValue(10)
        monitor.markup.click()
        monitor.trial.click()
        self.http.calls.clear()
        self.worker.tick()
        monitor.refresh()
        application.processEvents()
        self.assertEqual(self.http.calls, [])
        result = Path(monitor.trial_result.text())
        self.assertTrue(result.is_relative_to(self.output / "Декабрь 2026"))
        self.assertEqual(len(list(result.rglob("*.tiff"))), 1)
        self.assertEqual(len(list(result.rglob("*.jpg"))), 3)
        self.assertFalse(self.state.get("trial"))
        self.state.put(mode="production")
        with self.assertRaises(ValueError):
            self.state.request_trial(GOOD)
