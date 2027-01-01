import logging
import re
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, replace

from app.domain.text import clean_text, normalize_brackets

logger = logging.getLogger(__name__)
MAX_INGREDIENTS = 60
_MAX_DEPTH = 32
_BRACKET = re.compile(r"[][(){}]")
_CLOSERS = {"(": ")", "[": "]", "{": "}"}
_FLAVOUR_MODIFIER = r"(?:natural|artificial|nature[- ]identical)"
_FLAVOUR_PREFIX = re.compile(
    rf"(?:added )?{_FLAVOUR_MODIFIER}(?:(?: and | ?& ?){_FLAVOUR_MODIFIER}){{0,2}}",
    re.IGNORECASE,
)
_FLAVOUR_CLASS = re.compile(
    rf"(?:{_FLAVOUR_PREFIX.pattern} |added )?"
    r"flavou?r(?:ing(?: substance)?)?",
    re.IGNORECASE,
)
_FLAVOUR_CONTINUATION = re.compile(rf" ?{_FLAVOUR_CLASS.pattern}s?\b", re.IGNORECASE)
_CLASS = re.compile(
    r"(?:acidity regulator|raising agent|flour treatment agent|flavou?r enhancer|"
    rf"colou?r|emulsifier|{_FLAVOUR_CLASS.pattern}|sweetener|preservative|thickener|humectant|"
    r"stabili[sz]er|antioxidant|anti[- ]caking agent|acid|glazing agent|gelling agent|"
    r"firming agent|bulking agent|foaming agent|anti[- ]?foaming agent|sequestrant|"
    r"emulsifying salt|carrier|propellant|packaging gas|bleaching agent)s?"
    r"(?: of vegetable origin)?\b",
    re.IGNORECASE,
)
_INLINE_CLASS = re.compile(rf"({_CLASS.pattern})(?: ?[-–—] ?| )", re.IGNORECASE)
_CODE = re.compile(
    r"(?:(?:ins|e)\s*[-:]?\s*)?([1-9][0-9]{2,3})\s*([a-z]?)"
    r"(?:\s*\(\s*([ivxlcdm]+|[0-9]+)\s*\))?(?=\s*(?:\(|$))",
    re.IGNORECASE,
)
_QUANTITY = re.compile(
    r"(?<!\S)\d+(?:\.\d+)?\s*(?:%|[μmkn]?g|ml|l|ppm)"
    r"(?:\s*(?:/|per)\s*\d*\s*(?:kg|g|ml|l|serving))?$",
    re.IGNORECASE,
)
_PERCENT_PREFIX = re.compile(r"^(\d+(?:\.\d+)?\s*%)\s+")
_ALTERNATIVE = re.compile(r"\band\s*/\s*or\b", re.IGNORECASE)
_FLAVOUR = re.compile(r"\bflavou?r(?=(?:ing)?s?\b)")
_PERCENT_GROUP = r"\(\s*\d+(?:\.\d+)?\s*%\s*\)"
_PERCENT = re.compile(rf"{_PERCENT_GROUP}|\d+(?:\.\d+)?\s*%")
_HEADING = re.compile(rf"([^():]+(?:{_PERCENT_GROUP}\s*)?):\s*")
# Require a list ending in "... , Salt)" before inferring a new compound.
# A single annotation can be part of a name such as "Milk (Cow) Powder".
_MISSING_SEPARATOR = re.compile(
    rf"([,;][^(),;]*\)) (?=(?!and\b)[^\W\d_][^(),.;:&]*{_PERCENT_GROUP}\s*\()",
    re.IGNORECASE,
)
_NUMBERING_NOTE = re.compile(
    r"(?:^|(?<=[.;]))\s*(?:[^.,();]*\bin ingredients,\s*)?"
    r"numbers? in brackets? (?:are |is )?as per (?:the )?international numbering system\b",
    re.IGNORECASE,
)
_PLACEHOLDERS = {"na", "n/a", "see pack", "-", "null", "none", "unknown", "ins"}
_SOURCE = re.compile(r"(?:source\s*:|(?:derived |sourced )?from\b)", re.IGNORECASE)
# Only interpret a standalone note as a source when paired with an additive code.
_CODE_SOURCES = {"soy", "soya", "sunflower", "egg", "milk", "wheat", "sulphites"}
# Match ingredient introductions before treating "Contains" as an allergen warning.
_SEPARATOR = re.compile(
    r"[,;]|\.(?!\d)|&|\band\b(?!\s*/\s*or\b)|"
    r"\bcontains (?:less than \d+(?:\.\d+)?\s*%|\d+(?:\.\d+)?\s*% or less)"
    r"(?: of\b\s*:?|\s*:)|"
    rf"\bcontains added (?={_CLASS.pattern})|"
    r"(?P<warning>\b(?:allergy (?:info(?:rmation)?|advice)|for allergens|may (?:also )?contain|"
    r"contains|allergens?(?!-free\b))\b"
    r"|\*[^,;().*]{0,100}\boriginate\b)",
    re.IGNORECASE,
)


