"""Child-only zone reading with anchor registration (#9). Never import in the parent.

Each anchor is located near its expected position, trying the cardinal page turns
0/90/180/270 about the template center (scans can be upside down or sideways). Mark anchors
are solid dark squares found through the bounded page-wide ``native_marks.MarkSearch``;
within one attempt every component is assigned to at most one anchor. Text anchors are
exact strings in the page's text layer, located through the character boxes of EVERY
occurrence; several occurrences inside the radius make the anchor ambiguous. The matched
pairs of every turn are fitted by ``registration.fit_similarity`` (a degenerate fit is a
rejected attempt, never an exception) and must pass ``registration.evaluate_acceptance``.
More than one accepted turn with materially different fits is an ``ambiguous registration``
with no zone observations; only one unambiguous acceptance reads the zone values inside the
mapped regions. A rejected registration never yields zone values.
"""

import math
from dataclasses import dataclass

import pypdfium2 as pdfium
from PIL import Image

from iceshelf_capture.geometry import RasterGeometry
from iceshelf_capture.models_observation import Engine, Observation
from iceshelf_capture.models_recognition import ZoneTemplate
from iceshelf_capture.native_marks import MarkSearch, MarkWorkError
from iceshelf_capture.native_raster import pdfium_engine
from iceshelf_capture.recognition_context import PageContext
from iceshelf_capture.registration import (
    CARDINAL_TURNS,
    DEFAULT_MARK_SIZE_PT,
    Acceptance,
    Point,
    Similarity,
    evaluate_acceptance,
    fit_similarity,
    registrations_differ,
    turn_point,
)

OCR_REASON = "zone value requires OCR (#11)"
Pair = tuple[Point, Point]
Missing = tuple[str, str]  # an anchor's name and why it is missing


@dataclass(frozen=True)
class _Attempt:
    """One cardinal turn: the anchors it found and, if complete, its registration fit."""

    turn: float
    pairs: tuple[Pair, ...]  # found anchors, in template order
    missing: tuple[Missing, ...]
    similarity: Similarity | None = None  # fit of the found pairs, when there are at least two
    acceptance: Acceptance | None = None  # the acceptance decision, when every anchor was found
    reasons: tuple[str, ...] = ()  # attempt-level review reasons, e.g. a degenerate fit


def _find_text_anchor(
    text_page: pdfium.PdfTextPage,
    geometry: RasterGeometry,
    text: str,
    expected: Point,
    radius: float,
) -> tuple[Point | None, str]:
    """The page-point center of the one ``text`` occurrence inside the radius.

    Every occurrence of the anchor text is considered, not just the first. Exactly one
    occurrence inside the radius is a match; none is ``"not found"``; several make the
    anchor ambiguous, which counts as missing.
    """
    full = text_page.get_text_range()
    mx0, _, _, my1 = geometry.media_box
    inside: list[Point] = []
    start = 0
    while True:
        start = full.find(text, start)
        if start < 0:
            break
        centers_x = []
        centers_y = []
        for index in range(start, start + len(text)):
            left, bottom, right, top = text_page.get_charbox(index)
            centers_x.append((left + right) / 2)
            centers_y.append((bottom + top) / 2)
        center = (
            sum(centers_x) / len(centers_x) - mx0,
            my1 - sum(centers_y) / len(centers_y),
        )
        if math.dist(center, expected) <= radius:
            inside.append(center)
        start += 1
    if len(inside) == 1:
        return inside[0], ""
    if not inside:
        return None, "not found"
    return None, f"ambiguous: {len(inside)} occurrences within the search radius"


def _read_zone_value(
    text_page: pdfium.PdfTextPage,
    geometry: RasterGeometry,
    inverse: Similarity,
    box: tuple[float, float, float, float],
) -> tuple[str | None, tuple[str, ...]]:
    """The text inside the template ``box``, mapped back through the fitted registration.

    Character boxes are converted to page points, mapped to template space, and kept when
    their center lies inside the template box. A page without a text layer (a raster scan)
    yields ``None`` with the OCR review reason.
    """
    if text_page.count_chars() == 0:
        return None, (OCR_REASON,)
    mx0, _, _, my1 = geometry.media_box
    characters = []
    for index in range(text_page.count_chars()):
        char = text_page.get_text_range(index, 1)
        if char in ("\r", "\n"):
            continue
        left, bottom, right, top = text_page.get_charbox(index)
        page_x = (left + right) / 2 - mx0
        page_y = my1 - (bottom + top) / 2
        template_x, template_y = inverse.map_point((page_x, page_y))
        if box[0] <= template_x <= box[2] and box[1] <= template_y <= box[3]:
            characters.append(char)
    return "".join(characters), ()


