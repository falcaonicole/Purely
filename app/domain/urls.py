import re

from pydantic import HttpUrl, TypeAdapter, ValidationError

_URL = TypeAdapter(HttpUrl)
_BAD_ESCAPE = re.compile(r"%(?![0-9A-Fa-f]{2})")
# Reject userinfo even when empty. HttpUrl normalizes https://@host/ to https://host/.
_HTTPS = re.compile(r"https://(?!/)(?![^/?#]*@)[^\s\\\x00-\x1f\x7f]+", re.IGNORECASE)


def https_url(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    text = value.strip()
    # HttpUrl repairs missing slashes and embedded newlines. Reject those inputs.
    if not _HTTPS.fullmatch(text) or _BAD_ESCAPE.search(text):
        return None
    try:
        url = _URL.validate_python(text)
    except ValidationError:
        return None
    if not url.host or not all(url.host.removesuffix(".").split(".")):
        return None
    return str(url)
