"""Placement matching for repeated line texts on one page."""

from types import SimpleNamespace

import pytest

from iceshelf_capture.errors import IsolationError
from iceshelf_capture.native_textlayer_state import placement_error

MEDIA_BOX = (0.0, 0.0, 200.0, 200.0)


class _Search:
    def __init__(self, text, needle):
        self.text, self.needle, self.index = text, needle, 0

    def get_next(self):
        found = self.text.find(self.needle, self.index)
        if found < 0:
            return None
        self.index = found + 1
        return found, len(self.needle)

    def close(self):
        pass


class _TextPage:
    """PDFium-like text page: characters in content order with user-space boxes."""

    def __init__(self, characters):
        self.characters = characters

    def search(self, needle, match_case=False):
        return _Search("".join(c for c, _ in self.characters), needle)

    def get_text_range(self, index, count):
        return "".join(c for c, _ in self.characters[index : index + count])

    def get_charbox(self, index):
        return self.characters[index][1]


def _line(text, top):
    # page-points/1: top-left origin; polygon TL, TR, BR, BL.
    polygon = ((10.0, top), (50.0, top), (50.0, top + 10.0), (10.0, top + 10.0))
    return SimpleNamespace(text=text, polygon=polygon)


def _characters(text, top):
    bottom = 200.0 - top - 10.0
    return [
        (character, (10.0 + 20.0 * i, bottom, 30.0 + 20.0 * i, bottom + 10.0))
        for i, character in enumerate(text)
    ]


def test_repeated_line_text_uses_its_own_occurrence():
    planned = SimpleNamespace(media_box=MEDIA_BOX, lines=(_line("AB", 20.0), _line("AB", 120.0)))
    page = _TextPage(_characters("AB", 20.0) + _characters("AB", 120.0))
    assert placement_error(page, planned) == 0.0


def test_lines_match_when_pdfium_orders_characters_differently():
    # PDFium can report lines in another order than the content stream (rotated pages).
    planned = SimpleNamespace(
        media_box=MEDIA_BOX, lines=(_line("AB", 20.0), _line("CD", 70.0), _line("AB", 120.0))
    )
    page = _TextPage(_characters("AB", 120.0) + _characters("CD", 70.0) + _characters("AB", 20.0))
    assert placement_error(page, planned) == 0.0


def test_a_shifted_repeated_line_still_fails():
    planned = SimpleNamespace(media_box=MEDIA_BOX, lines=(_line("AB", 20.0), _line("AB", 120.0)))
    page = _TextPage(_characters("AB", 20.0) + _characters("AB", 160.0))
    with pytest.raises(IsolationError, match="OUTPUT_INVALID"):
        placement_error(page, planned)
