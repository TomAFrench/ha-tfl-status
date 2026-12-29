"""Decides which TfL disruptions affect a journey.

Has no Home Assistant imports, so it can be used and tested by itself.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, time, timedelta
from enum import IntEnum
from itertools import pairwise
import re
from typing import Any, NamedTuple, Self
from zoneinfo import ZoneInfo

from .const import (
    CONF_DAYS,
    CONF_LEAD_MINUTES,
    CONF_LEGS,
    CONF_WINDOW_END,
    CONF_WINDOW_START,
    WEEKDAYS,
)

LONDON = ZoneInfo("Europe/London")

GOOD_SERVICE = {10, 18}
SERVICE_CLOSED = 20  # The normal state overnight, so not a disruption.
_STRIKE = re.compile(r"\bstrikes?\b|\bindustrial action\b", re.IGNORECASE)
# TfL repeats a closure for each night, split at midnight: 23:30-23:59, 00:00-01:29.
_PERIOD_GAP = timedelta(minutes=2)
_DAY = timedelta(days=1)
_ANY_TIME = datetime.max.replace(tzinfo=UTC)
# Some trains run past a station that others stop at. Usually it's the same track, so
# a closure there affects them all. The exception is the Northern line, where trains on
# the Bank branch run between these two stations without going near the third.
_CAMDEN_TOWN, _EUSTON = "940GZZLUCTN", "940GZZLUEUS"
_MORNINGTON_CRESCENT = "940GZZLUMTC"

type Period = tuple[datetime, datetime]


class Level(IntEnum):
    """How bad a disruption is. TfL's own severity numbers are not in order."""

    GOOD_SERVICE = 0
    MINOR = 1
    SEVERE = 2
    NO_SERVICE = 3


_LEVELS = {
    0: Level.SEVERE,  # Special Service: how TfL lists strikes
    1: Level.NO_SERVICE,  # Closed
    2: Level.NO_SERVICE,  # Suspended
    3: Level.NO_SERVICE,  # Part Suspended
    4: Level.NO_SERVICE,  # Planned Closure
    5: Level.NO_SERVICE,  # Part Closure
    6: Level.SEVERE,  # Severe Delays
    8: Level.NO_SERVICE,  # Bus Service
    11: Level.NO_SERVICE,  # Part Closed
    15: Level.SEVERE,  # Diverted
    16: Level.NO_SERVICE,  # Not Running
    20: Level.NO_SERVICE,  # Service Closed, which only counts during a strike
}


@dataclass(frozen=True)
class Line:
    """A TfL line."""

    id: str
    name: str


@dataclass(frozen=True)
class Station:
    """A station on one line. The hub is shared by its other lines' stations."""

    id: str
    name: str
    hub: str


@dataclass(frozen=True)
class Path:
    """The stations a train calls at between two stations, in order."""

    direction: str
    stops: tuple[str, ...]
    trains: frozenset[
        str
    ]  # "first station|last station" of the trains that go this way

    def is_blocked_by(self, route: AffectedRoute) -> bool:
        """Return whether a disrupted route covers track on this path.

        Two neighbouring stations must be listed. One alone is not enough: the
        closure may start there and run the other way.
        """
        if route.direction != self.direction:
            return False
        if not route.stops:
            return route.train in self.trains
        return any(
            a in route.stops
            and b in route.stops
            and not (
                {a, b} == {_CAMDEN_TOWN, _EUSTON}
                and _MORNINGTON_CRESCENT in route.stops
            )
            for a, b in pairwise(self.stops)
        )

    def shares_trains_with(self, route: AffectedRoute) -> bool:
        """Return whether a disrupted route's trains also serve this path."""
        return route.direction == self.direction and route.train in self.trains


@dataclass(frozen=True)
class AffectedRoute:
    """A train route that a disruption affects, and the stations listed for it."""

    direction: str
    train: str
    stops: frozenset[str]


