"""Local speech-bubble candidate detection (OpenCV) + Set-of-Mark annotation for Gemini.

Gemini's raw bounding-box regression on dense manga pages (especially with Flash-Lite models)
often drifts or swaps boxes across adjacent bubbles. We therefore detect speech-bubble regions
locally using image processing, render numbered Set-of-Mark labels on a reference copy of the
page, and ask Gemini to pick the `region_id` for each recognized line of dialogue.
"""

from __future__ import annotations

import io
from dataclasses import dataclass

import cv2
import numpy as np
from PIL import Image, ImageDraw, ImageFont

# (white threshold offset from 95th-percentile paper level, erosion iterations)
# Larger erosion passes (5, 7) split conjoined double-bubbles connected by a narrow neck.
_DETECTION_PASSES: tuple[tuple[int, int], ...] = (
    (-18, 0),
    (-18, 2),
    (-18, 5),
    (-18, 7),
    (-42, 1),
    (-42, 3),
)
_LABEL_COLORS = (
    (225, 29, 72),
    (37, 99, 235),
    (5, 150, 105),
    (217, 119, 6),
    (147, 51, 234),
)


@dataclass(frozen=True)
class Region:
    x1: int
    y1: int
    x2: int
    y2: int

    @property
    def width(self) -> int:
        return max(0, self.x2 - self.x1)

    @property
    def height(self) -> int:
        return max(0, self.y2 - self.y1)

    @property
    def area(self) -> int:
        return self.width * self.height

    def intersection(self, other: "Region") -> int:
        return Region(
            max(self.x1, other.x1),
            max(self.y1, other.y1),
            min(self.x2, other.x2),
            min(self.y2, other.y2),
        ).area

    def to_box_2d(self, width: int, height: int) -> list[int]:
        """Return normalized [ymin, xmin, ymax, xmax] in 0-1000 space."""
        return [
            max(0, min(1000, int(round(self.y1 * 1000 / height)))),
            max(0, min(1000, int(round(self.x1 * 1000 / width)))),
            max(0, min(1000, int(round(self.y2 * 1000 / height)))),
            max(0, min(1000, int(round(self.x2 * 1000 / width)))),
        ]


