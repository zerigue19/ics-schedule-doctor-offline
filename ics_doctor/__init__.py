"""ics-schedule-doctor-offline: an offline iCalendar schedule doctor.

Developer: Zeraig Amine
License: MIT
"""

from .core import (
    Calendar,
    Event,
    ExpansionError,
    Occurrence,
    check_calendar,
    compute_stats,
    expand_calendar,
    find_conflicts,
    find_free_slots,
    parse_calendar,
)

__version__ = "1.0.0"
__author__ = "Zeraig Amine"

__all__ = [
    "Calendar",
    "Event",
    "ExpansionError",
    "Occurrence",
    "__author__",
    "__version__",
    "check_calendar",
    "compute_stats",
    "expand_calendar",
    "find_conflicts",
    "find_free_slots",
    "parse_calendar",
]
