"""Tests of the entities, polling, alerts and calendar in a running Home Assistant."""

from datetime import UTC, datetime, timedelta
from pathlib import Path
import shutil
from types import MappingProxyType
from typing import Any
from unittest.mock import patch

from freezegun.api import FrozenDateTimeFactory
from homeassistant.components.event import DOMAIN as EVENT_DOMAIN
from homeassistant.config_entries import ConfigEntryState, ConfigSubentry
from homeassistant.core import CoreState, HomeAssistant, State
from homeassistant.setup import async_setup_component
import pytest
from pytest_homeassistant_custom_component.common import (
    async_fire_time_changed,
    async_mock_service,
    mock_restore_cache_with_extra_data,
)

from custom_components.tfl_status.api import TflClient
from custom_components.tfl_status.diagnostics import (
    async_get_config_entry_diagnostics,
)

from .conftest import (
    CENTRAL_TO_WORK,
    EDMONTON_TO_HOME,
    EDMONTON_TO_WORK,
    WEAVER_TO_WORK,
    commute_subentries,
    journey_subentry,
    load,
    status,
)

MONDAY = "2027-01-04"
STRIKES = "event.mock_title_strike_alert"
LIVE = r"/Status(\?|$)"
BLUEPRINT = (
    Path(__file__).parent.parent / "blueprints/automation/tfl_status/trip_alert.yaml"
)


async def go_to(hass: HomeAssistant, freezer: FrozenDateTimeFactory, when: str) -> None:
    """Move the clock on, and let anything due happen."""
    freezer.move_to(f"{when}+00:00")
    async_fire_time_changed(hass)
    await hass.async_block_till_done(wait_background_tasks=True)


async def test_real_live_disruption(hass: HomeAssistant, tfl, setup, freezer) -> None:
    """The Central delay of 29 December affects only the journey that uses it."""
    freezer.move_to("2026-12-29T18:30:00+00:00")
    tfl.live = {line["id"]: line["lineStatuses"] for line in load("live")}
    tfl.apply()
    await setup(
        journey_subentry("One line", WEAVER_TO_WORK),
        journey_subentry("Two lines", WEAVER_TO_WORK, CENTRAL_TO_WORK),
    )
    assert hass.states.get("sensor.one_line_status").state == "good_service"
    assert hass.states.get("binary_sensor.one_line_disrupted_now").state == "off"
    state = hass.states.get("sensor.two_lines_status")
    assert state.state == "minor"
    assert "due to train cancellations" in state.attributes["disruptions"][0]["reason"]
    assert hass.states.get("binary_sensor.two_lines_disrupted_now").state == "on"
    # It's disrupted, but not at a time that this person travels.
    assert hass.states.get("binary_sensor.two_lines_trip_at_risk").state == "off"
    assert tfl.count(LIVE) == 1  # One request covers both journeys


async def test_knock_on_is_noted(hass: HomeAssistant, tfl, setup, freezer) -> None:
    """The Hackney Downs to Chingford closure is noted, but isn't a disruption."""
    freezer.move_to("2027-01-24T12:00:00+00:00")
    weaver = next(line for line in load("planned") if line["id"] == "weaver")
    tfl.live = {"weaver": weaver["lineStatuses"]}
    tfl.apply()
    await setup(journey_subentry("Work", WEAVER_TO_WORK))
    state = hass.states.get("sensor.work_status")
    assert state.state == "good_service"
    assert state.attributes["disruptions"] == []
    (note,) = state.attributes["knock_ons"]  # Those on other dates are left out
    assert "Sunday 24 January" in note["reason"]


async def test_polling_speeds_up_for_trips(
    hass: HomeAssistant, tfl, setup, freezer
) -> None:
    """Slow, then fast from the moment the alert window opens, then slow again."""
    freezer.move_to(f"{MONDAY}T03:00:00+00:00")
    entry = await setup(journey_subentry("Work", WEAVER_TO_WORK))
    live = entry.runtime_data.live
    assert live.update_interval == timedelta(minutes=30)
    await go_to(hass, freezer, f"{MONDAY}T05:20:00")
    assert timedelta(minutes=10) < live.update_interval < timedelta(minutes=11)
    await go_to(hass, freezer, f"{MONDAY}T05:30:05")
    assert live.update_interval == timedelta(minutes=5)
    before = tfl.count(LIVE)
    await go_to(hass, freezer, f"{MONDAY}T05:35:10")
    assert tfl.count(LIVE) == before + 1
    await go_to(hass, freezer, f"{MONDAY}T09:30:05")
    assert live.update_interval == timedelta(minutes=30)
    assert tfl.count("/to/") <= 2  # Planned works are asked for far less often


async def test_setup_retries(hass: HomeAssistant, tfl, setup) -> None:
    """If TfL is down at startup, Home Assistant tries again."""
    tfl.live_status = 500
    tfl.apply()
    entry = await setup(journey_subentry("Work", WEAVER_TO_WORK))
    assert entry.state is ConfigEntryState.SETUP_RETRY


async def test_line_missing_from_response(hass: HomeAssistant, tfl, setup) -> None:
    """A line TfL no longer knows must not look like good service."""
    data = journey_subentry("Work", WEAVER_TO_WORK)
    data["data"]["legs"][0]["line_id"] = "renamed"
    entry = await setup(data)
    assert entry.state is ConfigEntryState.SETUP_RETRY


async def test_planned_works_unavailable(hass: HomeAssistant, tfl, setup) -> None:
    """Live status works without planned works."""
    tfl.planned_status = 500
    tfl.apply()
    entry = await setup(journey_subentry("Work", WEAVER_TO_WORK))
    assert entry.state is ConfigEntryState.LOADED
    assert hass.states.get("sensor.work_status").state == "good_service"
    assert (
        hass.states.get("calendar.mock_title_planned_disruption").state == "unavailable"
    )


async def test_planned_works_are_retried(
    hass: HomeAssistant, tfl, setup, freezer
) -> None:
    """One failure doesn't mean hours without planned works."""
    freezer.move_to(f"{MONDAY}T12:00:00+00:00")
    tfl.planned_status = 500
    tfl.apply()
    entry = await setup(journey_subentry("Work", WEAVER_TO_WORK))
    tfl.planned_status = 200
    tfl.apply()
    await go_to(hass, freezer, f"{MONDAY}T12:10:05")
    assert hass.states.get("calendar.mock_title_planned_disruption").state == "off"
    assert entry.runtime_data.planned.update_interval == timedelta(hours=6)


