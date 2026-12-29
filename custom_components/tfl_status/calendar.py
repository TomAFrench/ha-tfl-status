"""Calendar of planned disruption."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
import hashlib
from itertools import chain, count
import re

from homeassistant.components.calendar import DOMAIN as CALENDAR_DOMAIN
from homeassistant.components.calendar import (
    CalendarEntity,
    CalendarEvent,
)
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity
from homeassistant.util import dt as dt_util

from .const import DOMAIN, WEEKDAYS
from .coordinator import PlannedCoordinator, TflConfigEntry
from .entity import ATTRIBUTION, integration_device_info
from .models import LONDON, Disruption, Journey, Period

PARALLEL_UPDATES = 0


# How TfL says that works on one line are closing another as well. Lines are in
# capitals, unlike stations of the same name.
_ALSO_CLOSED = re.compile(r"\b[Aa]lso (?:be )?no\b(.*?)(?:[.;]|\buse\b|$)", re.DOTALL)
_LINE = re.compile(r"\b([A-Z][A-Z&' ]*[A-Z]) LINE\b")
_LONG_NAMES = {"DLR": "DOCKLANDS LIGHT RAILWAY"}

# TfL's standing notice for the Waterloo & City line. Its weekends aren't news.
_WEEKDAYS_ONLY = re.compile(
    r"\bservice operates\b.*\bMonday to Friday only\b", re.DOTALL
)
_ALL_CLOSED = 4  # TfL's severity for a planned closure of a whole line


async def async_setup_entry(
    hass: HomeAssistant,
    entry: TflConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Add one calendar for all journeys."""
    # Journeys used to have a calendar each.
    registry = er.async_get(hass)
    for subentry in entry.runtime_data.journey_subentries:
        old_id = f"{subentry.subentry_id}_planned"
        if old := registry.async_get_entity_id(CALENDAR_DOMAIN, DOMAIN, old_id):
            registry.async_remove(old)

    if entry.runtime_data.journey_subentries:
        async_add_entities([PlannedCalendar(entry)])


@dataclass(frozen=True)
class _Listing:
    """One period of one of TfL's entries, and the journeys that it affects."""

    period: Period
    entry: Disruption
    affected: frozenset[str]

    @property
    def order(self) -> tuple[Period, str, str, str]:
        """Return a sort key that doesn't depend on the order of TfL's list."""
        entry = self.entry
        return self.period, entry.line_name, entry.reason, entry.description

    def is_same_work(self, other: _Listing) -> bool:
        """Return whether both are for the same strike or closure.

        Unrelated closures often have the same times, so that isn't enough for them.
        Their texts must name each other's lines: if only one does, the other may be
        for different works on its line.
        """
        one, two = self.entry, other.entry
        if (
            one.is_strike != two.is_strike
            or self.period[0] > other.period[1]
            or other.period[0] > self.period[1]
        ):
            return False
        same_line = one.line_id == two.line_id
        if one.reason == two.reason:
            # Without a text, it's only the kind, which says little.
            return same_line or one.reason != one.description
        if same_line and one.severity == two.severity == _ALL_CLOSED:
            # The same stretch can't be closed twice over.
            return one.routes == two.routes
        return self.period == other.period and (
            one.is_strike or (_also_closes(one, two) and _also_closes(two, one))
        )


def _capitals(entry: Disruption) -> str:
    """Return a line's name as it is in TfL's texts."""
    return entry.line_name.upper().removesuffix(" LINE")


def _also_closed(entry: Disruption) -> str:
    """Return the parts of a text that say what else is closed."""
    return "\n".join(_ALSO_CLOSED.findall(entry.reason))


def _also_closes(entry: Disruption, other: Disruption) -> bool:
    """Return whether a text says that the other entry's line is closed too."""
    name = _capitals(other)
    names = "|".join(re.escape(n) for n in (name, _LONG_NAMES.get(name, name)))
    return bool(re.search(rf"\b(?:{names})\b", _also_closed(entry)))


def _is_usual(entry: Disruption, period: Period) -> bool:
    """Return whether this is a weekend on a line that never runs at weekends."""
    return bool(
        period[0].astimezone(LONDON).weekday() >= WEEKDAYS.index("sat")
        and _WEEKDAYS_ONLY.search(entry.reason)
    )


