"""Query-side helpers for the lexical recall channels (EP 7.0 M3, workflow D4).

Two channels live here, both pure Python (no database access) so they can be unit-tested
without a server:

1. **CJK-aware full-text terms.** ``tokenize_query`` (retrieval.py) splits on whitespace, so a
   Chinese question such as "我儿子叫啥来着" becomes ONE token that never equals any lexeme in
   ``search_vector`` (built with the ``simple`` config, which keeps a whole CJK run as one
   lexeme). The keyword arm therefore returned nothing for almost every Chinese query. The
   ``search_vector_cjk_v1`` column (populated by a database trigger) holds the ``simple``
   lexemes PLUS the character bigrams of every CJK run; :func:`cjk_query_terms` produces the
   matching query terms: the bigrams of each CJK run (same normalisation and character ranges
   as the trigger) and the ``simple``-style tokens of the non-CJK parts. Mixed Chinese/English
   queries therefore go through both tokenisations at once.

2. **Typed-value channel.** Numbers, money, dates and versions ("45 万", "7 月 30 日",
   "v0.3.0") carry almost no signal in a sentence embedding, and appear in many surface forms.
   :func:`extract_query_values` pulls typed values out of the query (reusing the extractors of
   ``memories.supersession_rules``) and renders, for each, a PostgreSQL regular expression that
   matches its common written variants, so the value can be matched literally against memory
   text as an extra retrieval arm.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass

# Same ranges as the database function that fills ``search_vector_cjk_v1``
# (CJK Unified Ideographs + Ext A, Compatibility Ideographs, Ext B..H).
_CJK_CLASS = "㐀-鿿豈-﫿\U00020000-\U000323af"
_CJK_RUN_RE = re.compile(f"[{_CJK_CLASS}]+")
_NON_CJK_SPLIT_RE = re.compile(f"[{_CJK_CLASS}]+")
# A "word" for the simple parser: letters/digits joined by . - _ (keeps v0.3.0, gpt-4 whole).
_WORD_RE = re.compile(r"[^\W_](?:[\w.\-]*[^\W_])?", re.UNICODE)


def has_cjk(text: str | None) -> bool:
    return bool(text) and _CJK_RUN_RE.search(text) is not None


def _cjk_bigrams(run: str) -> list[str]:
    return [run[i : i + 2] for i in range(len(run) - 1)]


def cjk_document_bigrams(text: str) -> str:
    """Document side, for tests and parity checks: the space-joined bigrams the database trigger
    appends to ``search_vector_cjk_v1`` (``hindsight_cjk_bigrams_v1``: NFKC, CJK runs, bigrams)."""
    normalized = unicodedata.normalize("NFKC", text or "")
    return " ".join(b for run in _CJK_RUN_RE.findall(normalized) for b in _cjk_bigrams(run))


def cjk_query_terms(query_text: str) -> list[str]:
    """Query terms for the CJK-aware full-text column, in first-occurrence order, deduplicated.

    * every CJK run of 2+ characters contributes its character bigrams (a 1-character run has
      no bigram and contributes itself, which only matches a stand-alone 1-character lexeme);
    * every non-CJK word contributes its lower-cased form, and — when it contains ``.`` or
      ``-`` — its alphanumeric parts too, because the ``simple`` parser may keep or split it
      depending on shape (``v0.3.0`` stays whole, ``foo-bar`` yields all three).
    """
    text = unicodedata.normalize("NFKC", query_text or "")
    terms: list[str] = []
    seen: set[str] = set()

    def add(term: str) -> None:
        term = term.strip().lower()
        if term and term not in seen:
            seen.add(term)
            terms.append(term)

    pos = 0
    for match in _CJK_RUN_RE.finditer(text):
        _add_words(text[pos : match.start()], add)
        run = match.group(0)
        if len(run) == 1:
            add(run)
        else:
            for bigram in _cjk_bigrams(run):
                add(bigram)
        pos = match.end()
    _add_words(text[pos:], add)
    return terms


def _add_words(segment: str, add) -> None:
    for match in _WORD_RE.finditer(segment):
        word = match.group(0)
        add(word)
        if "." in word or "-" in word:
            for part in re.split(r"[.\-]+", word):
                add(part)


def alias_phrase_chains(alias: str) -> list[list[str]]:
    """Ordered lexeme chains that spell ``alias`` the way the CJK column stores it.

    A CJK run is stored as consecutive bigram lexemes, so its chain (``东海 海职 职业``) matches
    the run as a phrase; a run of Latin words stays word by word; a dotted or hyphenated word is
    searched whole and as the chain of its parts (the ``simple`` parser may keep or split it).
    """
    text = unicodedata.normalize("NFKC", alias or "")
    chains: list[list[str]] = []
    pos = 0

    def words(segment: str) -> None:
        run: list[str] = []
        for match in _WORD_RE.finditer(segment):
            word = match.group(0).lower()
            if "." in word or "-" in word:
                if run:
                    chains.append(run)
                    run = []
                chains.append([word])
                parts = [p for p in re.split(r"[.\-]+", word) if p]
                if len(parts) > 1:
                    chains.append(parts)
            else:
                run.append(word)
        if run:
            chains.append(run)

    for match in _CJK_RUN_RE.finditer(text):
        words(text[pos : match.start()])
        run = match.group(0)
        chains.append(_cjk_bigrams(run) if len(run) > 1 else [run])
        pos = match.end()
    words(text[pos:])
    return [c for c in chains if c]


def tsquery_phrase(chain: list[str]) -> str:
    """``to_tsquery`` input matching the lexemes of ``chain`` adjacent and in order."""
    quoted = []
    for term in chain:
        safe = term.replace("\\", "\\\\").replace("'", "''")
        quoted.append(f"'{safe}'")
    return "(" + " <-> ".join(quoted) + ")"


def tsquery_or_text(terms: list[str]) -> str:
    """``to_tsquery`` input that ORs the terms, each quoted so punctuation cannot break parsing."""
    quoted = []
    for term in terms:
        safe = term.replace("\\", "\\\\").replace("'", "''")
        quoted.append(f"'{safe}'")
    return " | ".join(quoted)


# --------------------------------------------------------------------------- typed values


@dataclass(frozen=True)
class QueryValue:
    """One typed value found in the query, with the regex that matches its written variants."""

    kind: str  # money / date / version / percent / count / code
    normalized: str
    raw: str
    pattern: str  # PostgreSQL ARE (case-insensitive match operator ~*)
    #: cheap ``strpos`` prefilter evaluated before the regex: every group must have at least one
    #: of its substrings present in the text. Every written variant of the value satisfies it.
    required: tuple[tuple[str, ...], ...] = ()


def _num_alternatives(value: float) -> list[str]:
    """Regex fragments for a number written plainly, with thousands separators or a trailing .0."""
    out = []
    if value == int(value):
        n = int(value)
        out.append(rf"{n}(?:\.0+)?")
        if n >= 1000:
            out.append(f"{n:,}".replace(",", ",?"))
    else:
        text = f"{value:.6f}".rstrip("0").rstrip(".")
        out.append(re.escape(text).replace("\\.", r"\.") + "0*")
    return out


def _leading_digits(amount: float) -> str:
    """The significant leading digits every written form of the amount shares (450000 → "45")."""
    if amount != int(amount):
        return str(int(amount)) if amount >= 1 else ""
    text = str(int(amount)).rstrip("0")
    return text or "0"


def _money_pattern(amount_cny: float) -> str:
    """Variants of an amount: in 元, in 万, in 亿, in k/w shorthand."""
    alts = []
    # The plain amount needs its unit unless it is large enough to be distinctive bare.
    unit = r"\s*(?:元|块|rmb)" if amount_cny < 10000 else r"\s*(?:元|块|rmb)?"
    for n in _num_alternatives(amount_cny):
        alts.append(rf"(?<![\d.,]){n}{unit}(?![\d])")
    if amount_cny >= 1000 and amount_cny % 1000 == 0:
        for n in _num_alternatives(amount_cny / 1000):
            alts.append(rf"(?<![\d.]){n}\s*(?:k|千)(?![a-z\d])")
    if amount_cny >= 1000 and (amount_cny / 1e4) == round(amount_cny / 1e4, 4):
        for n in _num_alternatives(round(amount_cny / 1e4, 4)):
            alts.append(rf"(?<![\d.]){n}\s*(?:万|w)(?![a-z\d])")
    if amount_cny >= 1e6 and (amount_cny / 1e8) == round(amount_cny / 1e8, 6):
        for n in _num_alternatives(round(amount_cny / 1e8, 6)):
            alts.append(rf"(?<![\d.]){n}\s*亿")
    return "(?:" + "|".join(alts) + ")"


def _date_pattern(normalized: str) -> str:
    """``YYYY-MM-DD`` or ``--MM-DD`` → Chinese, ISO, slash and dotted forms (month/day zero-padded or not)."""
    year, month, day = None, None, None
    if normalized.startswith("--"):
        month, day = int(normalized[2:4]), int(normalized[5:7])
    else:
        year, month, day = int(normalized[0:4]), int(normalized[5:7]), int(normalized[8:10])
    m = rf"0?{month}"
    d = rf"0?{day}"
    alts = [
        rf"(?<!\d){m}\s*月\s*{d}\s*(?:日|号)",
        rf"(?<![\d.]){m}[-/.]{d}(?![\d])",
    ]
    if year is not None:
        alts.append(rf"{year}\s*年\s*{m}\s*月\s*{d}")
        alts.append(rf"{year}[-/.]{m}[-/.]{d}(?![\d])")
    return "(?:" + "|".join(alts) + ")"


def _version_pattern(version: str) -> str:
    return rf"(?<![\w.])v?{re.escape(version).replace(chr(92) + '.', chr(92) + '.')}(?![\w]|\.\d)"


_PERCENT_RE = re.compile(r"(?P<num>\d+(?:\.\d+)?)\s*(?:%|％|个百分点|percent)")
# Identifiers / codes that embeddings blur: ASCII tokens mixing letters and digits (gpt-4o, ab12),
# or long digit strings (order numbers, phone numbers).
_CODE_RE = re.compile(r"(?<![\w.])(?=[A-Za-z0-9_\-]*\d)(?=[A-Za-z0-9_\-]*[A-Za-z])[A-Za-z0-9][A-Za-z0-9_\-]{2,}(?![\w])|(?<!\d)\d{5,}(?!\d)")


_MONEY_UNIT_LITERALS = ("元", "块", "rmb", "RMB")
_COUNT_UNIT_LITERALS = ("人", "位", "名", "台", "user", "people")
_PERCENT_LITERALS = ("%", "％", "百分点")


def _date_required(normalized: str) -> tuple[tuple[str, ...], ...]:
    month, day = int(normalized[-5:-3]), int(normalized[-2:])
    month_marks = (f"{month}月", f"{month} 月", f"{month}-", f"{month}/", f"{month}.")
    return ((str(day),), month_marks)


def _money_required(amount: float) -> tuple[tuple[str, ...], ...]:
    lead = _leading_digits(amount)
    if not lead:
        return ()
    if amount < 10000:
        return ((lead,), _MONEY_UNIT_LITERALS)
    return ((lead,),)


def extract_query_values(query_text: str, *, max_values: int = 8) -> list[QueryValue]:
    """Typed values in the query, each with a regex for its written variants (deduplicated)."""
    from ..memories.supersession_rules import _count_values, _date_values, _money_values, _version_values

    text = unicodedata.normalize("NFKC", query_text or "")
    found: list[QueryValue] = []
    seen: set[tuple[str, str]] = set()
    taken: list[tuple[int, int]] = []

    def add(kind: str, normalized: str, raw: str, pattern: str, start: int, required) -> None:
        key = (kind, normalized)
        if key in seen or len(found) >= max_values or not required:
            return
        seen.add(key)
        found.append(QueryValue(kind=kind, normalized=normalized, raw=raw, pattern=pattern, required=required))
        taken.append((start, start + len(raw)))

    def overlaps(start: int, raw: str) -> bool:
        end = start + len(raw)
        return any(a < end and start < b for a, b in taken)

    for norm, raw, start in _date_values(text):
        add("date", norm, raw, _date_pattern(norm), start, _date_required(norm))
    for norm, raw, start in _version_values(text):
        if not overlaps(start, raw):
            add("version", norm, raw, _version_pattern(norm), start, ((norm,),))
    for norm, raw, start in _money_values(text):
        if overlaps(start, raw):
            continue
        currency, amount = norm.split(":", 1)
        if currency != "cny":
            continue
        add("money", norm, raw, _money_pattern(float(amount)), start, _money_required(float(amount)))
    for m in _PERCENT_RE.finditer(text):
        if overlaps(m.start(), m.group(0)):
            continue
        num = float(m.group("num"))
        nums = "|".join(_num_alternatives(num))
        add(
            "percent",
            f"{num:g}%",
            m.group(0),
            rf"(?<![\d.])(?:{nums})\s*(?:%|％|个百分点)",
            m.start(),
            ((m.group("num").split(".")[0],), _PERCENT_LITERALS),
        )
    for norm, raw, start in _count_values(text):
        if overlaps(start, raw):
            continue
        add(
            "count",
            norm,
            raw,
            rf"(?<![\d.]){int(norm)}\s*(?:个人|人|位|名|台|个用户|users?|people)",
            start,
            ((str(int(norm)),), _COUNT_UNIT_LITERALS),
        )
    for m in _CODE_RE.finditer(text):
        if overlaps(m.start(), m.group(0)):
            continue
        code = m.group(0)
        digits = max(re.findall(r"\d+", code), key=len, default="")
        if not digits:  # a name such as "A-B" is not a value; raising here used to drop the whole channel
            continue
        add("code", code.lower(), code, rf"(?<![\w]){re.escape(code)}(?![\w])", m.start(), ((digits,),))
    return found


def value_match_sql(values: list[QueryValue], first_param: int, *, column: str = "text") -> tuple[str, str, list[str]]:
    """SQL for the typed-value arm: (``match_any`` predicate, ``match_count`` expression, params).

    Each value renders as ``CASE WHEN <strpos prefilter> THEN column ~* <regex> ELSE false END``:
    the CASE fixes the evaluation order, so the regex — the expensive part — only runs on rows
    that already contain the value's literal pieces (the planner would otherwise evaluate the
    regex first on every row). Literals and patterns are bind parameters from ``first_param``.
    """
    params: list[str] = []
    cases: list[str] = []
    for value in values:
        groups = []
        for group in value.required:
            ors = []
            for literal in group:
                params.append(literal)
                ors.append(f"strpos({column}, ${first_param + len(params) - 1}) > 0")
            groups.append("(" + " OR ".join(ors) + ")")
        params.append(value.pattern)
        regex_param = f"${first_param + len(params) - 1}"
        prefilter = " AND ".join(groups) if groups else "true"
        cases.append(f"(CASE WHEN {prefilter} THEN {column} ~* {regex_param} ELSE false END)")
    if not cases:
        return "false", "0", []
    match_any = "(" + " OR ".join(cases) + ")"
    match_count = "(" + " + ".join(f"{case}::int" for case in cases) + ")"
    return match_any, match_count, params
