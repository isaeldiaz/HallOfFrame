"""Rendering helpers shared by the CSV, clipboard and HTML exporters.

The format helpers live here so
``render.csv``, ``render.clipboard`` and ``render.html`` can share them without
importing each other's heavy modules. This module must not import
``render.html`` (that would be circular).
"""
from __future__ import annotations

import datetime
import math


def format_elapsed(elapsed_s: float) -> str:
    """M:SS.cc e.g. 6:12.48 (centiseconds — the resolution the operator needs).

    Stored times keep full precision; only the displayed/exported string is
    rounded to two decimal places of a second (100 ms tolerance, 10 ms
    resolution)."""
    cs = round(elapsed_s * 100.0)
    sign = "-" if cs < 0 else ""
    minutes, rem = divmod(abs(cs), 6000)
    seconds, centis = divmod(rem, 100)
    return f"{sign}{minutes}:{seconds:02d}.{centis:02d}"


def published_elapsed(capture) -> str:
    """:func:`format_elapsed` of a capture row, prefixed ``~`` when it was
    measured after a reconstructed resume (N4)."""
    mark = "~" if row_value(capture, "t0_reconstructed", 0) else ""
    return mark + format_elapsed(capture["elapsed_s"])


def finish_order(captures) -> list:
    """Captures fastest first; equal times keep press order."""
    return sorted(captures, key=lambda c: (c["elapsed_s"], c["sequence"]))


def parse_elapsed(text: str) -> float | None:
    """Parse an elapsed-time string (the inverse of :func:`format_elapsed`).

    Accepts ``[M:]SS[.cc]`` — e.g. ``6:12.48``, ``12.5``, ``:45``. Returns the
    elapsed seconds, or None if the text is not a valid elapsed time.
    """
    t = text.strip()
    if not t:
        return None
    neg = t.startswith("-")
    if neg:
        t = t[1:]
    had_colon = ":" in t
    try:
        if had_colon:
            minutes, seconds = t.split(":", 1)
            minutes = int(minutes) if minutes else 0
        else:
            minutes, seconds = 0, t
        seconds = float(seconds)
    except ValueError:
        return None
    if minutes < 0 or seconds < 0 or not math.isfinite(seconds):
        return None
    if had_colon and seconds >= 60:
        return None
    value = minutes * 60.0 + seconds
    return -value if neg else value


def utc_iso(wall_ts: float) -> str:
    """UTC timestamp, centisecond resolution (``...T22:13:26.12Z``)."""
    dt = datetime.datetime.fromtimestamp(wall_ts, datetime.timezone.utc)
    return dt.strftime("%Y-%m-%dT%H:%M:%S.%f")[:-4] + "Z"


def local_hms(wall_ts: float) -> str:
    """Local wall-clock time HH:MM:SS (system timezone) for the gun start."""
    dt = datetime.datetime.fromtimestamp(wall_ts)
    return dt.strftime("%H:%M:%S")


def row_value(row, key, default=None):
    """Read an optional ``sqlite3.Row`` column without assuming the schema.

    The read-only web ``Storage`` skips migrations (spec §8), so a database
    written before a column was added can still be served; a missing column (or
    a NULL value) reads as *default* instead of raising."""
    try:
        if key in row.keys():
            value = row[key]
            return default if value is None else value
    except (AttributeError, IndexError, KeyError):
        pass
    return default


def flag_word(image_flag: str | None, suspect: bool | int | None) -> str:
    """The word shown in a crossing's flag column.

    Single source of truth for the three words used by both the live crossing
    list (``ui/crossing_list.flag_word``, which adds a colour) and the HTML
    export, so the app and the exported page can never disagree.
    """
    if image_flag == "missing":
        return "NO IMAGE"
    if image_flag == "approximate":
        return "APPROX"
    if suspect:
        return "DOUBLE?"
    return ""