@dataclass(frozen=True)
class Disruption:
    """One TfL disruption."""

    line_id: str
    line_name: str
    severity: int
    description: str
    reason: str
    realtime: bool
    periods: tuple[Period, ...]
    routes: tuple[AffectedRoute, ...]  # Empty if TfL gave no detail: the whole line

    @property
    def level(self) -> Level:
        """Return how bad this is."""
        return _LEVELS.get(self.severity, Level.MINOR)

    @property
    def is_strike(self) -> bool:
        """Return whether TfL's text mentions a strike."""
        return bool(_STRIKE.search(self.reason))

    @property
    def key(self) -> tuple[str, int, str]:
        """Identify this disruption across TfL's entries and feeds.

        TfL may use the same text for severe delays in one place and minor elsewhere.
        """
        return (self.line_id, self.severity, self.reason)

    def overlaps(self, start: datetime, end: datetime) -> bool:
        """Return whether this applies at any time in a period."""
        return not self.periods or any(a <= end and b >= start for a, b in self.periods)

    def as_dict(self) -> dict[str, str]:
        """Return the parts to show to people."""
        return {
            "line": self.line_name,
            "status": self.description,
            "level": self.level.name.lower(),
            "reason": self.reason,
        }


@dataclass(frozen=True)
class Leg:
    """A part of a journey on one line."""

    line_id: str
    line_name: str
    origin: str
    origin_name: str
    destination: str
    destination_name: str
    paths: tuple[Path, ...]

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> Self:
        """Load from stored config."""
        paths = tuple(
            Path(p["direction"], tuple(p["stops"]), frozenset(p["trains"]))
            for p in data["paths"]
        )
        return cls(**{**data, "paths": paths})

    def as_dict(self) -> dict[str, Any]:
        """Return JSON-friendly config to store."""
        return {
            **vars(self),
            "paths": [
                {
                    "direction": p.direction,
                    "stops": list(p.stops),
                    "trains": sorted(p.trains),
                }
                for p in self.paths
            ],
        }

    def paths_hit_by(self, disruption: Disruption) -> frozenset[int]:
        """Return which of the paths a disruption affects, by their positions."""
        if disruption.line_id != self.line_id:
            return frozenset()
        everywhere = disruption.is_strike or not disruption.routes
        return frozenset(
            i
            for i, path in enumerate(self.paths)
            if everywhere
            or any(path.is_blocked_by(route) for route in disruption.routes)
        )

    def is_thinned_by(self, disruption: Disruption) -> bool:
        """Return whether trains for this part are affected elsewhere on the line."""
        return disruption.line_id == self.line_id and any(
            path.shares_trains_with(route) or path.is_blocked_by(route)
            for path in self.paths
            for route in disruption.routes
        )


class Impact(NamedTuple):
    """How bad things are for a journey, and because of what, worst first."""

    level: Level
    disruptions: list[Disruption]


@dataclass(frozen=True)
class Trip:
    """One day's travel window."""

    day: date
    start: datetime
    end: datetime
    alert_from: datetime


