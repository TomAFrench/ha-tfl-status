"""Status sensor."""

from __future__ import annotations

import logging
from typing import Any

from homeassistant.components.sensor import SensorDeviceClass, SensorEntity
from homeassistant.config_entries import ConfigSubentry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity
from homeassistant.util import dt as dt_util

from .const import CONF_INBOUND, CONF_OUTBOUND
from .coordinator import LiveCoordinator, TflConfigEntry
from .entity import ATTRIBUTION, JourneyEntity, device_info
from .models import Journey, Level, Trip, commute_trips

_LOGGER = logging.getLogger(__name__)

PARALLEL_UPDATES = 0
NO_TRIP = "no_trip"


async def async_setup_entry(
    hass: HomeAssistant,
    entry: TflConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Add a sensor for each journey and commute."""
    data = entry.runtime_data
    for subentry in data.journey_subentries:
        async_add_entities(
            [StatusSensor(data.live, subentry, "status")],
            config_subentry_id=subentry.subentry_id,
        )
    for subentry in data.commute_subentries:
        try:
            pair = (
                data.journeys[subentry.data[CONF_OUTBOUND]],
                data.journeys[subentry.data[CONF_INBOUND]],
            )
        except KeyError:
            _LOGGER.warning(
                "%s uses a journey that has been removed. Change it to use another",
                subentry.title,
            )
            continue
        async_add_entities(
            [CommuteSensor(data.live, subentry, *pair)],
            config_subentry_id=subentry.subentry_id,
        )


class StatusSensor(JourneyEntity[LiveCoordinator], SensorEntity):
    """The worst current disruption on the journey."""

    _attr_device_class = SensorDeviceClass.ENUM
    _attr_options = [level.name.lower() for level in Level]
    _unrecorded_attributes = frozenset({"disruptions", "knock_ons"})

    @property
    def native_value(self) -> str:
        """Return the worst level."""
        now = dt_util.utcnow()
        return self.journey.impact(
            self.coordinator.active(), now, now
        ).level.name.lower()

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return the details, and disruption elsewhere that may mean fewer trains."""
        active = self.coordinator.active()
        return {
            "disruptions": [d.as_dict() for d in self.journey.blocking(active)],
            "knock_ons": [d.as_dict() for d in self.journey.knock_ons(active)],
        }


class CommuteSensor(CoordinatorEntity[LiveCoordinator], SensorEntity):
    """Whether you can get there and back today: the worst of the trips left to make."""

    _attr_has_entity_name = True
    _attr_attribution = ATTRIBUTION
    _attr_translation_key = "commute"
    _attr_device_class = SensorDeviceClass.ENUM
    _attr_options = [*(level.name.lower() for level in Level), NO_TRIP]
    _unrecorded_attributes = frozenset({CONF_OUTBOUND, CONF_INBOUND})

    def __init__(
        self,
        coordinator: LiveCoordinator,
        subentry: ConfigSubentry,
        outbound: Journey,
        inbound: Journey,
    ) -> None:
        """Set up from the two journeys."""
        super().__init__(coordinator)
        self._journeys = (outbound, inbound)
        self._attr_unique_id = f"{subentry.subentry_id}_commute"
        self._attr_device_info = device_info(subentry, "Commute")
        self._update()

    async def async_added_to_hass(self) -> None:
        """Follow planned works too, so a change to a strike shows at once."""
        await super().async_added_to_hass()
        self.async_on_remove(
            self.coordinator.planned.async_add_listener(self._handle_coordinator_update)
        )

    @callback
    def _handle_coordinator_update(self) -> None:
        self._update()
        super()._handle_coordinator_update()

    def _update(self) -> None:
        """Judge both trips at once, so the state and attributes always agree."""
        trips = commute_trips(*self._journeys, dt_util.utcnow())
        answers = [
            self._judge(journey, trip)
            for journey, trip in zip(self._journeys, trips, strict=True)
        ]
        self._attr_extra_state_attributes = {
            key: details
            for key, (_, details) in zip(
                (CONF_OUTBOUND, CONF_INBOUND), answers, strict=True
            )
        }
        levels = [
            level
            for trip, (level, _) in zip(trips, answers, strict=True)
            if trip is not None
        ]
        known = [level for level in levels if level is not None]
        worst = max(known, default=Level.GOOD_SERVICE)
        if not levels:
            self._attr_native_value = NO_TRIP
        elif not worst and len(known) < len(levels):
            self._attr_native_value = None  # Can't promise that it's clear
        else:
            self._attr_native_value = worst.name.lower()

    def _judge(
        self, journey: Journey, trip: Trip | None
    ) -> tuple[Level | None, dict[str, Any]]:
        """Return how bad one trip is, if that can be known, and the details."""
        if not trip:
            return None, {"status": NO_TRIP, "disruptions": []}
        impact = self.coordinator.affecting(journey, trip)
        level = impact.level or (
            Level.GOOD_SERVICE if self.coordinator.can_clear else None
        )
        return level, {
            "status": None if level is None else level.name.lower(),
            "disruptions": [d.as_dict() for d in impact.disruptions],
        }
