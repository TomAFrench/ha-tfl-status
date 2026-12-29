"""Works out which lines a journey uses, from just its stations.

Has no Home Assistant imports, so it can be used and tested by itself.
"""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
from dataclasses import dataclass, replace
from itertools import pairwise
import math
import re
from typing import Any, Self

from .api import LineRoute, TflClient, TflError, station_name
from .models import Leg, Line

# Far enough for the walks people make between stations, such as Hackney Downs to
# Hackney Central, but not for a change of trains that was left out.
MAX_WALK_KM = 1.0
_BRACKETS = re.compile(r"\s*\([^)]*\)$")


class NoDirectTrainError(Exception):
    """No train runs directly between two places."""

    def __init__(self, origin: str, destination: str, line: str = "") -> None:
        """Store the names, to show to people."""
        super().__init__(f"No direct train from {origin} to {destination}")
        self.names = {"origin": origin, "destination": destination, "line": line}


@dataclass(frozen=True)
class Place:
    """A station, or an interchange that joins several."""

    id: str
    name: str
    lines: frozenset[str]
    lat: float
    lon: float

    def distance_km(self, other: Place) -> float:
        """Return roughly how far apart two places in London are."""
        north = self.lat - other.lat
        east = (self.lon - other.lon) * math.cos(math.radians(self.lat))
        return 111.2 * math.hypot(north, east)


class Network:
    """Every place we can track, and the lines between them."""

    def __init__(
        self, client: TflClient, lines: list[Line], stops: list[list[dict[str, Any]]]
    ) -> None:
        """Group each line's stops into places."""
        self.lines = {line.id: line for line in lines}
        self._client = client
        self._routes: dict[str, LineRoute] = {}
        self._place_ids: dict[str, str] = {}
        found: dict[str, list[tuple[str, dict[str, Any]]]] = {}
        try:
            for line, line_stops in zip(lines, stops, strict=True):
                listed = {stop["id"] for stop in line_stops}
                for stop in line_stops:
                    # Tram stops are listed again for each platform.
                    parent = stop.get("stationNaptan", stop["id"])
                    if parent != stop["id"] and parent in listed:
                        continue
                    place = stop.get("hubNaptanCode") or stop["id"]
                    self._place_ids[stop["id"]] = place
                    found.setdefault(place, []).append((line.id, stop))
            places = [_make_place(key, members) for key, members in found.items()]
        except (AttributeError, KeyError, TypeError, ValueError) as err:
            raise TflError(f"Unexpected station data: {err!r}") from err

        names = [place.name for place in places]
        self.places = {
            place.id: place
            if names.count(place.name) == 1
            else replace(place, name=f"{place.name} ({self._line_names(place)})")
            for place in places
        }

    @classmethod
    async def load(cls, client: TflClient) -> Self:
        """Fetch every line's stations."""
        lines = await client.lines()
        stops = await asyncio.gather(*(client.stops(line.id) for line in lines))
        return cls(client, lines, stops)

    def _line_names(self, place: Place) -> str:
        return ", ".join(sorted(self.lines[line].name for line in place.lines))

    async def _route(self, line_id: str) -> LineRoute:
        if line_id not in self._routes:
            self._routes[line_id] = await self._client.route(line_id)
        return self._routes[line_id]

    def places_on(self, legs: Sequence[Leg]) -> list[tuple[str | None, str]]:
        """Return the places a journey goes through, and their names, to fill in a form.

        The place is None if TfL no longer lists it.
        """
        places: list[tuple[str | None, str]] = []
        for leg in legs:
            origin = self._place_ids.get(leg.origin), leg.origin_name
            # A change is the end of one leg and the start of the next.
            if not places or (origin[0] or origin[1]) != (
                places[-1][0] or places[-1][1]
            ):
                places.append(origin)
            places.append((self._place_ids.get(leg.destination), leg.destination_name))
        return places

    async def legs(self, place_ids: Sequence[str]) -> list[list[Leg]]:
        """Return the direct lines to choose from between each place and the next.

        Places within walking distance that no train joins are left out.
        """
        found = []
        for a, b in pairwise(place_ids):
            origin, destination = self.places[a], self.places[b]
            options = [
                leg
                for line in sorted(origin.lines & destination.lines)
                if (leg := await self._direct(line, origin, destination))
            ]
            if options:
                found.append(options)
            elif a == b or origin.distance_km(destination) > MAX_WALK_KM:
                raise NoDirectTrainError(origin.name, destination.name)
        if not found:  # It was all walking
            ends = self.places[place_ids[0]], self.places[place_ids[-1]]
            raise NoDirectTrainError(*(place.name for place in ends))
        return found

    async def _direct(
        self, line_id: str, origin: Place, destination: Place
    ) -> Leg | None:
        """Return the way between two places on one line, if there is one."""
        route = await self._route(line_id)
        # A line can have two stations at one place, such as the Circle at Paddington.
        options = [
            self._leg(line_id, route, a.id, b.id)
            for a in route.stations.values()
            for b in route.stations.values()
            if a.hub == origin.id and b.hub == destination.id
        ]
        # Use the one with the most trains. The Elizabeth line has a few from another
        # part of Liverpool Street. If they're the same, it's the shorter way.
        return min(
            (leg for leg in options if leg.paths),
            key=lambda leg: (
                -len(frozenset().union(*(path.trains for path in leg.paths))),
                min(len(path.stops) for path in leg.paths),
            ),
            default=None,
        )

    def _leg(
        self, line_id: str, route: LineRoute, origin: str, destination: str
    ) -> Leg:
        return Leg(
            line_id=line_id,
            line_name=self.lines[line_id].name,
            origin=origin,
            origin_name=route.stations[origin].name,
            destination=destination,
            destination_name=route.stations[destination].name,
            paths=tuple(route.paths(origin, destination)),
        )

    async def reverse(self, legs: Sequence[Leg]) -> list[Leg]:
        """Return the way back on the same lines.

        The paths are looked up, as trains can take a different route the other way.
        """
        found = []
        for leg in reversed(legs):
            route = await self._route(leg.line_id)
            paths = tuple(route.paths(leg.destination, leg.origin))
            if not paths:
                raise NoDirectTrainError(
                    leg.destination_name, leg.origin_name, leg.line_name
                )
            found.append(
                Leg(
                    line_id=leg.line_id,
                    line_name=leg.line_name,
                    origin=leg.destination,
                    origin_name=leg.destination_name,
                    destination=leg.origin,
                    destination_name=leg.origin_name,
                    paths=paths,
                )
            )
        return found


def _make_place(place_id: str, members: list[tuple[str, dict[str, Any]]]) -> Place:
    """Join the stations at one place. "London Euston" and "Euston" are "Euston"."""
    names = {station_name(stop["commonName"]) for _, stop in members}
    name = min(names, key=lambda name: (len(name), name))
    if len(names) > 1:  # "Hammersmith (H&C Line)" is only part of Hammersmith
        name = _BRACKETS.sub("", name)
    stop = members[0][1]
    return Place(
        id=place_id,
        name=name,
        lines=frozenset(line for line, _ in members),
        lat=float(stop["lat"]),
        lon=float(stop["lon"]),
    )
