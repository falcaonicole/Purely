import math
import re
from dataclasses import dataclass, replace
from decimal import Decimal

from app.domain.text import clean_text, measurement_text, normalize_brackets

_GRAMS = {
    "g": Decimal(1),
    "mg": Decimal("0.001"),
    "μg": Decimal("0.000001"),
    "mcg": Decimal("0.000001"),
}
_PORTION_FACTORS: dict[str, int | Decimal] = {
    "kg": 1000,
    "kilogram": 1000,
    "kilograms": 1000,
    "l": 1000,
    "oz": Decimal("28.349523125"),
}
_MAX_PER_100_G = {"g": 100, "mg": 100000, "kcal": 900}

# The first spelling in each group is the normalized nutrient name.
_ALIASES = {
    "energy": ("calories", "calorie"),
    "carbohydrate": ("carbohydrates", "total carbohydrate", "total carbohydrates"),
    "total_sugar": ("total sugar", "total sugars", "sugar", "sugars"),
    "added_sugar": ("added sugar", "added sugars"),
    "total_fat": ("total fat", "fat"),
    "saturated_fat": ("saturated fat", "saturated fats"),
    "unsaturated_fat": ("unsaturated fat", "unsaturated fats"),
    "trans_fat": ("trans fat", "trans fats"),
    "protein": ("proteins",),
    "fibre": ("fiber", "dietary fibre", "dietary fiber"),
    "sodium": (),
    "salt": (),
    "cholesterol": (),
    "iron": (),
}
_NAMES = {alias: key for key, aliases in _ALIASES.items() for alias in (key, *aliases)}
_NAME = "|".join(_NAMES)
_UNIT = r"kcal|kj|mg|g|μg|mcg"
_AMOUNT = r"[+−-]?(?:\d+(?:,\d{3})*(?:\.\d+)?|\.\d+)"
_QUANTITY = r"\d+(?:\.\d+)?"
_SIZE_UNIT = r"(?:g|grams?|kg|kilograms?|oz|ml|l)\b"
_MEASURE = rf"{_QUANTITY}\s*{_SIZE_UNIT}"
_PORTION = re.compile(rf"({_QUANTITY})\s*({_SIZE_UNIT})", re.IGNORECASE | re.ASCII)
_DENOMINATOR = rf"(?:{_MEASURE}|serving|serve|pack)"
# Once a serving size is matched, a following colon makes the entire phrase
# a new heading. Do not backtrack to a shorter "per serving" suffix.
_TEXT_BASIS = rf"per (?>serv(?:ing|e)\s*\(\s*{_MEASURE}\s*\)|{_DENOMINATOR})"
_FIELD = re.compile(
    rf"({_NAME})(?:\s*\(({_UNIT})\))?(?: (per {_DENOMINATOR}))?",
    re.IGNORECASE | re.ASCII,
)
_VALUE = re.compile(rf"({_AMOUNT})\s*({_UNIT})?", re.IGNORECASE | re.ASCII)
_ENTRY = re.compile(
    rf"\b(?P<basis>{_TEXT_BASIS})(?!\w)|"
    rf"\b(?P<name>{_NAME})\b\s*(?:\((?P<before>{_UNIT})\))?\s*"
    rf"(?:(?P<inline>{_TEXT_BASIS})(?!\w)\s*)?[:=]?\s*"
    rf"(?P<amount>{_AMOUNT})(?:\s*(?P<after>{_UNIT})\b)?(?!\w|[.,]\d|\s*%)"
    rf"(?:\s+(?P<suffix>{_TEXT_BASIS})(?!\w|\s*:)"
    rf"|\s*\(\s*(?P<wrapped>{_TEXT_BASIS})\s*\)"
    rf"|\s*/\s*(?P<ratio>{_DENOMINATOR})\b)?",
    re.IGNORECASE | re.ASCII,
)
_UNSUPPORTED_UNIT = re.compile(
    r"\s+(?:kg|ml|l|oz|lb|cal|j|(?:kilo|milli|micro)?grams?)\b", re.IGNORECASE
)
_PARTIAL_VALUE = re.compile(
    rf"\s*(?:/|(?:[-–—−]|to\b)\s*\d|(?!{_TEXT_BASIS}\s*:)(?:\(\s*)?per\b)",
    re.IGNORECASE | re.ASCII,
)
_RDA = re.compile(
    r"\bRDA\b|(?<=%)\s*daily value\b",
    re.IGNORECASE | re.ASCII,
)
_INLINE_RDA = re.compile(
    r"(?<![\w.])\d+(?:\.\d+)?\s*%\s*(?:of )?(?:RDA|daily value)\b",
    re.IGNORECASE | re.ASCII,
)
_SERVING = re.compile(
    rf"\b(?:serv(?:e|ing) size\s*[:=]?\s*|per serv(?:e|ing)\s*(?P<open>\()\s*)"
    rf"(?P<amount>{_MEASURE})(?(open)\s*\))",
    re.IGNORECASE | re.ASCII,
)
type Portion = tuple[str, Decimal]


