"""Tests of which of TfL's entries become one event in the calendar.

The texts are TfL's, shortened, from its list of planned works on 29 December 2026.
"""

from dataclasses import replace
from datetime import UTC, datetime, time, timedelta
from itertools import permutations

from homeassistant.components.calendar import CalendarEvent
import pytest

from custom_components.tfl_status.calendar import _Listing, planned_events
from custom_components.tfl_status.models import (
    AffectedRoute,
    Disruption,
    Journey,
    Leg,
    Path,
)

WEDNESDAY = datetime(2027, 1, 20, tzinfo=UTC)
BAKERLOO = (
    "BAKERLOO LINE: No service between Queens Park and Harrow & Wealdstone. There will "
    "also be no LIONESS LINE service between Euston and Watford Junction."
)
LIONESS = (
    "LIONESS LINE: No service between Euston and Watford Junction. There will also be "
    "no BAKERLOO LINE service between Queens Park and Harrow & Wealdstone."
)
DISTRICT_EAST = (
    "DISTRICT LINE: No westbound service from Upney to East Ham. There will also be no "
    "HAMMERSMITH & CITY LINE services between Moorgate and Barking."
)
HAMMERSMITH = (
    "HAMMERSMITH & CITY LINE: No service between Moorgate and Barking. There will also "
    "be no DISTRICT LINE service between East Ham and Barking / Upney."
)
DISTRICT_WEST = (
    "DISTRICT LINE: No service between Turnham Green and Richmond. There will also be "
    "no MILDMAY LINE service between South Acton and Richmond."
)
MILDMAY = "MILDMAY LINE: No service between Camden Road and Stratford."
STRIKE = "TUBE STRIKE: Some drivers are planning to take strike action."


def listed(
    line: str,
    reason: str,
    *hours: tuple[float, float],
    description: str = "Part Closure",
    severity: int = 5,
) -> Disruption:
    """Make an entry for a whole line, at hours counted from Wednesday at midnight."""
    return Disruption(
        line_id=line.lower().replace(" & ", "-"),
        line_name=line,
        severity=severity,
        description=description,
        reason=reason,
        realtime=False,
        periods=tuple(
            (WEDNESDAY + timedelta(hours=a), WEDNESDAY + timedelta(hours=b))
            for a, b in hours or [(0, 24)]
        ),
        routes=(),
    )


def journey(*lines: str, start: int = 7, end: int = 9) -> Journey:
    """Make a weekday journey that uses some lines."""
    path = Path("outbound", ("a", "b"), frozenset({"train"}))
    return Journey(
        legs=tuple(
            Leg(line.lower().replace(" & ", "-"), line, "a", "A", "b", "B", (path,))
            for line in lines
        ),
        days=frozenset(range(5)),
        window_start=time(start),
        window_end=time(end),
        lead=timedelta(minutes=90),
    )


def in_any_order(*entries: Disruption) -> list[CalendarEvent]:
    """Return the events, having checked that TfL's order makes no difference."""
    lines = dict.fromkeys(entry.line_name for entry in entries)
    # A journey for each, as lines on one journey can hide each other's closures
    journeys = {line: journey(line) for line in lines}
    results = [planned_events(journeys, list(p)) for p in permutations(entries)]
    assert all(result == results[0] for result in results)
    return results[0]


def hours(event: CalendarEvent) -> tuple[float, float]:
    """Return when an event is, in hours from Wednesday at midnight."""
    hour = timedelta(hours=1)
    return (event.start - WEDNESDAY) / hour, (event.end - WEDNESDAY) / hour


def summaries(events: list[CalendarEvent]) -> list[str]:
    """Return the titles, in alphabetical order."""
    return sorted(event.summary for event in events)


# Closures


def test_listed_twice_word_for_word() -> None:
    """TfL does this with the District line."""
    entry = listed("District", DISTRICT_EAST)
    (event,) = in_any_order(entry, entry)
    assert event.summary == "District: Part Closure"
    assert event.description.count(DISTRICT_EAST) == 1


@pytest.mark.parametrize(
    ("one", "two", "summary"),
    [
        (("Bakerloo", BAKERLOO), ("Lioness", LIONESS), "Bakerloo, Lioness"),
        (
            ("District", DISTRICT_EAST),
            ("Hammersmith & City", HAMMERSMITH),
            "District, Hammersmith & City",
        ),
    ],
)
def test_works_that_close_two_lines(one, two, summary) -> None:
    """Each line's text mentions the other. Both are kept, as they differ."""
    (event,) = in_any_order(listed(*one), listed(*two))
    assert event.summary == f"{summary}: Part Closure"
    assert one[1] in event.description
    assert two[1] in event.description