def _detect_pass(gray: np.ndarray, threshold: int, erode_iter: int) -> list[Region]:
    h, w = gray.shape
    page_area = h * w
    white = (gray > threshold).astype(np.uint8)
    kernel = np.ones((3, 3), np.uint8)
    if erode_iter:
        white = cv2.erode(white, kernel, iterations=erode_iter)

    n, labels, stats, _ = cv2.connectedComponentsWithStats(white, connectivity=4)
    found: list[Region] = []
    for i in range(1, n):
        x, y, bw, bh, area = (int(v) for v in stats[i])
        if area < page_area * 0.0009 or area > page_area * 0.14 or bw < 14 or bh < 14:
            continue

        # Reject extreme skinny margin/gutter strips
        aspect = max(bw / float(bh), bh / float(bw))
        if aspect > 5.8:
            continue
        touches_edge = x <= 2 or y <= 2 or (x + bw) >= w - 2 or (y + bh) >= h - 2
        if touches_edge and (bh > h * 0.42 or bw > w * 0.55):
            continue

        comp = (labels[y : y + bh, x : x + bw] == i).astype(np.uint8)
        contours, _ = cv2.findContours(comp, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
        filled = np.zeros_like(comp)
        cv2.drawContours(filled, contours, -1, 1, thickness=-1)
        filled_area = int(filled.sum())
        if filled_area <= 0:
            continue

        # Text strokes appear as dark pixels inside the filled bubble contour.
        # For heavy-erosion passes, expand back to original footprint before measuring ink.
        pad = erode_iter * 1
        rx1 = max(0, x - pad)
        ry1 = max(0, y - pad)
        rx2 = min(w, x + bw + pad)
        ry2 = min(h, y + bh + pad)

        if erode_iter >= 4:
            padded_mask = np.zeros((ry2 - ry1, rx2 - rx1), dtype=np.uint8)
            padded_mask[y - ry1 : y - ry1 + bh, x - rx1 : x - rx1 + bw] = filled
            padded_mask = cv2.dilate(padded_mask, kernel, iterations=erode_iter)
            sub = gray[ry1:ry2, rx1:rx2]
            m_area = max(1, int(padded_mask.sum()))
            ink_thresh = min(175, max(110, threshold - 55))
            dark = ((sub < ink_thresh) & (padded_mask > 0)).astype(np.uint8)
            ink_ratio = int(dark.sum()) / m_area
            extent = m_area / float(max(1, (rx2 - rx1) * (ry2 - ry1)))
            hn, _, hstats, _ = cv2.connectedComponentsWithStats(dark, connectivity=8)
            glyph_holes = sum(
                1 for k in range(1, hn) if 6 <= int(hstats[k][4]) <= m_area * 0.22
            )
        else:
            holes = filled & (1 - comp)
            sub = gray[y : y + bh, x : x + bw]
            ink_thresh = min(175, max(110, threshold - 55))
            ink_ratio = int(((sub < ink_thresh) & (holes > 0)).sum()) / filled_area
            extent = filled_area / float(bw * bh)
            hn, _, hstats, _ = cv2.connectedComponentsWithStats(holes, connectivity=8)
            glyph_holes = sum(
                1 for k in range(1, hn) if 6 <= int(hstats[k][4]) <= filled_area * 0.22
            )

        if not (0.004 <= ink_ratio <= 0.42 and extent >= 0.42 and glyph_holes >= 1):
            continue

        found.append(Region(rx1, ry1, rx2, ry2))
    return found


def detect_bubble_regions(image: Image.Image, max_regions: int = 40) -> list[Region]:
    """Detect candidate speech-bubble regions in pixel coordinates of `image`."""
    gray = np.array(image.convert("L"))
    paper_level = int(np.percentile(gray, 95))

    candidates: list[Region] = []
    for offset, erode_iter in _DETECTION_PASSES:
        threshold = max(120, min(245, paper_level + offset))
        candidates.extend(_detect_pass(gray, threshold, erode_iter))

    # De-duplicate near-identical boxes across passes (prefer tighter fit)
    unique: list[Region] = []
    for c in sorted(candidates, key=lambda r: r.area):
        duplicate = False
        for u in unique:
            overlap = c.intersection(u) / max(1, min(c.area, u.area))
            ratio = c.area / max(1, u.area)
            if overlap > 0.82 and 0.68 < ratio < 1.47:
                duplicate = True
                break
        if not duplicate:
            unique.append(c)

    # Resolve containment:
    # - If a large box contains >=2 distinct sub-bubbles (e.g. a conjoined double-bubble split
    #   by erosion), drop the large combined box and keep the split lobes.
    # - If a large box contains 1 reasonable tighter box (>=28% area), drop the loose outer box.
    final = list(unique)
    changed = True
    while changed:
        changed = False
        for big in sorted(final, key=lambda r: r.area, reverse=True):
            inside = [
                s
                for s in final
                if s is not big and s.intersection(big) / max(1, s.area) > 0.78
            ]
            if not inside:
                continue
            substantial = [s for s in inside if s.area / max(1, big.area) >= 0.26]
            if len(inside) >= 2 and sum(s.area for s in inside) >= big.area * 0.35:
                final.remove(big)
                changed = True
                break
            if substantial:
                final.remove(big)
                changed = True
                break

    # Manga reading order approximation: top-to-bottom bands, right-to-left within a band
    final.sort(key=lambda r: (r.y1 // 80, -r.x2))
    return final[:max_regions]


def _load_font(size: int) -> ImageFont.ImageFont:
    try:
        return ImageFont.load_default(size=size)
    except TypeError:
        return ImageFont.load_default()


def build_annotated_image(image: Image.Image, regions: list[Region]) -> bytes:
    """Draw high-contrast numbered Set-of-Mark labels on a copy of the page."""
    canvas = image.convert("RGB").copy()
    draw = ImageDraw.Draw(canvas)
    font_size = max(18, canvas.width // 42)
    font = _load_font(font_size)

    for idx, r in enumerate(regions, start=1):
        color = _LABEL_COLORS[(idx - 1) % len(_LABEL_COLORS)]
        draw.rectangle([r.x1, r.y1, r.x2, r.y2], outline=color, width=3)
        label = str(idx)
        tb = draw.textbbox((0, 0), label, font=font)
        tw, th = tb[2] - tb[0], tb[3] - tb[1]
        pad = 4
        # Place badge inside top-left of box so adjacent boxes never hide each other's number
        lx = max(0, min(canvas.width - tw - pad * 2, r.x1 + 2))
        ly = max(0, min(canvas.height - th - pad * 2, r.y1 + 2))
        draw.rectangle(
            [lx, ly, lx + tw + pad * 2, ly + th + pad * 2],
            fill=color,
            outline=(255, 255, 255),
            width=1,
        )
        draw.text((lx + pad - tb[0], ly + pad - tb[1]), label, fill=(255, 255, 255), font=font)

    buf = io.BytesIO()
    canvas.save(buf, format="JPEG", quality=85)
    return buf.getvalue()


def detect_from_jpeg(image_bytes: bytes) -> tuple[list[list[int]], bytes | None]:
    """Return (normalized box_2d list, annotated JPEG bytes or None) for a page JPEG."""
    image = Image.open(io.BytesIO(image_bytes)).convert("RGB")
    regions = detect_bubble_regions(image)
    if not regions:
        return [], None
    boxes = [r.to_box_2d(image.width, image.height) for r in regions]
    return boxes, build_annotated_image(image, regions)
