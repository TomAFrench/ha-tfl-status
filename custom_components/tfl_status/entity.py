"""Shared entity code."""

from __future__ import annotations

from homeassistant.config_entries import ConfigSubentry
from homeassistant.helpers.device_registry import DeviceEntryType, DeviceInfo
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN
from .coordinator import TflConfigEntry, TflCoordinator
from .models import Journey

ATTRIBUTION = "Powered by TfL Open Data"


class JourneyEntity[T: TflCoordinator](CoordinatorEntity[T]):
    """An entity that belongs to one journey."""

    _attr_has_entity_name = True
    _attr_attribution = ATTRIBUTION

    def __init__(self, coordinator: T, subentry: ConfigSubentry, key: str) -> None:
        """Group the journey's entities into a device."""
        super().__init__(coordinator)
        self.journey: Journey = coordinator.journeys[subentry.subentry_id]
        self.journey_name = subentry.title
        self._attr_translation_key = key
        self._attr_unique_id = f"{subentry.subentry_id}_{key}"
        self._attr_device_info = device_info(
            subentry,
            " → ".join(
                [
                    self.journey.legs[0].origin_name,
                    *(leg.destination_name for leg in self.journey.legs),
                ]
            ),
        )


def device_info(subentry: ConfigSubentry, model: str) -> DeviceInfo:
    """Return a device for a journey or commute."""
    return DeviceInfo(
        identifiers={(DOMAIN, subentry.subentry_id)},
        name=subentry.title,
        manufacturer="Transport for London",
        model=model,
        entry_type=DeviceEntryType.SERVICE,
    )


def integration_device_info(entry: TflConfigEntry) -> DeviceInfo:
    """Return a device for what covers all journeys."""
    return DeviceInfo(
        identifiers={(DOMAIN, entry.entry_id)},
        name=entry.title,
        manufacturer="Transport for London",
        entry_type=DeviceEntryType.SERVICE,
    )