async def test_empty_status(hass: HomeAssistant, tfl, setup) -> None:
    """A line with no status at all isn't taken for good service."""
    tfl.live = {"weaver": []}
    tfl.apply()
    entry = await setup(journey_subentry("Work", WEAVER_TO_WORK))
    assert entry.state is ConfigEntryState.SETUP_RETRY


async def test_no_false_all_clear(
    hass: HomeAssistant, tfl, setup, freezer, notifications
) -> None:
    """If planned works can't be fetched after a reload, nothing is said to be clear."""
    freezer.move_to(f"{MONDAY}T06:00:00+00:00")
    closure = status(5, "Shut", [(f"{MONDAY}T08:00:00Z", f"{MONDAY}T12:00:00Z")])
    closure["disruption"]["category"] = "PlannedWork"
    tfl.planned = [{"id": "weaver", "name": "Weaver", "lineStatuses": [closure]}]
    tfl.apply()
    there, *others = commute_subentries()
    entry = await setup({**there, "title": "Work"}, *others)
    assert [c.data["title"] for c in notifications] == ["Disruption: Work"]
    tfl.planned_status = 500
    tfl.apply()
    freezer.tick(5)
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert len(notifications) == 1
    assert hass.states.get("binary_sensor.work_trip_at_risk").state == "unknown"
    assert hass.states.get(COMMUTE).state == "unknown"
    # Once it can be checked, and really is clear, you're told.
    tfl.planned, tfl.planned_status = [], 200
    tfl.apply()
    await go_to(hass, freezer, f"{MONDAY}T06:20:00")
    await go_to(hass, freezer, f"{MONDAY}T06:26:00")
    assert [c.data["title"] for c in notifications][1:] == ["All clear: Work"]
    assert hass.states.get("binary_sensor.work_trip_at_risk").state == "off"


async def test_rate_limit(hass: HomeAssistant, tfl, setup, freezer) -> None:
    """If TfL says to slow down, wait for as long as it asks."""
    freezer.move_to(f"{MONDAY}T06:00:00+00:00")
    entry = await setup(journey_subentry("Work", WEAVER_TO_WORK))
    tfl.live_status = 429
    tfl.apply()
    await go_to(hass, freezer, f"{MONDAY}T06:05:05")
    assert hass.states.get("sensor.work_status").state == "unavailable"
    tfl.live_status = 200
    tfl.apply()
    await go_to(hass, freezer, f"{MONDAY}T06:06:30")
    assert tfl.count(LIVE) == 0
    await go_to(hass, freezer, f"{MONDAY}T06:07:10")
    assert hass.states.get("sensor.work_status").state == "good_service"
    assert entry.runtime_data.live.last_update_success


async def test_journey_added_during_setup(hass: HomeAssistant, tfl, setup) -> None:
    """A journey saved while TfL is still replying isn't missed."""
    second = journey_subentry("Second", CENTRAL_TO_WORK)
    original = TflClient.live
    calls = 0

    async def slow_live(self: TflClient, lines: Any) -> Any:
        nonlocal calls
        calls += 1
        if calls == 1:
            (entry,) = hass.config_entries.async_entries("tfl_status")
            hass.config_entries.async_add_subentry(
                entry,
                ConfigSubentry(
                    data=MappingProxyType(second["data"]),
                    subentry_type=second["subentry_type"],
                    title=second["title"],
                    unique_id=None,
                ),
            )
        return await original(self, lines)

    with patch.object(TflClient, "live", slow_live):
        entry = await setup(journey_subentry("First", WEAVER_TO_WORK))
    assert entry.state is ConfigEntryState.LOADED
    assert hass.states.get("sensor.first_status").state == "good_service"
    assert hass.states.get("sensor.second_status").state == "good_service"


async def test_journey_removed_during_setup(
    hass: HomeAssistant, tfl, setup, caplog: pytest.LogCaptureFixture
) -> None:
    """A journey deleted while TfL is still replying doesn't break the others."""
    original = TflClient.live
    calls = 0

    async def slow_live(self: TflClient, lines: Any) -> Any:
        nonlocal calls
        calls += 1
        if calls == 1:
            (entry,) = hass.config_entries.async_entries("tfl_status")
            hass.config_entries.async_remove_subentry(
                entry, next(iter(entry.subentries))
            )
        return await original(self, lines)

    with patch.object(TflClient, "live", slow_live):
        entry = await setup(
            journey_subentry("First", WEAVER_TO_WORK),
            journey_subentry("Second", CENTRAL_TO_WORK),
        )
    assert entry.state is ConfigEntryState.LOADED
    assert hass.states.get("sensor.first_status") is None
    assert hass.states.get("sensor.second_status").state == "good_service"
    assert "Error" not in caplog.text


COMMUTE = "sensor.office_can_i_travel_today"


async def test_commute(hass: HomeAssistant, tfl, setup, freezer) -> None:
    """One answer for both ways, through a working day."""
    freezer.move_to(f"{MONDAY}T03:00:00+00:00")
    evening = [(f"{MONDAY}T18:00:00Z", f"{MONDAY}T23:00:00Z")]
    closure = status(5, "Evening closure", evening)
    closure["disruption"]["category"] = "PlannedWork"
    tfl.planned = [
        {"id": "weaver", "name": "Weaver", "lineStatuses": [closure]},
    ]
    fault = status(9, "Signal failure")
    tfl.live = {"weaver": [fault]}
    tfl.apply()
    await setup(*commute_subentries())

    def answer() -> tuple[str, str | None, str | None]:
        state = hass.states.get(COMMUTE)
        ways = [state.attributes[k]["status"] for k in ("outbound", "inbound")]
        return (state.state, *ways)

    # The closure tonight is known already. The fault may be gone by the morning.
    assert answer() == ("no_service", "good_service", "no_service")
    reasons = hass.states.get(COMMUTE).attributes["inbound"]["disruptions"]
    assert [r["reason"] for r in reasons] == ["Evening closure"]
    await go_to(hass, freezer, f"{MONDAY}T05:30:05")
    assert answer() == ("no_service", "minor", "no_service")
    # Work is over there, and the fault isn't held against the way home.
    await go_to(hass, freezer, f"{MONDAY}T09:30:05")
    assert answer() == ("no_service", "no_trip", "no_service")
    await go_to(hass, freezer, f"{MONDAY}T19:00:05")
    assert answer() == ("no_trip", "no_trip", "no_trip")


