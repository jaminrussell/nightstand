"""Local recommendations. Each one has a reason that a person can read."""

from __future__ import annotations

import json
import math
import re
import sqlite3
from collections import Counter, defaultdict
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from .discovery import marks, shelf_ids
from .fusion import plain_text, words
from .http_cache import DAY

Conn = sqlite3.Connection
SNOOZE_SECONDS = 30 * DAY
NEARLY_DONE = 70  # percent
POOL_SIZE = 3000
PER_AUTHOR = 3


@dataclass(frozen=True)
class Seed:
    """A book that says something about the reader's taste."""

    work_id: str
    title: str
    weight: float
    verb: str
    finished: bool
    percent: float
    at: int


@dataclass(frozen=True)
class Suggestion:
    work_id: str
    reason: str
    after_finished: bool = False
    at: int = 0


def _today(now: float) -> str:
    return datetime.fromtimestamp(now, UTC).date().isoformat()


# --------------------------------------------------------------------------- feedback


def _dismissed_key(user_id: int, wid: str) -> str:
    return f"metadata.dismissed_at:{user_id}:{wid}"


def set_feedback(conn: Conn, user_id: int, wid: str, value: str | None, now: float) -> None:
    conn.execute("DELETE FROM settings WHERE key=?", (_dismissed_key(user_id, wid),))
    if value is None:
        conn.execute("DELETE FROM work_feedback WHERE user_id=? AND work_id=?", (user_id, wid))
        return
    conn.execute(
        "INSERT INTO work_feedback (user_id, work_id, value) VALUES (?,?,?)"
        " ON CONFLICT (user_id, work_id) DO UPDATE SET value=excluded.value",
        (user_id, wid, value),
    )
    if value == "dismiss":
        conn.execute(
            "INSERT INTO settings (key, value) VALUES (?,?)",
            (_dismissed_key(user_id, wid), str(int(now * 1000))),
        )


def _feedback(conn: Conn, user_id: int) -> dict[str, str]:
    rows = conn.execute("SELECT work_id, value FROM work_feedback WHERE user_id=?", (user_id,))
    return dict(rows.fetchall())


def _snoozed(conn: Conn, user_id: int, now: float) -> set[str]:
    """ "Not now" hides the next book of a series for 30 days, not forever."""
    dismissed = {w for w, value in _feedback(conn, user_id).items() if value == "dismiss"}
    prefix = _dismissed_key(user_id, "")
    since = conn.execute(
        "SELECT key, value FROM settings WHERE substr(key, 1, ?)=?", (len(prefix), prefix)
    )
    limit = (now - SNOOZE_SECONDS) * 1000
    return dismissed - {row[0][len(prefix) :] for row in since if int(row[1]) < limit}


# --------------------------------------------------------------------------- history


def _percent(value: float | None) -> float:
    """The device sends 0..100. Accept 0..1 too."""
    if value is None:
        return 0.0
    return value * 100 if 0 < value < 1 else value


def reading_seeds(conn: Conn, user_id: int) -> list[Seed]:
    """Finished, in-progress, and liked books, newest first. Removed books still count."""
    seeds: dict[str, Seed] = {}
    for row in conn.execute(
        "SELECT li.work_id, w.title, rs.status, rs.progress, rs.device_modified_ms AS at"
        " FROM library_items li JOIN works w ON w.id=li.work_id"
        " JOIN reading_states rs ON rs.user_id=li.user_id AND rs.kobo_uuid=li.kobo_uuid"
        " WHERE li.user_id=? AND rs.status IN ('Reading','Finished')"
        " ORDER BY rs.status='Finished', rs.device_modified_ms",
        (user_id,),
    ):
        done = row["status"] == "Finished"
        seeds[row["work_id"]] = Seed(
            row["work_id"],
            row["title"],
            1.0 if done else 0.7,
            "read" if done else "are reading",
            done,
            100.0 if done else _percent(row["progress"]),
            row["at"],
        )
    for row in conn.execute(
        "SELECT f.work_id, w.title FROM work_feedback f JOIN works w ON w.id=f.work_id"
        " WHERE f.user_id=? AND f.value='like'",
        (user_id,),
    ):
        if row["work_id"] not in seeds:
            seeds[row["work_id"]] = Seed(row["work_id"], row["title"], 1.0, "liked", False, 0.0, 0)
    return sorted(seeds.values(), key=lambda s: -s.at)


def _owned(conn: Conn, user_id: int, *, removed_too: bool = False) -> set[str]:
    live = "" if removed_too else " AND deleted_at IS NULL"
    rows = conn.execute(
        f"SELECT DISTINCT work_id FROM library_items WHERE user_id=? AND work_id IS NOT NULL{live}",
        (user_id,),
    )
    return {row[0] for row in rows}


def _in_language(column: str, languages: Sequence[str]) -> str:
    return f"({column} IS NULL OR {column} IN ({marks(languages)}))"


# --------------------------------------------------------------------------- next in series


