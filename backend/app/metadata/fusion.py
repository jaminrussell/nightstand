"""Turn records from many providers into one list of works.

This module is pure except for `gather_within`, which applies the partial-search budget.
"""

from __future__ import annotations

import asyncio
import hashlib
import html
import logging
import math
import re
import unicodedata
from collections.abc import Coroutine, Iterable, Sequence
from dataclasses import dataclass, field
from html.parser import HTMLParser
from typing import Any

from rapidfuzz import fuzz

from .http_cache import ProviderUnavailable, TaskGroup

log = logging.getLogger(__name__)

SEARCH_BUDGET = 1.5
PENALTY = 0.3

# --------------------------------------------------------------------------- data


@dataclass
class AuthorRef:
    name: str
    apple_id: str | None = None
    openlibrary_id: str | None = None


@dataclass
class SeriesLink:
    name: str
    key: str | None = None  # Open Library series key
    position: str | None = None  # "1", "1.5"; None means unknown, never a guess
    confidence: str = "provider"
    source: str = ""


@dataclass
class Record:
    """One book as one provider describes it."""

    provider: str
    provider_id: str
    title: str
    subtitle: str | None = None
    authors: list[AuthorRef] = field(default_factory=list)
    isbn13: list[str] = field(default_factory=list)
    description: str | None = None
    language: str | None = None
    first_published: int | None = None
    release_date: str | None = None
    cover_url: str | None = None
    rating: float | None = None
    rating_count: int = 0
    readers: int = 0
    genres: list[str] = field(default_factory=list)
    subjects: list[str] = field(default_factory=list)
    series: list[SeriesLink] = field(default_factory=list)
    rank: int = 0
    known_popularity: float = 0.0  # set when the record comes from the local catalogue

    # Derived once, because fusion compares each record many times.
    title_key: str = field(init=False)
    author_key: str = field(init=False)
    kind: str = field(init=False)
    lang: str | None = field(init=False)
    volume: str | None = field(init=False)
    tail: str = field(init=False)

    def __post_init__(self) -> None:
        self.title_key = title_key(self.title)
        self.author_key = author_key(self.authors[0].name) if self.authors else ""
        self.kind = classify(self)
        self.lang = record_language(self)
        self.volume = volume_number(self.title)
        self.tail = distinctive_tail(self.title)


@dataclass
class Work:
    id: str
    title: str
    subtitle: str | None
    title_key: str
    author_key: str
    authors: list[AuthorRef]
    kind: str
    language: str | None
    description: str | None
    first_published: int | None
    release_date: str | None
    cover_url: str | None
    rating: float | None
    rating_count: int
    rating_source: str | None
    popularity: float
    genres: list[str]
    subjects: list[str]
    series: list[SeriesLink]
    identifiers: list[tuple[str, str]]
    rank: float
    records: list[Record]

    @property
    def isbn13(self) -> list[str]:
        return [value for scheme, value in self.identifiers if scheme == "isbn13"]


# --------------------------------------------------------------------------- text keys


def fold(text: str) -> str:
    """NFKD, no accents, casefold, "&" as "and"."""
    decomposed = unicodedata.normalize("NFKD", text)
    plain = "".join(c for c in decomposed if not unicodedata.combining(c))
    return plain.casefold().replace("&", " and ").replace("ß", "ss")


def words(text: str) -> str:
    """Folded text with only letters, digits, and single spaces.

    Latin titles keep `[a-z0-9 ]`. A title with no Latin text keeps its own letters, because
    otherwise all Cyrillic or Greek titles of an author would have the same empty key.
    """
    folded = re.sub(r"['’‘`]", "", fold(text))
    latin = " ".join(re.sub(r"[^a-z0-9]+", " ", folded).split())
    if re.search(r"[a-z]", latin) or not re.search(r"[^\W\d_]", folded):
        return latin
    return " ".join(re.sub(r"[\W_]+", " ", folded).split())


_BRACKETS = re.compile(r"\([^()]*\)|\[[^\[\]]*\]")
_SPLIT = re.compile(r":\s|:$|\s[-–—]\s")
_EDITION = re.compile(
    r"\b(?:\d+(?:st|nd|rd|th)\s+anniversary|anniversary|special|deluxe|collector'?s|"
    r"collectors|expanded|limited|exclusive|illustrated)\s+edition\b",
    re.IGNORECASE,
)


