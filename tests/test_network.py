"""Tests of grouping stations into places, with real TfL stations."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest

from custom_components.tfl_status.api import (
    LineRoute,
    TflClient,
    TflError,
    TflRateLimitError,
)
from custom_components.tfl_status.models import Line
from custom_components.tfl_status.network import Network

from .conftest import load

LINES = [Line(line["id"], line["name"]) for line in load("lines")]


def network(**extra: list[dict]) -> Network:
    """Make a network from the saved stations, and some more lines."""
    stops = load("stops")
    lines = [*LINES, *(Line(name, name.title()) for name in extra)]
    return Network(
        TflClient(None), lines, [*(stops[line.id] for line in LINES), *extra.values()]
    )


def stop(id_: str, name: str, **extra: str) -> dict:
    """Make a stop."""
    return {"id": id_, "commonName": name, "lat": 51.5, "lon": -0.1, **extra}


def test_places() -> None:
    """Interchanges are joined, and stations that share a name can be told apart."""
    places = network().places
    assert places["HUBLST"].name == "Liverpool Street"
    assert places["HUBLST"].lines == {"central", "weaver"}
    assert places["910GBTHNLGR"].name == "Bethnal Green (Weaver)"
    assert places["940GZZLUBLG"].name == "Bethnal Green (Central)"
    names = [place.name for place in places.values()]
    assert len(names) == len(set(names))


def test_platforms() -> None:
    """A platform is only left out if its station is listed as well."""
    places = network(
        tram=[
            stop("S1", "Arena Tram Stop"),
            stop("P1", "Arena Tram Stop", stationNaptan="S1"),
            stop("P2", "New Cross ELL Rail Station", stationNaptan="S2"),
        ]
    ).places
    assert places["S1"].name == "Arena"
    assert "P1" not in places
    assert places["P2"].name == "New Cross ELL"


def test_part_of_a_station() -> None:
    """Brackets go only if they describe one part of a bigger place."""
    places = network(
        one=[
            stop("A1", "Hammersmith (Dist&Picc Line) Underground Station")
            | {"hubNaptanCode": "HUBHMS"},
            stop("A2", "Hammersmith (H&C Line) Underground Station")
            | {"hubNaptanCode": "HUBHMS"},
            stop("B1", "Edgware Road (Bakerloo) Underground Station"),
        ]
    ).places
    assert places["HUBHMS"].name == "Hammersmith"
    assert places["B1"].name == "Edgware Road (Bakerloo)"


class BusyTfl:
    """A session that is rate limited at first."""

    def __init__(self, refusals: int, wait: str) -> None:
        """Say how often to refuse, and how long to ask for."""
        self.refusals, self.wait, self.calls = refusals, wait, 0

    @asynccontextmanager
    async def get(self, *_: Any, **__: Any) -> AsyncIterator[Any]:
        """Reply like aiohttp does."""
        self.calls += 1
        busy = self.calls <= self.refusals
        yield SimpleNamespace(
            status=429 if busy else 200,
            headers={"Retry-After": self.wait},
            raise_for_status=lambda: None,
            json=AsyncMock(return_value=[]),
        )


@pytest.mark.parametrize(
    ("refusals", "wait", "calls", "works"),
    [(2, "2", 3, True), (99, "2", 4, False), (1, "600", 1, False)],
)
async def test_rate_limit_while_setting_up(
    refusals: int, wait: str, calls: int, works: bool
) -> None:
    """A short wait is sat out, but not a long one, and not for ever."""
    tfl = BusyTfl(refusals, wait)
    with patch("custom_components.tfl_status.api.asyncio.sleep") as sleep:
        if works:
            assert await TflClient(tfl).lines() == []
        else:
            with pytest.raises(TflRateLimitError):
                await TflClient(tfl).lines()
    assert tfl.calls == calls
    assert sleep.await_count == calls - 1


async def test_two_stations_at_one_place() -> None:
    """At Liverpool Street, the Elizabeth line's own station has nearly all trains.

    A few start from the main line station, which would leave out the tunnel.
    """
    data = load("elizabeth")
    client = TflClient(None)
    client.route = AsyncMock(return_value=LineRoute(data["routes"]))
    elizabeth = Network(client, [Line("elizabeth", "Elizabeth")], [data["stops"]])
    ids = {place.name: place.id for place in elizabeth.places.values()}
    for way in (["Liverpool Street", "Romford"], ["Romford", "Liverpool Street"]):
        ((leg,),) = await elizabeth.legs([ids[name] for name in way])
        assert {"910GLIVSTLL", "910GWCHAPXR"} <= set(leg.paths[0].stops)


async def test_shorter_of_two_equal_ways() -> None:
    """If the same trains call twice at a place, the shorter way is used."""
    ids = ["X", "A1", "B", "A2", "C"]
    sequence = {
        "stopPointSequences": [
            {"stopPoint": [{"id": i, "name": i, "topMostParentId": i[0]} for i in ids]}
        ],
        "orderedLineRoutes": [{"naptanIds": ids}],
    }
    client = TflClient(None)
    client.route = AsyncMock(return_value=LineRoute({"outbound": sequence}))
    stops = [stop(i, i) | {"hubNaptanCode": i[0]} for i in ids]
    ((leg,),) = await Network(client, [Line("loop", "Loop")], [stops]).legs(["A", "C"])
    assert leg.paths[0].stops == ("A2", "C")


def test_bad_station_data() -> None:
    """Unusable data is reported as TfL's fault."""
    with pytest.raises(TflError):
        network(bad=[{"id": "X"}])
