import io
import os
import shutil
import tempfile
from decimal import Decimal
from pathlib import Path

import pyvips as vips
from PIL import Image, ImageCms, ImageDraw, ImageFont

from .composition import Refused, fragment_boxes, geometry, origin, panel_cuts, pixels
from .index import MIN_SOURCE_SIDE

# Avoid keeping local work files open across retries on Windows.
vips.cache_set_max(0)
SRGB = ImageCms.ImageCmsProfile(ImageCms.createProfile("sRGB")).tobytes()
ICC = "icc-profile-data"
DPI = 72


def flattened(path):
    # Pillow's initial PSD tile is the stored merged composite. Never seek into layers.
    with Image.open(path, formats=("PSD",)) as image:
        if not image.tile or image.mode not in ("RGB", "RGBA", "CMYK", "L", "P"):
            raise Refused("unsupported_file")
        profile = image.info.get("icc_profile")
        if image.mode == "P":
            image = image.convert("RGBA")
        data = image.tobytes()
        interp = {"CMYK": "cmyk", "L": "b-w"}.get(image.mode, "srgb")
        result = vips.Image.new_from_memory(data, *image.size, len(image.getbands()), "uchar").copy(
            interpretation=interp
        )
        if profile:
            result.set_type(vips.GValue.blob_type, ICC, profile)
        return result


def normalized(path):
    try:
        if path.suffix.lower() == ".psd":
            image = flattened(path)
        else:
            image = vips.Image.new_from_file(str(path), fail_on="error").autorot()
    except OSError as exc:
        if exc.errno is not None:
            raise
        raise Refused("source_corrupt") from exc
    except (ValueError, SyntaxError, KeyError, Image.DecompressionBombError) as exc:
        raise Refused("source_corrupt") from exc
    if image.get_typeof(ICC):
        try:
            profile = ImageCms.ImageCmsProfile(io.BytesIO(image.get(ICC)))
            expected = {"cmyk": "CMYK", "b-w": "GRAY", "grey16": "GRAY", "lab": "Lab"}.get(
                image.interpretation, "RGB"
            )
            if profile.profile.xcolor_space.strip() != expected:
                raise Refused("color_profile")
            image = image.icc_transform("srgb", embedded=True, depth=8)
        except (OSError, ValueError, vips.Error) as exc:
            raise Refused("color_profile") from exc
    elif image.interpretation == "cmyk":
        raise Refused("color_profile")
    else:
        image = image.colourspace("srgb")
    if image.hasalpha():
        image = image.flatten(background=[255, 255, 255])
    if image.bands != 3 or image.format != "uchar":
        raise Refused("unsupported_file")
    image = image.copy()
    image.set_type(vips.GValue.blob_type, ICC, SRGB)
    return image


def reduced(image, size):
    factor = size / max(image.width, image.height)
    return image.resize(factor, kernel="lanczos3")


def sample(image):
    if max(image.width, image.height) > 640:
        image = reduced(image, 640)
    return image.numpy()