@dataclass(frozen=True)
class Journey:
    """A journey in one direction, on one or more lines, at set times."""

    legs: tuple[Leg, ...]
    days: frozenset[int]
    window_start: time
    window_end: time
    lead: timedelta

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> Self:
        """Load from stored config."""
        return cls(
            legs=tuple(Leg.from_dict(leg) for leg in data[CONF_LEGS]),
            days=frozenset(WEEKDAYS.index(day) for day in data[CONF_DAYS]),
            window_start=time.fromisoformat(data[CONF_WINDOW_START]),
            window_end=time.fromisoformat(data[CONF_WINDOW_END]),
            lead=timedelta(minutes=data[CONF_LEAD_MINUTES]),
        )

    @property
    def line_ids(self) -> set[str]:
        """Return the lines used."""
        return {leg.line_id for leg in self.legs}

    def impact(
        self,
        disruptions: Iterable[Disruption],
        start: datetime | None = None,
        end: datetime | None = None,
    ) -> Impact:
        """Return the worst that disruptions do to the journey in a period.

        Without a period, it's the worst at any time.
        """
        disruptions = list(disruptions)
        hits = self._hits(disruptions)
        level, found = Level.GOOD_SERVICE, set[int]()
        for when in _moments(disruptions, start, end):
            level_then, found_then = self._impact_at(hits, when)
            level = max(level, level_then)
            found |= found_then
        return Impact(
            level,
            sorted(
                (d for i, d in enumerate(disruptions) if i in found),
                key=lambda d: -d.level,
            ),
        )

    def _hits(
        self, disruptions: list[Disruption]
    ) -> list[list[tuple[int, Disruption, frozenset[int]]]]:
        """Return the disruptions to each leg, with the paths that they affect."""
        return [
            [
                (i, d, paths)
                for i, d in enumerate(disruptions)
                if (paths := leg.paths_hit_by(d))
            ]
            for leg in self.legs
        ]

    def _impact_at(
        self,
        hits: list[list[tuple[int, Disruption, frozenset[int]]]],
        when: datetime,
    ) -> tuple[Level, set[int]]:
        """Return how bad things are at one time, and which disruptions are why.

        If only one of a line's two branches is affected, trains still run on the
        other. If both are, it's as bad as the better one.
        """
        worst, found = Level.GOOD_SERVICE, set[int]()
        for leg, leg_hits in zip(self.legs, hits, strict=True):
            current = [hit for hit in leg_hits if hit[1].overlaps(when, when)]
            levels = [
                max((d.level for _, d, paths in current if i in paths), default=None)
                for i in range(len(leg.paths))
            ]
            known = [level for level in levels if level is not None]
            if known and len(known) == len(levels):
                worst = max(worst, min(known))
                found |= {i for i, _, _ in current}
        return worst, found

    def blocking(self, disruptions: Iterable[Disruption]) -> list[Disruption]:
        """Return the disruptions that ever affect the journey itself, worst first."""
        return self.impact(disruptions).disruptions

    def blocked_periods(self, disruptions: list[Disruption]) -> set[tuple[int, Period]]:
        """Return the periods that affect the journey, by position of disruption."""
        hits = self._hits(disruptions)
        relevant = {i: d for leg_hits in hits for i, d, _ in leg_hits}
        return {
            (i, period)
            for i, d in relevant.items()
            for period in d.periods
            if any(
                i in self._impact_at(hits, when)[1]
                for when in _moments(relevant.values(), *period)
            )
        }

    def knock_ons(self, disruptions: Iterable[Disruption]) -> list[Disruption]:
        """Return disruptions elsewhere that may mean fewer trains."""
        disruptions = list(disruptions)
        blocking = self.blocking(disruptions)
        return [
            d
            for d in disruptions
            if d not in blocking and any(leg.is_thinned_by(d) for leg in self.legs)
        ]

    def trips(self, first: date, last: date) -> Iterable[Trip]:
        """Return the trips that start in a range of days."""
        day = first
        while day <= last:
            if day.weekday() in self.days:
                start = datetime.combine(day, self.window_start, LONDON)
                end = datetime.combine(day, self.window_end, LONDON)
                if end <= start:  # Past midnight
                    end = datetime.combine(
                        day + timedelta(days=1), self.window_end, LONDON
                    )
                # Subtract in real time, so a clock change does not move it.
                alert_from = datetime.fromtimestamp(
                    start.timestamp() - self.lead.total_seconds(), LONDON
                )
                yield Trip(day, start, end, alert_from)
            day += timedelta(days=1)

    def current_trip(self, now: datetime) -> Trip | None:
        """Return the trip that is coming up or under way, if there is one."""
        today = now.astimezone(LONDON).date()
        nearby = self.trips(today - timedelta(days=1), today + timedelta(days=1))
        return next((t for t in nearby if t.alert_from <= now <= t.end), None)

    def next_change(self, now: datetime) -> datetime | None:
        """Return when an alert window next opens or closes."""
        today = now.astimezone(LONDON).date()
        nearby = self.trips(today - timedelta(days=1), today + timedelta(days=8))
        return min(
            (t for trip in nearby for t in (trip.alert_from, trip.end) if t > now),
            default=None,
        )

    def hits_travel_times(self, period: Period) -> bool:
        """Return whether a period overlaps any trip."""
        start, end = period
        trips = self.trips(
            start.astimezone(LONDON).date() - timedelta(days=1),
            end.astimezone(LONDON).date(),
        )
        return any(trip.start < end and trip.end > start for trip in trips)