def test_lines_with_line_in_their_name() -> None:
    """TfL calls it the "Elizabeth line", but others are just "Central"."""
    (event,) = in_any_order(
        listed("Elizabeth line", "There will also be no DISTRICT LINE service."),
        listed("District", "There will also be no ELIZABETH LINE service."),
    )
    assert event.summary == "District, Elizabeth line: Part Closure"


def test_works_that_close_three_lines() -> None:
    """The middle line links the other two, wherever it is in the list."""
    (event,) = in_any_order(
        listed("Bakerloo", "There will also be no CENTRAL LINE service."),
        listed(
            "Central",
            "There will also be no BAKERLOO LINE service. "
            "There will also be no DISTRICT LINE service.",
        ),
        listed("District", "There will also be no CENTRAL LINE service."),
    )
    assert event.summary == "Bakerloo, Central, District: Part Closure"


def test_only_one_text_mentions_the_other() -> None:
    """The Mildmay line has its own works elsewhere at the same time."""
    events = in_any_order(listed("District", DISTRICT_WEST), listed("Mildmay", MILDMAY))
    assert summaries(events) == ["District: Part Closure", "Mildmay: Part Closure"]


def test_a_line_that_still_runs_is_not_closed() -> None:
    """Being mentioned isn't enough."""
    events = in_any_order(
        listed("Bakerloo", "No service. CENTRAL LINE services operate."),
        listed("Central", "No service. BAKERLOO LINE services operate."),
    )
    assert len(events) == 2


def test_unrelated_works_at_the_same_time() -> None:
    """Most weekend works have the same times, even two on one line."""
    events = in_any_order(
        listed("District", DISTRICT_EAST),
        listed("District", DISTRICT_WEST),
        listed("Central", "CENTRAL LINE: No service."),
    )
    assert len(events) == 3


def test_related_works_at_different_times() -> None:
    """One event would be wrong for one of the lines."""
    events = in_any_order(
        listed("Bakerloo", BAKERLOO, (0, 24)), listed("Lioness", LIONESS, (0, 12))
    )
    assert {event.summary: hours(event) for event in events} == {
        "Bakerloo: Part Closure": (0, 24),
        "Lioness: Part Closure": (0, 12),
    }


def test_each_night_is_separate() -> None:
    """Works on several nights have one text, but trains run in between."""
    nights = ((22, 25), (46, 49), (70, 73))
    events = in_any_order(listed("Central", "Works.", *nights))
    assert [hours(event) for event in events] == list(nights)
    assert len({event.uid for event in events}) == 3


def test_each_night_of_works_that_close_two_lines() -> None:
    """Nights are matched with each other."""
    nights = ((22, 25), (46, 49))
    events = in_any_order(
        listed("Bakerloo", BAKERLOO, *nights), listed("Lioness", LIONESS, *nights)
    )
    assert [hours(event) for event in events] == list(nights)
    assert {event.summary for event in events} == {"Bakerloo, Lioness: Part Closure"}


def test_same_text_at_overlapping_times() -> None:
    """The event covers all of it."""
    (event,) = in_any_order(
        listed("Central", "Works.", (0, 12)), listed("Central", "Works.", (6, 24))
    )
    assert hours(event) == (0, 24)


def test_different_kinds() -> None:
    """A title says each kind once."""
    (event,) = in_any_order(
        listed("Bakerloo", BAKERLOO),
        listed("Lioness", LIONESS, description="Planned Closure"),
    )
    assert event.summary == "Bakerloo, Lioness: Part Closure, Planned Closure"


# Strikes


def test_strike_on_many_lines() -> None:
    """TfL lists it for each line, with one text."""
    lines = ("Victoria", "Bakerloo", "Northern", "Central")
    (event,) = in_any_order(*(listed(line, STRIKE) for line in lines))
    assert event.summary == "Bakerloo, Central, Northern, Victoria: Strike"
    assert event.description.count(STRIKE) == 1


def test_strike_with_a_text_for_each_line() -> None:
    """The same times are enough for strikes."""
    (event,) = in_any_order(
        listed("Central", "Strike on the Central line."),
        listed("Northern", "Strike on the Northern line."),
    )
    assert event.summary == "Central, Northern: Strike"
    assert "Strike on the Central line." in event.description
    assert "Strike on the Northern line." in event.description


def test_strike_that_ends_later_on_one_line() -> None:
    """The same text is enough, and the event covers all of it."""
    (event,) = in_any_order(
        listed("Central", STRIKE, (0, 12)), listed("Northern", STRIKE, (0, 24))
    )
    assert hours(event) == (0, 24)


