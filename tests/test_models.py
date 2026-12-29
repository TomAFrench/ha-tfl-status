"""Tests of the matching, against real TfL data where there is some."""

from dataclasses import replace
from datetime import UTC, date, datetime, time
from typing import Any

import pytest

from custom_components.tfl_status.api import TflError
from custom_components.tfl_status.models import (
    LONDON,
    Journey,
    Leg,
    Level,
    commute_trips,
    merge,
    parse_statuses,
)

from .conftest import (
    BETHNAL_GREEN,
    CENTRAL_TO_WORK,
    EDMONTON_TO_WORK,
    HACKNEY_DOWNS,
    LIVERPOOL_ST,
    WEAVER_TO_HOME,
    WEAVER_TO_WORK,
    LineRoute,
    line_route,
    load,
    make_journey,
    make_leg,
    status,
)


def weaver(*statuses: dict[str, Any]) -> list:
    """Parse some statuses for the Weaver line."""
    return parse_statuses(
        [{"id": "weaver", "name": "Weaver", "lineStatuses": list(statuses)}]
    )


def route(direction: str, train: str, *stops: str) -> dict[str, Any]:
    """Make an affected route."""
    first, last = train.split("|")
    return {
        "direction": direction,
        "originationName": first,
        "destinationName": last,
        "routeSectionNaptanEntrySequence": [
            {"ordinal": i, "stopPoint": {"naptanId": stop}}
            for i, stop in enumerate(stops)
        ],
    }


def starts(disruptions: list) -> set[str]:
    """Return a recognisable part of each reason."""
    return {d.reason.split(": ")[1][:40] for d in disruptions}


def test_real_planned_closures() -> None:
    """Only the closure of the stretch counts, not those that end at one station."""
    planned = parse_statuses(load("planned"))
    journey = make_journey(WEAVER_TO_WORK)
    assert starts(journey.blocking(planned)) == {
        "Sunday 3 January, until 1015, no service"
    }
    assert starts(journey.knock_ons(planned)) == {
        "Sunday 24 January, no service between Ha",
        "Tuesday 5, Wednesday 6 and Thursday 7 Ja",
        "Monday 1, Tuesday 2, Wednesday 3 and Thu",
        "Monday 15, Tuesday 16, Wednesday 17 and ",
    }


def test_real_data_across_two_lines() -> None:
    """A journey with a change is affected by both of its lines."""
    planned = parse_statuses(load("planned"))
    journey = make_journey(WEAVER_TO_WORK, CENTRAL_TO_WORK)
    found = journey.blocking(planned)
    assert {d.line_id for d in found} == {"weaver", "central"}
    assert sum(d.is_strike for d in found) == 2
    assert [d.level for d in found] == sorted((d.level for d in found), reverse=True)
    # It ends at Oxford Circus, so a closure from Marble Arch onwards doesn't block it.
    assert "Sunday 31 January, between 0215 and 0445" in starts(
        journey.knock_ons(planned)
    )


def test_periods_split_at_midnight_are_joined() -> None:
    """TfL lists each night as two periods."""
    found = make_journey(EDMONTON_TO_WORK).blocking(parse_statuses(load("planned")))
    closure = next(d for d in found if "Tuesday 5, Wednesday 6" in d.reason)
    assert [(a.day, a.hour, b.day, b.hour) for a, b in closure.periods] == [
        (5, 22, 6, 1),
        (6, 22, 7, 1),
        (7, 22, 8, 1),
    ]


def test_one_direction_only() -> None:
    """Delays towards Liverpool Street do not affect the way home."""
    found = weaver(
        status(
            routes=[
                route(
                    "inbound",
                    "Chingford Rail Station|London Liverpool Street Rail Station",
                    BETHNAL_GREEN,
                    LIVERPOOL_ST,
                )
            ]
        )
    )
    assert make_journey(WEAVER_TO_WORK).blocking(found)
    assert not make_journey(WEAVER_TO_HOME).blocking(found)
    assert not make_journey(WEAVER_TO_HOME).knock_ons(found)


