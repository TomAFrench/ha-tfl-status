"""Shared fixtures. TfL's responses are real ones, saved on 29 December 2026."""

from collections.abc import Callable
import copy
from datetime import time, timedelta
import json
from pathlib import Path
import re
from typing import Any

from homeassistant.config_entries import ConfigSubentryData
from homeassistant.core import HomeAssistant
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry
from pytest_homeassistant_custom_component.test_util.aiohttp import AiohttpClientMocker

from custom_components.tfl_status.api import LineRoute
from custom_components.tfl_status.const import (
    DOMAIN,
    SUBENTRY_COMMUTE,
    SUBENTRY_JOURNEY,
)
from custom_components.tfl_status.models import Journey, Leg

FIXTURES = Path(__file__).parent / "fixtures"
HACKNEY_DOWNS, BETHNAL_GREEN, LIVERPOOL_ST = "910GHAKNYNM", "910GBTHNLGR", "910GLIVST"
LIVERPOOL_ST_TUBE, OXFORD_CIRCUS = "940GZZLULVT", "940GZZLUOXC"
WEAVER_TO_WORK = ("weaver", HACKNEY_DOWNS, LIVERPOOL_ST)
WEAVER_TO_HOME = ("weaver", LIVERPOOL_ST, HACKNEY_DOWNS)
EDMONTON_GREEN = "910GEDMNGRN"
EDMONTON_TO_WORK = ("weaver", EDMONTON_GREEN, LIVERPOOL_ST)
EDMONTON_TO_HOME = ("weaver", LIVERPOOL_ST, EDMONTON_GREEN)
CENTRAL_TO_WORK = ("central", LIVERPOOL_ST_TUBE, OXFORD_CIRCUS)


def load(name: str) -> Any:
    """Load a saved TfL response."""
    return json.loads((FIXTURES / f"{name}.json").read_text())


def line_route(line: str) -> LineRoute:
    """Load a line's saved routes."""
    return LineRoute({d: load(f"route_{line}_{d}") for d in ("inbound", "outbound")})


def make_leg(line: str, origin: str, destination: str) -> Leg:
    """Make a leg the way the config flow does."""
    route = line_route(line)
    return Leg(
        line,
        line.title(),
        origin,
        route.stations[origin].name,
        destination,
        route.stations[destination].name,
        tuple(route.paths(origin, destination)),
    )


def make_journey(*legs: tuple[str, str, str], **changes: Any) -> Journey:
    """Make a weekday morning journey."""
    values = {
        "legs": tuple(make_leg(*leg) for leg in legs),
        "days": frozenset(range(5)),
        "window_start": time(7),
        "window_end": time(9, 30),
        "lead": timedelta(minutes=90),
    }
    return Journey(**values | changes)


def journey_subentry(
    title: str,
    *legs: tuple[str, str, str],
    start: str = "07:00:00",
    end: str = "09:30:00",
) -> ConfigSubentryData:
    """Make a stored journey."""
    return ConfigSubentryData(
        title=title,
        subentry_type=SUBENTRY_JOURNEY,
        unique_id=None,
        data={
            "legs": [make_leg(*leg).as_dict() for leg in legs],
            "days": ["mon", "tue", "wed", "thu", "fri"],
            "window_start": start,
            "window_end": end,
            "lead_minutes": 90,
        },
    )


def commute_subentries(**back: str) -> list[ConfigSubentryData]:
    """Make a journey there, one back, and a commute that combines them."""
    there = journey_subentry("There", WEAVER_TO_WORK)
    home = journey_subentry(
        "Back", WEAVER_TO_HOME, **{"start": "16:30:00", "end": "19:00:00", **back}
    )
    commute = ConfigSubentryData(
        title="Office",
        subentry_type=SUBENTRY_COMMUTE,
        unique_id=None,
        data={"outbound": "there", "inbound": "back"},
    )
    return [
        {**there, "subentry_id": "there"},
        {**home, "subentry_id": "back"},
        {**commute, "subentry_id": "office"},
    ]


def status(
    severity: int = 9,
    reason: str = "Minor delays",
    periods: list[tuple[str, str]] | None = None,
    routes: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Make a status. With no routes, TfL means the whole line."""
    return {
        "statusSeverity": severity,
        "statusSeverityDescription": f"Severity {severity}",
        "reason": reason,
        "validityPeriods": [{"fromDate": a, "toDate": b} for a, b in periods or []],
        "disruption": {"category": "RealTime", "affectedRoutes": routes or []},
    }


class FakeTfl:
    """Stands in for TfL's API. Tests change what it returns."""

    def __init__(self, mocker: AiohttpClientMocker) -> None:
        """Start with good service, no planned works, and real routes."""
        self.mocker = mocker
        self.live: dict[str, list[dict[str, Any]]] = {}
        self.planned: list[dict[str, Any]] = []
        self.lines = load("lines")
        self.stops = load("stops")
        self.more_lines: list[dict[str, Any]] = []
        self.live_status = 200
        self.planned_status = 200
        self.apply()

    def apply(self) -> None:
        """Make the current settings take effect."""
        self.mocker.clear_requests()
        api = r"https://api\.tfl\.gov\.uk/Line/"
        good = {"statusSeverity": 10, "statusSeverityDescription": "Good Service"}
        lines = copy.deepcopy(load("live")) + self.more_lines
        for line in lines:
            line["lineStatuses"] = self.live.get(line["id"], [good])
        planned = self.planned or [{**line, "lineStatuses": [good]} for line in lines]
        get = self.mocker.get
        get(re.compile(api + r"Mode/"), json=self.lines)
        for line, stops in self.stops.items():
            get(f"https://api.tfl.gov.uk/Line/{line}/StopPoints", json=stops)
        for line in self.lines:
            name = line["id"]
            for way in ("inbound", "outbound"):
                get(
                    re.compile(f"{api}{name}/Route/Sequence/{way}"),
                    json=load(f"route_{line.get('same_as', name)}_{way}"),
                )
        get(
            re.compile(api + r"[^/]+/Status/.+/to/"),
            json=planned,
            status=self.planned_status,
        )
        get(
            re.compile(api + r"[^/]+/Status(\?|$)"),
            json=lines,
            status=self.live_status,
            headers={"Retry-After": "120"},
        )

    def also_live(self, line: str) -> None:
        """Add a line that isn't in the saved live response."""
        self.more_lines.append({"id": line, "name": line.title()})
        self.apply()

    def count(self, pattern: str) -> int:
        """Return how many requests matched."""
        return sum(bool(re.search(pattern, str(c[1]))) for c in self.mocker.mock_calls)


@pytest.fixture(autouse=True)
def _custom_integrations(enable_custom_integrations: None) -> None:
    """Let Home Assistant load this integration."""


@pytest.fixture
def tfl(aioclient_mock: AiohttpClientMocker) -> FakeTfl:
    """Return the fake TfL."""
    return FakeTfl(aioclient_mock)


@pytest.fixture
async def setup(hass: HomeAssistant, tfl: FakeTfl) -> Callable[..., Any]:
    """Return a function that sets up the integration with some journeys."""
    await hass.config.async_set_time_zone("Europe/London")

    async def _setup(
        *journeys: ConfigSubentryData, options: dict[str, Any] | None = None
    ) -> MockConfigEntry:
        entry = MockConfigEntry(
            domain=DOMAIN, subentries_data=journeys, options=options or {}
        )
        entry.add_to_hass(hass)
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        return entry

    return _setup