async def test_commute_fault_only_counts_for_next_trip(
    hass: HomeAssistant, tfl, setup, freezer
) -> None:
    """A fault this morning affects the way there only."""
    freezer.move_to(f"{MONDAY}T06:00:00+00:00")
    tfl.live = {"weaver": [status(9, "Signal failure")]}
    tfl.apply()
    await setup(*commute_subentries())
    state = hass.states.get(COMMUTE)
    assert state.state == "minor"
    assert state.attributes["inbound"]["status"] == "good_service"
    await go_to(hass, freezer, f"{MONDAY}T09:30:05")
    assert hass.states.get(COMMUTE).state == "good_service"
    tfl.live = {}
    tfl.live_status = 500
    tfl.apply()
    await go_to(hass, freezer, f"{MONDAY}T10:30:00")
    assert hass.states.get(COMMUTE).state == "unavailable"


async def test_commute_without_planned_works(
    hass: HomeAssistant, tfl, setup, freezer
) -> None:
    """It doesn't promise a clear day if it couldn't check for closures."""
    freezer.move_to(f"{MONDAY}T06:00:00+00:00")
    tfl.planned_status = 500
    tfl.apply()
    await setup(*commute_subentries())
    assert hass.states.get(COMMUTE).state == "unknown"


async def test_commute_with_one_trip_unknown(
    hass: HomeAssistant, tfl, setup, freezer
) -> None:
    """A known problem on one trip is shown even if the other can't be judged."""
    freezer.move_to(f"{MONDAY}T06:00:00+00:00")
    tfl.planned_status = 500
    tfl.live = {"weaver": [status(6, "Signal failure")]}
    tfl.apply()
    await setup(*commute_subentries())
    state = hass.states.get(COMMUTE)
    assert state.state == "severe"
    assert state.attributes["inbound"]["status"] is None


async def test_strike_is_watched_closely(
    hass: HomeAssistant, tfl, setup, freezer
) -> None:
    """Checks speed up before a real strike, so it's soon known to be called off."""
    tfl.planned = load("planned")
    tfl.apply()
    freezer.move_to("2027-02-14T09:00:00+00:00")
    there, back, office = commute_subentries()
    there["data"]["legs"] += journey_subentry("", CENTRAL_TO_WORK)["data"]["legs"]
    entry = await setup(there, back, office)
    planned = entry.runtime_data.planned
    assert planned.update_interval == timedelta(hours=6)  # Over 3 days before
    await go_to(hass, freezer, "2027-02-14T15:01:00")
    assert planned.update_interval == timedelta(minutes=30)

    # On the day of the strike, it's called off.
    await go_to(hass, freezer, "2027-02-18T05:00:00")
    assert hass.states.get(COMMUTE).state == "severe"
    for line in tfl.planned:
        line["lineStatuses"] = [
            s for s in line["lineStatuses"] if "STRIKE" not in s.get("reason", "")
        ]
    tfl.live_status = 500  # So that only the planned check can bring the news
    tfl.apply()
    await planned.async_refresh()
    await hass.async_block_till_done()
    assert hass.states.get(COMMUTE).state == "good_service"
    # The next strike hasn't started, so its absence is checked again soon.
    assert planned.update_interval == timedelta(minutes=30)
    await planned.async_refresh()
    assert planned.update_interval == timedelta(hours=6)


async def test_checks_slow_down_between_strikes(
    hass: HomeAssistant, tfl, setup, freezer
) -> None:
    """The next strike is on the 23rd, so it is quiet in between."""
    tfl.planned = load("planned")
    tfl.apply()
    freezer.move_to("2027-02-18T13:00:00+00:00")
    entry = await setup(journey_subentry("Work", CENTRAL_TO_WORK))
    planned = entry.runtime_data.planned
    assert planned.update_interval == timedelta(hours=6)
    await go_to(hass, freezer, "2027-02-20T13:00:00")
    assert planned.update_interval == timedelta(minutes=30)


async def test_commute_loses_a_journey(
    hass: HomeAssistant, setup, caplog: pytest.LogCaptureFixture
) -> None:
    """Deleting a journey doesn't break the others."""
    entry = await setup(*commute_subentries())
    hass.config_entries.async_remove_subentry(entry, "back")
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED
    assert hass.states.get("sensor.there_status").state == "good_service"
    assert hass.states.get(COMMUTE).state == "unavailable"
    assert "Office uses a journey that has been removed" in caplog.text


async def test_unload(hass: HomeAssistant, setup) -> None:
    """It unloads cleanly."""
    entry = await setup(journey_subentry("Work", WEAVER_TO_WORK))
    assert await hass.config_entries.async_unload(entry.entry_id)
    assert entry.state is ConfigEntryState.NOT_LOADED


@pytest.fixture
async def notifications(hass: HomeAssistant, tmp_path: Path) -> list[Any]:
    """Set up an automation from the blueprint, and collect what it sends."""
    hass.config.config_dir = str(tmp_path)
    target = tmp_path / "blueprints/automation/tfl_status/trip_alert.yaml"
    target.parent.mkdir(parents=True)
    shutil.copy(BLUEPRINT, target)
    calls = async_mock_service(hass, "notify", "phone")
    assert await async_setup_component(
        hass,
        "automation",
        {
            "automation": {
                "use_blueprint": {
                    "path": "tfl_status/trip_alert.yaml",
                    "input": {
                        "alerts": ["event.work_trip_alert", STRIKES],
                        "notify_actions": [
                            {
                                "action": "notify.phone",
                                "data": {
                                    "title": "{{ title }}",
                                    "message": "{{ message }}",
                                },
                            }
                        ],
                    },
                }
            }
        },
    )
    await hass.async_block_till_done()
    assert hass.states.async_entity_ids("automation")
    return calls


