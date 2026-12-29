"""Calendar of planned disruption."""

from __future__ import annotations

from datetime import datetime, timedelta
import hashlib

from homeassistant.components.calendar import CalendarEntity, CalendarEvent
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.util import dt as dt_util

from .coordinator import PlannedCoordinator, TflConfigEntry
from .entity import JourneyEntity
from .models import Disruption, Journey

PARALLEL_UPDATES = 0


async def async_setup_entry(
    hass: HomeAssistant,
    entry: TflConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Add a calendar for each journey."""
    for subentry in entry.runtime_data.journey_subentries:
        async_add_entities(
            [JourneyCalendar(entry.runtime_data.planned, subentry, "planned")],
            config_subentry_id=subentry.subentry_id,
        )


def planned_events(
    journeys: dict[str, Journey], disruptions: list[Disruption]
) -> list[CalendarEvent]:
    """Return an event for each period of disruption to the named journeys.

    A closure that affects several journeys, such as there and back, is one event.
    """
    events = []
    blocked = {n: j.blocked_periods(disruptions) for n, j in journeys.items()}
    for i, disruption in enumerate(disruptions):
        for start, end in disruption.periods:
            affected = {
                n: j for n, j in journeys.items() if (i, (start, end)) in blocked[n]
            }
            if not affected or end <= start:
                continue
            local_start, local_end = dt_util.as_local(start), dt_util.as_local(end)
            if local_end <= local_start:
                # The clocks go back in between, so it seems to end before it starts.
                # Home Assistant refuses that, so end it when the clock catches up.
                local_end = dt_util.as_local(start + timedelta(hours=1))
            hit = [n for n, j in affected.items() if j.hits_travel_times((start, end))]
            timing = (
                f"During your travel times: {', '.join(hit)}"
                if hit
                else "Outside your usual travel times"
            )
            kind = "Strike" if disruption.is_strike else disruption.description
            identity = f"{disruption.line_id}|{disruption.reason}|{start.isoformat()}"
            events.append(
                CalendarEvent(
                    start=local_start,
                    end=local_end,
                    summary=f"{disruption.line_name}: {kind}",
                    description=(
                        f"{timing}\nAffects: {', '.join(affected)}\n\n"
                        f"{disruption.reason}"
                    ),
                    uid=f"{hashlib.sha256(identity.encode()).hexdigest()[:32]}@tfl_status",
                )
            )
    return sorted(events, key=lambda event: event.start)


class JourneyCalendar(JourneyEntity[PlannedCoordinator], CalendarEntity):
    """Planned disruption on the journey, whether or not it is at travel times."""

    def _events(self) -> list[CalendarEvent]:
        return planned_events(
            {self.journey_name: self.journey}, self.coordinator.data or []
        )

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
