"""Strict JSON inputs shared by label ingestion and structured model output."""

import json
import math
from decimal import Decimal, InvalidOperation


def _finite_number(text: str) -> float:
    value = float(text)
    if not math.isfinite(value):
        raise ValueError("Non-finite JSON number")
    return value


def _label_decimal(text: str) -> Decimal:
    # Preserve the digits of prices and unmapped values. Keep the API's finite
    # number range and reject scales PostgreSQL JSONB cannot represent.
    _finite_number(text)
    try:
        value = Decimal(text)
    except InvalidOperation:
        raise ValueError("Invalid decimal") from None
    exponent = value.as_tuple().exponent
    if not isinstance(exponent, int) or exponent < -16383:
        raise ValueError("Unsupported decimal scale")
    # A huge positive exponent is finite only on zero. PostgreSQL checks the
    # exponent before recognizing zero, even in an unmapped JSONB field.
    if value.is_zero() and exponent > 0:
        return Decimal(0)
    return value


def _unique_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("Duplicate JSON field")
    return obj


def _check_unicode(value: object) -> None:
    # PostgreSQL JSONB cannot store NUL or lone surrogates, even in unmapped fields.
    if isinstance(value, str):
        if "\x00" in value:
            raise ValueError("Unsupported JSON character")
        value.encode("utf-8")
    elif isinstance(value, list):
        for item in value:
            _check_unicode(item)
    elif isinstance(value, dict):
        for key, item in value.items():
            _check_unicode(key)
            _check_unicode(item)


def decode_json(text: str, *, exact_decimals: bool = False) -> object:
    value = json.loads(
        text,
        object_pairs_hook=_unique_object,
        parse_float=_label_decimal if exact_decimals else _finite_number,
        parse_constant=_finite_number,
    )
    if "\\u" in text:
        _check_unicode(value)
    return value
