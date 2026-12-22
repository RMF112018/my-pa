"""WP-NIX-4: the daily windows the PDI passes stay quiet in (the owner's library sync).

The owner's Mac copies the SharePoint libraries to the NAS at 08:00, 12:00,
15:00 and 23:00 America/New_York (`com.mypa.library-sync`). A pass that reads
the corpus while a copy is landing would hash, extract or classify a
half-written file and compete for the NAS and the Mac. Each PDI step therefore
skips a run that would start inside a quiet window and says so in its counts
(`quiet_window`); the step runs again at its next interval.

A spec is a comma-separated list of `HH:MM-HH:MM` local-time windows; a window
whose end is not after its start wraps past midnight. Empty means never quiet.
Pure: nothing here reads a clock.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, time
from typing import Final
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

__all__ = ["DEFAULT_QUIET_TIMEZONE", "DEFAULT_QUIET_WINDOWS", "QuietWindows"]

#: Ten minutes before each library sync start until forty after it.
DEFAULT_QUIET_WINDOWS: Final = "07:50-08:40,11:50-12:40,14:50-15:40,22:50-23:40"
DEFAULT_QUIET_TIMEZONE: Final = "America/New_York"

_WINDOW: Final = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)-([01]\d|2[0-3]):([0-5]\d)$")


@dataclass(frozen=True, slots=True)
class QuietWindows:
    """Parsed windows in one time zone."""

    zone: ZoneInfo
    windows: tuple[tuple[time, time], ...]

    @classmethod
    def parse(cls, spec: str, timezone: str = DEFAULT_QUIET_TIMEZONE) -> QuietWindows:
        """The windows of `spec` in `timezone`; `ValueError` names what is wrong."""
        try:
            zone = ZoneInfo(timezone)
        except (ZoneInfoNotFoundError, ValueError):
            raise ValueError("quiet window time zone is unknown") from None
        windows: list[tuple[time, time]] = []
        for part in (piece.strip() for piece in spec.split(",")):
            if not part:
                continue
            found = _WINDOW.match(part)
            if found is None:
                raise ValueError("a quiet window must be HH:MM-HH:MM")
            start = time(int(found.group(1)), int(found.group(2)))
            end = time(int(found.group(3)), int(found.group(4)))
            if start == end:
                raise ValueError("a quiet window must not be empty")
            windows.append((start, end))
        return cls(zone=zone, windows=tuple(windows))

    def active(self, now: datetime) -> bool:
        """Whether `now` (timezone aware) falls inside any window."""
        local = now.astimezone(self.zone).time().replace(second=0, microsecond=0)
        for start, end in self.windows:
            if start < end:
                if start <= local < end:
                    return True
            elif local >= start or local < end:
                return True
        return False