def next_in_series(
    conn: Conn, user_id: int, now: float, languages: Sequence[str] = ("en",)
) -> list[Suggestion]:
    """For each series, the first released book after the last one that she finished.

    A book at 70% or more also counts as the last one. Newest reading comes first.
    """
    seeds = {
        s.work_id: s for s in reading_seeds(conn, user_id) if s.finished or s.percent >= NEARLY_DONE
    }
    if not seeds:
        return []
    owned, hidden = _owned(conn, user_id), _snoozed(conn, user_id, now)
    ids = list(seeds)
    series = conn.execute(
        "SELECT DISTINCT series_id FROM work_series WHERE position IS NOT NULL"
        f" AND work_id IN ({marks(ids)})",
        ids,
    ).fetchall()
    found: list[Suggestion] = []
    for (sid,) in series:
        books = conn.execute(
            "SELECT w.id, w.title, w.release_date, ws.position FROM work_series ws"
            " JOIN works w ON w.id=ws.work_id WHERE ws.series_id=? AND ws.position IS NOT NULL"
            f" AND w.kind='book' AND {_in_language('w.language', languages)}"
            " ORDER BY ws.position, w.popularity DESC",
            (sid, *languages),
        ).fetchall()
        read = [b for b in books if b["id"] in seeds]
        if not read:
            continue
        last = read[-1]
        after = (
            b
            for b in books
            if b["position"] > last["position"]
            and not (b["release_date"] and b["release_date"][:10] > _today(now))
        )
        following = next(after, None)
        if following is None or following["id"] in owned or following["id"] in hidden:
            continue
        seed = seeds[last["id"]]
        reason = f"Next after {last['title']}"
        found.append(Suggestion(following["id"], reason, seed.finished, seed.at))
    found.sort(key=lambda s: (not s.after_finished, -s.at))
    return list({s.work_id: s for s in reversed(found)}.values())[::-1]


# --------------------------------------------------------------------------- content similarity

_VAGUE_WORDS = """
fiction general books book literature novel novels large type english language stories romans
nouvelles adult new york times bestseller reviewed accessible in library
"""
_VAGUE = set(_VAGUE_WORDS.split())
_NOISE = re.compile(r"\bbestseller|new york times|large type|accessible|protected daisy|in library")


def features(genres: Iterable[str], subjects: Iterable[str]) -> Counter[str]:
    """Subject terms. "Fiction, fantasy, romance" gives "fantasy" and "romance"."""
    terms: Counter[str] = Counter()
    for label in (*genres, *subjects):
        for part in re.split(r"[,/|]|--", label):
            term = words(part)
            if not term or _NOISE.search(term) or set(term.split()) <= _VAGUE:
                continue
            terms[re.sub(r" (?:fiction|books|stories)$", "", term)] = 1
    return terms


class _Index:
    """TF-IDF vectors for the candidate works."""

    def __init__(self, rows: Sequence[sqlite3.Row]):
        self.rows = {row["id"]: row for row in rows}
        terms = {
            row["id"]: features(json.loads(row["genres"]), json.loads(row["subjects"]))
            for row in rows
        }
        seen = Counter(term for bag in terms.values() for term in bag)
        total = len(rows)
        self.vectors: dict[str, dict[str, float]] = {}
        for wid, bag in terms.items():
            vector = {t: n * (math.log((1 + total) / (1 + seen[t])) + 1) for t, n in bag.items()}
            length = math.sqrt(sum(v * v for v in vector.values()))
            self.vectors[wid] = {t: v / length for t, v in vector.items()} if length else {}

    def similarity(self, a: dict[str, float], wid: str) -> float:
        b = self.vectors.get(wid, {})
        small, large = (a, b) if len(a) < len(b) else (b, a)
        return sum(v * large.get(t, 0.0) for t, v in small.items())


def _load_index(conn: Conn, languages: Sequence[str], always: Iterable[str]) -> _Index:
    rows = conn.execute(
        "SELECT * FROM works WHERE kind='book' AND "
        f"{_in_language('language', languages)} ORDER BY popularity DESC LIMIT {POOL_SIZE}",
        tuple(languages),
    ).fetchall()
    known = {row["id"] for row in rows}
    for wid in always:
        if wid not in known:
            rows += conn.execute("SELECT * FROM works WHERE id=?", (wid,)).fetchall()
    return _Index(rows)


def _authors(conn: Conn) -> dict[str, list[tuple[str, str]]]:
    out: dict[str, list[tuple[str, str]]] = defaultdict(list)
    for row in conn.execute(
        "SELECT wa.work_id, a.id, a.name FROM work_authors wa JOIN authors a ON a.id=wa.author_id"
        " ORDER BY wa.position"
    ):
        out[row[0]].append((row[1], row[2]))
    return out


def _recency(row: sqlite3.Row, year: int) -> float:
    published = row["first_published"] or int((row["release_date"] or "0")[:4])
    return math.exp(-max(0, year - published) / 4) if published else 0.0


def _later_books(conn: Conn) -> set[str]:
    """Books after the first of a series. They belong to `next_in_series`, not to `for_you`."""
    return {row[0] for row in conn.execute("SELECT work_id FROM work_series WHERE position>1")}