def _match_anchors(
    document: pdfium.PdfDocument,
    search: MarkSearch | None,
    geometry: RasterGeometry,
    template: ZoneTemplate,
    context: PageContext,
    turn: float,
) -> _Attempt:
    """Locate every anchor for one turn; acceptance later requires all of them.

    Components are assigned to anchors one-to-one: a mark already used by an earlier anchor
    of this attempt cannot back a second one, so overlapping search windows cannot produce
    a degenerate fit from a shared component.
    """
    text_page = None
    page = None
    try:
        center = (template.page_size[0] / 2, template.page_size[1] / 2)
        pairs: list[Pair] = []
        missing: list[Missing] = []
        used: set[int] = set()
        for anchor in template.anchors:
            expected = turn_point(anchor.position, center, turn)
            if anchor.kind == "mark":
                assert anchor.text is None and search is not None
                found = search.find(
                    expected,
                    anchor.search_radius,
                    anchor.mark_size or DEFAULT_MARK_SIZE_PT,
                    used,
                )
                if found is None:
                    missing.append((anchor.name, "not found"))
                else:
                    point, component = found
                    used.add(component)
                    pairs.append((anchor.position, point))
            else:
                if text_page is None:
                    page = document[context.page_number - 1]
                    text_page = page.get_textpage()
                assert anchor.text is not None
                point, why = _find_text_anchor(
                    text_page, geometry, anchor.text, expected, anchor.search_radius
                )
                if point is None:
                    missing.append((anchor.name, why))
                else:
                    pairs.append((anchor.position, point))
        similarity = None
        reasons: tuple[str, ...] = ()
        if len(pairs) >= 2:
            try:
                similarity = fit_similarity(pairs)
            except ValueError as error:
                similarity = None
                reasons = (f"degenerate anchor geometry: {error}",)
        return _Attempt(turn, tuple(pairs), tuple(missing), similarity, None, reasons)
    finally:
        if text_page is not None:
            text_page.close()
        if page is not None:
            page.close()


def _registration_observation(
    context: PageContext,
    geometry: RasterGeometry,
    value: str,
    *,
    found: tuple[Point, ...],
    similarity: Similarity | None,
    acceptance: Acceptance | None,
    anchors_total: int,
    reasons: tuple[str, ...],
    work_pixels: int | None = None,
    turns_accepted: tuple[int, ...] | None = None,
) -> Observation:
    """The per-page registration result with its evidence, whether matched or rejected."""
    parameters = {"anchors_found": str(len(found)), "anchors_total": str(anchors_total)}
    if work_pixels is not None:
        parameters["mark_search_pixels"] = str(work_pixels)
    if turns_accepted is not None:
        parameters["turns_accepted"] = ",".join(str(turn) for turn in turns_accepted)
    skew = None
    if acceptance is not None:
        parameters["turn"] = str(acceptance.turn)
        parameters["scale"] = f"{acceptance.scale:.3f}"
        parameters["max_residual"] = f"{acceptance.max_residual:.2f}"
        skew = acceptance.skew_degrees
    elif similarity is not None:
        angle = similarity.angle_degrees
        parameters["turn"] = str(int((round(angle / 90.0) * 90.0) % 360.0))
        parameters["scale"] = f"{similarity.scale:.3f}"
        skew = angle - round(angle / 90.0) * 90.0
    return Observation(
        kind="registration",
        source_page_id=context.page_id,
        source_sha256=context.source_sha256,
        engine=Engine(name="anchor-registration", version="1", parameters=parameters),
        profile=context.profile_ref,
        raster=geometry,
        location=found or None,
        value=value,
        skew_degrees=skew,
        review=reasons,
    )


