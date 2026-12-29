"""Calendar of planned disruption."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
import hashlib
import re

from homeassistant.components.calendar import CalendarEntity, CalendarEvent
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity
from homeassistant.util import dt as dt_util

from .coordinator import PlannedCoordinator, TflConfigEntry
from .entity import ATTRIBUTION, integration_device_info
from .models import Disruption, Journey, Period

PARALLEL_UPDATES = 0


# How TfL says that works on one line are closing another as well
_ALSO_CLOSED = re.compile(r"also be no (.+?) LINE\b", re.IGNORECASE)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: TflConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Add one calendar for all journeys."""
    if entry.runtime_data.journey_subentries:
        async_add_entities([PlannedCalendar(entry)])


@dataclass
class _Work:
    """A strike or closure, which TfL may list several times over."""

    start: datetime
    end: datetime
    entries: list[Disruption]
    affected: set[str]

    def includes(self, other: Disruption, period: Period) -> bool:
        """Return whether an entry is for the same strike or closure.

        Unrelated closures often have the same times, so that isn't enough for them.
        Their texts must name each other's lines: if only one does, the other may be
        for different works on its line.
        """
        start, end = period
        if start > self.end or end < self.start:
            return False
        same_times = period == (self.start, self.end)
        return any(
            entry.is_strike == other.is_strike
            and (
                entry.reason == other.reason
                or (
                    same_times
                    and (
                        entry.is_strike
                        or (_also_closes(entry, other) and _also_closes(other, entry))
                    )
                )
            )
            for entry in self.entries
        )


def _also_closes(closure: Disruption, other: Disruption) -> bool:
    """Return whether the text of a closure says that it closes the other's line."""
    name = other.line_name.casefold().removesuffix(" line")
    return name in (n.casefold() for n in _ALSO_CLOSED.findall(closure.reason))


def planned_events(
    journeys: dict[str, Journey], disruptions: list[Disruption]
) -> list[CalendarEvent]:
    """Return one event for each strike or closure that affects the named journeys.

    It's one event however many lines and journeys it affects.
    """
    blocked = {n: j.blocked_periods(disruptions) for n, j in journeys.items()}
    found = sorted(
        (
            (period, i, affected)
            for i, disruption in enumerate(disruptions)
            for period in disruption.periods
            if period[0] < period[1]
            and (affected := {n for n in journeys if (i, period) in blocked[n]})
        ),
        key=lambda item: item[:2],
    )
    works: list[_Work] = []
    for period, i, affected in found:
        entry = disruptions[i]
        for work in works:
            if work.includes(entry, period):
                work.end = max(work.end, period[1])
                work.entries.append(entry)
                work.affected |= affected
                break
        else:
            works.append(_Work(*period, [entry], affected))
    return [
        _event(work, {n: j for n, j in journeys.items() if n in work.affected})
        for work in works
    ]


def _event(work: _Work, affected: dict[str, Journey]) -> CalendarEvent:
    """Return an event that says whether it matters to the affected journeys."""
    lines = sorted({entry.line_name for entry in work.entries})
    kinds = dict.fromkeys(
        "Strike" if entry.is_strike else entry.description for entry in work.entries
    )
    reason = "\n\n".join(dict.fromkeys(entry.reason for entry in work.entries))
    local_start, local_end = dt_util.as_local(work.start), dt_util.as_local(work.end)
    if local_end <= local_start:
        # The clocks go back in between, so it seems to end before it starts.
        # Home Assistant refuses that, so end it when the clock catches up.
        local_end = dt_util.as_local(work.start + timedelta(hours=1))
    period = (work.start, work.end)
    hit = [name for name, j in affected.items() if j.hits_travel_times(period)]
    timing = (
        f"During your travel times: {', '.join(hit)}"
        if hit
        else "Outside your usual travel times"
    )
    identity = f"{'|'.join(lines)}|{reason}|{work.start.isoformat()}"
    return CalendarEvent(
        start=local_start,
        end=local_end,
        summary=f"{', '.join(lines)}: {', '.join(kinds)}",
        description=f"{timing}\nAffects: {', '.join(affected)}\n\n{reason}",
        uid=f"{hashlib.sha256(identity.encode()).hexdigest()[:32]}@tfl_status",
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
    """Return the journeys by name.

    Two may have the same name, so fall back to telling them apart by ID.
    """
    data = entry.runtime_data
    journeys: dict[str, Journey] = {}
    for subentry in data.journey_subentries:
        name = subentry.title
        key = name if name not in journeys else subentry.subentry_id
        journeys[key] = data.journeys[subentry.subentry_id]
    return journeys
