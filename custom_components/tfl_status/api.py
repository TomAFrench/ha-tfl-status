"""Small async client for the parts of TfL's Unified API that we need.

Has no Home Assistant imports, so it can be used and tested by itself.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Iterable
from datetime import date
import re
from typing import Any

import aiohttp

from .models import Disruption, Line, Path, Station, parse_statuses

BASE_URL = "https://api.tfl.gov.uk"
MODES = "tube,overground,dlr,elizabeth-line,tram"
TIMEOUT = aiohttp.ClientTimeout(total=30)
# While someone waits at a form, sit out a short rate limit rather than give up.
MAX_WAITS = 3
LONGEST_WAIT = 30

_STATION_SUFFIX = re.compile(
    r"\s+(Underground Station|Rail Station|DLR Station|Tram Stop|Station)$"
)


def station_name(full_name: str) -> str:
    """Return a station's name without "Underground Station" and so on."""
    return _STATION_SUFFIX.sub("", full_name)


class TflError(Exception):
    """TfL could not be reached or sent something unusable."""


class TflRateLimitError(TflError):
    """TfL asked us to slow down."""

    def __init__(self, retry_after: float) -> None:
        """Store how long to wait."""
        super().__init__(f"Rate limited, retry after {retry_after}s")
        self.retry_after = retry_after


class TflClient:
    """Client for the TfL Unified API. No API key is needed."""

    def __init__(
        self,
        session: aiohttp.ClientSession,
        on_statuses: Callable[[str, list[dict[str, Any]]], Awaitable[None]]
        | None = None,
    ) -> None:
        """Use a shared session. Pass on_statuses to see TfL's statuses as sent."""
        self._session = session
        self._on_statuses = on_statuses
        self._few_at_once = asyncio.Semaphore(4)

    async def _get(self, path: str, **params: str) -> Any:
        try:
            async with self._session.get(
                f"{BASE_URL}/{path}", params=params, timeout=TIMEOUT
            ) as response:
                if response.status == 429:
                    header = response.headers.get("Retry-After", "")
                    raise TflRateLimitError(float(header) if header.isdigit() else 300)
                response.raise_for_status()
                return await response.json()
        except (TimeoutError, aiohttp.ClientError, ValueError) as err:
            raise TflError(f"{path}: {err or type(err).__name__}") from err

    async def _get_patiently(self, path: str) -> Any:
        """Fetch something for a form, waiting if TfL asks us to."""
        async with self._few_at_once:
            for _ in range(MAX_WAITS):
                try:
                    return await self._get(path)
                except TflRateLimitError as err:
                    if err.retry_after > LONGEST_WAIT:
                        raise
                    await asyncio.sleep(err.retry_after)
            return await self._get(path)

    async def lines(self) -> list[Line]:
        """Return every line we can track."""
        data = await self._get_patiently(f"Line/Mode/{MODES}")
        try:
            return [Line(line["id"], line["name"]) for line in data]
        except (KeyError, TypeError) as err:
            raise TflError(f"Unexpected line list: {err!r}") from err

    async def route(self, line_id: str) -> LineRoute:
        """Return the stations of a line, and the routes its trains take."""
        # One request at a time: this only runs while someone is in the config flow.
        return LineRoute(
            {
                direction: await self._get_patiently(
                    f"Line/{line_id}/Route/Sequence/{direction}"
                )
                for direction in ("inbound", "outbound")
            }
        )

    async def stops(self, line_id: str) -> list[dict[str, Any]]:
        """Return TfL's details of a line's stations."""
        return await self._get_patiently(f"Line/{line_id}/StopPoints")

    async def live(self, line_ids: Iterable[str]) -> list[Disruption]:
        """Return the current disruptions on some lines."""
        return await self._statuses(line_ids, "live", "")

    async def planned(
        self, line_ids: Iterable[str], start: date, end: date
    ) -> list[Disruption]:
        """Return the disruptions on some lines between two dates."""
        return await self._statuses(line_ids, "planned", f"/{start}/to/{end}")

    async def _statuses(
        self, line_ids: Iterable[str], feed: str, period: str
    ) -> list[Disruption]:
        wanted = sorted(set(line_ids))
        if not wanted:
            return []
        data = await self._get(f"Line/{','.join(wanted)}/Status{period}", detail="true")
        try:
            # A line that has gone missing must not look like good service.
            if missing := set(wanted) - {line["id"] for line in data}:
                raise TflError(f"No status for {', '.join(sorted(missing))}")
            # Even good service has an entry. In the planned feed, though, this could
            # just mean that nothing is planned.
            if feed == "live" and (
                empty := [line["id"] for line in data if not line["lineStatuses"]]
            ):
                raise TflError(f"Empty status for {', '.join(empty)}")
            found = parse_statuses(data)
        except (AttributeError, KeyError, TypeError, ValueError) as err:
            raise TflError(f"Unexpected status data: {err!r}") from err
        if self._on_statuses:
            await self._on_statuses(feed, data)
        return found


class LineRoute:
    """The stations and train routes of one line."""

    def __init__(self, sequences: dict[str, Any]) -> None:
        """Read TfL's route sequences, keyed by direction."""
        self.stations: dict[str, Station] = {}
        self._routes: list[tuple[str, list[str], str]] = []
        try:
            for direction, sequence in sequences.items():
                full_names = {}
                for branch in sequence["stopPointSequences"]:
                    for stop in branch["stopPoint"]:
                        full_names[stop["id"]] = stop["name"]
                        self.stations[stop["id"]] = Station(
                            stop["id"],
                            station_name(stop["name"]),
                            stop.get("topMostParentId", stop["id"]),
                        )
                for route in sequence["orderedLineRoutes"]:
                    stops = route["naptanIds"]
                    ends = f"{full_names.get(stops[0])}|{full_names.get(stops[-1])}"
                    self._routes.append((direction, stops, ends))
        except (IndexError, KeyError, TypeError) as err:
            raise TflError(f"Unexpected route data: {err!r}") from err

    def paths(self, origin: str, destination: str) -> list[Path]:
        """Return each way to go between two stations without changing train.

        Several train routes often share a path. There is more than one path where a
        line splits and joins again, such as the Northern line's Bank and Charing
        Cross branches.
        """
        found: dict[tuple[str, tuple[str, ...]], set[str]] = {}
        for direction, stops, ends in self._routes:
            # A station can come up twice: the Circle line passes Edgware Road twice.
            spans = [
                stops[i : j + 1]
                for i, first in enumerate(stops)
                if first == origin
                for j in range(i + 1, len(stops))
                if stops[j] == destination
            ]
            if spans:
                found.setdefault((direction, tuple(min(spans, key=len))), set()).add(
                    ends
                )
        return [
            Path(direction, stops, frozenset(ends))
            for (direction, stops), ends in found.items()
        ]