def test_strike_linked_by_a_third_entry() -> None:
    """One matches by text and the other by time, so all three are one strike."""
    (event,) = in_any_order(
        listed("Central", STRIKE, (0, 12)),
        listed("Bakerloo", "Strike on the Bakerloo line.", (0, 24)),
        listed("Northern", STRIKE, (0, 24)),
    )
    assert event.summary == "Bakerloo, Central, Northern: Strike"
    assert hours(event) == (0, 24)


def test_different_strikes_that_overlap() -> None:
    """Neither the text nor the times match."""
    events = in_any_order(
        listed("Central", STRIKE, (0, 24)),
        listed("Central", "Station staff strike.", (6, 12)),
    )
    assert [hours(event) for event in events] == [(0, 24), (6, 12)]


def test_two_days_of_one_strike() -> None:
    """Days with a gap in between are separate."""
    events = in_any_order(
        listed("Central", STRIKE, (0, 24), (72, 96)),
        listed("Northern", STRIKE, (0, 24), (72, 96)),
    )
    assert [hours(event) for event in events] == [(0, 24), (72, 96)]


def test_strike_during_a_closure() -> None:
    """They're separate, even with the same times."""
    events = in_any_order(listed("Central", STRIKE), listed("Central", "Works."))
    assert summaries(events) == ["Central: Part Closure", "Central: Strike"]


# Journeys


def test_there_and_back() -> None:
    """One event names both journeys, and which has it at travel times."""
    journeys = {
        "Work": journey("Central"),
        "Home": journey("Central", start=16, end=18),
    }
    (event,) = planned_events(journeys, [listed("Central", "Works.", (6, 12))])
    assert event.description == (
        "During your travel times: Work\nAffects: Work, Home\n\nWorks."
    )


def test_journeys_on_different_lines() -> None:
    """Each is affected by a different entry for the same works."""
    journeys = {"Work": journey("Bakerloo"), "Gym": journey("Lioness")}
    entries = [listed("Lioness", LIONESS), listed("Bakerloo", BAKERLOO)]
    (event,) = planned_events(journeys, entries)
    assert "Affects: Work, Gym" in event.description


def test_journey_that_is_not_affected() -> None:
    """It isn't named."""
    journeys = {"Work": journey("Central"), "Gym": journey("Lioness")}
    (event,) = planned_events(journeys, [listed("Central", "Works.")])
    assert "Affects: Work\n" in event.description


def test_only_lines_that_you_use() -> None:
    """The other lines aren't in the title."""
    entries = [listed("Bakerloo", STRIKE), listed("Central", STRIKE)]
    (event,) = planned_events({"Work": journey("Central")}, entries)
    assert event.summary == "Central: Strike"


@pytest.mark.parametrize("entries", [[], [listed("Bakerloo", BAKERLOO)]])
def test_nothing_that_affects_you(entries) -> None:
    """There are no events."""
    assert planned_events({"Work": journey("Central")}, entries) == []


def test_events_are_in_order() -> None:
    """Home Assistant shows the first that hasn't ended as the next one."""
    events = in_any_order(
        listed("Central", "Later.", (48, 50)),
        listed("Central", "Works.", (0, 2), (72, 74)),
        listed("Central", STRIKE, (24, 26)),
    )
    assert [hours(event)[0] for event in events] == [0, 24, 48, 72]


def test_travel_times_when_a_strike_ends_sooner_on_one_line() -> None:
    """Each journey is compared with its own lines' times, not the whole event's."""
    journeys = {
        "Home": journey("Central", start=16, end=18),
        "Gym": journey("Northern", start=16, end=18),
    }
    entries = [listed("Central", STRIKE, (0, 12)), listed("Northern", STRIKE, (0, 24))]
    (event,) = planned_events(journeys, entries)
    assert event.description.startswith(
        "During your travel times: Gym\nAffects: Home, Gym\n"
    )


# The Waterloo & City line, which has a standing notice that it's shut at weekends

NOTICE = (
    "Waterloo & City line: service operates 0600 until 0030, Monday to Friday only. "
    "There is no service on Saturdays, Sundays or public holidays."
)


def shut(reason: str, *when: tuple[float, float]) -> Disruption:
    """Make an entry that shuts all of the Waterloo & City line."""
    return listed(
        "Waterloo & City", reason, *when, description="Planned Closure", severity=4
    )


def test_line_shut_for_two_reasons() -> None:
    """It can't be more shut, so it's one event."""
    (event,) = in_any_order(shut("Works.", (4, 72)), shut(NOTICE, (3, 48)))
    assert hours(event) == (3, 72)
    assert "Works." in event.description
    assert NOTICE in event.description


