"""Structural resolution of validation locations; models outside the project are not trusted."""

from typing import Annotated, Literal

import pytest
from pydantic import BaseModel, Field, TypeAdapter, ValidationError

from iceshelf_capture import safe_validation
from iceshelf_capture.models import Record
from iceshelf_capture.models_batch import PlanV3, PlanV4

KEY = "SYNTHETIC-KEY-MARKER"


class Inner(Record):
    name: str


class Outer(Record):
    schema_version: Literal["outer/1"] = "outer/1"
    items: tuple[Inner, ...]
    named: dict[str, Inner]


class Foreign(BaseModel):
    secret_field: int = Field(alias="aliasName")


def fail(adapter, data):
    with pytest.raises(ValidationError) as caught:
        adapter.validate_python(data)
    return caught.value


def test_declared_fields_indices_and_dictionary_values_resolve_but_keys_do_not(monkeypatch):
    monkeypatch.setattr(safe_validation, "is_project_model", lambda model: model in (Inner, Outer))
    data = {"items": ({"name": 1},), "named": {KEY: {"name": 1}, "name": {"x": 1}}}
    shown = safe_validation.describe(fail(TypeAdapter(Outer), data), Outer)
    assert KEY not in shown
    assert "items.0.name: string_type" in shown
    assert "named.<value>.name: string_type" in shown
    assert "named.name" not in shown
    assert "named.<value>.<value>: extra_forbidden" in shown


def test_models_outside_the_project_are_never_trusted():
    error = fail(TypeAdapter(Foreign), {"aliasName": KEY})
    assert safe_validation.describe(error, Foreign) == "<value>: int_parsing"


def test_unknown_root_redacts_every_name_but_keeps_indices():
    error = fail(TypeAdapter(Outer), {"items": ({"name": 1},), "named": {}})
    assert safe_validation.describe(error, None) == "<value>.0.<value>: string_type"


def test_wrong_root_redacts_instead_of_guessing():
    error = fail(TypeAdapter(Outer), {"items": (), "named": {}, "extra": 1})
    assert safe_validation.describe(error, PlanV3) == "<value>: extra_forbidden"


def test_union_levels_accept_only_declared_tags():
    union = Annotated[PlanV3 | PlanV4, Field(discriminator="schema_version")]
    error = fail(TypeAdapter(union), {"schema_version": "plan/3", KEY: 1})
    shown = safe_validation.describe(error, union)
    assert "plan/3.<value>: extra_forbidden" in shown
    assert KEY not in shown
