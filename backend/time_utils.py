"""Helpers for simple same-day fabrication-bay time slots."""

from __future__ import annotations

import re

_SLOT_PATTERN = re.compile(r"^\s*(\d{1,2}):(\d{2})\s*[-–]\s*(\d{1,2}):(\d{2})\s*$")


def parse_slot(slot: str) -> tuple[int, int] | None:
    """Return start/end minutes after midnight for a HH:MM-HH:MM slot."""
    match = _SLOT_PATTERN.match(slot)
    if not match:
        return None
    start_hour, start_minute, end_hour, end_minute = map(int, match.groups())
    if start_hour > 23 or end_hour > 23 or start_minute > 59 or end_minute > 59:
        return None
    start = start_hour * 60 + start_minute
    end = end_hour * 60 + end_minute
    if end <= start:
        return None
    return start, end


def format_slot(start_minute: int, end_minute: int) -> str:
    """Format minute offsets as a normalized same-day slot."""
    return f"{start_minute // 60:02d}:{start_minute % 60:02d}-{end_minute // 60:02d}:{end_minute % 60:02d}"


def candidate_slots(hours: int, open_hour: int, close_hour: int) -> list[str]:
    """Generate hourly alternatives that fit inside the lab's opening window."""
    duration = hours * 60
    return [
        format_slot(start, start + duration)
        for start in range(open_hour * 60, close_hour * 60 - duration + 1, 60)
    ]