def _head(title: str) -> str:
    bare = _BRACKETS.sub(" ", title)
    return _SPLIT.split(bare, maxsplit=1)[0]


def title_key(title: str) -> str:
    for candidate in (_EDITION.sub(" ", _head(title)), _head(title), title):
        key = re.sub(r"^(?:the|an|a)\s+(?=\S)", "", words(candidate))
        if key:
            return key
    return ""


def full_title_key(title: str) -> str:
    return re.sub(r"^(?:the|an|a)\s+(?=\S)", "", words(title))


_SUFFIXES = {"jr", "sr", "ii", "iii", "iv", "phd", "md"}


def author_key(name: str) -> str:
    """Last name and first initial: "Yarros, Rebecca" and "Rebecca Yarros" give "yarros r"."""
    if "," in name:
        last, _, first = name.partition(",")
        if words(first) not in _SUFFIXES:
            name = f"{first} {last}"
    parts = [p for p in words(name.replace(".", " ")).split() if p not in _SUFFIXES]
    if not parts:
        return ""
    return parts[0] if len(parts) == 1 else f"{parts[-1]} {parts[0][0]}"


def split_authors(names: str) -> list[str]:
    """Apple joins authors: "A, B & C"."""
    parts = re.split(r"\s+&\s+|,\s+(?!(?:jr|sr|ii|iii|iv|phd|md)\b)", names, flags=re.IGNORECASE)
    return [p.strip() for p in parts if p.strip()]


_GENERIC_WORDS = """
a an the of and novel novella book books story thriller romance mystery memoir fantasy series saga
trilogy edition volume vol part number no club pick read reeses oprahs jennas bestseller bestselling
new york times sunday international one two three four five six seven eight nine ten
"""
_GENERIC_TAIL = set(_GENERIC_WORDS.split())


def distinctive_tail(title: str) -> str:
    """The part that `title_key` removes, when it can tell two books apart.

    "Mistborn: The Final Empire" and "Mistborn: The Hero of Ages" have the same `title_key`.
    """
    bare = _EDITION.sub(" ", _BRACKETS.sub(" ", title))
    parts = _SPLIT.split(bare, maxsplit=1)
    if len(parts) < 2:
        return ""
    kept = [w for w in words(parts[1]).split() if w not in _GENERIC_TAIL and not w.isdigit()]
    return " ".join(kept)


_COUNT = "one two three four five six seven eight nine ten"
NUMBER_WORDS = {word: str(i) for i, word in enumerate(_COUNT.split(), start=1)}
_ROMAN = {"i": "1", "ii": "2", "iii": "3", "iv": "4", "v": "5", "vi": "6", "vii": "7", "viii": "8"}
_VOLUME = re.compile(
    r"(?:(?:\b(?:t|no|number)\.?\s*|#\s*)(?=\d)|\b(?:volume|vol|book|part|tome|tom|band|libro|bd)\b\.?\s*)"
    r"(\d+(?:[.,]\d+)?|one|two|three|four|five|six|seven|eight|nine|ten|viii|vii|vi|iv|iii|ii|i|v)"
    r"\b(?!\s*(?:-|–|—|to|&)\s*\d)",
    re.IGNORECASE,
)


def volume_number(title: str) -> str | None:
    match = _VOLUME.search(title)
    if not match:
        return None
    value = match.group(1).lower().replace(",", ".")
    return NUMBER_WORDS.get(value) or _ROMAN.get(value) or value


# --------------------------------------------------------------------------- ISBN


def clean_isbn(value: str) -> str:
    return re.sub(r"[\s‐-―-]+", "", value).upper()


def to_isbn13(value: str) -> str | None:
    """Check an ISBN-10 or ISBN-13 and return the ISBN-13, or None when it is not valid."""
    isbn = clean_isbn(value)
    if re.fullmatch(r"\d{9}[\dX]", isbn):
        total = sum((10 - i) * (10 if c == "X" else int(c)) for i, c in enumerate(isbn))
        return with_check_digit("978" + isbn[:9]) if total % 11 == 0 else None
    if re.fullmatch(r"97[89]\d{10}", isbn):
        return isbn if with_check_digit(isbn[:12]) == isbn else None
    return None