def _moments(
    disruptions: Iterable[Disruption], start: datetime | None, end: datetime | None
) -> set[datetime]:
    """Return every time in a period when things could get worse.

    That's only when something starts, so there's no need to look in between.
    """
    starts = {a for d in disruptions for a, _ in d.periods}
    if start is None or end is None:
        return starts or {_ANY_TIME}
    return {start, *(a for a in starts if start < a <= end)}


def commute_trips(
    outbound: Journey, inbound: Journey, now: datetime
) -> tuple[Trip | None, Trip | None]:
    """Return today's trips there and back, leaving out any that are over.

    The way back is the first one that starts within a day of setting off, so this
    also works for night shifts. Days with no trip there don't count.
    """
    today = now.astimezone(LONDON).date()
    for there in outbound.trips(today - timedelta(days=1), today):
        returns = inbound.trips(there.day, there.day + timedelta(days=1))
        back = next(
            (t for t in returns if timedelta() < t.start - there.start < _DAY), None
        )
        left = (
            there if there.end > now else None,
            back if back and back.end > now else None,
        )
        if any(left):
            return left
    return None, None


def parse_statuses(lines: list[dict[str, Any]]) -> list[Disruption]:
    """Read TfL's line statuses, leaving out lines with good service.

    TfL can repeat a disruption for each branch and direction, so these are merged.
    """
    found = []
    for line in lines:
        for status in line["lineStatuses"]:
            severity = status["statusSeverity"]
            description = status["statusSeverityDescription"]
            reason = " ".join((status.get("reason") or description).split())
            if severity in GOOD_SERVICE or (
                severity == SERVICE_CLOSED and not _STRIKE.search(reason)
            ):
                continue
            detail = status.get("disruption") or {}
            disruption = Disruption(
                line_id=line["id"],
                line_name=line["name"],
                severity=severity,
                description=description,
                reason=reason,
                realtime=detail.get("category") == "RealTime",
                periods=_parse_periods(status.get("validityPeriods") or []),
                routes=tuple(
                    AffectedRoute(
                        route["direction"],
                        f"{route.get('originationName')}|{route.get('destinationName')}",
                        frozenset(
                            entry["stopPoint"]["naptanId"]
                            for entry in route.get("routeSectionNaptanEntrySequence")
                            or []
                        ),
                    )
                    for route in detail.get("affectedRoutes") or []
                ),
            )
            found.append(disruption)
    return merge(found)


def merge(disruptions: Iterable[Disruption]) -> list[Disruption]:
    """Join entries for the same disruption, keeping all of their routes and periods."""
    merged: dict[tuple[str, int, str], Disruption] = {}
    for d in disruptions:
        if seen := merged.get(d.key):
            # Nothing listed means all of it, for both routes and periods.
            d = replace(
                seen,
                realtime=seen.realtime and d.realtime,
                routes=tuple(dict.fromkeys(seen.routes + d.routes))
                if seen.routes and d.routes
                else (),
                periods=_merge_periods(seen.periods + d.periods)
                if seen.periods and d.periods
                else (),
            )
        merged[d.key] = d
    return list(merged.values())


def _parse_periods(periods: list[dict[str, Any]]) -> tuple[Period, ...]:
    return _merge_periods(
        (datetime.fromisoformat(p["fromDate"]), datetime.fromisoformat(p["toDate"]))
        for p in periods
    )


def _merge_periods(periods: Iterable[Period]) -> tuple[Period, ...]:
    """Join periods that overlap or run on from each other."""
    joined: list[Period] = []
    for start, end in sorted(periods):
        if joined and start - joined[-1][1] <= _PERIOD_GAP:
            joined[-1] = (joined[-1][0], max(end, joined[-1][1]))
        else:
            joined.append((start, end))
    return tuple(joined)
