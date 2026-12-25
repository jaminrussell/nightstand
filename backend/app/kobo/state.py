"""Reading positions (section 5.5).

The server never invents a position, never sends an empty one, and never answers a device with
its own position. Those are the known causes of the "back to page 1" fault.
"""

from __future__ import annotations

import json
import math
import re
import sqlite3
from datetime import UTC, datetime
from typing import Any

from app.db import iso, now_ms
from app.kobo.download import Delivery, mark_synced

STATUSES = ("ReadyToRead", "Reading", "Finished")
RESET_FROM, RESET_TO = 5.0, 1.0
CLOCK_SLACK_MS = 5 * 60 * 1000


def parse_time(value: Any) -> int | None:
    """Kobo time to Unix milliseconds. Fractional seconds are optional and of any length."""
    if not isinstance(value, str):
        return None
    match = re.fullmatch(r"(.+?)(?:\.(\d+))?(Z|[+-]\d\d:?\d\d)?", value.strip())
    if not match:
        return None
    try:
        moment = datetime.fromisoformat(match[1] + (match[3] or "Z"))
    except ValueError:
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    return int(moment.timestamp()) * 1000 + int(((match[2] or "") + "000")[:3])


def _section(state: dict[str, Any], name: str) -> dict[str, Any]:
    value = state.get(name)
    return value if isinstance(value, dict) else {}


def _number(value: Any, low: float, high: float) -> float | None:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    if not math.isfinite(value):
        return None
    return min(max(float(value), low), high)


def _plain(value: float | None) -> float | int | None:
    return int(value) if value is not None and value == int(value) else value


# -- Device to server --------------------------------------------------------------------------


def put_state(
    conn: sqlite3.Connection, user_id: int, device_id: int, kobo_uuid: str, state: dict[str, Any]
) -> tuple[bool, Delivery | None]:
    """Save one state from a device. An older one than the saved one goes only to the history."""
    status_info = _section(state, "StatusInfo")
    statistics = _section(state, "Statistics")
    bookmark = _section(state, "CurrentBookmark")
    location = _section(bookmark, "Location")

    now = now_ms()
    stamps = [state.get("LastModified")]
    stamps += [part.get("LastModified") for part in (bookmark, status_info, statistics)]
    modified = next((s for s in stamps if parse_time(s) is not None), None) or iso(now)
    # A device clock far in the future must not block every later update.
    modified_ms = min(parse_time(modified) or now, now + CLOCK_SLACK_MS)

    old = conn.execute(
        "SELECT * FROM reading_states WHERE user_id = ? AND kobo_uuid = ?", (user_id, kobo_uuid)
    ).fetchone()
    applied = old is None or modified_ms >= old["device_modified_ms"]

    new: dict[str, Any] = {
        key: old[key] if old else None
        for key in (
            "status", "progress", "chapter_progress", "location_value", "location_type",
            "location_source", "minutes_read", "minutes_left", "times_started",
        )
    }  # fmt: skip
    # Change only what the device sent. A bookmark without a location keeps the old location.
    progress = _number(bookmark.get("ProgressPercent"), 0, 100)
    if progress is not None:
        new["progress"] = progress
    chapter = _number(bookmark.get("ContentSourceProgressPercent"), 0, 100)
    if chapter is not None:
        new["chapter_progress"] = chapter
    if isinstance(location.get("Value"), str) and location["Value"]:
        for key, name in (("value", "Value"), ("type", "Type"), ("source", "Source")):
            part = location.get(name)
            new[f"location_{key}"] = part if isinstance(part, str) else None
    for key, part, name in (
        ("minutes_read", statistics, "SpentReadingMinutes"),
        ("minutes_left", statistics, "RemainingTimeMinutes"),
        ("times_started", status_info, "TimesStartedReading"),
    ):
        number = _number(part.get(name), 0, 10**9)
        if number is not None:
            new[key] = int(number)
    if status_info.get("Status") in STATUSES:
        new["status"] = status_info["Status"]
    elif new["status"] is None:
        new["status"] = "Reading" if new["progress"] else "ReadyToRead"
    new["times_started"] = new["times_started"] or 0

    reset = (
        applied
        and old is not None
        and progress is not None
        and (old["progress"] or 0) >= RESET_FROM
        and progress <= RESET_TO
        and new["status"] != "Finished"
    )
    conn.execute(
        "INSERT INTO reading_history (user_id, kobo_uuid, device_id, status, progress, location,"
        " device_modified, received_at, applied, suspected_reset)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            user_id,
            kobo_uuid,
            device_id,
            status_info.get("Status") if status_info.get("Status") in STATUSES else new["status"],
            progress,
            json.dumps(
                {
                    "value": new["location_value"],
                    "type": new["location_type"],
                    "source": new["location_source"],
                    "chapter_progress": new["chapter_progress"],
                }
            ),
            modified,
            now,
            int(applied),
            int(reset),
        ),
    )
    if applied:
        same = (
            old is not None
            and old["device_modified"] == modified
            and all(old[key] == value for key, value in new.items())
        )
        if not same:
            _save(conn, user_id, kobo_uuid, new, device_id, modified, modified_ms)
    return applied, _confirm_delivery(conn, device_id, kobo_uuid, new if applied else None)


