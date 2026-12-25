"""Gates, score, and identity check for candidates (sections 3.2 and 3.5).

Every function here is pure. A rejected candidate always has a reason that a person can read.
"""

from __future__ import annotations

import html
import re
from collections.abc import Sequence
from dataclasses import dataclass, replace

from rapidfuzz import fuzz

from app.metadata.fusion import (
    author_key,
    distinctive_tail,
    fold,
    full_title_key,
    title_key,
    volume_number,
    words,
)

from .base import MAX_FILE_BYTES, MIN_FILE_BYTES, BookInfo, Candidate, Wanted

AUTO_PICK = 80
MIN_TITLE = 70
MIN_AUTHOR = 80
IDENTITY_TITLE = 60
IDENTITY_AUTHOR = 70
PENALTY = 30
UNSURE_TITLE = 72.0  # visible to the user, but never picked automatically

TRUST = {"gutenberg": 10, "standardebooks": 10, "shelfmark": 7, "prowlarr": 6}

_LANGUAGES = {
    "en": "english eng", "fr": "french fre fra francais", "de": "german ger deu deutsch",
    "es": "spanish spa espanol", "it": "italian ita italiano", "nl": "dutch dut nld nederlands",
    "pt": "portuguese por portugues", "pl": "polish pol polski", "ru": "russian rus",
    "sv": "swedish swe svenska", "da": "danish dan dansk", "no": "norwegian nor norsk",
    "fi": "finnish fin suomi", "cs": "czech cze ces", "hu": "hungarian hun magyar",
    "tr": "turkish tur", "zh": "chinese chi zho", "ja": "japanese jpn", "ko": "korean kor",
    "ar": "arabic ara", "la": "latin lat", "el": "greek gre ell", "ro": "romanian rum ron",
    "uk": "ukrainian ukr",
}  # fmt: skip
_LANGUAGE_CODES = {name: code for code, names in _LANGUAGES.items() for name in names.split()}
LANGUAGE_NAMES = {code: names.split()[0].capitalize() for code, names in _LANGUAGES.items()}
_NAMES = "|".join(n for n in _LANGUAGE_CODES if len(n) > 3)
_MARKED_LANGUAGE = re.compile(
    rf"\b({_NAMES})\s+(?:edition|version|translation|ausgabe)\b|[(\[]\s*({_NAMES})\s*[)\]]"
)
_LOCAL_MARKS = (
    ("fr", re.compile(r"\b(?:edition|version) francaise\b")),
    ("de", re.compile(r"\bdeutsche (?:ausgabe|edition)\b")),
    ("es", re.compile(r"\b(?:edicion|version) (?:en )?espanola?\b")),
    ("it", re.compile(r"\bedizione italiana\b")),
)

_AUDIO = re.compile(r"\b(?:audio ?books?|m4b|mp3|aax|aac|flac|audible)\b", re.IGNORECASE)
_AUDIO_WORDS = re.compile(r"\b(?:unabridged|narrated)\b", re.IGNORECASE)  # possible in a real title

# Each kind of trap, with the warning that the UI puts in words.
_TRAPS = {
    "sample": re.compile(
        r"\b(?:summary|summaries|sample|sampler|excerpt|extract|preview|sparknotes|study guide|"
        r"cliffs ?notes|supersummary)\b"
    ),
    "box_set": re.compile(
        r"\bbox(?:ed)? ?sets?\b|\bomnibus\b|\bbundle\b|\bbooks? \d+ ?(?:to|and|through|-) ?\d+\b|"
        r"\bbooks? \d+ \d+\b|\b\d+ ?books?\b.*\b(?:set|collection|bundle|series)\b|"
        r"\bcomplete (?:\w+ ){0,4}(?:series|trilogy|saga|collection)\b|"
        r"\b(?:trilogy|series|saga|duology) (?:box|collection|set)\b"
    ),
    "graphic": re.compile(r"\bgraphic novels?\b|\bmanga\b|\bcomic book\b|\bcomics\b"),
}


@dataclass(frozen=True)
class Verdict:
    candidate: Candidate
    rejected_reason: str | None

    @property
    def accepted(self) -> bool:
        return self.rejected_reason is None


