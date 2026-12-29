"""Fetches TfL data for all journeys at once."""

from __future__ import annotations

from collections.abc import Awaitable
from dataclasses import dataclass
from datetime import date, datetime, timedelta
import logging

from homeassistant.config_entries import ConfigEntry, ConfigSubentry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from .api import TflClient, TflError, TflRateLimitError
from .const import (
    ACTIVE_INTERVAL,
    DOMAIN,
    IDLE_INTERVAL,
    PLANNED_INTERVAL,
    PLANNED_LOOKAHEAD,
    RETRY_INTERVAL,
    STRIKE_INTERVAL,
    STRIKE_NEAR,
)
from .history import StrikeHistory
from .models import LONDON, Disruption, Impact, Journey, Level, Trip, merge

_LOGGER = logging.getLogger(__name__)

type TflConfigEntry = ConfigEntry[TflData]


@dataclass
class TflData:
    """What a loaded config entry holds."""

    journeys: dict[str, Journey]
    live: LiveCoordinator
    planned: PlannedCoordinator
    history: StrikeHistory
    # As they were at setup. The entry's own can change before it has reloaded.
    journey_subentries: list[ConfigSubentry]
    commute_subentries: list[ConfigSubentry]


class TflCoordinator(DataUpdateCoordinator[list[Disruption]]):
    """Base for the two coordinators."""

    config_entry: TflConfigEntry

    def __init__(
        self,
        hass: HomeAssistant,
        entry: TflConfigEntry,
        client: TflClient,
        journeys: dict[str, Journey],
        name: str,
        interval: timedelta,
    ) -> None:
        """Set up polling."""
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=f"{DOMAIN} {name}",
            update_interval=interval,
        )
        self.client = client
        self.journeys = journeys
        self.line_ids = {line for j in journeys.values() for line in j.line_ids}

    async def _fetch(self, request: Awaitable[list[Disruption]]) -> list[Disruption]:
        try:
            return await request
        except TflRateLimitError as err:
            raise UpdateFailed(str(err), retry_after=err.retry_after) from err
        except TflError as err:
            raise UpdateFailed(str(err)) from err


class PlannedCoordinator(TflCoordinator):
    """Fetches the disruptions that TfL has announced for the coming weeks."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry: TflConfigEntry,
        client: TflClient,
        journeys: dict[str, Journey],
    ) -> None:
        """Set up polling."""
        super().__init__(hass, entry, client, journeys, "planned", PLANNED_INTERVAL)

    async def _async_update_data(self) -> list[Disruption]:
        now = dt_util.utcnow()
        today = now.astimezone(LONDON).date()
        # If this fails, don't leave it for hours.
        self.update_interval = RETRY_INTERVAL
        found = await self._fetch(
            self.client.planned(self.line_ids, today, today + PLANNED_LOOKAHEAD)
        )
        # Today's incidents are in here too, but would be hours out of date.
        planned = [d for d in found if not d.realtime]
        strike_near = any(
            d.is_strike and d.overlaps(now, now + STRIKE_NEAR) for d in planned
        )
        # If a strike has just gone, look again soon to make sure.
        strike_gone = _future_strikes(self.data or [], now) - _future_strikes(
            planned, now
        )
        self.update_interval = (
            STRIKE_INTERVAL if strike_near or strike_gone else PLANNED_INTERVAL
        )
        return planned


def _future_strikes(
    disruptions: list[Disruption], now: datetime
) -> set[tuple[str, date]]:
    """Return the line and date of each strike that hasn't started."""
    return {
        (d.line_id, start.astimezone(LONDON).date())
        for d in disruptions
        if d.is_strike
        for start, _ in d.periods
        if start > now
    }


class LiveCoordinator(TflCoordinator):
    """Fetches the current status, more often when someone is about to travel."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry: TflConfigEntry,
        client: TflClient,
        journeys: dict[str, Journey],
        planned: PlannedCoordinator,
    ) -> None:
        """Set up polling."""
        super().__init__(hass, entry, client, journeys, "live", IDLE_INTERVAL)
        self.planned = planned

    async def _async_update_data(self) -> list[Disruption]:
        self.update_interval = self._next_interval(dt_util.utcnow())
        return await self._fetch(self.client.live(self.line_ids))

    def _next_interval(self, now: datetime) -> timedelta:
        """Return how long to wait. Never waits past an alert window's start or end."""
        journeys = self.journeys.values()
        travelling = any(j.current_trip(now) for j in journeys)
        waits = [ACTIVE_INTERVAL if travelling else IDLE_INTERVAL]
        # The extra second puts us just past the change, rather than just before it.
        waits += [
            change - now + timedelta(seconds=1)
            for j in journeys
            if (change := j.next_change(now))
        ]
        return min(waits)

    def active(self) -> list[Disruption]:
        """Return the disruptions that apply right now."""
        now = dt_util.utcnow()
        return [d for d in self.data if d.overlaps(now, now)]

    def trip_impact(self, journey: Journey) -> tuple[Trip | None, Impact]:
        """Return the trip in its alert window, and what will affect it."""
        now = dt_util.utcnow()
        if not (trip := journey.current_trip(now)):
            return None, Impact(Level.GOOD_SERVICE, [])
        return trip, self.affecting(journey, trip)

    def affecting(self, journey: Journey, trip: Trip) -> Impact:
        """Return what will affect the rest of a trip.

        Before its alert window, only planned works count: a fault is likely to be
        fixed by then.
        """
        now = dt_util.utcnow()
        # Planned adds closures that start during the trip.
        live = self.data if now >= trip.alert_from else []
        known = merge([*(self.planned.data or []), *live])
        return journey.impact(known, max(now, trip.start), trip.end)

    @property
    def can_clear(self) -> bool:
        """Return whether there is enough data to say that a trip is clear.

        Live status alone isn't enough, as it leaves out what starts later.
        """
        return self.planned.data is not None