def _save(
    conn: sqlite3.Connection,
    user_id: int,
    kobo_uuid: str,
    values: dict[str, Any],
    device_id: int | None,
    modified: str,
    modified_ms: int,
) -> None:
    row = {
        **values,
        "origin_device_id": device_id,
        "device_modified": modified,
        "device_modified_ms": modified_ms,
        "updated_at": now_ms(),
    }
    names = list(row)
    conn.execute(
        f"INSERT INTO reading_states (user_id, kobo_uuid, {', '.join(names)})"
        f" VALUES (?, ?, {', '.join('?' * len(names))})"
        " ON CONFLICT (user_id, kobo_uuid) DO UPDATE SET rev = rev + 1, "
        + ", ".join(f"{name} = excluded.{name}" for name in names),
        (user_id, kobo_uuid, *row.values()),
    )


def _confirm_delivery(
    conn: sqlite3.Connection, device_id: int, kobo_uuid: str, state: dict[str, Any] | None
) -> Delivery | None:
    """A reading position proves that the file is on the device, even if a range was not seen."""
    now = now_ms()
    opened = state is not None and (
        state["status"] != "ReadyToRead" or state["location_value"] is not None
    )
    if opened:
        conn.execute(
            "UPDATE deliveries SET completed_at = COALESCE(completed_at, ?)"
            " WHERE device_id = ? AND kobo_uuid = ?",
            (now, device_id, kobo_uuid),
        )
    conn.execute(
        "UPDATE deliveries SET confirmed_at = ? WHERE device_id = ? AND kobo_uuid = ?"
        " AND completed_at IS NOT NULL AND confirmed_at IS NULL",
        (now, device_id, kobo_uuid),
    )
    return mark_synced(conn, kobo_uuid, now) if opened else None


# -- Server to device --------------------------------------------------------------------------


def state_payload(row: sqlite3.Row, created: str) -> dict[str, Any]:
    """A saved state. Kobo reports the first page for a finished book, so do not repeat it."""
    modified = row["device_modified"]
    bookmark: dict[str, Any] = {"LastModified": modified}
    if row["status"] != "Finished":
        if row["progress"] is not None:
            bookmark["ProgressPercent"] = _plain(row["progress"])
        if row["chapter_progress"] is not None:
            bookmark["ContentSourceProgressPercent"] = _plain(row["chapter_progress"])
        if row["location_value"]:
            bookmark["Location"] = {
                "Value": row["location_value"],
                "Type": row["location_type"] or "KoboSpan",
                "Source": row["location_source"] or "",
            }
    statistics: dict[str, Any] = {"LastModified": modified}
    if row["minutes_read"] is not None:
        statistics["SpentReadingMinutes"] = row["minutes_read"]
    if row["minutes_left"] is not None:
        statistics["RemainingTimeMinutes"] = row["minutes_left"]
    return {
        "EntitlementId": row["kobo_uuid"],
        "Created": created,
        "LastModified": modified,
        "PriorityTimestamp": modified,
        "StatusInfo": {
            "Status": row["status"],
            "LastModified": modified,
            "TimesStartedReading": row["times_started"],
        },
        "Statistics": statistics,
        "CurrentBookmark": bookmark,
    }


