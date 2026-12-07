"""Similarity registration for zone templates (#9): fitting, residuals, acceptance.

Registration maps template points (``page-points/1``, see ``geometry``) to page points with
a similarity transform: rotation, uniform scale, and translation, fitted by least squares
over matched anchor pairs. The acceptance rules turn the raw fit into an explicit
``matched``/``rejected`` decision: every anchor found, at least three of them, the maximum
anchor residual inside the profile limit, the scale inside a tight band, and a rotation
close to a cardinal page turn. Fewer than three anchors cannot detect a wrong match through
residuals, so such fits are rejected. Pure Python, no native imports: safe in the parent
process and in tests.
"""

import math
from collections.abc import Iterable
from dataclasses import dataclass

Point = tuple[float, float]
Box = tuple[float, float, float, float]  # template space: x0, y0 (top), x1, y1 (bottom)
Polygon = tuple[Point, ...]

# Cardinal page turns tried when locating anchors: scans can be upside down or sideways.
CARDINAL_TURNS = (0.0, 90.0, 180.0, 270.0)
MIN_ANCHORS = 3
# Two accepted turns whose fits differ more than this describe different registrations.
MAX_AMBIGUITY_ROTATION_DEG = 1.0
SCALE_BAND = (0.97, 1.03)
MAX_TURN_DEVIATION_DEG = 10.0
# The test pack draws 6 mm solid squares; profiles may set their own mark_size.
DEFAULT_MARK_SIZE_PT = 6.0 * 72.0 / 25.4


def turn_point(point: Point, center: Point, degrees: float) -> Point:
    """Rotate ``point`` about ``center``; positive degrees turn it counterclockwise on paper.

    This is the convention of the scan simulation (``corpus.scansim.Distortion.map``): in the
    y-down page-point axes a counterclockwise turn on paper is this rotation.
    """
    angle = math.radians(degrees)
    dx, dy = point[0] - center[0], point[1] - center[1]
    return (
        center[0] + dx * math.cos(angle) + dy * math.sin(angle),
        center[1] - dx * math.sin(angle) + dy * math.cos(angle),
    )


@dataclass(frozen=True)
class Similarity:
    """Template point to page point: ``p -> (tx, ty) + scale * R(angle) * p``.

    ``angle_degrees`` lives in the page-point plane: a positive angle turns the template
    clockwise on paper (toward +y, the downward axis).
    """

    scale: float
    angle_degrees: float
    tx: float
    ty: float

    def map_point(self, point: Point) -> Point:
        angle = math.radians(self.angle_degrees)
        cos_a, sin_a = math.cos(angle), math.sin(angle)
        x, y = point
        return (
            self.tx + self.scale * (cos_a * x - sin_a * y),
            self.ty + self.scale * (sin_a * x + cos_a * y),
        )

    def map_box(self, box: Box) -> Polygon:
        """The four box corners in clockwise order, starting at the top-left corner."""
        x0, y0, x1, y1 = box
        return (
            self.map_point((x0, y0)),
            self.map_point((x1, y0)),
            self.map_point((x1, y1)),
            self.map_point((x0, y1)),
        )

    def inverse(self) -> "Similarity":
        angle = math.radians(self.angle_degrees)
        cos_a, sin_a = math.cos(angle), math.sin(angle)
        return Similarity(
            scale=1.0 / self.scale,
            angle_degrees=-self.angle_degrees,
            tx=-(cos_a * self.tx + sin_a * self.ty) / self.scale,
            ty=(sin_a * self.tx - cos_a * self.ty) / self.scale,
        )

    def residual(self, source: Point, found: Point) -> float:
        return math.dist(self.map_point(source), found)

    def residuals(self, pairs: Iterable[tuple[Point, Point]]) -> tuple[float, ...]:
        return tuple(self.residual(source, found) for source, found in pairs)