async def test_notifications(
    hass: HomeAssistant, tfl, setup, freezer, notifications
) -> None:
    """Told once, again if it's worse, and when it clears. Nothing for noise."""
    freezer.move_to(f"{MONDAY}T03:00:00+00:00")
    tfl.live = {"weaver": [status(9, "Early fault")]}
    tfl.apply()
    await setup(journey_subentry("Work", WEAVER_TO_WORK))

    async def sent(time: str, *statuses: dict[str, Any]) -> list[tuple[str, str]]:
        """Return what is sent when TfL's status is this at a time."""
        notifications.clear()
        tfl.live = {"weaver": list(statuses)} if statuses else {}
        tfl.apply()
        await go_to(hass, freezer, f"{MONDAY}T{time}")
        return [(c.data["title"], c.data["message"]) for c in notifications]

    # Hours before the trip: the sensor knows, but nobody is told.
    assert await sent("04:00:00", status(6, "Early fault")) == []
    assert hass.states.get("binary_sensor.work_disrupted_now").state == "on"
    assert await sent("05:00:00") == []  # Fixed before it mattered
    # Still a problem when the window opens.
    delays = status(9, "Signal failure")
    assert await sent("05:30:05", delays) == [("Disruption: Work", "Signal failure")]
    assert hass.states.get("binary_sensor.work_trip_at_risk").state == "on"
    assert await sent("05:36:00", delays) == []
    assert await sent("05:42:00", status(9, "Signal failure, reworded")) == []
    severe = status(6, "Severe delays")
    assert await sent("05:48:00", severe) == [
        ("Disruption is worse: Work", "Severe delays")
    ]
    assert await sent("05:54:00", delays) == []  # Better, but not clear
    # TfL going down is neither news nor an all-clear.
    tfl.live_status = 500
    assert await sent("06:00:00") == []
    assert hass.states.get("binary_sensor.work_trip_at_risk").state == "unavailable"
    tfl.live_status = 200
    assert await sent("06:06:00", delays) == []
    assert await sent("06:12:00") == [("All clear: Work", "Service is back to normal.")]
    assert await sent("06:18:00", delays) == [("Disruption: Work", "Signal failure")]
    # Once the trip is over, nobody needs to know that it cleared.
    assert await sent("09:30:05", delays) == []
    assert await sent("10:30:00") == []
    # The next day is a new trip.
    notifications.clear()
    tfl.live = {"weaver": [delays]}
    tfl.apply()
    await go_to(hass, freezer, "2027-01-05T05:30:05")
    assert len(notifications) == 1


async def test_journey_added_during_its_trip(
    hass: HomeAssistant, tfl, setup, freezer, notifications
) -> None:
    """Adding a journey that is already disrupted alerts straight away."""
    freezer.move_to(f"{MONDAY}T06:00:00+00:00")
    tfl.live = {"weaver": [status(9, "Signal failure")]}
    tfl.apply()
    await setup(journey_subentry("Work", WEAVER_TO_WORK))
    assert [call.data["title"] for call in notifications] == ["Disruption: Work"]


async def test_reload_does_not_repeat(
    hass: HomeAssistant, tfl, setup, freezer, notifications
) -> None:
    """Changing another journey reloads this one, which is not news."""
    freezer.move_to(f"{MONDAY}T06:00:00+00:00")
    tfl.live = {"weaver": [status(9, "Signal failure")]}
    tfl.apply()
    entry = await setup(journey_subentry("Work", WEAVER_TO_WORK))
    assert len(notifications) == 1
    freezer.tick(5)
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert len(notifications) == 1
    # But if it got worse in the meantime, that is.
    tfl.live = {"weaver": [status(6, "Severe delays")]}
    tfl.apply()
    freezer.tick(5)
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert len(notifications) == 2


def strike(day: int, reason: str | None = None) -> dict[str, Any]:
    """Make a planned strike in January 2027."""
    reason = reason or f"TUBE STRIKE on {day} January."
    period = (f"2027-01-{day:02}T00:00:00Z", f"2027-01-{day:02}T23:59:00Z")
    found = status(0, reason, [period])
    found["disruption"]["category"] = "PlannedWork"
    return found


async def test_strike_notifications(
    hass: HomeAssistant, tfl, setup, freezer, notifications
) -> None:
    """Told when a strike is announced, changed or no longer listed."""
    freezer.move_to("2027-01-04T10:00:00+00:00")
    # Two journeys on the same line, which only want telling once
    journeys = [journey_subentry(name, CENTRAL_TO_WORK) for name in ("Work", "Shops")]
    entry = await setup(*journeys)
    assert notifications == []

    async def sent(*strikes: dict[str, Any], failing: bool = False) -> Any:
        """Return what is sent when TfL lists these strikes."""
        notifications.clear()
        freezer.tick(60)
        tfl.planned = [
            {"id": line, "name": line.title(), "lineStatuses": list(strikes)}
            for line in ("central", "northern")  # Nobody uses the Northern line
        ]
        tfl.planned_status = 500 if failing else 200
        tfl.apply()
        await entry.runtime_data.planned.async_refresh()
        await hass.async_block_till_done()
        return [(c.data["title"], c.data["message"]) for c in notifications]

    assert await sent(strike(20)) == [
        ("Strike planned: Central", "TUBE STRIKE on 20 January.")
    ]
    assert await sent(strike(20)) == []
    assert await sent(failing=True) == []  # TfL being down isn't good news
    # TfL might only change the text, so pass that on.
    off = "TUBE STRIKE on 20 January has been called off."
    assert await sent(strike(20, off)) == [("Strike update: Central", off)]
    assert await sent(strike(20, off), strike(27)) == [
        ("Strike planned: Central", "TUBE STRIKE on 27 January.")
    ]
    # One gap might be a slip, so it takes two checks in a row.
    assert await sent(strike(27)) == []
    assert entry.runtime_data.planned.update_interval == timedelta(minutes=30)
    assert await sent(strike(20, off), strike(27)) == []
    assert await sent(strike(27)) == []
    assert await sent(failing=True) == []
    ((title, message),) = await sent(strike(27))
    assert title == "Strike no longer listed: Central"
    assert message.startswith(
        "TfL no longer lists the strike planned for Wednesday 20 January (Central)."
    )
    assert "check the news" in message
    assert await sent(strike(27)) == []
    assert entry.runtime_data.planned.update_interval == timedelta(hours=6)
    # Moved to another day. A second one being announced doesn't hide the first.
    assert await sent(strike(28)) == [
        ("Strike planned: Central", "TUBE STRIKE on 28 January.")
    ]
    ((title, message),) = await sent(strike(28))
    assert title == "Strike no longer listed: Central"
    assert "Wednesday 27 January" in message
    # A reload or restart isn't news.
    notifications.clear()
    freezer.tick(60)
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert notifications == []
    # Nor is a strike that goes ahead and finishes, even if TfL tidies up early.
    freezer.move_to("2027-01-28T20:00:00+00:00")
    assert await sent() == []