def with_check_digit(first12: str) -> str:
    total = sum(int(c) * (3 if i % 2 else 1) for i, c in enumerate(first12))
    return first12 + str(-total % 10)


def isbn_list(values: Iterable[str]) -> list[str]:
    return list(dict.fromkeys(i for i in (to_isbn13(str(v)) for v in values) if i))


_ISBN_GROUPS = {
    "9780": "en", "9781": "en", "9798": "en", "9782": "fr", "97910": "fr", "9783": "de",
    "9785": "ru", "97884": "es", "97888": "it", "97912": "it", "97890": "nl", "97891": "sv",
    "97887": "da", "97882": "no", "97883": "pl", "97885": "pt", "97880": "cs",
    "978963": "hu", "978951": "fi", "978952": "fi", "978960": "el", "978618": "el",
    "978972": "pt", "978989": "pt", "978607": "es", "978987": "es",
}  # fmt: skip


def isbn_language(isbn: str) -> str | None:
    for length in (6, 5, 4):
        if isbn[:length] in _ISBN_GROUPS:
            return _ISBN_GROUPS[isbn[:length]]
    return None


# --------------------------------------------------------------------------- language and kind

_STOPWORDS = {
    lang: set(text.split())
    for lang, text in {
        "en": "the and of to is her his with that for she he they who from when but are you was",
        "fr": "le la les des et une du est dans pour qui que elle avec sur son ses au aux ne pas",
        "de": "der die das und ist ein eine mit sie den dem von zu nicht auf für sich ihr als auch",
        "es": "el los las y una con para que por su sus se del más pero lo es como ella está",
        "it": "il di che è una per con del della non gli si ma sono suo sua nel alla anche più",
        "pt": "o os as e uma para com que não um do da em seu sua mas ela ele por mais",
        "nl": "de het een en van is dat met voor zijn haar niet op ze hij maar aan ook wordt",
        "sv": "och att det som en är för med på hon han av inte den till ett men har sig",
        "da": "og at det som en er for med på hun han af ikke den til et men har sig",
        "pl": "i w z na się nie że jest do jak ale jego jej to po co za przez dla które",
        "cs": "a se na je že v s do ale jako jeho její by z o pro co když která který",
        "sk": "a sa na je že v s do ale ako jeho jej by z o pre čo keď ktorá ktorý",
        "hu": "a az és egy hogy nem is de meg van volt csak ez akkor mint kell már",
        "fi": "ja on ei että hän se oli mutta kun jossa ovat kuin tai hänen joka",
    }.items()
}
_LANGUAGE_MARKS = [
    ("fr", r"version francaise|edition francaise|french edition|\btome \d|\bt\d+$"),
    ("it", r"edizione|italian edition"),
    ("es", r"edicion|spanish edition|version espanola"),
    ("de", r"german edition|deutsche ausgabe|flammengekusst"),
    ("pt", r"portuguese edition|edicao"),
    ("sv", r"svensk utgava|swedish edition"),
    ("nl", r"dutch edition|nederlandse editie"),
    ("pl", r"polish edition|wydanie"),
]


_LETTERS = {"pl": "ąęłżźś", "cs": "řůě", "sk": "ľĺŕ", "hu": "őű"}


def detect_language(text: str | None) -> str | None:
    """A small stopword detector. It returns None when the text is too short to be sure, and
    "und" when the text is not English but the language is not clear."""
    if not text:
        return None
    script = _script(text)
    if script:
        return script
    tokens = re.findall(r"[^\W\d_]+", re.sub(r"<[^>]+>", " ", text).casefold())[:400]
    if len(tokens) < 8:
        return None
    scores = {lang: sum(t in common for t in tokens) for lang, common in _STOPWORDS.items()}
    best, second = sorted(scores.items(), key=lambda kv: -kv[1])[:2]
    if best[1] >= 3 and best[1] / len(tokens) >= 0.08 and best[1] > second[1]:
        return best[0]
    if len(tokens) >= 25 and scores["en"] / len(tokens) < 0.05:
        joined = "".join(tokens)
        marked = {lang: sum(joined.count(c) for c in own) for lang, own in _LETTERS.items()}
        likely = max(marked, key=lambda lang: marked[lang])
        return likely if marked[likely] >= 3 else "und"
    return None