def print_layout(source, destination, item, config):
    image = normalized(source)
    if max(image.width, image.height) < MIN_SOURCE_SIDE:
        raise Refused("source_missing")
    plan = geometry(image.width, image.height, item, config)
    if item.get("mirror") is True:
        image = image.fliphor()
    direction = item.get("crop_position") or "auto"
    analysis = sample(image) if direction == "auto" and any(plan.excess) else None
    x, y = origin(plan, direction, analysis)
    if config.get("diagnostics") or config.get("trial"):
        small = Image.fromarray(sample(image))
        small.save(destination.parent / "source.jpg", quality=86)
        fx, fy = small.width / plan.scaled_width, small.height / plan.scaled_height
        left, top = round(x * fx), round(y * fy)
        ImageDraw.Draw(small).rectangle(
            (
                left,
                top,
                max(left, round((x + plan.width) * fx) - 1),
                max(top, round((y + plan.height) * fy) - 1),
            ),
            outline="#ff375f",
            width=3,
        )
        small.save(destination.parent / "crop.jpg", quality=86)
    sx, sy = plan.scaled_width / image.width, plan.scaled_height / image.height
    if item.get("fit_all") is not True:
        sx = sy = max(plan.width / image.width, plan.height / image.height)
    layout = image.resize(sx, vscale=sy, kernel="lanczos3").crop(x, y, plan.width, plan.height)
    layout.tiffsave(
        str(destination),
        compression="lzw",
        keep=vips.ForeignKeep.ICC,
        resunit="inch",
        xres=DPI / 25.4,
        yres=DPI / 25.4,
        bigtiff=plan.width * plan.height * 4 >= 2**32,
    )
    return {
        "source_width": image.width,
        "source_height": image.height,
        "width": plan.width,
        "height": plan.height,
        "scale_x": sx,
        "scale_y": sy,
        "crop_x": x,
        "crop_y": y,
        "scaled_width": plan.scaled_width,
        "scaled_height": plan.scaled_height,
    }


def to_pillow(image):
    return Image.fromarray(image.numpy())


def panel_labels(item, image_width):
    width = Decimal(str(item["width"]))
    panel = Decimal(str(item.get("panel_width") or 100))
    cuts = panel_cuts(width, panel, image_width)
    left = 0
    for index, right in enumerate([*cuts, image_width]):
        actual = min(panel, width - index * panel)
        label = f"{cm(actual)} × {cm(item['height'])} см".replace(".", ",")
        yield left, right, label
        left = right