async def test_two_strikes_on_one_day(
    hass: HomeAssistant, tfl, setup, freezer, notifications
) -> None:
    """Each union can have its own entry, and neither hides the other."""
    freezer.move_to("2027-01-04T10:00:00+00:00")
    entry = await setup(journey_subentry("Work", CENTRAL_TO_WORK))

    async def sent(*reasons: str) -> list[tuple[str, str]]:
        notifications.clear()
        freezer.tick(60)
        entries = [strike(20, reason) for reason in reasons]
        tfl.planned = [{"id": "central", "name": "Central", "lineStatuses": entries}]
        tfl.apply()
        await entry.runtime_data.planned.async_refresh()
        await hass.async_block_till_done()
        return [(c.data["title"], c.data["message"]) for c in notifications]

    one, two, off = "RMT strike.", "ASLEF strike.", "RMT strike called off."
    planned, update = "Strike planned: Central", "Strike update: Central"
    assert await sent(one, two) == [(planned, f"{two}\n{one}")]
    assert await sent(two, one) == []
    assert await sent(off, two) == [(update, off)]
    # If one of them goes, the day still has a strike, so say what's left.
    assert await sent(two) == []
    assert await sent(two) == [(update, two)]
    assert await sent(two) == []


async def test_finished_strikes_are_not_news(
    hass: HomeAssistant, tfl, setup, freezer, notifications
) -> None:
    """One that TfL still lists after it's over isn't announced."""
    freezer.move_to("2027-01-21T10:00:00+00:00")
    tfl.planned = [
        {"id": "central", "name": "Central", "lineStatuses": [strike(20), strike(27)]}
    ]
    tfl.apply()
    await setup(journey_subentry("Work", CENTRAL_TO_WORK))
    (call,) = notifications
    assert call.data["message"] == "TUBE STRIKE on 27 January."


async def test_strike_removed_once_under_way(
    hass: HomeAssistant, tfl, setup, freezer, notifications
) -> None:
    """If TfL tidies up on the day, that doesn't mean that it's off."""
    freezer.move_to("2027-01-20T10:00:00+00:00")
    tfl.planned = [
        {"id": "central", "name": "Central", "lineStatuses": [strike(20)]},
    ]
    tfl.apply()
    entry = await setup(journey_subentry("Work", CENTRAL_TO_WORK))
    assert len(notifications) == 1
    tfl.planned = []
    tfl.apply()
    for _ in range(3):
        freezer.tick(60)
        await entry.runtime_data.planned.async_refresh()
        await hass.async_block_till_done()
    assert len(notifications) == 1


async def test_strike_history_stays_small(
    hass: HomeAssistant, tfl, setup, freezer
) -> None:
    """Only the newest versions are kept."""
    freezer.move_to("2027-01-04T10:00:00+00:00")
    history = (await setup()).runtime_data.history
    for i in range(105):
        line = {"id": "central", "lineStatuses": [strike(20, f"Strike {i}")]}
        await history.async_record("planned", [line])
    versions = history.lines["central"]["planned"]
    assert len(versions) == 100
    assert versions[-1]["entries"][0]["reason"] == "Strike 104"


def told(versions: list[dict[str, Any]]) -> list[tuple[str, str, list[str]]]:
    """Summarise recorded versions as first seen, last seen and what TfL said."""
    return [
        (
            v["first_seen"][5:16],
            v["last_seen"][5:16],
            [e["reason"] for e in v["entries"]],
        )
        for v in versions
    ]


async def test_strike_history(hass: HomeAssistant, tfl, setup, freezer) -> None:
    """What TfL says is kept from before and after a strike is called off."""
    on, off = "TUBE STRIKE on 20 January.", "All lines will run normally."
    news = "The strike on 20 January has been called off."
    works = status(5, "Closed on 25 January", [("2027-01-25T00:00:00Z",) * 2])
    changed = {**strike(20, off), "somethingNew": 1}

    async def check(when: str, *planned: dict[str, Any], live: str = "") -> None:
        freezer.move_to(f"2027-01-{when}:00+00:00")
        tfl.planned = [
            {"id": "central", "name": "Central", "lineStatuses": [*planned, works]}
        ]
        tfl.live = {"central": [status(9, live or "Minor delays")]}
        tfl.apply()
        await entry.runtime_data.planned.async_refresh()
        await entry.runtime_data.live.async_refresh()

    freezer.move_to("2027-01-04T10:00:00+00:00")
    entry = await setup(journey_subentry("Work", CENTRAL_TO_WORK))
    assert entry.runtime_data.history.lines == {}
    await check("04T11:00", works)
    assert entry.runtime_data.history.lines == {}  # Only strikes are kept
    await check("05T10:00", strike(20))
    await check("06T10:00", strike(20))
    # Reworded so that it no longer mentions a strike, while live has the news
    await check("07T10:00", changed, live=news)
    assert await hass.config_entries.async_reload(entry.entry_id)
    await check("08T10:00")  # Removed
    await check("09T10:00", strike(20))  # Back on
    await check("21T10:00")  # Over, so there's nothing more to learn

    result = await async_get_config_entry_diagnostics(hass, entry)
    assert list(result["strike_history"]) == ["central"]
    history = result["strike_history"]["central"]
    assert told(history["planned"]) == [
        ("01-05T10:00", "01-06T10:00", [on]),
        ("01-07T10:00", "01-07T10:00", [off]),
        ("01-08T10:00", "01-08T10:00", []),
        ("01-09T10:00", "01-09T10:00", [on]),
    ]
    assert told(history["live"]) == [
        ("01-05T10:00", "01-06T10:00", []),
        ("01-07T10:00", "01-07T10:00", [news]),
        ("01-08T10:00", "01-09T10:00", []),
    ]
    # Everything that TfL sent is there, even what we don't otherwise use.
    assert history["planned"][1]["entries"] == [changed]