# -- Normal forms ------------------------------------------------------------------------------


def language_code(value: str | None) -> str | None:
    """ "English", "eng", and "en-US" all give "en". Unknown text gives None."""
    if not value:
        return None
    text = words(re.split(r"[-_;,/]", value.strip(), maxsplit=1)[0])
    if text in _LANGUAGES:
        return text
    if text in _LANGUAGE_CODES:
        return _LANGUAGE_CODES[text]
    # A real code that is not in our table is still a known language, except "undetermined".
    return text if re.fullmatch(r"[a-z]{2,3}", text) and text not in ("und", "mul", "unk") else None


def language_name(code: str) -> str:
    return LANGUAGE_NAMES.get(code, code)


def marked_language(title: str) -> str | None:
    """ "Fourth Wing (German Edition)" gives "de"."""
    text = fold(title)
    match = _MARKED_LANGUAGE.search(text)
    if match:
        return _LANGUAGE_CODES[match[1] or match[2]]
    return next((code for code, mark in _LOCAL_MARKS if mark.search(text)), None)


def book_format(value: str | None) -> str | None:
    """ "epub", "kepub", or None for everything else."""
    tokens = set(re.findall(r"[a-z0-9]+", (value or "").casefold()))
    if "kepub" in tokens:
        return "kepub"
    return "epub" if tokens & {"epub", "epub2", "epub3"} else None


# -- Similarity --------------------------------------------------------------------------------


_TAIL_NOISE = re.compile(
    r"\s*(?:\(?\s*\.?(?:k?epub|ebook|e-book|retail)\s*\)?|\[[^\]]*(?:epub|ebook|retail)[^\]]*\])\s*$",
    re.IGNORECASE,
)
_REQ_PREFIX = re.compile(r"^\s*\[?REQ\]?\s*", re.IGNORECASE)
_ISBN_TAIL = re.compile(r"\s+\b(?:97[89]\d{10}|\d{9}[0-9Xx])\b.*$")


def _tidy(title: str) -> str:
    """Clean release artifacts (HTML entities, REQ prefixes, ISBN/format tails, old semicolons)."""
    text = html.unescape(title).replace("_", " ")
    text = _REQ_PREFIX.sub("", text)
    text = _ISBN_TAIL.sub("", text)
    for _ in range(3):
        next_text = _TAIL_NOISE.sub("", text)
        if next_text == text:
            break
        text = next_text
    return re.sub(r"\s*[;:]\s*", ": ", text).strip(" :,-")


def _authors(names: str | None) -> list[str]:
    """Every way to read an author line: "Le Guin, Ursula K." and "T. Pratchett, N. Gaiman"."""
    result: list[str] = []
    for part in re.split(r"\s*[;&/]\s*|\s+(?:and|with)\s+", names or ""):
        if part.strip():
            result.append(part.strip())
            if "," in part:
                pieces = [p.strip() for p in part.split(",")]
                result += [p for p in pieces if " " in p]
    return result


def _one_author(a: str, b: str) -> float:
    names = fuzz.token_sort_ratio(words(a), words(b))
    keys = author_key(a), author_key(b)
    if keys[0] != keys[1] or not keys[0]:
        lasts = [key.split(" ")[0] for key in keys]
        # A shared first name is not enough: Rebecca Ross is not Rebecca Yarros.
        return names if names >= 95 or fuzz.ratio(*lasts) >= 80 else min(names, 60.0)
    # Same last name and initial. "S. J. Maas" is "Sarah J. Maas", but Susan King is not Stephen.
    firsts = [_first_name(a), _first_name(b)]
    spelled_out = all(len(first) > 2 for first in firsts)
    return min(names, 70.0) if spelled_out and fuzz.ratio(*firsts) < 50 else 100.0


def _first_name(name: str) -> str:
    if "," in name:
        name = name.partition(",")[2]
    return (words(name.replace(".", " ")).split() or [""])[0]


def author_similarity(a: str | None, b: str | None) -> float | None:
    """The best match of any two authors, or None when one side is not known."""
    left, right = _authors(a), _authors(b)
    if not left or not right:
        return None
    return max(_one_author(x, y) for x in left for y in right)


