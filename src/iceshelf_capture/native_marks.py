"""Child-only detection of solid registration marks (#9). Never import in the parent.

Mark anchors are solid dark squares of a known point size. To stay inside the worker CPU
budget, dark components are found ONCE per rendered page on a binary image reduced to about
50 DPI (Pillow's C-level averaging and thresholding); every anchor and every cardinal turn
reuses that candidate list instead of flood-filling every search window at full resolution.
Each plausible candidate is refined to an exact center inside a small full-resolution
window of twice the mark size, where the blob checks run: size, aspect ratio, overall fill,
interior solidness (the central 50 percent of the bounding box must be almost solid, so a
thick hollow outline fails), and completeness — a component that touches the window border
is only accepted when that border is the image edge, so a partially visible component is
never measured as if it were whole. Explicit work bounds (dark-pixel budget, component
count, flood-fill visits) turn an intractable page into a rejection with a review reason
instead of the worker's CPU timeout.
"""

import math
from dataclasses import dataclass

from PIL import Image

from iceshelf_capture.geometry import Point, RasterGeometry, pixel_to_point, point_to_pixel

REDUCED_DPI = 50.0
# Keep at least this many reduced pixels per side of the smallest mark, so tiny marks
# survive the reduction (the factor shrinks below dpi/REDUCED_DPI when they would not).
MIN_REDUCED_MARK_PX = 4.0
DARK_THRESHOLD = 128
MIN_CANDIDATE_PX = 2  # reduced pixels; smaller dark specks are noise
MIN_SIZE_FACTOR = 0.5
MAX_SIZE_FACTOR = 1.6
MIN_FILL_RATIO = 0.45
MIN_ASPECT_RATIO = 0.55
MIN_INNER_FILL_RATIO = 0.8
# Coarse per-candidate filters on the reduced image, before any full-resolution work.
COARSE_MIN_FACTOR = 0.35
COARSE_MAX_FACTOR = 1.9
COARSE_MIN_FILL_RATIO = 0.35
COARSE_MIN_INNER_FILL_RATIO = 0.7
COARSE_MARGIN_PT = 4.0  # search radius slack for the coarse centroid error
MAX_REFINEMENTS_PER_FIND = 12  # a real mark is among the nearest plausible candidates
# Work bounds per page; exceeding one raises MarkWorkError with a review reason.
MAX_DARK_FRACTION = 0.25
MAX_COMPONENTS = 8_000
MAX_WORK_PIXELS = 500_000


class MarkWorkError(Exception):
    """The page exceeds a mark search work bound; ``reason`` becomes a review reason."""

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


@dataclass(frozen=True)
class _Component:
    """One dark candidate of the reduced page image, with coarse geometry only."""

    center: Point  # coarse page-point center (reduced-resolution centroid)
    width: int  # bounding box sides, in reduced pixels
    height: int
    dark: int  # connected dark pixels of this component
    inner: float  # dark fraction of the central 50 percent of the bounding box


def _flood(data: bytes, seen: bytearray, width: int, height: int, start: int) -> tuple[int, ...]:
    """The 8-connected dark component containing pixel ``start``.

    Marks every visited pixel in ``seen`` and returns its pixel count, coordinate sums, and
    bounding box (min_x, min_y, max_x, max_y); each visited pixel is one unit of work.
    """
    stack = [start]
    seen[start] = 1
    count = sum_x = sum_y = 0
    x, y = start % width, start // width
    min_x = max_x = x
    min_y = max_y = y
    while stack:
        index = stack.pop()
        x, y = index % width, index // width
        count += 1
        sum_x += x
        sum_y += y
        if x < min_x:
            min_x = x
        elif x > max_x:
            max_x = x
        if y < min_y:
            min_y = y
        elif y > max_y:
            max_y = y
        for nx in (x - 1, x, x + 1):
            for ny in (y - 1, y, y + 1):
                if 0 <= nx < width and 0 <= ny < height:
                    neighbor = ny * width + nx
                    if not seen[neighbor] and data[neighbor] == 0:
                        seen[neighbor] = 1
                        stack.append(neighbor)
    return count, sum_x, sum_y, min_x, min_y, max_x, max_y


