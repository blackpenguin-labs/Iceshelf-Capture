"""Validation diagnostics that never carry submitted values, keys, or discriminator tags.

A Pydantic location part can be input-derived: an extra key, a dictionary key, or a
submitted tag. Each part is therefore resolved against the declared model structure and
shown only when it names a declared field, alias, or schema tag at that level; everything
else, whatever its spelling, becomes a fixed token. Error types are shown only when they
look like Pydantic's fixed vocabulary.
"""

import collections.abc
import re
import types
from typing import Annotated, Any, TypeAliasType, Union, get_args, get_origin

from pydantic import BaseModel, ValidationError

PROJECT_PREFIX = "iceshelf_capture."
TAG_FIELDS = ("schema_version", "event")
MAX_ISSUES = 8
VALUE_TOKEN = "<value>"
_TYPE = re.compile(r"[a-z][a-z0-9_.]{0,63}")
_EXPECTED = re.compile(r"'([A-Za-z0-9_./-]{1,64})'")


def is_project_model(candidate: Any) -> bool:
    return (
        isinstance(candidate, type)
        and issubclass(candidate, BaseModel)
        and candidate.__module__.startswith(PROJECT_PREFIX)
    )


def tags_of(model: type[BaseModel]) -> frozenset[str]:
    """The class name and the declared discriminator values of a project model."""
    tags = {model.__name__}
    for name in TAG_FIELDS:
        field = model.model_fields.get(name)
        if field is not None:
            tags.update(value for value in get_args(field.annotation) if isinstance(value, str))
            if isinstance(field.default, str):
                tags.add(field.default)
    return frozenset(tags)


def _members(annotation: Any) -> list[Any]:
    """Unwrap aliases and Annotated, flatten unions, and drop None."""
    if isinstance(annotation, TypeAliasType):
        return _members(annotation.__value__)
    origin = get_origin(annotation)
    if origin is Annotated:
        return _members(get_args(annotation)[0])
    if origin is Union or origin is types.UnionType:
        return [item for arg in get_args(annotation) for item in _members(arg)]
    return [] if annotation is type(None) else [annotation]


def _is_kind(annotation: Any, kind: type) -> bool:
    origin = get_origin(annotation)
    return isinstance(origin, type) and issubclass(origin, kind) and not issubclass(origin, str)


def _element(annotation: Any, index: int) -> list[Any]:
    args = get_args(annotation)
    if get_origin(annotation) is tuple and args and args[-1] is not Ellipsis:
        return _members(args[index]) if index < len(args) else []
    return _members(args[0]) if args else []


def _field_annotation(model: type[BaseModel], segment: str) -> Any:
    for name, field in model.model_fields.items():
        if segment == name or segment in (field.alias, field.validation_alias):
            return field.annotation
    return None


def _step(candidates: list[Any], segment: Any) -> tuple[str, list[Any]]:
    """The shown form of one location part and the candidate types below it."""
    if len(candidates) == 1 and _is_kind(candidates[0], collections.abc.Mapping):
        args = get_args(candidates[0])
        return VALUE_TOKEN, _members(args[1]) if len(args) == 2 else []
    if isinstance(segment, int):
        shown = str(segment)
        if len(candidates) == 1 and _is_kind(candidates[0], collections.abc.Collection):
            return shown, _element(candidates[0], segment)
        return shown, []
    if len(candidates) > 1:
        # A union level: the part is a submitted-tag match or a class name.
        matched = [m for m in candidates if is_project_model(m) and segment in tags_of(m)]
        return (segment, matched) if matched else (VALUE_TOKEN, [])
    if len(candidates) == 1 and is_project_model(candidates[0]):
        annotation = _field_annotation(candidates[0], segment)
        if annotation is not None:
            return segment, _members(annotation)
    return VALUE_TOKEN, []


def location(loc: tuple[Any, ...], root: Any, *, extra: bool = False) -> str:
    """The dotted location with every unresolvable or submitted part replaced by a token."""
    candidates = _members(root) if root is not None else []
    parts = []
    for segment in loc:
        if isinstance(segment, str) and not candidates:
            parts.append(VALUE_TOKEN)
            continue
        shown, candidates = _step(candidates, segment) if candidates else (str(segment), [])
        parts.append(shown)
    if extra and parts and isinstance(loc[-1], str):
        parts[-1] = VALUE_TOKEN
    return ".".join(parts)


def issue(item: Any, root: Any) -> str:
    kind = str(item["type"])
    kind = kind if _TYPE.fullmatch(kind) else "invalid"
    where = location(tuple(item["loc"]), root, extra=kind == "extra_forbidden")
    if kind == "union_tag_invalid":
        # Only the schema's own tags: the submitted tag (ctx["tag"]) is never read.
        expected = _EXPECTED.findall(str(item.get("ctx", {}).get("expected_tags", "")))
        kind += f" (expected {', '.join(expected)})" if expected else ""
    return f"{where}: {kind}" if where else kind


def issues(error: ValidationError, root: Any = None) -> tuple[list[str], int]:
    """At most MAX_ISSUES shown issues and the total count."""
    items = error.errors(include_url=False, include_input=False)
    return [issue(item, root) for item in items[:MAX_ISSUES]], len(items)


def describe(error: ValidationError, root: Any = None) -> str:
    shown, total = issues(error, root)
    return "; ".join(shown) + ("; ..." if total > MAX_ISSUES else "")