class MissingIngredients(ValueError):
    pass


class UnparseableIngredients(ValueError):
    """Safe diagnostic. Never include the submitted label in the message."""


class TooManyIngredients(ValueError):
    pass


@dataclass(frozen=True, slots=True)
class IngredientIdentity:
    """The only label data required by the model."""

    key: str
    name: str


@dataclass(frozen=True, slots=True)
class Ingredient(IngredientIdentity):
    label_text: str
    section: str | None
    functional_class: str | None
    quantity: str | None
    parents: tuple[str, ...]
    inputs: tuple[str, ...] = ()
    code_names: tuple[str, ...] = ()


def without_percentages(value: str) -> str:
    return " ".join(_PERCENT.sub(" ", value).split())


def usable_name(value: str) -> bool:
    return value.lower() not in _PLACEHOLDERS and any(c.isalpha() for c in value)


def additive_name(value: str, code: str) -> str:
    """Validate a proposed additive identity and strip a repeated code suffix."""
    name = without_percentages(value)
    for start, end in _group_spans(name):
        suffix = name[start + 1 : end].strip()
        if _CODE.fullmatch(suffix):
            if ingredient_key(suffix) != f"ins:{code}" or end != len(name) - 1:
                raise ValueError("Inconsistent additive code in standard name.")
            name = name[:start].strip()
            break
    if (
        not usable_name(name)
        or ingredient_key(name).startswith("ins:")
        or _functional_class(name)
    ):
        raise ValueError("Expected a specific additive name.")
    return name


def ingredient_key(name: str) -> str:
    """Normalize a single extracted name or code, without re-parsing label context."""
    name = without_percentages(name)
    # Older stored labels may still include the functional class.
    inline = _INLINE_CLASS.match(name)
    if code := _CODE.fullmatch(name, inline.end() if inline else 0):
        number, letter, suffix = code.groups()
        canonical = number + letter.casefold()
        if suffix:
            canonical += f"({suffix.casefold()})"
        return "ins:" + canonical
    return name_key(name)


def name_key(name: str) -> str:
    """Normalize spelling, including for legacy labels parsed as names."""
    normalized = _ALTERNATIVE.sub("and/or", name.casefold())
    return "name:" + _FLAVOUR.sub("flavour", normalized)


def legacy_flavor_key(key: str) -> str:
    """Older databases may only have the US spelling for a flavour alias."""
    return _FLAVOUR.sub("flavor", key)


def _check_brackets(text: str, warnings: list[str]) -> str:
    """Ignore stray closers only when they cannot change an open group's scope."""
    stack: list[str] = []
    fragments = []
    start = 0
    for match in _BRACKET.finditer(text):
        char = match[0]
        if char in _CLOSERS:
            stack.append(_CLOSERS[char])
            if len(stack) > _MAX_DEPTH:
                raise UnparseableIngredients("excessive nesting")
        elif not stack:
            fragments.append(text[start : match.start()])
            start = match.end()
        elif stack.pop() != char:
            raise UnparseableIngredients("mismatched brackets")
    if stack:
        raise UnparseableIngredients("unclosed brackets")
    if not fragments:
        return text
    warnings.append("STRAY_CLOSING_BRACKET")
    fragments.append(text[start:])
    return " ".join(" ".join(fragments).split())


def _group_spans(text: str) -> Iterator[tuple[int, int]]:
    """Yield the opening and closing indices of immediate, validated groups."""
    depth = start = 0
    for match in _BRACKET.finditer(text):
        if match[0] == "(":
            if depth == 0:
                start = match.start()
            depth += 1
        else:
            depth -= 1
            if depth == 0:
                yield start, match.start()


def _separators(text: str) -> Iterator[re.Match[str]]:
    """Skip bracket contents here. Each child list scans its own separators."""
    start = 0
    if "(" in text:
        for opening, closing in _group_spans(text):
            yield from _SEPARATOR.finditer(text, start, opening)
            start = closing + 1
    yield from _SEPARATOR.finditer(text, start)


