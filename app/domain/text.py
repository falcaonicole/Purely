import re
import unicodedata

_TAG = re.compile(r"</?[a-zA-Z][^<>]*>")
_PACK = re.compile(
    r"\b(?:(?:(?:pack of )?\d+\s*[x×]\s*)?\d+(?:\.\d+)?\s*(?:ml|l|g|kg|oz)"
    r"(?:\s*[x×]\s*\d+(?:[ -]pack)?)?|pack of \d+|\d+[ -]pack)\b|℮"
)
_ASCII_CONTROLS = re.compile(r"[\x00-\x08\x0e-\x1b\x7f]")
_GENERIC = re.compile(r"\b(?:soft drink|bottle|pouch)\b")
_PUNCTUATION = re.compile(r"[\W_]+")
# Match a quantity or a complete INS code before splitting words at punctuation.
_DISPLAY_TOKEN = re.compile(
    r"\d+(?:\.\d+)? (?:kg|mg|g|ml|cl|l|oz|lb)\b|"
    r"e?\d{3,4}[a-z]?\([ivxlcdm\d]+\)|"
    r"[^\W_]+(?:['’][^\W_]+)*"
)


def display_name(value: str) -> str:
    """Title-case catalogue names while preserving units and INS suffixes."""
    text = " ".join(value.split()).lower()
    return _DISPLAY_TOKEN.sub(lambda match: match[0].capitalize(), text)


def clean_text(value: str) -> str:
    """Keep case for display. Normalize bracket shapes after checking label syntax."""
    text = _TAG.sub(" ", unicodedata.normalize("NFKC", value))
    if text.isascii():
        text = _ASCII_CONTROLS.sub("", text)
    else:
        text = "".join(
            c
            for c in text
            if c.isspace() or unicodedata.category(c) not in {"Cc", "Cf"}
        )
    return " ".join(text.split())


def normalize_brackets(text: str) -> str:
    return text.replace("[", "(").replace("]", ")").replace("{", "(").replace("}", ")")


def measurement_text(value: str) -> tuple[str, range | list[int]]:
    """Keep source offsets when whitespace, markup or Unicode changes token lengths."""
    if value.isascii() and "<" not in value and clean_text(value) == value:
        return normalize_brackets(value), range(len(value))

    masked = _TAG.sub(lambda m: " " * len(m[0]), value)
    chars: list[str] = []
    offsets: list[int] = []
    for index, char in enumerate(masked):
        for c in unicodedata.normalize("NFKC", char):
            if c.isspace():
                if not chars or chars[-1] == " ":
                    continue
                c = " "
            elif unicodedata.category(c) in {"Cc", "Cf"}:
                continue
            chars.append(c)
            offsets.append(index)
    return normalize_brackets("".join(chars)), offsets


def product_name_key(name: str) -> str:
    original = clean_text(name).casefold()
    text = _PUNCTUATION.sub(" ", _PACK.sub(" ", original.replace("_", " ")))
    words = (
        _GENERIC.sub(" ", text).split() or original.split() or name.casefold().split()
    )
    return " ".join(sorted(set(words)))