def _inner_ratio(data: bytes, width: int, x0: int, y0: int, w: int, h: int) -> float:
    """The dark fraction of the central 50 percent of a component's bounding box."""
    ix, iw = x0 + w // 4, max(1, w // 2)
    iy, ih = y0 + h // 4, max(1, h // 2)
    dark = sum(data[y * width + ix : y * width + ix + iw].count(0) for y in range(iy, iy + ih))
    return dark / (iw * ih)


class MarkSearch:
    """The dark mark candidates of one rendered page, shared by every anchor and turn."""

    def __init__(self, image: Image.Image, geometry: RasterGeometry, sizes: tuple[float, ...]):
        assert sizes, "A mark search needs at least one mark size."
        self._image = image
        self._geometry = geometry
        smallest_px = min(sizes) * geometry.dpi / 72.0
        self._factor = max(
            1,
            min(
                round(geometry.dpi / REDUCED_DPI),
                max(1, int(smallest_px / MIN_REDUCED_MARK_PX)),
            ),
        )
        reduced = image.reduce(self._factor) if self._factor > 1 else image
        binary = reduced.point(lambda value: 0 if value < DARK_THRESHOLD else 255)
        self._data = binary.tobytes()
        self._width, self._height = binary.size
        self._pts_per_px = 72.0 * self._factor / geometry.dpi
        # Flood-fill pixel visits: the Python-loop work of searching this page.
        self.examined_pixels = 0
        self._components = self._scan(sizes)

    def find(
        self, expected: Point, radius: float, size: float, used: set[int]
    ) -> tuple[Point, int] | None:
        """The nearest unused solid square of ``size`` pt within ``radius`` pt, or None.

        Returns its exact page-point center and its candidate index, so a caller can keep
        the assignment of components to anchors one-to-one within one attempt.
        """
        target = size / self._pts_per_px  # expected side length in reduced pixels
        matches: list[tuple[float, int]] = []
        for index, component in enumerate(self._components):
            if index in used:
                continue
            if not (
                COARSE_MIN_FACTOR * target <= component.width <= COARSE_MAX_FACTOR * target
                and COARSE_MIN_FACTOR * target <= component.height <= COARSE_MAX_FACTOR * target
            ):
                continue
            area = component.width * component.height
            if (
                component.dark < COARSE_MIN_FILL_RATIO * area
                or component.inner < COARSE_MIN_INNER_FILL_RATIO
            ):
                continue
            distance = math.dist(component.center, expected)
            if distance <= radius + COARSE_MARGIN_PT:
                matches.append((distance, index))
        for _, index in sorted(matches)[:MAX_REFINEMENTS_PER_FIND]:
            center = self._refine(index, size)
            if center is not None and math.dist(center, expected) <= radius:
                return center, index
        return None

    def _count_work(self, visits: int) -> None:
        self.examined_pixels += visits
        if self.examined_pixels > MAX_WORK_PIXELS:
            raise MarkWorkError(
                f"more than {MAX_WORK_PIXELS} dark pixels visited; the mark search work"
                " bound was hit"
            )

    def _scan(self, sizes: tuple[float, ...]) -> tuple[_Component, ...]:
        """Label dark components once on the reduced binary image, under the work bounds."""
        data, width, height = self._data, self._width, self._height
        seen = bytearray(len(data))
        keep_max = math.ceil(COARSE_MAX_FACTOR * max(sizes) / self._pts_per_px)
        dark_budget = max(1, int(MAX_DARK_FRACTION * width * height))
        components: list[_Component] = []
        dark = 0
        pos = 0
        while True:
            pos = data.find(0, pos)
            if pos < 0:
                return tuple(components)
            if seen[pos]:
                pos += 1
                continue
            count, sum_x, sum_y, min_x, min_y, max_x, max_y = _flood(data, seen, width, height, pos)
            dark += count
            self._count_work(count)
            if dark > dark_budget:
                raise MarkWorkError(
                    f"dark area exceeds {MAX_DARK_FRACTION:.0%} of the page; the mark"
                    " search work bound was hit"
                )
            w, h = max_x - min_x + 1, max_y - min_y + 1
            if w < MIN_CANDIDATE_PX or h < MIN_CANDIDATE_PX or w > keep_max or h > keep_max:
                continue
            if len(components) >= MAX_COMPONENTS:
                raise MarkWorkError(
                    f"more than {MAX_COMPONENTS} dark components; the mark search work"
                    " bound was hit"
                )
            components.append(
                _Component(
                    center=self._to_point(sum_x / count, sum_y / count),
                    width=w,
                    height=h,
                    dark=count,
                    inner=_inner_ratio(data, width, min_x, min_y, w, h),
                )
            )

    def _to_point(self, rx: float, ry: float) -> Point:
        """A reduced-pixel position to page points, through its full-resolution block."""
        return pixel_to_point(
            self._geometry,
            (rx + 0.5) * self._factor - 0.5,
            (ry + 0.5) * self._factor - 0.5,
        )

    def _refine(self, index: int, size: float) -> Point | None:
        """The exact center of candidate ``index``, or None if it is not a solid square.

        The component is re-measured at full resolution inside a window of twice the mark
        size; every blob check runs there, so the decision never relies on the coarse
        reduced image. A component touching the window border counts as complete only when
        that border is the image edge.
        """
        center_px = point_to_pixel(self._geometry, *self._components[index].center)
        half = size * self._geometry.dpi / 72.0
        x0 = max(0, int(math.floor(center_px[0] - half)))
        y0 = max(0, int(math.floor(center_px[1] - half)))
        x1 = min(self._image.width, int(math.ceil(center_px[0] + half)))
        y1 = min(self._image.height, int(math.ceil(center_px[1] + half)))
        if x1 <= x0 or y1 <= y0:
            return None
        binary = self._image.crop((x0, y0, x1, y1)).point(
            lambda value: 0 if value < DARK_THRESHOLD else 255
        )
        data = binary.tobytes()
        width, height = binary.size
        seen = bytearray(len(data))
        cx, cy = center_px[0] - x0, center_px[1] - y0
        best: tuple[float, tuple[int, ...]] | None = None
        pos = 0
        while True:
            pos = data.find(0, pos)
            if pos < 0:
                break
            if seen[pos]:
                pos += 1
                continue
            filled = _flood(data, seen, width, height, pos)
            self._count_work(filled[0])
            count, sum_x, sum_y, min_x, min_y, max_x, max_y = filled
            inside = min_x <= cx <= max_x and min_y <= cy <= max_y
            distance = 0.0 if inside else math.dist((sum_x / count, sum_y / count), (cx, cy))
            if best is None or distance < best[0]:
                best = (distance, filled)
        if best is None:
            return None
        count, sum_x, sum_y, min_x, min_y, max_x, max_y = best[1]
        w, h = max_x - min_x + 1, max_y - min_y + 1
        clipped = (
            (min_x == 0 and x0 > 0)
            or (min_y == 0 and y0 > 0)
            or (max_x == width - 1 and x1 < self._image.width)
            or (max_y == height - 1 and y1 < self._image.height)
        )
        target = size * self._geometry.dpi / 72.0
        solid = (
            not clipped
            and MIN_SIZE_FACTOR * target <= w <= MAX_SIZE_FACTOR * target
            and MIN_SIZE_FACTOR * target <= h <= MAX_SIZE_FACTOR * target
            and count >= MIN_FILL_RATIO * w * h
            and min(w, h) >= MIN_ASPECT_RATIO * max(w, h)
            and _inner_ratio(data, width, min_x, min_y, w, h) >= MIN_INNER_FILL_RATIO
        )
        if not solid:
            return None
        return pixel_to_point(self._geometry, x0 + sum_x / count, y0 + sum_y / count)
