"""Keeps a record of what TfL says about each strike, and how that changes.

We don't know how TfL shows that a strike has been called off. It might remove the
entry, reword it, or change its dates or severity. This keeps TfL's own entries from
before and after each change, so that we can find out. Nothing depends on it.
"""

from __future__ import annotations

from datetime import datetime
import json
import logging
import re
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .const import DOMAIN

_LOGGER = logging.getLogger(__name__)

PLANNED = "planned"
# Plenty for several strikes, while stopping the file from growing forever.
MAX_VERSIONS = 100

# Wider than the check for whether something is a strike, to catch unexpected wording.
_ABOUT_STRIKES = re.compile(
    r"\bstrik(e|es|ing)\b|\bindustrial action\b|\bwalk-?outs?\b|\bcalled off\b",
    re.IGNORECASE,
)


class StrikeHistory:
    """TfL's entries about strikes on each line, with a new version for each change.

    Each version says when it was first and last seen. A change happened between one
    version's last_seen and the next one's first_seen.
    """

    def __init__(self, hass: HomeAssistant, entry_id: str) -> None:
        """Use a file for this config entry."""
        self._store: Store[dict[str, Any]] = Store(
            hass, 1, f"{DOMAIN}.{entry_id}.strikes"
        )
        self.lines: dict[str, Any] = {}

    async def async_load(self) -> None:
        """Read what was recorded before."""
        self.lines = await self._store.async_load() or {}

    async def async_remove(self) -> None:
        """Delete the file."""
        await self._store.async_remove()

    async def async_record(self, feed: str, lines: list[dict[str, Any]]) -> None:
        """Record what TfL just said, if it's about a strike or replaces one."""
        now = dt_util.utcnow()
        try:
            results = [self._record_line(feed, line, now) for line in lines]
        except AttributeError, KeyError, TypeError, ValueError:
            # Not worth losing the status over.
            _LOGGER.warning("Couldn't record TfL's strike entries", exc_info=True)
            return
        # Live checks are frequent, so if nothing changed, leave the times until later.
        if "changed" in results or (feed == PLANNED and "same" in results):
            await self._store.async_save(self.lines)

    def _record_line(
        self, feed: str, line: dict[str, Any], now: datetime
    ) -> str | None:
        statuses = line["lineStatuses"]
        about_strikes = [s for s in statuses if _is_about_strikes(s)]
        known = self.lines.get(line["id"], {})
        dates = [d for d in known.get("dates", []) if _parse(d[1]) > now]
        if feed == PLANNED:
            for status in about_strikes:
                for p in status.get("validityPeriods") or []:
                    if (d := [p["fromDate"], p["toDate"]]) not in dates:
                        dates.append(d)
        if not about_strikes and not dates:
            return None  # Never had a strike, or it's over

        kept = [
            s
            for s in statuses
            if _is_about_strikes(s)
            # What's now listed for the strike's dates may be its replacement.
            or (feed == PLANNED and not _is_incident(s) and _covers(s, dates))
        ]
        entries = sorted(
            (_compact(s) for s in kept), key=lambda e: json.dumps(e, sort_keys=True)
        )
        record = self.lines.setdefault(line["id"], {})
        record["dates"] = dates
        versions = record.setdefault(feed, [])
        seen = now.isoformat(timespec="seconds")
        if versions and versions[-1]["entries"] == entries:
            versions[-1]["last_seen"] = seen
            return "same"
        versions.append({"first_seen": seen, "last_seen": seen, "entries": entries})
        del versions[:-MAX_VERSIONS]
        return "changed"


def _parse(when: str) -> datetime:
    return datetime.fromisoformat(when)


def _is_about_strikes(status: dict[str, Any]) -> bool:
    # Look everywhere, as the news could be in a field that we don't otherwise use.
    return bool(_ABOUT_STRIKES.search(json.dumps(status)))


def _is_incident(status: dict[str, Any]) -> bool:
    return (status.get("disruption") or {}).get("category") == "RealTime"


def _covers(status: dict[str, Any], dates: list[list[str]]) -> bool:
    """Return whether a status applies on any of the dates."""
    periods = status.get("validityPeriods")
    return not periods or any(
        _parse(p["fromDate"]) <= _parse(end) and _parse(start) <= _parse(p["toDate"])
        for p in periods
        for start, end in dates
    )


def _compact(status: dict[str, Any]) -> dict[str, Any]:
    """Return a status as TfL sent it, without its long lists of stations."""
    entry = dict(status)
    if periods := entry.get("validityPeriods"):
        # isNow changes by itself as time passes.
        entry["validityPeriods"] = [
            {k: v for k, v in p.items() if k != "isNow"} for p in periods
        ]
    if (detail := entry.get("disruption")) and detail.get("affectedRoutes"):
        routes = [
            f"{r.get('direction')}: {r.get('originationName')} to "
            f"{r.get('destinationName')}, "
            f"{len(r.get('routeSectionNaptanEntrySequence') or [])} stations"
            for r in detail["affectedRoutes"]
        ]
        entry["disruption"] = {**detail, "affectedRoutes": sorted(routes)}
    return entry