@pytest.mark.parametrize(
    ("severity", "level"),
    [
        (0, Level.SEVERE),
        (2, Level.NO_SERVICE),
        (6, Level.SEVERE),
        (7, Level.MINOR),
        (8, Level.NO_SERVICE),
        (9, Level.MINOR),
        (99, Level.MINOR),
    ],
)
def test_levels(severity: int, level: Level) -> None:
    """TfL's numbers are ranked, and one we don't know still counts."""
    found = make_journey(WEAVER_TO_WORK).blocking(weaver(status(severity)))
    assert [d.level for d in found] == [level]


@pytest.mark.parametrize("severity", [10, 18, 20])
def test_not_disruptions(severity: int) -> None:
    """Good service, and the normal overnight closure, are ignored."""
    assert weaver(status(severity)) == []


def test_route_without_stations() -> None:
    """If a route lists no stations, it matters if its trains are ours."""
    journey = make_journey(WEAVER_TO_WORK)
    end = "London Liverpool Street Rail Station"
    ours = route("inbound", f"Cheshunt Rail Station|{end}")
    other = route("inbound", f"Elsewhere Rail Station|{end}")
    assert journey.blocking(weaver(status(routes=[ours])))
    assert not journey.blocking(weaver(status(routes=[other])))
    assert not journey.knock_ons(weaver(status(routes=[other])))


def test_strike_always_counts() -> None:
    """A strike matters even if TfL lists somewhere else. A lookalike word does not."""
    journey = make_journey(WEAVER_TO_WORK)
    routes = [route("inbound", "A|B", "x", "y")]
    assert journey.blocking(weaver(status(reason="STRIKE action", routes=routes)))
    assert not journey.blocking(weaver(status(reason="striker", routes=routes)))


def test_other_branch_still_runs() -> None:
    """If only one Northern line branch is shut, trains run on the other."""
    camden, kennington = "940GZZLUCTN", "940GZZLUKNG"
    paths = line_route("northern").paths(camden, kennington)
    assert len(paths) == 2
    journey = make_journey(("northern", camden, kennington))

    def shut(*affected: Any) -> list:
        routes = [route(p.direction, "A|B", *p.stops[3:6]) for p in affected]
        return parse_statuses(
            [
                {
                    "id": "northern",
                    "name": "Northern",
                    "lineStatuses": [status(5, routes=routes)],
                }
            ]
        )

    assert not journey.blocking(shut(paths[0]))
    assert journey.knock_ons(shut(paths[0]))
    assert journey.blocking(shut(*paths))


CAMDEN, KENNINGTON = "940GZZLUCTN", "940GZZLUKNG"


def northern(*statuses: dict[str, Any]) -> list:
    """Parse some statuses for the Northern line."""
    return parse_statuses(
        [{"id": "northern", "name": "Northern", "lineStatuses": list(statuses)}]
    )


def branches() -> list[Any]:
    """Return the ways from Camden Town to Kennington: via Bank, and Charing Cross."""
    paths = line_route("northern").paths(CAMDEN, KENNINGTON)
    return sorted(paths, key=lambda path: "940GZZLUMTC" in path.stops)


def test_whole_branch_shut() -> None:
    """The branches share some stations, but shutting one doesn't shut the other."""
    journey = make_journey(("northern", CAMDEN, KENNINGTON))
    for path in branches():
        shut = northern(status(5, routes=[route(path.direction, "A|B", *path.stops)]))
        assert not journey.blocking(shut)
        assert journey.knock_ons(shut)
    # With only one way to go, it does.
    bank, _ = branches()
    to_bank = make_journey(("northern", CAMDEN, "940GZZLUBNK"))
    assert to_bank.blocking(
        northern(status(5, routes=[route(bank.direction, "A|B", *bank.stops)]))
    )


