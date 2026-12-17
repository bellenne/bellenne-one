"""All coordinates refer to the visible (already mirrored) image."""

import math
from dataclasses import dataclass
from decimal import Decimal

import cv2
import numpy as np


class Refused(Exception):
    """Only deterministic file/geometry problems belong in a designer handoff."""


def pixels(cm):
    return round(cm / 2.54 * 72)


@dataclass(frozen=True)
class Geometry:
    width: int
    height: int
    scaled_width: int
    scaled_height: int

    @property
    def excess(self):
        return self.scaled_width - self.width, self.scaled_height - self.height


def geometry(w, h, item, config):
    if not w or not h:
        raise Refused("source_corrupt")
    if any(not 0 < item[key] <= 2_147_483_647 * 2.54 / 72 for key in ("width", "height")):
        raise Refused("dimensions")
    width, height = pixels(item["width"]), pixels(item["height"])
    if min(width, height) < 1:
        raise Refused("dimensions")
    if item.get("fit_all") is True:
        sw, sh = width, height
    else:
        factor = max(width / w, height / h)
        sw, sh = round(w * factor), round(h * factor)
    # Compare in the pixel grid, rounding the permitted height once.
    limit = min(
        h + config["max_height_increase_cm"] * 72 / 2.54,
        h * (1 + config["max_height_increase_percent"] / 100),
    )
    if sh > round(limit):
        raise Refused("quality")
    direction = item.get("crop_position")
    if (direction in ("left", "right") and sw == width) or (
        direction in ("top", "bottom") and sh == height
    ):
        raise Refused("crop")
    return Geometry(width, height, sw, sh)


def interest(rgb):
    # Proof's frequency-tuned Lab saliency, plus local detail and contours.
    lab = cv2.cvtColor(rgb, cv2.COLOR_RGB2LAB).astype(np.float32)
    smooth = cv2.GaussianBlur(lab, (0, 0), 1.4)
    broad = cv2.GaussianBlur(lab, (0, 0), 9)
    background = np.median(lab.reshape(-1, 3), axis=0)
    contrast = np.linalg.norm(smooth - background, axis=2)
    detail = np.linalg.norm(smooth - broad, axis=2)
    edges = cv2.Canny(rgb, 60, 160).astype(np.float32)
    return contrast + detail + cv2.GaussianBlur(edges, (0, 0), 2)


def auto_offset(values, keep):
    """Best sliding window with a penalty for cutting through important regions."""
    n = len(values)
    span = n - keep
    if not span or np.allclose(values, values[0]):
        return 0.5
    values = values.astype(np.float64)
    sums = np.r_[0, values.cumsum()]
    score = sums[keep:] - sums[:-keep]
    boundary = np.r_[0, values[1 : span + 1]] + np.r_[values[keep - 1 : -1], 0]
    score -= min(keep / 8, 10) * boundary
    symmetry = 1 - np.abs(values - values[::-1]).sum() / (2 * values.sum())
    offsets = np.linspace(0, 1, span + 1)
    score -= (offsets - 0.5) ** 2 * symmetry * values.sum()
    # Two equal competing subjects with no shared frame need a human decision.
    best = np.flatnonzero(np.isclose(score, score.max()))
    if best[-1] - best[0] >= keep and score[span // 2] < score.max():
        raise Refused("crop")
    return float(offsets[best[np.argmin(abs(offsets[best] - 0.5))]])


def origin(plan, direction, rgb=None):
    dx, dy = plan.excess
    if not (dx or dy) or direction in ("right", "bottom"):
        return 0, 0
    if direction in ("left", "top"):
        return dx, dy
    offset = 0.5
    if direction == "auto":
        projection = interest(rgb).sum(axis=0 if dx else 1)
        ratio = plan.width / plan.scaled_width if dx else plan.height / plan.scaled_height
        offset = auto_offset(projection, max(1, round(len(projection) * ratio)))
    return round(dx * offset), round(dy * offset)


def fragment_boxes(width, height, rgb):
    """Sample each of eight zones; allow overlap on small finished layouts."""
    side = pixels(30)
    heat = interest(rgb)
    rows, cols = heat.shape
    integral = cv2.integral(heat)
    boxes = []
    for row in range(2):
        for col in range(4):
            cx, cy = (col + 0.5) * width / 4, (row + 0.5) * height / 2

            def candidates(center, unit, extent):
                return sorted(
                    {
                        min(extent - side, max(0, round(center + i * unit / 10 - side / 2)))
                        for i in range(-4, 5)
                    }
                )

            def score(pair, cx=cx, cy=cy):
                x, y = pair
                l, t = int(x * cols / width), int(y * rows / height)
                r, b = math.ceil((x + side) * cols / width), math.ceil((y + side) * rows / height)
                energy = integral[b, r] - integral[b, l] - integral[t, r] + integral[t, l]
                distance = ((x + side / 2 - cx) * 4 / width) ** 2 + ((y + side / 2 - cy) * 2 / height) ** 2
                overlap = sum(max(0, side - abs(x - a)) * max(0, side - abs(y - b)) for a, b in boxes)
                return energy / ((r - l) * (b - t)) / (1 + overlap / side**2 + distance), -distance

            pairs = (
                (x, y) for x in candidates(cx, width / 4, width) for y in candidates(cy, height / 2, height)
            )
            boxes.append(max(pairs, key=score))
    return boxes


def panel_cuts(width, panel, image_width):
    width, panel = Decimal(str(width)), Decimal(str(panel))
    if panel <= 0 or panel * image_width < width:
        raise Refused("dimensions")
    return [round(i * panel * image_width / width) for i in range(1, math.ceil(width / panel))]
