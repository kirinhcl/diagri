"""Checks of what a caller sends: template parameters, input references and amounts."""

import math
import re
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from growbridge.compute import refusals
from growbridge.compute.backend import JobTemplate, ParamSpec
from growbridge.ports import Denied

MAX_TEXT_CHARS = 1000  # no text parameter is longer, whatever its template says


def _check_text(name: str, spec: ParamSpec, value: str) -> None:
    limit = min(spec.max_length or MAX_TEXT_CHARS, MAX_TEXT_CHARS)
    if len(value) > limit:
        raise refusals.param_too_long(name, limit)
    if any(ord(char) < 32 or ord(char) == 127 for char in value):
        raise refusals.param_bad_characters(name)
    if spec.pattern is not None and re.fullmatch(spec.pattern, value) is None:
        raise refusals.param_bad_format(name)
    if spec.choices is not None and value not in spec.choices:
        raise refusals.param_not_in_choices(name, spec.choices)


def _check_value(name: str, spec: ParamSpec, value: Any) -> Any:
    ok = {
        "int": isinstance(value, int) and not isinstance(value, bool),
        "float": isinstance(value, int | float) and not isinstance(value, bool),
        "str": isinstance(value, str),
        "bool": isinstance(value, bool),
    }[spec.kind]
    if not ok:
        raise refusals.param_wrong_type(name, spec.kind)
    if spec.kind == "float" and not math.isfinite(value):
        raise refusals.param_not_finite(name)
    if spec.kind in ("int", "float") and (
        (spec.minimum is not None and value < spec.minimum)
        or (spec.maximum is not None and value > spec.maximum)
    ):
        raise refusals.param_out_of_range(name, spec.minimum, spec.maximum)
    if spec.kind == "str":
        _check_text(name, spec, value)
    return value


def template_problem(template: JobTemplate) -> str | None:
    """Rules every template must meet, whatever the backend; ``None`` when it meets them."""
    for name, spec in template.parameters.items():
        if spec.kind == "str" and spec.choices is None and spec.pattern is None:
            return f"parameter {name} is free text and must declare a pattern"
        if spec.default is not None:
            try:
                _check_value(name, spec, spec.default)
            except Denied as error:
                return f"the default of parameter {name} is not valid: {error}"
    return None


def validate_params(template: JobTemplate, params: Mapping[str, Any]) -> dict[str, Any]:
    """Return the parameters with defaults filled in, or raise ``Denied("param")``."""
    unknown = sorted(set(params) - set(template.parameters))
    if unknown:
        raise refusals.param_unknown_fields(unknown)
    result: dict[str, Any] = {}
    for name, spec in template.parameters.items():
        if name in params:
            result[name] = _check_value(name, spec, params[name])
        elif spec.default is None:
            raise refusals.param_required(name)
        else:
            result[name] = spec.default
    return result


def require_amount(value: Any, what: str, field: str) -> None:
    ok = isinstance(value, int | float) and not isinstance(value, bool)
    if not ok or not math.isfinite(value) or value < 0:
        raise refusals.param_negative_amount(field, what)


def validate_inputs(inputs: Mapping[str, str]) -> dict[str, str]:
    for name, path in inputs.items():
        parts = Path(path).parts
        if not path or Path(path).is_absolute() or ".." in parts:
            raise refusals.param_bad_input_path(name)
    return dict(inputs)