def test_both_branches_affected_separately() -> None:
    """Two entries that each cover one branch add up, but only while both apply."""
    journey = make_journey(("northern", CAMDEN, KENNINGTON))
    bank, cross = branches()

    def pair(day: str) -> list:
        return northern(
            status(
                5,
                "Bank branch shut",
                [("2027-01-04T05:00:00Z", "2027-01-04T12:00:00Z")],
                [route(bank.direction, "A|B", *bank.stops[3:6])],
            ),
            status(
                9,
                "Charing Cross branch slow",
                [(f"2027-01-{day}T08:00:00Z", f"2027-01-{day}T20:00:00Z")],
                [route(cross.direction, "A|B", *cross.stops[3:6])],
            ),
        )

    def level(first: int, last: int) -> Level:
        start, end = (datetime(2027, 1, 4, h, tzinfo=UTC) for h in (first, last))
        return journey.impact(pair("04"), start, end).level

    assert len(journey.blocking(pair("04"))) == 2
    assert journey.knock_ons(pair("04")) == []
    assert level(6, 10) == Level.MINOR  # You can still go by the slow one
    assert level(6, 7) == Level.GOOD_SERVICE
    assert level(13, 14) == Level.GOOD_SERVICE
    assert journey.blocking(pair("05")) == []


def test_same_text_with_two_severities() -> None:
    """TfL could use one text for severe delays here and minor delays elsewhere."""
    text = "Severe delays at one end, minor on the rest"
    here = route("inbound", "A|B", BETHNAL_GREEN, LIVERPOOL_ST)
    elsewhere = route("inbound", "A|B", "x", "y")
    entries = [status(6, text, routes=[here]), status(9, text, routes=[elsewhere])]
    for ordered in (entries, entries[::-1]):
        # Joining the live and planned entries must keep both as well.
        found = merge(weaver(*ordered) * 2)
        assert make_journey(WEAVER_TO_WORK).impact(found).level == Level.SEVERE
        assert len(found) == 2


def test_strike_while_closed() -> None:
    """The line being shut is only normal if it isn't because of a strike."""
    (found,) = weaver(status(20, "No service due to strike action"))
    assert found.level == Level.NO_SERVICE


def test_alert_time_when_the_clocks_change() -> None:
    """The alert is that long before in real time, even if the clocks go forward."""
    journey = make_journey(
        WEAVER_TO_WORK, days=frozenset({6}), window_start=time(2, 15)
    )
    # At 01:00 on 28 March it becomes 02:00.
    (trip,) = journey.trips(date(2027, 3, 28), date(2027, 3, 28))
    assert trip.start.timestamp() - trip.alert_from.timestamp() == 90 * 60


def test_next_change_is_also_the_end() -> None:
    """During a trip, the next change is when it ends."""
    now = datetime(2027, 1, 4, 8, tzinfo=UTC)
    end = datetime(2027, 1, 4, 9, 30, tzinfo=UTC)
    assert make_journey(WEAVER_TO_WORK).next_change(now) == end


def test_repeats_are_merged() -> None:
    """TfL can list a closure once for each branch."""
    a, b = route("inbound", "A|B", "x", "y"), route("inbound", "C|D", "y", "z")
    (merged,) = weaver(status(routes=[a]), status(routes=[b]))
    assert len(merged.routes) == 2
    # If one gives no detail it means the whole line, so that has to win.
    (merged,) = weaver(status(routes=[a]), status())
    assert merged.routes == ()


def test_leg_survives_storage() -> None:
    """A leg is the same after being saved."""
    leg = make_leg(*WEAVER_TO_WORK)
    assert Leg.from_dict(leg.as_dict()) == leg


def test_train_that_calls_twice() -> None:
    """On a loop, you'd board the second time round, not the first."""
    ids = ["A", "B", "C", "A", "D"]
    sequence = {
        "stopPointSequences": [{"stopPoint": [{"id": i, "name": i} for i in ids]}],
        "orderedLineRoutes": [{"naptanIds": ids}],
    }
    (path,) = LineRoute({"outbound": sequence}).paths("A", "D")
    assert path.stops == ("A", "D")


def test_no_direct_train() -> None:
    """Chingford to Enfield Town needs a change at Hackney Downs."""
    assert line_route("weaver").paths("910GCHINGFD", "910GENFLDTN") == []


def test_bad_route_data() -> None:
    """Unexpected data gives our own error."""
    with pytest.raises(TflError):
        LineRoute({"inbound": {}})


def alert_window(journey: Journey, *when: int) -> tuple[datetime, datetime] | None:
    """Return the alert window at a UTC time, in UTC."""
    trip = journey.current_trip(datetime(*when, tzinfo=UTC))
    return trip and (trip.alert_from.astimezone(UTC), trip.end.astimezone(UTC))


