"""TfL Journey Status: is there disruption between my stations?"""

from __future__ import annotations

from homeassistant.const import Platform
from homeassistant.core import HomeAssistant
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.typing import ConfigType

from .api import TflClient
from .const import DOMAIN, SUBENTRY_COMMUTE, SUBENTRY_JOURNEY
from .coordinator import LiveCoordinator, PlannedCoordinator, TflConfigEntry, TflData
from .history import StrikeHistory
from .ical import JourneyCalendarView
from .models import Journey

PLATFORMS = [
    Platform.BINARY_SENSOR,
    Platform.CALENDAR,
    Platform.EVENT,
    Platform.SENSOR,
]
CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Set up the iCal feed, which looks up its config entry on each request."""
    hass.http.register_view(JourneyCalendarView())
    return True


async def async_setup_entry(hass: HomeAssistant, entry: TflConfigEntry) -> bool:
    """Set up from a config entry."""
    # This goes first, so that a journey added while we wait for TfL isn't missed.
    options = entry.options

    async def async_reload(hass: HomeAssistant, entry: TflConfigEntry) -> None:
        """Reload when a journey is added, changed or removed."""
        nonlocal options
        if entry.options != options:
            # Only the calendar link changed. That's looked up on each request, and
            # reloading would stop it working for a moment.
            options = entry.options
            return
        await hass.config_entries.async_reload(entry.entry_id)

    entry.async_on_unload(entry.add_update_listener(async_reload))
    history = StrikeHistory(hass, entry.entry_id)
    await history.async_load()
    client = TflClient(async_get_clientsession(hass), history.async_record)
    journey_subentries = list(entry.get_subentries_of_type(SUBENTRY_JOURNEY))
    commute_subentries = list(entry.get_subentries_of_type(SUBENTRY_COMMUTE))
    journeys = {
        subentry.subentry_id: Journey.from_dict(subentry.data)
        for subentry in journey_subentries
    }
    planned = PlannedCoordinator(hass, entry, client, journeys)
    live = LiveCoordinator(hass, entry, client, journeys, planned)
    # Live status is still useful if planned works can't be fetched, so only the live
    # request can stop setup. Planned goes first, as the alerts use both.
    await planned.async_refresh()
    await live.async_config_entry_first_refresh()

    # Any that were removed while we waited can't have entities. A reload will follow.
    entry.runtime_data = TflData(
        journeys,
        live,
        planned,
        history,
        [s for s in journey_subentries if s.subentry_id in entry.subentries],
        [s for s in commute_subentries if s.subentry_id in entry.subentries],
    )
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    return True


async def async_unload_entry(hass: HomeAssistant, entry: TflConfigEntry) -> bool:
    """Unload a config entry."""
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)


async def async_remove_entry(hass: HomeAssistant, entry: TflConfigEntry) -> None:
    """Delete what was recorded for a config entry."""
    await StrikeHistory(hass, entry.entry_id).async_remove()
