"""Series data: provider fields first, then a title pattern marked "inferred"."""

from __future__ import annotations

import hashlib
import re
from collections.abc import Iterable, Sequence
from decimal import Decimal, InvalidOperation
from typing import TYPE_CHECKING, Any

from .fusion import NUMBER_WORDS, SERIES_ORDER, SeriesLink, words

if TYPE_CHECKING:
    from .fusion import Record

_NUM = r"(\d{1,3}(?:[.,]\d{1,2})?)"
_NUM_OR_WORD = rf"(?:{_NUM}|({'|'.join(NUMBER_WORDS)}))"
_NAME = r"([^()\[\]#:]*?[^()\[\]#:,\s])"

# Each pattern names the series and the position. (name group, number group, word group)
_PATTERNS: list[tuple[re.Pattern[str], bool]] = [
    # (The Empyrean, #1)   (The Empyrean Book 1)   [Dune, Vol. 2]
    (
        re.compile(
            rf"[(\[]\s*{_NAME}(?:\s*[—–-]\s*|\s*,?\s+)(?:#|(?:book|bk\.?|vol(?:ume)?\.?|no\.?)\s*#?)\s*"
            rf"{_NUM_OR_WORD}\s*[)\]]",
            re.IGNORECASE,
        ),
        False,
    ),
    # Rebel - The Renegades #3    Whitney, My Love: Westmoreland #2
    (re.compile(rf"(?:\s[-–—]\s|:\s+){_NAME}\s*,?\s+#\s*{_NUM_OR_WORD}\s*$", re.IGNORECASE), False),
    # Kingdom of Ash: Throne of Glass Book 7
    (
        re.compile(rf"(?:\s[-–—]\s|:\s+){_NAME}\s*,?\s+book\s+{_NUM_OR_WORD}\s*$", re.IGNORECASE),
        False,
    ),
    # Book 2 of The Empyrean    Book Two in the Empyrean series
    (
        re.compile(
            rf"[(\[:–—-]?\s*\bbook\s+{_NUM_OR_WORD}\s+(?:of|in)\s+{_NAME}"
            r"(?:\s+(?:series|trilogy|saga))?\s*[)\]]?\s*$",
            re.IGNORECASE,
        ),
        True,
    ),
]
_RANGE = re.compile(r"\d\s*(?:-|–|—|to|&)\s*\d")


def parse_position(value: Any) -> Decimal | None:
    """Accept "1", "1.5", 2, and "2,5". A range such as "1-3" is not a position."""
    if value is None:
        return None
    try:
        number = Decimal(str(value).strip().replace(",", "."))
    except InvalidOperation:
        return None
    return number if number.is_finite() and 0 <= number < 1000 else None


def format_position(value: Any) -> str | None:
    """The string form for the API: 1.0 is "1", and 1.5 is "1.5"."""
    number = parse_position(value)
    if number is None:
        return None
    text = format(number.quantize(Decimal("0.01")), "f").rstrip("0").rstrip(".")
    return text or "0"


def position_order(value: Any) -> tuple[int, Decimal]:
    """Sort key: known positions as decimals, then unknown positions."""
    number = parse_position(value)
    return (1, Decimal(0)) if number is None else (0, number)


def clean_series_name(name: str) -> str:
    name = re.sub(r"\s+(?:series|trilogy|saga)$", "", " ".join(name.split()), flags=re.IGNORECASE)
    return name.strip(" ,;:-–—")


def series_name_key(name: str) -> str:
    return re.sub(r"^(?:the|an|a)\s+(?=\S)", "", words(clean_series_name(name)))


def series_id(openlibrary_key: str | None, name: str, author_key: str = "") -> str:
    raw = openlibrary_key or f"{series_name_key(name)}|{author_key}"
    return "s_" + hashlib.sha256(raw.encode()).hexdigest()[:16]


def _match(title: str) -> tuple[re.Match[str], str, str] | None:
    if _RANGE.search(title):
        return None
    for pattern, number_first in _PATTERNS:
        match = pattern.search(title)
        if not match:
            continue
        groups = match.groups()
        digits, word, name = groups if number_first else (groups[1], groups[2], groups[0])
        name = clean_series_name(name)
        if name and re.search(r"[^\W\d_]", name):
            return match, name, digits or NUMBER_WORDS[word.lower()]
    return None


def infer_series(title: str) -> SeriesLink | None:
    """Read a series from a title such as `Iron Flame (The Empyrean, #2)`."""
    found = _match(title)
    if found is None:
        return None
    _, name, number = found
    return SeriesLink(name, position=format_position(number), confidence="inferred", source="title")


def strip_series(title: str) -> str:
    """The title without its series suffix."""
    found = _match(title)
    if found is None:
        return title.strip()
    match = found[0]
    rest = f"{title[: match.start()]} {title[match.end() :]}"
    rest = " ".join(rest.split()).strip(" ,;:-–—")
    return rest or title.strip()


def openlibrary_series(doc: dict[str, Any]) -> list[SeriesLink]:
    """Join the three parallel arrays. When their lengths differ, positions cannot be trusted."""
    names, keys = doc.get("series_name") or [], doc.get("series_key") or []
    positions = doc.get("series_position") or []
    aligned = len(positions) == len(names)
    return [
        SeriesLink(
            name=name,
            key=str(keys[i]).rsplit("/", 1)[-1] if i < len(keys) else None,
            position=format_position(positions[i]) if aligned else None,
            source="openlibrary",
        )
        for i, name in enumerate(names)
        if name
    ]


def best_series(records: Sequence[Record]) -> list[SeriesLink]:
    """Hardcover, then Open Library, then the title pattern."""
    chosen: list[SeriesLink] = []
    for provider in SERIES_ORDER:
        for link in (s for r in records if r.provider == provider for s in r.series):
            known = _find(chosen, link)
            if known is None:
                chosen.append(SeriesLink(**vars(link)))
            else:
                known.key = known.key or link.key
                known.position = known.position or link.position
    if chosen:
        # A title can supply a position that the provider does not have.
        for guess in _guesses(records):
            known = _find(chosen, guess)
            if known is not None and known.position is None:
                known.position, known.confidence = guess.position, "inferred"
        return chosen
    return _guesses(records)[:1]


def _guesses(records: Iterable[Record]) -> list[SeriesLink]:
    texts = (t for r in records for t in (r.title, r.subtitle) if t)
    return [link for link in map(infer_series, texts) if link]


def _find(links: Iterable[SeriesLink], wanted: SeriesLink) -> SeriesLink | None:
    for link in links:
        if link.key and link.key == wanted.key:
            return link
        if series_name_key(link.name) == series_name_key(wanted.name):
            return link
    return None
