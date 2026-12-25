import io
import os
import struct
from pathlib import Path
from unittest.mock import patch

import numpy as np
from designer_worker.composition import Refused, geometry, origin, panel_cuts, pixels
from designer_worker.index import dimensions
from designer_worker.render import (
    SRGB,
    marked_preview,
    named_files,
    panel_labels,
    prepare,
)
from PIL import Image, ImageCms, ImageDraw
from test_worker import Base

LIMITS = {"max_height_increase_cm": 150}
ROW = {"width": 10, "height": 10, "crop_position": "auto"}


class Rendering(Base):
    def setUp(self):
        super().setUp()
        self.input = self.root / "образец.png"
        self.work = self.folder / "work"

    def render(self, item=ROW, source=None):
        return prepare(source or self.input, self.work, item, LIMITS)

    def test_centimetre_limit_before_trim(self):
        for h, target, accepted in (
            (150, 250, True),
            (100, 250, True),
            (100, 250.1, False),
            (400, 550, True),
            (400, 550.1, False),
        ):
            with self.subTest(h=h, target=target):
                row = {"width": target, "height": target}
                if accepted:
                    self.assertEqual(geometry(pixels(h), pixels(h), row, LIMITS).height, pixels(target))
                else:
                    with self.assertRaisesRegex(Refused, "quality"):
                        geometry(pixels(h), pixels(h), row, LIMITS)
        source = pixels(100)
        row = {"width": 251, "height": 90}
        with self.assertRaisesRegex(Refused, "quality"):
            geometry(source, source, row, LIMITS)
        self.assertEqual(geometry(source, source, row | {"fit_all": True}, LIMITS).excess, (0, 0))
        with self.assertRaisesRegex(Refused, "quality"):
            geometry(source, source, {"width": 90, "height": 251, "fit_all": True}, LIMITS)
        legacy = {"max_height_increase_cm": 110, "max_height_increase_percent": 30}
        geometry(source, source, {"width": 200, "height": 100}, legacy)
        with self.assertRaisesRegex(Refused, "quality"):
            geometry(source, source, {"width": 220, "height": 100}, legacy)
        with self.assertRaisesRegex(Refused, "dimensions"):
            geometry(source, source, ROW | {"width": 0.001}, LIMITS)

    def test_direction_is_removed_side(self):
        for size, start, end in (((600, 300), "left", "right"), ((300, 600), "top", "bottom")):
            plan = geometry(*size, ROW, LIMITS)
            self.assertEqual(origin(plan, start), plan.excess)
            self.assertEqual(origin(plan, end), (0, 0))
            self.assertEqual(origin(plan, "center"), tuple(round(v / 2) for v in plan.excess))
            with self.assertRaisesRegex(Refused, "crop"):
                geometry(*size, ROW | {"crop_position": "top" if start == "left" else "left"}, LIMITS)

    def test_small_source_rejected_even_if_cached_size_was_larger(self):
        Image.new("RGB", (1999, 1000)).save(self.input)
        with self.assertRaisesRegex(Refused, "source_missing"):
            self.render()
        self.assertFalse((self.work / "layout.tiff").exists())

    def test_mirror_before_crop_and_only_explicit_stretch(self):
        image = Image.new("RGB", (2000, 1000), "red")
        image.paste("blue", (1000, 0, 2000, 1000))
        image.save(self.input)
        for mirrored, color in ((False, (0, 0, 255)), (True, (255, 0, 0))):
            metrics = self.render(ROW | {"mirror": mirrored, "crop_position": "left"})
            self.assertEqual(metrics["scale_x"], metrics["scale_y"])
            with Image.open(self.work / "layout.tiff") as result:
                self.assertEqual(result.getpixel((100, 100)), color)
        metrics = self.render(ROW | {"fit_all": True, "crop_position": None})
        self.assertNotEqual(metrics["scale_x"], metrics["scale_y"])
        with Image.open(self.work / "layout.tiff") as result:
            self.assertEqual(result.getpixel((50, 10)), (255, 0, 0))
            self.assertEqual(result.getpixel((250, 10)), (0, 0, 255))

    def test_salient_edge_subject_and_symmetry(self):
        for start in [10, 430, 850]:
            image = Image.new("RGB", (1000, 400), "white")
            ImageDraw.Draw(image).ellipse((start, 130, start + 140, 270), fill="red")
            image.resize((2000, 800)).save(self.input)
            metrics = self.render()
            x = (start + 70) * 2 * metrics["scale_x"] - metrics["crop_x"]
            self.assertTrue(45 < x < metrics["width"] - 45, x)
        image = Image.new("RGB", (1000, 400), "white")
        for start in (20, 840):
            ImageDraw.Draw(image).rectangle((start, 130, start + 139, 270), fill="black")
        image.resize((2000, 800)).save(self.input)
        with self.assertRaisesRegex(Refused, "crop"):
            self.render()

    def test_panel_dimensions_header_and_remainder(self):
        item = {"width": 350, "height": 270, "panel_width": 100}
        labels = list(panel_labels(item, 1000))
        self.assertEqual([text for _, _, text in labels], ["100 × 270 см"] * 3 + ["50 × 270 см"])
        self.assertEqual([x for x, _, _ in labels], [0, 286, 571, 857])
        image = Image.new("RGB", (1000, 771), "blue")
        marked = marked_preview(image, item)
        self.assertEqual(marked.size, (1000, 811))
        for left, right, _ in labels:
            self.assertLess(np.asarray(marked)[0:40, left:right].min(), 10)
            self.assertEqual(marked.getpixel((left + 3, 40)), (0, 0, 255))
        self.assertEqual(image.getpixel((286, 0)), (0, 0, 255))
        fractional = item | {"width": 301.25, "height": 250.5}
        self.assertEqual(list(panel_labels(fractional, 1000))[-1][2], "1,25 × 250,5 см")
        self.assertEqual(list(panel_labels(item | {"width": 55}, 1000)), [(0, 1000, "55 × 270 см")])
        self.assertEqual(len(list(panel_labels(item | {"width": 300}, 1000))), 3)
        narrow = marked_preview(image, item | {"width": 2100})
        band = np.asarray(narrow)[:narrow.height - image.height]
        for left, right, _ in panel_labels(item | {"width": 2100}, 1000):
            self.assertLess(band[:, left:right].min(), 10)

    def test_tiff_and_all_client_files(self):
        side = pixels(30)
        image = Image.new("RGB", (4 * side, 2 * side))
        colors = []
        for i in range(8):
            x, y = i % 4 * side, i // 4 * side
            color = (20 + i * 25, 200 - i * 20, 20)
            colors.append(color)
            image.paste(color, (x, y, x + side, y + side))
        image.save(self.input, icc_profile=SRGB)
        before = self.input.read_bytes()
        item = {"width": 120.0, "height": 60.0, "panel_markup": True, "panel_width": 30}
        self.render(item)
        files = named_files(self.work, item, 11)
        self.assertEqual(
            set(files),
            {
                "Исходник/Макет 11 120 х 60.tiff",
                "Превью/Макет 11 120 х 60.jpg",
                "Превью/Макет 11 120 х 60 Разметка.jpg",
                "Превью/фрагменты макета 11.jpg",
            },
        )
        self.assertEqual(self.input.read_bytes(), before)
        with Image.open(self.work / "layout.tiff") as result:
            self.assertEqual((result.size, result.mode), ((pixels(120), pixels(60)), "RGB"))
            self.assertEqual(result.tag_v2[258], (8, 8, 8))
            self.assertEqual(result.tag_v2[259], 5)
            self.assertEqual(result.info["dpi"], (72, 72))
            self.assertIn("srgb", ImageCms.getProfileName(io.BytesIO(result.info["icc_profile"])).lower())
            self.assertEqual(result.getpixel((10, result.height - 10)), colors[4])
        for path, file in files.items():
            if path.startswith("Исходник"):
                continue
            with Image.open(file) as jpg:
                w, h = (4 * side, 2 * side) if "фрагменты" in path else (1000, 500)
                self.assertEqual(jpg.width, w)
                self.assertGreater(jpg.height, h)
                if "Разметка" in path:
                    h += 40
                    self.assertLess(np.asarray(jpg)[:38].min(), 10)
                strip = np.asarray(jpg)[h + 4 :, :, :]
                self.assertLess(strip.min(), 10)
                self.assertGreater(strip.mean(), 230)
                if "фрагменты" in path:
                    for i, color in enumerate(colors):
                        pixel = jpg.getpixel((i % 4 * side + side // 2, i // 4 * side + side // 2))
                        self.assertTrue(np.allclose(pixel, color, atol=4))
        with (
            Image.open(self.work / "markup.png") as marked,
            Image.open(self.work / "preview.png") as original,
        ):
            for x in (250, 500, 750):
                self.assertEqual(marked.getpixel((x, 100)), (0, 0, 0))
                self.assertNotEqual(original.getpixel((x, 100)), (0, 0, 0))
        self.assertEqual(panel_cuts(350, 100, 350), [100, 200, 300])
        self.assertEqual(panel_cuts(300, 100, 300), [100, 200])

    def test_small_layout_entire_image_portrait_landscape_and_overlap(self):
        for w, h in ((20, 80), (80, 20), (30, 30)):
            size = (pixels(w), pixels(h))
            Image.new("RGB", size if max(size) >= 2000 else (2000, 2000), "green").save(self.input)
            row = {"width": w, "height": h}
            self.render(row)
            files = named_files(self.work, row, 1)
            self.assertEqual(len(files), 3)
            with Image.open(self.work / "fragments.png") as sheet:
                self.assertEqual(sheet.size, size if min(w, h) < 30 else (3400, 1700))
            with Image.open(self.work / "preview.png") as preview:
                self.assertEqual(max(preview.size), 1000)

    def test_color_profile_alpha_cmyk_and_corrupt_profiles(self):
        Image.new("RGBA", (2000, 300), (255, 0, 0, 0)).save(self.input)
        self.render()
        with Image.open(self.work / "layout.tiff") as result:
            self.assertEqual(result.getpixel((100, 100)), (255, 255, 255))
        cmyk = self.input.with_suffix(".tif")
        image = Image.new("CMYK", (2000, 300), (0, 255, 255, 0))
        for profile in (None, b"invalid", SRGB):
            image.save(cmyk, icc_profile=profile)
            with self.assertRaisesRegex(Refused, "color_profile"):
                self.render(source=cmyk)
        profile = Path(os.environ["WINDIR"]) / "System32/spool/drivers/color/RSWOP.icm"
        if not profile.exists():
            self.skipTest("Windows printing profile unavailable")
        image.save(cmyk, icc_profile=profile.read_bytes())
        self.render(source=cmyk)
        with Image.open(self.work / "layout.tiff") as result:
            red, green, blue = result.getpixel((80, 80))
            self.assertTrue(red > green and red > blue)
            self.assertEqual(result.mode, "RGB")

    def test_psd_stored_composite(self):
        psd = self.input.with_suffix(".psd")
        width, height = 2000, 300
        header = struct.pack(">4sH6xHIIHH", b"8BPS", 1, 3, height, width, 8, 3)
        area = width * height
        psd.write_bytes(header + bytes(14) + bytes([255]) * area + bytes(2 * area))
        self.assertEqual(dimensions(psd), (width, height))
        self.render(source=psd)
        with Image.open(self.work / "layout.tiff") as image:
            self.assertEqual(image.getpixel((100, 100)), (255, 0, 0))

    def test_read_failure_is_technical(self):
        Image.new("RGB", (300, 300)).save(self.input)
        with patch("shutil.copyfile", side_effect=PermissionError()), self.assertRaises(PermissionError):
            self.render()