def empty_state(kobo_uuid: str, created: str) -> dict[str, Any]:
    """For a GET with no saved state. Every time is the creation time of the book, never now."""
    return {
        "EntitlementId": kobo_uuid,
        "Created": created,
        "LastModified": created,
        "PriorityTimestamp": created,
        "StatusInfo": {
            "Status": "ReadyToRead",
            "LastModified": created,
            "TimesStartedReading": 0,
        },
        "Statistics": {"LastModified": created},
        "CurrentBookmark": {"LastModified": created},
    }


def is_sendable(row: sqlite3.Row) -> bool:
    if row["status"] == "ReadyToRead":
        return False
    return row["status"] == "Finished" or bool(row["location_value"])


# -- Restore -----------------------------------------------------------------------------------


def restore_target(
    conn: sqlite3.Connection, user_id: int, kobo_uuid: str
) -> sqlite3.Row | None:
    """The last good position before a suspected reset, while the reader is still at the start."""
    state = conn.execute(
        "SELECT * FROM reading_states WHERE user_id = ? AND kobo_uuid = ?", (user_id, kobo_uuid)
    ).fetchone()
    if state is None or state["status"] == "Finished" or (state["progress"] or 0) >= RESET_FROM:
        return None
    book = (user_id, kobo_uuid)
    reset = conn.execute(
        "SELECT id FROM reading_history WHERE user_id = ? AND kobo_uuid = ?"
        " AND suspected_reset = 1 ORDER BY id DESC LIMIT 1",
        book,
    ).fetchone()
    if reset is None:
        return None
    restored = conn.execute(
        "SELECT 1 FROM reading_history WHERE user_id = ? AND kobo_uuid = ? AND id > ?"
        " AND device_id IS NULL",
        (*book, reset["id"]),
    ).fetchone()
    if restored:
        return None
    return conn.execute(
        "SELECT * FROM reading_history WHERE user_id = ? AND kobo_uuid = ? AND id < ?"
        " AND applied = 1 AND progress >= ? ORDER BY id DESC LIMIT 1",
        (*book, reset["id"], RESET_FROM),
    ).fetchone()


def restore(conn: sqlite3.Connection, user_id: int, kobo_uuid: str) -> bool:
    """Go back to the position before the reset. The next sync sends it to every device."""
    target = restore_target(conn, user_id, kobo_uuid)
    if target is None:
        return False
    state = conn.execute(
        "SELECT * FROM reading_states WHERE user_id = ? AND kobo_uuid = ?", (user_id, kobo_uuid)
    ).fetchone()
    # Whole seconds, and always later than the state that it replaces.
    stamp = (max(now_ms(), state["device_modified_ms"] + 1000) + 999) // 1000 * 1000
    location = json.loads(target["location"] or "{}")
    values = {
        "status": target["status"],
        "progress": target["progress"],
        "chapter_progress": location.get("chapter_progress"),
        "location_value": location.get("value"),
        "location_type": location.get("type"),
        "location_source": location.get("source"),
        "minutes_read": state["minutes_read"],
        "minutes_left": None,
        "times_started": state["times_started"],
    }
    modified = iso(stamp)
    assert modified is not None
    _save(conn, user_id, kobo_uuid, values, None, modified, stamp)
    conn.execute(
        "INSERT INTO reading_history (user_id, kobo_uuid, status, progress, location,"
        " device_modified, received_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
        (user_id, kobo_uuid, values["status"], values["progress"], target["location"], modified,
         now_ms()),
    )
    return True
