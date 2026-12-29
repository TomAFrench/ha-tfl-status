"""Alert events, for sending notifications."""

from __future__ import annotations

from abc import abstractmethod
from datetime import datetime

from homeassistant.components.event import EventEntity
from homeassistant.core import CoreState, HomeAssistant, callback
from homeassistant.helpers.device_registry import DeviceEntryType, DeviceInfo
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.start import async_at_started
from homeassistant.helpers.update_coordinator import CoordinatorEntity
from homeassistant.util import dt as dt_util

from .const import DOMAIN
from .coordinator import (
    LiveCoordinator,
    PlannedCoordinator,
    TflConfigEntry,
    TflCoordinator,
)
from .entity import ATTRIBUTION, JourneyEntity
from .models import LONDON, Level

PARALLEL_UPDATES = 0

DISRUPTED = "disrupted"
WORSENED = "worsened"
CLEARED = "cleared"

ANNOUNCED = "announced"
UPDATED = "updated"
UNLISTED = "unlisted"


async def async_setup_entry(
    hass: HomeAssistant,
    entry: TflConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Add an event entity for each journey, and one for strikes on any of them."""
    if entry.runtime_data.journey_subentries:
        async_add_entities([StrikeEvent(entry.runtime_data.planned, entry)])
    for subentry in entry.runtime_data.journey_subentries:
        async_add_entities(
            [AlertEvent(entry.runtime_data.live, subentry, "alert")],
            config_subentry_id=subentry.subentry_id,
        )


class NewsEvent[T: TflCoordinator](CoordinatorEntity[T], EventEntity):
    """Fires when there is something new to tell people.

    What was last fired is kept in the event's own attributes, which Home Assistant
    restores, so a restart does not repeat an alert.
    """

    @property
    def available(self) -> bool:
        """Stay available, as past events are still true when TfL is down."""
        return True

    async def async_added_to_hass(self) -> None:
        """Check once Home Assistant has started, so automations don't miss it."""
        await super().async_added_to_hass()
        self.async_on_remove(async_at_started(self.hass, self._async_started))

    @callback
    def _async_started(self, hass: HomeAssistant) -> None:
        # Wait for the entity to finish being added, which shows the restored event.
        # Then a change from "unavailable" is never news, so automations can ignore it,
        # and a new event is always a change of its own.
        hass.async_create_task(self._async_first_check(), eager_start=False)

    async def _async_first_check(self) -> None:
        self._handle_coordinator_update()

    @callback
    def _handle_coordinator_update(self) -> None:
        # Without fresh data we can't say that anything started or cleared. And until
        # Home Assistant has fully started, no automation would hear about it.
        if (
            self.hass.state is CoreState.running
            and self.coordinator.last_update_success
            and self._check()
        ):
            self.async_write_ha_state()

    @abstractmethod
    def _check(self) -> bool:
        """Fire an event if there is news. Return whether one was fired."""


class AlertEvent(JourneyEntity[LiveCoordinator], NewsEvent[LiveCoordinator]):
    """Fires when a trip becomes disrupted, gets worse, or is clear again."""

    _attr_event_types = [DISRUPTED, WORSENED, CLEARED]
    _unrecorded_attributes = frozenset({"message"})

    def _check(self) -> bool:
        trip, (level, found) = self.coordinator.trip_impact(self.journey)
        if not trip:
            return False

        last = self.state_attributes
        day = trip.day.isoformat()
        alerted = Level.GOOD_SERVICE
        if last.get("trip") == day and last["event_type"] != CLEARED:
            alerted = Level[last["level"].upper()]

        if level > alerted:
            event = WORSENED if alerted else DISRUPTED
        elif alerted and not level and self.coordinator.can_clear:
            event = CLEARED
        else:
            return False
        self._trigger_event(
            event,
            {
                "trip": day,
                "level": level.name.lower(),
                "message": "\n".join(dict.fromkeys(d.reason for d in found))
                or "Service is back to normal.",
            },
        )
        return True


class StrikeEvent(NewsEvent[PlannedCoordinator]):
    """Fires when a strike on any journey's lines is listed, changed or unlisted.

    There is one for all journeys, so a strike isn't announced for each of them.
    """

    _attr_has_entity_name = True
    _attr_attribution = ATTRIBUTION
    _attr_translation_key = "strike"
    _attr_event_types = [ANNOUNCED, UPDATED, UNLISTED]
    _unrecorded_attributes = frozenset({"message", "strikes"})

    def __init__(self, coordinator: PlannedCoordinator, entry: TflConfigEntry) -> None:
        """Belong to the integration rather than to a journey."""
        super().__init__(coordinator)
        self._attr_unique_id = f"{entry.entry_id}_strike"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, entry.entry_id)},
            name=entry.title,
            manufacturer="Transport for London",
            entry_type=DeviceEntryType.SERVICE,
        )
        self._missing: list[dict[str, str]] = []

    def _strikes(self, now: datetime) -> list[dict[str, str]]:
        """Return the strikes that aren't over, one for each line and period."""
        return [
            {
                "line_id": d.line_id,
                "line": d.line_name,
                "start": start.astimezone(LONDON).isoformat(),
                "end": end.astimezone(LONDON).isoformat(),
                "reason": d.reason,
            }
            for d in self.coordinator.data
            if d.is_strike and d.line_id in self.coordinator.line_ids
            for start, end in d.periods
            if end > now
        ]

    def _check(self) -> bool:
        now = dt_util.utcnow()
        strikes = self._strikes(now)
        # A line can have several entries for one day, such as one for each union.
        current = _by_line_and_day(strikes)
        known = _by_line_and_day(self.state_attributes.get("strikes") or [])
        announced = [s for key in current.keys() - known for s in current[key]]
        updated = [
            s
            for key in current.keys() & known
            for s in current[key]
            if s not in known[key]
        ]
        replaced = {_line_and_day(s) for s in updated}
        # Leave out those that ran their course, and lines that are no longer used.
        missing = [
            s
            for key, entries in known.items()
            for s in entries
            if s not in current.get(key, [])
            and key not in replaced
            and s["line_id"] in self.coordinator.line_ids
            and datetime.fromisoformat(s["start"]) > now
        ]
        # One gap could be a slip by TfL, so wait for a second check to agree.
        confirmed = [s for s in missing if s in self._missing]
        unconfirmed = [s for s in missing if s not in self._missing]
        self._missing = missing
        unlisted = [s for s in confirmed if _line_and_day(s) not in current]
        # If only some of a day's entries have gone, say what is left.
        partly = {_line_and_day(s) for s in confirmed} & current.keys()
        updated += [s for key in partly for s in current[key]]
        for found in (announced, updated):
            found.sort(key=lambda s: (s["start"], s["line"], s["reason"]))
        news = {ANNOUNCED: announced, UPDATED: updated, UNLISTED: unlisted}
        kinds = [kind for kind, found in news.items() if found]
        if not kinds:
            return False
        messages = [s["reason"] for s in announced + updated]
        for start in sorted({s["start"] for s in unlisted}):
            day = datetime.fromisoformat(start)
            lines = _line_names([s for s in unlisted if s["start"] == start])
            messages.append(
                f"TfL no longer lists the strike planned for {day:%A} {day.day} "
                f"{day:%B} ({lines}). It may have been called off, but check the news "
                "before relying on that."
            )
        self._trigger_event(
            kinds[0] if len(kinds) == 1 else UPDATED,
            {
                "lines": _line_names(announced + updated + unlisted),
                "message": "\n".join(dict.fromkeys(messages)),
                "strikes": strikes + unconfirmed,
            },
        )
        return True


def _line_and_day(strike: dict[str, str]) -> tuple[str, str]:
    return strike["line_id"], strike["start"][:10]


def _by_line_and_day(
    strikes: list[dict[str, str]],
) -> dict[tuple[str, str], list[dict[str, str]]]:
    grouped: dict[tuple[str, str], list[dict[str, str]]] = {}
    for strike in strikes:
        grouped.setdefault(_line_and_day(strike), []).append(strike)
    return grouped


def _line_names(strikes: list[dict[str, str]]) -> str:
    return ", ".join(sorted({s["line"] for s in strikes}))
