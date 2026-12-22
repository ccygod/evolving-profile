"""Spelling-insensitive key for entity names: ``ppt-master`` = ``PPT Master`` = ``pptmaster``.

Two names with the same key are the same name written differently (case, full-width forms, hyphen
style, spaces/underscores/hyphens between words). The key is deliberately narrow: a character that can
carry meaning is kept, and a name whose shape says "flag, path, extension, function" has no key at all,
so ``V14`` / ``V1.4``, ``C:`` / ``C++``, ``.docx`` / ``docx`` and ``/health`` / ``health`` stay apart.
"""

import re
import unicodedata

_HYPHENS = re.compile("[\u2010-\u2013\u2212]")
_CJK = re.compile("[\u3400-\u9fff]")
# --flag, .ext, /path, ~/path, @handle, :tag
_MARKED_START = re.compile(r"^(--|[./~@:])")
# call(), dir/, "label:"
_MARKED_END = re.compile(r"(\(\)|[/:])$")
# Separators between two word characters; everything else ( . + # & @ ~ / : ) is left alone.
_SEPARATOR = re.compile(r"(?<=[^\W_])[\s_\-]+(?=[^\W_])")
_MIN_KEY_CHARS = 4


def entity_name_key(name: str) -> str | None:
    """The key, or None when the name must only ever match itself."""
    text = _HYPHENS.sub("-", unicodedata.normalize("NFKC", name)).casefold().strip()
    if not text or _MARKED_START.search(text) or _MARKED_END.search(text):
        return None

    def drop(match: re.Match[str]) -> str:
        # "1-1" is not "11": a separator between two digits is part of the number.
        between_digits = text[match.start() - 1].isdigit() and text[match.end()].isdigit()
        return match.group() if between_digits else ""

    key = _SEPARATOR.sub(drop, text)
    if len(key) < _MIN_KEY_CHARS and not _CJK.search(key):
        return None
    return key
