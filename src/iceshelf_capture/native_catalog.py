"""Worker-only observations about the catalog settings lost during composition."""

import pikepdf

from iceshelf_capture.models_features import CatalogEntries
from iceshelf_capture.native_page_values import entry_count
from iceshelf_capture.publication import canonical_json, sha256


def _dictionary(value):
    return value if isinstance(value, pikepdf.Dictionary | pikepdf.Stream) else {}


# These catalog entries are structural, rebuilt, rejected, or covered by an existing removal.
_ACCOUNTED = {
    "/Type",
    "/Pages",
    "/AcroForm",
    "/OCProperties",
    "/Perms",
    "/Collection",
    "/AF",
    "/StructTreeRoot",
    "/OpenAction",
    "/Dests",
    "/PageLabels",
    "/Metadata",
}
_CATALOG_KINDS = {
    "/Lang": "language",
    "/PageLayout": "page_layout",
    "/PageMode": "page_mode",
    "/ViewerPreferences": "viewer_preferences",
}


def catalog_entries(root) -> CatalogEntries:
    kinds = [kind for key, kind in _CATALOG_KINDS.items() if key in root]
    # Work from the dictionary length and fixed keys; do not copy arbitrary names or values.
    unknown = len(root) - sum(key in root for key in _ACCOUNTED) - len(kinds)
    if "/Base" in _dictionary(root.get("/URI")):
        kinds.append("uri_base")
        unknown -= 1
    if "/Names" in root:
        names = _dictionary(root.get("/Names"))
        if names:
            unknown += (
                entry_count(names)
                - sum(k in names for k in ("/EmbeddedFiles", "/JavaScript", "/Dests"))
                - 1
            )
    if "/AA" in root:
        actions = _dictionary(root.get("/AA"))
        if actions and all(
            _dictionary(action).get("/S") == pikepdf.Name.JavaScript
            for _, action in actions.items()
        ):
            unknown -= 1
    if _dictionary(root.get("/MarkInfo")).get("/Marked") is True:
        unknown -= 1
    if isinstance(intents := root.get("/OutputIntents"), pikepdf.Array) and len(intents):
        unknown -= 1
    if "/First" in _dictionary(root.get("/Outlines")):
        unknown -= 1
    return CatalogEntries(kinds=tuple(sorted(kinds)), unknown_entries=unknown)


class _UnverifiedSetting(Exception):
    """The observation exceeds the bounds for a catalog preference."""


def _setting_value(value, budget, depth):
    budget[0] -= 1
    if budget[0] < 0 or depth > 32 or isinstance(value, pikepdf.Stream):
        raise _UnverifiedSetting
    if isinstance(value, pikepdf.Dictionary | pikepdf.Array) and len(value) > budget[0]:
        raise _UnverifiedSetting
    if isinstance(value, pikepdf.Dictionary):
        return (
            "dict",
            [(key, _setting_value(value[key], budget, depth + 1)) for key in sorted(value.keys())],
        )
    if isinstance(value, pikepdf.Array):
        return ("array", [_setting_value(item, budget, depth + 1) for item in value])
    if isinstance(value, pikepdf.String):
        return ("string", sha256(bytes(value)))
    return str(value)


def settings_digest(root) -> str | None:
    """Compare values across a rotation without exposing viewer settings or following streams."""
    settings = {key: root[key] for key in _CATALOG_KINDS if key in root}
    uri = _dictionary(root.get("/URI"))
    if "/Base" in uri:
        settings["/URI"] = uri["/Base"]
    if not settings:
        return None
    budget = [4096]
    try:
        values = [
            (key, _setting_value(value, budget, 0)) for key, value in sorted(settings.items())
        ]
        return sha256(canonical_json(values))
    except (_UnverifiedSetting, pikepdf.PdfError, UnicodeError):
        return None