def read_zones(
    document: pdfium.PdfDocument,
    image: Image.Image,
    geometry: RasterGeometry,
    context: PageContext,
    engine=None,
    *,
    upright=None,
    orientation=0,
) -> list[Observation]:
    """One ``registration`` observation, then ``zone_text`` observations only if it matched.

    All four cardinal turns are evaluated. Exactly one accepted turn (or several with
    equivalent fits) reads the zones; several accepted turns with materially different
    fits are an ``ambiguous registration`` and read nothing.
    """
    template = context.profile.zones
    assert template is not None
    total = len(template.anchors)
    template_center = (template.page_size[0] / 2, template.page_size[1] / 2)
    sizes = tuple(
        anchor.mark_size or DEFAULT_MARK_SIZE_PT
        for anchor in template.anchors
        if anchor.kind == "mark"
    )
    search: MarkSearch | None = None
    try:
        if sizes:
            search = MarkSearch(image, geometry, sizes)
        attempts: list[_Attempt] = []
        accepted: list[_Attempt] = []
        for turn in CARDINAL_TURNS:
            attempt = _match_anchors(document, search, geometry, template, context, turn)
            if attempt.missing or attempt.reasons:
                attempts.append(attempt)  # acceptance requires every anchor and a fit
                continue
            assert attempt.similarity is not None
            acceptance = evaluate_acceptance(
                attempt.similarity,
                anchors_total=total,
                anchors_found=len(attempt.pairs),
                max_residual=max(attempt.similarity.residuals(attempt.pairs)),
                residual_limit=template.max_residual,
            )
            attempt = _Attempt(attempt.turn, attempt.pairs, (), attempt.similarity, acceptance)
            (accepted if acceptance.accepted else attempts).append(attempt)
    except MarkWorkError as error:
        return [
            _registration_observation(
                context,
                geometry,
                "rejected",
                found=(),
                similarity=None,
                acceptance=None,
                anchors_total=total,
                reasons=(error.reason,),
                work_pixels=search.examined_pixels if search is not None else None,
            )
        ]
    work_pixels = search.examined_pixels if search is not None else None
    if accepted:
        first = accepted[0]
        ambiguous = [
            other
            for other in accepted[1:]
            if registrations_differ(
                first.similarity,
                other.similarity,
                template_center=template_center,
                residual_limit=template.max_residual,
            )
        ]
        if ambiguous:
            return [
                _registration_observation(
                    context,
                    geometry,
                    "rejected",
                    found=tuple(point for _, point in first.pairs),
                    similarity=first.similarity,
                    acceptance=None,
                    anchors_total=total,
                    reasons=("ambiguous registration",),
                    work_pixels=work_pixels,
                    turns_accepted=tuple(int(attempt.turn) for attempt in accepted),
                )
            ]
        registration = _registration_observation(
            context,
            geometry,
            "matched",
            found=tuple(point for _, point in first.pairs),
            similarity=first.similarity,
            acceptance=first.acceptance,
            anchors_total=total,
            reasons=(),
            work_pixels=work_pixels,
        )
        return [
            registration,
            *_zone_observations(
                document,
                upright if upright is not None else image,
                geometry,
                context,
                template,
                first.similarity,
                engine,
                orientation=orientation,
            ),
        ]
    found, similarity, reasons = _most_informative(attempts)
    return [
        _registration_observation(
            context,
            geometry,
            "rejected",
            found=found,
            similarity=similarity,
            acceptance=None,
            anchors_total=total,
            reasons=reasons,
            work_pixels=work_pixels,
        )
    ]


def _most_informative(
    attempts: list[_Attempt],
) -> tuple[tuple[Point, ...], Similarity | None, tuple[str, ...]]:
    """The found centers, the fit, and the review reasons of the most informative attempt.

    A complete attempt (every anchor found, acceptance failed) says most; otherwise the
    attempt that found the most anchors names the anchors that are missing on this page.
    """
    if not attempts:
        return (), None, ("no template anchors found on the page",)
    best = max(
        enumerate(attempts),
        key=lambda item: (item[1].acceptance is not None, len(item[1].pairs), -item[0]),
    )[1]
    found = tuple(point for _, point in best.pairs)
    if best.acceptance is not None:
        reasons = best.acceptance.reasons
    else:
        reasons = best.reasons + tuple(f"anchor {name} {why}" for name, why in best.missing)
    return found, best.similarity, reasons


def _zone_observations(
    document: pdfium.PdfDocument,
    image: Image.Image,
    geometry: RasterGeometry,
    context: PageContext,
    template: ZoneTemplate,
    similarity: Similarity,
    engine=None,
    *,
    orientation=0,
) -> list[Observation]:
    """One ``zone_text`` observation per zone, with the mapped polygon and the value."""
    page = document[context.page_number - 1]
    text_page = page.get_textpage()
    try:
        inverse = similarity.inverse()
        observations = []
        for zone in template.zones:
            if zone.source == "ocr":
                from iceshelf_capture.native_ocr import read_zone

                observations.append(
                    read_zone(
                        image,
                        geometry,
                        context,
                        similarity.map_box(zone.box),
                        zone.name,
                        engine,
                        orientation=orientation,
                    )
                )
                continue
            value, review = _read_zone_value(text_page, geometry, inverse, zone.box)
            observations.append(
                Observation(
                    kind="zone_text",
                    source_page_id=context.page_id,
                    source_sha256=context.source_sha256,
                    engine=pdfium_engine("zone-text", {"zone": zone.name}),
                    profile=context.profile_ref,
                    raster=geometry,
                    location=similarity.map_box(zone.box),
                    value=value,
                    review=review,
                )
            )
        return observations
    finally:
        text_page.close()
        page.close()
