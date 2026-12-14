"""Per-type annotation geometry and style validation (Phase 4)."""

from __future__ import annotations

from typing import Any

import pytest
from pydantic import ValidationError

from app.core.errors import UnprocessableError
from app.models.enums import AnnotationType as T
from app.schemas.annotation import (
    MAX_POINTS_TOTAL,
    AnnotationCreate,
    geometry_model,
    validate_geometry,
    validate_style,
)

VALID: dict[T, dict[str, Any]] = {
    T.HIGHLIGHT: {"rects": [[72, 700, 300, 712]]},
    T.UNDERLINE: {"rects": [[72, 700, 300, 712], [72, 686, 200, 698]]},
    T.STRIKEOUT: {"rects": [[72, 700, 300, 712]]},
    T.REDACTION: {"rects": [[72, 700, 300, 712]]},
    T.NOTE: {"rect": [100, 100, 120, 120]},
    T.FREETEXT: {"rect": [100, 100, 300, 140]},
    T.RECTANGLE: {"rect": [10, 10, 50, 50]},
    T.ELLIPSE: {"rect": [10, 10, 50, 50]},
    T.SIGNATURE: {"rect": [10, 10, 150, 60]},
    T.STAMP: {"rect": [10, 10, 150, 60]},
    T.INK: {"paths": [[[10, 10], [11.5, 12.25], [13, 15]]]},
    T.LINE: {"start": [0, 0], "end": [100, 100]},
    T.ARROW: {"start": [0, 0], "end": [100, 100]},
}


def test_every_type_has_a_geometry_shape() -> None:
    assert set(VALID) == set(T)
    for kind, geometry in VALID.items():
        assert validate_geometry(kind, geometry), kind


def test_rects_are_normalized() -> None:
    assert validate_geometry(T.HIGHLIGHT, {"rects": [[300, 712, 72, 700]]}) == {
        "rects": [[72.0, 700.0, 300.0, 712.0]]
    }
    assert validate_geometry(T.RECTANGLE, {"rect": [50, 50, 10, 10]}) == {
        "rect": [10.0, 10.0, 50.0, 50.0]
    }


@pytest.mark.parametrize(
    ("kind", "geometry"),
    [
        (T.HIGHLIGHT, {"rect": [0, 0, 1, 1]}),  # wrong shape for the type
        (T.HIGHLIGHT, {"rects": []}),
        (T.NOTE, {"rect": [0, 0, 1]}),
        (T.NOTE, {"rect": [0, 0, 1, 1], "extra": 1}),
        (T.NOTE, {"rect": [0, 0, 1, float("nan")]}),
        (T.NOTE, {"rect": [0, 0, 1, 1e9]}),
        (T.INK, {"paths": [[]]}),
        (T.INK, {"paths": [[[1, 2, 3]]]}),
        (T.LINE, {"start": [0, 0]}),
        (T.ARROW, "not an object"),
    ],
)
def test_invalid_geometry_is_a_422(kind: T, geometry: object) -> None:
    with pytest.raises(UnprocessableError) as err:
        validate_geometry(kind, geometry)
    assert err.value.code == "invalid_geometry"
    assert err.value.errors[0]["loc"][0] == "geometry"


def test_ink_total_point_budget() -> None:
    path = [[float(i), 0.0] for i in range(4_000)]
    with pytest.raises(UnprocessableError):
        validate_geometry(T.INK, {"paths": [path] * (MAX_POINTS_TOTAL // 4_000 + 1)})


def test_style_whitelist() -> None:
    assert validate_style(None) is None
    assert validate_style({}) is None
    assert validate_style({"color": "#FFCC00", "opacity": 0.4}) == {
        "color": "#FFCC00",
        "opacity": 0.4,
    }
    for bad in ({"color": "red"}, {"opacity": 2}, {"script": "x"}, {"icon": "<svg>"}):
        with pytest.raises(UnprocessableError):
            validate_style(bad)


def test_create_body_validates_geometry_against_type() -> None:
    body = AnnotationCreate.model_validate(
        {"page_index": 0, "type": "line", "geometry": {"start": [0, 0], "end": [1, 1]}}
    )
    assert body.geometry == {"start": [0.0, 0.0], "end": [1.0, 1.0]}
    with pytest.raises(ValidationError):
        AnnotationCreate.model_validate(
            {"page_index": 0, "type": "line", "geometry": {"rect": [0, 0, 1, 1]}}
        )


def test_geometry_model_mapping() -> None:
    assert geometry_model(T.INK).__name__ == "InkGeometry"
    assert geometry_model(T.ARROW).__name__ == "LineGeometry"