async def test_strike_history_storage(
    hass: HomeAssistant, tfl, setup, freezer, hass_storage
) -> None:
    """A real strike is stored compactly, and deleted along with the integration."""
    freezer.move_to("2027-02-01T10:00:00+00:00")
    tfl.planned = load("planned")
    tfl.apply()
    entry = await setup(journey_subentry("Work", CENTRAL_TO_WORK))
    key = f"tfl_status.{entry.entry_id}.strikes"
    ((version,),) = [hass_storage[key]["data"]["central"]["planned"]]
    strikes = [e for e in version["entries"] if "STRIKE" in e["reason"]]
    assert len(strikes) == 2
    assert "isNow" not in strikes[0]["validityPeriods"][0]
    assert strikes[0]["disruption"]["affectedRoutes"][0].startswith("inbound: ")
    assert len(str(version)) < 10_000
    await hass.config_entries.async_remove(entry.entry_id)
    assert key not in hass_storage


async def test_strike_history_cannot_break_the_status(
    hass: HomeAssistant, tfl, setup, freezer, caplog
) -> None:
    """If TfL's data can't be recorded, the journey is still checked."""
    freezer.move_to("2027-01-04T10:00:00+00:00")
    # A line with good service has its dates ignored, except by the history.
    odd = {**strike(20), "statusSeverity": 10, "validityPeriods": [{}]}
    tfl.planned = [{"id": "central", "name": "Central", "lineStatuses": [odd]}]
    tfl.apply()
    await setup(journey_subentry("Work", CENTRAL_TO_WORK))
    assert hass.states.get("sensor.work_status").state == "good_service"
    assert "Couldn't record" in caplog.text


async def test_strike_on_a_line_no_longer_used(
    hass: HomeAssistant, tfl, setup, freezer, notifications
) -> None:
    """Deleting a journey doesn't mean that its strike is off."""
    freezer.move_to("2027-01-04T10:00:00+00:00")
    tfl.planned = [
        {"id": "central", "name": "Central", "lineStatuses": [strike(20)]},
        {"id": "weaver", "name": "Weaver", "lineStatuses": []},
    ]
    tfl.apply()
    entry = await setup(
        journey_subentry("Work", CENTRAL_TO_WORK),
        journey_subentry("Other", WEAVER_TO_WORK),
    )
    assert [c.data["title"] for c in notifications] == ["Strike planned: Central"]
    freezer.tick(60)
    hass.config_entries.async_remove_subentry(entry, next(iter(entry.subentries)))
    await hass.async_block_till_done()
    assert len(notifications) == 1


async def test_closure_that_starts_during_trip(
    hass: HomeAssistant, tfl, setup, freezer
) -> None:
    """A planned closure from 08:00 puts the trip at risk before it begins."""
    freezer.move_to(f"{MONDAY}T06:00:00+00:00")
    closure = status(5, "Closed", [(f"{MONDAY}T08:00:00Z", f"{MONDAY}T20:00:00Z")])
    closure["disruption"]["category"] = "PlannedWork"
    tfl.planned = [{"id": "weaver", "name": "Weaver", "lineStatuses": [closure]}]
    tfl.apply()
    await setup(
        journey_subentry("Work", WEAVER_TO_WORK),
        journey_subentry("Early", WEAVER_TO_WORK, start="06:30:00", end="07:30:00"),
    )
    assert hass.states.get("binary_sensor.work_disrupted_now").state == "off"
    assert hass.states.get("binary_sensor.work_trip_at_risk").state == "on"
    assert hass.states.get("binary_sensor.early_trip_at_risk").state == "off"


@pytest.mark.parametrize(
    ("trip", "expected"), [(MONDAY, []), ("2027-01-01", ["Disruption: Work"])]
)
async def test_restart_does_not_repeat(
    hass: HomeAssistant, tfl, setup, freezer, notifications, trip, expected
) -> None:
    """After a restart mid-window, only news since the last alert is sent."""
    freezer.move_to(f"{MONDAY}T06:00:00+00:00")
    attributes = {"trip": trip, "level": "minor", "message": "Signal failure"}
    mock_restore_cache_with_extra_data(
        hass,
        [
            (
                State(
                    "event.work_trip_alert", f"{trip}T05:40:00.000+00:00", attributes
                ),
                {"last_event_type": "disrupted", "last_event_attributes": attributes},
            )
        ],
    )
    tfl.live = {"weaver": [status(9, "Signal failure")]}
    tfl.apply()
    hass.set_state(CoreState.starting)
    await setup(journey_subentry("Work", WEAVER_TO_WORK))
    assert notifications == []  # Automations aren't listening yet
    hass.set_state(CoreState.running)
    hass.bus.async_fire("homeassistant_started")
    await hass.async_block_till_done()
    assert [call.data["title"] for call in notifications] == expected
    assert hass.states.async_entity_ids(EVENT_DOMAIN) == [
        STRIKES,
        "event.work_trip_alert",
    ]


async def test_news_while_starting(
    hass: HomeAssistant, tfl, setup, freezer, notifications
) -> None:
    """Something found while Home Assistant starts is held until automations listen."""
    freezer.move_to(f"{MONDAY}T06:00:00+00:00")
    hass.set_state(CoreState.starting)
    entry = await setup(journey_subentry("Work", WEAVER_TO_WORK))
    tfl.live = {"weaver": [status(9, "Signal failure")]}
    tfl.apply()
    await entry.runtime_data.live.async_refresh()
    await hass.async_block_till_done()
    assert hass.states.get("event.work_trip_alert").state == "unknown"
    hass.set_state(CoreState.running)
    hass.bus.async_fire("homeassistant_started")
    await hass.async_block_till_done()
    assert [c.data["title"] for c in notifications] == ["Disruption: Work"]


@pytest.fixture
async def with_calendar(tfl, setup, freezer):
    """Set up a commute there and back with real planned works, and the iCal feed."""
    freezer.move_to("2026-12-29T18:30:00+00:00")
    tfl.planned = load("planned")
    tfl.apply()
    return await setup(
        journey_subentry("Work", EDMONTON_TO_WORK, CENTRAL_TO_WORK),
        journey_subentry("Home", EDMONTON_TO_HOME, start="16:30:00", end="19:00:00"),
        options={"ical_token": "s3cret"},
    )


async def listed(hass: HomeAssistant) -> list[dict[str, Any]]:
    """Return what is in the calendar."""
    calendar = "calendar.mock_title_planned_disruption"
    result = await hass.services.async_call(
        "calendar",
        "get_events",
        {
            "entity_id": calendar,
            "start_date_time": "2027-01-01T00:00:00Z",
            "end_date_time": "2027-03-01T00:00:00Z",
        },
        blocking=True,
        return_response=True,
    )
    return result[calendar]["events"]