def _parts(text: str) -> Iterator[tuple[str, str]]:
    """Yield items and their delimiters at this depth so class headings end at a clause."""
    start = 0
    for match in _separators(text):
        token = match[0]
        part = text[start : match.start()].strip()
        if match["warning"]:
            if part:
                yield part, ""
            return
        if token.casefold() in {"and", "&"}:
            # Preserve common paired modifiers inside one ingredient name.
            modifier = part.rpartition(":")[2].strip().casefold().rstrip("-")
            following = text[match.end() : match.end() + 16].lstrip().casefold()
            if (
                (modifier == "mono" and following.startswith("di"))
                or (modifier == "natural" and following.startswith("artificial"))
                or (
                    _FLAVOUR_PREFIX.fullmatch(modifier)
                    and _FLAVOUR_CONTINUATION.match(text, match.end())
                )
                or (modifier == "fruit" and following.startswith("vegetable"))
            ):
                continue
        if part:
            yield part, token
        elif token == ",":
            logger.warning("ingredient_skipped=empty")
        start = match.end()
    if tail := text[start:].strip():
        yield tail, ""
    elif text.endswith(","):
        logger.warning("ingredient_skipped=empty")


def _groups(text: str) -> tuple[str, list[str]]:
    """Separate the outer name from its immediate bracket groups."""
    if "(" not in text:
        return text, []
    start = 0
    names = []
    groups = []
    for opening, closing in _group_spans(text):
        names.append(text[start:opening].strip())
        groups.append(text[opening + 1 : closing].strip())
        start = closing + 1
    names.append(text[start:].strip())
    return " ".join(filter(None, names)), groups


def _functional_class(name: str) -> str | None:
    if not _CLASS.fullmatch(name):
        return None
    name = name.casefold().removesuffix(" of vegetable origin").removesuffix("s")
    if _FLAVOUR_CLASS.fullmatch(name):
        return "flavour"
    return name.replace("flavor", "flavour").replace("color", "colour")


def _is_constituent(text: str) -> bool:
    """Distinguish a single nested ingredient from a synonym such as (Maida)."""
    inline = _INLINE_CLASS.match(text)
    return (
        "(" in text
        or ":" in text
        or ("/" in text and _ALTERNATIVE.search(text) is not None)
        or _CODE.fullmatch(text, inline.end() if inline else 0) is not None
    )


def _children(groups: list[str], quantity: str | None) -> list[tuple[str, str]]:
    """Retain adjacent mixed lists and exclude source notes on either side of a code."""
    annotations = [g for g in groups if g and g != quantity and not _SOURCE.match(g)]
    if len(annotations) > 1 and any(_CODE.fullmatch(g) for g in annotations):
        annotations = [g for g in annotations if g.casefold() not in _CODE_SOURCES]
    return [item for group in annotations for item in _parts(group)]