@dataclass(frozen=True, slots=True)
class Measurement:
    value: float | None
    unit: str
    basis: str
    source: str
    original: str


def is_nutrient_field(key: str) -> bool:
    return nutrient_field_key(key) is not None


def nutrient_field_key(key: str) -> str | None:
    """Canonicalize unit brackets and basis spacing while retaining the label name."""
    match = _FIELD.fullmatch(normalize_brackets(key))
    if not match:
        return None
    name, unit, basis = match.groups()
    if unit:
        name += f" ({unit})"
    if basis and (portion := _PORTION.fullmatch(basis[4:])):
        name += f" per {portion[1]} {portion[2]}"
    elif basis:
        name += " " + _basis(basis).replace("_", " ")
    return name.casefold()


def _basis(text: str | None) -> str:
    match (text or "").casefold().replace(" ", ""):
        case "per100g":
            return "per_100_g"
        case "per100ml":
            return "per_100_ml"
        case "perserving" | "perserve":
            return "per_serving"
        case "perpack":
            return "per_pack"
        case _:
            return "unknown"


def parse_portion(text: str | None) -> Portion | None:
    """Return the target basis and positive quantity in grams or millilitres."""
    match = _PORTION.fullmatch(text or "")
    if not match:
        return None
    unit = match[2].casefold()
    amount = Decimal(match[1]) * _PORTION_FACTORS.get(unit, 1)
    if amount <= 0:
        return None
    return ("per_100_ml" if unit in {"ml", "l"} else "per_100_g", amount)


def _measurement_basis(
    text: str | None, default: Portion | None
) -> tuple[str, Portion | None]:
    """Keep a parenthesized serving local to its heading or individual entry."""
    if not text:
        return "unknown", None
    basis, bracket, quantity = text.partition("(")
    normalized = _basis(basis)
    if normalized == "unknown":
        # A measured denominator is local to this entry or section. It does
        # not establish a serving size for other nutrients.
        return "per_measure", parse_portion(basis[4:])
    serving = parse_portion(quantity.removesuffix(")").strip()) if bracket else default
    return normalized, serving


def _nutrition_body(text: str) -> tuple[str, range | list[int]]:
    cleaned, offsets = measurement_text(text)
    # Mask inline percentages without changing the offsets of later measurements.
    if "%" in cleaned:
        cleaned = _INLINE_RDA.sub(lambda m: "," * len(m[0]), cleaned)
    # Leave the percent sign in place so a percentage cannot become an amount.
    return _RDA.split(cleaned, maxsplit=1)[0], offsets


def _convert_unit(
    name: str, amount: str, unit: str | None
) -> tuple[Decimal | None, str]:
    value = Decimal(amount.replace("−", "-").replace(",", ""))
    if name == "energy":
        if unit == "kj":
            value /= Decimal("4.184")
        elif unit not in (None, "kcal"):
            return None, "kcal"
        return value, "kcal"

    target = "mg" if name in {"sodium", "cholesterol", "iron"} else "g"
    scale = _GRAMS.get(unit or target)
    if not scale:
        return None, target
    if unit and unit != target:
        value = value * scale / _GRAMS[target]
    return value, target


def _checked_amount(
    name: str, amount: Decimal | None, unit: str, basis: str
) -> tuple[str, float | None, str]:
    """Check mass before salt conversion and round only at the output boundary."""
    if amount is not None and (
        amount < 0 or (basis == "per_100_g" and amount > _MAX_PER_100_G[unit])
    ):
        amount = None
    if name == "salt":
        name, unit = "sodium", "mg"
        if amount is not None:
            amount *= 400
    if amount is None:
        return name, None, unit
    value = float(amount)
    if not math.isfinite(value) or (value == 0 and amount != 0):
        return name, None, unit
    return name, value, unit


