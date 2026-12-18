"""The frozen base model and the validation helpers the Auto Research models share.

Kept apart from ``growbridge.archive.models`` only for size; import the names from there.
"""

import math
from collections.abc import Iterable, Mapping
from enum import StrEnum
from types import MappingProxyType
from typing import Any

from pydantic import BaseModel, ConfigDict, ValidationInfo
from pydantic_core import InitErrorDetails, PydanticCustomError, ValidationError

from growbridge.archive.ids import content_digest


class Model(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    def digest(self) -> str:
        return content_digest(self.model_dump(mode="json"))


def non_finite_paths(value: Any, path: str = "") -> list[str]:
    """Dotted paths, such as ``sampling.interval_seconds``, where a dumped model holds NaN or an
    infinity. Pydantic accepts both (also spelled as text) unless a model forbids them."""
    if isinstance(value, float):
        return [] if math.isfinite(value) else [path]
    if isinstance(value, dict):
        items: Iterable[tuple[Any, Any]] = value.items()
    elif isinstance(value, list | tuple):
        items = enumerate(value)
    else:
        return []
    return [
        found
        for key, item in items
        for found in non_finite_paths(item, f"{path}.{key}" if path else str(key))
    ]


def require_finite(model: BaseModel, what: str) -> None:
    """For a model that drives the device. NaN would be stored as null and could not be read
    back, and a NaN threshold never compares true, so a rule holding it would never act."""
    spoiled = non_finite_paths(model.model_dump())
    if spoiled:
        raise ValueError(f"{what} numbers must be finite; not at {', '.join(spoiled)}")


# The validation context of a record read back from storage. Checks added after records were
# first stored apply only to input: a stored record is never rewritten, so it must keep loading
# even when it breaks one of them. Pass it at every read of a stored safety configuration or
# run sheet: ``model_validate_json(body, context=STORED)``.
STORED: Mapping[str, bool] = MappingProxyType({"stored": True})


def is_input(info: ValidationInfo) -> bool:
    """False while a stored record is read back (``context=STORED``); True for everything else."""
    context = info.context
    return not (isinstance(context, Mapping) and context.get("stored") is True)


def refuse_repeats(rows: Iterable[BaseModel], key: str, title: str) -> None:
    """A row whose ``key`` an earlier row already has is refused at that row's ``key``, so the
    console puts the problem beside the repeated field. A ``ValidationError`` raised inside a
    field validator joins the outer error with the field's location in front of its own."""
    seen: set[Any] = set()
    repeats: list[InitErrorDetails] = []
    for index, row in enumerate(rows):
        value = getattr(row, key)
        if value in seen:
            text = str(value.value if isinstance(value, StrEnum) else value)
            error = PydanticCustomError(
                "duplicate", "{value} is already used by an earlier row", {"value": text}
            )
            repeats.append(InitErrorDetails(type=error, loc=(index, key), input=text))
        seen.add(value)
    if repeats:
        raise ValidationError.from_exception_data(title, repeats)


def refuse_below(value: float, low: float) -> None:
    """The error ``Field(ge=low)`` gives, for a bound only input is held to."""
    if value < low:
        raise PydanticCustomError(
            "greater_than_equal", "Input should be greater than or equal to {ge}", {"ge": low}
        )


def refuse_above(value: float, high: float) -> None:
    """The error ``Field(le=high)`` gives, for a bound only input is held to."""
    if value > high:
        raise PydanticCustomError(
            "less_than_equal", "Input should be less than or equal to {le}", {"le": high}
        )
