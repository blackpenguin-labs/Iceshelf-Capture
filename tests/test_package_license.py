"""The package declares its public license and ships the notice files (ADR 0006)."""

import re
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PROJECT = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]


def test_metadata_declares_apache_2_and_ships_license_and_notice():
    assert PROJECT["license"] == "Apache-2.0"
    assert PROJECT["license-files"] == ["LICENSE", "NOTICE"]
    assert not [c for c in PROJECT.get("classifiers", []) if c.startswith("Private ::")]
    assert not [c for c in PROJECT.get("classifiers", []) if c.startswith("License ::")]


def test_license_is_the_apache_2_text_with_the_holder_filled_in():
    text = (ROOT / "LICENSE").read_text(encoding="utf-8")
    assert text.lstrip().startswith(
        "Apache License\n                           Version 2.0, January 2004"
    )
    assert "END OF TERMS AND CONDITIONS" in text
    assert "[yyyy] [name of copyright owner]" not in text
    assert re.search(r"^   Copyright \d{4} plagor44-ux$", text, re.MULTILINE)


def test_notice_names_the_same_copyright_holder_as_license():
    notice = (ROOT / "NOTICE").read_text(encoding="utf-8")
    assert re.search(r"^Copyright \d{4} plagor44-ux$", notice, re.MULTILINE)


def test_every_repository_path_named_in_notice_exists():
    notice = (ROOT / "NOTICE").read_text(encoding="utf-8")
    paths = re.findall(r"\b((?:deploy|src|corpus|scripts)/[\w./-]+[\w])", notice)
    assert paths, "NOTICE names the third-party material in the tree"
    assert [p for p in paths if not (ROOT / p).exists()] == []