def for_you(
    conn: Conn,
    user_id: int,
    now: float,
    languages: Sequence[str] = ("en",),
    limit: int = 60,
) -> list[Suggestion]:
    """0.4 subjects + 0.3 same author + 0.2 popularity + 0.1 recency. Empty with no history."""
    seeds = reading_seeds(conn, user_id)
    if not seeds:
        return []
    index = _load_index(conn, languages, (s.work_id for s in seeds))
    authors = _authors(conn)
    liked_author: dict[str, float] = {}
    profile: dict[str, float] = defaultdict(float)
    for seed in seeds:
        for author_id, _ in authors.get(seed.work_id, []):
            liked_author[author_id] = max(liked_author.get(author_id, 0.0), seed.weight)
        for term, value in index.vectors.get(seed.work_id, {}).items():
            profile[term] += value * seed.weight
    length = math.sqrt(sum(v * v for v in profile.values())) or 1.0
    taste = {t: v / length for t, v in profile.items()}

    dismissed = {w for w, value in _feedback(conn, user_id).items() if value == "dismiss"}
    skip = _owned(conn, user_id, removed_too=True) | dismissed | {s.work_id for s in seeds}
    skip |= _later_books(conn)
    today, year = _today(now), int(_today(now)[:4])

    scored: list[tuple[float, str, str]] = []
    for wid, row in index.rows.items():
        if wid in skip:
            continue
        if row["release_date"] and row["release_date"][:10] > today:
            continue
        overlap = index.similarity(taste, wid)
        same = max(
            ((liked_author.get(a, 0.0), name) for a, name in authors.get(wid, [])),
            default=(0.0, ""),
        )
        if overlap < 0.05 and not same[0]:
            continue  # popular, but we could not say why it is here
        score = 0.4 * overlap + 0.3 * same[0] + 0.2 * row["popularity"] + 0.1 * _recency(row, year)
        scored.append((score, wid, same[1] if same[0] else ""))
    scored.sort(key=lambda item: (-item[0], item[1]))

    out: list[Suggestion] = []
    per_author: Counter[str] = Counter()
    for _, wid, author_name in scored:
        first = authors[wid][0][0] if authors.get(wid) else wid
        if per_author[first] >= PER_AUTHOR:
            continue
        per_author[first] += 1
        if author_name:
            reason = f"More by {author_name}"
        else:
            vector = index.vectors[wid]
            near = max(seeds, key=lambda s: s.weight * index.similarity(vector, s.work_id))
            reason = f"Because you {near.verb} {near.title}"
        out.append(Suggestion(wid, reason))
        if len(out) >= limit:
            break
    return out


def similar(conn: Conn, wid: str, languages: Sequence[str] = ("en",), limit: int = 20) -> list[str]:
    """Books with the same subjects, from the local catalogue."""
    index = _load_index(conn, languages, (wid,))
    vector = index.vectors.get(wid)
    if not vector:
        return []
    mine = {a for a, _ in _authors(conn).get(wid, [])}
    authors = _authors(conn)
    scored = []
    for other, row in index.rows.items():
        overlap = index.similarity(vector, other)
        if other == wid or overlap < 0.1:
            continue
        same = any(a in mine for a, _ in authors.get(other, []))
        scored.append((0.75 * overlap + 0.15 * row["popularity"] + 0.1 * same, other))
    return [other for _, other in sorted(scored, key=lambda item: (-item[0], item[1]))[:limit]]


# --------------------------------------------------------------------------- hero


def hero(
    conn: Conn, user_id: int, now: float, languages: Sequence[str] = ("en",)
) -> tuple[Suggestion, str, str] | None:
    """(suggestion, kind, heading) for the one card at the top of Discover."""
    following = next_in_series(conn, user_id, now, languages)
    if following:
        first = following[0]
        if first.after_finished:
            return first, "continue_series", "Continue your series"
        return first, "next_in_series", "Next in your series"
    skip = _owned(conn, user_id) | _snoozed(conn, user_id, now)
    ids, _ = shelf_ids(conn, "trending", now)
    choices = [i for i in ids if i not in skip]
    if not choices:
        return None
    described = conn.execute(
        f"SELECT id FROM works WHERE id IN ({marks(choices)}) AND description IS NOT NULL", choices
    ).fetchall()
    ready = {row[0] for row in described}
    best = next((i for i in choices if i in ready), choices[0])
    return Suggestion(best, "Trending now"), "spotlight", "Trending now"


def blurb(description: str | None, sentences: int = 2) -> str | None:
    """The first sentences of the synopsis, as plain text."""
    text = plain_text(description)
    if not text:
        return None
    # A capital letter must follow, so that "Dr. Jekyll" splits but "e.g. this" does not.
    parts = re.split(r"(?<=[.!?…])[\"”’']?\s+(?=[\"“‘']?[A-Z0-9])", text)
    out = " ".join(parts[:sentences]).strip()
    return out if len(out) <= 320 else out[:319].rsplit(" ", 1)[0] + "…"


def reasons(suggestions: Iterable[Suggestion]) -> dict[str, Any]:
    return {s.work_id: s.reason for s in suggestions}