async def test_calendar(hass: HomeAssistant, with_calendar) -> None:
    """Closures of the stretch are listed, with whether they matter to the trip."""
    result = await hass.services.async_call(
        "calendar",
        "get_events",
        {
            "entity_id": "calendar.mock_title_planned_disruption",
            "start_date_time": "2027-01-01T00:00:00Z",
            "end_date_time": "2027-03-01T00:00:00Z",
        },
        blocking=True,
        return_response=True,
    )
    events = result["calendar.mock_title_planned_disruption"]["events"]
    assert [(e["start"][:16], e["summary"]) for e in events] == [
        ("2027-01-03T04:30", "Weaver: Part Closure"),
        ("2027-01-05T22:45", "Weaver: Part Closure"),
        ("2027-01-06T22:45", "Weaver: Part Closure"),
        ("2027-01-07T22:45", "Weaver: Part Closure"),
        ("2027-02-15T22:45", "Weaver: Part Closure"),
        ("2027-02-16T22:45", "Weaver: Part Closure"),
        ("2027-02-17T12:00", "Central: Strike"),
        ("2027-02-17T22:45", "Weaver: Part Closure"),
        ("2027-02-18T22:45", "Weaver: Part Closure"),
        ("2027-02-23T12:00", "Central: Strike"),
    ]
    assert events[1]["description"].startswith("Outside your usual travel times")
    state = hass.states.get("calendar.mock_title_planned_disruption")
    assert state.attributes["message"] == "Weaver: Part Closure"


async def test_strike_calendar(
    hass: HomeAssistant, tfl, setup, freezer, hass_client_no_auth
) -> None:
    """A strike is listed once, though it's on two lines and two journeys."""
    freezer.move_to("2026-12-29T18:30:00+00:00")
    (central,) = [line for line in load("planned") if line["id"] == "central"]
    northern = {**central, "id": "northern", "name": "Northern"}
    tfl.planned = [central, northern]
    tfl.apply()
    tfl.also_live("northern")
    to_bank = ("northern", "940GZZLUCTN", "940GZZLUBNK")
    await setup(
        journey_subentry("Work", to_bank, CENTRAL_TO_WORK),
        journey_subentry("Home", CENTRAL_TO_WORK, start="16:30:00", end="19:00:00"),
        options={"ical_token": "s3cret"},
    )
    events = await listed(hass)
    assert [(e["start"][:16], e["end"][:16], e["summary"]) for e in events] == [
        ("2027-02-17T12:00", "2027-02-18T11:59", "Central, Northern: Strike"),
        ("2027-02-23T12:00", "2027-02-24T11:59", "Central, Northern: Strike"),
    ]
    assert events[0]["description"].startswith("During your travel times: Work, Home")
    assert events[0]["description"].count("TUBE STRIKE") == 1
    client = await hass_client_no_auth()
    response = await client.get("/api/tfl_status/s3cret/journeys.ics")
    assert (await response.text()).count(": Strike") == 2


@pytest.mark.parametrize(
    ("second", "expected"),
    [
        # The same text, or the same times, is the same strike.
        (("Tube strike", 0, 12), [("00:00", "23:59")]),
        (("Northern line strike", 0, 23), [("00:00", "23:59")]),
        # A different strike that happens to overlap
        (("Station staff strike", 6, 12), [("00:00", "23:59"), ("06:00", "12:59")]),
    ],
)
async def test_same_strike(
    hass: HomeAssistant, tfl, setup, freezer, second, expected
) -> None:
    """What TfL says can differ from line to line."""
    freezer.move_to("2027-01-04T10:00:00+00:00")

    def line(name: str, reason: str, first: int, last: int) -> dict[str, Any]:
        day = "2027-01-20"
        entry = strike(20, reason)
        entry["validityPeriods"] = [
            {"fromDate": f"{day}T{first:02}:00:00Z", "toDate": f"{day}T{last}:59:00Z"}
        ]
        return {"id": name, "name": name.title(), "lineStatuses": [entry]}

    tfl.planned = [line("central", "Tube strike", 0, 23), line("northern", *second)]
    tfl.apply()
    tfl.also_live("northern")
    to_bank = ("northern", "940GZZLUCTN", "940GZZLUBNK")
    await setup(journey_subentry("Work", to_bank, CENTRAL_TO_WORK))
    events = await listed(hass)
    assert [(e["start"][11:16], e["end"][11:16]) for e in events] == expected
    assert second[0] in "".join(e["description"] for e in events)


@pytest.mark.parametrize(
    ("line", "reason", "hours", "expected"),
    [
        # TfL sometimes lists works twice, word for word.
        ("central", "CENTRAL LINE: No service.", (0, 23), ["Central"]),
        # Works that close two lines are described from each line's side.
        (
            "weaver",
            "WEAVER LINE: No service. There will also be no CENTRAL LINE service.",
            (0, 23),
            ["Central, Weaver"],
        ),
        # If only one mentions the other, that may be about different works.
        (
            "weaver",
            "WEAVER LINE: Works. There will also be no CENTRAL LINE service.",
            (0, 23),
            ["Central", "Weaver"],
        ),
        # Unrelated works often have the same times.
        ("weaver", "WEAVER LINE: No service.", (0, 23), ["Central", "Weaver"]),
        (
            "weaver",
            "WEAVER LINE: No service. CENTRAL LINE services operate.",
            (0, 23),
            ["Central", "Weaver"],
        ),
        ("central", "CENTRAL LINE: Other works.", (0, 23), ["Central", "Central"]),
        # The same text at another time is another night of the works.
        ("central", "CENTRAL LINE: No service.", (24, 30), ["Central", "Central"]),
    ],
)
@pytest.mark.parametrize("swap", [False, True])
async def test_same_works(
    hass: HomeAssistant, tfl, setup, freezer, line, reason, hours, expected, swap
) -> None:
    """Works are listed once, however many times TfL lists them."""
    freezer.move_to("2027-01-04T10:00:00+00:00")
    day = datetime(2027, 1, 20, tzinfo=UTC)
    first_reason = "CENTRAL LINE: No service."
    if "Central, Weaver" in expected:
        first_reason += " There will also be no WEAVER LINE service."

    def works(name: str, text: str, first: int, last: int) -> dict[str, Any]:
        times = [(day + timedelta(hours=h)).isoformat() for h in (first, last)]
        closure = status(5, text, [(times[0], times[1])])
        closure["disruption"]["category"] = "PlannedWork"
        return {"id": name, "name": name.title(), "lineStatuses": [closure]}

    tfl.planned = [
        works("central", first_reason, 0, 23),
        works(line, reason, *hours),
    ]
    if swap:
        tfl.planned.reverse()
    if line == "central":
        one, two = tfl.planned
        tfl.planned = [
            {**one, "lineStatuses": one["lineStatuses"] + two["lineStatuses"]},
            {"id": "weaver", "name": "Weaver", "lineStatuses": []},
        ]
    tfl.apply()
    await setup(
        journey_subentry("Work", EDMONTON_TO_WORK, CENTRAL_TO_WORK),
        journey_subentry("Again", EDMONTON_TO_WORK, CENTRAL_TO_WORK),
    )
    events = await listed(hass)
    assert sorted(e["summary"].split(":")[0] for e in events) == expected
    assert all("Affects: Work, Again" in e["description"] for e in events)
    assert reason in "".join(e["description"] for e in events)