def _strip_series(seen: str, series_name: str | None) -> str:
    """Strip a leading or trailing series name (with optional `#2` / `Series 3.` / `(03)`)."""
    if not series_name:
        return seen
    series_words = words(series_name)
    if not series_words:
        return seen
    pattern = r"\s+".join(re.escape(w) for w in series_words.split())
    num = r"(?:\s*(?:series|book|vol(?:ume)?|part|#)?\s*#?\s*\d+(?:\.\d+)?[.:)]?)?"
    cleaned = re.sub(rf"^\s*{pattern}{num}\s*[-–—:,|.]?\s*", "", fold(seen))
    cleaned = re.sub(rf"\s*[-–—:,|.]?\s*{pattern}{num}\s*$", "", cleaned)
    return cleaned.strip(" :-,") or seen


def title_similarity(wanted: Wanted, title: str) -> float:
    """0 to 100. The order of a release name such as "Author - Series 01 - Title" is unknown."""
    goal = _tidy(f"{wanted.title}: {wanted.subtitle}" if wanted.subtitle else wanted.title)
    seen = _tidy(title)
    volume, other = volume_number(goal), volume_number(seen)
    if volume and other and volume != other:
        return min(_plain_similarity(goal, seen), 50.0)

    best = _plain_similarity(goal, seen)
    stripped = _strip_series(seen, wanted.series_name)
    if stripped != seen:
        best = max(best, _plain_similarity(goal, stripped))

    goal_tail, seen_tail = distinctive_tail(goal), distinctive_tail(seen)
    if goal_tail and seen_tail and fuzz.token_set_ratio(goal_tail, seen_tail) < 60:
        # "Mistborn: The Final Empire" is not "Mistborn: The Hero of Ages".
        best = min(best, UNSURE_TITLE)

    parts = [p for p in re.split(r"\s+[-–—|]\s+|\s+by\s+", seen) if p.strip()]
    series_key = words(wanted.series_name or "")
    if len(parts) > 1:
        filtered = [
            p
            for p in parts
            if (author_similarity(wanted.author, p) or 0) < 85
            and (not series_key or fuzz.ratio(series_key, title_key(p)) < 85)
        ] or parts
        best = max(_part_similarity(wanted, goal, filtered), min(best, UNSURE_TITLE))

    # Comma-delimited release names such as "Title, Series (03) by Author" (outside subtitles).
    head = seen.partition(": ")[0]
    if best < 90.0 and ", " in head:
        comma_parts = [p for p in re.split(r",\s+|\s+by\s+", head) if p.strip()]
        if len(comma_parts) > 1:
            comma_filtered = [
                p
                for p in comma_parts
                if (author_similarity(wanted.author, p) or 0) < 85
                and (not series_key or fuzz.ratio(series_key, title_key(p)) < 85)
            ] or comma_parts
            best = max(best, _part_similarity(wanted, goal, comma_filtered))

    # LibGen/IRC/Prowlarr frequently prepend an unknown series name without a delimiter,
    # e.g. "Once Upon a Broken Heart A Curse for True Love". Match when the full multi-word
    # wanted title appears verbatim as whole words and no volume conflict exists.
    goal_key = title_key(goal)
    seen_key = title_key(seen)
    if (
        best < 90.0
        and len(goal_key) >= 12
        and len(goal_key.split()) >= 3
        and re.search(rf"(?:^|\s){re.escape(goal_key)}(?:\s|$)", seen_key)
    ):
        best = max(best, 92.0)
    return best


def _plain_similarity(goal: str, seen: str) -> float:
    return max(
        fuzz.ratio(title_key(goal), title_key(seen)),
        fuzz.ratio(full_title_key(goal), full_title_key(seen)),
    )


def _part_similarity(wanted: Wanted, goal: str, parts: list[str]) -> float:
    scores = [_plain_similarity(goal, part) for part in parts]
    best = max(scores)
    # The title comes last. "Dune - Dune Messiah" is a different book from "Dune".
    known = set(words(f"{goal} {wanted.series_name or ''}").split())
    for part in parts[scores.index(best) + 1 :]:
        extra = set(distinctive_tail(f"x: {part}").split())
        if extra - known:
            return min(best, UNSURE_TITLE)
    return best