def test_alert_window() -> None:
    """It opens at the lead time, closes when travel ends, and skips weekends."""
    journey = make_journey(WEAVER_TO_WORK)
    window = (
        datetime(2027, 1, 4, 5, 30, tzinfo=UTC),
        datetime(2027, 1, 4, 9, 30, tzinfo=UTC),
    )
    assert alert_window(journey, 2027, 1, 4, 5, 29) is None
    assert alert_window(journey, 2027, 1, 4, 5, 30) == window
    assert alert_window(journey, 2027, 1, 4, 9, 31) is None
    assert alert_window(journey, 2027, 1, 3, 8) is None  # Sunday
    # Friday, after travel: the next window is on Monday.
    friday = datetime(2027, 1, 1, 12, tzinfo=UTC)
    assert journey.next_change(friday) == window[0]


def test_alert_window_in_summer() -> None:
    """Times are London times, so an hour earlier in UTC."""
    window = alert_window(make_journey(WEAVER_TO_WORK), 2027, 7, 5, 5)
    assert window and window[0] == datetime(2027, 7, 5, 4, 30, tzinfo=UTC)


def test_alert_window_past_midnight() -> None:
    """A Friday night trip runs into Saturday."""
    journey = make_journey(
        WEAVER_TO_WORK, days=frozenset({4}), window_start=time(23), window_end=time(1)
    )
    assert alert_window(journey, 2027, 1, 2, 0, 30)
    assert alert_window(journey, 2027, 1, 1, 0, 30) is None


def test_commute_trips() -> None:
    """The way back follows the way there, even overnight."""
    there = make_journey(WEAVER_TO_WORK)
    back = make_journey(WEAVER_TO_WORK, window_start=time(16, 30), window_end=time(19))

    def starts_at(out: Journey, home: Journey, *when: int) -> list[str | None]:
        now = datetime(2027, 1, *when, tzinfo=LONDON)
        return [
            f"{t.start:%a %H}" if t else None for t in commute_trips(out, home, now)
        ]

    assert starts_at(there, back, 4, 3) == ["Mon 07", "Mon 16"]
    assert starts_at(there, back, 4, 12) == [None, "Mon 16"]
    assert starts_at(there, back, 4, 20) == [None, None]
    assert starts_at(there, back, 9, 8) == [None, None]  # Saturday
    # Home after midnight belongs to the day before.
    late = replace(back, window_start=time(23), window_end=time(1))
    assert starts_at(there, late, 5, 0, 30) == [None, "Mon 23"]
    assert starts_at(there, late, 5, 2) == ["Tue 07", "Tue 23"]
    # A night shift: there on Friday evening, back on Saturday morning.
    evening = replace(back, days=frozenset({4}))
    morning = replace(there, days=frozenset(range(7)))
    assert starts_at(evening, morning, 8, 6) == ["Fri 16", "Sat 07"]
    assert starts_at(evening, morning, 9, 6) == [None, "Sat 07"]
    # Working from home on Mondays: the way back alone isn't a commute.
    assert starts_at(replace(there, days=frozenset({1})), back, 4, 12) == [None, None]


def test_hits_travel_times() -> None:
    """A closure counts if it touches a trip on any day that it covers."""
    journey = make_journey(WEAVER_TO_WORK)

    def hits(start: tuple[int, ...], end: tuple[int, ...]) -> bool:
        return journey.hits_travel_times(
            (datetime(*start, tzinfo=UTC), datetime(*end, tzinfo=UTC))
        )

    assert not hits((2027, 1, 18, 23, 30), (2027, 1, 19, 1, 29))
    assert hits((2027, 1, 18, 9), (2027, 1, 18, 12))
    assert hits((2027, 1, 16, 4), (2027, 1, 20, 4))  # Saturday to Wednesday
    assert not hits((2027, 1, 16, 4), (2027, 1, 18, 1, 29))  # The weekend


def test_stations_are_named_for_people() -> None:
    """The words that TfL adds are removed."""
    assert line_route("weaver").stations[HACKNEY_DOWNS].name == "Hackney Downs"