def parse_nutrition(
    text: str | None,
    fields: dict[str, str],
    *,
    source: str = "Nutrition Information",
    serve_size: str | None = None,
    size: str | None = None,
) -> tuple[dict[str, list[Measurement]], list[str]]:
    """Read structured fields first so a conflicting free-text value cannot replace them."""
    readings: dict[str, dict[str, Measurement]] = {}
    warnings: list[str] = []
    body, offsets = _nutrition_body(text) if text else ("", range(0))
    serving = parse_portion(serve_size)
    pack = parse_portion(size)
    declared = {
        portion
        for match in _SERVING.finditer(body)
        if (portion := parse_portion(match["amount"]))
    }
    if len(declared) > 1 or (serving and declared and serving not in declared):
        warnings.append("NUTRITION_MISMATCH")
    # Only infer a serving size when the label gives one unambiguous measure.
    text_serving = next(iter(declared), serving) if len(declared) <= 1 else None

    def record(
        nutrient: str,
        amount: str,
        unit: str | None,
        basis: str,
        field: str,
        original: str,
        declared_unit: str | None,
        serving_size: Portion | None,
    ) -> None:
        selected = unit or declared_unit
        name = _NAMES[nutrient.casefold()]
        amount_in_unit, target = _convert_unit(
            name, amount, selected and selected.casefold()
        )
        if unit and declared_unit and unit.casefold() != declared_unit.casefold():
            amount_in_unit = None
        portion = None
        if basis == "per_measure" and serving_size is None:
            warnings.append("NUTRIENT_INVALID")
            return
        if basis in {"per_serving", "per_measure"}:
            portion = serving_size
        elif basis == "per_pack":
            portion = pack
        if portion:
            basis, quantity = portion
            if amount_in_unit is not None:
                amount_in_unit = amount_in_unit * 100 / quantity
        name, value, target = _checked_amount(name, amount_in_unit, target, basis)
        if value is None:
            warnings.append("NUTRIENT_INVALID")
        by_basis = readings.setdefault(name, {})
        previous = by_basis.get(basis)
        if previous is None or previous.value is None:
            by_basis[basis] = Measurement(value, target, basis, field, original)
        elif value is not None and not math.isclose(previous.value, value):
            warnings.append("NUTRITION_MISMATCH")

    for field, original in fields.items():
        match = _FIELD.fullmatch(normalize_brackets(clean_text(field)))
        if not match:
            continue
        value = _VALUE.fullmatch(clean_text(original))
        if not value:
            warnings.append("NUTRIENT_INVALID")
            continue
        # A bare number under a bare name gives neither the unit nor the basis.
        if not (match[2] or match[3] or value[2]) and match[1].casefold() not in {
            "calories",
            "calorie",
        }:
            warnings.append("NUTRIENT_INVALID")
            continue
        basis, portion = _measurement_basis(match[3], serving or text_serving)
        record(
            match[1],
            value[1],
            value[2],
            basis,
            field,
            original,
            match[2],
            portion,
        )

    if text:
        section = ("unknown", text_serving)
        for entry in _ENTRY.finditer(body):
            if entry["basis"]:
                section = _measurement_basis(entry[0], text_serving)
                continue
            if _PARTIAL_VALUE.match(body, entry.end()):
                warnings.append("NUTRIENT_INVALID")
                continue
            if not entry["after"]:
                unitless = not entry["before"] and entry["name"].casefold() not in {
                    "calorie",
                    "calories",
                }
                if unitless or _UNSUPPORTED_UNIT.match(body, entry.end()):
                    warnings.append("NUTRIENT_INVALID")
                    continue
            explicit = entry["inline"] or entry["suffix"] or entry["wrapped"]
            if entry["ratio"]:
                explicit = "per " + entry["ratio"]
            default = section[1] if section[0] == "per_serving" else text_serving
            basis, entry_serving = (
                _measurement_basis(explicit, default) if explicit else section
            )
            record(
                entry["name"],
                entry["amount"],
                entry["after"],
                basis,
                source,
                text[offsets[entry.start()] : offsets[entry.end() - 1] + 1],
                entry["before"],
                entry_serving,
            )

    # A component cannot exceed its total on a matching basis. Check added
    # sugar against carbohydrate even if total sugar is absent or invalid.
    for child, parent in (
        ("added_sugar", "total_sugar"),
        ("added_sugar", "carbohydrate"),
        ("total_sugar", "carbohydrate"),
        ("saturated_fat", "total_fat"),
        ("unsaturated_fat", "total_fat"),
        ("trans_fat", "total_fat"),
    ):
        for basis, item in readings.get(child, {}).items():
            limit = readings.get(parent, {}).get(basis)
            if (
                limit
                and limit.value is not None
                and item.value is not None
                and item.value > limit.value
            ):
                readings[child][basis] = replace(item, value=None)
                warnings.append("NUTRIENT_INVALID")

    return {name: list(values.values()) for name, values in readings.items()}, list(
        dict.fromkeys(warnings)
    )


def nutrition_changed(
    baseline: dict[str, list[Measurement]], submitted: dict[str, list[Measurement]]
) -> bool:
    """Only standardised amounts have a known, comparable denominator."""
    values = {
        (name, item.basis, item.unit): item.value
        for name, items in baseline.items()
        for item in items
        if item.value is not None and item.basis in {"per_100_g", "per_100_ml"}
    }
    for name, items in submitted.items():
        for item in items:
            previous = values.get((name, item.basis, item.unit))
            if (
                previous is not None
                and item.value is not None
                and not math.isclose(previous, item.value)
            ):
                return True
    return False