def planned_events(
    journeys: dict[str, Journey], disruptions: list[Disruption]
) -> list[CalendarEvent]:
    """Return one event for each strike or closure that affects the named journeys.

    It's one event however many lines and journeys it affects.
    """
    blocked = {n: j.blocked_periods(disruptions) for n, j in journeys.items()}
    works: list[list[_Listing]] = []
    for i, entry in enumerate(disruptions):
        for period in entry.periods:
            affected = frozenset(n for n in journeys if (i, period) in blocked[n])
            if not affected or period[0] >= period[1] or _is_usual(entry, period):
                continue
            listing = _Listing(period, entry, affected)
            # This may link works that seemed to be separate until now.
            same = [w for w in works if any(map(listing.is_same_work, w))]
            works = [w for w in works if w not in same]
            works.append([listing, *chain.from_iterable(same)])
    events = [_event(work, journeys) for work in works]
    events.sort(key=lambda e: (e.start, e.end, e.summary, e.description))
    used = set()
    for event in events:
        if event.uid in used:
            event.uid = _uid(event.uid, event.end.isoformat(), event.description)
        used.add(event.uid)
    return events


def _uid(*parts: str) -> str:
    """Return an ID made from what identifies an event."""
    return f"{hashlib.sha256('|'.join(parts).encode()).hexdigest()[:32]}@tfl_status"


def _event(work: list[_Listing], journeys: dict[str, Journey]) -> CalendarEvent:
    """Return an event that says whether it matters to the affected journeys."""
    work = sorted(work, key=lambda listing: listing.order)
    entries = [listing.entry for listing in work]
    start = min(listing.period[0] for listing in work)
    end = max(listing.period[1] for listing in work)
    names = frozenset().union(*(listing.affected for listing in work))
    affected = {n: j for n, j in journeys.items() if n in names}
    lines = sorted({entry.line_name for entry in entries})
    kinds = dict.fromkeys(
        "Strike" if entry.is_strike else entry.description for entry in entries
    )
    reason = "\n\n".join(dict.fromkeys(entry.reason for entry in entries))
    local_start, local_end = dt_util.as_local(start), dt_util.as_local(end)
    if local_end <= local_start:
        # The clocks go back in between, so it seems to end before it starts.
        # Home Assistant refuses that, so end it when the clock catches up.
        local_end = dt_util.as_local(start + timedelta(hours=1))
    hit = [
        name
        for name, j in affected.items()
        if any(j.hits_travel_times(x.period) for x in work if name in x.affected)
    ]
    timing = (
        f"During your travel times: {', '.join(hit)}"
        if hit
        else "Outside your usual travel times"
    )
    # An ID stays the same if a journey is added on another of the lines. So it has all
    # of the lines that a text says are closed, whether or not they're used.
    if entries[0].is_strike:
        identity = "strike"
    else:
        closed = {_capitals(entry) for entry in entries}
        closed.update(n for e in entries for n in _LINE.findall(_also_closed(e)))
        identity = ",".join(sorted(closed))
    return CalendarEvent(
        start=local_start,
        end=local_end,
        summary=f"{', '.join(lines)}: {', '.join(kinds)}",
        description=f"{timing}\nAffects: {', '.join(affected)}\n\n{reason}",
        uid=_uid(identity, start.isoformat()),
    )


class PlannedCalendar(CoordinatorEntity[PlannedCoordinator], CalendarEntity):
    """Closures and strikes on any journey, whether or not they are at travel times.

    There is one for all journeys, so that nothing is listed again for each of them.
    """

    _attr_has_entity_name = True
    _attr_attribution = ATTRIBUTION
    _attr_translation_key = "planned"

    def __init__(self, entry: TflConfigEntry) -> None:
        """Belong to the integration rather than to a journey."""
        super().__init__(entry.runtime_data.planned)
        self._journeys = named_journeys(entry)
        self._attr_unique_id = f"{entry.entry_id}_planned"
        self._attr_device_info = integration_device_info(entry)

    def _events(self) -> list[CalendarEvent]:
        """Return all of the events, in order."""
        return planned_events(self._journeys, self.coordinator.data or [])

    @property
    def event(self) -> CalendarEvent | None:
        """Return the current or next event."""
        now = dt_util.utcnow()
        return next((event for event in self._events() if event.end > now), None)

    async def async_get_events(
        self, hass: HomeAssistant, start_date: datetime, end_date: datetime
    ) -> list[CalendarEvent]:
        """Return the events in a range."""
        return [e for e in self._events() if e.start < end_date and e.end > start_date]


def named_journeys(entry: TflConfigEntry) -> dict[str, Journey]:
    """Return the journeys by name, with a number after any name that's taken."""
    data = entry.runtime_data
    names = {subentry.title for subentry in data.journey_subentries}
    journeys: dict[str, Journey] = {}
    for subentry in data.journey_subentries:
        name = subentry.title
        numbers = count(2)
        while name in journeys or (name != subentry.title and name in names):
            name = f"{subentry.title} ({next(numbers)})"
        journeys[name] = data.journeys[subentry.subentry_id]
    return journeys