async def test_calendar_range_and_current_event(
    hass: HomeAssistant, with_calendar, freezer
) -> None:
    """Only events in the range are returned, and one under way is the current one."""
    calendar = "calendar.mock_title_planned_disruption"
    result = await hass.services.async_call(
        "calendar",
        "get_events",
        {
            "entity_id": calendar,
            "start_date_time": "2027-01-06T00:00:00Z",
            "end_date_time": "2027-01-07T00:00:00Z",
        },
        blocking=True,
        return_response=True,
    )
    starts = [e["start"][:16] for e in result[calendar]["events"]]
    assert starts == ["2027-01-05T22:45", "2027-01-06T22:45"]
    await go_to(hass, freezer, "2027-01-03T06:00:00")
    state = hass.states.get(calendar)
    assert state.state == "on"
    assert state.attributes["start_time"] == "2027-01-03 04:30:00"


async def test_calendar_when_the_clocks_go_back(
    hass: HomeAssistant, tfl, setup, freezer, hass_client_no_auth
) -> None:
    """A closure from 01:30 to 01:15 is still listed, if a little too long."""
    freezer.move_to("2027-10-20T10:00:00+00:00")
    closure = status(5, "Shut", [("2027-10-31T00:30:00Z", "2027-10-31T01:15:00Z")])
    closure["disruption"]["category"] = "PlannedWork"
    tfl.planned = [{"id": "weaver", "name": "Weaver", "lineStatuses": [closure]}]
    tfl.apply()
    await setup(
        journey_subentry("Work", WEAVER_TO_WORK), options={"ical_token": "s3cret"}
    )
    state = hass.states.get("calendar.mock_title_planned_disruption")
    assert state.attributes["message"] == "Weaver: Severity 5"
    client = await hass_client_no_auth()
    response = await client.get("/api/tfl_status/s3cret/journeys.ics")
    text = await response.text()
    assert "DTSTART:20271031T003000Z\r\nDTEND:20271031T013000Z" in text


async def test_ical_feed_while_unloaded(
    hass: HomeAssistant, with_calendar, hass_client_no_auth
) -> None:
    """Apps are told to try later, rather than getting an error page."""
    client = await hass_client_no_auth()
    await hass.config_entries.async_unload(with_calendar.entry_id)
    response = await client.get("/api/tfl_status/s3cret/journeys.ics")
    assert response.status == 503


async def test_ical_feed_with_two_journeys_of_one_name(
    hass: HomeAssistant, tfl, setup, freezer, hass_client_no_auth
) -> None:
    """Neither is lost."""
    freezer.move_to("2026-12-29T18:30:00+00:00")
    tfl.planned = load("planned")
    tfl.apply()
    await setup(
        journey_subentry("Work", CENTRAL_TO_WORK),
        journey_subentry("Work", EDMONTON_TO_WORK),
        options={"ical_token": "s3cret"},
    )
    client = await hass_client_no_auth()
    response = await client.get("/api/tfl_status/s3cret/journeys.ics")
    text = await response.text()
    assert "SUMMARY:Central" in text
    assert "SUMMARY:Weaver" in text


async def test_ical_feed(
    hass: HomeAssistant, with_calendar, hass_client_no_auth
) -> None:
    """The feed needs no login, covers all journeys, and is valid."""
    client = await hass_client_no_auth()
    response = await client.get("/api/tfl_status/s3cret/journeys.ics")
    assert response.status == 200
    assert response.content_type == "text/calendar"
    raw = await response.read()
    assert all(len(line) <= 75 for line in raw.split(b"\r\n"))
    text = raw.decode().replace("\r\n ", "")
    assert text.startswith("BEGIN:VCALENDAR\r\n")
    # There and back share the Weaver closures, so each is listed once.
    assert text.count("BEGIN:VEVENT") == 10
    assert "DTSTART:20270105T224500Z" in text
    assert "Affects: Work\\, Home" in text
    uids = [line for line in text.split("\r\n") if line.startswith("UID:")]
    assert len(set(uids)) == 10


async def test_ical_feed_is_private(
    hass: HomeAssistant, with_calendar, hass_client_no_auth
) -> None:
    """A wrong token gets nothing, and nor does any token once it's off."""
    client = await hass_client_no_auth()
    for token in ("wrong", "s", "s3cre", "s3cret2", "S3CRET"):
        url = f"/api/tfl_status/{token}/journeys.ics"
        assert (await client.get(url)).status == 404
    hass.config_entries.async_update_entry(with_calendar, options={})
    await hass.async_block_till_done()
    for token in ("s3cret", "None"):
        url = f"/api/tfl_status/{token}/journeys.ics"
        assert (await client.get(url)).status == 404


async def test_ical_feed_without_data(
    hass: HomeAssistant, tfl, setup, hass_client_no_auth
) -> None:
    """An error, not an empty calendar, so that apps keep what they have."""
    tfl.planned_status = 500
    tfl.apply()
    await setup(
        journey_subentry("Work", WEAVER_TO_WORK), options={"ical_token": "s3cret"}
    )
    client = await hass_client_no_auth()
    assert (await client.get("/api/tfl_status/s3cret/journeys.ics")).status == 503


async def test_diagnostics(hass: HomeAssistant, with_calendar) -> None:
    """Diagnostics have the data but not the secret."""
    result = await async_get_config_entry_diagnostics(hass, with_calendar)
    assert "s3cret" not in str(result)
    assert len(result["journeys"]) == 2
    assert result["planned"]