def fit_similarity(pairs: Iterable[tuple[Point, Point]]) -> Similarity:
    """Least-squares similarity transform mapping each source point to its found point.

    Raises ``ValueError`` for inputs that cannot determine a similarity: fewer than two
    pairs, or source or found points that all collapse into one position.
    """
    pairs = tuple(pairs)
    if len(pairs) < 2:
        raise ValueError("A similarity needs at least two anchor pairs.")
    count = len(pairs)
    src_c = (
        sum(source[0] for source, _ in pairs) / count,
        sum(source[1] for source, _ in pairs) / count,
    )
    dst_c = (
        sum(found[0] for _, found in pairs) / count,
        sum(found[1] for _, found in pairs) / count,
    )
    dot = cross = norm = 0.0
    for (sx, sy), (fx, fy) in pairs:
        ux, uy = sx - src_c[0], sy - src_c[1]
        vx, vy = fx - dst_c[0], fy - dst_c[1]
        dot += ux * vx + uy * vy
        cross += ux * vy - uy * vx
        norm += ux * ux + uy * uy
    if norm == 0.0:
        raise ValueError("The template anchors collapse into one point.")
    if dot == 0.0 and cross == 0.0:
        raise ValueError("The found anchors collapse into one point.")
    scale = math.hypot(dot, cross) / norm
    angle = math.degrees(math.atan2(cross, dot))
    angle_rad = math.radians(angle)
    cos_a, sin_a = math.cos(angle_rad), math.sin(angle_rad)
    return Similarity(
        scale=scale,
        angle_degrees=angle,
        tx=dst_c[0] - scale * (cos_a * src_c[0] - sin_a * src_c[1]),
        ty=dst_c[1] - scale * (sin_a * src_c[0] + cos_a * src_c[1]),
    )


@dataclass(frozen=True)
class Acceptance:
    """The matched/rejected decision of one registration attempt, with its evidence."""

    accepted: bool
    turn: int  # the cardinal page turn (0/90/180/270) the fitted rotation is closest to
    skew_degrees: float  # fitted rotation without the cardinal turn, in [-45, 45]
    scale: float
    angle_degrees: float
    max_residual: float
    reasons: tuple[str, ...]


def wrap_degrees(angle: float) -> float:
    """Wrap an angle in degrees to the half-open interval [-180, 180)."""
    return (angle + 180.0) % 360.0 - 180.0


def evaluate_acceptance(
    similarity: Similarity,
    *,
    anchors_total: int,
    anchors_found: int,
    max_residual: float,
    residual_limit: float,
) -> Acceptance:
    """Accept only a complete, tight, near-cardinal registration; otherwise state reasons.

    With fewer than ``MIN_ANCHORS`` found anchors the residuals cannot detect a wrong match,
    so the fit is rejected regardless of the template's anchor count.
    """
    turn_raw = round(similarity.angle_degrees / 90.0) * 90.0
    turn = int(turn_raw % 360.0)
    skew = similarity.angle_degrees - turn_raw
    reasons: list[str] = []
    if anchors_found < anchors_total:
        reasons.append(f"{anchors_total - anchors_found} of {anchors_total} anchors missing")
    if anchors_found < MIN_ANCHORS:
        reasons.append(f"fewer than {MIN_ANCHORS} anchors cannot verify a registration")
    if max_residual > residual_limit:
        reasons.append(
            f"maximum anchor residual {max_residual:.2f} pt exceeds {residual_limit:g} pt"
        )
    if not SCALE_BAND[0] <= similarity.scale <= SCALE_BAND[1]:
        reasons.append(f"scale {similarity.scale:.3f} outside {SCALE_BAND[0]:g}..{SCALE_BAND[1]:g}")
    if abs(skew) > MAX_TURN_DEVIATION_DEG:
        reasons.append(
            f"rotation {similarity.angle_degrees:.1f} degrees deviates {skew:+.1f} degrees"
            f" from the {turn} degree turn"
        )
    return Acceptance(
        accepted=not reasons,
        turn=turn,
        skew_degrees=skew,
        scale=similarity.scale,
        angle_degrees=similarity.angle_degrees,
        max_residual=max_residual,
        reasons=tuple(reasons),
    )


def registrations_differ(
    first: Similarity,
    second: Similarity,
    *,
    template_center: Point,
    residual_limit: float,
) -> bool:
    """Whether two accepted fits describe materially different registrations of one page.

    Fits that differ only by noise — rotation within ``MAX_AMBIGUITY_ROTATION_DEG`` and a
    mapped template center within ``residual_limit`` — are equivalent duplicates and count
    as one registration; anything else would read the zones at two different places.
    """
    if abs(wrap_degrees(first.angle_degrees - second.angle_degrees)) > MAX_AMBIGUITY_ROTATION_DEG:
        return True
    return (
        math.dist(first.map_point(template_center), second.map_point(template_center))
        > residual_limit
    )


def register(
    pairs: Iterable[tuple[Point, Point]],
    *,
    anchors_total: int,
    residual_limit: float,
) -> Acceptance:
    """Fit and evaluate one registration attempt over the given anchor pairs."""
    pairs = tuple(pairs)
    similarity = fit_similarity(pairs)
    max_residual = max(similarity.residuals(pairs))
    return evaluate_acceptance(
        similarity,
        anchors_total=anchors_total,
        anchors_found=len(pairs),
        max_residual=max_residual,
        residual_limit=residual_limit,
    )