def marked_preview(preview, item):
    # Lay out the labels separately so no text covers the customer's image.
    font_path = Path(os.environ["WINDIR"]) / "Fonts" / "arial.ttf"
    font = ImageFont.truetype(str(font_path), 22)
    panels = list(panel_labels(item, preview.width))
    vertical = panels[0][1] < font.getlength(panels[0][2]) + 10
    row_height = 40
    if vertical:
        font = ImageFont.truetype(str(font_path), min(22, max(10, panels[0][1] - 6)))
        row_height = round(max(font.getlength(label) for _, _, label in panels)) + 12
    labels = []
    ends = []
    for left, right, label in panels:
        center = (left + right) // 2
        half = min(preview.width / 2, font.size / 2 + 2 if vertical else font.getlength(label) / 2 + 5)
        x = max(half, min(center, preview.width - half))
        # Stagger labels on narrow strips, including the final remainder.
        row = next((i for i, end in enumerate(ends) if end <= x - half), len(ends))
        if row == len(ends):
            ends.append(0)
        ends[row] = x + half
        labels.append((left, center, x, row, label))

    header = row_height * len(ends)
    marked = Image.new("RGB", (preview.width, preview.height + header), "white")
    marked.paste(preview, (0, header))
    draw = ImageDraw.Draw(marked)
    for left, center, x, row, label in labels:
        if left:
            draw.line((left, header, left, marked.height), width=3, fill="white")
            draw.line((left, header, left, marked.height), width=1, fill="black")
        y = header - row_height * row - row_height // 2
        if vertical:
            strip = Image.new("RGB", (row_height, font.size + 4), "white")
            ImageDraw.Draw(strip).text(
                (row_height // 2, strip.height // 2), label, font=font, anchor="mm", fill="black"
            )
            strip = strip.transpose(Image.Transpose.ROTATE_90)
            strip.thumbnail((preview.width, row_height))
            marked.paste(strip, (round(x - strip.width / 2), y - strip.height // 2))
        else:
            draw.text((x, y), label, font=font, anchor="mm", fill="black")
        if row or x != center:
            bottom = y + row_height // 2
            draw.line((x, bottom - 6, center, bottom - 2, center, header - 1), fill="black")
    return marked


def proofs(tiff, directory, item):
    image = vips.Image.new_from_file(str(tiff), fail_on="error")
    preview = to_pillow(reduced(image, 1000))
    preview.save(directory / "preview.png")
    if item.get("panel_markup"):
        marked_preview(preview, item).save(directory / "markup.png")
    if min(item["width"], item["height"]) < 30:
        sheet = image
    else:
        side = pixels(30)
        boxes = fragment_boxes(image.width, image.height, sample(image))
        sheet = vips.Image.arrayjoin([image.crop(x, y, side, side) for x, y in boxes], across=4)
    sheet.pngsave(str(directory / "fragments.png"), compression=2, keep=vips.ForeignKeep.NONE)


def prepare(source, directory, item, config):
    directory.mkdir(parents=True, exist_ok=True)
    tiff = directory / "layout.tiff"
    # Separate UNC read errors from errors decoding a complete local copy.
    with tempfile.TemporaryDirectory(dir=directory) as tmp:
        local = Path(tmp) / ("input" + source.suffix)
        before = source.stat()
        shutil.copyfile(source, local)
        after = source.stat()
        if local.stat().st_size != before.st_size or before.st_mtime_ns != after.st_mtime_ns:
            raise OSError("Unstable input")
        try:
            metrics = print_layout(local, tiff, item, config)
        except vips.Error as exc:
            # Unknown libvips/encoder failures are technical. Only known input
            # decoder failures qualify for a per-file refusal.
            if any(
                code in str(exc).lower()
                for code in (
                    "jpegload",
                    "pngload",
                    "tiffload",
                    "libpng",
                    "vipsjpeg",
                    "premature end",
                    "not a known file format",
                    "tiffread",
                    "corrupt jpeg",
                    "truncated",
                )
            ):
                raise Refused("source_corrupt") from exc
            raise OSError("Print pipeline failed") from exc
    try:
        proofs(tiff, directory, item)
        if config.get("diagnostics") or config.get("trial"):
            for role in ["result", "fragments"] + (["markup"] if item.get("panel_markup") else []):
                source = "preview" if role == "result" else role
                with Image.open(directory / (source + ".png")) as proof:
                    proof.thumbnail((800, 800), Image.Resampling.LANCZOS)
                    proof.save(directory / (role + ".jpg"), quality=86)
    except vips.Error as exc:
        raise OSError("Proof output failed") from exc
    return metrics


def caption(source, destination):
    # Adapted from ProofWorker.save_captioned_preview. Use Windows fonts,
    # even with a libvips build that omits Pango.
    with Image.open(source) as image:
        height = max(48, round(image.height * 0.12))
        font_file = Path(os.environ["WINDIR"]) / "Fonts" / "arial.ttf"
        font = ImageFont.truetype(str(font_file), min(72, round(height * 0.52)))
        name = destination.stem
        left, top, right, bottom = font.getbbox(name)
        ink = Image.new("L", (right - left, bottom - top))
        ImageDraw.Draw(ink).text((-left, -top), name, fill=255, font=font)
        ink.thumbnail((max(1, round(image.width * 0.95)), height - 12), Image.Resampling.LANCZOS)
        proof = Image.new("RGB", (image.width, image.height + height), "white")
        proof.paste(image)
        x = (image.width - ink.width) // 2
        y = image.height + (height - ink.height) // 2
        proof.paste("black", (x, y, x + ink.width, y + ink.height), ink)
        proof.save(destination, quality=95, subsampling=0, dpi=(DPI, DPI), icc_profile=SRGB)


def cm(value):
    return format(Decimal(str(value)).normalize(), "f")


def named_files(directory, item, number):
    stem = f"Макет {number} {cm(item['width'])} х {cm(item['height'])}"
    files = {f"Исходник/{stem}.tiff": directory / "layout.tiff"}
    names = {"preview": stem, "fragments": f"фрагменты макета {number}"}
    if item.get("panel_markup"):
        names["markup"] = stem + " Разметка"
    for role, name in names.items():
        path = directory / (name + ".jpg")
        caption(directory / (role + ".png"), path)
        files["Превью/" + path.name] = path
    return files