class _IngredientParser:
    """Collect ordered keys across all sections of a single label."""

    def __init__(self) -> None:
        self.items: list[Ingredient] = []
        self.keys: set[str] = set()
        self.warnings: list[str] = []

    def add(self, item: Ingredient) -> None:
        self.keys.add(item.key)
        if len(self.keys) > MAX_INGREDIENTS:
            raise TooManyIngredients
        self.items.append(item)

    def visit_parts(
        self,
        parts: Iterable[tuple[str, str]],
        section: str | None = None,
        inherited_role: str | None = None,
        parents: tuple[str, ...] = (),
    ) -> None:
        """Scope headings to this list so a child cannot change its parent's context."""
        role = inherited_role
        code_role = None
        for part, delimiter in parts:
            if ":" in part:
                start = 0
                while heading := _HEADING.match(part, start):
                    title = heading[1].strip()
                    # A colon can also introduce the number in "Colour INS : 150d".
                    if title.rpartition(" ")[2].casefold() in {"ins", "e"}:
                        break
                    role = _functional_class(title)
                    if not role:
                        section = title
                    code_role = None
                    start = heading.end()
                part = part[start:]

            if part:
                code_role = self.visit(part, section, role, parents, code_role)
            if delimiter in {".", ";"}:
                role = inherited_role
                code_role = None

    def visit(
        self,
        part: str,
        section: str | None,
        role: str | None,
        parents: tuple[str, ...],
        code_role: str | None,
    ) -> str | None:
        """Return the inline class only while the current run of codes continues."""
        name, groups = _groups(part)
        name = name.strip(" *-")
        quantity = None
        if groups:
            quantity = next((g for g in groups if _QUANTITY.fullmatch(g)), None)
        code_label = part
        if not quantity and (prefix := _PERCENT_PREFIX.match(name)):
            quantity = prefix[1]
            name = name[prefix.end() :]
            code_label = part[prefix.end() :]
        elif not quantity and (trailing := _QUANTITY.search(name)):
            quantity = trailing[0]
            name = name[: trailing.start()].strip()
            if not name:
                logger.warning("ingredient_skipped=quantity")
                return None
            code_label = part.removesuffix(quantity).rstrip()

        inline = _INLINE_CLASS.match(code_label)
        code = _CODE.match(code_label, inline.end() if inline else 0)
        if code:
            if inline:
                code_role = _functional_class(inline[1])
            suffix = code[3]
            if suffix and suffix.isdigit():
                self.warnings.append("AMBIGUOUS_INS_SUFFIX")
            code_name = code[0].strip()
            self.add(
                Ingredient(
                    ingredient_key(code_name),
                    code_name,
                    part,
                    section,
                    code_role or role,
                    quantity,
                    parents,
                )
            )
            return code_role

        if groups:
            functional = _functional_class(name)
            children = _children(groups, quantity)
            if functional == "flavour":
                children = [c for c in children if c[0].casefold() not in _PLACEHOLDERS]
            elif functional and not children:
                logger.warning("ingredient_skipped=empty_group")
                return None
            # A quantity before a list introduces a compound. A trailing quantity
            # can describe a name and its synonym, e.g. Flour (Maida) (52%).
            if children and (
                functional
                or not name
                or any(ingredient_key(c).startswith("ins:") for c, _ in children)
                or (
                    len(children) > 1
                    and (
                        section
                        or parents
                        or name.lower() in {"filling", "coating", "sauce"}
                    )
                )
                or groups[0] == quantity
                or _is_constituent(children[0][0])
            ):
                context = parents
                if name and not functional:
                    context += (f"{name} ({quantity})" if quantity else name,)
                start = len(self.items)
                self.visit_parts(children, section, functional or role, context)
                # Outside names are consistency checks only. Keep every input
                # even if another occurrence already supplied this code.
                if functional or all(
                    c.key.startswith("ins:") for c in self.items[start:]
                ):
                    for index in range(start, len(self.items)):
                        child = self.items[index]
                        self.items[index] = replace(
                            child,
                            inputs=(part,),
                            code_names=(name,)
                            if name and not functional
                            else child.code_names,
                        )
                return None
            if children and not functional:
                name = without_percentages(code_label)
        name = without_percentages(name)
        if usable_name(name):
            self.add(
                Ingredient(
                    ingredient_key(name), name, part, section, role, quantity, parents
                )
            )
        else:
            logger.warning("ingredient_skipped=junk")
        return None


def parse_ingredients(label: str) -> tuple[list[Ingredient], list[str]]:
    items, _, warnings = parse_label_items(label)
    return items, warnings


def parse_label_items(label: str) -> tuple[list[Ingredient], list[int], list[str]]:
    """Keep a distinct inference batch and a position map for the printed label."""
    parser = _IngredientParser()
    text = _check_brackets(clean_text(label), parser.warnings)
    text = _NUMBERING_NOTE.sub("", normalize_brackets(text))
    text, repairs = _MISSING_SEPARATOR.subn(r"\1, ", text)
    if repairs:
        parser.warnings.append("MISSING_INGREDIENT_SEPARATOR")
    text = re.sub(r"^ingredients\s*:\s*", "", text, flags=re.IGNORECASE).rstrip(". ")
    if text.casefold() in _PLACEHOLDERS:
        logger.warning("ingredient_skipped=placeholder")
        raise MissingIngredients
    parser.visit_parts(_parts(text))

    if not parser.items:
        raise UnparseableIngredients("no usable ingredients")
    positions: dict[str, int] = {}
    unique: list[Ingredient] = []
    order = []
    inputs: list[list[str]] = []
    code_names: list[list[str]] = []
    for item in parser.items:
        if item.key not in positions:
            positions[item.key] = len(unique)
            unique.append(item)
            inputs.append([])
            code_names.append([])
        index = positions[item.key]
        order.append(index)
        inputs[index].extend(item.inputs or (item.label_text,))
        code_names[index].extend(item.code_names)
    for index, item in enumerate(unique):
        unique[index] = replace(
            item,
            inputs=tuple(inputs[index]),
            code_names=tuple(dict.fromkeys(code_names[index])),
        )
    return unique, order, list(dict.fromkeys(parser.warnings))