def _script(text: str) -> str | None:
    letters = [c for c in text if c.isalpha()]
    if not letters:
        return None
    for lang, low, high in (
        ("ru", 0x400, 0x52F), ("el", 0x370, 0x3FF), ("he", 0x590, 0x5FF), ("ar", 0x600, 0x6FF),
        ("ja", 0x3040, 0x30FF), ("zh", 0x4E00, 0x9FFF), ("ko", 0xAC00, 0xD7AF),
    ):  # fmt: skip
        if sum(low <= ord(c) <= high for c in letters) > len(letters) * 0.4:
            return lang
    return None


def record_language(record: Record) -> str | None:
    # Open Library can list English editions under a title in the original script.
    script = _script(record.title)
    if script or record.language:
        return script or record.language
    title = fold(f"{record.title} {record.subtitle or ''}")
    marked = next((lang for lang, mark in _LANGUAGE_MARKS if re.search(mark, title)), None)
    from_isbn = isbn_language(record.isbn13[0]) if len(record.isbn13) == 1 else None
    return marked or detect_language(record.description) or from_isbn


_COMPANION = re.compile(
    r"\bstudy guide\b|^summary\b.*\b(?:of|by|and analysis)\b|\bsummary (?:of|and analysis)\b|"
    r"\banalysis of\b|\bsupersummary\b|\bsparknotes?\b|\bcliffs ?notes\b|\bconversation starters\b|"
    r"\btrivia\b|\bunofficial\b|\bcolou?ring book\b|\btarot(?: deck| cards)?$|\bpen loop\b|"
    r"\bday ?planner\b|\b\d+ month\b.*\b(?:planner|calendar)\b|\b(?:wall|engagement) calendar\b|"
    r"\bguided journal\b|\bcompanion (?:guide|book|to)\b|\breading guide\b|\bresumen\b|"
    r"\bzusammenfassung\b|\bquiz book\b"
)
_COLLECTION = re.compile(
    r"\bbox(?:ed)? ?set\b|\bcollection set\b|\bbooks? collection\b|\bcollection \d+ books\b|"
    r"\bset of \d+\b|\b\d+ books?\b.*\b(?:set|collection|bundle|series)\b|\b\d+ ?book (?:set|bundle|"
    r"collection|box)\b|\bcomplete (?:\w+ ){0,4}(?:series|trilogy|saga|collection)\b|\bomnibus\b|"
    r"\b(?:book|ebook|series|trilogy|novel) bundle\b|\bbooks? \d+ (?:to|and|through|\d+)\b|"
    r"\b(?:trilogy|series|saga|duology) (?:box|collection|set)\b|\bcolecao\b|\bcoffret\b"
)
_GRAPHIC = re.compile(
    r"\bgraphic novel\b|\bmanga\b|\broman graphique\b|\bbande dessinee\b|\bcomic book\b"
)
_COMPANION_AUTHORS = re.compile(
    r"supersummary|sparknotes|cliffsnotes|bookrags|instaread|paperblanks|turbo learning|"
    r"turbo academia|readtrepreneur"
)
_PLACEHOLDER = re.compile(
    r"^untitled\b|\btitle (?:tbd|tba|to be (?:announced|determined))\b|^tb[ad]$|\buntitled$"
)


def classify(record: Record) -> str:
    """Use the full title, because `title_key` removes the words that matter here."""
    text = words(f"{record.title} {record.subtitle or ''}")
    makers = words(" ".join(a.name for a in record.authors))
    if _COMPANION.search(text) or _COMPANION_AUTHORS.search(makers):
        return "companion"
    if _COLLECTION.search(text) or "book_set" in record.subjects:
        return "collection"
    labels = {words(g) for g in record.genres}
    if _GRAPHIC.search(text) or labels & {"comics and graphic novels", "manga", "graphic novels"}:
        return "graphic"
    return "book"


def is_placeholder(title: str) -> bool:
    return bool(_PLACEHOLDER.search(words(title)))


def is_foreign(language: str | None, languages: Sequence[str]) -> bool:
    return language is not None and language not in languages


# --------------------------------------------------------------------------- description

_ALLOWED = {"p", "br", "b", "i", "em", "strong"}
_DROPPED = {"script", "style", "iframe", "object", "template", "noscript", "title", "svg"}
_BLOCKS = {"div", "li", "h1", "h2", "h3", "h4", "h5", "h6", "blockquote", "tr"}