def test_part_closures_on_one_line_stay_separate() -> None:
    """They may be at different ends of the line."""
    events = in_any_order(
        listed("District", DISTRICT_EAST, (4, 72)),
        listed("District", DISTRICT_WEST, (3, 48)),
    )
    assert len(events) == 2


def test_different_parts_shut() -> None:
    """TfL says which stretch each is for, so neither stands for the other."""
    ends = [
        AffectedRoute("outbound", "train", frozenset({stop})) for stop in ("a", "b")
    ]
    one = replace(shut("Works."), routes=(ends[0],))
    two = replace(shut("Other works."), routes=(ends[1],))
    listings = [_Listing(e.periods[0], e, frozenset({"Work"})) for e in (one, two)]
    assert not listings[0].is_same_work(listings[1])


def test_line_that_never_runs_at_weekends() -> None:
    """Only the public holiday is news. Saturday and Sunday are as usual."""
    entry = shut(NOTICE, (4, 25), (76, 97), (100, 119))
    assert [hours(event) for event in in_any_order(entry)] == [(4, 25)]


def test_weekend_works_on_that_line() -> None:
    """Works are listed at any time, as is any other line's closure."""
    assert len(in_any_order(shut("Works.", (76, 97)))) == 1


# What TfL calls the other line


@pytest.mark.parametrize(
    ("line", "also"),
    [
        (
            "Circle",
            "There will also be no CIRCLE and HAMMERSMITH & CITY LINE services.",
        ),
        (
            "Circle",
            "There will also be no GREATER ANGLIA services between Romford and "
            "Upminster. There will also be no CIRCLE LINE service.",
        ),
        (
            "Circle",
            "There is also no CIRCLE LINE service between Aldgate and Baker St.",
        ),
        ("DLR", "There will also be no DOCKLANDS LIGHT RAILWAY service."),
        ("DLR", "There will also be no DLR service."),
    ],
)
def test_ways_to_say_that_another_line_is_closed(line, also) -> None:
    """All of them have to be recognised, or the works are listed twice."""
    events = in_any_order(
        listed("District", also),
        listed(line, "There will also be no DISTRICT LINE service."),
    )
    assert summaries(events) == [
        ", ".join(sorted((line, "District"))) + ": Part Closure"
    ]


@pytest.mark.parametrize(
    "also",
    [
        "There will also be no CIRCLE LINE service between Aldgate and Victoria.",
        "There will also be no CIRCLE LINE service, use VICTORIA LINE services.",
        "There will also be no CIRCLE LINE service. VICTORIA LINE services operate.",
    ],
)
def test_other_mentions_of_a_name(also) -> None:
    """A station of the same name, or another way to travel, isn't a closed line."""
    events = in_any_order(
        listed("District", also),
        listed("Victoria", "There will also be no DISTRICT LINE service."),
    )
    assert len(events) == 2


# Entries without a text, for which the kind is used instead


def test_no_text() -> None:
    """Closures on two lines aren't the same because neither has a text."""
    events = in_any_order(
        listed("Central", "Part Closure"), listed("Weaver", "Part Closure", (6, 30))
    )
    assert summaries(events) == ["Central: Part Closure", "Weaver: Part Closure"]


def test_no_text_on_one_line() -> None:
    """There's nothing to tell them apart."""
    entry = listed("Central", "Part Closure")
    assert len(in_any_order(entry, entry)) == 1


# IDs, which calendar apps use to tell what is new


@pytest.mark.parametrize(
    ("one", "two"),
    [
        (("Northern", STRIKE), ("Central", STRIKE)),
        (("Northern", "Northern line strike."), ("Central", "Central line strike.")),
        (("Lioness", LIONESS), ("Bakerloo", BAKERLOO)),
        (
            ("District", "There will also be no ELIZABETH LINE service."),
            ("Elizabeth line", "There will also be no DISTRICT LINE service."),
        ),
    ],
)
def test_id_is_kept_when_a_journey_is_added(one, two) -> None:
    """The event has another line now, but it's the same event."""
    journeys = {"Work": journey(one[0])}
    (before,) = planned_events(journeys, [listed(*one)])
    journeys["Gym"] = journey(two[0])
    (after,) = planned_events(journeys, [listed(*one), listed(*two)])
    assert before.summary != after.summary
    assert before.uid == after.uid


def test_ids_are_unique() -> None:
    """Separate events that start together on one line need their own."""
    events = in_any_order(
        listed("District", DISTRICT_WEST),
        listed("District", "Works at one end."),
        listed("District", "Works at the other end."),
        listed("District", STRIKE),
        listed("District", "Station staff strike.", (0, 6)),
    )
    assert len({event.uid for event in events}) == len(events) == 5
