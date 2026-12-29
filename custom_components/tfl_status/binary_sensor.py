"""Disruption sensors."""

from __future__ import annotations

from typing import Any

from homeassistant.components.binary_sensor import (
    BinarySensorDeviceClass,
    BinarySensorEntity,
)
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .coordinator import LiveCoordinator, TflConfigEntry
from .entity import JourneyEntity

PARALLEL_UPDATES = 0


async def async_setup_entry(
    hass: HomeAssistant,
    entry: TflConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Add the sensors for each journey."""
    live = entry.runtime_data.live
    for subentry in entry.runtime_data.journey_subentries:
        async_add_entities(
            [
                DisruptedSensor(live, subentry, "disrupted"),
                AtRiskSensor(live, subentry, "at_risk"),
            ],
            config_subentry_id=subentry.subentry_id,
        )


class DisruptedSensor(JourneyEntity[LiveCoordinator], BinarySensorEntity):
    """On if the journey is disrupted right now, at any time of day."""

    _attr_device_class = BinarySensorDeviceClass.PROBLEM

    @property
    def is_on(self) -> bool:
        """Return whether anything affects the journey."""
        return bool(self.journey.blocking(self.coordinator.active()))


class AtRiskSensor(JourneyEntity[LiveCoordinator], BinarySensorEntity):
    """On if the next trip is about to start, or has started, and is disrupted."""

    _attr_device_class = BinarySensorDeviceClass.PROBLEM
    _unrecorded_attributes = frozenset({"disruptions"})

    @property
    def is_on(self) -> bool | None:
        """Return whether anything affects the trip, if that can be known."""
        trip, impact = self.coordinator.trip_impact(self.journey)
        if trip and not impact.level and not self.coordinator.can_clear:
            return None
        return bool(impact.level)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return what affects the trip."""
        _, impact = self.coordinator.trip_impact(self.journey)
        return {"disruptions": [d.as_dict() for d in impact.disruptions]}
