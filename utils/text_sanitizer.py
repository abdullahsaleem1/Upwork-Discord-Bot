import re
import unicodedata
from typing import Iterable


_HIGHLIGHT_WRAPPER_RE = re.compile(r"H\^(.*?)\^H")


def strip_upwork_highlight_markers(text: object | None) -> str:
    """Remove Upwork search highlight markers like `H^Python^H`.

    Upwork's search API can return highlighted strings where the matched term is
    wrapped using marker tokens. These markers are not intended for end-user
    display and can leak into Discord messages and exports.

    This function:
    - Strips highlight wrappers while preserving the inner text.
    - Removes remaining literal marker tokens if present.
    - Removes non-printable control characters (except \n, \r, \t).
    - Normalizes unicode and collapses repeated spaces.
    """

    if text is None:
        return ""

    value = str(text)
    if not value:
        return value

    # Normalize first so we don't miss visually identical chars.
    value = unicodedata.normalize("NFKC", value)

    # Replace wrapper pairs repeatedly (there can be multiple occurrences).
    prev = None
    while prev != value:
        prev = value
        value = _HIGHLIGHT_WRAPPER_RE.sub(r"\1", value)

    # Defensive cleanup for partial marker remnants.
    value = value.replace("H^", "").replace("^H", "")

    # Remove control characters that can render as ^H, etc. Keep common whitespace.
    value = "".join(
        ch
        for ch in value
        if ch in ("\n", "\r", "\t") or (ord(ch) >= 32 and ord(ch) != 127)
    )

    # Collapse repeated spaces introduced by stripping.
    value = re.sub(r"[ ]{2,}", " ", value).strip()
    return value


def sanitize_skill_list(skills: Iterable[object] | None, limit: int | None = None) -> list[str]:
    if not skills:
        return []

    cleaned: list[str] = []
    for item in skills:
        s = strip_upwork_highlight_markers(item)
        if s:
            cleaned.append(s)
        if limit is not None and len(cleaned) >= limit:
            break
    return cleaned
