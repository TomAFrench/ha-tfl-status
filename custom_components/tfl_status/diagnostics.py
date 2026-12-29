"""Diagnostics, for bug reports."""

from __future__ import annotations

from dataclasses import asdict
from typing import Any

from homeassistant.components.diagnostics import async_redact_data
from homeassistant.core import HomeAssistant

from .const import CONF_ICAL_TOKEN
from .coordinator import TflConfigEntry


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: TflConfigEntry
) -> dict[str, Any]:
    """Return the journeys, the TfL data they are checked against, and past strikes."""
    data = entry.runtime_data
    return {
        "options": async_redact_data(dict(entry.options), {CONF_ICAL_TOKEN}),
        "journeys": [dict(subentry.data) for subentry in entry.subentries.values()],
        "live": [asdict(d) for d in data.live.data or []],
        "planned": [asdict(d) for d in data.planned.data or []],
        "strike_history": data.history.lines,
    }