class _Sanitizer(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.out: list[str] = []
        self.open: list[str] = []
        self.skip = 0

    def handle_starttag(self, tag: str, attrs: Any) -> None:
        if tag in _DROPPED:
            self.skip += 1
        elif self.skip:
            return
        elif tag == "br" or tag in _BLOCKS:
            self.out.append("<br>")
        elif tag in _ALLOWED:
            if tag == "p" and "p" in self.open:
                self.handle_endtag("p")
            self.out.append(f"<{tag}>")
            self.open.append(tag)

    def handle_startendtag(self, tag: str, attrs: Any) -> None:
        if tag == "br" and not self.skip:
            self.out.append("<br>")

    def handle_endtag(self, tag: str) -> None:
        if tag in _DROPPED:
            self.skip = max(0, self.skip - 1)
        elif not self.skip and tag in self.open:
            while self.open:
                top = self.open.pop()
                self.out.append(f"</{top}>")
                if top == tag:
                    break

    def handle_data(self, data: str) -> None:
        if not self.skip:
            self.out.append(html.escape(data, quote=False))


def sanitize_description(text: str | None) -> str | None:
    """Keep only `p, br, b, i, em, strong`, with no attributes and with balanced tags."""
    if not text or not text.strip():
        return None
    if not re.search(r"<\s*/?\s*[a-zA-Z]", text):
        text = html.unescape(text).replace("<", "&lt;").replace("\r\n", "\n").strip()
        text = "".join(
            "<p>" + block.strip().replace("\n", "<br>") + "</p>"
            for block in re.split(r"\n\s*\n", text)
            if block.strip()
        )
    parser = _Sanitizer()
    parser.feed(text)
    parser.close()
    parser.out += [f"</{tag}>" for tag in reversed(parser.open)]
    result = re.sub(r"(?:\s*<br>\s*){3,}", "<br><br>", "".join(parser.out))
    result = re.sub(r"<(p|b|i|em|strong)>(?:\s|<br>)*</\1>", "", result)
    result = re.sub(r"^(?:\s|<br>)+|(?:\s|<br>)+$", "", result)
    return result or None


def plain_text(description: str | None) -> str:
    text = re.sub(r"<br>|</p>", " ", description or "")
    return " ".join(html.unescape(re.sub(r"<[^>]+>", "", text)).split())


# --------------------------------------------------------------------------- fusion


def _numbers(key: str) -> set[str]:
    return {t for t in key.split() if t.isdigit()}


def _compatible(a: Record, b: Record) -> bool:
    """False when the two can never be one work, whatever else matches."""
    if a.kind != b.kind or (a.lang or "en") != (b.lang or "en"):
        return False
    if a.volume and b.volume and a.volume != b.volume:
        return False
    for x in a.series:
        for y in b.series:
            same = x.key == y.key if x.key and y.key else words(x.name) == words(y.name)
            if same and x.position and y.position and x.position != y.position:
                return False
    return True


def _different_tails(a: Record, b: Record) -> bool:
    return bool(a.tail and b.tail) and fuzz.token_set_ratio(a.tail, b.tail) < 60


def _author_similarity(a: Record, b: Record) -> float:
    if not a.authors or not b.authors:
        return 0.0
    return max(
        fuzz.token_sort_ratio(words(x.name), words(y.name)) for x in a.authors for y in b.authors
    )


def same_work(a: Record, b: Record) -> bool:
    if a.provider == b.provider and a.provider_id == b.provider_id:
        return True
    if not a.title_key or not b.title_key or not _compatible(a, b):
        return False
    if set(a.isbn13) & set(b.isbn13) and fuzz.ratio(a.title_key, b.title_key) >= 80:
        return True
    if _different_tails(a, b):
        return False
    if a.title_key == b.title_key and a.author_key and a.author_key == b.author_key:
        return True
    return (
        _numbers(a.title_key) == _numbers(b.title_key)
        and fuzz.ratio(a.title_key, b.title_key) >= 92
        and _author_similarity(a, b) >= 85
    )


def work_id(title: str, author: str, *variant: str) -> str:
    """`title` and `author` are keys. `variant` separates a translation or a graphic novel,
    whose keys are often the same as those of the original novel."""
    raw = "|".join([title, author, *(v for v in variant if v)])
    return "w_" + hashlib.sha256(raw.encode()).hexdigest()[:16]


def variant_of(kind: str, language: str | None, volume: str | None = None) -> list[str]:
    out = [] if kind == "book" else [kind]
    if language and language != "en":
        out.append(language)
    if volume and kind != "book":
        out.append(f"v{volume}")
    return out


def fuse(records: Iterable[Record]) -> list[Work]:
    """Group the records into works. The order of the result follows the provider rank."""
    groups: list[list[Record]] = []
    ordered = sorted(records, key=lambda r: (-popularity([r]), r.rank))
    for record in ordered:
        if not record.title.strip():
            continue
        best: list[Record] | None = None
        for group in groups:
            # Every pair must be compatible, so that one vague record cannot join two books.
            if any(same_work(record, m) for m in group) and all(
                _compatible(record, m) and not _different_tails(record, m) for m in group
            ):
                best = group
                break
        if best is None:
            groups.append([record])
        else:
            best.append(record)

    named = {g[0].title_key for g in groups if g[0].authors}
    groups = [g for g in groups if g[0].authors or g[0].title_key not in named]
    works = [_merge(g) for g in groups]
    seen: set[str] = set()
    for work in works:
        if work.id in seen:
            first = work.records[0]
            extra = first.tail or first.volume or f"{first.provider}:{first.provider_id}"
            work.id = work_id(
                work.title_key, work.author_key, *variant_of(work.kind, work.language), extra
            )
        seen.add(work.id)
    works.sort(key=lambda w: w.rank)
    return works


COVER_ORDER = ("apple", "openlibrary", "google", "hardcover")
DESCRIPTION_ORDER = ("apple", "google", "openlibrary", "hardcover", "standardebooks")
SERIES_ORDER = ("hardcover", "openlibrary")
TITLE_ORDER = ("apple", "hardcover", "openlibrary", "google", "standardebooks", "gutenberg")


def _prefer(records: list[Record], order: Sequence[str], attribute: str) -> Any:
    def place(record: Record) -> int:
        return order.index(record.provider) if record.provider in order else len(order)

    for record in sorted(records, key=place):  # stable, so popularity breaks ties
        value = getattr(record, attribute)
        if value:
            return value
    return None


def _merge(records: list[Record]) -> Work:
    from .series import best_series, strip_series  # series.py needs the types above

    first = records[0]
    lang = next((r.lang for r in records if r.lang), None)
    title = strip_series(_prefer(records, TITLE_ORDER, "title"))
    rated = max(records, key=lambda r: r.rating_count if r.rating else -1)
    ol_years = [r.first_published for r in records if r.provider == "openlibrary"]
    years = [y for y in ol_years if y] or [r.first_published for r in records if r.first_published]

    credited = sorted((r for r in records if r.authors), key=lambda r: r.provider != "apple")
    authors = [AuthorRef(**vars(a)) for a in credited[0].authors] if credited else []
    for ref in (a for r in credited[1:] for a in r.authors):
        known = next((a for a in authors if author_key(a.name) == author_key(ref.name)), None)
        if known is not None:
            known.apple_id = known.apple_id or ref.apple_id
            known.openlibrary_id = known.openlibrary_id or ref.openlibrary_id

    isbns = list(dict.fromkeys(i for r in records for i in r.isbn13))
    own = [i for i in isbns if isbn_language(i) == (lang or "en")]
    identifiers = [("isbn13", i) for i in (own or isbns)[:40]]
    identifiers += [
        (r.provider, r.provider_id)
        for r in records
        if r.provider in ("apple", "openlibrary", "google", "hardcover", "gutenberg")
    ]
    merged_title_key = title_key(title) or first.title_key
    volume = next((r.volume for r in records if r.volume), None)
    return Work(
        id=work_id(merged_title_key, first.author_key, *variant_of(first.kind, lang, volume)),
        title=title,
        subtitle=_prefer(records, TITLE_ORDER, "subtitle"),
        title_key=merged_title_key,
        author_key=first.author_key,
        authors=authors,
        kind=first.kind,
        language=lang,
        description=sanitize_description(_prefer(records, DESCRIPTION_ORDER, "description")),
        first_published=min(years) if years else None,
        release_date=_prefer(records, TITLE_ORDER, "release_date"),
        cover_url=_prefer(records, COVER_ORDER, "cover_url"),
        rating=rated.rating if rated.rating_count else None,
        rating_count=rated.rating_count,
        rating_source=rated.provider if rated.rating and rated.rating_count else None,
        popularity=popularity(records),
        genres=list(dict.fromkeys(g for r in records for g in r.genres))[:12],
        subjects=list(dict.fromkeys(s for r in records for s in r.subjects))[:40],
        series=best_series(records),
        identifiers=list(dict.fromkeys(identifiers)),
        rank=min(r.rank for r in records),
        records=records,
    )


# --------------------------------------------------------------------------- ranking


def popularity(records: Iterable[Record]) -> float:
    """0..1, from the logarithm of ratings plus readers."""
    best = 0.0
    for r in records:
        count = (r.rating_count or 0) + (r.readers or 0) / 4
        best = max(best, r.known_popularity, math.log1p(count) / math.log(50_000))
    return round(min(1.0, best), 4)


def text_match(query: str, title: str, authors: Sequence[str], scope: str = "all") -> float:
    """0..1. `scope` is `all`, `title`, or `author`."""
    q = words(query)
    if not q:
        return 0.0
    q = re.sub(r"^(?:the|an|a)\s+(?=\S)", "", q)
    whole, names = full_title_key(title), [words(a) for a in authors]
    scores = [0.0]
    if scope in ("all", "title"):
        scores += [fuzz.ratio(q, title_key(title)), 0.95 * fuzz.token_set_ratio(q, whole)]
        if whole.startswith(q):
            scores.append(96)
    if scope in ("all", "author"):
        scores += [fuzz.token_sort_ratio(q, n) for n in names]
        scores += [92 for n in names if q in n.split()]
    if scope == "all":
        scores += [0.97 * fuzz.token_sort_ratio(q, f"{title_key(title)} {n}") for n in names]
    return max(scores) / 100


def work_match(query: str, work: Work, scope: str = "all") -> float:
    if scope == "series":
        return text_match(query, work.title, [s.name for s in work.series], "author")
    return text_match(query, work.title, [a.name for a in work.authors], scope)


def rank_works(
    works: list[Work], query: str, languages: Sequence[str] = ("en",), scope: str = "all"
) -> list[Work]:
    asked = words(query)
    wants_variant = bool(
        _COMPANION.search(asked) or _COLLECTION.search(asked) or _GRAPHIC.search(asked)
    )

    def score(work: Work) -> float:
        value = (
            0.55 * work_match(query, work, scope)
            + 0.25 * work.popularity
            + 0.15 * max(0.0, 1 - work.rank / 25)
            + 0.05 * bool(work.cover_url)
        )
        low = (work.kind in ("collection", "companion") and not wants_variant) or is_foreign(
            work.language, languages
        )
        return value * PENALTY if low or is_placeholder(work.title) else value

    return sorted(works, key=lambda w: -score(w))


# --------------------------------------------------------------------------- query

_FORMAT_WORDS = re.compile(r"\b(?:epub|kepub|e-?books?|kindle|mobi|azw3?|pdf)\b", re.IGNORECASE)


def normalize_query(query: str) -> str:
    text = " ".join(unicodedata.normalize("NFKC", query).split())[:200]
    without = " ".join(_FORMAT_WORDS.sub(" ", text).split())
    return without or text


async def gather_within(
    calls: dict[str, Coroutine[Any, Any, list[Record]]], budget: float, tasks: TaskGroup
) -> tuple[dict[str, list[Record]], dict[str, asyncio.Task[list[Record]]], set[str]]:
    """Run provider calls in parallel. Return (answers, still running, failed) after `budget`.

    Late calls continue in `tasks`, so the next identical search finds them in the cache.
    """
    running = {name: tasks.spawn(call, name=f"search:{name}") for name, call in calls.items()}
    if running:
        await asyncio.wait(running.values(), timeout=budget)
    answers: dict[str, list[Record]] = {}
    failed: set[str] = set()
    late: dict[str, asyncio.Task[list[Record]]] = {}
    for name, task in running.items():
        if not task.done():
            late[name] = task
        elif task.cancelled() or (error := task.exception()) is not None:
            if not task.cancelled() and not isinstance(error, ProviderUnavailable):
                log.error("provider %s returned an answer we cannot read", name, exc_info=error)
            failed.add(name)
        else:
            answers[name] = task.result()
    return answers, late, failed