# -- Gates and score ---------------------------------------------------------------------------


def _reject(
    c: Candidate, wanted: Wanted, languages: Sequence[str], similarity: float
) -> str | None:
    text = f"{c.title} {c.release_name or ''} {c.format}"
    own_words = f"{wanted.title} {wanted.subtitle or ''}"
    if (
        any(3000 <= category <= 3999 for category in c.categories)
        or c.duration_seconds
        or _AUDIO.search(text)
        or (_AUDIO_WORDS.search(text) and not _AUDIO_WORDS.search(own_words))
    ):
        return "Audiobook"
    if book_format(c.format) is None:
        name = re.sub(r"[^A-Za-z0-9, /]", "", c.format or "")[:20].strip().upper()
        return f"Wrong format: {name}" if name and name != "UNKNOWN" else "Unknown format"
    language = language_code(c.language) or marked_language(c.title)
    if language and language not in languages:
        return f"Wrong language: {language_name(language)}"
    if c.size_bytes is not None and c.size_bytes < MIN_FILE_BYTES:
        return "Too small to be a book"
    if c.size_bytes is not None and c.size_bytes > MAX_FILE_BYTES:
        return "Too large to be an EPUB"
    if similarity < MIN_TITLE:
        return "Different title"
    return None


def evaluate(c: Candidate, wanted: Wanted, languages: Sequence[str] = ("en",)) -> Verdict:
    """Apply the gates, then the score from 0 to 100 and the warnings."""
    allowed = [code for code in (language_code(item) for item in languages) if code] or ["en"]
    similarity = title_similarity(wanted, c.title)
    reason = _reject(c, wanted, allowed, similarity)
    language = language_code(c.language) or marked_language(c.title)
    clean = replace(c, format=book_format(c.format) or c.format, language=language)
    if reason:
        return Verdict(replace(clean, score=0, warnings=[]), reason)

    warnings: list[str] = []
    # The gate ends at 70, so 70 earns nothing. A linear 45 * similarity would auto-pick another
    # book of the same series: those titles are often 75 alike, with the right author.
    score = 45 * (similarity - MIN_TITLE) / (100 - MIN_TITLE)

    author = author_similarity(wanted.author, c.author)
    if author is None:
        score += 15 if not wanted.author else 8
    elif author >= MIN_AUTHOR:
        score += 25 * author / 100
    else:
        warnings.append("author_mismatch")

    goal_language = language_code(wanted.language)
    if language is None:
        score += 5
    elif goal_language and language != goal_language:
        warnings.append("language")
    else:
        score += 10

    score += 5  # the format passed the gate
    if c.size_bytes is None:
        score += 3
    elif 200 * 1024 <= c.size_bytes <= 30 * 1024 * 1024:
        score += 5
    elif c.size_bytes < 200 * 1024:
        warnings.append("tiny_file")
    score += TRUST.get(c.provider, 5)

    seen = words(f"{c.title} {c.release_name or ''}")
    own = words(f"{wanted.title} {wanted.subtitle or ''}")
    for warning, trap in _TRAPS.items():
        if trap.search(seen) and not trap.search(own):
            warnings.append(warning)
            score -= PENALTY
    return Verdict(replace(clean, score=max(0, min(100, round(score))), warnings=warnings), None)


def recommended(score: int, warnings: Sequence[str], language: str | None) -> bool:
    """ "Best match" only when title, author, and language all match."""
    return score >= AUTO_PICK and language is not None and not set(warnings) - {"tiny_file"}


# -- Identity of a downloaded file -------------------------------------------------------------


def identity_problem(info: BookInfo, wanted: Wanted) -> str | None:
    """Compare the title and author inside the file with the wanted book."""
    title, author = (info.title or "").strip(), (info.author or "").strip()
    if words(author) in ("unknown", "unknown author", "various", "anonymous", ""):
        author = ""
    wrong_title = bool(words(title)) and title_similarity(wanted, title) < IDENTITY_TITLE
    similarity = author_similarity(wanted.author, author)
    wrong_author = similarity is not None and similarity < IDENTITY_AUTHOR
    if not wrong_title and not wrong_author:
        return None
    return f'The file is "{title or "untitled"}" by {author or "an unknown author"}.'
